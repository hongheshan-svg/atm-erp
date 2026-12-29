from datetime import date, timedelta
from decimal import Decimal

from django.core.paginator import Paginator
from django.db.models import Case, Count, DecimalField, Exists, F, OuterRef, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_HR_ADMINS,
    BUSINESS_HR_APPROVERS,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_APPROVERS,
    BUSINESS_PURCHASE_MANAGER,
    FINANCE,
    HR_ADMINS,
    MANAGERS,
    MONEY_READERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    PRODUCTION_TASK_KINDS,
    PURCHASERS,
    WAREHOUSE,
    business_reports_allowed,
    has_role,
    projects_for,
    require_role,
    sales_for,
)

from ..models import BOMLine, Entry, Project, PurchaseLine, PurchaseOrder, Task
from ..serializers import EntrySerializer, PurchaseSerializer, TaskSerializer
from . import approval_flows, boss_approval, buy_kinds
from .bom import allocations, line_supply, shortage
from .common import ZERO
from .execution import with_task_flags
from .payment_terms import AWAITING_TRIGGER, due_entries, with_sources
from .purchase_reversals import pending_by_order, pending_orders
from .revisions import PARTS_READERS, open_parts, pending_reviews
from .supply import applicants_by_purchase
from .supply import total as purchase_total
from .task_supervision import supervised_tasks


class Plain:
    """已经整理好的字典行，按序列化器的调用方式交给 bucket 分页。"""

    def __init__(self, rows, many=True, context=None):
        self.data = list(rows)


def approvable_purchases(user, purchases):
    """等本人批准的采购；工作台与批量审批共用，不含纯管理员。"""
    allowed_roles = (
        (BUSINESS_PURCHASE_APPROVERS | BUSINESS_FINANCE)
        if approval_flows.is_configured('purchase')
        else BUSINESS_PURCHASE_APPROVERS
    )
    base = purchases.filter(status='submitted', project__in=projects_for(user, Project.objects.all(), allowed_roles))
    submitted_rows = list(base.select_related('project').prefetch_related('project__members'))
    if not submitted_rows:
        return base.none(), set()
    inst_map = approval_flows.active_instances(f'purchaseorder:{row.pk}' for row in submitted_rows)
    if not inst_map:
        approvals = base
        # 已过一级审批、待终审的单子只给能终审的人：本项目经理岗位，且不是一级审批人本人。
        final = Q(first_approved_by__isnull=False)
        if has_role(user, BUSINESS_MANAGERS):
            approvals = approvals.exclude(
                final & ~Q(project__in=projects_for(user, Project.objects.all(), BUSINESS_MANAGERS, stock_pool=True))
            )
        else:
            approvals = approvals.exclude(final)
        if not has_role(user, boss_approval.DECIDERS):
            # 超过总经理审批金额的，一级批过以后只留给总经理。
            for_boss = [
                row.pk
                for row in approvals.filter(final)
                if boss_approval.purchase_line(row, purchase_total(row)) is not None
            ]
            approvals = approvals.exclude(pk__in=for_boss)
        approvals = approvals.exclude(final & Q(first_approved_by=user))
        # 后端禁止申请人（创建、最近提交或改过数量/单价的人）审批自己的采购。
        mine = {pk for pk, applicants in applicants_by_purchase(approvals).items() if user.pk in applicants}
        approvals = approvals.exclude(pk__in=mine)
        return approvals, mine

    all_applicants = applicants_by_purchase(submitted_rows)
    mine = {pk for pk, applicants in all_applicants.items() if user.pk in applicants}
    custom_ids = {row.pk for row in submitted_rows if f'purchaseorder:{row.pk}' in inst_map}
    legacy_ids = {row.pk for row in submitted_rows} - custom_ids
    keep_ids = set()
    for row in submitted_rows:
        inst = inst_map.get(f'purchaseorder:{row.pk}')
        if inst is not None:
            ok, _ = approval_flows.can_approve(
                user, inst, project=row.project, exclude_user_ids=all_applicants.get(row.pk, set())
            )
            if ok:
                keep_ids.add(row.pk)
    if legacy_ids and has_role(user, BUSINESS_PURCHASE_APPROVERS):
        legacy_qs = base.filter(pk__in=legacy_ids)
        final = Q(first_approved_by__isnull=False)
        if has_role(user, BUSINESS_MANAGERS):
            legacy_qs = legacy_qs.exclude(
                final & ~Q(project__in=projects_for(user, Project.objects.all(), BUSINESS_MANAGERS, stock_pool=True))
            )
        else:
            legacy_qs = legacy_qs.exclude(final)
        if not has_role(user, boss_approval.DECIDERS):
            for_boss = [
                row.pk
                for row in legacy_qs.filter(final)
                if boss_approval.purchase_line(row, purchase_total(row)) is not None
            ]
            legacy_qs = legacy_qs.exclude(pk__in=for_boss)
        legacy_qs = legacy_qs.exclude(final & Q(first_approved_by=user)).exclude(pk__in=mine)
        keep_ids.update(legacy_qs.values_list('pk', flat=True))
    return base.filter(pk__in=keep_ids), mine


def handover_projects(user):
    """本人负责、已签约执行但还没排任务或没建 BOM 的项目：签约交接后项目经理第一件要做的事。"""
    tasks = Task.objects.filter(project=OuterRef('pk')).exclude(status='cancelled')
    projects = (
        Project.objects.filter(manager=user, status='active')
        .annotate(has_tasks=Exists(tasks), has_bom=Exists(BOMLine.objects.filter(project=OuterRef('pk'))))
        .annotate(has_purchase=Exists(PurchaseOrder.objects.filter(project=OuterRef('pk')).exclude(status='cancelled')))
        .filter(
            # 代采购项目没有 BOM 也不强制排任务，只提醒还没下采购的。
            Q(project_type=Project.Type.TRADE, has_purchase=False)
            | ~Q(project_type=Project.Type.TRADE) & (Q(has_tasks=False) | Q(has_bom=False))
        )
        .order_by(F('due_date').asc(nulls_last=True), 'pk')
    )
    for project in projects:
        missing = [
            label
            for label, absent in (
                ('采购', project.is_trade and not project.has_purchase),
                ('任务计划', not project.is_trade and not project.has_tasks),
                ('BOM', not project.is_trade and not project.has_bom),
                ('预算', project.budget_materials is None),
            )
            if absent
        ]
        yield {
            'id': project.pk,
            'project': project.pk,
            'code': project.code,
            'title': f'{project.code} {project.name}',
            'project_name': project.name,
            'due_date': project.due_date,
            'missing': missing,
        }


def obsolete_projects(user):
    """换版后仍有旧版待处理的未结项目：仓管报废或留用在库旧版，工程师登记已装机报废，采购开返修单。"""
    projects = projects_for(user, Project.objects.exclude(status__in=['closed', 'cancelled']), PARTS_READERS)
    for project, rows in open_parts(projects):
        stock = sum((Decimal(row['pending_stock']) for row in rows), ZERO)
        issued = sum((Decimal(row['pending_issued']) for row in rows), ZERO)
        yield {
            'id': project.pk,
            'project': project.pk,
            'code': project.code,
            'title': f'{project.code} {project.name}',
            'project_name': project.name,
            'due_date': project.due_date,
            'parts': len(rows),
            'pending_stock': str(stock),
            'pending_issued': str(issued),
            'items': '、'.join(f'{row["old_item_code"]}→{row["new_item_code"]}' for row in rows[:3]),
        }


def shortage_projects(user):
    """采购员可见的执行中项目里仍有缺料的 BOM 行（与 BOM 选料下单同一缺料口径），按最早需求日期排序。"""
    projects = list(
        projects_for(user, Project.objects.all(), PURCHASERS)
        .filter(status__in=['active', 'delivering'])
        .filter(Exists(BOMLine.objects.filter(project=OuterRef('pk'))))
        .order_by('pk')
    )
    # 各项目的 BOM、已领、库存与在途一次分组读取，再逐个项目分摊，与逐个调用 allocation 同一口径。
    planned = allocations([project.pk for project in projects])
    rows, viewer = [], buy_kinds.Viewer(user)
    for project in projects:
        lines, plan = planned.get(project.pk, ([], {}))
        short = []
        for line in lines:
            if not viewer.sees_item(line.item):
                continue
            entry = plan[line.pk]
            ordered = entry['assigned'] + entry['shared'] + entry['shared_unapproved']
            if max(ZERO, line.quantity - entry['used']) - ordered - entry['available'] > ZERO:
                short.append(line)
        if not short:
            continue
        dates = [line.required_date for line in short if line.required_date]
        rows.append(
            {
                'id': project.pk,
                'project': project.pk,
                'code': project.code,
                'title': f'{project.code} {project.name}',
                'project_name': project.name,
                'shortage_lines': len(short),
                'due_date': min(dates) if dates else None,
            }
        )
    rows.sort(key=lambda row: (row['due_date'] or date.max, row['code']))
    return rows


def kitting_projects(user):
    """在执行项目的真实物理齐套率与交期冲突提醒：仅统计已领 + 仓库合格可用，不把在途和待检算成齐套。"""
    projects = list(
        projects_for(user, Project.objects.all(), PRODUCTION_MANAGERS)
        .filter(status__in=['active', 'delivering'])
        .filter(Exists(BOMLine.objects.filter(project=OuterRef('pk'))))
        .order_by('pk')
    )
    if not projects:
        return []
    project_ids = [project.pk for project in projects]
    planned = allocations(project_ids)
    # 一次分组拉取所有涉及项目的待检隔离量和未到货采购交期。
    pending_line, pending_item = {}, {}
    promised_line, promised_item = {}, {}
    for (
        pid,
        bom_line_id,
        item_id,
        qty,
        received,
        cancelled,
        pending,
        line_due,
        po_due,
    ) in (
        PurchaseLine.objects.filter(purchase__project_id__in=project_ids, purchase__is_deleted=False)
        .exclude(purchase__status='cancelled')
        .values_list(
            'purchase__project_id',
            'bom_line_id',
            'item_id',
            'quantity',
            'received_quantity',
            'cancelled_quantity',
            'pending_quantity',
            'due_date',
            'purchase__due_date',
        )
    ):
        if pending and pending > ZERO:
            if bom_line_id:
                pending_line[(pid, bom_line_id)] = pending_line.get((pid, bom_line_id), ZERO) + pending
            else:
                pending_item[(pid, item_id)] = pending_item.get((pid, item_id), ZERO) + pending
        open_qty = (qty or ZERO) - (received or ZERO) - (cancelled or ZERO) - (pending or ZERO)
        due = line_due or po_due
        if open_qty > ZERO and due is not None:
            key_pair = (pid, bom_line_id) if bom_line_id else (pid, item_id)
            target = promised_line if bom_line_id else promised_item
            prev = target.get(key_pair)
            if prev is None or due > prev:
                target[key_pair] = due

    rows = []
    for project in projects:
        lines, plan = planned.get(project.pk, ([], {}))
        if not lines:
            continue
        total = len(lines)
        ready = short_cnt = quarantine_cnt = mismatch_cnt = 0
        for line in lines:
            entry = plan[line.pk]
            used, _ordered, _unapproved = line_supply(entry)
            phys_ready = min(line.quantity, used + entry['available']) >= line.quantity
            if phys_ready:
                ready += 1
            if shortage(line, entry) > ZERO:
                short_cnt += 1
            p_qty = pending_line.get((project.pk, line.pk), ZERO) or pending_item.get((project.pk, line.item_id), ZERO)
            if p_qty > ZERO:
                quarantine_cnt += 1
            promised = promised_line.get((project.pk, line.pk)) or promised_item.get((project.pk, line.item_id))
            if not phys_ready and line.required_date and promised and promised > line.required_date:
                mismatch_cnt += 1
        pct = round(ready / total * 100, 1)
        if pct >= 100.0 and mismatch_cnt == 0 and quarantine_cnt == 0:
            continue
        rows.append(
            {
                'id': project.pk,
                'project': project.pk,
                'code': project.code,
                'title': f'{project.code} {project.name}',
                'project_name': project.name,
                'due_date': project.due_date,
                'total_lines': total,
                'ready_lines': ready,
                'kitting_pct': pct,
                'shortage_lines': short_cnt,
                'quarantine_lines': quarantine_cnt,
                'mismatch_lines': mismatch_cnt,
            }
        )
    rows.sort(
        key=lambda row: (row['mismatch_lines'] == 0, row['kitting_pct'], row['due_date'] or date.max, row['code'])
    )
    return rows


def summary(request):
    user = request.user
    selected_bucket = request.query_params.get('bucket')
    allowed = {
        'sales',
        'tasks',
        'production_tasks',
        'supervised_tasks',
        'approvals',
        'receipts',
        'drafts',
        'settlements',
        'overdue_purchases',
        'prepayments',
        'reconciliations',
        'pm_reconciliations',
        'pm_monthly_statements',
        'pm_logistics',
        'finance_logistics',
        'bank_records',
        'acceptance_bills',
        'inbox_files',
        'partner_bank_changes',
        'boss_approvals',
        'quoted_sales',
        'sale_receivables',
        'handover_projects',
        'approved_purchases',
        'shortage_projects',
        'revision_reviews',
        'contract_updates',
        'obsolete_parts',
        'hr_approvals',
        'hr_attendance_pending',
        'hr_payroll_tasks',
        'expense_claims',
        'kitting_projects',
        'low_stock',
        'expiring_warranties',
        'hr_lifecycle',
    }
    if selected_bucket and selected_bucket not in allowed:
        raise ValidationError('未知待办分类。')
    try:
        page_size = int(request.query_params.get('page_size', '20'))
    except (TypeError, ValueError):
        raise ValidationError('待办每页数量必须为 1 至 20。')
    if not 1 <= page_size <= 20:
        raise ValidationError('待办每页数量必须为 1 至 20。')

    def bucket(queryset, serializer, name):
        if selected_bucket and selected_bucket != name:
            return None
        try:
            page = int(request.query_params.get(f'{name}_page', '1'))
        except (TypeError, ValueError):
            raise ValidationError('待办页码必须为正整数。')
        if page < 1:
            raise ValidationError('待办页码必须为正整数。')
        selected = Paginator(queryset, page_size).get_page(page)
        data = {
            'page': selected.number,
            'page_size': page_size,
            'count': selected.paginator.count,
            'results': serializer(selected.object_list, many=True, context={'request': request}).data,
        }
        if name in {'tasks', 'production_tasks', 'supervised_tasks'}:
            data.update(
                queryset.aggregate(
                    overdue_count=Count('pk', filter=Q(due_date__lt=timezone.localdate())),
                    today_count=Count('pk', filter=Q(due_date=timezone.localdate())),
                )
            )
        return data

    result = {}
    if has_role(user, {'sales_manager'}):
        from ..models import SalesOrder
        from ..sales import SalesSerializer

        sales = (
            sales_for(user, SalesOrder.objects.all()).select_related('project', 'customer', 'manager').order_by('-id')
        )
        from .deletions import visible_rows

        # 已结项/已取消项目的销售单与管理员移入“已删除记录”的销售单不再是待跟进事项。
        sales = visible_rows(sales.exclude(status='cancelled').exclude(project__status__in=['closed', 'cancelled']))
        result['sales'] = bucket(sales, SalesSerializer, 'sales')
        # 已报价待签约单独列出，免得淹没在全部销售单里。
        result['quoted_sales'] = bucket(sales.filter(status='quoted'), SalesSerializer, 'quoted_sales')
        # 本人销售单关联项目的逾期应收：销售负责催款，与「交付与回款」同一读取范围（本人负责的销售单）。
        amount = DecimalField(max_digits=18, decimal_places=2)
        receivables = (
            Entry.objects.filter(
                kind='receivable',
                cancelled=False,
                project__sale__manager=user,
                project__sale__is_deleted=False,
                due_date__lt=timezone.localdate(),
            )
            .exclude(project__status__in=['closed', 'cancelled'])
            # 起算事件未发生的节点只有预计日期，客户尚未到付款条件，不催收。
            .exclude(AWAITING_TRIGGER)
            .select_related('project__customer', 'project__sale')
            .annotate(net_paid=Coalesce(Sum('payments__amount'), Value(ZERO), output_field=amount))
            .annotate(remaining=F('amount') - F('credit_amount') - F('net_paid'))
            .filter(remaining__gt=0)
            .order_by('due_date', 'pk')
        )
        result['sale_receivables'] = bucket(receivables, EntrySerializer, 'sale_receivables')
        if result['sale_receivables'] is not None:
            page = [row['id'] for row in result['sale_receivables']['results']]
            codes = dict(receivables.filter(pk__in=page).values_list('pk', 'project__sale__code'))
            for row in result['sale_receivables']['results']:
                row['sale_code'] = codes.get(row['id'])
    if has_role(user, BUSINESS_HR_APPROVERS) and (not selected_bucket or selected_bucket == 'hr_approvals'):
        from ..api.hr import HRRequestSerializer
        from ..models import HRRequest
        from . import hr

        hr_pending = hr.pending_approvals_for(
            user,
            HRRequest.objects.select_related('applicant', 'approver', 'project').order_by('start_date', 'pk'),
        )
        if hr_pending.exists():
            result['hr_approvals'] = bucket(hr_pending, HRRequestSerializer, 'hr_approvals')
    if has_role(user, HR_ADMINS) and (not selected_bucket or selected_bucket == 'hr_attendance_pending'):
        from ..models import HRAttendancePeriod, HRAttendanceRecord

        open_att = list(
            HRAttendancePeriod.objects.filter(status=HRAttendancePeriod.Status.OPEN)
            .annotate(
                pending_count=Count(
                    'records',
                    filter=Q(
                        records__is_deleted=False,
                        records__review_status=HRAttendanceRecord.ReviewStatus.PENDING_REVIEW,
                    ),
                ),
                record_count=Count('records', filter=Q(records__is_deleted=False)),
            )
            .order_by('-month')
        )
        att_rows = [
            {
                'id': p.pk,
                'month': p.month,
                'status': p.status,
                'record_count': p.record_count,
                'pending_count': p.pending_count,
            }
            for p in open_att
        ]
        if att_rows or has_role(user, {'hr_admin'}):
            result['hr_attendance_pending'] = bucket(att_rows, Plain, 'hr_attendance_pending')
    if (has_role(user, BUSINESS_HR_ADMINS | BUSINESS_FINANCE) or business_reports_allowed(user)) and (
        not selected_bucket or selected_bucket == 'hr_payroll_tasks'
    ):
        from ..models import HRPayrollPeriod

        statuses = set()
        if has_role(user, BUSINESS_HR_ADMINS):
            statuses.add(HRPayrollPeriod.Status.DRAFT)
        if has_role(user, BUSINESS_FINANCE):
            statuses.add(HRPayrollPeriod.Status.FINANCE_REVIEW)
        if business_reports_allowed(user):
            statuses.add(HRPayrollPeriod.Status.PENDING_APPROVAL)
        pay_periods = list(
            HRPayrollPeriod.objects.filter(status__in=statuses)
            .annotate(employee_count=Count('items', filter=Q(items__is_deleted=False)))
            .order_by('-month')
        )
        pay_rows = [
            {
                'id': p.pk,
                'month': p.month,
                'run_type': p.run_type,
                'run_type_label': p.get_run_type_display(),
                'status': p.status,
                'status_label': p.get_status_display(),
                'employee_count': p.employee_count,
            }
            for p in pay_periods
        ]
        if pay_rows:
            result['hr_payroll_tasks'] = bucket(pay_rows, Plain, 'hr_payroll_tasks')
    if has_role(user, HR_ADMINS) and (not selected_bucket or selected_bucket == 'hr_lifecycle'):
        lifecycle_rows = hr_lifecycle_alerts()
        if lifecycle_rows:
            result['hr_lifecycle'] = bucket(lifecycle_rows, Plain, 'hr_lifecycle')
    from . import expenses

    if has_role(user, expenses.CLAIM_APPROVERS) and (not selected_bucket or selected_bucket == 'expense_claims'):
        claim_rows = expenses.list_claims(user, {'scope': 'pending', 'page_size': 200})['results']
        if claim_rows:
            result['expense_claims'] = bucket(claim_rows, Plain, 'expense_claims')
    if not has_role(user, OPERATION_ROLES):
        return {key: value for key, value in result.items() if value is not None}
    projects = projects_for(user, Project.objects.all())
    tasks = with_task_flags(
        Task.objects.filter(Q(assignee=user) | Q(co_assignees=user), project__in=projects, status='open')
        .distinct()
        .select_related('project', 'assignee', 'delivery', 'entry')
        .prefetch_related('project__members', 'co_assignees')
        .exclude(project__status__in=['closed', 'cancelled'])
        .order_by(F('due_date').asc(nulls_last=True), 'pk')
    )
    result['tasks'] = bucket(tasks, TaskSerializer, 'tasks')
    supervised = supervised_tasks(
        user.pk,
        with_task_flags(
            Task.objects.filter(project__in=projects, status='open')
            .exclude(project__status__in=['closed', 'cancelled'])
            .select_related('project', 'assignee', 'delivery', 'entry')
            .prefetch_related('project__members', 'co_assignees')
        ),
    ).order_by(F('due_date').asc(nulls_last=True), 'pk')
    result['supervised_tasks'] = bucket(supervised, TaskSerializer, 'supervised_tasks')
    if result['tasks'] is not None and result['supervised_tasks'] is not None:
        # 「任务逾期」卡片要包含我负责确认的逾期任务；与本人任务重叠的只算一次。
        overdue = Q(due_date__lt=timezone.localdate())
        result['tasks']['overdue_total'] = len(
            set(tasks.filter(overdue).values_list('pk', flat=True))
            | set(supervised.filter(overdue).values_list('pk', flat=True))
        )
    if has_role(user, MANAGERS) and (not selected_bucket or selected_bucket == 'handover_projects'):
        result['handover_projects'] = bucket(list(handover_projects(user)), Plain, 'handover_projects')
    if has_role(user, PRODUCTION_MANAGERS) and (not selected_bucket or selected_bucket == 'kitting_projects'):
        kitting_rows = kitting_projects(user)
        if kitting_rows:
            result['kitting_projects'] = bucket(kitting_rows, Plain, 'kitting_projects')
    if has_role(user, {'production_manager'}):
        production_tasks = with_task_flags(
            Task.objects.filter(
                project__in=projects_for(user, Project.objects.all(), PRODUCTION_MANAGERS),
                kind__in=PRODUCTION_TASK_KINDS,
                status='open',
            )
            .exclude(project__status__in=['closed', 'cancelled'])
            .select_related('project', 'assignee', 'delivery', 'entry')
            .prefetch_related('project__members', 'co_assignees')
            .order_by(F('due_date').asc(nulls_last=True), 'pk')
        )
        result['production_tasks'] = bucket(production_tasks, TaskSerializer, 'production_tasks')
    purchases = (
        buy_kinds.scope(user, PurchaseOrder.objects.filter(project__in=projects))
        .select_related('project', 'supplier', 'created_by')
        .prefetch_related('lines__item', 'lines__bom_line', 'lines__revision__old_item', 'project__members')
        .order_by('due_date', 'pk')
    )

    def wanted(name):
        """只请求某一分类时，其他分类不再做额外查询（bucket 本来也会返回 None）。"""
        return not selected_bucket or selected_bucket == name

    if has_role(user, BUSINESS_PURCHASE_APPROVERS) and wanted('approvals'):
        approvals, _ = approvable_purchases(user, purchases)
        # 整单反审和按次冲回的避嫌范围不同，均按服务端实际办理权限筛选，先筛再分页。
        candidates = pending_orders(purchases).filter(
            project__in=projects_for(user, Project.objects.all(), BUSINESS_PURCHASE_APPROVERS)
        )
        requests = pending_by_order(
            candidates.select_related('project').prefetch_related(None).prefetch_related('project__members'), user
        )
        reviewable = [pk for pk, pending in requests.items() if pending['can_review']]
        if reviewable:
            # 反审往往是较早的单据，不能等工作台截取首页后才按待办类型排序。
            approvals = (approvals | purchases.filter(pk__in=reviewable)).order_by(
                Case(When(pk__in=reviewable, then=0), default=1), 'due_date', 'pk'
            )
        result['approvals'] = bucket(approvals, PurchaseSerializer, 'approvals')
        result['approvals']['reversal_count'] = len(reviewable)
    if has_role(user, WAREHOUSE):
        result['receipts'] = bucket(
            purchases.filter(status__in=['approved', 'partial']), PurchaseSerializer, 'receipts'
        )
    if has_role(user, PURCHASERS):
        result['drafts'] = bucket(purchases.filter(status='draft', created_by=user), PurchaseSerializer, 'drafts')
        # 批准后还没发合同、也没到货的本人采购：提醒采购员归档合同、向供应商下单。
        approved = purchases.filter(status='approved', created_by=user, contract_versions__isnull=True).distinct()
        result['approved_purchases'] = bucket(approved, PurchaseSerializer, 'approved_purchases')
        if wanted('shortage_projects'):
            result['shortage_projects'] = bucket(shortage_projects(user), Plain, 'shortage_projects')
        if wanted('revision_reviews'):
            # 换版后已批准采购里转成新版的明细：向供应商确认新图（可调价）或取消，确认前仓库不能收货。
            reviews = purchases.filter(
                project__in=projects_for(user, Project.objects.all(), PURCHASERS),
                pk__in=pending_reviews().values('purchase_id'),
            )
            if reviews.exists():
                result['revision_reviews'] = bucket(reviews, PurchaseSerializer, 'revision_reviews')
        if wanted('contract_updates'):
            # 已归档合同的采购单按新图改单后，合同内容与签署版本不一致：提醒与供应商确认后归档新版本。
            from .purchase_contract import stale_contracts

            scoped = purchases.filter(
                project__in=projects_for(user, Project.objects.all(), PURCHASERS),
                status__in=['approved', 'partial', 'received'],
            )
            stale = stale_contracts(user, scoped)
            if stale:
                result['contract_updates'] = bucket(
                    purchases.filter(pk__in=stale), PurchaseSerializer, 'contract_updates'
                )
    if has_role(user, PARTS_READERS) and wanted('obsolete_parts'):
        rows = list(obsolete_projects(user))
        if rows:
            result['obsolete_parts'] = bucket(rows, Plain, 'obsolete_parts')
    if has_role(user, PURCHASERS | WAREHOUSE) and wanted('overdue_purchases'):
        overdue = (
            purchases.filter(status__in=['approved', 'partial'])
            .filter(
                Q(lines__due_date__lt=timezone.localdate())
                | Q(lines__due_date__isnull=True, due_date__lt=timezone.localdate()),
                lines__quantity__gt=F('lines__received_quantity')
                + F('lines__cancelled_quantity')
                + F('lines__pending_quantity')
                - F('lines__replace_quantity'),
            )
            .distinct()
        )
        if overdue.exists():
            result['overdue_purchases'] = bucket(overdue, PurchaseSerializer, 'overdue_purchases')
    if has_role(user, PURCHASERS | WAREHOUSE) and wanted('low_stock'):
        from .inventory import low_stocks

        low_rows = low_stocks(user)['results']
        if low_rows:
            result['low_stock'] = bucket(low_rows, Plain, 'low_stock')
    if has_role(user, MANAGERS | {'sales_manager'} | PRODUCTION_MANAGERS) and wanted('expiring_warranties'):
        from .delivery_ledger import expiring_rows

        warranty_rows = expiring_rows(user)
        if warranty_rows:
            result['expiring_warranties'] = bucket(warranty_rows, Plain, 'expiring_warranties')
    if has_role(user, MONEY_READERS):
        amount = DecimalField(max_digits=18, decimal_places=2)
        entries = with_sources(
            Entry.objects.filter(project__in=projects_for(user, Project.objects.all(), MONEY_READERS))
            .exclude(project__status='closed')
            .select_related('project')
            .annotate(net_paid=Coalesce(Sum('payments__amount'), Value(ZERO), output_field=amount))
            .annotate(remaining=F('amount') - F('credit_amount') - F('net_paid'))
            .filter(Q(remaining__lt=0) | Q(remaining__gt=0))
            .order_by('due_date', 'pk')
        )
        entries = due_entries(entries, timezone.localdate())
        result['settlements'] = bucket(entries, EntrySerializer, 'settlements')
    if wanted('boss_approvals') and has_role(user, boss_approval.DECIDERS):
        to_decide = boss_approval.waiting(user)
        if to_decide:
            result['boss_approvals'] = bucket(to_decide, Plain, 'boss_approvals')
    if has_role(user, BUSINESS_PURCHASE_MANAGER):
        from ..api.reconciliation import ReconciliationSerializer
        from ..models import Reconciliation, SupplierStatement
        from .reconciliation import with_snapshot_sources

        if wanted('pm_reconciliations'):
            pm_recs = with_snapshot_sources(
                Reconciliation.objects.filter(
                    status='pm_review',
                    entry__purchase__isnull=False,
                    entry__project__in=projects_for(
                        user, Project.objects.all(), BUSINESS_PURCHASE_MANAGER, stock_pool=True
                    ),
                    entry__purchase__kind__in=buy_kinds.kinds_of(user),
                )
            ).order_by('id')
            if pm_recs.exists():
                result['pm_reconciliations'] = bucket(pm_recs, ReconciliationSerializer, 'pm_reconciliations')
        if wanted('pm_monthly_statements'):
            pm_stmts = list(
                SupplierStatement.objects.filter(
                    void_reason='',
                    review_status=SupplierStatement.ReviewStatus.PENDING_REVIEW,
                )
                .filter(Q(kind='') | Q(kind__in=buy_kinds.kinds_of(user)))
                .select_related('supplier', 'created_by')
                .order_by('-month', 'id')
            )
            stmt_rows = [
                {
                    'id': stmt.pk,
                    'supplier': stmt.supplier_id,
                    'supplier_name': stmt.supplier.name,
                    'month': stmt.month,
                    'kind': stmt.kind,
                    'kind_label': buy_kinds.LABELS.get(stmt.kind, '全部') if stmt.kind else '全部',
                    'closing': format(stmt.closing, '.2f'),
                    'received': format(stmt.received, '.2f'),
                    'submitted_by': (stmt.created_by.display_name or stmt.created_by.username)
                    if stmt.created_by
                    else '',
                    'submitted_at': stmt.created_at.isoformat(),
                    'reason': stmt.reason,
                }
                for stmt in pm_stmts
            ]
            if stmt_rows:
                result['pm_monthly_statements'] = bucket(stmt_rows, Plain, 'pm_monthly_statements')
        if wanted('pm_logistics'):
            from ..models import LogisticsExpense
            from . import logistics as logistics_service

            pm_logs = list(
                LogisticsExpense.objects.filter(status=LogisticsExpense.Status.PM_REVIEW)
                .select_related('project', 'created_by', 'reviewed_by', 'paid_by')
                .order_by('-ship_date', 'id')
            )
            if pm_logs:
                result['pm_logistics'] = bucket(
                    [logistics_service.serialize(r) for r in pm_logs], Plain, 'pm_logistics'
                )
    if has_role(user, FINANCE | MANAGERS):
        from ..api.reconciliation import BankSerializer, ReconciliationSerializer, bank_list
        from ..models import BankRecord, Reconciliation
        from .banking import with_remaining
        from .reconciliation import with_snapshot_sources

        # 各分类自带项目范围：预付款核准按经理范围（含补库采购的公共备库），对账确认按本人项目范围。
        pending = with_snapshot_sources(Reconciliation.objects.filter(status='draft')).order_by('id')
        if has_role(user, BUSINESS_MANAGERS) and wanted('prepayments'):
            prepayments = pending.filter(
                kind='prepayment',
                entry__project__in=projects_for(user, Project.objects.all(), BUSINESS_MANAGERS, stock_pool=True),
            ).exclude(created_by=user)
            if prepayments.exists():
                result['prepayments'] = bucket(prepayments, ReconciliationSerializer, 'prepayments')
        if has_role(user, BUSINESS_FINANCE):
            statements = pending.exclude(kind='prepayment').filter(entry__project__in=projects)
            if wanted('reconciliations') and statements.exists():
                result['reconciliations'] = bucket(statements, ReconciliationSerializer, 'reconciliations')
            if wanted('finance_logistics'):
                from ..models import LogisticsExpense
                from . import logistics as logistics_service

                fin_logs = list(
                    LogisticsExpense.objects.filter(status=LogisticsExpense.Status.APPROVED)
                    .select_related('project', 'created_by', 'reviewed_by', 'paid_by')
                    .order_by('-ship_date', 'id')
                )
                if fin_logs:
                    result['finance_logistics'] = bucket(
                        [logistics_service.serialize(r) for r in fin_logs], Plain, 'finance_logistics'
                    )
            from . import partner_bank_changes

            if wanted('partner_bank_changes'):
                # 自己登记的不能自己确认，不算本人的待办。
                changes = [row for row in partner_bank_changes.listed(user, {}) if row['can_decide']]
                if changes:
                    result['partner_bank_changes'] = bucket(changes, Plain, 'partner_bank_changes')
        if has_role(user, FINANCE):
            banks = (
                bank_list(with_remaining(BankRecord.objects.filter(void_reason='')))
                .filter(net_remaining__gt=0)
                .select_related('project')
                .order_by('date', 'id')
            )
            if wanted('bank_records') and banks.exists():
                result['bank_records'] = bucket(banks, BankSerializer, 'bank_records')
            from ..api.bills import AcceptanceBillSerializer, bill_list
            from ..models import AcceptanceBill
            from . import bills as bill_service

            open_bills = (
                bill_list(bill_service.with_remaining(AcceptanceBill.objects.filter(void_reason='')))
                .filter(net_remaining__gt=0)
                .select_related('project')
                .order_by('trade_date', 'id')
            )
            if wanted('acceptance_bills') and open_bills.exists():
                result['acceptance_bills'] = bucket(open_bills, AcceptanceBillSerializer, 'acceptance_bills')
    from . import inbox

    if wanted('inbox_files') and has_role(user, inbox.ROLES):
        waiting = inbox.waiting_files(user)
        if waiting:
            result['inbox_files'] = bucket(waiting, Plain, 'inbox_files')
    return {key: value for key, value in result.items() if value is not None}


def hr_lifecycle_alerts():
    """在职员工试用期转正与劳动合同到期（前后 30 天内）提醒。"""
    from apps.accounts.models import User

    today = timezone.localdate()
    start = today - timedelta(days=30)
    end = today + timedelta(days=30)
    users = User.objects.filter(is_active=True).filter(
        Q(probation_end_date__range=(start, end)) | Q(contract_end_date__range=(start, end))
    )
    rows = []
    for u in users:
        for field_name, kind, label in (
            ('probation_end_date', 'probation', '试用期转正'),
            ('contract_end_date', 'contract', '劳动合同到期'),
        ):
            dt = getattr(u, field_name)
            if dt and start <= dt <= end:
                rows.append(
                    {
                        'id': f'{u.pk}-{kind}',
                        'user': u.pk,
                        'username': u.username,
                        'name': u.display_name or u.username,
                        'department': u.department or '',
                        'kind': kind,
                        'kind_label': label,
                        'due_date': dt.isoformat(),
                        'days_left': (dt - today).days,
                    }
                )
    rows.sort(key=lambda r: (r['days_left'], r['name']))
    return rows


def push_reminders(actor, key):
    """管理员/经理/财务一键推送当前逾期与临期预警卡片到企业微信责任岗位。"""
    from apps.core import wecom
    from apps.core.actions import perform
    from apps.core.models import AuditLog

    def execute(user):
        today = timezone.localdate()
        soon = today + timedelta(days=3)
        groups = []
        sent_cards = 0
        total_recipients = 0

        # 1. 待审批采购单
        pending_pos = PurchaseOrder.objects.filter(status='submitted').count()
        if pending_pos:
            targets = wecom.users_with_roles(BUSINESS_PURCHASE_APPROVERS)
            res = wecom.send_card(
                targets,
                f'待审批采购提醒（{pending_pos} 单）',
                f'截至 {today}，共有 {pending_pos} 张采购单等待审批，请及时登录 ERP 审核以免延误交期。',
                '/purchases',
            )
            sent_cards += 1 if res.get('sent', 0) > 0 else 0
            total_recipients += res.get('sent', 0)
            groups.append({'kind': 'pending_po', 'count': pending_pos, **res})

        # 2. 已逾期或 3 天内到期未收货采购
        orders = (
            PurchaseOrder.objects.filter(status__in=['approved', 'partial'])
            .filter(
                Q(lines__due_date__lte=soon) | Q(lines__due_date__isnull=True, due_date__lte=soon),
                lines__quantity__gt=F('lines__received_quantity')
                + F('lines__cancelled_quantity')
                + F('lines__pending_quantity')
                - F('lines__replace_quantity'),
            )
            .distinct()
        )
        for kind, targets in buy_kinds.audiences(wecom.users_with_roles(PURCHASERS)).items():
            due_pos = (orders.filter(kind=kind) if kind else orders).count()
            if not due_pos:
                continue
            res = wecom.send_card(
                targets,
                f'采购交期预警（{due_pos} 单逾期或3日内到期）',
                f'截至 {today}，有 {due_pos} 张在途采购单已逾期或将在 3 天内到期，请及时催料。',
                '/purchases',
            )
            sent_cards += 1 if res.get('sent', 0) > 0 else 0
            total_recipients += res.get('sent', 0)
            groups.append({'kind': 'due_po', 'count': due_pos, **res})

        # 3. 逾期应收/应付
        amount = DecimalField(max_digits=18, decimal_places=2)
        overdue_entries = (
            Entry.objects.filter(cancelled=False, due_date__lt=today)
            .exclude(project__status='closed')
            .annotate(net_paid=Coalesce(Sum('payments__amount'), Value(ZERO), output_field=amount))
            .annotate(remaining=F('amount') - F('credit_amount') - F('net_paid'))
            .filter(remaining__gt=0)
            .count()
        )
        if overdue_entries:
            targets = wecom.users_with_roles(FINANCE)
            res = wecom.send_card(
                targets,
                f'逾期应收应付提醒（{overdue_entries} 笔）',
                f'截至 {today}，共有 {overdue_entries} 笔应收/应付款项已逾期未结清，请及时催收或安排付款。',
                '/finance',
            )
            sent_cards += 1 if res.get('sent', 0) > 0 else 0
            total_recipients += res.get('sent', 0)
            groups.append({'kind': 'overdue_entries', 'count': overdue_entries, **res})

        # 4. 低安全库存预警
        from .inventory import low_stocks

        for kind, targets in buy_kinds.audiences(wecom.users_with_roles(PURCHASERS)).items():
            low_cnt = low_stocks(user, kind=kind)['count']
            if not low_cnt:
                continue
            res = wecom.send_card(
                targets,
                f'安全库存低位预警（{low_cnt} 种物料）',
                f'截至 {today}，有 {low_cnt} 种常备物料低于安全库存下限，请前往库存页查看并安排补库。',
                '/inventory?section=low-stock',
            )
            sent_cards += 1 if res.get('sent', 0) > 0 else 0
            total_recipients += res.get('sent', 0)
            groups.append({'kind': 'low_stock', 'count': low_cnt, **res})

        # 5. 已交付设备质保 60 天内到期提醒
        from .delivery_ledger import expiring_rows

        expiring = expiring_rows(user)
        if expiring:
            targets = wecom.users_with_roles(MANAGERS | PRODUCTION_MANAGERS | {'sales_manager'})
            res = wecom.send_card(
                targets,
                f'设备质保即将到期提醒（{len(expiring)} 批）',
                f'截至 {today}，未来 60 天内共有 {len(expiring)} 批已交付设备质保到期，请提前对接客户维保/续保。',
                '/projects?section=equipment',
            )
            sent_cards += 1 if res.get('sent', 0) > 0 else 0
            total_recipients += res.get('sent', 0)
            groups.append({'kind': 'expiring_warranties', 'count': len(expiring), **res})

        # 6. 员工试用期转正与劳动合同到期（30 天内）提醒
        lifecycle = hr_lifecycle_alerts()
        if lifecycle:
            targets = wecom.users_with_roles(HR_ADMINS)
            res = wecom.send_card(
                targets,
                f'员工试用期 / 劳动合同到期提醒（{len(lifecycle)} 项）',
                f'截至 {today}，共有 {len(lifecycle)} 项员工试用期转正或劳动合同续签即将到期，请及时在账号资料中处理。',
                '/settings?section=users',
            )
            sent_cards += 1 if res.get('sent', 0) > 0 else 0
            total_recipients += res.get('sent', 0)
            groups.append({'kind': 'hr_lifecycle', 'count': len(lifecycle), **res})

        AuditLog.objects.create(
            actor=user,
            operation='workbench.push_reminders',
            resource='company:1',
            detail={'sent_cards': sent_cards, 'total_recipients': total_recipients, 'groups': len(groups)},
        )
        return {
            'enabled': wecom.config_public()['enabled'],
            'sent_cards': sent_cards,
            'total_recipients': total_recipients,
            'groups': groups,
        }

    return perform(
        actor=actor,
        key=key,
        operation='workbench.push_reminders',
        payload={'date': timezone.localdate().isoformat()},
        authorize=lambda user: require_role(user, FINANCE | MANAGERS),
        execute=execute,
    )
