"""员工费用报销与公司级日常运营费用服务：补齐现场差旅/零采挂项目成本与公司级支出银行核销闭环。"""

from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core import ai
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import (
    ADMIN,
    ALL_ROLES,
    BUSINESS_CLAIM_APPROVERS,
    BUSINESS_FINANCE,
    BUSINESS_HR_ADMINS,
    BUSINESS_MANAGERS,
    FINANCE,
    HR_ADMINS,
    MANAGERS,
    has_role,
    project_allowed,
    projects_for,
    reports_allowed,
    require_role,
)

from ..models import CompanyExpense, Entry, ExpenseClaim, HRRequest, Payment, Project, Task, TimeEntry
from . import approval_flows, invoice_claims, paper_reading, tabular
from .boss_approval import approval_label, expense_created, target_closed
from .common import ZERO, audit, day, fields, identity, lookup, number, rounded, save, state, text

CLAIM_CATEGORY_LABELS = dict(ExpenseClaim.Category.choices)
CLAIM_STATUS_LABELS = dict(ExpenseClaim.Status.choices)
COMPANY_CAT_LABELS = dict(CompanyExpense.Category.choices)
CLAIM_APPROVERS = BUSINESS_CLAIM_APPROVERS


# ---------------------------------------------------------------------------
# 公司级非项目日常运营费用
# ---------------------------------------------------------------------------


def serialize_company_expense(exp):
    matched = exp.bank_matches.aggregate(total=Sum('amount'))['total'] or ZERO
    return {
        'id': exp.pk,
        'category': exp.category,
        'category_label': COMPANY_CAT_LABELS.get(exp.category, exp.category),
        'title': exp.title,
        'amount': f'{exp.amount:.2f}',
        'date': str(exp.date),
        'payee': exp.payee,
        'note': exp.note,
        'cancelled': exp.cancelled,
        'cancel_reason': exp.cancel_reason,
        'boss_approval': approval_label(exp),
        'bank_matched': f'{rounded(matched):.2f}',
        'bank_unmatched': f'{rounded(max(ZERO, exp.amount - matched)):.2f}',
        'created_by_name': (exp.created_by.display_name or exp.created_by.username) if exp.created_by_id else '',
        'created_at': exp.created_at.isoformat() if exp.created_at else None,
    }


def require_company_expense_reader(user):
    if not (has_role(user, FINANCE | ADMIN) or reports_allowed(user)):
        raise PermissionDenied('仅财务、管理员或授权总经理可查看公司日常费用。')


def list_company_expenses(user, params, *, export=False):
    require_company_expense_reader(user)
    qs = CompanyExpense.objects.select_related('created_by').order_by('-date', '-id')
    if str(params.get('include_cancelled') or '').lower() not in {'true', '1', 'yes'}:
        qs = qs.filter(cancelled=False)
    category = str(params.get('category') or '').strip()
    if category:
        if category not in CompanyExpense.Category.values:
            raise ValidationError({'category': '请选择有效的费用类别。'})
        qs = qs.filter(category=category)
    month = str(params.get('month') or '').strip()
    if month:
        if len(month) != 7 or month[4] != '-' or not month[:4].isdigit() or not month[5:].isdigit():
            raise ValidationError({'month': '月份格式应为 YYYY-MM。'})
        qs = qs.filter(date__year=int(month[:4]), date__month=int(month[5:]))
    search = str(params.get('search') or '').strip()
    if search:
        qs = qs.filter(Q(title__icontains=search) | Q(payee__icontains=search) | Q(note__icontains=search))

    rows = list(qs)
    active_total = sum((r.amount for r in rows if not r.cancelled), ZERO)
    if export:
        tabular.check_export_size(len(rows))
        headers = ['类别', '费用事项', '发生日期', '金额', '收款方', '银行已核销', '状态', '备注']
        body = [
            [
                s['category_label'],
                s['title'],
                s['date'],
                s['amount'],
                s['payee'],
                s['bank_matched'],
                '已取消' if s['cancelled'] else '有效',
                s['note'],
            ]
            for s in (serialize_company_expense(r) for r in rows)
        ]
        return tabular.document(
            'company-expenses', headers, body, str(params.get('file_format') or 'xlsx'), numeric={3, 5}
        )

    try:
        page = max(1, int(params.get('page', 1)))
        page_size = max(1, min(200, int(params.get('page_size', 20))))
    except (TypeError, ValueError):
        raise ValidationError('页码与每页条数须为正整数。')
    start = (page - 1) * page_size
    return {
        'count': len(rows),
        'page': page,
        'page_size': page_size,
        'total_amount': f'{rounded(active_total):.2f}',
        'results': [serialize_company_expense(r) for r in rows[start : start + page_size]],
    }


def create_company_expense(actor, key, data):
    fields(data, {'category', 'title', 'amount', 'date', 'payee', 'note'})
    category = text(data, 'category', default=CompanyExpense.Category.OTHER, maximum=20)
    if category not in CompanyExpense.Category.values:
        raise ValidationError({'category': '请选择有效的公司费用类别。'})
    title = text(data, 'title', maximum=150)
    amount = number(data.get('amount'), 'amount', places=2, positive=True)
    exp_date = day(data, 'date')
    payee = text(data, 'payee', default='', maximum=150)
    note = text(data, 'note', default='', maximum=500)

    def execute(user):
        exp = save(
            CompanyExpense(category=category, title=title, amount=amount, date=exp_date, payee=payee, note=note),
            user,
        )
        audit(
            user, 'companyexpense.create', exp, category=category, title=title, amount=str(amount), date=str(exp_date)
        )
        expense_created(user, exp)
        return serialize_company_expense(exp)

    return perform(
        actor=actor,
        key=key,
        operation='companyexpense.create',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def cancel_company_expense(actor, key, expense_id, data):
    fields(data, {'reason'})
    reason = text(data, 'reason', maximum=500)
    eid = identity(expense_id, 'company_expense')

    def execute(user):
        exp = get_object_or_404(CompanyExpense.objects.select_for_update(), pk=eid)
        if exp.cancelled:
            raise Conflict('该费用已取消。')
        if hasattr(exp, 'logistics_expense'):
            raise Conflict('该费用由「快递与物流费」单据生成，请前往「采购 → 快递与物流费」办理作废。')
        if exp.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
            raise Conflict('该费用已与银行流水核销，请先撤销银行匹配后再取消。')
        exp.cancelled = True
        exp.cancel_reason = reason
        save(exp, user)
        target_closed(user, exp, f'费用已取消：{reason}')
        audit(user, 'companyexpense.cancel', exp, reason=reason)
        return serialize_company_expense(exp)

    return perform(
        actor=actor,
        key=key,
        operation='companyexpense.cancel',
        payload={'id': eid, 'reason': reason},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


# ---------------------------------------------------------------------------
# 员工费用报销（差旅 / 现场零采 / 运费 / 售后维保 / 办公）
# ---------------------------------------------------------------------------


def visible_claims(user, queryset=None):
    require_role(user, ALL_ROLES)
    qs = ExpenseClaim.objects.all() if queryset is None else queryset
    if has_role(user, FINANCE | ADMIN) or reports_allowed(user):
        return qs
    cond = Q(applicant=user)
    if has_role(user, MANAGERS):
        # 项目报销由负责或参与该项目的经理审批；公司类报销归人事行政与财务，经理身份看不到他人的公司类报销。
        cond |= Q(project__in=projects_for(user, Project.objects.all(), MANAGERS))
    if has_role(user, HR_ADMINS):
        cond |= Q(project__isnull=True)
    if approval_flows.is_configured('expense_claim_project') or approval_flows.is_configured('expense_claim_company'):
        from ..models import ApprovalInstance

        inst_rows = ApprovalInstance.objects.filter(
            flow_key__in=['expense_claim_project', 'expense_claim_company'], active=True
        )
        extra_ids = []
        for inst in inst_rows:
            try:
                cid = int(inst.resource.split(':', 1)[1])
            except (IndexError, ValueError):
                continue
            if approval_flows.user_in_instance(user, inst):
                extra_ids.append(cid)
        if extra_ids:
            cond |= Q(pk__in=extra_ids)
    return qs.filter(cond).distinct()


def can_approve_claim(user, claim):
    if claim.status != ExpenseClaim.Status.SUBMITTED:
        return False
    if claim.applicant_id == user.pk:
        return False
    inst = approval_flows.active_instance(f'expenseclaim:{claim.pk}')
    if inst is not None and inst.status == 'pending':
        ok, _ = approval_flows.can_approve(user, inst, project=claim.project, exclude_user_ids={claim.applicant_id})
        return ok
    if claim.project_id:
        return project_allowed(user, claim.project, BUSINESS_MANAGERS)
    # 公司类报销（不挂项目）：人事行政审批、财务审核，见岗位职责。
    return has_role(user, BUSINESS_FINANCE | BUSINESS_HR_ADMINS)


def serialize_claim(claim, user=None):
    can_app = can_approve_claim(user, claim) if user else False
    can_pay = bool(user and has_role(user, FINANCE) and claim.status == ExpenseClaim.Status.APPROVED)
    return {
        'id': claim.pk,
        'code': claim.code,
        'applicant': claim.applicant_id,
        'applicant_name': claim.applicant.display_name or claim.applicant.username,
        'category': claim.category,
        'category_label': CLAIM_CATEGORY_LABELS.get(claim.category, claim.category),
        'project': claim.project_id,
        'project_code': claim.project.code if claim.project_id else '',
        'project_name': claim.project.name if claim.project_id else '公司日常费用',
        'project_basis': claim.project_basis,
        'task': claim.task_id,
        'task_title': claim.task.title if claim.task_id else '',
        'expense_date': str(claim.expense_date),
        'amount': f'{claim.amount:.2f}',
        'title': claim.title,
        'detail': claim.detail,
        'status': claim.status,
        'status_label': CLAIM_STATUS_LABELS.get(claim.status, claim.status),
        'boss_approval': approval_label(claim) if claim.status == ExpenseClaim.Status.APPROVED else '',
        'approver_name': (claim.approver.display_name or claim.approver.username) if claim.approver_id else '',
        'approved_at': claim.approved_at.isoformat() if claim.approved_at else None,
        'approval_note': claim.approval_note,
        'paid_by_name': (claim.paid_by.display_name or claim.paid_by.username) if claim.paid_by_id else '',
        'pay_date': str(claim.pay_date) if claim.pay_date else '',
        'finance_note': claim.finance_note,
        'entry': claim.entry_id,
        'company_expense': claim.company_expense_id,
        'document_count': claim.documents.count(),
        'can_submit': bool(user and claim.applicant_id == user.pk and claim.status in {'draft', 'rejected'}),
        'can_edit': bool(user and claim.applicant_id == user.pk and claim.status in {'draft', 'rejected'}),
        # 已审核待核付的报销填错时，财务可退回申请人修改，改完重新提交审核。
        'can_send_back': bool(
            user and has_role(user, BUSINESS_FINANCE) and claim.status == ExpenseClaim.Status.APPROVED
        ),
        'can_cancel': bool(
            user
            and (claim.applicant_id == user.pk or has_role(user, ADMIN))
            and claim.status in {'draft', 'submitted', 'rejected'}
        ),
        'can_approve': can_app,
        'can_pay': can_pay,
        'can_unpay': bool(user and has_role(user, FINANCE) and claim.status == ExpenseClaim.Status.PAID),
        # 同一张发票在别的报销单里出现过：审批和核付前提示。
        'duplicate_tickets': [
            {'number': number, 'code': code}
            for number, code in paper_reading.used_tickets(
                paper_reading.claim_numbers(claim.ticket_numbers, claim.detail), viewer=user, exclude=claim.pk
            ).items()
        ]
        if can_app or can_pay
        else [],
        'self_requested': bool(user and claim.applicant_id == user.pk),
        'created_at': claim.created_at.isoformat() if claim.created_at else None,
    }


def list_claims(user, params):
    qs = visible_claims(
        user,
        ExpenseClaim.objects.select_related('applicant', 'project', 'task', 'approver', 'paid_by').order_by(
            '-expense_date', '-id'
        ),
    )
    scope = str(params.get('scope') or '').strip()
    if scope == 'mine':
        qs = qs.filter(applicant=user)
    elif scope == 'pending':
        if has_role(user, BUSINESS_FINANCE):
            qs = qs.filter(status__in=[ExpenseClaim.Status.SUBMITTED, ExpenseClaim.Status.APPROVED])
        else:
            qs = qs.filter(status=ExpenseClaim.Status.SUBMITTED)
    status = str(params.get('status') or '').strip()
    if status:
        if status not in ExpenseClaim.Status.values:
            raise ValidationError({'status': '请选择有效的报销单状态。'})
        qs = qs.filter(status=status)
    project_raw = str(params.get('project') or '').strip()
    if project_raw and project_raw != 'all':
        qs = qs.filter(project_id=identity(project_raw, 'project'))
    search = str(params.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(code__icontains=search)
            | Q(title__icontains=search)
            | Q(applicant__display_name__icontains=search)
            | Q(applicant__username__icontains=search)
            | Q(project__code__icontains=search)
            | Q(project__name__icontains=search)
        )
    rows = list(qs)
    if scope == 'pending':
        rows = [
            r
            for r in rows
            if can_approve_claim(user, r)
            or (has_role(user, BUSINESS_FINANCE) and r.status == ExpenseClaim.Status.APPROVED)
        ]
    try:
        page = max(1, int(params.get('page', 1)))
        page_size = max(1, min(200, int(params.get('page_size', 20))))
    except (TypeError, ValueError):
        raise ValidationError('页码与每页条数须为正整数。')
    start = (page - 1) * page_size
    total_amount = sum((r.amount for r in rows if r.status != ExpenseClaim.Status.CANCELLED), ZERO)
    return {
        'count': len(rows),
        'page': page,
        'page_size': page_size,
        'total_amount': f'{rounded(total_amount):.2f}',
        'ai': ai.status(),
        'results': [serialize_claim(r, user) for r in rows[start : start + page_size]],
    }


def _claim_values(data):
    category = text(data, 'category', default=ExpenseClaim.Category.TRAVEL, maximum=20)
    if category not in ExpenseClaim.Category.values:
        raise ValidationError({'category': '请选择有效的报销类别。'})
    return {
        'category': category,
        'expense_date': day(data, 'expense_date'),
        'amount': number(data.get('amount'), 'amount', places=2, positive=True),
        'title': text(data, 'title', maximum=150),
        'detail': text(data, 'detail', default='', maximum=2000),
    }


def _claim_scope(user, data):
    project = None
    if data.get('project') not in (None, ''):
        project = lookup(Project, data['project'], 'project')
        state(project, {'active', 'delivering', 'warranty'})
        if not (has_role(user, ADMIN | FINANCE) or project_allowed(user, project)):
            raise PermissionDenied('只能关联您参与或有权限访问的项目。')
    task = None
    if data.get('task') not in (None, ''):
        if project is None:
            raise ValidationError({'task': '关联任务时必须先选择所属项目。'})
        task = lookup(Task, data['task'], 'task', project=project)
    return project, task


OPEN_PROJECTS = {'active', 'delivering', 'warranty'}


def _project_label(project):
    return f'{project.code} · {project.name}'


def claim_projects(user):
    """本人报销可以挂的项目。"""
    allowed = Project.objects.filter(status__in=OPEN_PROJECTS)
    if not has_role(user, ADMIN | FINANCE):
        allowed = allowed.filter(Q(manager=user) | Q(members=user)).distinct()
    return allowed


def suggest_project(user, when):
    """报销日期当天该员工最可能归属的项目：已批准出差申请 > 当天工时 > 当天在办任务，只取唯一结果。

    返回 {'project', 'label', 'basis', 'candidates'}；多个候选时不替员工选，只列出候选。
    """
    allowed_ids = set(claim_projects(user).values_list('pk', flat=True))
    trips = list(
        HRRequest.objects.filter(
            applicant=user,
            category=HRRequest.Category.BUSINESS_TRIP,
            status=HRRequest.Status.APPROVED,
            project_id__in=allowed_ids,
            start_date__lte=when,
        )
        .filter(Q(actual_end_date__gte=when) | Q(actual_end_date__isnull=True, end_date__gte=when))
        .select_related('project')
        .order_by('-start_date', '-pk')
    )
    hours = list(
        Project.objects.filter(
            pk__in=TimeEntry.objects.filter(
                user=user, date=when, reversal_of__isnull=True, hours__gt=0, task__project_id__in=allowed_ids
            ).values('task__project')
        )
    )
    working = Task.objects.filter(Q(assignee=user) | Q(co_assignees=user), project_id__in=allowed_ids).filter(
        Q(status='open', started_date__lte=when) | Q(status='done', started_date__lte=when, completed_date__gte=when)
    )
    tasks = list(Project.objects.filter(pk__in=working.values('project')))
    rules = (
        (
            {trip.project_id: trip.project for trip in trips},
            lambda project: next(f'按出差申请 {trip.code} 自动带出' for trip in trips if trip.project_id == project.pk),
        ),
        ({project.pk: project for project in hours}, lambda project: f'按 {when} 当天登记的工时自动带出'),
        ({project.pk: project for project in tasks}, lambda project: f'按 {when} 当天在办的任务自动带出'),
    )
    for found, basis in rules:
        if len(found) == 1:
            project = next(iter(found.values()))
            return {'project': project.pk, 'label': _project_label(project), 'basis': basis(project), 'candidates': []}
        if len(found) > 1:
            candidates = sorted(found.values(), key=lambda project: project.code)
            return {
                'project': None,
                'label': '',
                'basis': '',
                'candidates': [{'id': project.pk, 'label': _project_label(project)} for project in candidates],
            }
    return {'project': None, 'label': '', 'basis': '', 'candidates': []}


def suggestion(user, params):
    from datetime import date

    try:
        when = date.fromisoformat(str(params.get('date') or ''))
    except ValueError as exc:
        raise ValidationError({'date': '请提供费用发生日期（YYYY-MM-DD）。'}) from exc
    return suggest_project(user, when)


def project_basis(user, project, when):
    """服务端判定归属项目来源，不信任客户端：与自动带出的项目一致记依据，否则记「本人选择」。"""
    if project is None:
        return ''
    suggested = suggest_project(user, when)
    return suggested['basis'] if suggested['project'] == project.pk else '本人选择'


def create_claim(actor, key, data):
    fields(
        data, {'category', 'project', 'task', 'expense_date', 'amount', 'title', 'detail', 'submit', 'ticket_tokens'}
    )
    values = _claim_values(data)
    values |= paper_reading.read_numbers(actor, data.get('ticket_tokens'))
    auto_submit = bool(data.get('submit', True))

    def execute(user):
        project, task = _claim_scope(user, data)
        status = ExpenseClaim.Status.SUBMITTED if auto_submit else ExpenseClaim.Status.DRAFT
        claim = save(
            ExpenseClaim(
                code=CodeRule.generate_code('expense_claim'),
                applicant=user,
                project=project,
                task=task,
                project_basis=project_basis(user, project, values['expense_date']),
                status=status,
                **values,
            ),
            user,
        )
        if status == ExpenseClaim.Status.SUBMITTED:
            flow_key = 'expense_claim_project' if claim.project_id else 'expense_claim_company'
            inst = approval_flows.start(
                user,
                flow_key,
                f'expenseclaim:{claim.pk}',
                amount=claim.amount,
                project=claim.project,
                exclude_user_ids={claim.applicant_id},
            )
            if inst is not None:
                from apps.core import wecom

                targets = [
                    u.pk
                    for u in approval_flows.current_step_users(
                        inst, project=claim.project, exclude_user_ids={claim.applicant_id}
                    )
                ]
                wecom.notify_on_commit(
                    targets,
                    f'待审核员工报销：{claim.code}',
                    f'申请人：{claim.applicant.display_name or claim.applicant.username}\n事由：{claim.title}\n金额：¥{claim.amount:.2f}',
                    '/hr?section=expenses',
                    in_chat=True,
                )
        audit(
            user,
            'expenseclaim.create',
            claim,
            code=claim.code,
            category=values['category'],
            amount=str(values['amount']),
            status=status,
        )
        return serialize_claim(claim, user)

    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.create',
        payload=data,
        authorize=lambda user: require_role(user, ALL_ROLES),
        execute=execute,
    )


CLAIM_EDIT_FIELDS = ('category', 'project', 'task', 'expense_date', 'amount', 'title', 'detail')


def _claim_snapshot(claim):
    return {
        'category': claim.category,
        'project': claim.project_id,
        'task': claim.task_id,
        'expense_date': str(claim.expense_date),
        'amount': str(claim.amount),
        'title': claim.title,
        'detail': claim.detail,
    }


def edit_claim(actor, key, claim_id, data):
    """申请人修改本人草稿或被驳回（含财务退回修改）的报销单；改完仍是原状态，需重新提交审核。"""
    fields(data, set(CLAIM_EDIT_FIELDS))
    values = _claim_values(data)
    cid = identity(claim_id, 'expense_claim')

    def execute(user):
        claim = get_object_or_404(ExpenseClaim.objects.select_for_update(), pk=cid)
        if claim.applicant_id != user.pk:
            raise PermissionDenied('只能修改本人的报销单。')
        if claim.status not in {ExpenseClaim.Status.DRAFT, ExpenseClaim.Status.REJECTED}:
            raise Conflict('仅草稿或被驳回、退回修改的报销单可修改；待审核的请先撤回。')
        project, task = _claim_scope(user, data)
        before = _claim_snapshot(claim)
        for field, value in values.items():
            setattr(claim, field, value)
        if project is None or project.pk != claim.project_id or values['expense_date'] != claim.expense_date:
            claim.project_basis = project_basis(user, project, values['expense_date'])
        claim.project, claim.task = project, task
        after = _claim_snapshot(claim)
        if before == after:
            raise ValidationError('没有需要保存的修改。')
        save(claim, user)
        audit(user, 'expenseclaim.edit', claim, code=claim.code, before=before, after=after)
        return serialize_claim(claim, user)

    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.edit',
        payload={'id': cid, 'data': data},
        authorize=lambda user: require_role(user, ALL_ROLES),
        execute=execute,
    )


def submit_claim(actor, key, claim_id, data):
    fields(data or {}, {'note'})
    cid = identity(claim_id, 'expense_claim')

    def execute(user):
        claim = get_object_or_404(ExpenseClaim.objects.select_for_update(), pk=cid)
        if claim.applicant_id != user.pk and not has_role(user, ADMIN):
            raise PermissionDenied('仅申请人本人可提交报销单。')
        if claim.status not in {ExpenseClaim.Status.DRAFT, ExpenseClaim.Status.REJECTED}:
            raise Conflict('仅草稿或被驳回的报销单可提交审核。')
        claim.status = ExpenseClaim.Status.SUBMITTED
        save(claim, user)
        flow_key = 'expense_claim_project' if claim.project_id else 'expense_claim_company'
        inst = approval_flows.start(
            user,
            flow_key,
            f'expenseclaim:{claim.pk}',
            amount=claim.amount,
            project=claim.project,
            exclude_user_ids={claim.applicant_id},
        )
        audit(user, 'expenseclaim.submit', claim, code=claim.code)
        from apps.core import wecom

        if inst is not None:
            targets = [
                u.pk
                for u in approval_flows.current_step_users(
                    inst, project=claim.project, exclude_user_ids={claim.applicant_id}
                )
            ]
        else:
            targets = (
                [claim.project.manager_id]
                if claim.project_id
                else wecom.users_with_roles(BUSINESS_HR_ADMINS | BUSINESS_FINANCE, exclude_ids={user.pk})
            )
        wecom.notify_on_commit(
            [uid for uid in targets if uid and uid != user.pk],
            f'待审核员工报销：{claim.code}',
            f'申请人：{claim.applicant.display_name or claim.applicant.username}\n事由：{claim.title}\n金额：¥{claim.amount:.2f}',
            '/hr?section=expenses',
            in_chat=True,
        )
        return serialize_claim(claim, user)

    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.submit',
        payload={'id': cid},
        authorize=lambda user: require_role(user, ALL_ROLES),
        execute=execute,
    )


def approve_claim(actor, key, claim_id, data):
    fields(data or {}, {'reason', 'note'})
    cid = identity(claim_id, 'expense_claim')
    note = text(data or {}, 'reason', default='') or text(data or {}, 'note', default='', maximum=500)

    def execute(user):
        claim = get_object_or_404(
            ExpenseClaim.objects.select_for_update(of=('self',)).select_related('project'), pk=cid
        )
        if claim.status != ExpenseClaim.Status.SUBMITTED:
            raise Conflict('仅待审核状态的报销单可审核通过。')
        self_approve = claim.applicant_id == user.pk
        inst = approval_flows.active_instance(f'expenseclaim:{claim.pk}')
        if inst is not None and inst.status == 'pending':
            ok, err = approval_flows.can_approve(
                user, inst, project=claim.project, exclude_user_ids={claim.applicant_id}
            )
            if not ok:
                raise PermissionDenied(err)
            all_done, _, nxt, next_user_ids = approval_flows.advance(
                user, inst, note=note, project=claim.project, exclude_user_ids={claim.applicant_id}
            )
            if not all_done:
                claim.approver = user
                claim.approved_at = timezone.now()
                claim.approval_note = note
                save(claim, user)
                audit(user, 'expenseclaim.approve_step', claim, code=claim.code, reason=note)
                from apps.core import wecom

                step_label = nxt['label'] if nxt else '下一级审核'
                wecom.notify_on_commit(
                    next_user_ids,
                    f'报销单待「{step_label}」：{claim.code}',
                    f'申请人：{claim.applicant.display_name or claim.applicant.username}\n事由：{claim.title}\n金额：¥{claim.amount:.2f}',
                    '/hr?section=expenses',
                    in_chat=True,
                )
                return serialize_claim(claim, user)
        elif not can_approve_claim(user, claim):
            raise PermissionDenied(
                '申请人不能自审本人报销单，请由项目经理或授权审批人审核。'
                if self_approve
                else '无权审核此报销单（项目报销由本项目经理审核，公司类报销由人事行政或财务审核）。'
            )
        claim.status = ExpenseClaim.Status.APPROVED
        claim.approver = user
        claim.approved_at = timezone.now()
        claim.approval_note = note
        save(claim, user)
        audit(user, 'expenseclaim.approve', claim, code=claim.code, self_approved=self_approve, reason=note)
        from apps.core import wecom

        from .boss_approval import claim_approved

        if claim_approved(user, claim):
            # 超过总经理审批金额：先由总经理批，批准后再通知财务核付。
            return serialize_claim(claim, user)

        wecom.notify_on_commit(
            wecom.users_with_roles(BUSINESS_FINANCE, exclude_ids={user.pk}),
            f'报销已审核待核付：{claim.code}',
            f'申请人：{claim.applicant.display_name or claim.applicant.username}\n事由：{claim.title}\n金额：¥{claim.amount:.2f}',
            '/hr?section=expenses',
        )
        return serialize_claim(claim, user)

    custom_roles = (
        CLAIM_APPROVERS | {'purchase_manager', 'production_manager'}
        if (
            approval_flows.is_configured('expense_claim_project')
            or approval_flows.is_configured('expense_claim_company')
        )
        else CLAIM_APPROVERS
    )
    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.approve',
        payload={'id': cid, 'note': note},
        authorize=lambda user: require_role(user, custom_roles),
        execute=execute,
    )


def reject_claim(actor, key, claim_id, data):
    fields(data, {'reason'})
    reason = text(data, 'reason', maximum=500)
    cid = identity(claim_id, 'expense_claim')

    def execute(user):
        claim = get_object_or_404(
            ExpenseClaim.objects.select_for_update(of=('self',)).select_related('project'), pk=cid
        )
        if claim.status == ExpenseClaim.Status.SUBMITTED:
            if not can_approve_claim(user, claim) and not has_role(user, BUSINESS_FINANCE):
                raise PermissionDenied('无权驳回此报销单。')
        elif claim.status == ExpenseClaim.Status.APPROVED:
            require_role(user, BUSINESS_FINANCE)
        else:
            raise Conflict('当前状态的报销单不可驳回。')
        claim.status = ExpenseClaim.Status.REJECTED
        claim.approval_note = reason
        save(claim, user)
        approval_flows.close(user, f'expenseclaim:{claim.pk}', status='rejected', note=reason)
        target_closed(user, claim, f'报销已退回：{reason}')
        audit(user, 'expenseclaim.reject', claim, code=claim.code, reason=reason)
        return serialize_claim(claim, user)

    custom_roles = (
        CLAIM_APPROVERS | {'purchase_manager', 'production_manager'}
        if (
            approval_flows.is_configured('expense_claim_project')
            or approval_flows.is_configured('expense_claim_company')
        )
        else CLAIM_APPROVERS
    )
    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.reject',
        payload={'id': cid, 'reason': reason},
        authorize=lambda user: require_role(user, custom_roles),
        execute=execute,
    )


def cancel_claim(actor, key, claim_id, data):
    fields(data or {}, {'reason'})
    reason = text(data or {}, 'reason', default='', maximum=500) or '取消报销单'
    cid = identity(claim_id, 'expense_claim')

    def execute(user):
        claim = get_object_or_404(ExpenseClaim.objects.select_for_update(), pk=cid)
        if claim.applicant_id != user.pk and not has_role(user, ADMIN):
            raise PermissionDenied('仅申请人本人或管理员可取消报销单。')
        if claim.status not in {ExpenseClaim.Status.DRAFT, ExpenseClaim.Status.SUBMITTED, ExpenseClaim.Status.REJECTED}:
            raise Conflict('已审核通过或已报销入账的单据不可取消。')
        claim.status = ExpenseClaim.Status.CANCELLED
        claim.approval_note = reason
        save(claim, user)
        approval_flows.close(user, f'expenseclaim:{claim.pk}', status='cancelled', note=reason)
        audit(user, 'expenseclaim.cancel', claim, code=claim.code, reason=reason)
        return serialize_claim(claim, user)

    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.cancel',
        payload={'id': cid, 'reason': reason},
        authorize=lambda user: require_role(user, ALL_ROLES),
        execute=execute,
    )


def unpay_claim(actor, key, claim_id, data):
    """核付登记错了：冲销付款、取消当时生成的费用，报销回到待核付，可重新核付或退回修改。"""
    fields(data, {'reason'})
    reason = text(data, 'reason', maximum=400)
    cid = identity(claim_id, 'expense_claim')

    def execute(user):
        initial = get_object_or_404(ExpenseClaim.objects, pk=cid)
        project = Project.objects.select_for_update().get(pk=initial.project_id) if initial.project_id else None
        claim = get_object_or_404(ExpenseClaim.objects.select_for_update(of=('self',)), pk=cid)
        if claim.status != ExpenseClaim.Status.PAID:
            raise Conflict('只有已核付入账的报销可以撤销核付。')
        note = f'撤销核付 {claim.code}：{reason}'
        if claim.entry_id:
            state(project, {'active', 'delivering', 'warranty'})
            entry = Entry.objects.select_for_update().get(pk=claim.entry_id)
            for payment in entry.payments.select_for_update(of=('self',)).filter(
                reversal_of__isnull=True, reversal__isnull=True
            ):
                live = {'reversal_of__isnull': True, 'reversal__isnull': True}
                if payment.bank_matches.filter(**live).exists() or payment.bill_matches.filter(**live).exists():
                    raise Conflict('这笔报销付款已与银行流水或票据核对，请先取消匹配，再撤销核付。')
                date = max(timezone.localdate(), payment.date)
                save(Payment(entry=entry, amount=-payment.amount, date=date, reason=note, reversal_of=payment), user)
            entry.cancelled, entry.credit_amount = True, entry.amount
            save(entry, user)
        if claim.company_expense_id:
            expense = CompanyExpense.objects.select_for_update().get(pk=claim.company_expense_id)
            if expense.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
                raise Conflict('这笔费用已与银行流水核销，请先取消匹配，再撤销核付。')
            if not expense.cancelled:
                expense.cancelled, expense.cancel_reason = True, note[:500]
                save(expense, user)
        before = {
            'entry': claim.entry_id,
            'company_expense': claim.company_expense_id,
            'pay_date': str(claim.pay_date or ''),
        }
        claim.status = ExpenseClaim.Status.APPROVED
        claim.entry = claim.company_expense = claim.paid_by = claim.paid_at = claim.pay_date = None
        claim.finance_note = note[:500]
        save(claim, user)
        audit(user, 'expenseclaim.unpay', claim, code=claim.code, amount=str(claim.amount), reason=reason, **before)
        from apps.core import wecom

        if claim.applicant_id != user.pk:
            wecom.notify_on_commit(
                [claim.applicant_id], f'报销核付已撤销：{claim.code}', f'事由：{claim.title}\n原因：{reason}', '/hr?section=expenses'
            )  # fmt: skip
        return serialize_claim(claim, user)

    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.unpay',
        payload={'id': cid, 'reason': reason},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def pay_claim(actor, key, claim_id, data):
    """财务核付报销单：有项目则原子生成项目费用 Entry + Payment 落入项目成本；无项目则原子生成 CompanyExpense。"""
    fields(data or {}, {'pay_date', 'method', 'account', 'reference', 'note'})
    cid = identity(claim_id, 'expense_claim')
    pay_date = day(data or {}, 'pay_date') if (data or {}).get('pay_date') not in (None, '') else timezone.localdate()
    method = text(data or {}, 'method', default='bank', maximum=30)
    if method not in {'', 'bank', 'bank_acceptance', 'commercial_acceptance', 'cash', 'other'}:
        raise ValidationError({'method': '请选择银行转账、银行承兑、商业承兑、现金或其他。'})
    account = text(data or {}, 'account', default='', maximum=100)
    reference = text(data or {}, 'reference', default='', maximum=100)
    note = text(data or {}, 'note', default='', maximum=500)

    def execute(user):
        # 遵循全局锁序：Project → ExpenseClaim → Entry
        initial = get_object_or_404(ExpenseClaim.objects, pk=cid)
        project = Project.objects.select_for_update().get(pk=initial.project_id) if initial.project_id else None
        claim = get_object_or_404(
            ExpenseClaim.objects.select_for_update(of=('self',)).select_related('applicant', 'project', 'task'), pk=cid
        )
        if claim.project_id != initial.project_id:
            raise Conflict('报销单关联项目已变化，请刷新后重试。')
        if claim.status != ExpenseClaim.Status.APPROVED:
            raise Conflict('仅项目/审批通过（待财务核付）的报销单可办理核付入账。')
        from .procurement_rules import require_separate_payer

        require_separate_payer(user, claim.amount, {claim.approver_id}, '本报销单')
        from .boss_approval import require_claim

        require_claim(user, claim)
        invoice_claims.check_payment(claim)
        applicant_name = claim.applicant.display_name or claim.applicant.username
        cat_label = CLAIM_CATEGORY_LABELS.get(claim.category, claim.category)
        if project is not None:
            state(project, {'active', 'delivering', 'warranty'})
            # Note: Entry.task is OneToOne (used by charged service receivables); for expense claims linked to a service
            # task, we preserve the task link on ExpenseClaim (`entry.expense_claim.task`) so multiple claims can link to
            # the same service task without hitting OneToOne collisions!
            entry = save(
                Entry(
                    project=project,
                    kind='expense',
                    title=f'[{cat_label}] {claim.title}（{applicant_name} · {claim.code}）'[:150],
                    amount=claim.amount,
                    due_date=pay_date,
                ),
                user,
            )
            save(
                Payment(
                    entry=entry,
                    amount=claim.amount,
                    date=pay_date,
                    reason=f'报销核付 {claim.code}：{note}' if note else f'报销核付 {claim.code}',
                    method=method,
                    account=account,
                    reference=reference,
                ),
                user,
            )
            claim.entry = entry
        else:
            comp_cat = (
                CompanyExpense.Category.OFFICE
                if claim.category == ExpenseClaim.Category.OFFICE
                else CompanyExpense.Category.PRESALES
                if claim.category == ExpenseClaim.Category.TRAVEL
                else CompanyExpense.Category.OTHER
            )
            comp = save(
                CompanyExpense(
                    category=comp_cat,
                    title=f'[{cat_label}] {claim.title}（{applicant_name} · {claim.code}）'[:150],
                    amount=claim.amount,
                    date=pay_date,
                    payee=applicant_name,
                    note=note or claim.detail[:500],
                ),
                user,
            )
            claim.company_expense = comp

        claim.status = ExpenseClaim.Status.PAID
        claim.paid_by = user
        claim.paid_at = timezone.now()
        claim.pay_date = pay_date
        claim.finance_note = note
        save(claim, user)
        audit(
            user,
            'expenseclaim.pay',
            claim,
            code=claim.code,
            amount=str(claim.amount),
            pay_date=str(pay_date),
            entry=claim.entry_id,
            company_expense=claim.company_expense_id,
        )
        from apps.core import wecom

        if claim.applicant_id and claim.applicant_id != user.pk:
            wecom.notify_on_commit(
                [claim.applicant_id],
                f'报销单已核付打款：{claim.code}',
                f'事由：{claim.title}\n核付金额：¥{claim.amount:.2f}\n打款日期：{pay_date}',
                '/hr?section=expenses',
            )
        return serialize_claim(claim, user)

    return perform(
        actor=actor,
        key=key,
        operation='expenseclaim.pay',
        payload={'id': cid, 'data': data or {}},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
