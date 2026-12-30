"""人力行政薪资服务：员工薪资方案、按当月应出勤天数自动算薪、三段审批发放与个人工资条。"""

import csv
import io
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from django.core import signing
from django.shortcuts import get_object_or_404
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    ALL_ROLES,
    BUSINESS_FINANCE,
    FINANCE,
    HR_ADMINS,
    HR_SUMMARY_READERS,
    business_reports_allowed,
    has_role,
    reports_allowed,
    require_role,
    roles,
)

from ..models import (
    HRAttendancePeriod,
    HRAttendanceRecord,
    HRCompensationProfile,
    HRPayrollItem,
    HRPayrollPeriod,
)
from . import hr_attendance, hr_quota, layouts, tabular
from .bom_import import MAX_BYTES
from .common import audit, day, fields, identity, number, save, text
from .hr_quota import person_label

ZERO_2 = Decimal('0.00')
HUNDRED = Decimal('100')
HOURS_PER_DAY = Decimal('8')
ROLE_LABELS = dict(User.Role.choices)
PAYROLL_STATUS_LABELS = dict(HRPayrollPeriod.Status.choices)
RUN_TYPE_LABELS = dict(HRPayrollPeriod.RunType.choices)
PAYROLL_READERS = HR_SUMMARY_READERS
PROFILE_WRITERS = HR_ADMINS | FINANCE


def _parse_run_type(raw):
    value = str(raw or HRPayrollPeriod.RunType.MONTHLY).strip()
    if value not in HRPayrollPeriod.RunType.values:
        raise ValidationError({'run_type': '发薪类型须为月度工资（monthly）或年终/专项奖金（bonus）。'})
    return value


TAX_ACCOUNT_HEADERS = {'系统账号', '账号', '帐号', '用户名', 'username'}
TAX_NAME_HEADERS = {'员工姓名', '姓名', '员工', 'name'}
TAX_AMOUNT_HEADERS = {'当月个税', '个人所得税', '个税', '当月个税(请回填)', '个税扣款', '本期应补退税额', '应扣个税'}

TAX_SALT = 'hr-income-tax-import'
TAX_COLUMNS = [
    {'key': 'account', 'label': '系统账号', 'hint': 'ERP 登录账号；不是身份证号'},
    {'key': 'name', 'label': '员工姓名', 'required': '必填'},
    {
        'key': 'income_tax',
        'label': '当月个税',
        'required': '必填',
        'hint': '本月应补（退）税额或本月应扣税额；不是累计应纳税额，也不是已缴税额',
    },
]


def _money(value):
    return Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _require_payroll_reader(user):
    if not (has_role(user, PAYROLL_READERS) or reports_allowed(user)):
        raise PermissionDenied('仅管理员、人事行政、财务或授权总经理可查看全公司薪资数据。')


def _serialize_profile(emp, profile):
    return {
        'id': profile.pk if profile else None,
        'employee': emp.pk,
        'username': emp.username,
        'employee_name': person_label(emp),
        'is_active': emp.is_active,
        'role_labels': '、'.join(ROLE_LABELS.get(r, r) for r in sorted(roles(emp))),
        'configured': profile is not None,
        'base_salary': f'{profile.base_salary:.2f}' if profile else '0.00',
        'position_allowance': f'{profile.position_allowance:.2f}' if profile else '0.00',
        'fixed_allowance': f'{profile.fixed_allowance:.2f}' if profile else '0.00',
        'performance_base': f'{profile.performance_base:.2f}' if profile else '0.00',
        'overtime_base': (f'{profile.overtime_base:.2f}' if profile and profile.overtime_base is not None else ''),
        'travel_allowance_per_day': f'{profile.travel_allowance_per_day:.2f}' if profile else '0.00',
        'sick_leave_deduction_rate': f'{profile.sick_leave_deduction_rate:.2f}' if profile else '40.00',
        'late_deduction_per_time': f'{profile.late_deduction_per_time:.2f}' if profile else '0.00',
        'early_leave_deduction_per_time': f'{profile.early_leave_deduction_per_time:.2f}' if profile else '0.00',
        'missing_card_deduction_per_time': f'{profile.missing_card_deduction_per_time:.2f}' if profile else '0.00',
        'social_security_personal': f'{profile.social_security_personal:.2f}' if profile else '0.00',
        'housing_fund_personal': f'{profile.housing_fund_personal:.2f}' if profile else '0.00',
        'social_security_company': f'{profile.social_security_company:.2f}' if profile else '0.00',
        'housing_fund_company': f'{profile.housing_fund_company:.2f}' if profile else '0.00',
        'other_fixed_deduction': f'{profile.other_fixed_deduction:.2f}' if profile else '0.00',
        'effective_date': str(profile.effective_date) if profile else '',
        'note': profile.note if profile else '',
        'updated_at': profile.updated_at.isoformat() if profile and profile.updated_at else '',
    }


def list_profiles(user, params):
    """查询员工薪资方案档案（限管理员、人事行政、财务或授权总经理）。"""
    _require_payroll_reader(user)
    qs = User.objects.all().order_by('-is_active', 'display_name', 'username', 'id')
    if params.get('employee'):
        qs = qs.filter(pk=identity(params.get('employee'), 'employee'))
    elif str(params.get('include_inactive', '')).lower() != 'true':
        qs = qs.filter(is_active=True)
    users = list(qs)
    profiles = {p.employee_id: p for p in HRCompensationProfile.objects.filter(employee_id__in=[u.pk for u in users])}
    rows = [_serialize_profile(emp, profiles.get(emp.pk)) for emp in users]
    return {
        'can_edit': has_role(user, PROFILE_WRITERS),
        'configured_count': sum(1 for r in rows if r['configured']),
        'total_count': len(rows),
        'rows': rows,
    }


def upsert_profile(actor, key, data):
    """新增或调整员工薪资方案档案（限人事行政、财务或管理员，记录调薪审计）。"""
    allowed = {
        'employee',
        'base_salary',
        'position_allowance',
        'fixed_allowance',
        'performance_base',
        'overtime_base',
        'travel_allowance_per_day',
        'sick_leave_deduction_rate',
        'late_deduction_per_time',
        'early_leave_deduction_per_time',
        'missing_card_deduction_per_time',
        'social_security_personal',
        'housing_fund_personal',
        'social_security_company',
        'housing_fund_company',
        'other_fixed_deduction',
        'effective_date',
        'note',
    }
    fields(data, allowed)
    context = {}

    def authorize(user):
        require_role(user, PROFILE_WRITERS)
        emp = get_object_or_404(User.objects.select_for_update(), pk=identity(data.get('employee'), 'employee'))
        context['employee'] = emp

    def execute(user):
        emp = context['employee']
        base_salary = number(data.get('base_salary'), 'base_salary', places=2)
        position_allowance = number(data.get('position_allowance', 0), 'position_allowance', places=2)
        fixed_allowance = number(data.get('fixed_allowance', 0), 'fixed_allowance', places=2)
        performance_base = number(data.get('performance_base', 0), 'performance_base', places=2)
        raw_ot_base = data.get('overtime_base')
        overtime_base = None if raw_ot_base in (None, '') else number(raw_ot_base, 'overtime_base', places=2)
        travel_per_day = number(data.get('travel_allowance_per_day', 0), 'travel_allowance_per_day', places=2)
        sick_rate = number(data.get('sick_leave_deduction_rate', '40.00'), 'sick_leave_deduction_rate', places=2)
        if sick_rate > HUNDRED:
            raise ValidationError({'sick_leave_deduction_rate': '病假扣款比例须在 0% 至 100% 之间。'})
        late_per = number(data.get('late_deduction_per_time', 0), 'late_deduction_per_time', places=2)
        early_per = number(data.get('early_leave_deduction_per_time', 0), 'early_leave_deduction_per_time', places=2)
        missing_per = number(
            data.get('missing_card_deduction_per_time', 0), 'missing_card_deduction_per_time', places=2
        )
        social_sec = number(data.get('social_security_personal', 0), 'social_security_personal', places=2)
        housing_fund = number(data.get('housing_fund_personal', 0), 'housing_fund_personal', places=2)
        social_sec_co = number(data.get('social_security_company', 0), 'social_security_company', places=2)
        housing_fund_co = number(data.get('housing_fund_company', 0), 'housing_fund_company', places=2)
        other_fixed = number(data.get('other_fixed_deduction', 0), 'other_fixed_deduction', places=2)
        eff_date = day(data, 'effective_date') if data.get('effective_date') not in (None, '') else timezone.localdate()
        note = text(data, 'note', default='', maximum=500)

        profile = HRCompensationProfile.objects.select_for_update().filter(employee=emp).first()
        before = (
            None
            if profile is None
            else {
                'base_salary': str(profile.base_salary),
                'position_allowance': str(profile.position_allowance),
                'performance_base': str(profile.performance_base),
            }
        )
        if profile is None:
            profile = HRCompensationProfile(employee=emp)
        profile.base_salary = base_salary
        profile.position_allowance = position_allowance
        profile.fixed_allowance = fixed_allowance
        profile.performance_base = performance_base
        profile.overtime_base = overtime_base
        profile.travel_allowance_per_day = travel_per_day
        profile.sick_leave_deduction_rate = sick_rate
        profile.late_deduction_per_time = late_per
        profile.early_leave_deduction_per_time = early_per
        profile.missing_card_deduction_per_time = missing_per
        profile.social_security_personal = social_sec
        profile.housing_fund_personal = housing_fund
        profile.social_security_company = social_sec_co
        profile.housing_fund_company = housing_fund_co
        profile.other_fixed_deduction = other_fixed
        profile.effective_date = eff_date
        profile.note = note
        save(profile, user)
        audit(
            user,
            'hrcompensationprofile.upsert',
            profile,
            employee=emp.pk,
            before=before,
            base_salary=str(base_salary),
            position_allowance=str(position_allowance),
            performance_base=str(performance_base),
            effective_date=str(eff_date),
            note=note,
        )
        return _serialize_profile(emp, profile)

    return perform(
        actor=actor,
        key=key,
        operation='hrcompensationprofile.upsert',
        payload={'data': data},
        authorize=authorize,
        execute=execute,
    )


def _recompute_item_totals(item):
    raw_att_ded = (
        item.personal_leave_deduction
        + item.sick_leave_deduction
        + item.absent_deduction
        + item.violation_deduction
        + item.attendance_adjustment
    )
    item.attendance_deduction = max(ZERO_2, _money(raw_att_ded))
    earnings = (
        item.base_salary
        + item.position_allowance
        + item.fixed_allowance
        + item.performance_pay
        + item.overtime_pay
        + item.travel_allowance
        + item.other_addition
    )
    item.gross_pay = max(ZERO_2, _money(earnings - item.attendance_deduction))
    deductions = item.social_security_personal + item.housing_fund_personal + item.income_tax + item.other_deduction
    item.net_pay = max(ZERO_2, _money(item.gross_pay - deductions))
    item.employer_cost = _money(item.gross_pay + item.social_security_company + item.housing_fund_company)


def _apply_attendance_and_profile(item, rec, profile, *, preserve_manual=False):
    scheduled = rec.scheduled_days
    if scheduled <= Decimal('0.0'):
        raise ValidationError(
            {'month': f'{person_label(rec.employee)} 的应出勤天数必须大于 0，无法按当月应出勤天数折算。'}
        )

    wage_base = profile.base_salary + profile.position_allowance
    daily_raw = wage_base / scheduled
    ot_base = profile.overtime_base if profile.overtime_base is not None else profile.base_salary
    ot_hourly_raw = ot_base / scheduled / HOURS_PER_DAY

    item.attendance_record = rec
    item.scheduled_days = rec.scheduled_days
    item.actual_days = rec.actual_days
    item.daily_wage = _money(daily_raw)
    item.overtime_hourly_wage = _money(ot_hourly_raw)
    item.annual_leave_days = rec.annual_leave_days
    item.personal_leave_days = rec.personal_leave_days
    item.sick_leave_days = rec.sick_leave_days
    item.comp_leave_days = rec.comp_leave_days
    item.other_leave_days = rec.other_leave_days
    item.business_trip_days = rec.business_trip_days
    item.outing_days = rec.outing_days
    item.effective_absent_days = rec.effective_absent_days
    item.effective_late_count = rec.effective_late_count
    item.effective_early_leave_count = rec.effective_early_leave_count
    item.effective_missing_cards = rec.effective_missing_cards
    item.overtime_workday_hours = rec.overtime_workday_hours
    item.overtime_weekend_hours = rec.overtime_weekend_hours
    item.overtime_holiday_hours = rec.overtime_holiday_hours
    item.overtime_comp_hours = rec.overtime_comp_hours

    item.base_salary = profile.base_salary
    item.position_allowance = profile.position_allowance
    item.fixed_allowance = profile.fixed_allowance
    if not preserve_manual:
        item.performance_pay = profile.performance_base
        item.other_addition = ZERO_2
        item.attendance_adjustment = ZERO_2
        item.social_security_personal = profile.social_security_personal
        item.housing_fund_personal = profile.housing_fund_personal
        item.social_security_company = profile.social_security_company
        item.housing_fund_company = profile.housing_fund_company
        item.income_tax = ZERO_2
        item.other_deduction = profile.other_fixed_deduction
        item.adjustment_note = ''

    weighted_ot_hours = (
        Decimal('1.5') * rec.overtime_workday_hours
        + Decimal('2.0') * rec.overtime_weekend_hours
        + Decimal('3.0') * rec.overtime_holiday_hours
    )
    item.overtime_pay = _money(ot_hourly_raw * weighted_ot_hours)
    item.travel_allowance = _money(rec.business_trip_days * profile.travel_allowance_per_day)

    item.personal_leave_deduction = _money(rec.personal_leave_days * daily_raw)
    item.sick_leave_deduction = _money(rec.sick_leave_days * daily_raw * (profile.sick_leave_deduction_rate / HUNDRED))
    item.absent_deduction = _money(rec.effective_absent_days * daily_raw)
    item.violation_deduction = _money(
        Decimal(rec.effective_late_count) * profile.late_deduction_per_time
        + Decimal(rec.effective_early_leave_count) * profile.early_leave_deduction_per_time
        + Decimal(rec.effective_missing_cards) * profile.missing_card_deduction_per_time
    )
    _recompute_item_totals(item)


def _apply_bonus_item(item, *, preserve_manual=False):
    item.attendance_record = None
    item.scheduled_days = Decimal('0.0')
    item.actual_days = Decimal('0.0')
    item.daily_wage = ZERO_2
    item.overtime_hourly_wage = ZERO_2
    item.base_salary = ZERO_2
    item.position_allowance = ZERO_2
    item.fixed_allowance = ZERO_2
    item.overtime_pay = ZERO_2
    item.travel_allowance = ZERO_2
    item.personal_leave_deduction = ZERO_2
    item.sick_leave_deduction = ZERO_2
    item.absent_deduction = ZERO_2
    item.violation_deduction = ZERO_2
    if not preserve_manual:
        item.performance_pay = ZERO_2
        item.other_addition = ZERO_2
        item.attendance_adjustment = ZERO_2
        item.social_security_personal = ZERO_2
        item.housing_fund_personal = ZERO_2
        item.social_security_company = ZERO_2
        item.housing_fund_company = ZERO_2
        item.income_tax = ZERO_2
        item.other_deduction = ZERO_2
        item.adjustment_note = ''
    _recompute_item_totals(item)


def generate_payroll(actor, key, data):
    """基于已锁定月度考勤底表与员工薪资档案一键生成/重算当月工资草稿，或发起独立年终/专项奖金发放批次（限人事行政或管理员）。"""
    fields(data, {'month', 'run_type', 'reset_adjustments', 'note'})
    month_str, _, _ = hr_attendance.parse_month(data.get('month'))
    run_type = _parse_run_type(data.get('run_type'))
    reset_adjustments = bool(data.get('reset_adjustments', False))
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        att_period = None
        if run_type == HRPayrollPeriod.RunType.MONTHLY:
            att_period = HRAttendancePeriod.objects.select_for_update().filter(month=month_str).first()
            if not att_period or att_period.status != HRAttendancePeriod.Status.LOCKED:
                raise Conflict(
                    f'{month_str} 月度考勤尚未锁定，请先完成企微考勤导入、异常核销并锁定考勤后再生成工资表。'
                )
        pay_period = HRPayrollPeriod.objects.select_for_update().filter(month=month_str, run_type=run_type).first()
        if pay_period and pay_period.status != HRPayrollPeriod.Status.DRAFT:
            raise Conflict(
                f'{month_str} {RUN_TYPE_LABELS[run_type]}当前状态为「{pay_period.get_status_display()}」，不可重新生成。'
            )
        context['att_period'] = att_period
        context['pay_period'] = pay_period

    def execute(user):
        att_period = context['att_period']
        pay_period = context['pay_period']

        if run_type == HRPayrollPeriod.RunType.BONUS:
            employees = list(User.objects.filter(is_active=True).order_by('id'))
            if not employees:
                raise ValidationError({'month': '当前无在职员工，无法生成奖金表。'})
            if pay_period is None:
                pay_period = HRPayrollPeriod(
                    month=month_str,
                    run_type=run_type,
                    attendance_period=None,
                    status=HRPayrollPeriod.Status.DRAFT,
                )
            if data.get('note') not in (None, ''):
                pay_period.note = text(data, 'note', default='', maximum=500)
            save(pay_period, user)

            existing_items = {
                item.employee_id: item for item in HRPayrollItem.objects.select_for_update().filter(period=pay_period)
            }
            incoming_ids = set()
            for emp in employees:
                incoming_ids.add(emp.pk)
                existing = existing_items.get(emp.pk)
                preserve = existing is not None and not reset_adjustments
                item = existing or HRPayrollItem(period=pay_period, employee=emp)
                _apply_bonus_item(item, preserve_manual=preserve)
                save(item, user)
            for stale_emp_id, stale_item in existing_items.items():
                if stale_emp_id not in incoming_ids:
                    stale_item.soft_delete(user)

            audit(
                user,
                'hrpayroll.generate',
                pay_period,
                month=month_str,
                run_type=run_type,
                employee_count=len(employees),
                reset_adjustments=reset_adjustments,
            )
            return payroll_report(user, {'month': month_str, 'run_type': run_type})

        records = list(
            HRAttendanceRecord.objects.filter(period=att_period).select_related('employee').order_by('employee_id')
        )
        if not records:
            raise ValidationError({'month': f'{month_str} 考勤底表无员工记录，无法生成工资表。'})

        emp_ids = [r.employee_id for r in records]
        profiles = {p.employee_id: p for p in HRCompensationProfile.objects.filter(employee_id__in=emp_ids)}
        missing = [person_label(r.employee) for r in records if r.employee_id not in profiles]
        if missing:
            raise ValidationError({'month': f'以下员工尚未配置薪资方案，请先维护后再算薪：{"、".join(missing)}。'})

        if pay_period is None:
            pay_period = HRPayrollPeriod(
                month=month_str,
                run_type=run_type,
                attendance_period=att_period,
                status=HRPayrollPeriod.Status.DRAFT,
            )
        else:
            pay_period.attendance_period = att_period
        if data.get('note') not in (None, ''):
            pay_period.note = text(data, 'note', default='', maximum=500)
        save(pay_period, user)

        existing_items = {
            item.employee_id: item for item in HRPayrollItem.objects.select_for_update().filter(period=pay_period)
        }
        incoming_ids = set()
        for rec in records:
            incoming_ids.add(rec.employee_id)
            existing = existing_items.get(rec.employee_id)
            preserve = existing is not None and not reset_adjustments
            item = existing or HRPayrollItem(period=pay_period, employee=rec.employee)
            _apply_attendance_and_profile(item, rec, profiles[rec.employee_id], preserve_manual=preserve)
            save(item, user)

        for stale_emp_id, stale_item in existing_items.items():
            if stale_emp_id not in incoming_ids:
                stale_item.soft_delete(user)

        audit(
            user,
            'hrpayroll.generate',
            pay_period,
            month=month_str,
            run_type=run_type,
            employee_count=len(records),
            reset_adjustments=reset_adjustments,
        )
        return payroll_report(user, {'month': month_str, 'run_type': run_type})

    return perform(
        actor=actor,
        key=key,
        operation='hrpayroll.generate',
        payload={'month': month_str, 'run_type': run_type, 'reset_adjustments': reset_adjustments},
        authorize=authorize,
        execute=execute,
    )


def update_payroll_item(actor, key, item_id, data):
    """按阶段微调单人月度工资项：草稿期由人事调整绩效/补发/考勤微调，财务复核期由财务填个税/五险一金/扣款。"""
    hr_fields = {'performance_pay', 'other_addition', 'attendance_adjustment', 'adjustment_note'}
    fin_fields = {
        'income_tax',
        'social_security_personal',
        'housing_fund_personal',
        'social_security_company',
        'housing_fund_company',
        'other_deduction',
        'adjustment_note',
    }
    rid = identity(item_id, 'payroll_item')
    context = {}

    def authorize(user):
        item = get_object_or_404(HRPayrollItem.objects.select_for_update().select_related('period', 'employee'), pk=rid)
        period = HRPayrollPeriod.objects.select_for_update().get(pk=item.period_id)
        if period.status == HRPayrollPeriod.Status.DRAFT:
            require_role(user, HR_ADMINS)
            fields(data, hr_fields)
            context['stage'] = 'hr'
        elif period.status == HRPayrollPeriod.Status.FINANCE_REVIEW:
            require_role(user, FINANCE)
            fields(data, fin_fields)
            context['stage'] = 'finance'
        else:
            raise Conflict(f'{period.month} 工资表处于「{period.get_status_display()}」状态，不可编辑明细。')
        context['item'] = item
        context['period'] = period

    def execute(user):
        item = context['item']
        period = context['period']
        before = {'gross_pay': str(item.gross_pay), 'income_tax': str(item.income_tax), 'net_pay': str(item.net_pay)}

        if context['stage'] == 'hr':
            if 'performance_pay' in data and data['performance_pay'] not in (None, ''):
                item.performance_pay = number(data['performance_pay'], 'performance_pay', places=2)
            if 'other_addition' in data and data['other_addition'] not in (None, ''):
                item.other_addition = number(data['other_addition'], 'other_addition', places=2)
            if 'attendance_adjustment' in data and data['attendance_adjustment'] not in (None, ''):
                # 允许正数加扣或负数豁免
                raw_adj = str(data['attendance_adjustment']).strip()
                try:
                    val = Decimal(raw_adj)
                    if not val.is_finite() or abs(val) >= Decimal('1e10') or val != val.quantize(Decimal('0.01')):
                        raise ValueError
                except Exception as exc:
                    raise ValidationError(
                        {'attendance_adjustment': '考勤微调金额须为最多两位小数的有效数字。'}
                    ) from exc
                item.attendance_adjustment = _money(val)
        else:
            for field_name in (
                'income_tax',
                'social_security_personal',
                'housing_fund_personal',
                'social_security_company',
                'housing_fund_company',
                'other_deduction',
            ):
                if field_name in data and data[field_name] not in (None, ''):
                    setattr(item, field_name, number(data[field_name], field_name, places=2))

        if 'adjustment_note' in data:
            item.adjustment_note = text(data, 'adjustment_note', default='', maximum=500)

        _recompute_item_totals(item)
        save(item, user)
        audit(
            user,
            'hrpayroll.edit_item',
            item,
            month=period.month,
            stage=context['stage'],
            employee=item.employee_id,
            before=before,
            gross_pay=str(item.gross_pay),
            income_tax=str(item.income_tax),
            net_pay=str(item.net_pay),
            note=item.adjustment_note,
        )
        return {**_serialize_payroll_item(item), 'review_flags': payroll_review_flags(item)}

    return perform(
        actor=actor,
        key=key,
        operation='hrpayroll.edit_item',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def _read_tax(upload):
    if upload is None or not hasattr(upload, 'read'):
        raise ValidationError({'file': '请选择包含员工账号/姓名与当月个税的 CSV 或 XLSX 文件。'})
    content = upload.read(MAX_BYTES + 1)
    if not content or len(content) > MAX_BYTES:
        raise ValidationError({'file': '文件不能为空且不能超过 5 MB。'})
    suffix = Path(upload.name or '').suffix.lower()
    try:
        if suffix == '.csv':
            rows = list(csv.reader(io.StringIO(content.decode('utf-8-sig')), strict=True))[:1000]
        elif suffix == '.xlsx':
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            try:
                rows = [list(r)[:20] for r in book.worksheets[0].iter_rows(values_only=True)][:1000]
            finally:
                book.close()
        else:
            raise ValidationError({'file': '仅支持 UTF-8 CSV 或 XLSX 文件。'})
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError({'file': '无法读取个税表格，请重新导出后上传。'}) from exc

    if len(rows) < 2:
        raise ValidationError({'file': '个税表格缺少数据行。'})

    header = [str(c or '').strip() for c in rows[0]]
    acct_col = next((i for i, h in enumerate(header) if h in TAX_ACCOUNT_HEADERS), None)
    name_col = next((i for i, h in enumerate(header) if h in TAX_NAME_HEADERS), None)
    tax_col = next((i for i, h in enumerate(header) if h in TAX_AMOUNT_HEADERS), None)
    if (acct_col is None and name_col is None) or tax_col is None:
        raise ValidationError(
            {'file': '表头须包含「系统账号/员工姓名」列及「当月个税」列（可先点「导出税前申报表」后回填）。'}
        )
    return rows, acct_col, name_col, tax_col


def _tax_rows(actor, upload, mapping, *, foreign):
    """读出 [(行号, 账号, 姓名, 个税)]；foreign 为真时才接受其他格式，返回识别结果供人核对。"""
    adapted = None
    try:
        if mapping:
            raise ValidationError({'file': '按核对过的列读取。'})
        rows, acct_col, name_col, tax_col = _read_tax(upload)
    except ValidationError as exc:
        if not foreign or upload is None or not hasattr(upload, 'read'):
            raise
        upload.seek(0)
        adapted = layouts.adapt(
            actor, 'income-tax', '员工当月个人所得税', TAX_COLUMNS, upload,
            mapping=mapping, original=exc, people=hr_attendance.staff_names(),
        )  # fmt: skip
        rows = [[], *adapted.padded(['account', 'name', 'income_tax'])]
        acct_col, name_col, tax_col = 0, 1, 2

    parsed = []
    for line_no, raw in enumerate(rows[1:], start=2):
        if not raw or all(c is None or str(c).strip() == '' for c in raw):
            continue
        acct = str(raw[acct_col] if acct_col is not None and acct_col < len(raw) else '' or '').strip().lower()
        name = str(raw[name_col] if name_col is not None and name_col < len(raw) else '' or '').strip()
        tax_raw = raw[tax_col] if tax_col < len(raw) else ''
        if not acct and not name:
            continue
        tax_val = (
            ZERO_2
            if tax_raw in (None, '', '-', '--')
            else number(str(tax_raw).replace(',', ''), f'第{line_no}行个税', places=2)
        )
        parsed.append((line_no, acct, name, tax_val))
    if not parsed:
        raise ValidationError({'file': '个税表格缺少数据行。'})
    return parsed, adapted


def preview_income_tax(actor, month_raw, upload, run_type_raw=None, mapping=None):
    """先给人看读出的个税再导入，不写入工资表。"""
    require_role(actor, FINANCE)
    month_str, _, _ = hr_attendance.parse_month(month_raw)
    run_type = _parse_run_type(run_type_raw)
    parsed, adapted = _tax_rows(actor, upload, mapping, foreign=True)
    rows = [[line, acct, name, str(tax)] for line, acct, name, tax in parsed]
    return {
        'rows': [{'line': line, 'employee': name or acct, 'income_tax': tax} for line, acct, name, tax in rows],
        'count': len(rows),
        'total': str(sum((row[3] for row in parsed), ZERO_2)),
        **({'recognized': adapted.info} if adapted else {}),
        'token': signing.dumps(
            {
                'actor': actor.pk,
                'month': month_str,
                'run_type': run_type,
                'rows': rows,
                'layout': adapted.layout if adapted else None,
            },
            salt=TAX_SALT,
            compress=True,
        ),
    }


def import_income_tax(actor, key, month_raw, upload=None, run_type_raw=None, token=None):
    """财务在「待财务复核」阶段批量导入当月个税：确认预览过的内容，或直接上传标准格式的表格。"""
    month_str, _, _ = hr_attendance.parse_month(month_raw)
    run_type = _parse_run_type(run_type_raw)
    layout = None
    if token:
        try:
            batch = signing.loads(token, salt=TAX_SALT, max_age=1800)
        except (signing.BadSignature, TypeError) as exc:
            raise ValidationError({'file': '预览已过期或无效，请重新选择文件。'}) from exc
        if (batch['actor'], batch['month'], batch['run_type']) != (actor.pk, month_str, run_type):
            raise ValidationError({'file': '预览的月份、类型或操作人不一致，请重新选择文件。'})
        parsed = [(line, acct, name, Decimal(tax)) for line, acct, name, tax in batch['rows']]
        layout = batch['layout']
    else:
        parsed, _ = _tax_rows(actor, upload, None, foreign=False)

    context = {}

    def authorize(user):
        require_role(user, FINANCE)
        period = HRPayrollPeriod.objects.select_for_update().filter(month=month_str, run_type=run_type).first()
        if not period:
            raise ValidationError({'month': f'{month_str} {RUN_TYPE_LABELS[run_type]}尚未生成。'})
        if period.status != HRPayrollPeriod.Status.FINANCE_REVIEW:
            raise Conflict('仅在「待财务复核」阶段支持批量导入当月个税。')
        context['period'] = period

    def execute(user):
        period = context['period']
        items = list(HRPayrollItem.objects.select_for_update().filter(period=period).select_related('employee'))
        by_user = {i.employee.username.lower(): i for i in items}
        by_name = {}
        for i in items:
            if i.employee.display_name:
                by_name.setdefault(i.employee.display_name.strip(), []).append(i)

        updated = 0
        unmatched = []
        for line_no, acct, name, tax_val in parsed:
            target = by_user.get(acct) if acct else None
            if target is None and name:
                matches = by_name.get(name, [])
                if len(matches) == 1:
                    target = matches[0]
            if target is None:
                unmatched.append(f'第{line_no}行({name or acct})')
                continue
            target.income_tax = tax_val
            _recompute_item_totals(target)
            save(target, user)
            updated += 1
        if unmatched:
            raise ValidationError(
                {'file': f'以下员工不在 {month_str} 工资表内或姓名重名，整批未导入：{"、".join(unmatched)}。'}
            )
        layouts.confirm(user, layout)
        audit(user, 'hrpayroll.import_tax', period, month=month_str, run_type=run_type, updated_count=updated)
        return payroll_report(user, {'month': month_str, 'run_type': run_type})

    return perform(
        actor=actor,
        key=key,
        operation='hrpayroll.import_tax',
        payload={'month': month_str, 'run_type': run_type, 'count': len(parsed)},
        authorize=authorize,
        execute=execute,
    )


def submit_payroll(actor, key, data):
    """人事行政或管理员将月度工资/奖金草稿提交给财务复核。"""
    fields(data, {'month', 'run_type', 'note'})
    month_str, _, _ = hr_attendance.parse_month(data.get('month'))
    run_type = _parse_run_type(data.get('run_type'))
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        period = HRPayrollPeriod.objects.select_for_update().filter(month=month_str, run_type=run_type).first()
        if not period:
            raise ValidationError({'month': f'{month_str} {RUN_TYPE_LABELS[run_type]}尚未生成。'})
        if period.status != HRPayrollPeriod.Status.DRAFT:
            raise Conflict('仅人事核算草稿状态的工资表可以提交财务复核。')
        context['period'] = period

    def execute(user):
        period = context['period']
        if not HRPayrollItem.objects.filter(period=period).exists():
            raise ValidationError({'month': f'{month_str} 工资表无明细，无法提交。'})
        note = text(data, 'note', default='', maximum=500)
        period.status = HRPayrollPeriod.Status.FINANCE_REVIEW
        period.submitted_by = user
        period.submitted_at = timezone.now()
        if note:
            period.note = note
        save(period, user)
        from . import approval_flows

        approval_flows.start(
            user,
            'payroll',
            f'hrpayrollperiod:{period.pk}',
            exclude_user_ids={user.pk},
        )
        audit(user, 'hrpayroll.submit', period, month=month_str, run_type=run_type, note=note)
        return payroll_report(user, {'month': month_str, 'run_type': run_type})

    return perform(
        actor=actor,
        key=key,
        operation='hrpayroll.submit',
        payload={'month': month_str, 'run_type': run_type, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def finance_confirm_payroll(actor, key, data):
    """财务复核确认月度工资/奖金表与个税，提交管理员/授权总经理批准发放（防自审）。"""
    fields(data, {'month', 'run_type', 'note', 'reason'})
    month_str, _, _ = hr_attendance.parse_month(data.get('month'))
    run_type = _parse_run_type(data.get('run_type'))
    context = {}

    def authorize(user):
        from . import approval_flows

        period = HRPayrollPeriod.objects.select_for_update().filter(month=month_str, run_type=run_type).first()
        if not period:
            raise ValidationError({'month': f'{month_str} {RUN_TYPE_LABELS[run_type]}不存在。'})
        if period.status != HRPayrollPeriod.Status.FINANCE_REVIEW:
            raise Conflict('当前工资表不处于「待财务复核」状态。')
        inst = approval_flows.active_instance(f'hrpayrollperiod:{period.pk}')
        if inst is not None and inst.status == 'pending':
            ok, err = approval_flows.can_approve(
                user, inst, exclude_user_ids={period.submitted_by_id}, stage='finance_review'
            )
            if not ok:
                raise PermissionDenied(err)
        else:
            require_role(user, BUSINESS_FINANCE)
            if period.submitted_by_id == user.pk:
                raise PermissionDenied('提交核算人与财务复核人不能为同一人，请由其他财务人员复核。')
        context['period'] = period
        context['inst'] = inst
        context['self_confirm'] = False

    def execute(user):
        from . import approval_flows

        period = context['period']
        inst = context.get('inst')
        note = text(data, 'note', default='', maximum=500)
        reason = text(data, 'reason', default='', maximum=500)
        if context['self_confirm'] and not (reason or note):
            raise ValidationError({'reason': '管理员复核本人提交的工资表时必须填写例外说明。'})
        stage_done = True
        if inst is not None and inst.status == 'pending':
            _, stage_done, _, _ = approval_flows.advance(
                user, inst, note=reason or note, exclude_user_ids={period.submitted_by_id}, stage='finance_review'
            )
        if stage_done:
            period.status = HRPayrollPeriod.Status.PENDING_APPROVAL
            period.finance_confirmed_by = user
            period.finance_confirmed_at = timezone.now()
            period.finance_note = reason or note
        else:
            period.finance_note = reason or note
        save(period, user)
        audit(
            user,
            'hrpayroll.finance_confirm',
            period,
            month=month_str,
            run_type=run_type,
            self_confirmed=context['self_confirm'],
            note=period.finance_note,
        )
        return payroll_report(user, {'month': month_str, 'run_type': run_type})

    return perform(
        actor=actor,
        key=key,
        operation='hrpayroll.finance_confirm',
        payload={'month': month_str, 'run_type': run_type, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def approve_and_pay_payroll(actor, key, data):
    """管理员或授权总经理终审批准并发放月度工资或奖金（防自批；发放后员工可见本人工资条）。"""
    fields(data, {'month', 'run_type', 'pay_date', 'note', 'reason'})
    month_str, _, _ = hr_attendance.parse_month(data.get('month'))
    run_type = _parse_run_type(data.get('run_type'))
    context = {}

    def authorize(user):
        from . import approval_flows

        period = HRPayrollPeriod.objects.select_for_update().filter(month=month_str, run_type=run_type).first()
        if not period:
            raise ValidationError({'month': f'{month_str} {RUN_TYPE_LABELS[run_type]}不存在。'})
        if period.status != HRPayrollPeriod.Status.PENDING_APPROVAL:
            raise Conflict('仅财务复核确认后的工资表可以批准发放。')
        inst = approval_flows.active_instance(f'hrpayrollperiod:{period.pk}')
        excluded = {period.submitted_by_id, period.finance_confirmed_by_id}
        if inst is not None and inst.status == 'pending':
            ok, err = approval_flows.can_approve(user, inst, exclude_user_ids=excluded, stage='pending_approval')
            if not ok:
                raise PermissionDenied(err)
        else:
            if not business_reports_allowed(user):
                raise PermissionDenied(
                    '仅总经理或已授权经营报表的项目经理可批准发放月度工资，纯系统管理员不具备审批权限。'
                )
            if period.submitted_by_id == user.pk or period.finance_confirmed_by_id == user.pk:
                raise PermissionDenied('审批人不能与核算提交人或财务复核人为同一人，请由其他授权人审批。')
        context['period'] = period
        context['inst'] = inst
        context['self_approve'] = False

    def execute(user):
        from . import approval_flows

        period = context['period']
        inst = context.get('inst')
        note = text(data, 'note', default='', maximum=500)
        reason = text(data, 'reason', default='', maximum=500)
        if context['self_approve'] and not (reason or note):
            raise ValidationError({'reason': '管理员审批本人参与核算/复核的工资表时必须填写例外原因。'})
        all_done = True
        if inst is not None and inst.status == 'pending':
            all_done, _, _, _ = approval_flows.advance(
                user,
                inst,
                note=reason or note,
                exclude_user_ids={period.submitted_by_id, period.finance_confirmed_by_id},
                stage='pending_approval',
            )
        if not all_done:
            period.approval_note = reason or note
            save(period, user)
            audit(user, 'hrpayroll.approve_step', period, month=month_str, run_type=run_type, note=period.approval_note)
            return payroll_report(user, {'month': month_str, 'run_type': run_type})
        pay_date = day(data, 'pay_date') if data.get('pay_date') not in (None, '') else timezone.localdate()
        period.status = HRPayrollPeriod.Status.PAID
        period.approved_by = user
        period.approved_at = timezone.now()
        period.approval_note = reason or note
        period.pay_date = pay_date
        save(period, user)
        audit(
            user,
            'hrpayroll.approve_pay',
            period,
            month=month_str,
            run_type=run_type,
            pay_date=str(pay_date),
            self_approved=context['self_approve'],
            note=period.approval_note,
        )
        from apps.core import wecom

        employee_ids = list(HRPayrollItem.objects.filter(period=period).values_list('employee_id', flat=True))
        title_label = '月度工资条' if run_type == HRPayrollPeriod.RunType.MONTHLY else f'{RUN_TYPE_LABELS[run_type]}条'
        wecom.notify_on_commit(
            employee_ids,
            f'{month_str} {title_label}已发放',
            f'发放日期：{pay_date}\n您本期的{title_label}明细已在 ERP 中公布，请前往「人事行政 → 我的考勤与工资」查看。',
            '/hr?section=my',
        )
        return payroll_report(user, {'month': month_str, 'run_type': run_type})

    return perform(
        actor=actor,
        key=key,
        operation='hrpayroll.approve_pay',
        payload={'month': month_str, 'run_type': run_type, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def reject_payroll(actor, key, data):
    """退回月度工资/奖金表至人事核算草稿（须填原因）。"""
    fields(data, {'month', 'run_type', 'reason'})
    month_str, _, _ = hr_attendance.parse_month(data.get('month'))
    run_type = _parse_run_type(data.get('run_type'))
    context = {}

    def authorize(user):
        period = HRPayrollPeriod.objects.select_for_update().filter(month=month_str, run_type=run_type).first()
        if not period:
            raise ValidationError({'month': f'{month_str} {RUN_TYPE_LABELS[run_type]}不存在。'})
        if period.status == HRPayrollPeriod.Status.FINANCE_REVIEW:
            require_role(user, BUSINESS_FINANCE)
        elif period.status == HRPayrollPeriod.Status.PENDING_APPROVAL:
            if not business_reports_allowed(user):
                raise PermissionDenied('仅总经理或授权经理可驳回待发放工资表。')
        elif period.status == HRPayrollPeriod.Status.PAID:
            if not business_reports_allowed(user):
                raise PermissionDenied('仅总经理或授权经理可撤回已发放的工资表。')
            if period.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
                raise Conflict('这张工资表已与银行流水核销，请财务先取消匹配，再撤回更正。')
        else:
            raise Conflict('当前状态的工资表不可退回。')
        context['period'] = period

    def execute(user):
        period = context['period']
        previous = period.status
        reason = text(data, 'reason', maximum=500)
        period.status = HRPayrollPeriod.Status.DRAFT
        period.rejected_by = user
        period.rejected_at = timezone.now()
        period.reject_reason = reason
        if previous == HRPayrollPeriod.Status.PAID:
            period.approved_by = period.approved_at = period.pay_date = None
        save(period, user)
        from . import approval_flows

        approval_flows.close(user, f'hrpayrollperiod:{period.pk}', status='rejected', note=reason)
        audit(user, 'hrpayroll.reject', period, month=month_str, run_type=run_type, from_status=previous, reason=reason)
        if previous == HRPayrollPeriod.Status.PAID:
            from apps.core import wecom

            wecom.notify_on_commit(
                list(HRPayrollItem.objects.filter(period=period).values_list('employee_id', flat=True)),
                f'{month_str} {RUN_TYPE_LABELS[run_type]}正在更正',
                '之前公布的工资条暂时收回，更正并重新批准后再查看。',
                '/hr?section=my',
            )
        return payroll_report(user, {'month': month_str, 'run_type': run_type})

    return perform(
        actor=actor,
        key=key,
        operation='hrpayroll.reject',
        payload={'month': month_str, 'run_type': run_type, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def payroll_review_flags(item):
    """算薪后需要人事、财务人工核对的情况；只做提示，不改金额。"""
    flags = []
    hire = item.employee.hire_date
    month = item.period.month
    if hire and hire.strftime('%Y-%m') == month and hire.day > 1:
        flags.append(f'本月 {hire.day} 日入职：基本工资按整月计，请核对考勤应出勤天数是否已按入职日折算。')
    if item.period.run_type == HRPayrollPeriod.RunType.MONTHLY and not item.employee.is_active:
        flags.append('该员工账号已停用：如为月中离职，请核对出勤天数与基本工资折算。')
    deductions = item.social_security_personal + item.housing_fund_personal + item.income_tax + item.other_deduction
    shortfall = deductions - item.gross_pay
    if shortfall > ZERO_2:
        flags.append(f'代扣合计超过应发 {shortfall:.2f} 元，实发按 0 计；差额请安排下月补扣或个人补缴。')
    return flags


def _serialize_payroll_item(item):
    return {
        'id': item.pk,
        'month': item.period.month,
        'run_type': item.period.run_type,
        'run_type_label': RUN_TYPE_LABELS.get(item.period.run_type, item.period.run_type),
        'period_status': item.period.status,
        'period_status_label': PAYROLL_STATUS_LABELS.get(item.period.status, item.period.status),
        'pay_date': str(item.period.pay_date) if item.period.pay_date else '',
        'employee': item.employee_id,
        'username': item.employee.username,
        'employee_name': person_label(item.employee),
        'department': item.employee.department or '',
        'role_labels': '、'.join(ROLE_LABELS.get(r, r) for r in sorted(roles(item.employee))),
        'scheduled_days': f'{item.scheduled_days:.1f}',
        'actual_days': f'{item.actual_days:.1f}',
        'daily_wage': f'{item.daily_wage:.2f}',
        'overtime_hourly_wage': f'{item.overtime_hourly_wage:.2f}',
        'annual_leave_days': f'{item.annual_leave_days:.1f}',
        'personal_leave_days': f'{item.personal_leave_days:.1f}',
        'sick_leave_days': f'{item.sick_leave_days:.1f}',
        'comp_leave_days': f'{item.comp_leave_days:.1f}',
        'other_leave_days': f'{item.other_leave_days:.1f}',
        'business_trip_days': f'{item.business_trip_days:.1f}',
        'outing_days': f'{item.outing_days:.1f}',
        'effective_absent_days': f'{item.effective_absent_days:.1f}',
        'effective_late_count': item.effective_late_count,
        'effective_early_leave_count': item.effective_early_leave_count,
        'effective_missing_cards': item.effective_missing_cards,
        'overtime_workday_hours': f'{item.overtime_workday_hours:.1f}',
        'overtime_weekend_hours': f'{item.overtime_weekend_hours:.1f}',
        'overtime_holiday_hours': f'{item.overtime_holiday_hours:.1f}',
        'overtime_comp_hours': f'{item.overtime_comp_hours:.1f}',
        'base_salary': f'{item.base_salary:.2f}',
        'position_allowance': f'{item.position_allowance:.2f}',
        'fixed_allowance': f'{item.fixed_allowance:.2f}',
        'performance_pay': f'{item.performance_pay:.2f}',
        'overtime_pay': f'{item.overtime_pay:.2f}',
        'travel_allowance': f'{item.travel_allowance:.2f}',
        'other_addition': f'{item.other_addition:.2f}',
        'personal_leave_deduction': f'{item.personal_leave_deduction:.2f}',
        'sick_leave_deduction': f'{item.sick_leave_deduction:.2f}',
        'absent_deduction': f'{item.absent_deduction:.2f}',
        'violation_deduction': f'{item.violation_deduction:.2f}',
        'attendance_adjustment': f'{item.attendance_adjustment:.2f}',
        'attendance_deduction': f'{item.attendance_deduction:.2f}',
        'gross_pay': f'{item.gross_pay:.2f}',
        'social_security_personal': f'{item.social_security_personal:.2f}',
        'housing_fund_personal': f'{item.housing_fund_personal:.2f}',
        'social_security_company': f'{item.social_security_company:.2f}',
        'housing_fund_company': f'{item.housing_fund_company:.2f}',
        'income_tax': f'{item.income_tax:.2f}',
        'other_deduction': f'{item.other_deduction:.2f}',
        'net_pay': f'{item.net_pay:.2f}',
        'employer_cost': f'{item.employer_cost:.2f}',
        'adjustment_note': item.adjustment_note,
    }


def payroll_report(user, params):
    """查询指定月份工资表与审批状态（限管理员、人事行政、财务或授权总经理）。"""
    _require_payroll_reader(user)
    if str(params.get('scope') or '').strip() == 'paid':
        periods = list(
            HRPayrollPeriod.objects.filter(status=HRPayrollPeriod.Status.PAID).order_by('-month', 'run_type')
        )
        from .banking import PAYROLL_PARTS, payroll_unmatched

        parts = payroll_unmatched(periods)
        return {
            'results': [
                {
                    'id': p.pk,
                    'month': p.month,
                    'run_type': p.run_type,
                    'run_type_label': RUN_TYPE_LABELS.get(p.run_type, p.run_type),
                    'pay_date': str(p.pay_date) if p.pay_date else '',
                    'net_total': f'{parts[p.pk][""][0]:.2f}',
                    'bank_matched': f'{parts[p.pk][""][1]:.2f}',
                    'bank_unmatched': f'{parts[p.pk][""][2]:.2f}',
                    # 社保、公积金、个税代缴：单位加个人合计与待核销金额，供银行出账流水核销时选择。
                    'remittances': {
                        part: {'label': label, 'total': f'{total:.2f}', 'unmatched': f'{left:.2f}'}
                        for part, (label, _) in PAYROLL_PARTS.items()
                        if part
                        for total, _, left in [parts[p.pk][part]]
                    },
                }
                for p in periods
            ]
        }
    month_str, _, _ = hr_attendance.parse_month(params.get('month'))
    run_type = _parse_run_type(params.get('run_type'))
    att_period = HRAttendancePeriod.objects.filter(month=month_str).first()
    period = (
        HRPayrollPeriod.objects.select_related(
            'attendance_period', 'submitted_by', 'finance_confirmed_by', 'approved_by', 'rejected_by'
        )
        .filter(month=month_str, run_type=run_type)
        .first()
    )
    items = (
        list(
            HRPayrollItem.objects.filter(period=period)
            .select_related('period', 'employee')
            .order_by('employee__display_name', 'employee__username', 'id')
        )
        if period
        else []
    )
    rows = [{**_serialize_payroll_item(item), 'review_flags': payroll_review_flags(item)} for item in items]

    def sum_field(attr):
        return f'{sum((getattr(item, attr) for item in items), ZERO_2):.2f}'

    totals = {
        'employee_count': len(items),
        'base_total': sum_field('base_salary'),
        'overtime_pay_total': sum_field('overtime_pay'),
        'travel_allowance_total': sum_field('travel_allowance'),
        'attendance_deduction_total': sum_field('attendance_deduction'),
        'gross_pay_total': sum_field('gross_pay'),
        'social_security_total': sum_field('social_security_personal'),
        'housing_fund_total': sum_field('housing_fund_personal'),
        'social_security_company_total': sum_field('social_security_company'),
        'housing_fund_company_total': sum_field('housing_fund_company'),
        'income_tax_total': sum_field('income_tax'),
        'net_pay_total': sum_field('net_pay'),
        'employer_cost_total': sum_field('employer_cost'),
    }

    is_hr = has_role(user, HR_ADMINS)
    is_fin = has_role(user, BUSINESS_FINANCE)
    is_approver = business_reports_allowed(user)
    is_admin = False
    att_locked = bool(att_period and att_period.status == HRAttendancePeriod.Status.LOCKED)

    status = period.status if period else 'uncreated'
    can_finance_confirm = bool(
        period and status == HRPayrollPeriod.Status.FINANCE_REVIEW and is_fin and period.submitted_by_id != user.pk
    )
    can_approve_pay = bool(
        period
        and status == HRPayrollPeriod.Status.PENDING_APPROVAL
        and is_approver
        and period.submitted_by_id != user.pk
        and period.finance_confirmed_by_id != user.pk
    )

    period_info = (
        {
            'id': period.pk,
            'month': period.month,
            'run_type': period.run_type,
            'run_type_label': RUN_TYPE_LABELS.get(period.run_type, period.run_type),
            'status': period.status,
            'status_label': PAYROLL_STATUS_LABELS.get(period.status, period.status),
            'submitted_by': period.submitted_by_id,
            'submitted_by_name': person_label(period.submitted_by),
            'submitted_at': period.submitted_at.isoformat() if period.submitted_at else '',
            'finance_confirmed_by': period.finance_confirmed_by_id,
            'finance_confirmed_by_name': person_label(period.finance_confirmed_by),
            'finance_confirmed_at': period.finance_confirmed_at.isoformat() if period.finance_confirmed_at else '',
            'finance_note': period.finance_note,
            'approved_by_name': person_label(period.approved_by),
            'approved_at': period.approved_at.isoformat() if period.approved_at else '',
            'approval_note': period.approval_note,
            'pay_date': str(period.pay_date) if period.pay_date else '',
            'rejected_by_name': person_label(period.rejected_by),
            'rejected_at': period.rejected_at.isoformat() if period.rejected_at else '',
            'reject_reason': period.reject_reason,
            'note': period.note,
        }
        if period
        else {
            'id': None,
            'month': month_str,
            'run_type': run_type,
            'run_type_label': RUN_TYPE_LABELS.get(run_type, run_type),
            'status': 'uncreated',
            'status_label': '尚未生成工资表' if run_type == HRPayrollPeriod.RunType.MONTHLY else '尚未生成奖金表',
            'submitted_by': None,
            'submitted_by_name': '',
            'submitted_at': '',
            'finance_confirmed_by': None,
            'finance_confirmed_by_name': '',
            'finance_confirmed_at': '',
            'finance_note': '',
            'approved_by_name': '',
            'approved_at': '',
            'approval_note': '',
            'pay_date': '',
            'rejected_by_name': '',
            'rejected_at': '',
            'reject_reason': '',
            'note': '',
        }
    )

    return {
        'month': month_str,
        'run_type': run_type,
        'run_type_label': RUN_TYPE_LABELS.get(run_type, run_type),
        'attendance_locked': att_locked,
        'attendance_status': att_period.status if att_period else 'unimported',
        'period': period_info,
        'totals': totals,
        'rows': rows,
        'permissions': {
            'can_generate': bool(
                is_hr
                and (att_locked or run_type == HRPayrollPeriod.RunType.BONUS)
                and status in {'uncreated', HRPayrollPeriod.Status.DRAFT}
            ),
            'can_edit_hr': bool(is_hr and status == HRPayrollPeriod.Status.DRAFT),
            'can_submit': bool(is_hr and status == HRPayrollPeriod.Status.DRAFT and len(items) > 0),
            'can_edit_finance': bool(is_fin and status == HRPayrollPeriod.Status.FINANCE_REVIEW),
            'can_finance_confirm': can_finance_confirm,
            'needs_self_confirm_reason': bool(
                can_finance_confirm and period and period.submitted_by_id == user.pk and is_admin
            ),
            'can_approve_pay': can_approve_pay,
            'needs_self_approve_reason': bool(
                can_approve_pay
                and period
                and (period.submitted_by_id == user.pk or period.finance_confirmed_by_id == user.pk)
                and is_admin
            ),
            'can_reject': bool(
                (status == HRPayrollPeriod.Status.FINANCE_REVIEW and is_fin)
                or (status in {HRPayrollPeriod.Status.PENDING_APPROVAL, HRPayrollPeriod.Status.PAID} and is_approver)
            ),
        },
    }


def export_payroll(user, params, file_format, *, mode='summary'):
    report = payroll_report(user, params)
    suffix = '-bonus' if report['run_type'] == HRPayrollPeriod.RunType.BONUS else ''
    if mode == 'bank':
        headers = ['发薪月份', '发薪类型', '员工姓名', '系统账号', '部门', '实发金额（元）', '发放日期', '备注']
        positive_rows = [r for r in report['rows'] if Decimal(r['net_pay']) > ZERO_2]
        selected = positive_rows or report['rows']
        rows = [
            [
                r['month'],
                r['run_type_label'],
                r['employee_name'],
                r['username'],
                r['department'],
                r['net_pay'],
                r['pay_date'] or report['period']['pay_date'],
                r['adjustment_note'],
            ]
            for r in selected
        ]
        return tabular.document(f'hr-bank-disburse-{report["month"]}{suffix}', headers, rows, file_format)
    if mode == 'pretax':
        headers = ['系统账号', '员工姓名', '税前应发工资', '个人社保', '个人公积金', '当月个税']
        rows = [
            [
                r['username'],
                r['employee_name'],
                r['gross_pay'],
                r['social_security_personal'],
                r['housing_fund_personal'],
                r['income_tax'],
            ]
            for r in report['rows']
        ]
        return tabular.document(f'hr-pretax-{report["month"]}{suffix}', headers, rows, file_format)

    headers = [
        '月份',
        '员工',
        '系统账号',
        '应出勤(天)',
        '实出勤(天)',
        '日薪基数',
        '基本工资',
        '岗位津贴',
        '固定补贴',
        '绩效工资',
        '加班费',
        '出差补贴',
        '其他补发',
        '考勤扣款',
        '税前应发',
        '个人社保',
        '个人公积金',
        '个人所得税',
        '其他扣款',
        '实发工资',
        '调整说明',
    ]
    rows = [
        [
            r['month'],
            r['employee_name'],
            r['username'],
            r['scheduled_days'],
            r['actual_days'],
            r['daily_wage'],
            r['base_salary'],
            r['position_allowance'],
            r['fixed_allowance'],
            r['performance_pay'],
            r['overtime_pay'],
            r['travel_allowance'],
            r['other_addition'],
            r['attendance_deduction'],
            r['gross_pay'],
            r['social_security_personal'],
            r['housing_fund_personal'],
            r['income_tax'],
            r['other_deduction'],
            r['net_pay'],
            r['adjustment_note'],
        ]
        for r in report['rows']
    ]
    return tabular.document(f'hr-payroll-{report["month"]}{suffix}', headers, rows, file_format)


def my_overview(user, params):
    """全员自助查询本人假期额度（年假+调休）、本人企微考勤明细与本人已发放工资条。"""
    require_role(user, ALL_ROLES)
    year = hr_quota._parse_year(params.get('year'))
    quota_data = hr_quota.quota_overview(user, {'mine': 'true', 'year': str(year)})
    my_quota = quota_data['rows'][0] if quota_data['rows'] else None

    att_records = (
        HRAttendanceRecord.objects.filter(employee=user, period__is_deleted=False)
        .select_related('period', 'employee', 'resolved_by')
        .order_by('-period__month', '-id')[:12]
    )
    payslips = (
        HRPayrollItem.objects.filter(
            employee=user, period__status=HRPayrollPeriod.Status.PAID, period__is_deleted=False
        )
        .select_related('period', 'employee')
        .order_by('-period__month', '-id')[:24]
    )
    return {
        'year': year,
        'employee': {
            'id': user.pk,
            'username': user.username,
            'display_name': person_label(user),
            'role_labels': '、'.join(ROLE_LABELS.get(r, r) for r in sorted(roles(user))),
        },
        'quota': my_quota,
        'comp_adjustments': quota_data['adjustments'],
        'attendance_records': [hr_attendance._serialize_record(r) for r in att_records],
        'payslips': [_serialize_payroll_item(p) for p in payslips],
    }
