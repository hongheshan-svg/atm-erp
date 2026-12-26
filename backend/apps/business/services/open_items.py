"""带遗留发货：设备只差少量任务或物料时先发货，剩下的逐项记入整改清单，现场继续完成。

- 项目经理决定，写明原因，每项有负责人和期限，并通知总经理；没有 BOM、超过台数、客户逾期款未放行仍不能发。
- 发货记录只记实际领出的物料，缺的不算已交付，继续采购、领料。
- 任务完成、补领到位后遗留项自动关闭；没有关完不影响客户验收，但项目不能结项。
"""

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core import wecom
from apps.core.api import Conflict

from ..models import DeliveryPunchItem, Item
from .bom import issued_by_item
from .common import ZERO, audit, day, fields, save, text

ALLOWED = {'follow_up', 'materials'}


def shippable(checks):
    """未满足的条件是否都可以留到现场：只限生产阶段、跟进任务和配套领料。"""
    from .rules import failed

    missing = failed(checks)
    return bool(missing) and all(item['key'] in ALLOWED or item['key'].startswith('stage_') for item in missing)


def open_tasks(project, *, batch_no, final):
    """本批发货前还没完成的任务；整个阶段都没有安排任务的也算一项。"""
    from ..task_milestones import AUTOMATIC, PHASES
    from .execution import STAGES, batch_scope_filter

    scope = project.tasks.exclude(status='cancelled').filter(
        batch_scope_filter(project, batch_no=batch_no, final=final)
    )
    result, labels = [], dict(PHASES)
    for stage in STAGES:
        rows = list(scope.filter(kind=stage).order_by('pk'))
        if not rows:
            result.append({'key': f'stage:{stage}', 'title': f'{labels[stage]}没有安排任务，请确认是否已完成'})
        result += [_task_row(task, labels) for task in rows if task.status == 'open']
    follow = scope.filter(kind__in=['purchase', 'shipping'], status='open').exclude(milestone__in=AUTOMATIC)
    return result + [_task_row(task, labels) for task in follow.order_by('pk')]


def _task_row(task, labels):
    return {
        'key': f'task:{task.pk}',
        'title': f'{labels[task.kind]}未完成：{task.title}'[:200],
        'task': task,
        'owner': task.assignee_id,
        'due_date': task.due_date,
    }


def split_materials(bom, previous, planned, final, issued):
    """把本批计划配套拆成 (实际随货数量, 缺料项)。超过 BOM 的清单仍然拒绝。"""
    shipped, short = {}, []
    names = Item.all_objects.in_bulk([line['item_id'] for line in bom])
    for line in bom:
        pk = line['item_id']
        before = previous.get(pk, ZERO)
        required = before + planned.get(pk, ZERO)
        if required > line['total']:
            raise Conflict('累计交付配套数量超过BOM，请先核对清单或完成设计变更。')
        available = max(before, min(issued[pk], required))
        target = line['total'] if final else required
        shipped[pk] = available - before
        if available < target:
            item = names[pk]
            missing = target - available
            short.append(
                {
                    'key': f'item:{pk}',
                    'title': f'缺料：{item.code} {item.name} {missing.normalize():f} {item.unit}'[:200],
                    'item': item,
                    'quantity': missing,
                    'required_quantity': target,
                }
            )
    return shipped, short


def preview(project, checks):
    """按发 1 台核算的遗留项，供发货表单逐项安排；实际发货时按填写的台数重新计算。"""
    if not shippable(checks):
        return []
    from .execution import bom_totals, default_plan, delivered_materials, shipped_quantity

    shipped = shipped_quantity(project)
    final = project.equipment_quantity - shipped <= 1
    rows = open_tasks(project, batch_no=project.deliveries.count() + 1, final=final)
    bom, previous = bom_totals(project), delivered_materials(project)
    planned = default_plan(project, bom, shipped, 1, previous)
    if planned is not None:
        issued = issued_by_item(project, [line['item_id'] for line in bom])
        rows += split_materials(bom, previous, planned, final, issued)[1]
    known = _registered(project)
    return [
        {'key': row['key'], 'title': row['title'], 'owner': row.get('owner'), 'due_date': row.get('due_date')}
        for row in rows
        if not _find(known, row)
    ]


def _registered(project):
    return list(DeliveryPunchItem.objects.filter(delivery__project=project, status='open'))


def _find(known, row):
    """同一项目里已登记、还没关闭的同一件事，后续批次不重复登记。"""
    for punch in known:
        if row.get('task') and punch.task_id == row['task'].pk:
            return punch
        if row.get('item') and punch.item_id == row['item'].pk:
            return punch
        if not row.get('task') and not row.get('item') and punch.title == row['title']:
            return punch
    return None


def plan(user, project, data):
    """校验遗留安排：原因、缺省负责人和期限必填，可逐项另行指定。"""
    from .execution import assignee

    if not isinstance(data, dict):
        raise ValidationError({'open_items': '请填写遗留项安排。'})
    fields(data, {'reason', 'owner', 'due_date', 'lines'})
    reason = text(data, 'reason')
    owner, due = assignee(project, data.get('owner'), 'owner'), day(data, 'due_date')
    lines = data.get('lines') or []
    if not isinstance(lines, list) or len(lines) > 1000 or not all(isinstance(row, dict) for row in lines):
        raise ValidationError({'open_items': '遗留项须为列表。'})
    chosen = {}
    for row in lines:
        fields(row, {'key', 'owner', 'due_date'})
        chosen[str(row.get('key'))] = (
            assignee(project, row['owner'], 'owner') if row.get('owner') not in (None, '') else owner,
            day(row, 'due_date', optional=True) or due,
        )
    return {'reason': reason, 'default': (owner, due), 'lines': chosen}


def check_dates(arranged, shipped_date):
    if any(due < shipped_date for _, due in [arranged['default'], *arranged['lines'].values()]):
        raise ValidationError({'due_date': f'遗留项的期限不能早于发货日期 {shipped_date.isoformat()}。'})


def register(user, delivery, rows, arranged):
    """发货事务内登记遗留项并通知负责人和总经理。"""
    project, known, owners, created, updated = delivery.project, _registered(delivery.project), {}, [], []
    for row in rows:
        punch = _find(known, row)
        if punch:
            # 缺料按项目累计：后续批次又缺同一物料时更新原来那条，不另记一条。
            if row.get('item'):
                # 撤销本批发货时据此恢复。
                updated.append(
                    {
                        'id': punch.pk,
                        'title': punch.title,
                        'quantity': str(punch.quantity),
                        'required_quantity': str(punch.required_quantity),
                    }
                )
                punch.quantity, punch.required_quantity = row['quantity'], row['required_quantity']
                punch.title = row['title']
                save(punch, user)
            continue
        owner, due = arranged['lines'].get(row['key'], arranged['default'])
        punch = save(
            DeliveryPunchItem(
                delivery=delivery,
                stage='fat',
                title=row['title'],
                owner=owner,
                due_date=due,
                note=arranged['reason'],
                task=row.get('task'),
                item=row.get('item'),
                quantity=row.get('quantity'),
                required_quantity=row.get('required_quantity'),
            ),
            user,
        )
        created.append(punch.pk)
        owners.setdefault(owner.pk, []).append(f'{row["title"]}（{due.isoformat()} 前）')
    audit(
        user,
        'delivery.ship_open',
        delivery,
        reason=arranged['reason'],
        items=[row['title'] for row in rows],
        updated=updated,
    )
    link = f'/projects/{project.pk}?tab=deliveries'
    for pk, titles in owners.items():
        if pk != user.pk:
            wecom.notify_on_commit([pk], f'发货遗留项待处理：{project.name}', '\n'.join(titles[:10]), link)
    from .boss_approval import BOSS

    wecom.notify_on_commit(
        wecom.users_with_roles(BOSS, exclude_ids={user.pk}),
        f'带遗留发货：{project.code} {project.name}',
        f'登记人：{user.display_name or user.username}\n遗留 {len(rows)} 项：'
        + '；'.join(row['title'] for row in rows[:5])
        + ('等' if len(rows) > 5 else '')
        + f'\n原因：{arranged["reason"]}',
        link,
    )
    return created


def _close(user, punch, reason):
    punch.status, punch.closed_at = 'closed', timezone.now()
    save(punch, user)
    audit(user, 'delivery.punch_auto_close', punch, reason=reason)


def task_done(user, task):
    for punch in DeliveryPunchItem.objects.select_for_update().filter(task=task, status='open'):
        _close(user, punch, '关联任务已完成')


def material_issued(user, project, item_id):
    """领料后调用：累计领料达到遗留要求即关闭，补发的数量计入已交付。"""
    if project.status not in {'delivering', 'warranty'}:
        return
    rows = DeliveryPunchItem.objects.select_for_update().filter(
        delivery__project=project, item_id=item_id, status='open'
    )
    for punch in rows:
        if issued_by_item(project, [item_id])[item_id] >= punch.required_quantity:
            punch.supplied_quantity = punch.quantity
            _close(user, punch, '缺料已补领')


def waiting_items(project, item_ids):
    """这些物料是否都有未补齐的遗留项：已验收项目据此可以照常领料，不必另开售后任务。"""
    found = DeliveryPunchItem.objects.filter(delivery__project=project, status='open', item_id__in=item_ids)
    return set(item_ids) <= set(found.values_list('item_id', flat=True))
