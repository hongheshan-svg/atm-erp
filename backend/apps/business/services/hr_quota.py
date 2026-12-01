"""人力行政假期额度服务：年度年假额度管理、调休期初/调账与实时剩余额度核算。"""

from decimal import Decimal

from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.permissions import (
    ALL_ROLES,
    HR_ADMINS,
    HR_SUMMARY_READERS,
    has_role,
    reports_allowed,
    require_role,
    roles,
)

from ..models import HRAttendanceRecord, HRCompOffAdjustment, HRLeaveQuota
from . import tabular
from .common import audit, day, fields, identity, number, save, text

ROLE_LABELS = dict(User.Role.choices)
ADJUSTMENT_KIND_LABELS = dict(HRCompOffAdjustment.Kind.choices)
HOURS_PER_DAY = Decimal('8.0')
ZERO_1 = Decimal('0.0')


def person_label(user):
    if not user:
        return ''
    return user.display_name or user.username


def _parse_year(raw_year):
    if raw_year in (None, ''):
        return timezone.localdate().year
    try:
        year = int(str(raw_year).strip())
    except (ValueError, TypeError) as exc:
        raise ValidationError({'year': '请填写有效的四位年份（如 2026）。'}) from exc
    if year < 2000 or year > 2100:
        raise ValidationError({'year': '年份必须在 2000 至 2100 之间。'})
    return year


def employee_annual_usage(employee_id, year, *, exclude_month=None, extra_annual_days=ZERO_1):
    """按年度汇总员工在企微考勤表中已休年假天数（可排除指定月份用于预览重算）。"""
    qs = HRAttendanceRecord.objects.filter(
        employee_id=employee_id,
        period__is_deleted=False,
        period__month__startswith=f'{year}-',
    )
    if exclude_month:
        qs = qs.exclude(period__month=exclude_month)
    total = qs.aggregate(total=Sum('annual_leave_days'))['total'] or ZERO_1
    return (total + extra_annual_days).quantize(Decimal('0.1'))


def employee_comp_off_summary(
    employee_id,
    *,
    exclude_month=None,
    extra_earned_hours=ZERO_1,
    extra_used_days=ZERO_1,
):
    """汇总员工调休入账、企微加班转调休、已休调休与当前可用调休余额（小时）。"""
    adj_total = (
        HRCompOffAdjustment.objects.filter(employee_id=employee_id).aggregate(total=Sum('hours'))['total'] or ZERO_1
    )
    att_qs = HRAttendanceRecord.objects.filter(employee_id=employee_id, period__is_deleted=False)
    if exclude_month:
        att_qs = att_qs.exclude(period__month=exclude_month)
    agg = att_qs.aggregate(
        earned=Sum('overtime_comp_hours'),
        used_days=Sum('comp_leave_days'),
    )
    earned_hours = ((agg['earned'] or ZERO_1) + extra_earned_hours).quantize(Decimal('0.1'))
    used_days = ((agg['used_days'] or ZERO_1) + extra_used_days).quantize(Decimal('0.1'))
    used_hours = (used_days * HOURS_PER_DAY).quantize(Decimal('0.1'))
    available_hours = (adj_total + earned_hours - used_hours).quantize(Decimal('0.1'))
    available_days = (available_hours / HOURS_PER_DAY).quantize(Decimal('0.1'))
    return {
        'adjustment_hours': adj_total.quantize(Decimal('0.1')),
        'earned_hours': earned_hours,
        'used_days': used_days,
        'used_hours': used_hours,
        'available_hours': available_hours,
        'available_days': available_days,
    }


def _build_employee_quota_row(emp, year, quota_map, annual_map, adj_map, att_comp_map):
    quota = quota_map.get(emp.pk)
    annual_total = (quota.annual_days if quota else ZERO_1).quantize(Decimal('0.1'))
    carryover = (quota.carryover_days if quota else ZERO_1).quantize(Decimal('0.1'))
    entitled = (annual_total + carryover).quantize(Decimal('0.1'))
    used_annual = (annual_map.get(emp.pk) or ZERO_1).quantize(Decimal('0.1'))
    remaining_annual = (entitled - used_annual).quantize(Decimal('0.1'))

    adj_hours = (adj_map.get(emp.pk) or ZERO_1).quantize(Decimal('0.1'))
    earned_hours, comp_used_days = att_comp_map.get(emp.pk, (ZERO_1, ZERO_1))
    earned_hours = earned_hours.quantize(Decimal('0.1'))
    comp_used_days = comp_used_days.quantize(Decimal('0.1'))
    comp_used_hours = (comp_used_days * HOURS_PER_DAY).quantize(Decimal('0.1'))
    comp_available_hours = (adj_hours + earned_hours - comp_used_hours).quantize(Decimal('0.1'))
    comp_available_days = (comp_available_hours / HOURS_PER_DAY).quantize(Decimal('0.1'))

    return {
        'employee': emp.pk,
        'username': emp.username,
        'employee_name': person_label(emp),
        'is_active': emp.is_active,
        'role_labels': '、'.join(ROLE_LABELS.get(r, r) for r in sorted(roles(emp))),
        'year': year,
        'quota_configured': quota is not None,
        'annual_days': f'{annual_total:.1f}',
        'carryover_days': f'{carryover:.1f}',
        'annual_entitled_days': f'{entitled:.1f}',
        'annual_used_days': f'{used_annual:.1f}',
        'annual_remaining_days': f'{remaining_annual:.1f}',
        'annual_overdrawn': remaining_annual < ZERO_1,
        'quota_note': quota.note if quota else '',
        'comp_adjustment_hours': f'{adj_hours:.1f}',
        'comp_earned_hours': f'{earned_hours:.1f}',
        'comp_used_days': f'{comp_used_days:.1f}',
        'comp_used_hours': f'{comp_used_hours:.1f}',
        'comp_available_hours': f'{comp_available_hours:.1f}',
        'comp_available_days': f'{comp_available_days:.1f}',
        'comp_overdrawn': comp_available_hours < ZERO_1,
    }


def quota_overview(user, params):
    """查询全员（人事/财务/管理员/授权总经理）或本人（mine=true）的年假与调休实时额度台账。"""
    require_role(user, ALL_ROLES)
    mine_only = str(params.get('mine', '')).lower() == 'true'
    can_global = has_role(user, HR_SUMMARY_READERS) or reports_allowed(user)
    if not mine_only and not can_global:
        raise PermissionDenied('仅管理员、人事行政、财务或授权总经理可查看全员假期额度台账。')

    year = _parse_year(params.get('year'))
    if mine_only:
        users = [user]
    else:
        qs = User.objects.all().order_by('-is_active', 'display_name', 'username', 'id')
        if params.get('employee'):
            qs = qs.filter(pk=identity(params.get('employee'), 'employee'))
        elif str(params.get('include_inactive', '')).lower() != 'true':
            qs = qs.filter(is_active=True)
        users = list(qs)

    user_ids = [u.pk for u in users]
    quota_map = {q.employee_id: q for q in HRLeaveQuota.objects.filter(employee_id__in=user_ids, year=year)}
    annual_map = {
        row['employee_id']: row['total'] or ZERO_1
        for row in HRAttendanceRecord.objects.filter(
            employee_id__in=user_ids,
            period__is_deleted=False,
            period__month__startswith=f'{year}-',
        )
        .values('employee_id')
        .annotate(total=Sum('annual_leave_days'))
    }
    adj_map = {
        row['employee_id']: row['total'] or ZERO_1
        for row in HRCompOffAdjustment.objects.filter(employee_id__in=user_ids)
        .values('employee_id')
        .annotate(total=Sum('hours'))
    }
    att_comp_map = {
        row['employee_id']: (row['earned'] or ZERO_1, row['used_days'] or ZERO_1)
        for row in HRAttendanceRecord.objects.filter(employee_id__in=user_ids, period__is_deleted=False)
        .values('employee_id')
        .annotate(earned=Sum('overtime_comp_hours'), used_days=Sum('comp_leave_days'))
    }

    rows = [_build_employee_quota_row(emp, year, quota_map, annual_map, adj_map, att_comp_map) for emp in users]
    adjustments_qs = (
        HRCompOffAdjustment.objects.filter(employee_id__in=user_ids)
        .select_related('employee', 'created_by')
        .order_by('-effective_date', '-id')[:100]
    )
    adjustments = [
        {
            'id': item.pk,
            'employee': item.employee_id,
            'employee_name': person_label(item.employee),
            'username': item.employee.username,
            'kind': item.kind,
            'kind_label': ADJUSTMENT_KIND_LABELS.get(item.kind, item.kind),
            'hours': f'{item.hours:.1f}',
            'effective_date': str(item.effective_date),
            'reason': item.reason,
            'created_by_name': person_label(item.created_by),
            'created_at': item.created_at.isoformat() if item.created_at else '',
        }
        for item in adjustments_qs
    ]

    totals = {
        'employee_count': len(rows),
        'configured_count': sum(1 for r in rows if r['quota_configured']),
        'annual_entitled_days': f'{sum(Decimal(r["annual_entitled_days"]) for r in rows):.1f}',
        'annual_used_days': f'{sum(Decimal(r["annual_used_days"]) for r in rows):.1f}',
        'annual_remaining_days': f'{sum(Decimal(r["annual_remaining_days"]) for r in rows):.1f}',
        'comp_available_hours': f'{sum(Decimal(r["comp_available_hours"]) for r in rows):.1f}',
        'overdrawn_count': sum(1 for r in rows if r['annual_overdrawn'] or r['comp_overdrawn']),
    }
    return {
        'year': year,
        'can_manage': has_role(user, HR_ADMINS),
        'totals': totals,
        'rows': rows,
        'adjustments': adjustments,
    }


def upsert_annual_quota(actor, key, data):
    """人事行政或管理员设置/更新员工年度年假额度（支持单人）。"""
    fields(data, {'employee', 'year', 'annual_days', 'carryover_days', 'note'})
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        emp = get_object_or_404(User.objects.select_for_update(), pk=identity(data.get('employee'), 'employee'))
        context['employee'] = emp

    def execute(user):
        emp = context['employee']
        year = _parse_year(data.get('year'))
        annual_days = number(data.get('annual_days'), 'annual_days', places=1)
        if annual_days > Decimal('60.0'):
            raise ValidationError({'annual_days': '年度年假额度不能超过 60 天。'})
        raw_carry = data.get('carryover_days', 0)
        carryover_days = ZERO_1 if raw_carry in (None, '') else number(raw_carry, 'carryover_days', places=1)
        if carryover_days > Decimal('30.0'):
            raise ValidationError({'carryover_days': '上年结转年假不能超过 30 天。'})
        note = text(data, 'note', default='', maximum=300)

        quota = HRLeaveQuota.objects.select_for_update().filter(employee=emp, year=year).first()
        is_new = quota is None
        before = (
            None if is_new else {'annual_days': str(quota.annual_days), 'carryover_days': str(quota.carryover_days)}
        )
        if is_new:
            quota = HRLeaveQuota(employee=emp, year=year)
        quota.annual_days = annual_days
        quota.carryover_days = carryover_days
        quota.note = note
        save(quota, user)
        audit(
            user,
            'hrleavequota.upsert',
            quota,
            employee=emp.pk,
            year=year,
            before=before,
            annual_days=str(annual_days),
            carryover_days=str(carryover_days),
            note=note,
        )
        return {
            'id': quota.pk,
            'employee': emp.pk,
            'year': year,
            'annual_days': f'{quota.annual_days:.1f}',
            'carryover_days': f'{quota.carryover_days:.1f}',
            'note': quota.note,
        }

    return perform(
        actor=actor,
        key=key,
        operation='hrleavequota.upsert',
        payload={'data': data},
        authorize=authorize,
        execute=execute,
    )


def batch_init_annual_quota(actor, key, data):
    """人事行政或管理员批量初始化某年度尚未设置年假额度的全部在职员工。"""
    fields(data, {'year', 'annual_days', 'note'})

    def authorize(user):
        require_role(user, HR_ADMINS)

    def execute(user):
        year = _parse_year(data.get('year'))
        annual_days = number(data.get('annual_days', '5.0'), 'annual_days', places=1)
        if annual_days > Decimal('60.0'):
            raise ValidationError({'annual_days': '年度年假额度不能超过 60 天。'})
        note = text(data, 'note', default='批量初始化年度标准年假', maximum=300) or '批量初始化年度标准年假'

        active_users = list(User.objects.select_for_update().filter(is_active=True).order_by('id'))
        existing_ids = set(
            HRLeaveQuota.objects.filter(year=year, employee_id__in=[u.pk for u in active_users]).values_list(
                'employee_id', flat=True
            )
        )
        created = 0
        for emp in active_users:
            if emp.pk in existing_ids:
                continue
            quota = HRLeaveQuota(
                employee=emp,
                year=year,
                annual_days=annual_days,
                carryover_days=ZERO_1,
                note=note,
            )
            save(quota, user)
            created += 1
        audit(
            user,
            'hrleavequota.batch_init',
            user,
            year=year,
            annual_days=str(annual_days),
            created_count=created,
            skipped_count=len(existing_ids),
            note=note,
        )
        return {'year': year, 'created_count': created, 'skipped_count': len(existing_ids)}

    return perform(
        actor=actor,
        key=key,
        operation='hrleavequota.batch_init',
        payload={'data': data},
        authorize=authorize,
        execute=execute,
    )


def adjust_comp_off(actor, key, data):
    """人事行政或管理员录入员工调休期初结余或手工增减调账（扣减不允许导致可用余额为负）。"""
    fields(data, {'employee', 'kind', 'hours', 'effective_date', 'reason'})
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        emp = get_object_or_404(User.objects.select_for_update(), pk=identity(data.get('employee'), 'employee'))
        context['employee'] = emp

    def execute(user):
        emp = context['employee']
        kind = data.get('kind')
        if kind not in HRCompOffAdjustment.Kind.values:
            raise ValidationError({'kind': '请选择有效的调休调账类型（期初结余/手工增调/手工扣减）。'})
        raw_hours = number(data.get('hours'), 'hours', places=1, positive=True)
        if raw_hours > Decimal('2000.0'):
            raise ValidationError({'hours': '单次调休调账不能超过 2000 小时。'})
        signed_hours = -raw_hours if kind == HRCompOffAdjustment.Kind.MANUAL_DEDUCT else raw_hours
        eff_date = day(data, 'effective_date') if data.get('effective_date') not in (None, '') else timezone.localdate()
        reason = text(data, 'reason', maximum=500)

        current = employee_comp_off_summary(emp.pk)
        next_available = (current['available_hours'] + signed_hours).quantize(Decimal('0.1'))
        if signed_hours < ZERO_1 and next_available < ZERO_1:
            raise ValidationError(
                {
                    'hours': (
                        f'扣减 {raw_hours:.1f} 小时后可用调休将变为 {next_available:.1f} 小时'
                        f'（当前可用 {current["available_hours"]:.1f} 小时），不允许扣至负数。'
                    )
                }
            )

        adj = HRCompOffAdjustment(
            employee=emp,
            kind=kind,
            hours=signed_hours,
            effective_date=eff_date,
            reason=reason,
        )
        save(adj, user)
        audit(
            user,
            'hrcompoff.adjust',
            adj,
            employee=emp.pk,
            kind=kind,
            hours=str(signed_hours),
            available_after=str(next_available),
            reason=reason,
        )
        return {
            'id': adj.pk,
            'employee': emp.pk,
            'kind': adj.kind,
            'hours': f'{adj.hours:.1f}',
            'effective_date': str(adj.effective_date),
            'reason': adj.reason,
            'available_hours': f'{next_available:.1f}',
        }

    return perform(
        actor=actor,
        key=key,
        operation='hrcompoff.adjust',
        payload={'data': data},
        authorize=authorize,
        execute=execute,
    )


def export_quotas(user, params, file_format):
    report = quota_overview(user, params)
    headers = [
        '年度',
        '员工',
        '系统账号',
        '岗位',
        '当年年假(天)',
        '上年结转(天)',
        '年假总额(天)',
        '当年已休年假(天)',
        '剩余年假(天)',
        '调休期初/调账(小时)',
        '企微加班转调休(小时)',
        '已休调休(天)',
        '当前可用调休(小时)',
        '当前可用调休(折算天)',
    ]
    rows = [
        [
            report['year'],
            r['employee_name'],
            r['username'],
            r['role_labels'],
            r['annual_days'],
            r['carryover_days'],
            r['annual_entitled_days'],
            r['annual_used_days'],
            r['annual_remaining_days'],
            r['comp_adjustment_hours'],
            r['comp_earned_hours'],
            r['comp_used_days'],
            r['comp_available_hours'],
            r['comp_available_days'],
        ]
        for r in report['rows']
    ]
    return tabular.document(f'hr-quotas-{report["year"]}', headers, rows, file_format)
