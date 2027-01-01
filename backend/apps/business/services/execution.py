from datetime import timedelta
from decimal import ROUND_CEILING, Decimal

from dateutil.relativedelta import relativedelta
from django.db.models import (
    Count,
    DecimalField,
    Exists,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    prefetch_related_objects,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import (
    ADMIN,
    ALL_ROLES,
    GLOBAL_PROJECT_ROLES,
    MANAGERS,
    MONEY_READERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    PRODUCTION_TASK_KINDS,
    PURCHASE_APPROVERS,
    PURCHASE_READERS,
    has_role,
    project_allowed,
    require_project,
    roles,
    task_management_roles,
)

from ..models import BOMLine, Delivery, DeliveryPunchItem, Entry, PurchaseOrder, StockMove, Task, TimeEntry
from ..task_milestones import AUTOMATIC, DEFINITIONS, PHASES, PRE_SHIPMENT, TRADE_NODES, TRADE_PHASES
from . import buy_kinds
from .bom import issued_by_item
from .common import (
    ZERO,
    audit,
    day,
    event_date,
    fields,
    identity,
    integer,
    lookup,
    number,
    project_action,
    rounded,
    save,
    state,
    text,
)
from .finance import balance, split_balance
from .rules import check, enforce, public
from .task_supervision import can_confirm_task, default_discipline, discipline_value, notify_task, require_confirmation

STAGES = ('design', 'assembly', 'test')
OPEN_PROJECT = {'active', 'delivering', 'warranty'}
# 生产与现场执行类任务（装配、调试、安装、售后、现场调试）允许直接选在职车间成员（纯 member 角色），
# 无需逐个项目先找项目经理编辑成员；指派或记工时后自动加入项目成员，不扩大其他岗位写入权限。
WORKSHOP_TASK_KINDS = (*PRODUCTION_TASK_KINDS, 'site')


def is_workshop_task(kind, discipline=''):
    return kind in WORKSHOP_TASK_KINDS or discipline == 'production'


def is_workshop_member(user):
    return bool(getattr(user, 'is_active', False)) and roles(user) == {'member'}


def ensure_workshop_members(project, people, *, workshop_open=False):
    """生产/现场类任务选中尚未加入项目的纯普通成员时，自动将其加入本项目成员并返回新增人员列表。"""
    if not workshop_open:
        return []
    existing = set(project.members.values_list('pk', flat=True))
    existing.add(project.manager_id)
    to_add = [person for person in people if person.pk not in existing and is_workshop_member(person)]
    if not to_add:
        return []
    project.members.add(*to_add)
    cache = getattr(project, '_prefetched_objects_cache', None)
    if cache is not None:
        cache.pop('members', None)
    return to_add


def with_task_flags(queryset):
    """Annotate the project facts TaskSerializer needs, so listing N tasks costs no extra query.

    是否已发货、已发货批次数和首批发货时间由原交付记录投影；不注解的话序列化每行都要反查一次。
    """
    times = TimeEntry.objects.filter(task=OuterRef('pk')).order_by().values('task')
    deliveries = Delivery.objects.filter(project=OuterRef('project_id')).order_by().values('project')
    return queryset.annotate(
        logged_hours=Coalesce(
            Subquery(times.annotate(total=Sum('hours')).values('total')),
            Value(ZERO),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        ),
        time_entry_count=Coalesce(Subquery(times.annotate(total=Count('pk')).values('total')), Value(0)),
        # 为空即项目尚未发货；是否已登记工时看 time_entry_count，不再各开一个子查询。
        project_first_shipped_at=Subquery(
            Delivery.objects.filter(project=OuterRef('project_id')).order_by('created_at').values('created_at')[:1]
        ),
        project_delivery_count=Coalesce(Subquery(deliveries.annotate(total=Count('pk')).values('total')), Value(0)),
        task_has_moves=Exists(StockMove.objects.filter(task=OuterRef('pk'))),
    )


def stage_cancel_block(task):
    """已有交付时阶段任务是否还能取消；返回拒绝原因，None 表示可以取消。

    首批发货前已存在的通用阶段任务是已发货批次的生产依据，已完成或已登记工时、领料的任务是已发生的事实，
    都必须保留。归属尚未发货的后续批次（batch_no > 已发批次数）或首批发货后新建且尚未开工的任务取消后
    不影响任何已发生事实，否则它会让下一批发货永远卡在「请先完成所有阶段任务」。列表行由 with_task_flags 预先注解。
    """
    if hasattr(task, 'project_first_shipped_at'):
        first_shipped_at = task.project_first_shipped_at
        delivery_count = getattr(task, 'project_delivery_count', 0)
        has_work = task.time_entry_count > 0 or task.task_has_moves
    else:
        first_shipped_at = task.project.deliveries.aggregate(first=Min('created_at'))['first']
        delivery_count = task.project.deliveries.count()
        has_work = task.time_entries.exists() or StockMove.objects.filter(task=task).exists()
    if first_shipped_at is None:
        return None
    future_batch = task.batch_no is not None and task.batch_no > delivery_count
    if not future_batch and task.created_at <= first_shipped_at:
        return '已有交付，首批发货前的生产阶段任务是已发货批次的依据，不能取消。'
    if task.status != 'open' or task.started_date or has_work:
        return '此阶段任务已开工、已完成或已登记工时、领料，不能取消；请完成该任务后再安排后续发货。'
    return None


def is_project_participant(project, user, *, workshop_open=False):
    """判断启用的账号是否可作为本项目任务执行人、交付负责人、整改负责人或工时归属人。

    已明确列为本项目负责人或项目成员的在职员工（含销售经理、人事行政等协作岗位）均可被派工与记工时；
    跨项目全局作业岗位（管理员、总经理、采购、仓管、财务）无需重复加入成员即可参与；
    生产/现场类任务在 workshop_open=True 时额外放行在职纯普通成员（车间装配/接线员），选中后自动入组。
    此判定仅用于项目内指派校验，不扩大原岗位的接口访问权限。
    """
    if not getattr(user, 'is_active', False):
        return False
    if project.manager_id == user.pk:
        return True
    members = getattr(project, '_prefetched_objects_cache', {}).get('members')
    in_members = (
        any(member.pk == user.pk for member in members)
        if members is not None
        else project.members.filter(pk=user.pk).exists()
    )
    if in_members:
        return True
    if has_role(user, GLOBAL_PROJECT_ROLES & OPERATION_ROLES):
        return True
    return workshop_open and is_workshop_member(user)


def participant(project, user, key='assignee', *, workshop_open=False):
    """校验被指派人是否属于该项目。

    直接冒泡 require_project 的「无权访问此项目」会让操作者以为是自己权限不足，
    实际被拒的是所选人员；这里按字段报错，说清是谁、该怎么办。
    """
    if not is_project_participant(project, user, workshop_open=workshop_open):
        raise ValidationError(
            {key: f'{user.display_name or user.username} 不是该项目的负责人或成员，请先在项目中加入此人再指派。'}
        )
    return user


def assignee(
    project,
    value,
    key='assignee',
    missing='所选人员不存在或已停用，请重新选择。',
    *,
    workshop_open=False,
):
    """单个被指派人（执行人、发货时的安装/验收负责人）：不存在或已停用按字段报 400，不是 404。"""
    person = User.objects.filter(pk=identity(value, key), is_active=True).first()
    if person is None:
        raise ValidationError({key: missing})
    return participant(project, person, key, workshop_open=workshop_open)


def assigned_people(project, data, task=None, *, workshop_open=False):
    if 'assignees' in data:
        if 'assignee' in data:
            raise ValidationError({'assignees': '请只提交多人执行人列表，不要同时提交旧版单执行人字段。'})
        values = data['assignees']
        if not isinstance(values, list) or not 1 <= len(values) <= 500:
            raise ValidationError({'assignees': '请至少选择一名执行人，最多500人。'})
        ids = [identity(value, 'assignees') for value in values]
        if len(set(ids)) != len(ids):
            raise ValidationError({'assignees': '执行人不能重复选择。'})
        people = User.objects.filter(pk__in=ids, is_active=True).in_bulk()
        if len(people) != len(ids):
            raise ValidationError({'assignees': '包含不存在或已停用的执行人，请重新选择。'})
        prefetch_related_objects([project], 'members')
        return [participant(project, people[pk], 'assignees', workshop_open=workshop_open) for pk in ids]
    if 'assignee' in data or task is None:
        return [assignee(project, data.get('assignee'), workshop_open=workshop_open)]
    if not task.co_assignees.exists():
        return [
            assignee(
                project,
                task.assignee_id,
                missing='原执行人已停用，请重新选择执行人。',
                workshop_open=workshop_open,
            )
        ]
    return assigned_people(
        project,
        {'assignees': [person.pk for person in task.assigned_people()]},
        workshop_open=workshop_open,
    )


def save_new_task(user, values):
    additional = values.pop('co_assignees', [])
    task = save(Task(**values), user)
    if additional:
        task.co_assignees.set(additional)
    added = ensure_workshop_members(
        task.project, task.assigned_people(), workshop_open=is_workshop_task(task.kind, task.discipline)
    )
    if added:
        audit(
            user,
            'project.workshop_members',
            task.project,
            task=task.pk,
            members=[person.pk for person in added],
            reason='生产任务派工自动加入车间成员',
        )
    notify_task(user, task, '新任务已分配', include_assignees=True)
    return task


def batch_scope_filter(project, *, batch_no=None, final=False):
    """本批发货应校验的任务范围：通用任务（batch_no 为空）及归属当前/更早批次的任务；最后一批须全部完成。"""
    if final:
        return Q()
    target = batch_no if batch_no is not None else (project.deliveries.count() + 1)
    return Q(batch_no__isnull=True) | Q(batch_no__lte=target)


def stage_check(project, kind, *, batch_no=None, final=False):
    """发货前一个生产阶段是否完成：已取消的不计，必须至少有一项且本批范围全部完成。"""
    tasks = (
        project.tasks.filter(kind=kind)
        .exclude(status='cancelled')
        .filter(batch_scope_filter(project, batch_no=batch_no, final=final))
    )
    total, done = tasks.count(), tasks.filter(status='done').count()
    label = dict(PHASES)[kind]
    if not total:
        return check(
            f'stage_{kind}',
            False,
            label,
            f'尚未建立{label}任务',
            target={'tab': 'tasks', 'phase': kind},
            message=f'尚未建立{label}任务，请先安排并完成{label}任务再登记发货。',
        )
    return check(
        f'stage_{kind}',
        done == total,
        label,
        f'已完成 {done} / {total}',
        target={'tab': 'tasks', 'phase': kind},
        message=f'请先完成所有{label}任务（还有 {total - done} 项未完成）。',
    )


def follow_up_check(project, *, batch_no=None, final=False):
    """采购跟进、客户预验收和整改等发货前跟进任务；由实际业务同步的汇总节点不计。"""
    pending = list(
        project.tasks.filter(kind__in=['purchase', 'shipping'], status='open')
        .exclude(milestone__in=AUTOMATIC)
        .filter(batch_scope_filter(project, batch_no=batch_no, final=final))
        .order_by('pk')
        .values_list('kind', 'title')
    )
    names = '、'.join(title for _, title in pending[:4]) + ('等' if len(pending) > 4 else '')
    return check(
        'follow_up',
        not pending,
        '采购跟进、客户预验收与整改',
        f'还有 {len(pending)} 项未完成：{names}' if pending else '没有未完成的跟进任务',
        target={'tab': 'tasks', 'phase': 'shipping' if any(kind == 'shipping' for kind, _ in pending) else 'purchase'},
        message='请先完成已安排的采购跟进、客户预验收和整改任务，再登记发货。',
    )


def shipped_quantity(project):
    return project.deliveries.aggregate(total=Sum('quantity'))['total'] or 0


def bom_totals(project):
    return list(project.bom_lines.values('item_id').annotate(total=Sum('quantity')))


def proportional_plan(project, bom, shipped, qty, previous):
    """同配置项目不填配套清单时，本批按设备数量比例配套（向上取整到 0.001）。"""
    plan = {}
    for line in bom:
        target = (line['total'] * Decimal(shipped + qty) / project.equipment_quantity).quantize(
            Decimal('0.001'), rounding=ROUND_CEILING
        )
        plan[line['item_id']] = max(ZERO, target - previous.get(line['item_id'], ZERO))
    return plan


def default_plan(project, bom, shipped, qty, previous):
    """不填配套清单时的本批计划；多单元项目分批发货必须填清单，返回 None。"""
    if len({line.assembly_unit for line in project.bom_lines.all() if line.assembly_unit}) > 1:
        if shipped + qty < project.equipment_quantity:
            return None
        return {line['item_id']: line['total'] - previous.get(line['item_id'], ZERO) for line in bom}
    return proportional_plan(project, bom, shipped, qty, previous)


def material_problem(line, previous, planned, final, issued):
    """一条 BOM 物料的累计配套是否成立；返回拒绝原因，None 表示成立。发货与推进检查共用。

    issued 为 bom.issued_by_item 一次读出的本项目各物料已领量。
    """
    required = previous.get(line['item_id'], ZERO) + planned.get(line['item_id'], ZERO)
    if required > line['total']:
        return '累计交付配套数量超过BOM，请先核对清单或完成设计变更。'
    if final and required < line['total']:
        return '最后一批交付必须覆盖剩余BOM配套物料，请补齐清单。'
    if issued[line['item_id']] < required:
        return '累计领料不足以支持本批交付，请到库存完成领料。'
    return None


def completed_stage(project, kind, *, batch_no=None, final=False):
    enforce([stage_check(project, kind, batch_no=batch_no, final=final)])


def ship_checks(project):
    """登记发货前与本次填写无关的条件，顺序与发货时的校验一致。

    领料只能按「最少发 1 台」核算：同配置项目按比例、最后一台须覆盖剩余 BOM；多单元项目的本批清单
    在发货时才填写，此时只作提示。发货时服务端仍按实际填写内容逐项复核。
    """
    if project.is_trade:
        from .trade import ship_checks as trade_checks

        return trade_checks(project)
    shipped = shipped_quantity(project)
    remaining = project.equipment_quantity - shipped
    next_batch = project.deliveries.count() + 1
    final = remaining <= 1
    items = [stage_check(project, stage, batch_no=next_batch, final=final) for stage in STAGES]
    items.append(follow_up_check(project, batch_no=next_batch, final=final))
    items.append(
        check(
            'quantity',
            remaining >= 1,
            '剩余待发设备',
            f'已发货 {shipped} / {project.equipment_quantity} 台'
            + (f'，还可发 {remaining} 台' if remaining > 0 else ''),
            target={'tab': 'deliveries'},
            message='本次交付数量超过项目设备剩余数量。',
        )
    )
    bom = bom_totals(project)
    items.append(
        check(
            'bom',
            bool(bom),
            '设备 BOM',
            f'已登记 {len(bom)} 种物料' if bom else '尚未登记 BOM',
            target={'tab': 'bom'},
            message='请先登记设备 BOM 并完成领料。',
        )
    )
    if bom and remaining >= 1:
        previous = delivered_materials(project)
        final = remaining == 1
        multi_unit = len({line.assembly_unit for line in project.bom_lines.all() if line.assembly_unit}) > 1
        if multi_unit and not final:
            items.append(
                check(
                    'materials',
                    True,
                    '本批配套领料',
                    '多单元项目在发货时填写本批配套清单，系统按清单核对累计领料',
                    blocking=False,
                    target={'tab': 'bom'},
                )
            )
        else:
            planned = (
                {line['item_id']: line['total'] - previous.get(line['item_id'], ZERO) for line in bom}
                if multi_unit
                else proportional_plan(project, bom, shipped, 1, previous)
            )
            issued = issued_by_item(project, [line['item_id'] for line in bom])
            short = [line for line in bom if material_problem(line, previous, planned, final, issued)]
            items.append(
                check(
                    'materials',
                    not short,
                    '本批配套领料',
                    (f'按发 1 台核算，还有 {len(short)} 种物料领料不足' if short else '按发 1 台核算，领料已满足')
                    + ('（最后一台须覆盖剩余 BOM）' if final else ''),
                    target={'tab': 'bom'},
                    message='累计领料不足以支持本批交付，请到库存完成领料。',
                )
            )
    return items


def receivable_rows(project):
    """本项目未收的应收节点（按到期日），含是否已逾期；只读。调用方负责先判断金额可见性。"""
    today = timezone.localdate()
    rows = []
    for entry in project.entries.filter(kind='receivable', cancelled=False).order_by('due_date', 'pk'):
        part = split_balance(entry, today)
        if part.get('receivable'):
            rows.append(
                {
                    'entry': entry.pk,
                    'title': entry.title or '收款节点',
                    'outstanding': str(part['receivable']),
                    'due_date': entry.due_date.isoformat(),
                    'overdue': bool(part.get('overdue_receivable')),
                    'awaiting': entry.get_trigger_display() if entry.awaiting_trigger else '',
                }
            )
    return rows


def receivable_line(row):
    if row.get('awaiting'):
        return (
            f'{row["title"]} ¥{Decimal(row["outstanding"]):,.2f}（待{row["awaiting"]}后起算，预计 {row["due_date"]}）'
        )
    return f'{row["title"]} ¥{Decimal(row["outstanding"]):,.2f}（{"已逾期，" if row["overdue"] else ""}到期 {row["due_date"]}）'


def receivable_check(project):
    """发货时提示应收状态：只读取款项余额，不阻断发货。逐个列出未收节点，逾期的标明。"""
    rows = receivable_rows(project)
    overdue = [row for row in rows if row['overdue']]
    if not rows:
        detail = '应收款项已结清或尚无应收'
    else:
        total = sum((Decimal(row['outstanding']) for row in rows), ZERO)
        detail = f'未收 {len(rows)} 笔，共 ¥{total:,.2f}'
        if overdue:
            amount = sum((Decimal(row['outstanding']) for row in overdue), ZERO)
            detail += f'；其中已逾期 {len(overdue)} 笔 ¥{amount:,.2f}'
        detail += '：' + '；'.join(receivable_line(row) for row in rows)
    return check('receivable', not overdue, '应收状态', detail, blocking=False, target={'tab': 'finance'})


def install_ready(delivery):
    """本批安装任务是否都已点完成（验收时未完成的会一并完成）。"""
    installs = delivery.tasks.filter(kind='install')
    return installs.exists() and not installs.exclude(status='done').exists()


def acceptance_checks(project):
    """交付中项目的批次进度：未点完成的安装任务随验收一并完成，安装一项只提示。"""
    pending = list(project.deliveries.filter(accepted_date__isnull=True).order_by('shipped_date', 'pk'))
    installing = [delivery for delivery in pending if not install_ready(delivery)]
    total = project.deliveries.count()
    return [
        # 未完成的安装任务会在验收时一并完成，这里只提示、不拦截验收。
        check(
            'install',
            not installing,
            '批次安装',
            f'{len(installing)} 批安装任务未点完成，验收时将一并完成' if installing else '已发货批次的安装任务均已完成',
            blocking=False,
            target={'tab': 'tasks', 'phase': 'site'},
        ),
        check(
            'acceptance',
            not pending,
            '客户验收',
            f'已验收 {total - len(pending)} / {total} 批',
            target={'tab': 'deliveries'},
        ),
        punch_check(project, blocking=False),
    ]


def punch_check(project, *, blocking=True):
    """整改与遗留项：不影响客户验收，但没有关完不能结项。"""
    left = DeliveryPunchItem.objects.filter(delivery__project=project, status='open').count()
    return check(
        'punch_items',
        not left,
        '整改与遗留项',
        f'还有 {left} 项没有关闭' if left else '没有未关闭的整改或遗留项',
        blocking=blocking,
        target={'tab': 'deliveries'},
        message=f'还有 {left} 项整改或遗留没有关闭，请在发货记录的「整改与遗留清单」处理后再结项。',
    )


def pending_sale_checks(project):
    if not project.pending_sale_id:
        return []
    message = '项目已关联待签销售单，请由销售签约或先解除关联。'
    return [check('pending_sale', False, '待签销售单', message, message=message)]


def close_checks(project, *, lock=False):
    """结项条件，顺序与结项校验一致；lock 只在实际结项时锁款项行。"""
    open_tasks = project.tasks.filter(status='open').count()
    shipped = shipped_quantity(project)
    unaccepted = project.deliveries.filter(accepted_date__isnull=True).count()
    purchases = project.purchases.exclude(status__in=['received', 'cancelled']).count()
    entries = project.entries.select_for_update() if lock else project.entries.all()
    unsettled = sum(balance(entry) != 0 for entry in entries)
    # 结项后报销不能再核付入项目成本：待审核、待核付的报销须先办结，不让员工的钱卡在已结项目上。
    claims = project.expense_claims.filter(status__in=['submitted', 'approved']).count()
    checks = pending_sale_checks(project) + [
        check(
            'tasks',
            not open_tasks,
            '任务全部完成或取消',
            f'还有 {open_tasks} 项未完成' if open_tasks else '全部任务已结束',
            target={'tab': 'tasks', 'attention': 'open-tasks'},
            message='项目还有未完成任务。',
        ),
        check(
            'deliveries',
            shipped == project.equipment_quantity and not unaccepted,
            '全部设备交付验收',
            f'已发货 {shipped} / {project.equipment_quantity} 台' + (f'，{unaccepted} 批待验收' if unaccepted else ''),
            target={'tab': 'deliveries'},
            message='项目尚未全部交付验收。',
        ),
        punch_check(project),
        check(
            'purchases',
            not purchases,
            '采购全部收货或取消',
            f'还有 {purchases} 单未处理完成' if purchases else '采购均已收货或取消',
            target={'tab': 'purchases'},
            message='项目还有未处理完成的采购。',
        ),
        check(
            'entries',
            not unsettled,
            '款项全部结清',
            f'还有 {unsettled} 笔未结清或待退款' if unsettled else '款项均已结清',
            target={'tab': 'finance'},
            message='项目还有未结清款项或待退款。',
        ),
        check(
            'expense_claims',
            not claims,
            '报销全部办结',
            f'还有 {claims} 张报销待审核或待核付' if claims else '没有在途报销',
            target={'tab': 'finance'},
            message='项目还有待审核或待核付的报销，请先审批、核付或驳回。',
        ),
    ]

    if not project.requires_delivery:
        checks = [item for item in checks if item['key'] not in {'deliveries', 'punch_items'}]
    return checks


def readiness(user, project):
    """项目推进检查（只读）：发货、验收、结项、取消前还差什么。规则与各动作共用同一组检查函数。"""
    require_project(user, project, MANAGERS)
    result = {'status': project.status, 'ship': [], 'accept': [], 'close': [], 'cancel': []}
    if project.status in {'draft', 'quoted', 'active'}:
        from .corrections import cancel_checks

        result['cancel'] = cancel_checks(project)
    if (
        project.requires_delivery
        and project.status in {'active', 'delivering'}
        and shipped_quantity(project) < project.equipment_quantity
    ):
        result['ship'] = ship_checks(project)
        if project.is_trade:
            from .trade import goods

            result['goods'] = goods(user, project)
        else:
            from .open_items import preview

            result['open_items'] = preview(project, result['ship'])
        if project_allowed(user, project, MONEY_READERS):
            result['ship'].append(receivable_check(project))
        from .boss_approval import is_boss, shipment_state

        # 有逾期款要总经理放行：needed 时页面给出申请入口；总经理本人登记不用申请。
        result['release'] = '' if is_boss(user) else shipment_state(project)
    if project.status == 'delivering':
        result['accept'] = acceptance_checks(project)
    if project.status == ('warranty' if project.requires_delivery else 'active'):
        result['close'] = close_checks(project)
        from .banking import check_close

        # 对账与银行款项沿用结项时的同一函数；只读检查不锁账户或流水，不会排在导入之后等待。
        try:
            check_close(project, lock=False)
            result['close'].append(
                check(
                    'banking', True, '对账单与银行款项', '没有待确认对账单或未匹配的银行款项', target={'tab': 'finance'}
                )
            )
        except Conflict as error:
            result['close'].append(
                check('banking', False, '对账单与银行款项', str(error.detail), target={'tab': 'finance'})
            )
    for key in ('ship', 'accept', 'close', 'cancel'):
        result[key] = public(result[key])
    return result


def attention(user, project):
    """项目待办计数（只读）：一次聚合任务、缺料与按岗位授权的采购计数，口径与各列表及 BOM 需求一致。"""
    require_project(user, project, OPERATION_ROLES)
    from . import bom
    from .deletions import visible_rows

    task_counts = visible_rows(Task.objects.filter(project=project, status='open')).aggregate(
        tasks=Count('id'),
        acceptance=Count('id', filter=Q(kind='acceptance')),
    )
    lines = bom.demand(project)
    if project.status in {'closed', 'cancelled'}:
        visible = set(visible_rows(BOMLine.objects.filter(project=project)).values_list('pk', flat=True))
        lines = [line for line in lines if line['bom_line'] in visible]
    result = {
        'tasks': task_counts['tasks'] or 0,
        'shortage': sum(1 for line in lines if Decimal(str(line['shortage'])) > ZERO),
        'acceptance': task_counts['acceptance'] or 0,
    }
    can_read_purchases = project_allowed(user, project, PURCHASE_READERS)
    can_approve_purchases = project_allowed(user, project, PURCHASE_APPROVERS)
    if can_read_purchases or can_approve_purchases:
        po_counts = visible_rows(buy_kinds.scope(user, PurchaseOrder.objects.filter(project=project))).aggregate(
            drafts=Count('id', filter=Q(status='draft')),
            approvals=Count('id', filter=Q(status='submitted')),
            receipts=Count('id', filter=Q(status='approved')),
            partial=Count('id', filter=Q(status='partial')),
        )
        if can_read_purchases:
            result['drafts'] = po_counts['drafts'] or 0
            result['receipts'] = po_counts['receipts'] or 0
            result['partial'] = po_counts['partial'] or 0
        if can_approve_purchases:
            result['approvals'] = po_counts['approvals'] or 0
    return result


def batch_no_value(data, kind):
    raw = data.get('batch_no')
    if raw in (None, ''):
        return None
    if kind not in PRE_SHIPMENT:
        raise ValidationError({'batch_no': '仅发货前阶段（设计、采购、装配、调试、发货）任务支持设置计划交付批次。'})
    return integer({'batch_no': raw}, 'batch_no', None, minimum=1, maximum=99)


def task_values(project, data):
    fields(
        data,
        {
            'project',
            'kind',
            'milestone',
            'title',
            'description',
            'assignee',
            'assignees',
            'due_date',
            'discipline',
            'batch_no',
        },
    )
    kind = text(data, 'kind', maximum=20)
    if kind not in dict(PHASES):
        raise ValidationError(
            {'kind': '请选择设计、采购、装配、调试、发货或客户终验收阶段。批次安装和验收仍随交付创建。'}
        )
    if not project.requires_delivery and (kind in {'shipping', 'site'} or data.get('batch_no') not in (None, '')):
        raise ValidationError({'kind': '当前项目无需交付，请选择设计、采购、装配或调试阶段并留空交付批次。'})
    if project.is_trade and (kind not in TRADE_PHASES or data.get('batch_no') not in (None, '')):
        raise ValidationError({'kind': '代采购项目只安排采购、发货和客户签收任务，不设交付批次。'})
    milestone = text(data, 'milestone', default='', maximum=40)
    definition = DEFINITIONS.get(milestone)
    if milestone and (not definition or definition['kind'] != kind):
        raise ValidationError({'milestone': '里程碑节点与阶段不匹配，请重新选择。'})
    if project.is_trade and milestone and milestone not in TRADE_NODES:
        raise ValidationError({'milestone': '代采购项目没有这个节点，请选择采购到货、发货或客户签收节点。'})
    title = text(data, 'title', default='', maximum=150) or (definition['title'] if definition else '')
    if not title:
        raise ValidationError({'title': '自定义任务请填写任务名称，或选择里程碑节点。'})
    discipline = discipline_value(data, kind, milestone)
    people = assigned_people(project, data, workshop_open=is_workshop_task(kind, discipline))
    return {
        'project': project,
        'kind': kind,
        'milestone': milestone,
        'discipline': discipline,
        'title': title,
        'description': text(
            data, 'description', default=definition['description'] if definition else '', maximum=20000
        ),
        'assignee': people[0],
        'co_assignees': people[1:],
        'due_date': day(data, 'due_date', optional=True),
        'batch_no': batch_no_value(data, kind),
    }


def create_task(actor, key, data):
    def execute(user, project):
        state(project, {'active', 'delivering'})
        values = task_values(project, data)
        if (
            values['milestone']
            and project.tasks.filter(milestone=values['milestone']).exclude(status='cancelled').exists()
        ):
            raise Conflict('该里程碑节点已存在，请调整原任务，不要重复创建。')
        task = save_new_task(user, values)
        result = audit(user, 'task.create', task, assignees=[person.pk for person in task.assigned_people()])
        from .milestones import sync_milestones

        sync_milestones(user, project)
        return result

    return project_action(
        actor, key, 'task.create', data.get('project'), data, task_management_roles(data.get('kind')), execute
    )


def task_action(actor, key, operation, task_id, data, roles, execute, *, authorize_task=None):
    source = lookup(Task, task_id)

    def authorize(user, project):
        if authorize_task:
            task = get_object_or_404(Task.objects.select_for_update(), pk=source.pk, project=project)
            authorize_task(user, task)

    def perform(user, project):
        task = get_object_or_404(Task.objects.select_for_update(), pk=source.pk, project=project)
        state(project, OPEN_PROJECT | ({'closed'} if task.kind == 'service' else set()))
        return execute(user, project, task)

    return project_action(
        actor,
        key,
        operation,
        source.project_id,
        {'task': source.pk, 'data': data},
        roles,
        perform,
        authorize_action=authorize,
    )


def start_task(actor, key, task_id, data, *, amend=False):
    def authorize(user, task):
        require_confirmation(user, task)

    def execute(user, project, task):
        fields(data, {'reason', 'started_date', 'expected_started_date'} if amend else {'reason', 'started_date'})
        state(task, {'open', 'done'} if amend else {'open'})
        if task.kind == 'acceptance' or task.milestone in AUTOMATIC:
            raise Conflict('此节点由实际业务同步，请在具体执行任务记录开始日期。')
        if amend:
            if day(data, 'expected_started_date', optional=True) != task.started_date:
                raise Conflict('实际开始日期已被修改，请刷新后重新核对。')
        elif task.started_date:
            raise Conflict('任务已经开始；日期有误请由有权限的任务管理者更正。')
        # 开始是正向日常登记，说明选填并缺省为动作名；更正开始日期属于纠错，仍须写明原因。
        reason = text(data, 'reason') if amend else text(data, 'reason', default='') or '开始任务'
        previous = task.started_date
        task.started_date = task_start_date(task, data)
        task.started_at = task.started_at or timezone.now()
        save(task, user)
        return audit(
            user,
            'task.start-date' if amend else 'task.start',
            task,
            reason=reason,
            before=previous.isoformat() if previous else None,
            after=task.started_date.isoformat(),
        )

    return task_action(
        actor,
        key,
        'task.start-date' if amend else 'task.start',
        task_id,
        data,
        ALL_ROLES,
        execute,
        authorize_task=authorize,
    )


def task_start_date(task, data):
    value = event_date(data, 'started_date')
    if task.completed_date and value > task.completed_date:
        raise ValidationError({'started_date': '实际开始日期不能晚于实际完成日期。'})
    if task.delivery_id and value < task.delivery.shipped_date:
        raise ValidationError({'started_date': '实际开始日期不能早于本批发货日期。'})
    if task.service_date and value < task.service_date:
        raise ValidationError({'started_date': '实际开始日期不能早于售后发生日期。'})
    return value


def complete_task(actor, key, task_id, data):
    def authorize(user, task):
        require_confirmation(user, task)

    def execute(user, project, task):
        fields(data, {'reason', 'completed_date', 'started_date', 'hours', 'work'})
        state(task, {'open'})
        if task.kind == 'acceptance' or task.milestone in AUTOMATIC:
            raise Conflict('此节点由实际发货、安装或验收记录同步，请从对应业务办理，不能直接完成。')
        # 正常完成不需要「原因」：说明选填，缺省记为动作名，审计里仍有说明。
        reason = text(data, 'reason', default='') or '完成任务'
        # 完成时可顺带登记本人工时（选填），日期取实际完成日期，省去再打开一次「登记工时」。
        hours = data.get('hours')
        if hours in (None, '') and data.get('work'):
            raise ValidationError({'hours': '填写工作内容时请同时填写工时。'})
        if 'started_date' in data:
            if task.started_date:
                raise Conflict('任务已记录开始日期，请刷新；更正日期需由有权限的任务管理者处理。')
            task.started_date = task_start_date(task, data)
            task.started_at = timezone.now()
            audit(user, 'task.start', task, reason=reason, before=None, after=task.started_date.isoformat())
        task.completed_date = task_completion_date(task, data)
        task.status, task.completed_at = 'done', timezone.now()
        save(task, user)
        result = audit(user, 'task.complete', task, reason=reason, completed_date=task.completed_date.isoformat())
        from .open_items import task_done

        task_done(user, task)
        if hours not in (None, ''):
            time_data = {'hours': hours, 'date': task.completed_date.isoformat(), 'reason': data.get('work', '')}
            # 超过一天上限的合计工时（画图、安装、调试常做很多天）按实际开始至完成日期平均拆分到每天。
            if number(hours, 'hours', positive=True) > 24:
                if not task.started_date:
                    raise ValidationError(
                        {'hours': '超过 24 小时的合计工时须填写实际开始日期，按开始至完成日期拆分到每天。'}
                    )
                time_data['start_date'] = task.started_date.isoformat()
            result = {**result, 'time': record_time(user, project, task, time_data)}
        from .milestones import sync_milestones

        sync_milestones(user, project)
        return result

    return task_action(actor, key, 'task.complete', task_id, data, ALL_ROLES, execute, authorize_task=authorize)


def task_completion_date(task, data):
    # 旧客户端省略时以本次确认当天完成；历史记录不据提交时间倒推实际日期。
    value = event_date(data, 'completed_date') if 'completed_date' in data else timezone.localdate()
    if task.started_date and value < task.started_date:
        raise ValidationError({'completed_date': '实际完成日期不能早于实际开始日期。'})
    if task.delivery_id and value < task.delivery.shipped_date:
        raise ValidationError({'completed_date': '实际完成日期不能早于本批发货日期。'})
    if (
        task.kind == 'install'
        and task.delivery_id
        and task.delivery.accepted_date
        and value > task.delivery.accepted_date
    ):
        raise ValidationError({'completed_date': '实际完成日期不能晚于本批验收日期。'})
    if task.service_date and value < task.service_date:
        raise ValidationError({'completed_date': '实际完成日期不能早于售后发生日期。'})
    return value


def amend_task_completion(actor, key, task_id, data):
    def authorize(user, task):
        if not can_confirm_task(user, task):
            raise PermissionDenied('请由有权限的任务管理者补录或更正实际完成日期。')

    def execute(user, project, task):
        fields(data, {'reason', 'completed_date', 'expected_completed_date'})
        state(task, {'done'})
        if task.kind == 'acceptance' or task.milestone in AUTOMATIC:
            raise Conflict('此节点的实际完成日期由业务记录同步，请处理对应的发货、安装或验收记录。')
        expected = day(data, 'expected_completed_date', optional=True)
        if expected != task.completed_date:
            raise Conflict('实际完成日期已被修改，请刷新后重新核对。')
        reason = text(data, 'reason')
        previous = task.completed_date
        task.completed_date = task_completion_date(task, {'completed_date': data.get('completed_date')})
        save(task, user)
        result = audit(
            user,
            'task.completion-date',
            task,
            reason=reason,
            before=previous.isoformat() if previous else None,
            after=task.completed_date.isoformat(),
        )
        from .milestones import sync_milestones

        sync_milestones(user, project)
        return result

    return task_action(actor, key, 'task.completion-date', task_id, data, ALL_ROLES, execute, authorize_task=authorize)


def edit_task(actor, key, task_id, data):
    """只改任务名称和完成要求；执行人、日期和状态仍走各自的动作。权限与重新分配相同。"""
    source = lookup(Task, task_id)

    def execute(user, project, task):
        fields(data, {'title', 'description', 'reason'})
        state(task, {'open', 'done'})
        if task.milestone in AUTOMATIC:
            raise Conflict('此节点按实际发货、安装或验收记录同步，名称和要求不在这里修改。')
        title = text(data, 'title', default=task.title, maximum=150)
        if not title:
            raise ValidationError({'title': '请填写任务名称。'})
        description = text(data, 'description', default=task.description or '', maximum=20000)
        if title == task.title and description == (task.description or ''):
            raise ValidationError({'title': '任务名称和完成要求都没有修改。'})
        # 改动的是执行人据以交付的标准，属于纠错，必须写明原因并保留原文。
        reason = text(data, 'reason')
        before = {'title': task.title, 'description': task.description or ''}
        task.title, task.description = title, description
        save(task, user)
        notify_task(user, task, '任务名称或完成要求已调整')
        return audit(
            user, 'task.edit', task, reason=reason, before=before, after={'title': title, 'description': description}
        )

    return task_action(actor, key, 'task.edit', task_id, data, task_management_roles(source.kind), execute)


def reschedule_task(actor, key, task_id, data):
    """只改计划完成日期：权限与重新分配相同，执行人和专业不变；与重新分配里改日期一样必须写原因。"""
    source = lookup(Task, task_id)

    def execute(user, project, task):
        fields(data, {'due_date', 'reason'})
        state(task, {'open'})
        due_date = day(data, 'due_date')
        if due_date == task.due_date:
            raise ValidationError({'due_date': '新的计划完成日期与原日期相同。'})
        if task.delivery_id and task.kind in {'install', 'acceptance'} and due_date < task.delivery.shipped_date:
            raise ValidationError({'due_date': '安装或验收截止日期不能早于本批发货日期。'})
        reason = text(data, 'reason')
        previous = task.due_date
        task.due_date = due_date
        save(task, user)
        # 自动汇总节点只取交付、安装与验收事实，计划日期不影响，不必重算。
        notify_task(user, task, '任务计划完成日期已调整')
        return audit(
            user,
            'task.reschedule',
            task,
            reason=reason,
            previous_due_date=previous.isoformat() if previous else None,
            due_date=due_date.isoformat(),
        )

    return task_action(actor, key, 'task.reschedule', task_id, data, task_management_roles(source.kind), execute)


MAX_TIME_RANGE_DAYS = 62
MAX_TIME_BATCH_USERS = 50


def _time_target_ids(user, data):
    if 'users' in data:
        if 'user' in data:
            raise ValidationError({'users': '请只提交多人列表，不要同时提交单个人员字段。'})
        values = data['users']
        if not isinstance(values, list) or not 1 <= len(values) <= MAX_TIME_BATCH_USERS:
            raise ValidationError({'users': f'请选择 1 至 {MAX_TIME_BATCH_USERS} 名人员。'})
        ids = [identity(value, 'users') for value in values]
        if len(set(ids)) != len(ids):
            raise ValidationError({'users': '人员不能重复选择。'})
        return ids, 'users'
    return [identity(data.get('user', user.pk), 'user')], 'user'


def record_time(user, project, task, data):
    """登记单人或多人批量工时（单独登记或完成任务时顺带登记共用）；调用方已锁定项目和任务。"""
    if task.milestone in AUTOMATIC:
        raise Conflict('此节点是业务汇总，请在具体执行任务登记工时，避免重复计费。')
    person_ids, field_key = _time_target_ids(user, data)
    split_mode = data.get('split_mode') or 'split'
    if split_mode not in {'split', 'each'}:
        raise ValidationError({'split_mode': '请选择“总工时按人数平摊（split）”或“每人各计（each）”。'})
    # 按主键升序锁定人员，避免并发多人批量登记互相死锁，同时不阻塞审计外键检查。
    people_map = {
        person.pk: person
        for person in User.objects.select_for_update(no_key=True)
        .filter(pk__in=sorted(person_ids), is_active=True)
        .order_by('pk')
    }
    if len(people_map) != len(person_ids):
        if field_key == 'user':
            get_object_or_404(User.objects.none())
        raise ValidationError({'users': '包含不存在或已停用的人员，请重新选择。'})
    people = [people_map[pk] for pk in person_ids]
    user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
    require_project(user, project, ALL_ROLES)
    require_confirmation(user, task)
    workshop_open = is_workshop_task(task.kind, task.discipline)
    prefetch_related_objects([project], 'members')
    for person in people:
        participant(project, person, field_key, workshop_open=workshop_open)
    date = event_date(data)
    # 画图、安装、调试常连续做很多天：给了开始日期就把合计工时按天平均拆到开始至结束（date）的每一天，
    # 每天仍各自校验 24 小时上限和锁账，成本按各天及每人各自时薪入账。
    start = event_date(data, 'start_date') if data.get('start_date') not in (None, '') else date
    if start > date:
        raise ValidationError({'start_date': '开始日期不能晚于结束日期。'})
    days = (date - start).days + 1
    if days > MAX_TIME_RANGE_DAYS:
        raise ValidationError({'start_date': f'一次最多按 {MAX_TIME_RANGE_DAYS} 天拆分登记，请分段登记。'})
    hours = number(data.get('hours'), 'hours', positive=True)
    total_cents = int((hours * 100).to_integral_value())
    n_people = len(people)
    if split_mode == 'split':
        if total_cents < n_people * days:
            raise ValidationError(
                {'hours': f'合计工时至少为 {n_people * days * Decimal("0.01")} 小时（每人每天至少 0.01 小时）。'}
            )
        # 按分先平摊到每人，再平摊到每天；余数逐份补 0.01，确保多人多天合计与填写值完全一致。
        person_cents = [total_cents // n_people + (1 if idx < total_cents % n_people else 0) for idx in range(n_people)]
        grand_total = hours
    else:
        if total_cents < days:
            raise ValidationError({'hours': f'合计工时至少为 {days * Decimal("0.01")} 小时（每天至少 0.01 小时）。'})
        person_cents = [total_cents] * n_people
        grand_total = hours * n_people
    reason = text(data, 'reason', default='') or '登记工时'
    entries = []
    receipt = None
    for person, p_cents in zip(people, person_cents, strict=True):
        shares = [Decimal(p_cents // days + (1 if idx < p_cents % days else 0)) / 100 for idx in range(days)]
        person_label = person.display_name or person.username
        for idx, share in enumerate(shares):
            when = start + timedelta(days=idx)
            recorded = TimeEntry.objects.filter(user=person, date=when).aggregate(total=Sum('hours'))['total'] or ZERO
            if recorded + share > 24:
                raise Conflict(
                    f'同一人员每天的净工时不能超过 24 小时（{person_label} {when.isoformat()} 已有 {recorded} 小时，本次将增 {share} 小时）。'
                )
            entry = save(
                TimeEntry(
                    task=task,
                    user=person,
                    date=when,
                    hours=share,
                    hourly_cost=person.hourly_cost,
                    cost=rounded(share * person.hourly_cost),
                    # 工作内容选填，缺省记为动作名；更正、冲销工时仍须写明原因。
                    reason=reason,
                ),
                user,
            )
            receipt = audit(user, 'time.create', entry)
            entries.append(entry)
    added = ensure_workshop_members(project, people, workshop_open=workshop_open)
    if added:
        audit(
            user,
            'project.workshop_members',
            project,
            task=task.pk,
            members=[person.pk for person in added],
            reason='生产任务登记工时自动加入车间成员',
        )
    names = [person.display_name or person.username for person in people]
    result = {
        **(receipt if len(entries) == 1 else {'id': entries[0].pk, 'entries': [entry.pk for entry in entries]}),
        'task': task.pk,
        'hours': str(grand_total),
        'date': date.isoformat() if days == 1 else f'{start.isoformat()} 至 {date.isoformat()}（{days} 天）',
        'user_name': '、'.join(names),
    }
    if n_people > 1:
        result['people_count'] = n_people
        result['split_mode'] = split_mode
        result['per_person_hours'] = str(hours) if split_mode == 'each' else str(rounded(hours / n_people))
    if added:
        result['auto_added_members'] = [person.display_name or person.username for person in added]
    return result


def log_time(actor, key, task_id, data):
    def authorize(user, task):
        require_confirmation(user, task)

    def execute(user, project, task):
        fields(data, {'user', 'users', 'split_mode', 'date', 'start_date', 'hours', 'reason'})
        if task.milestone in AUTOMATIC:
            raise Conflict('此节点是业务汇总，请在具体执行任务登记工时，避免重复计费。')
        state(task, {'open', 'done'})
        return record_time(user, project, task, data)

    return task_action(actor, key, 'time.create', task_id, data, ALL_ROLES, execute, authorize_task=authorize)


def amend_time(actor, key, entry_id, data):
    original = lookup(TimeEntry, entry_id)

    def authorize(user, task):
        require_confirmation(user, task)

    def execute(user, project, task):
        fields(data, {'hours', 'date', 'reason', 'verified_hourly_cost'})
        person = User.objects.select_for_update(no_key=True).get(pk=original.user_id)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_project(user, project, ALL_ROLES)
        authorize(user, task)
        source = get_object_or_404(TimeEntry.objects.select_for_update(), pk=original.pk, task=task)
        if source.reversal_of_id or source.hours <= 0 or TimeEntry.objects.filter(reversal_of=source).exists():
            raise Conflict('此工时已经更正，不能重复更正原记录。')
        hours = number(data.get('hours'), 'hours')
        if hours > 24:
            raise ValidationError({'hours': '工时不能超过 24 小时。'})
        date = event_date(data)
        recorded = TimeEntry.objects.filter(user=person, date=date).aggregate(total=Sum('hours'))['total'] or ZERO
        if recorded - (source.hours if source.date == date else ZERO) + hours > 24:
            raise Conflict('更正后同一人员当天净工时超过 24 小时。')
        reason = text(data, 'reason')
        rate = source.hourly_cost
        if data.get('verified_hourly_cost') not in (None, ''):
            if not has_role(user, ADMIN):
                raise PermissionDenied('只有管理员核实历史人工标准后才能补正零费率。')
            if rate or source.cost or date != source.date or hours != source.hours:
                raise Conflict('仅可补正零费率记录，不能同时改变工时或日期。')
            rate = number(data['verified_hourly_cost'], 'verified_hourly_cost', positive=True)
            if rate != person.hourly_cost:
                raise Conflict('费率与人员档案不一致，请核对历史生效标准后再补正。')
        reversal = save(
            TimeEntry(
                task=task,
                user=person,
                date=source.date,
                hours=-source.hours,
                hourly_cost=source.hourly_cost,
                cost=-source.cost,
                reason=reason,
                reversal_of=source,
            ),
            user,
        )
        replacement = None
        if hours:
            replacement = save(
                TimeEntry(
                    task=task,
                    user=person,
                    date=date,
                    hours=hours,
                    hourly_cost=rate,
                    cost=rounded(hours * rate),
                    reason=reason,
                    correction_of=source,
                ),
                user,
            )
        audit(
            user,
            'time.amend',
            source,
            reversal=reversal.pk,
            replacement=replacement.pk if replacement else None,
            rate_corrected=rate != source.hourly_cost,
            reason=reason,
        )
        return {'id': replacement.pk if replacement else reversal.pk}

    return task_action(
        actor,
        key,
        'time.amend',
        original.task_id,
        {'entry': original.pk, 'data': data},
        ALL_ROLES,
        execute,
        authorize_task=authorize,
    )


def delivered_materials(project):
    result = {}
    legacy_quantity = 0
    for delivery in project.deliveries.all():
        if delivery.material_requirements is None:
            legacy_quantity += delivery.quantity
        else:
            for row in delivery.material_requirements:
                item = int(row['item'])
                result[item] = result.get(item, ZERO) + Decimal(row['quantity'])
    if legacy_quantity:
        for line in project.bom_lines.values('item_id').annotate(total=Sum('quantity')):
            result[line['item_id']] = result.get(line['item_id'], ZERO) + (
                line['total'] * legacy_quantity / project.equipment_quantity
            ).quantize(Decimal('0.001'), rounding=ROUND_CEILING)
    # 带遗留发货时缺、后来补领补发的，也算已交付。
    supplied = DeliveryPunchItem.objects.filter(delivery__project=project, supplied_quantity__gt=0)
    for row in supplied.values('item_id').annotate(total=Sum('supplied_quantity')):
        result[row['item_id']] = result.get(row['item_id'], ZERO) + row['total']
    return result


def receivable_note(user, project, result):
    """只提示不拦截；金额只给能看项目金额的角色（与 readiness、项目序列化同一规则）。"""
    if project_allowed(user, project, MONEY_READERS):
        result['receivables'] = receivable_rows(project)
    return result


def finish_acceptance(user, project):
    """全部发完且各批都已验收时，项目转为已验收。"""
    shipped = shipped_quantity(project)
    if shipped == project.equipment_quantity and not project.deliveries.filter(accepted_date__isnull=True).exists():
        project.status = 'warranty'
        save(project, user)


def carry_delivery(actor, key, project_id, data):
    """仅接续上线前已验收的设备，不重走发货、出库和应收触发。"""
    from unicodedata import normalize

    from .delivery_ledger import serial_text

    def norm(value):
        return ''.join(normalize('NFKC', value).casefold().split())

    def execute(user, project):
        fields(
            data,
            {
                'historical_reference',
                'quantity',
                'shipped_date',
                'accepted_date',
                'warranty_until',
                'serial_numbers',
                'reason',
                'delivery',
            },
        )
        state(project, {'active', 'delivering', 'warranty', 'closed'})
        if not project.requires_delivery or project.is_trade:
            raise Conflict('仅正式设备项目可接续历史质保。')
        reference = text(data, 'historical_reference', maximum=120)
        reason = text(data, 'reason')
        qty = integer(data, 'quantity', None, minimum=1)
        shipped = day(data, 'shipped_date')
        accepted = day(data, 'accepted_date')
        until = day(data, 'warranty_until')
        if (
            not shipped <= accepted <= until
            or accepted >= timezone.localdate(project.created_at)
            or accepted > timezone.localdate()
        ):
            raise Conflict('仅可接续项目建档日前已验收的设备，请核实发货、验收和保修截止日期。')
        serials = serial_text(data)
        numbers = {norm(sn) for sn in serials.splitlines()}
        if serials and (len(numbers) != qty or len(numbers) != len(serials.splitlines())):
            raise Conflict('设备序列号请按台逐行填写，不能重复。')
        existing = list(project.deliveries.select_for_update())
        target = identity(data['delivery'], 'delivery') if data.get('delivery') else None
        delivery = None
        for row in existing:
            if row.pk == target:
                if row.historical_reference or (row.quantity, row.shipped_date, row.accepted_date) != (
                    qty,
                    shipped,
                    accepted,
                ):
                    raise Conflict('原批次已有凭证或台数、发货和验收日期不一致。')
                if (row.warranty_until and row.warranty_until != until) or (
                    row.serial_numbers and serials and serials != row.serial_numbers
                ):
                    raise Conflict('保修期或序列号与原批次冲突，请先核实原单。')
                delivery = row
                continue
            if norm(reference) in {norm(row.code), norm(row.historical_reference)} or numbers.intersection(
                norm(sn) for sn in row.serial_numbers.splitlines()
            ):
                raise Conflict('凭证或序列号已登记，请核对设备质保台账。')
            if not target and row.shipped_date == shipped and (not numbers or not row.serial_numbers):
                raise Conflict('同日已有发货批次，请核对台账并选择原批次，或补齐各批次序列号。')
        if target and not delivery:
            raise Conflict('未找到本项目的原交付批次。')
        if not delivery:
            if (
                project.status not in {'active', 'delivering'}
                or shipped_quantity(project) + qty > project.equipment_quantity
            ):
                raise Conflict('项目已完成交付或超过剩余台数，请核对已有发货批次。')
            delivery = Delivery(
                code=CodeRule.generate_code('delivery'),
                project=project,
                quantity=qty,
                shipped_date=shipped,
                accepted_date=accepted,
                material_requirements=[],
            )
        delivery.historical_reference = reference
        delivery.serial_numbers = serials or delivery.serial_numbers
        delivery.warranty_until = until
        save(delivery, user)
        if not target:
            if project.status == 'active':
                project.status = 'delivering'
                save(project, user)
            finish_acceptance(user, project)
        return audit(user, 'delivery.carry', delivery, reason=reason, reference=reference, existing=bool(target))

    return project_action(actor, key, 'delivery.carry', project_id, data, {'admin'}, execute)


def ship(actor, key, project_id, data):
    def execute(user, project):
        if project.is_trade:
            from .trade import ship as ship_goods

            return ship_goods(user, project, data)
        from . import open_items

        fields(
            data,
            {
                'quantity',
                'date',
                'installer',
                'acceptor',
                'note',
                'materials',
                'code',
                'install_due_date',
                'acceptance_due_date',
                'serial_numbers',
                'logistics_info',
                'open_items',
            },
        )
        arranged = open_items.plan(user, project, data['open_items']) if data.get('open_items') is not None else None
        if not project.requires_delivery:
            raise Conflict('当前项目不走发货流程。售前项目请先在销售单签约转正式。')
        state(project, {'active', 'delivering'})
        qty = integer(data, 'quantity', None, minimum=1)
        shipped = shipped_quantity(project)
        if shipped + qty > project.equipment_quantity:
            raise Conflict('本次交付数量超过项目设备剩余数量。')
        next_batch = project.deliveries.count() + 1
        final_batch = shipped + qty == project.equipment_quantity
        if arranged is None:
            for stage in STAGES:
                completed_stage(project, stage, batch_no=next_batch, final=final_batch)
            enforce([follow_up_check(project, batch_no=next_batch, final=final_batch)])
        bom = bom_totals(project)
        if not bom:
            raise Conflict('请先登记设备 BOM 并完成领料。')
        previous = delivered_materials(project)
        planned = {}
        if data.get('materials'):
            if not isinstance(data['materials'], list) or len(data['materials']) > 1000:
                raise ValidationError({'materials': '本批配套清单必须为最多1000行的列表。'})
            in_bom = {line['item_id'] for line in bom}
            for index, row in enumerate(data['materials']):
                fields(row, {'item', 'quantity'})
                item = identity(row.get('item'), 'item')
                if item in planned or item not in in_bom:
                    raise ValidationError({'materials': '物料重复或不属于本项目BOM。'})
                try:
                    planned[item] = number(row.get('quantity'), 'quantity', 3, positive=True)
                except ValidationError as exc:
                    raise ValidationError({'materials': {index: exc.detail}}) from exc
        elif arranged is not None:
            planned = default_plan(project, bom, shipped, qty, previous)
            if planned is None:
                raise Conflict('多单元项目请填写本批配套物料清单，明确本批实际用量。')
        else:
            if len({line.assembly_unit for line in project.bom_lines.all() if line.assembly_unit}) > 1:
                raise Conflict('多单元项目请填写本批配套物料清单，明确本批实际用量。')
            planned = proportional_plan(project, bom, shipped, qty, previous)
        issued = issued_by_item(project, [line['item_id'] for line in bom])
        leftovers = []
        if arranged is None:
            for line in bom:
                problem = material_problem(line, previous, planned, final_batch, issued)
                if problem:
                    raise Conflict(problem)
        else:
            planned, short = open_items.split_materials(bom, previous, planned, final_batch, issued)
            leftovers = open_items.open_tasks(project, batch_no=next_batch, final=final_batch) + short
        date = event_date(data)
        if arranged is not None:
            open_items.check_dates(arranged, date)
        if project.contract_date and date < project.contract_date:
            raise ValidationError({'date': '交付日期不能早于签约日期。'})
        # 可选的安装、验收期限写入随批次生成的任务，流程进度与工作台据此提示逾期；留空则不设期限。
        deadlines = {}
        for kind, field, label in [
            ('install', 'install_due_date', '计划安装完成日期'),
            ('acceptance', 'acceptance_due_date', '计划验收日期'),
        ]:
            deadlines[kind] = day(data, field, optional=True)
            if deadlines[kind] and deadlines[kind] < date:
                raise ValidationError({field: f'{label}不能早于发货日期 {date.isoformat()}，请重新选择或留空。'})
        # 未指定时由项目负责人承担；负责人已停用时提示在对应字段另选，而不是一句「未找到」。
        installer = (
            assignee(project, data['installer'], 'installer', workshop_open=True)
            if 'installer' in data
            else assignee(project, project.manager_id, 'installer', missing='项目负责人已停用，请指定安装人。')
        )
        acceptor = (
            assignee(project, data['acceptor'], 'acceptor')
            if 'acceptor' in data
            else assignee(project, project.manager_id, 'acceptor', missing='项目负责人已停用，请指定验收负责人。')
        )
        added = ensure_workshop_members(project, [installer], workshop_open=True)
        if added:
            audit(
                user,
                'project.workshop_members',
                project,
                members=[person.pk for person in added],
                reason='登记发货指派安装人自动加入车间成员',
            )
        from .boss_approval import require_release
        from .delivery_ledger import serial_text

        require_release(user, project)
        delivery = save(
            Delivery(
                code=CodeRule.generate_code('delivery', custom=text(data, 'code', default='', maximum=30)),
                project=project,
                quantity=qty,
                shipped_date=date,
                material_requirements=[
                    {'item': item, 'quantity': str(amount)} for item, amount in planned.items() if amount > ZERO
                ],
                serial_numbers=serial_text(data) if 'serial_numbers' in data else '',
                logistics_info=text(data, 'logistics_info', default='', maximum=500),
                note=text(data, 'note', default=''),
            ),
            user,
        )
        for kind, person in [('install', installer), ('acceptance', acceptor)]:
            task = save(
                Task(
                    project=project,
                    delivery=delivery,
                    kind=kind,
                    discipline=default_discipline(kind),
                    title=f'{delivery.code} {Task.Kind(kind).label}',
                    assignee=person,
                    due_date=deadlines[kind],
                ),
                user,
            )
            notify_task(user, task, '交付任务已分配')
        project.status = 'delivering'
        save(project, user)
        result = audit(user, 'delivery.ship', delivery, quantity=qty)
        if leftovers:
            open_items.register(user, delivery, leftovers, arranged)
            result['open_items'] = len(leftovers)
        from .milestones import sync_milestones

        sync_milestones(user, project)
        from .finance import sync_triggers

        sync_triggers(user, project)
        return receivable_note(user, project, result)

    return project_action(actor, key, 'delivery.ship', project_id, data, MANAGERS, execute)


def accept(actor, key, delivery_id, data):
    source = lookup(Delivery, delivery_id)

    def execute(user, project):
        fields(data, {'date', 'reason'})
        state(project, {'delivering'})
        delivery = get_object_or_404(Delivery.objects.select_for_update(), pk=source.pk, project=project)
        if delivery.accepted_date:
            raise Conflict('此交付批次已经验收。')
        installs = list(delivery.tasks.select_for_update().filter(kind='install'))
        if not installs and not project.is_trade:
            raise Conflict('请先完成本批次的安装任务。')
        date = event_date(data)
        if date < delivery.shipped_date:
            raise ValidationError({'date': '验收日期不能早于交付日期。'})
        if any(task.status == 'done' and task.completed_date and task.completed_date > date for task in installs):
            raise ValidationError({'date': '验收日期不能早于本批安装的实际完成日期。'})
        if any(task.status != 'done' and task.started_date and task.started_date > date for task in installs):
            raise ValidationError({'date': '验收日期不能早于本批安装的实际开始日期。'})
        # 正向的日常登记说明选填，缺省记为动作名，审计里仍有说明。
        reason = text(data, 'reason', default='') or '交付验收'
        # 客户验收即说明安装已完成：未点完成的安装任务随验收一并完成，完成日期取验收日期。
        for task in installs:
            if task.status == 'done':
                continue
            task.status, task.completed_at, task.completed_date = 'done', timezone.now(), date
            save(task, user)
            audit(user, 'task.complete', task, reason='随交付验收完成', completed_date=date.isoformat())
        delivery.accepted_date = date
        delivery.warranty_until = date + relativedelta(months=project.warranty_months)
        save(delivery, user)
        for task in delivery.tasks.select_for_update().filter(kind='acceptance'):
            task.status, task.completed_at = 'done', timezone.now()
            task.completed_date = date
            save(task, user)
        finish_acceptance(user, project)
        result = audit(user, 'delivery.accept', delivery, date=date.isoformat(), reason=reason)
        from .finance import sync_triggers
        from .milestones import sync_milestones

        sync_milestones(user, project)
        sync_triggers(user, project)
        return result

    return project_action(
        actor, key, 'delivery.accept', source.project_id, {'delivery': source.pk, 'data': data}, MANAGERS, execute
    )


def service(actor, key, project_id, data):
    def authorize(user, project):
        if not project.requires_delivery:
            raise Conflict('非交付项目不能登记售后。')
        if not project_allowed(user, project, MANAGERS):
            if project.status == 'closed':
                raise PermissionDenied('已结项项目的过保收费售后由项目经理或管理员确认费用后创建。')
            delivery = lookup(Delivery, data.get('delivery'), 'delivery', project=project)
            date = event_date(data)
            if (delivery.warranty_until and date > delivery.warranty_until) or number(data.get('fee', 0), 'fee'):
                raise PermissionDenied('收费及过保售后由项目经理确认费用后创建；生产经理负责后续派工和处理。')

    def execute(user, project):
        fields(
            data,
            {
                'delivery',
                'date',
                'title',
                'description',
                'assignee',
                'due_date',
                'fee',
                'fee_due_date',
                'free_reason',
                'charge_reason',
            },
        )
        state(project, {'delivering', 'warranty', 'closed'})
        delivery = lookup(Delivery, data.get('delivery'), 'delivery', project=project)
        if not delivery.accepted_date or not delivery.warranty_until:
            raise Conflict('此交付批次尚未验收，不能登记售后。')
        date = event_date(data)
        if date < delivery.accepted_date:
            raise ValidationError({'date': '售后日期不能早于验收日期。'})
        free = date <= delivery.warranty_until
        fee = number(data.get('fee', 0 if free else None), 'fee')
        if project.status == 'closed' and (free or fee <= ZERO):
            raise Conflict('已结项项目仅支持直接登记过保收费售后；质保期内或免费服务请先重新打开项目。')
        # 质保内默认免费；客户误操作、人为损坏等非质保责任可收费，但必须写明原因留审计。
        # 授权已限定只有项目经理/管理员能登记收费售后，生产经理仍只建质保内免费售后。
        charge_reason = text(data, 'charge_reason', default='', maximum=500) if fee else ''
        if free and fee and not charge_reason:
            raise ValidationError(
                {'charge_reason': '质保期内收费请填写非质保责任原因，例如客户误操作、人为损坏；否则请按免费售后登记。'}
            )
        # 过保后的商务赠送、延保等免费服务同样要能派工，但必须写明免费依据；授权已限定由项目经理登记。
        free_reason = text(data, 'free_reason', default='', maximum=500)
        if not free and not fee and not free_reason:
            raise ValidationError({'free_reason': '过保售后免费时请填写免费原因，例如商务赠送或延保约定。'})
        # Older clients can omit this field; the service date is the explicit compatibility default.
        # The repair deadline never determines when a customer payment becomes due.
        fee_due_date = (day(data, 'fee_due_date', optional=True) or date) if fee else None
        service_assignee = assignee(project, data.get('assignee'), workshop_open=True)
        task = save(
            Task(
                project=project,
                delivery=delivery,
                kind='service',
                discipline='production',
                service_date=date,
                title=text(data, 'title', maximum=150),
                description=text(data, 'description', default='', maximum=20000),
                assignee=service_assignee,
                due_date=day(data, 'due_date', optional=True),
            ),
            user,
        )
        added = ensure_workshop_members(project, [service_assignee], workshop_open=True)
        if added:
            audit(
                user,
                'project.workshop_members',
                project,
                task=task.pk,
                members=[person.pk for person in added],
                reason='登记售后派工自动加入车间成员',
            )
        notify_task(user, task, '售后任务已分配')
        if fee:
            save(
                Entry(
                    project=project,
                    task=task,
                    kind='receivable',
                    title=f'售后 {task.title}'[: Entry._meta.get_field('title').max_length],
                    amount=fee,
                    due_date=fee_due_date,
                ),
                user,
            )
        return audit(
            user,
            'service.create',
            task,
            delivery=delivery.pk,
            date=date.isoformat(),
            fee=str(fee),
            fee_due_date=fee_due_date.isoformat() if fee_due_date else None,
            free_reason=free_reason,
            charge_reason=charge_reason,
        )

    return project_action(
        actor,
        key,
        'service.create',
        project_id,
        data,
        PRODUCTION_MANAGERS,
        execute,
        authorize_action=authorize,
    )


def close(actor, key, project_id, data):
    def execute(user, project):
        fields(data, {'reason'})
        state(project, {'warranty'} if project.requires_delivery else {'active'})
        enforce(close_checks(project, lock=True))
        from .banking import check_close

        check_close(project, lock=True)
        reason = text(data, 'reason')
        project.status, project.close_reason = 'closed', reason
        save(project, user)
        return audit(user, 'project.close', project, reason=reason)

    return project_action(actor, key, 'project.close', project_id, data, MANAGERS, execute)
