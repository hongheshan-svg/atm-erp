"""发货、验收登记填错时的更正：撤销验收、撤销发货、取消「全部发完」。

- 都是退回上一步再重新登记，不直接改数量：先撤验收，再撤发货；多批的从最近一批开始撤。
- 撤销发货只撤「已发给客户」这件事，领料出库不变，货仍算在项目名下；供应商直发是收货、出库、签收一起登记的，也一起冲回。
- 已在售后、已对账、已锁账的写明原因拦下，先处理后面的单据。
- 已按发货、验收起算的收款节点恢复为等待起算，到期日先不动，重新登记后按新日期计算；通知总经理和财务。
"""

from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core import wecom
from apps.core.api import Conflict
from apps.core.models import AuditLog, Company
from apps.core.permissions import MANAGERS

from ..models import Delivery, DeliveryPunchItem, IssueSlip, PurchaseOrder, Reconciliation, StockMove, TimeEntry
from .common import ZERO, audit, fields, lookup, project_action, save, text
from .document_reversal import receipt_review, receipts_back, slip_back, slip_moves, slip_review

LIVE = {'delivering', 'warranty'}


def _locked(day, label):
    cutoff = Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()
    return (
        [f'业务已锁账至 {cutoff}，{label} {day} 在锁账期内，请联系管理员重开期间'] if cutoff and day <= cutoff else []
    )


def _common(delivery):
    problems = []
    if delivery.project.status == 'closed':
        problems.append('项目已结项，请先重新打开项目')
    elif delivery.project.status not in LIVE:
        problems.append('项目不在交付中或已验收状态')
    if delivery.tasks.filter(kind='service').exclude(status='cancelled').exists():
        problems.append('这一批已登记售后，请先取消售后任务')
    return problems


def _latest(delivery):
    return delivery.project.deliveries.order_by('-pk').first() == delivery


def accept_problems(delivery):
    if delivery.accepted_date is None:
        return ['这一批还没有登记验收']
    if delivery.direct:
        return ['供应商直发是发货和签收一起登记的，请直接撤销发货']
    return _common(delivery) + _locked(delivery.accepted_date, '验收日期')


def _direct_parts(delivery):
    source = delivery.direct_source or {}
    slip = IssueSlip.objects.select_related('task', 'project').filter(pk=source.get('slip')).first()
    receipts = list(
        StockMove.objects.filter(pk__in=source.get('receipts', []))
        .select_related('stock__item', 'purchase_line')
        .order_by('stock__item_id', 'stock_id', 'pk')
    )
    return slip, receipts


def ship_problems(delivery):
    problems = _common(delivery)
    if not _latest(delivery):
        problems.append('后面还有发货批次，请从最近一批开始撤销')
    if delivery.accepted_date and not delivery.direct:
        problems.append('这一批已登记验收，请先撤销验收')
    problems += _locked(delivery.shipped_date, '发货日期')
    hours = TimeEntry.objects.filter(task__delivery=delivery).aggregate(total=Sum('hours'))['total'] or ZERO
    if hours:
        problems.append(f'这一批的安装、验收任务已登记 {hours.normalize():f} 小时工时，请先把工时更正为 0')
    if delivery.direct:
        # 对账、开票、退货等由收货冲回的同一套检查判断；库存不足不在这里报，出库会先冲回。
        orders = {move.purchase_line.purchase_id for move in _direct_parts(delivery)[1]}
        statements = Reconciliation.objects.filter(entry__purchase__in=orders, kind='settlement').exclude(status='void')
        problems += [f'采购已有对账单 {row.code}，请财务先作废对账单' for row in statements.order_by('pk')]
    return problems


def finish_problems(delivery):
    if not delivery.project.is_trade or not delivery.quantity:
        return ['这一批没有登记「已全部发完」']
    return _common(delivery) + _locked(delivery.accepted_date or delivery.shipped_date, '本批日期')


def _punches(delivery):
    return delivery.punch_items.all()


def preview(delivery):
    """操作前的只读检查：能不能撤、为什么不能、会影响什么。"""
    manual = _punches(delivery).filter(item__isnull=True, task__isnull=True).count()
    receivables = delivery.project.entries.filter(
        kind='receivable', cancelled=False, triggered_on__isnull=False
    ).exclude(trigger__in=['', 'signed'])
    return {
        'updated_at': delivery.updated_at.isoformat(),
        'undo_accept': accept_problems(delivery),
        'undo_ship': ship_problems(delivery),
        'undo_finish': finish_problems(delivery),
        'manual_punch': manual,
        'receivables': [row.title or '收款节点' for row in receivables.order_by('due_date', 'pk')],
    }


def rewind_triggers(user, project, reason):
    """起算事件已不成立的收款节点恢复为等待起算；到期日暂时不变，避免撤销期间无故提前或延后。"""
    from .finance import trigger_dates

    dates = trigger_dates(project)
    changed = []
    entries = (
        project.entries.select_for_update()
        .filter(kind='receivable', cancelled=False, triggered_on__isnull=False)
        .exclude(trigger='')
        .order_by('pk')
    )
    for entry in entries:
        if entry.trigger in dates:
            continue
        before, entry.triggered_on = entry.triggered_on, None
        save(entry, user)
        audit(user, 'entry.trigger_undo', entry, before=before.isoformat(), reason=reason)
        changed.append(entry.title or '收款节点')
    return changed


def _finish(user, project, delivery, label, reason):
    from .boss_approval import BOSS
    from .milestones import sync_milestones

    sync_milestones(user, project)
    entries = rewind_triggers(user, project, f'{delivery.code} {label}：{reason}')
    people = wecom.users_with_roles(BOSS | ({'finance'} if entries else set()), exclude_ids={user.pk})
    wecom.notify_on_commit(
        people,
        f'{label}：{project.code} {project.name}',
        f'批次：{delivery.code}\n登记人：{user.display_name or user.username}\n原因：{reason}'
        + (f'\n等待重新起算的收款：{"、".join(entries)}' if entries else ''),
        f'/projects/{project.pk}?tab=deliveries',
    )
    return entries


def _action(actor, key, operation, delivery_id, data, problems_of, execute):
    source = lookup(Delivery, delivery_id)

    def run(user, project):
        fields(data, {'reason', 'expected_updated_at'})
        reason = text(data, 'reason', maximum=400)
        delivery = get_object_or_404(Delivery.objects.select_for_update(), pk=source.pk, project=project)
        delivery.project = project
        expected = data.get('expected_updated_at')
        if expected is not None and expected != delivery.updated_at.isoformat():
            raise Conflict('这一批刚被改过，请刷新后重新确认。')
        problems = problems_of(delivery)
        if problems:
            raise Conflict('不能办理：' + '；'.join(problems) + '。')
        return execute(user, project, delivery, reason)

    return project_action(
        actor, key, operation, source.project_id, {'delivery': source.pk, 'data': data}, MANAGERS, run
    )


def _status(user, project, status):
    if project.status != status:
        project.status = status
        save(project, user)


def undo_accept(actor, key, delivery_id, data):
    def execute(user, project, delivery, reason):
        accepted = delivery.accepted_date
        # 随验收自动点完成的安装任务一起退回；验收前就完成的保留。
        automatic = set(
            AuditLog.objects.filter(
                operation='task.complete',
                resource__in=[f'task:{pk}' for pk in delivery.tasks.values_list('pk', flat=True)],
                detail__reason='随交付验收完成',
                created_at__gte=delivery.created_at,
            ).values_list('resource', flat=True)
        )
        for task in delivery.tasks.select_for_update().filter(status='done', kind__in=['install', 'acceptance']):
            if task.kind == 'install' and (f'task:{task.pk}' not in automatic or task.completed_date != accepted):
                continue
            task.status, task.completed_at, task.completed_date = 'open', None, None
            save(task, user)
            audit(user, 'task.reopen', task, reason=f'撤销验收：{reason}')
        delivery.accepted_date = delivery.warranty_until = None
        save(delivery, user)
        _status(user, project, 'delivering')
        result = audit(user, 'delivery.undo_accept', delivery, accepted_date=accepted.isoformat(), reason=reason)
        return {**result, 'receivables': _finish(user, project, delivery, '撤销验收', reason)}

    return _action(actor, key, 'delivery.undo_accept', delivery_id, data, accept_problems, execute)


def undo_finish(actor, key, delivery_id, data):
    def execute(user, project, delivery, reason):
        delivery.quantity = 0
        save(delivery, user)
        _status(user, project, 'delivering')
        result = audit(user, 'delivery.undo_finish', delivery, reason=reason)
        return {**result, 'receivables': _finish(user, project, delivery, '取消全部发完', reason)}

    return _action(actor, key, 'delivery.undo_finish', delivery_id, data, finish_problems, execute)


def _restore_shortages(user, delivery):
    """本批更新过的、以前批次的缺料遗留项，恢复到本批发货前的数量。"""
    log = AuditLog.objects.filter(operation='delivery.ship_open', resource=f'delivery:{delivery.pk}').first()
    for row in (log.detail.get('updated') or []) if log else []:
        punch = DeliveryPunchItem.objects.select_for_update().filter(pk=row['id']).first()
        if punch is None:
            continue
        punch.quantity, punch.required_quantity, punch.title = row['quantity'], row['required_quantity'], row['title']
        if punch.supplied_quantity:
            punch.supplied_quantity = row['quantity']
        save(punch, user)


def _reverse_direct(user, project, delivery, reason):
    slip, receipts = _direct_parts(delivery)
    if slip is None or not receipts:
        raise Conflict('找不到这一批直发的收货和出库记录，请联系管理员处理。')
    note = f'撤销直发 {delivery.code}：{reason}'[:400]
    mode, _, problems = slip_review(user, slip, slip_moves(slip))
    if problems:
        raise Conflict('不能撤销：' + '；'.join(problems))
    slip_back(user, project, slip, {'mode': mode, 'reason': note})
    orders = PurchaseOrder.objects.select_for_update().filter(
        pk__in={move.purchase_line.purchase_id for move in receipts}
    )
    for order in orders.order_by('pk'):
        order.project = project
        moves = [move for move in receipts if move.purchase_line.purchase_id == order.pk]
        modes, problems = receipt_review(user, order, moves)
        if problems:
            raise Conflict('不能撤销：' + '；'.join(problems))
        receipts_back(
            user, order, {'receipts': [{'id': pk, 'mode': row[0]} for pk, row in modes.items()], 'reason': note}
        )


def undo_ship(actor, key, delivery_id, data):
    def execute(user, project, delivery, reason):
        snapshot = {
            'quantity': delivery.quantity,
            'shipped_date': delivery.shipped_date.isoformat(),
            'materials': delivery.material_requirements,
            'signed_by': delivery.signed_by,
            'sign_document': delivery.sign_document_id,
        }
        _restore_shortages(user, delivery)
        punches = list(_punches(delivery).select_for_update())
        for punch in punches:
            punch.soft_delete(user)
        for task in delivery.tasks.select_for_update().exclude(kind='service'):
            task.soft_delete(user)
        direct = delivery.direct
        # 签收单不再是凭证，可以换一份或删除。
        delivery.sign_document = None
        save(delivery, user)
        delivery.soft_delete(user)
        _status(user, project, 'delivering' if project.deliveries.exists() else 'active')
        if direct:
            _reverse_direct(user, project, delivery, reason)
        result = audit(
            user, 'delivery.undo_ship', delivery, reason=reason, punch_items=[p.title for p in punches], **snapshot
        )
        return {**result, 'receivables': _finish(user, project, delivery, '撤销发货', reason)}

    return _action(actor, key, 'delivery.undo_ship', delivery_id, data, ship_problems, execute)


def edit_punch(actor, key, delivery_id, item_id, data, *, remove=False):
    """改整改项的内容、负责人和期限，或删除登错的整改项。随发货自动登记的遗留项内容由系统生成，只能改负责人、期限和说明。"""
    from apps.core.permissions import PRODUCTION_MANAGERS

    from .common import day, identity
    from .delivery_ledger import punch_owner

    source = lookup(Delivery, delivery_id)

    def execute(user, project):
        fields(data, {'reason'} if remove else {'stage', 'title', 'owner', 'note', 'due_date'})
        if project.status in {'closed', 'cancelled'}:
            raise Conflict('项目已结项或取消，请先重新打开项目。')
        item = get_object_or_404(DeliveryPunchItem.objects.select_for_update(), pk=identity(item_id), delivery=source)
        linked = item.item_id or item.task_id
        if remove:
            if linked:
                raise Conflict('这是带遗留发货时自动登记的，不能删除；处理好后关闭，发货登记错了请撤销发货。')
            reason = text(data, 'reason', maximum=400)
            item.soft_delete(user)
            return audit(user, 'delivery.punch_remove', item, title=item.title, reason=reason)
        before = {'title': item.title, 'owner': item.owner_id, 'due_date': str(item.due_date or ''), 'note': item.note}
        if 'title' in data and data['title'] != item.title:
            if linked:
                raise ValidationError({'title': '自动登记的遗留项不能改内容。'})
            item.title = text(data, 'title', maximum=200)
        if 'stage' in data:
            if data['stage'] not in DeliveryPunchItem.Stage.values:
                raise ValidationError({'stage': '请选择出厂预验收 (FAT) 或现场终验收 (SAT)。'})
            item.stage = data['stage']
        if 'owner' in data:
            item.owner = punch_owner(project, data)
        if 'note' in data:
            item.note = text(data, 'note', default='', maximum=500)
        if 'due_date' in data:
            item.due_date = day(data, 'due_date', optional=True)
        if linked and not (item.owner_id and item.due_date):
            raise ValidationError({'owner': '带遗留发货的事项要有负责人和期限。'})
        item.updated_at = timezone.now()
        save(item, user)
        return audit(user, 'delivery.punch_edit', item, before=before)

    return project_action(
        actor,
        key,
        'delivery.punch_remove' if remove else 'delivery.punch_edit',
        source.project_id,
        {'delivery': source.pk, 'item': item_id, 'data': data},
        PRODUCTION_MANAGERS,
        execute,
    )
