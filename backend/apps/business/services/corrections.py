from django.db.models import Sum
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import (
    BOM_WRITERS,
    GLOBAL_PROJECT_ROLES,
    MANAGERS,
    SALES_ADMINS,
    has_role,
    project_allowed,
    task_management_roles,
)

from ..models import BOMLine, Entry, Project, PurchaseLine, SalesOrder, Task
from ..task_milestones import AUTOMATIC, DEFINITIONS, PRE_SHIPMENT, TRADE_NODES
from .bom import BOM_STATES, linked_incoming_by_line, open_purchases_by, total_shortfalls
from .common import (
    ZERO,
    audit,
    day,
    fields,
    identity,
    integer,
    lock_items,
    lookup,
    number,
    project_action,
    save,
    state,
    text,
)
from .execution import (
    assigned_people,
    ensure_workshop_members,
    is_workshop_task,
    pending_sale_checks,
    stage_cancel_block,
    task_action,
)
from .finance import balance
from .projects import project_customer, project_type
from .rules import check, enforce


def project_snapshot(project):
    """项目编辑前后的完整可编辑字段，审计据此还原每一次修改。"""
    return {
        'name': project.name,
        'customer': project.customer_id,
        'project_type': project.project_type,
        'manager': project.manager_id,
        'members': sorted(project.members.values_list('pk', flat=True)),
        'requirements': project.requirements,
        'kickoff_date': project.kickoff_date.isoformat() if project.kickoff_date else None,
        'due_date': project.due_date.isoformat() if project.due_date else None,
        'equipment_quantity': project.equipment_quantity,
        'warranty_months': project.warranty_months,
    }


# 项目启动日期和计划交期属于执行排期，不能从项目端回写销售合同。
SHARED_SALE_FIELDS = ('name', 'customer_id', 'requirements', 'equipment_quantity', 'warranty_months')


def sync_sale(user, project, project_changes):
    """只有本次实际编辑的共享字段才可回写。增减成员不修正历史合同差异。"""
    edited = [field for field in SHARED_SALE_FIELDS if field.removesuffix('_id') in project_changes]
    if not edited:
        return []
    sale = SalesOrder.objects.select_for_update().filter(project=project).first()
    if sale is None:
        return []
    if not has_role(user, SALES_ADMINS):
        raise PermissionDenied('该项目关联销售单，名称、需求等合同信息须由总经理或管理员修改。项目排期可单独调整。')
    changed = [field for field in edited if getattr(sale, field) != getattr(project, field)]
    for field in changed:
        setattr(sale, field, getattr(project, field))
    if changed:
        if sale.status in {'draft', 'quoted'}:
            before = {'status': sale.status, 'quote_amount': str(sale.quote_amount)}
            sale.status, sale.quote_amount = 'draft', ZERO
            project.status = 'draft'
            save(project, user)
            audit(
                user,
                'sale.invalidate_quote',
                sale,
                before=before,
                project=project.pk,
                reason='历史项目需求变更，需重新报价',
            )
        save(sale, user)
    return [field.removesuffix('_id') for field in changed]


def pending_sale(actor, key, project_id, data):
    """按准确单号预关联。仅更新售前项目，签约仍由销售执行。"""

    def execute(user, project):
        from .deletions import visible_rows

        fields(data, {'sale_code', 'unlink', 'reason'})
        reason = text(data, 'reason')
        code = text(data, 'sale_code', maximum=30)
        unlink = data.get('unlink', False)
        if not isinstance(unlink, bool):
            raise ValidationError({'unlink': '请确认是否解除关联。'})
        if (
            project.status != 'active'
            or project.project_type != Project.Type.PRESALE
            or project.is_stock_pool
            or hasattr(project, 'sale')
            or project.deliveries.exists()
            or not visible_rows(Project.objects.filter(pk=project.pk)).exists()
        ):
            raise Conflict('仅可操作执行中、未签约且未交付的售前项目。')
        if bool(project.pending_sale_id) != unlink:
            raise Conflict('项目关联已变化，请刷新后核对。')
        sales = SalesOrder.objects.select_for_update().filter(code=code, project__isnull=True)
        if unlink:
            sale = sales.filter(pk=project.pending_sale_id).first()
            if not sale or sale.status == 'signed':
                raise Conflict('关联已变化或已签约，不能解除。')
            project.pending_sale = None
        else:
            sale = visible_rows(sales.filter(status='quoted')).first()
            if (
                not sale
                or (project.customer_id and sale.customer_id != project.customer_id)
                or (sale.manager_id != project.manager_id and not project.members.filter(pk=sale.manager_id).exists())
                or Project.objects.filter(pending_sale=sale).exists()
            ):
                raise Conflict(
                    '请核对销售单号、客户和项目成员。销售单须已报价、未关联其他项目，且销售负责人须参与本项目。'
                )
            project.pending_sale = sale
        save(project, user)
        operation = 'project.unlink_sale' if unlink else 'project.link_sale'
        return audit(user, operation, project, sale=sale.pk, sale_code=code, reason=reason)

    return project_action(actor, key, 'project.pending_sale', project_id, data, MANAGERS, execute)


def edit_project(actor, key, project_id, data):
    def execute(user, project):
        fields(
            data,
            {
                'name',
                'customer',
                'manager',
                'members',
                'requirements',
                'kickoff_date',
                'project_type',
                'due_date',
                'equipment_quantity',
                'warranty_months',
                'reason',
            },
        )
        state(project, {'draft', 'quoted', 'active', 'delivering', 'warranty'})
        reason = text(data, 'reason')
        before = project_snapshot(project)
        if any(key in data for key in ('customer', 'equipment_quantity', 'warranty_months')) and (
            project.contract_date or project.deliveries.exists()
        ):
            raise Conflict('签约或交付后不能直接修改客户、设备数量或质保约定。')
        if 'project_type' in data and project.project_type != data['project_type']:
            # 签约后仍可在销售项目和代采购项目之间更正，合同、应收和采购都不受影响。
            contract_kinds = {project.project_type, data['project_type']} <= set(Project.DELIVERY_TYPES)
            if (
                project.status != 'active'
                or project.is_stock_pool
                or (hasattr(project, 'sale') and not contract_kinds)
                or project.deliveries.exists()
            ):
                raise Conflict(
                    '仅执行中、无销售单且未发货的普通项目可以调整类型；已签约的只能在销售项目和代采购项目之间更正。'
                )
            if project.project_type == Project.Type.PRESALE and data['project_type'] in Project.DELIVERY_TYPES:
                raise Conflict('请从销售单签约转为正式项目。')
            project.project_type = project_type(data['project_type'])
            if (
                not project.requires_delivery
                and project.tasks.filter(status='open', kind__in=['shipping', 'site']).exists()
            ):
                raise Conflict('请先完成或取消尚未结束的发货、现场阶段任务，再调整项目类型。')
            if project.is_trade and (
                project.tasks.filter(status='open', kind__in=['design', 'assembly', 'test']).exists()
                or project.tasks.filter(status='open', milestone__in=set(DEFINITIONS) - TRADE_NODES).exists()
            ):
                raise Conflict('代采购项目没有设计、装配、调试和安装，请先完成或取消这些任务，再调整项目类型。')
        if 'customer' in data or (project.requires_delivery and not project.customer_id):
            project.customer = project_customer(project.project_type, data.get('customer'))
        old_manager_id = project.manager_id
        if 'manager' in data:
            manager = lookup(User, data['manager'], 'manager', is_active=True)
            if not has_role(manager, MANAGERS):
                raise ValidationError({'manager': '负责人必须为启用的管理员或项目经理。'})
            project.manager = manager
        if 'members' in data:
            if not isinstance(data['members'], list) or len(data['members']) > 500:
                raise ValidationError({'members': '成员必须为用户标识数组，最多 500 人。'})
            ids = {identity(value, 'members') for value in data['members']}
            members = list(User.objects.filter(pk__in=ids, is_active=True))
            if len(members) != len(ids):
                raise ValidationError({'members': '包含不存在或已停用的用户。'})
            member_ids = ids
            members_to_set = members
        else:
            member_ids = None
            members_to_set = None
        if member_ids is not None or project.manager_id != old_manager_id:
            keep = set(member_ids) if member_ids is not None else set(project.members.values_list('pk', flat=True))
            if set(project.task_supervisors.values()) - (keep | {project.manager_id}):
                raise Conflict('移除的成员仍是项目专业主管，请先调整专业主管设置。')
            stranded = project.tasks.filter(status='open').select_related('assignee').prefetch_related('co_assignees')
            for task in stranded:
                for person in task.assigned_people():
                    if person.pk in keep | {project.manager_id} or has_role(person, GLOBAL_PROJECT_ROLES):
                        continue
                    if person.pk == old_manager_id:
                        raise Conflict(
                            f'原负责人 {person.display_name or person.username} 还有未完成任务，'
                            '请先重新分配，或把其保留为项目成员。'
                        )
                    raise Conflict('移除的成员还有未完成任务，请先重新分配或取消任务。')
        if project.pending_sale_id:
            sale = project.pending_sale
            if project.project_type != Project.Type.PRESALE or (
                project.customer_id and project.customer_id != sale.customer_id
            ):
                raise Conflict('请先解除待签销售单关联，再调整项目类型或更换客户。')
            if (member_ids is not None or project.manager_id != old_manager_id) and sale.manager_id not in keep | {
                project.manager_id
            }:
                raise Conflict('待签销售单负责人须参与项目，请保留该成员或先解除关联。')
        if members_to_set is not None:
            project.members.set(members_to_set)
        for field, maximum in [('name', 150), ('requirements', 20000)]:
            if field in data:
                setattr(
                    project, field, text(data, field, maximum=maximum, default='' if field == 'requirements' else None)
                )
        if 'kickoff_date' in data:
            project.kickoff_date = day(data, 'kickoff_date', optional=True)
        if 'due_date' in data:
            project.due_date = day(data, 'due_date', optional=True)
        if 'equipment_quantity' in data:
            project.equipment_quantity = integer(data, 'equipment_quantity', None, minimum=1)
        if 'warranty_months' in data:
            project.warranty_months = integer(data, 'warranty_months', None, maximum=120)
        save(project, user)
        if project.manager_id != old_manager_id:
            from .task_supervision import notify_task

            for task in (
                project.tasks.filter(status='open')
                .exclude(discipline__in=project.task_supervisors)
                .select_related('project', 'assignee')
                .prefetch_related('co_assignees')
            ):
                notify_task(user, task, '项目负责人已调整')
        after = project_snapshot(project)
        changed = sorted(field for field in before if before[field] != after[field])
        synced = sync_sale(user, project, changed)
        return audit(
            user,
            'project.edit',
            project,
            before={field: before[field] for field in changed},
            after={field: after[field] for field in changed},
            fields=sorted(data),
            sale_synced=synced,
            reason=reason,
        )

    return project_action(actor, key, 'project.edit', project_id, data, MANAGERS, execute)


def change_code(actor, key, project_id, data):
    """修改项目号：签约时没填或填错的项目号可更正。其他单据按项目关联实时显示，改后各处同步为新号。

    新号与现有项目（含停用、已删除）不能重复，也不能重用曾被改掉的旧号，以免与已打印的单据混淆。
    """

    def execute(user, project):
        fields(data, {'code', 'reason'})
        state(project, {'draft', 'quoted', 'active', 'delivering', 'warranty', 'closed'})
        reason = text(data, 'reason')
        code = data.get('code')
        if not isinstance(code, str) or not code.strip():
            raise ValidationError({'code': '请填写新项目号。'})
        code = code.strip()
        if len(code) > 30 or not code.isprintable():
            raise ValidationError({'code': '项目号最多30个字符，不能包含换行、制表符或不可见字符。'})
        if code == project.code:
            raise ValidationError({'code': '新项目号与原项目号相同。'})
        if Project.all_objects.filter(code=code).exclude(pk=project.pk).exists():
            raise ValidationError({'code': '项目号已被其他项目使用（包括停用或已删除的项目）。'})
        if (
            AuditLog.objects.filter(operation='project.change_code', detail__before=code)
            .exclude(resource=f'project:{project.pk}')
            .exists()
        ):
            raise ValidationError({'code': '该项目号曾被其他项目使用后改掉，为避免与已打印单据混淆，不能再用。'})
        before = project.code
        project.code = code
        save(project, user)
        return audit(user, 'project.change_code', project, before=before, after=code, reason=reason)

    return project_action(actor, key, 'project.change_code', project_id, data, MANAGERS, execute)


def cancel_checks(project, *, lock=False):
    """取消项目的前置条件，顺序与取消时的校验一致；lock 只在实际取消时锁款项行。"""
    deliveries = project.deliveries.count()
    purchases = project.purchases.exclude(status__in=['received', 'cancelled']).count()
    # Group every issued item, including lines removed from the current BOM.
    used = (
        project.stock_moves.filter(kind__in=['issue', 'return'])
        .values('stock__item_id')
        .annotate(total=Sum('quantity'))
    )
    unreturned = sum(row['total'] != ZERO for row in used)
    entries = project.entries.select_for_update() if lock else project.entries.all()
    unsettled = sum(balance(entry) != 0 for entry in entries if entry.kind in {'payable', 'expense'})
    checks = pending_sale_checks(project)
    return checks + [
        check(
            'deliveries',
            not deliveries,
            '尚未交付',
            f'已有 {deliveries} 批交付，请通过售后处理' if deliveries else '没有交付记录',
            target={'tab': 'deliveries'},
            message='已有交付不能取消整个项目，请通过售后处理。',
        ),
        check(
            'purchases',
            not purchases,
            '采购全部收货或取消',
            f'还有 {purchases} 单未处理完成' if purchases else '采购均已收货或取消',
            target={'tab': 'purchases'},
            message='请先完成采购或取消未收余量。',
        ),
        check(
            'materials',
            not unreturned,
            '领料全部退回',
            f'还有 {unreturned} 种物料未退回' if unreturned else '没有未退回的领料',
            target={'tab': 'bom'},
            message='项目仍有未退回领料，请先完成退料。',
        ),
        check(
            'payables',
            not unsettled,
            '应付与费用结清',
            f'还有 {unsettled} 笔未结清或待退款' if unsettled else '应付与费用均已结清',
            target={'tab': 'finance'},
            message='请先结清采购、费用及其退款。',
        ),
    ]


def cancel_project(actor, key, project_id, data):
    def execute(user, project):
        fields(data, {'reason'})
        state(project, {'draft', 'quoted', 'active'})
        enforce(cancel_checks(project, lock=True))
        entries = list(project.entries.select_for_update())
        reason = text(data, 'reason')
        # 只作废仍有效的合同收款；撤销签约、更正删除时已作废的节点不属于本次取消，恢复项目时也不还原。
        voided = []
        for entry in entries:
            if entry.kind == 'receivable' and entry.task_id is None and not entry.cancelled:
                entry.cancellation_credit = entry.credit_amount
                entry.credit_amount, entry.cancelled = entry.amount, True
                save(entry, user)
                voided.append(entry.pk)
        for task in project.tasks.select_for_update().filter(status='open'):
            task.status = 'cancelled'
            save(task, user)
        before = project.status
        project.status, project.close_reason = 'cancelled', reason
        save(project, user)
        return audit(user, 'project.cancel', project, before=before, reason=reason, receivables=voided)

    return project_action(actor, key, 'project.cancel', project_id, data, MANAGERS, execute)


def cancelled_receivables(project):
    """本次取消项目作废的合同收款节点。

    新的取消记录里写明了节点清单；旧记录没有清单时，取全部已作废节点，但排除撤销签约、更正删除时作废的节点，
    这些节点不能随恢复项目复活。
    """
    log = (
        AuditLog.objects.filter(operation='project.cancel', resource=f'project:{project.pk}')
        .order_by('-created_at', '-pk')
        .first()
    )
    if log and isinstance(log.detail.get('receivables'), list):
        return log.detail['receivables']
    all_cancelled = set(
        project.entries.filter(kind='receivable', task__isnull=True, cancelled=True).values_list('pk', flat=True)
    )
    sale = SalesOrder.objects.filter(project=project).first()
    if sale is None:
        return list(all_cancelled)
    voided_elsewhere = set()
    for detail in AuditLog.objects.filter(
        operation__in=['sale.unsign', 'sale.correct'], resource=f'salesorder:{sale.pk}'
    ).values_list('detail', flat=True):
        for row in (detail or {}).get('receivables', []) + (detail or {}).get('removed', []):
            if isinstance(row, dict) and row.get('entry'):
                voided_elsewhere.add(row['entry'])
    return list(all_cancelled - voided_elsewhere)


def reopen_project(actor, key, project_id, data):
    def execute(user, project):
        fields(data, {'reason'})
        state(project, {'closed', 'cancelled'})
        reason = text(data, 'reason')
        before = project.status
        if project.status == 'cancelled':
            sale = SalesOrder.objects.filter(project=project).first()
            project.status = sale.status if sale and sale.status in {'draft', 'quoted'} else 'active'
            for entry in project.entries.select_for_update().filter(
                kind='receivable', task__isnull=True, cancelled=True, pk__in=cancelled_receivables(project)
            ):
                credit = entry.cancellation_credit
                if credit is None:
                    # Old cancellations did not retain their per-entry credits.
                    # Never invent a zero credit for an amended contract.
                    sale = getattr(project, 'sale', None)
                    if sale and sale.amendments.exists():
                        raise Conflict('历史取消记录缺少原抵减快照，请先核对补充协议并恢复原抵减金额。')
                    credit = ZERO
                entry.credit_amount, entry.cancelled = credit, False
                entry.cancellation_credit = None
                save(entry, user)
        else:
            project.status = 'warranty' if project.requires_delivery else 'active'
        project.close_reason = ''
        save(project, user)
        return audit(user, 'project.reopen', project, before=before, after=project.status, reason=reason)

    return project_action(actor, key, 'project.reopen', project_id, data, MANAGERS, execute)


def change_task(actor, key, task_id, data, operation):
    source = lookup(Task, task_id)

    def authorize(user, task):
        if (
            operation in {'cancel', 'reopen'}
            and task.kind == 'service'
            and not project_allowed(user, task.project, MANAGERS)
            and Entry.objects.filter(task=task).exists()
        ):
            raise PermissionDenied('收费售后的取消与重开涉及账款，请由项目经理处理。')
        if (
            operation == 'cancel'
            and task.kind in PRE_SHIPMENT
            and task.milestone not in AUTOMATIC
            and task.project.deliveries.exists()
            and stage_cancel_block(task) is None
            and not project_allowed(user, task.project, MANAGERS)
        ):
            # 发货后误建任务的取消会放开后续发货的阶段门槛，由项目经理确认；发货前的生产调整范围不变。
            raise PermissionDenied('首批发货后新建的阶段任务需由项目经理确认后取消。')

    def execute(user, project, task):
        fields(
            data,
            {'reason', 'assignee', 'assignees', 'due_date', 'discipline', 'batch_no'}
            if operation == 'assign'
            else {'reason', 'assignee', 'assignees'}
            if operation == 'reopen'
            else {'reason'},
        )
        reason = text(data, 'reason')
        people = None
        previous = [person.pk for person in task.assigned_people()]
        previous_discipline = task.discipline
        if operation == 'assign':
            state(task, {'open'})
            if 'discipline' in data:
                from .task_supervision import discipline_value

                task.discipline = discipline_value(data, task.kind, task.milestone)
            if 'batch_no' in data:
                from .execution import batch_no_value

                new_batch = batch_no_value(data, task.kind)
                delivery_count = project.deliveries.count()
                if delivery_count > 0 and (task.batch_no is None or task.batch_no <= delivery_count):
                    if task.started_date or task.time_entries.exists():
                        raise Conflict('已发货批次对应且已开工的任务不能调整交付批次。')
                task.batch_no = new_batch
            people = assigned_people(project, data, workshop_open=is_workshop_task(task.kind, task.discipline))
            task.assignee = people[0]
            if 'due_date' in data:
                task.due_date = day(data, 'due_date', optional=True)
                if (
                    task.delivery_id
                    and task.kind in {'install', 'acceptance'}
                    and task.due_date
                    and task.due_date < task.delivery.shipped_date
                ):
                    raise ValidationError({'due_date': '安装或验收截止日期不能早于本批发货日期。'})
        elif operation == 'cancel':
            state(task, {'open', 'done'})
            if task.kind in {'install', 'acceptance'} or (task.milestone in AUTOMATIC and task.status == 'done'):
                raise Conflict('实际安装、验收任务及已完成的业务汇总节点不能取消。')
            blocked = (
                stage_cancel_block(task) if task.kind in PRE_SHIPMENT and task.milestone not in AUTOMATIC else None
            )
            if blocked:
                raise Conflict(blocked)
            task.status = 'cancelled'
            if task.kind == 'service':
                if (
                    task.service_purchases.filter(purchase__is_deleted=False)
                    .exclude(purchase__status='cancelled')
                    .exists()
                ):
                    raise Conflict('已关联售后采购，请先核对采购单，不可直接取消任务。')
                entry = Entry.objects.select_for_update().filter(task=task).first()
                if entry:
                    entry.credit_amount, entry.cancelled = entry.amount, True
                    save(entry, user)
        elif operation == 'reopen':
            state(task, {'done', 'cancelled'})
            if not project.requires_delivery and task.kind in {'shipping', 'site'}:
                raise Conflict('当前项目无需交付，不能重开发货或现场任务。')
            if (
                task.status == 'cancelled'
                and task.milestone
                and project.tasks.filter(milestone=task.milestone)
                .exclude(status='cancelled')
                .exclude(pk=task.pk)
                .exists()
            ):
                raise Conflict('该里程碑节点已重新创建了任务，不能再重开这条已取消的任务；请处理新任务或删除这条。')
            people = assigned_people(project, data, task, workshop_open=is_workshop_task(task.kind, task.discipline))
            task.assignee = people[0]
            if (
                task.kind == 'acceptance'
                or (task.kind == 'install' and task.delivery.accepted_date)
                or (task.milestone in AUTOMATIC and task.status == 'done')
            ):
                raise Conflict('实际交付或验收事实不能通过重开汇总节点撤销；已验收后的问题请登记售后。')
            if task.kind in PRE_SHIPMENT and task.milestone not in AUTOMATIC:
                delivery_count = project.deliveries.count()
                if delivery_count > 0 and (task.batch_no is None or task.batch_no <= delivery_count):
                    raise Conflict('已有交付，不能重新打开原生产阶段任务。')
            task.status, task.completed_at = 'open', None
            task.completed_date = None
            if task.kind == 'service':
                entry = Entry.objects.select_for_update().filter(task=task, cancelled=True).first()
                if entry:
                    entry.credit_amount, entry.cancelled = ZERO, False
                    save(entry, user)
        else:
            raise ValidationError('不支持的任务操作。')
        save(task, user)
        if people is not None:
            task.co_assignees.set(people[1:])
            added = ensure_workshop_members(project, people, workshop_open=is_workshop_task(task.kind, task.discipline))
            if added:
                audit(
                    user,
                    'project.workshop_members',
                    project,
                    task=task.pk,
                    members=[person.pk for person in added],
                    reason='生产任务调整执行人自动加入车间成员',
                )
        result = audit(
            user,
            f'task.{operation}',
            task,
            reason=reason,
            previous_assignees=previous,
            previous_discipline=previous_discipline,
            discipline=task.discipline,
            assignees=[person.pk for person in task.assigned_people()],
        )
        if operation != 'assign':
            # 取消、重开会改变节点是否计入汇总；重新分配只改人员、专业和计划日期，自动节点不受影响。
            from .milestones import sync_milestones

            sync_milestones(user, project)
        from .task_supervision import notify_task

        notify_task(
            user,
            task,
            {'assign': '任务分配已调整', 'reopen': '任务已重开', 'cancel': '任务已取消'}[operation],
            include_assignees=True,
        )
        return result

    return task_action(
        actor,
        key,
        f'task.{operation}',
        task_id,
        data,
        task_management_roles(source.kind),
        execute,
        authorize_task=authorize,
    )


def removal_problems(project, lines):
    """移除这些 BOM 行前的拦截原因：关联本行的未收采购须先处理，各物料其余单元合计仍须覆盖已领与在途。

    提示带上数量和采购单号，工程师拿着它就能去找采购或仓管，不必再翻单据。移除等同把该行数量改为 0，
    合计校验与 BOM 修订、导入共用 total_shortfalls，规则和提示一致。
    """
    problems = []
    # 关联在途按 BOM 行一次分组读取；采购单号只为被拦截的行查一次。
    linked = linked_incoming_by_line([line.pk for line in lines])
    blocked = [line for line in lines if linked[line.pk] > ZERO]
    line_orders = open_purchases_by(PurchaseLine.objects.filter(bom_line__in=blocked), 'bom_line_id') if blocked else {}
    for line in blocked:
        orders = line_orders.get(line.pk, '')
        problems.append(
            f'{line.item.code} {line.item.name}（{line.assembly_unit or "未分单元"}）关联在途采购 {linked[line.pk]}'
            f'{f"（{orders}）" if orders else ""}，请联系采购员取消未收余量后再移除。'
        )
    existing = BOMLine.objects.filter(project=project, item_id__in={line.item_id for line in lines})
    shortfalls = total_shortfalls(project, existing, [(line, line.item_id, ZERO) for line in lines])
    problems.extend(problem['message'] for problem in shortfalls)
    return problems


def remove_bom(actor, key, line_id, data):
    source = get_object_or_404(BOMLine.all_objects, pk=identity(line_id))

    def execute(user, project):
        fields(data, {'reason'})
        state(project, BOM_STATES)
        line = get_object_or_404(BOMLine.all_objects.select_for_update(), pk=source.pk, project=project)
        if line.is_deleted:
            raise Conflict('此 BOM 行已移除。')
        problems = removal_problems(project, [line])
        if problems:
            raise Conflict('；'.join(problems))
        reason = text(data, 'reason')
        line.soft_delete(user)
        return audit(
            user, 'bom.remove', line, reason=reason, quantity=str(line.quantity), assembly_unit=line.assembly_unit
        )

    return project_action(
        actor, key, 'bom.remove', source.project_id, {'line': source.pk, 'data': data}, BOM_WRITERS, execute
    )


def remove_bom_lines(actor, key, data):
    """一次事务移除多行 BOM：任一行被拦截则整批不动，说明逐行列出。"""
    project_id = data.get('project') if isinstance(data, dict) else None

    def execute(user, project):
        fields(data, {'project', 'ids', 'reason'})
        state(project, BOM_STATES)
        ids = data.get('ids')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500:
            raise ValidationError({'ids': '请选择 1 至 500 行 BOM 明细。'})
        ids = [identity(value, 'ids') for value in ids]
        if len(set(ids)) != len(ids):
            raise ValidationError({'ids': '所选 BOM 明细不能重复，请刷新后重新选择。'})
        reason = text(data, 'reason')
        lines = list(
            BOMLine.objects.select_for_update(of=('self',))
            .select_related('item')
            .filter(project=project, pk__in=ids)
            .order_by('pk')
        )
        if len(lines) != len(ids):
            raise Conflict('所选 BOM 明细已变化或已移除，请刷新后重新选择。')
        problems = removal_problems(project, lines)
        if problems:
            raise Conflict('；'.join(problems))
        for line in lines:
            line.soft_delete(user)
            audit(
                user, 'bom.remove', line, reason=reason, quantity=str(line.quantity), assembly_unit=line.assembly_unit
            )
        return {'id': project.pk, 'removed': len(lines)}

    return project_action(actor, key, 'bom.remove_batch', project_id, data, BOM_WRITERS, execute)


def replace_bom(actor, key, line_id, data):
    """替换物料（升版或换型）：同一事务里在原单元新增新物料行并移除原行，不出现新旧两行同时算缺料的中间状态。

    旧版已领用、已到货或在途不再拦截：在途按新图改单，多出的旧版转入「旧版待处理」（见 services/revisions）。
    """
    from .revisions import change_revision

    source = get_object_or_404(BOMLine.all_objects, pk=identity(line_id))

    def execute(user, project):
        fields(data, {'item', 'quantity', 'change_note', 'required_date', 'application_date', 'applicant'})
        state(project, BOM_STATES)
        line = get_object_or_404(
            BOMLine.all_objects.select_for_update(of=('self',)).select_related('item'), pk=source.pk, project=project
        )
        if line.is_deleted:
            raise Conflict('此 BOM 行已移除。')
        item_id = identity(data.get('item'), 'item')
        if item_id == line.item_id:
            raise ValidationError({'item': '请选择与原物料不同的新物料；只改数量请用「修改此行」。'})
        item = lock_items({item_id, line.item_id})[item_id]
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        note = text(data, 'change_note')
        details = {field: data[field] for field in ('required_date', 'application_date', 'applicant') if field in data}
        change, converted = change_revision(user, project, line, item, qty, note, details)
        return {'id': change.new_line_id, 'removed': line.pk, 'change': change.pk, 'converted': converted}

    return project_action(
        actor, key, 'bom.replace', source.project_id, {'line': source.pk, 'data': data}, BOM_WRITERS, execute
    )
