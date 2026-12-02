"""人力行政服务：请假、出差、外出、加班申请、审批、销假与月度考勤汇总。"""

from calendar import monthrange
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import (
    ADMIN,
    ALL_ROLES,
    FINANCE,
    HR_ADMINS,
    HR_APPROVERS,
    HR_SUMMARY_READERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    has_role,
    project_allowed,
    projects_for,
    reports_allowed,
    require_role,
    roles,
)

from ..models import HRAttendancePeriod, HRPayrollPeriod, HRRequest, Project
from . import tabular
from .common import ZERO, audit, day, fields, identity, number, save, state, text

DAY_BASED = {HRRequest.Category.LEAVE, HRRequest.Category.BUSINESS_TRIP, HRRequest.Category.OUTING}
PROJECT_ALLOWED_CATEGORIES = {
    HRRequest.Category.BUSINESS_TRIP,
    HRRequest.Category.OUTING,
    HRRequest.Category.OVERTIME,
}
ACTIVE_PROJECT_STATUSES = {'active', 'delivering', 'warranty'}
ROLE_LABELS = dict(User.Role.choices)
CATEGORY_LABELS = dict(HRRequest.Category.choices)
LEAVE_TYPE_LABELS = dict(HRRequest.LeaveType.choices)
STATUS_LABELS = dict(HRRequest.Status.choices)
HALF_LABELS = dict(HRRequest.Half.choices)
TRANSPORT_LABELS = dict(HRRequest.Transport.choices)

CREATE_FIELDS = {
    'category',
    'leave_type',
    'approver',
    'project',
    'start_date',
    'start_half',
    'end_date',
    'end_half',
    'duration_hours',
    'destination',
    'transport',
    'estimated_cost',
    'reason',
    'handover_note',
    'submit',
}


def _slot(day_value, half):
    return day_value.toordinal() * 2 + (0 if half == 'am' else 1)


def _half_value(data, key, default):
    value = data.get(key, default)
    if value in (None, ''):
        return default
    if value not in HRRequest.Half.values:
        raise ValidationError({key: '请选择上午或下午。'})
    return value


def _duration_between(start_date, start_half, end_date, end_half):
    start_slot = _slot(start_date, start_half)
    end_slot = _slot(end_date, end_half)
    if end_slot < start_slot:
        raise ValidationError({'end_date': '结束时间不能早于开始时间。'})
    half_days = end_slot - start_slot + 1
    if half_days > 365 * 2:
        raise ValidationError({'end_date': '单次申请跨度不能超过 365 天。'})
    return (Decimal(half_days) / Decimal(2)).quantize(Decimal('0.1'))


def effective_end(obj):
    if obj.returned_early and obj.actual_end_date:
        return obj.actual_end_date, obj.actual_end_half or obj.end_half
    return obj.end_date, obj.end_half


def effective_days(obj):
    if obj.status == HRRequest.Status.CANCELLED:
        return Decimal('0.0')
    if obj.returned_early and obj.actual_days is not None:
        return obj.actual_days
    return obj.duration_days


def effective_hours(obj):
    if obj.status == HRRequest.Status.CANCELLED:
        return Decimal('0.0')
    if obj.returned_early and obj.actual_hours is not None:
        return obj.actual_hours
    return obj.duration_hours


def person_label(user):
    if not user:
        return ''
    return user.display_name or user.username


def visible_requests(user, queryset):
    require_role(user, ALL_ROLES)
    if has_role(user, HR_ADMINS) or reports_allowed(user):
        return queryset
    predicate = Q(applicant=user) | Q(approver=user)
    if has_role(user, PRODUCTION_MANAGERS):
        predicate |= Q(project__in=projects_for(user, Project.objects.all(), PRODUCTION_MANAGERS))
    return queryset.filter(predicate).distinct()


def pending_approvals_for(user, queryset=None):
    """当前用户待审批的人力行政申请。"""
    base = HRRequest.objects.all() if queryset is None else queryset
    if not has_role(user, HR_APPROVERS):
        return base.none()
    pending = base.filter(status=HRRequest.Status.PENDING)
    if has_role(user, ADMIN):
        return pending
    if has_role(user, HR_ADMINS):
        return pending.exclude(applicant=user)
    return pending.filter(approver=user).exclude(applicant=user)


def eligible_approvers(user):
    require_role(user, ALL_ROLES)
    predicate = Q(is_superuser=True)
    for role_code in HR_APPROVERS:
        predicate |= Q(role=role_code) | Q(additional_roles__contains=[role_code])
    candidates = list(User.objects.filter(is_active=True).filter(predicate).distinct().order_by('id'))
    others = [u for u in candidates if u.pk != user.pk]
    # 若公司内还有其他审批人，默认排除本人防误选；仅管理员在无其他审批人时允许例外自选。
    selected = others if others or not has_role(user, ADMIN) else candidates
    return [
        {
            'id': u.pk,
            'username': u.username,
            'display_name': person_label(u),
            'roles': sorted(roles(u)),
            'role_labels': '、'.join(ROLE_LABELS.get(r, r) for r in sorted(roles(u))),
        }
        for u in selected
    ]


def can_approve_request(user, obj):
    if obj.status != HRRequest.Status.PENDING or not has_role(user, HR_APPROVERS):
        return False
    if obj.approver_id != user.pk and not has_role(user, HR_ADMINS):
        return False
    if obj.applicant_id == user.pk and not has_role(user, ADMIN):
        return False
    return True


def can_return_early(user, obj):
    if obj.status != HRRequest.Status.APPROVED:
        return False
    if obj.category in DAY_BASED:
        cur_end_date, cur_end_half = effective_end(obj)
        if _slot(cur_end_date, cur_end_half) <= _slot(obj.start_date, obj.start_half):
            return False
    elif effective_hours(obj) <= Decimal('0.5'):
        return False
    return (
        obj.applicant_id == user.pk
        or has_role(user, HR_ADMINS)
        or (obj.approver_id == user.pk and has_role(user, HR_APPROVERS))
    )


def can_cancel_request(user, obj):
    if obj.status in {HRRequest.Status.DRAFT, HRRequest.Status.PENDING, HRRequest.Status.REJECTED}:
        return obj.applicant_id == user.pk or has_role(user, HR_ADMINS)
    if obj.status == HRRequest.Status.APPROVED:
        return (
            obj.applicant_id == user.pk
            or has_role(user, HR_ADMINS)
            or (obj.approver_id == user.pk and has_role(user, HR_APPROVERS))
        )
    return False


def can_upload_documents(user, obj):
    if obj.status == HRRequest.Status.CANCELLED:
        return False
    return (
        obj.applicant_id == user.pk
        or has_role(user, HR_ADMINS)
        or (obj.approver_id == user.pk and has_role(user, HR_APPROVERS))
    )


def can_log_expense(user, obj):
    return (
        obj.status == HRRequest.Status.APPROVED
        and obj.category in {HRRequest.Category.BUSINESS_TRIP, HRRequest.Category.OUTING}
        and obj.project_id is not None
        and has_role(user, FINANCE)
    )


def _check_overlap(applicant_id, category, start_date, start_half, end_date, end_half, *, exclude_id=None):
    peer_categories = (
        [HRRequest.Category.OVERTIME]
        if category == HRRequest.Category.OVERTIME
        else [HRRequest.Category.LEAVE, HRRequest.Category.BUSINESS_TRIP, HRRequest.Category.OUTING]
    )
    qs = HRRequest.objects.filter(
        applicant_id=applicant_id,
        category__in=peer_categories,
        status__in=[HRRequest.Status.PENDING, HRRequest.Status.APPROVED],
        start_date__lte=end_date,
        end_date__gte=start_date,
    )
    if exclude_id is not None:
        qs = qs.exclude(pk=exclude_id)
    new_start = _slot(start_date, start_half)
    new_end = _slot(end_date, end_half)
    for other in qs.order_by('start_date', 'pk'):
        o_end_date, o_end_half = effective_end(other)
        o_start = _slot(other.start_date, other.start_half)
        o_end = _slot(o_end_date, o_end_half)
        if new_start <= o_end and o_start <= new_end:
            raise Conflict(
                f'申请时间与已有{CATEGORY_LABELS.get(other.category, other.category)}单 {other.code}'
                f'（{other.start_date} 至 {o_end_date}）重叠，请先核对或销假取消原单。'
            )


def _resolve_approver(actor, raw_approver, *, required):
    if raw_approver in (None, ''):
        if required:
            raise ValidationError({'approver': '请选择审批人。'})
        return None
    approver = get_object_or_404(User.objects, pk=identity(raw_approver, 'approver'))
    if not approver.is_active:
        raise ValidationError({'approver': '所选审批人账号已停用，请选择其他审批人。'})
    if not has_role(approver, HR_APPROVERS):
        raise ValidationError({'approver': '所选人员没有人力行政审批权限，请选择经理或人事行政。'})
    if approver.pk == actor.pk and not has_role(actor, ADMIN):
        raise ValidationError({'approver': '不能指定本人为审批人，请选择主管经理或人事行政。'})
    return approver


def _resolve_project(actor, category, raw_project):
    if raw_project in (None, ''):
        return None
    if category not in PROJECT_ALLOWED_CATEGORIES:
        raise ValidationError({'project': '请假申请不关联执行项目；出差、外出与加班才可关联项目。'})
    project = get_object_or_404(Project.objects, pk=identity(raw_project, 'project'))
    if not project_allowed(actor, project, OPERATION_ROLES):
        raise PermissionDenied('无权关联此项目，请只选择您可访问的执行项目。')
    if project.status not in ACTIVE_PROJECT_STATUSES:
        raise ValidationError({'project': '只能关联执行中、交付中或质保期的项目。'})
    return project


def _parse_payload(actor, data, *, submit=False):
    fields(data, CREATE_FIELDS)
    category = data.get('category')
    if category not in HRRequest.Category.values:
        raise ValidationError({'category': '请选择申请类型（请假、出差、外出或加班）。'})
    leave_type = data.get('leave_type', '') or ''
    if category == HRRequest.Category.LEAVE:
        if leave_type not in HRRequest.LeaveType.values:
            raise ValidationError({'leave_type': '请假申请必须选择假期类型。'})
    else:
        leave_type = ''

    start_date = day(data, 'start_date')
    end_date = day(data, 'end_date')
    start_half = _half_value(data, 'start_half', HRRequest.Half.AM)
    end_half = _half_value(data, 'end_half', HRRequest.Half.PM)
    span_days = _duration_between(start_date, start_half, end_date, end_half)

    if category == HRRequest.Category.OVERTIME:
        raw_hours = data.get('duration_hours')
        if raw_hours in (None, ''):
            raise ValidationError({'duration_hours': '加班申请请填写加班小时数。'})
        duration_hours = number(raw_hours, 'duration_hours', places=1, positive=True)
        max_hours = Decimal((end_date - start_date).days + 1) * Decimal('24.0')
        if duration_hours > max_hours:
            raise ValidationError({'duration_hours': f'所选日期范围内加班小时数不能超过 {max_hours} 小时。'})
        duration_days = (duration_hours / Decimal('8')).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
        if duration_days == ZERO:
            duration_days = Decimal('0.1')
    else:
        duration_days = span_days
        raw_hours = data.get('duration_hours')
        if category == HRRequest.Category.OUTING and raw_hours not in (None, ''):
            duration_hours = number(raw_hours, 'duration_hours', places=1, positive=True)
            max_hours = Decimal((end_date - start_date).days + 1) * Decimal('24.0')
            if duration_hours > max_hours:
                raise ValidationError({'duration_hours': f'外出时长不能超过 {max_hours} 小时。'})
        else:
            duration_hours = (duration_days * Decimal('8')).quantize(Decimal('0.1'))

    destination = text(data, 'destination', default='', maximum=150)
    if category in {HRRequest.Category.BUSINESS_TRIP, HRRequest.Category.OUTING} and not destination:
        raise ValidationError({'destination': '出差和外出申请请填写目的地或拜访单位。'})

    transport = data.get('transport', '') or ''
    if category == HRRequest.Category.BUSINESS_TRIP:
        if transport and transport not in HRRequest.Transport.values:
            raise ValidationError({'transport': '请选择有效的交通方式。'})
    else:
        transport = ''

    raw_cost = data.get('estimated_cost')
    if category == HRRequest.Category.BUSINESS_TRIP and raw_cost not in (None, ''):
        estimated_cost = number(raw_cost, 'estimated_cost', places=2, positive=False)
    else:
        estimated_cost = None

    reason = text(data, 'reason', maximum=500)
    handover_note = text(data, 'handover_note', default='', maximum=300)
    approver = _resolve_approver(actor, data.get('approver'), required=submit)
    project = _resolve_project(actor, category, data.get('project'))

    return {
        'category': category,
        'leave_type': leave_type,
        'approver': approver,
        'project': project,
        'start_date': start_date,
        'start_half': start_half,
        'end_date': end_date,
        'end_half': end_half,
        'duration_days': duration_days,
        'duration_hours': duration_hours,
        'destination': destination,
        'transport': transport,
        'estimated_cost': estimated_cost,
        'reason': reason,
        'handover_note': handover_note,
    }


def create_request(actor, key, data):
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    submit = bool(data.get('submit', False))
    if 'submit' in data and not isinstance(data['submit'], bool):
        raise ValidationError({'submit': '必须为布尔值。'})

    def authorize(user):
        require_role(user, ALL_ROLES)

    def execute(user):
        # 锁申请人账号行，串行化该员工的并发提单与时间重叠校验。
        User.objects.select_for_update().get(pk=user.pk)
        parsed = _parse_payload(user, data, submit=submit)
        if submit:
            _check_overlap(
                user.pk,
                parsed['category'],
                parsed['start_date'],
                parsed['start_half'],
                parsed['end_date'],
                parsed['end_half'],
            )
        obj = HRRequest(
            code=CodeRule.generate_code('hr_request'),
            applicant=user,
            status=HRRequest.Status.PENDING if submit else HRRequest.Status.DRAFT,
            submitted_at=timezone.now() if submit else None,
            **parsed,
        )
        save(obj, user)
        return audit(
            user,
            'hrrequest.submit' if submit else 'hrrequest.create',
            obj,
            category=obj.category,
            duration_days=str(obj.duration_days),
            duration_hours=str(obj.duration_hours),
            status=obj.status,
            approver=obj.approver_id,
        )

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.create',
        payload=data,
        authorize=authorize,
        execute=execute,
    )


def edit_request(actor, key, request_id, data):
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    submit = bool(data.get('submit', False))
    if 'submit' in data and not isinstance(data['submit'], bool):
        raise ValidationError({'submit': '必须为布尔值。'})
    rid = identity(request_id, 'hr_request')
    context = {}

    def authorize(user):
        require_role(user, ALL_ROLES)
        obj = get_object_or_404(HRRequest.objects.select_for_update(), pk=rid)
        User.objects.select_for_update().get(pk=obj.applicant_id)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, ALL_ROLES)
        if obj.applicant_id != user.pk:
            raise PermissionDenied('只能修改本人提交的草稿或已驳回申请。')
        state(obj, {HRRequest.Status.DRAFT, HRRequest.Status.REJECTED})
        context['obj'] = obj

    def execute(user):
        obj = context['obj']
        parsed = _parse_payload(user, data, submit=submit)
        if submit:
            _check_overlap(
                obj.applicant_id,
                parsed['category'],
                parsed['start_date'],
                parsed['start_half'],
                parsed['end_date'],
                parsed['end_half'],
                exclude_id=obj.pk,
            )
        for name, value in parsed.items():
            setattr(obj, name, value)
        obj.status = HRRequest.Status.PENDING if submit else HRRequest.Status.DRAFT
        obj.submitted_at = timezone.now() if submit else None
        obj.decided_by = None
        obj.decided_at = None
        obj.decision_note = ''
        save(obj, user)
        return audit(
            user,
            'hrrequest.submit' if submit else 'hrrequest.edit',
            obj,
            category=obj.category,
            duration_days=str(obj.duration_days),
            duration_hours=str(obj.duration_hours),
            status=obj.status,
            approver=obj.approver_id,
        )

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.edit',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def submit_request(actor, key, request_id, data):
    if data is None:
        data = {}
    fields(data, {'approver'})
    rid = identity(request_id, 'hr_request')
    context = {}

    def authorize(user):
        require_role(user, ALL_ROLES)
        obj = get_object_or_404(HRRequest.objects.select_for_update(), pk=rid)
        User.objects.select_for_update().get(pk=obj.applicant_id)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, ALL_ROLES)
        if obj.applicant_id != user.pk:
            raise PermissionDenied('只能提交本人创建的申请。')
        state(obj, {HRRequest.Status.DRAFT, HRRequest.Status.REJECTED})
        context['obj'] = obj

    def execute(user):
        obj = context['obj']
        raw_approver = data.get('approver') if 'approver' in data else obj.approver_id
        obj.approver = _resolve_approver(user, raw_approver, required=True)
        _check_overlap(
            obj.applicant_id,
            obj.category,
            obj.start_date,
            obj.start_half,
            obj.end_date,
            obj.end_half,
            exclude_id=obj.pk,
        )
        obj.status = HRRequest.Status.PENDING
        obj.submitted_at = timezone.now()
        obj.decided_by = None
        obj.decided_at = None
        obj.decision_note = ''
        save(obj, user)
        return audit(user, 'hrrequest.submit', obj, approver=obj.approver_id, status=obj.status)

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.submit',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def withdraw_request(actor, key, request_id, data):
    if data is None:
        data = {}
    fields(data, {'reason'})
    rid = identity(request_id, 'hr_request')
    context = {}

    def authorize(user):
        require_role(user, ALL_ROLES)
        obj = get_object_or_404(HRRequest.objects.select_for_update(), pk=rid)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, ALL_ROLES)
        if obj.applicant_id != user.pk:
            raise PermissionDenied('只能撤回本人提交的待审批申请。')
        state(obj, {HRRequest.Status.PENDING})
        context['obj'] = obj

    def execute(user):
        obj = context['obj']
        note = text(data, 'reason', default='申请人撤回', maximum=500) or '申请人撤回'
        obj.status = HRRequest.Status.DRAFT
        obj.submitted_at = None
        save(obj, user)
        return audit(user, 'hrrequest.withdraw', obj, reason=note)

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.withdraw',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def decide_request(actor, key, request_id, data, *, approve):
    if data is None:
        data = {}
    fields(data, {'reason'})
    rid = identity(request_id, 'hr_request')
    context = {}

    def authorize(user):
        require_role(user, HR_APPROVERS)
        obj = get_object_or_404(HRRequest.objects.select_for_update(), pk=rid)
        User.objects.select_for_update().get(pk=obj.applicant_id)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, HR_APPROVERS)
        state(obj, {HRRequest.Status.PENDING})
        if obj.approver_id != user.pk and not has_role(user, HR_ADMINS):
            raise PermissionDenied('该申请已指定其他审批人，仅指定审批人、人事行政或管理员可处理。')
        if obj.applicant_id == user.pk and not has_role(user, ADMIN):
            raise PermissionDenied('申请人不能审批自己的申请，请交由其他审批人或人事行政处理。')
        context['obj'] = obj

    def execute(user):
        obj = context['obj']
        self_approved = obj.applicant_id == user.pk
        if not approve:
            note = text(data, 'reason', maximum=500)
        elif self_approved:
            raw = data.get('reason')
            if not isinstance(raw, str) or not raw.strip():
                raise ValidationError({'reason': '管理员审批本人申请必须填写例外原因。'})
            note = text(data, 'reason', maximum=500)
        else:
            note = text(data, 'reason', default='同意', maximum=500) or '同意'
        if approve:
            _check_overlap(
                obj.applicant_id,
                obj.category,
                obj.start_date,
                obj.start_half,
                obj.end_date,
                obj.end_half,
                exclude_id=obj.pk,
            )
            obj.status = HRRequest.Status.APPROVED
        else:
            obj.status = HRRequest.Status.REJECTED
        obj.decided_by = user
        obj.decided_at = timezone.now()
        obj.decision_note = note
        save(obj, user)
        return audit(
            user,
            'hrrequest.approve' if approve else 'hrrequest.reject',
            obj,
            reason=note,
            status=obj.status,
            **({'self_approved': True} if self_approved else {}),
        )

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.approve' if approve else 'hrrequest.reject',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def return_early(actor, key, request_id, data):
    """已批准申请提前返岗 / 销假：保留原计划起止与时长，记录实际结束与有效时长。"""
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    fields(data, {'actual_end_date', 'actual_end_half', 'actual_hours', 'reason'})
    rid = identity(request_id, 'hr_request')
    context = {}

    def authorize(user):
        require_role(user, ALL_ROLES)
        obj = get_object_or_404(HRRequest.objects.select_for_update(), pk=rid)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, ALL_ROLES)
        state(obj, {HRRequest.Status.APPROVED})
        allowed = (
            obj.applicant_id == user.pk
            or has_role(user, HR_ADMINS)
            or (obj.approver_id == user.pk and has_role(user, HR_APPROVERS))
        )
        if not allowed:
            raise PermissionDenied('仅申请人、原审批人、人事行政或管理员可办理销假。')
        context['obj'] = obj

    def execute(user):
        obj = context['obj']
        reason = text(data, 'reason', maximum=500)
        before_days = str(effective_days(obj))
        before_hours = str(effective_hours(obj))
        if obj.category == HRRequest.Category.OVERTIME:
            raw_hours = data.get('actual_hours')
            if raw_hours in (None, ''):
                raise ValidationError({'actual_hours': '请填写核销后的实际加班小时数。'})
            actual_hours = number(raw_hours, 'actual_hours', places=1, positive=True)
            if actual_hours >= obj.duration_hours:
                raise ValidationError({'actual_hours': '核销后的实际加班小时数必须小于原申请小时数。'})
            obj.actual_end_date = obj.end_date
            obj.actual_end_half = obj.end_half
            obj.actual_hours = actual_hours
            obj.actual_days = (actual_hours / Decimal('8')).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP) or Decimal(
                '0.1'
            )
        else:
            actual_end_date = day(data, 'actual_end_date')
            actual_end_half = _half_value(data, 'actual_end_half', HRRequest.Half.PM)
            if _slot(actual_end_date, actual_end_half) >= _slot(obj.end_date, obj.end_half):
                raise ValidationError({'actual_end_date': '销假实际结束时间必须早于原计划结束时间。'})
            actual_days = _duration_between(obj.start_date, obj.start_half, actual_end_date, actual_end_half)
            obj.actual_end_date = actual_end_date
            obj.actual_end_half = actual_end_half
            obj.actual_days = actual_days
            obj.actual_hours = (actual_days * Decimal('8')).quantize(Decimal('0.1'))
        obj.returned_early = True
        obj.return_note = reason
        obj.returned_by = user
        obj.returned_at = timezone.now()
        save(obj, user)
        return audit(
            user,
            'hrrequest.return_early',
            obj,
            reason=reason,
            before_days=before_days,
            after_days=str(obj.actual_days),
            before_hours=before_hours,
            after_hours=str(obj.actual_hours),
            actual_end_date=str(obj.actual_end_date),
            actual_end_half=obj.actual_end_half,
        )

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.return_early',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def cancel_request(actor, key, request_id, data):
    """取消草稿/待审申请，或整单销假取消已批准申请（保留审计，月度汇总清零）。"""
    if data is None:
        data = {}
    fields(data, {'reason'})
    rid = identity(request_id, 'hr_request')
    context = {}

    def authorize(user):
        require_role(user, ALL_ROLES)
        obj = get_object_or_404(HRRequest.objects.select_for_update(), pk=rid)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, ALL_ROLES)
        if obj.status == HRRequest.Status.CANCELLED:
            raise Conflict('该申请已取消，无需重复操作。')
        if not can_cancel_request(user, obj):
            raise PermissionDenied('无权取消此申请。')
        context['obj'] = obj

    def execute(user):
        obj = context['obj']
        previous = obj.status
        if previous == HRRequest.Status.APPROVED:
            reason = text(data, 'reason', maximum=500)
        else:
            reason = text(data, 'reason', default='取消申请', maximum=500) or '取消申请'
        obj.status = HRRequest.Status.CANCELLED
        obj.cancel_reason = reason
        obj.cancelled_by = user
        obj.cancelled_at = timezone.now()
        save(obj, user)
        return audit(user, 'hrrequest.cancel', obj, from_status=previous, reason=reason)

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.cancel',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def can_send_back(user, obj):
    """已批准申请填错时，人事行政或管理员可退回申请人修改；与整单取消不同，退回后申请人改完重新提交审批。"""
    return obj.status == HRRequest.Status.APPROVED and has_role(user, HR_ADMINS)


def _months(start, end):
    result = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        result.append(f'{year:04d}-{month:02d}')
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return result


def send_back_problems(obj):
    months = _months(obj.start_date, max(obj.end_date, obj.actual_end_date or obj.end_date))
    result = []
    locked = list(
        HRAttendancePeriod.objects.filter(month__in=months, status=HRAttendancePeriod.Status.LOCKED)
        .order_by('month')
        .values_list('month', flat=True)
    )
    if locked:
        result.append(f'{"、".join(locked)} 考勤已锁定，不能退回修改；请先解锁考勤或改用销假调整。')
    payroll = sorted(
        set(
            HRPayrollPeriod.objects.filter(month__in=months)
            .exclude(status=HRPayrollPeriod.Status.DRAFT)
            .values_list('month', flat=True)
        )
    )
    if payroll:
        result.append(f'{"、".join(payroll)} 薪资已提交核算，不能退回修改；请先退回薪资核算。')
    return result


def send_back_request(actor, key, request_id, data):
    """退回修改：已批准申请回到草稿，清除审批和销假结果，申请人修改后重新提交审批。考勤或薪资已锁定的月份不允许。"""
    if data is None:
        data = {}
    fields(data, {'reason'})
    rid = identity(request_id, 'hr_request')
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        obj = get_object_or_404(HRRequest.objects.select_for_update(), pk=rid)
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, HR_ADMINS)
        state(obj, {HRRequest.Status.APPROVED})
        context['obj'] = obj

    def execute(user):
        obj = context['obj']
        reason = text(data, 'reason', maximum=480)
        blocked = send_back_problems(obj)
        if blocked:
            raise Conflict('不能退回修改：' + '；'.join(blocked))
        before = {
            'decided_by': obj.decided_by_id,
            'decision_note': obj.decision_note,
            'returned_early': obj.returned_early,
            'actual_end_date': obj.actual_end_date.isoformat() if obj.actual_end_date else None,
        }
        obj.status = HRRequest.Status.DRAFT
        obj.submitted_at = None
        obj.decided_by = user
        obj.decided_at = timezone.now()
        obj.decision_note = f'退回修改：{reason}'
        obj.returned_early = False
        obj.actual_end_date = None
        obj.actual_end_half = ''
        obj.actual_days = None
        obj.actual_hours = None
        obj.return_note = ''
        obj.returned_by = None
        obj.returned_at = None
        save(obj, user)
        if obj.applicant_id != user.pk:
            from apps.core import wecom

            wecom.notify_on_commit(
                [obj.applicant_id],
                f'申请已退回修改：{obj.code}',
                f'原因：{reason}\n请修改后重新提交审批。',
                '/hr',
            )
        return audit(user, 'hrrequest.send_back', obj, reason=reason, before=before)

    return perform(
        actor=actor,
        key=key,
        operation='hrrequest.send_back',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def _parse_month(raw_month):
    if not raw_month:
        today = timezone.localdate()
        return (
            today.strftime('%Y-%m'),
            date(today.year, today.month, 1),
            date(today.year, today.month, monthrange(today.year, today.month)[1]),
        )
    if not isinstance(raw_month, str) or len(raw_month) != 7 or raw_month[4] != '-':
        raise ValidationError({'month': '请按 YYYY-MM 格式填写月份。'})
    try:
        year, month_num = int(raw_month[:4]), int(raw_month[5:7])
        last_day = monthrange(year, month_num)[1]
        return raw_month, date(year, month_num, 1), date(year, month_num, last_day)
    except (ValueError, TypeError) as exc:
        raise ValidationError({'month': '请按 YYYY-MM 格式填写有效月份。'}) from exc


def _overlap_in_month(obj, month_start, month_end):
    """计算已批准申请落入指定自然月内的有效天数与小时数（跨月按实际重叠精确分摊）。"""
    eff_end_date, eff_end_half = effective_end(obj)
    req_start_slot = _slot(obj.start_date, obj.start_half)
    req_end_slot = _slot(eff_end_date, eff_end_half)
    month_start_slot = _slot(month_start, 'am')
    month_end_slot = _slot(month_end, 'pm')
    ov_start = max(req_start_slot, month_start_slot)
    ov_end = min(req_end_slot, month_end_slot)
    if ov_end < ov_start:
        return Decimal('0.0'), Decimal('0.0')
    total_slots = req_end_slot - req_start_slot + 1
    ov_slots = ov_end - ov_start + 1
    if obj.category == HRRequest.Category.OVERTIME:
        hours = effective_hours(obj)
        if ov_slots == total_slots:
            prorated_hours = hours
        else:
            prorated_hours = (hours * Decimal(ov_slots) / Decimal(total_slots)).quantize(
                Decimal('0.1'), rounding=ROUND_HALF_UP
            )
        prorated_days = (prorated_hours / Decimal('8')).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
        return prorated_days, prorated_hours
    days = (Decimal(ov_slots) / Decimal(2)).quantize(Decimal('0.1'))
    if obj.category == HRRequest.Category.OUTING and ov_slots == total_slots:
        hours = effective_hours(obj)
    else:
        hours = (days * Decimal('8')).quantize(Decimal('0.1'))
    return days, hours


def monthly_summary(user, params):
    require_role(user, ALL_ROLES)
    mine_only = str(params.get('mine', '')).lower() == 'true'
    can_global = has_role(user, HR_SUMMARY_READERS) or reports_allowed(user)
    if not mine_only and not can_global:
        raise PermissionDenied('仅管理员、人事行政、财务或授权总经理可查看全公司月度考勤汇总。')
    month_str, month_start, month_end = _parse_month(params.get('month'))

    qs = (
        HRRequest.objects.filter(
            status=HRRequest.Status.APPROVED,
            start_date__lte=month_end,
            end_date__gte=month_start,
        )
        .select_related('applicant')
        .order_by('applicant_id', 'start_date', 'pk')
    )
    if mine_only:
        qs = qs.filter(applicant=user)
    elif params.get('applicant'):
        qs = qs.filter(applicant_id=identity(params.get('applicant'), 'applicant'))

    by_user = {}
    for obj in qs:
        days, hours = _overlap_in_month(obj, month_start, month_end)
        if days == ZERO and hours == ZERO:
            continue
        bucket = by_user.setdefault(
            obj.applicant_id,
            {
                'applicant': obj.applicant_id,
                'username': obj.applicant.username,
                'applicant_name': person_label(obj.applicant),
                'role_labels': '、'.join(ROLE_LABELS.get(r, r) for r in sorted(roles(obj.applicant))),
                'annual_days': Decimal('0.0'),
                'personal_days': Decimal('0.0'),
                'sick_days': Decimal('0.0'),
                'comp_days': Decimal('0.0'),
                'other_leave_days': Decimal('0.0'),
                'leave_days': Decimal('0.0'),
                'business_trip_days': Decimal('0.0'),
                'outing_days': Decimal('0.0'),
                'overtime_hours': Decimal('0.0'),
                'request_count': 0,
            },
        )
        bucket['request_count'] += 1
        if obj.category == HRRequest.Category.LEAVE:
            bucket['leave_days'] += days
            if obj.leave_type == HRRequest.LeaveType.ANNUAL:
                bucket['annual_days'] += days
            elif obj.leave_type == HRRequest.LeaveType.PERSONAL:
                bucket['personal_days'] += days
            elif obj.leave_type == HRRequest.LeaveType.SICK:
                bucket['sick_days'] += days
            elif obj.leave_type == HRRequest.LeaveType.COMP:
                bucket['comp_days'] += days
            else:
                bucket['other_leave_days'] += days
        elif obj.category == HRRequest.Category.BUSINESS_TRIP:
            bucket['business_trip_days'] += days
        elif obj.category == HRRequest.Category.OUTING:
            bucket['outing_days'] += days
        elif obj.category == HRRequest.Category.OVERTIME:
            bucket['overtime_hours'] += hours

    rows = []
    totals = {
        'employee_count': len(by_user),
        'request_count': 0,
        'leave_days': Decimal('0.0'),
        'annual_days': Decimal('0.0'),
        'personal_days': Decimal('0.0'),
        'sick_days': Decimal('0.0'),
        'comp_days': Decimal('0.0'),
        'other_leave_days': Decimal('0.0'),
        'business_trip_days': Decimal('0.0'),
        'outing_days': Decimal('0.0'),
        'overtime_hours': Decimal('0.0'),
    }
    for item in sorted(by_user.values(), key=lambda r: (r['applicant_name'], r['applicant'])):
        totals['request_count'] += item['request_count']
        for key in (
            'leave_days',
            'annual_days',
            'personal_days',
            'sick_days',
            'comp_days',
            'other_leave_days',
            'business_trip_days',
            'outing_days',
            'overtime_hours',
        ):
            totals[key] += item[key]
        rows.append({key: f'{val:.1f}' if isinstance(val, Decimal) else val for key, val in item.items()})

    pending_count = (
        HRRequest.objects.filter(applicant=user, status=HRRequest.Status.PENDING).count()
        if mine_only
        else HRRequest.objects.filter(status=HRRequest.Status.PENDING).count()
    )
    return {
        'month': month_str,
        'through': str(month_end),
        'mine': mine_only,
        'pending_count': pending_count,
        'totals': {key: f'{val:.1f}' if isinstance(val, Decimal) else val for key, val in totals.items()},
        'rows': rows,
    }


def export_requests(queryset, file_format):
    headers = [
        '申请编号',
        '申请人',
        '类型',
        '假期细类',
        '状态',
        '开始时间',
        '结束时间',
        '计划天数',
        '有效天数',
        '有效小时',
        '目的地',
        '交通方式',
        '关联项目',
        '审批人',
        '事由',
        '是否提前销假',
        '审批/销假说明',
    ]
    rows = []
    for obj in queryset.annotate(doc_count=Count('documents', filter=Q(documents__is_deleted=False))):
        eff_end_d, eff_end_h = effective_end(obj)
        rows.append(
            [
                obj.code,
                person_label(obj.applicant),
                CATEGORY_LABELS.get(obj.category, obj.category),
                LEAVE_TYPE_LABELS.get(obj.leave_type, '') if obj.leave_type else '',
                STATUS_LABELS.get(obj.status, obj.status),
                f'{obj.start_date} {HALF_LABELS.get(obj.start_half, obj.start_half)}',
                f'{eff_end_d} {HALF_LABELS.get(eff_end_h, eff_end_h)}',
                f'{obj.duration_days:.1f}',
                f'{effective_days(obj):.1f}',
                f'{effective_hours(obj):.1f}',
                obj.destination,
                TRANSPORT_LABELS.get(obj.transport, '') if obj.transport else '',
                f'{obj.project.code} {obj.project.name}' if obj.project_id else '',
                person_label(obj.approver),
                obj.reason,
                '是' if obj.returned_early else '否',
                obj.return_note or obj.cancel_reason or obj.decision_note,
            ]
        )
    return tabular.document('hr-requests', headers, rows, file_format)


def export_monthly_summary(user, params, file_format):
    report = monthly_summary(user, params)
    headers = [
        '月份',
        '员工',
        '账号',
        '岗位',
        '年假(天)',
        '事假(天)',
        '病假(天)',
        '调休(天)',
        '其他请假(天)',
        '请假合计(天)',
        '出差(天)',
        '外出(天)',
        '加班(小时)',
        '已批准单数',
    ]
    rows = [
        [
            report['month'],
            row['applicant_name'],
            row['username'],
            row['role_labels'],
            row['annual_days'],
            row['personal_days'],
            row['sick_days'],
            row['comp_days'],
            row['other_leave_days'],
            row['leave_days'],
            row['business_trip_days'],
            row['outing_days'],
            row['overtime_hours'],
            row['request_count'],
        ]
        for row in report['rows']
    ]
    return tabular.document(f'hr-monthly-{report["month"]}', headers, rows, file_format)
