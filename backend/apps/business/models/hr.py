"""人事：请假出差申请、假期额度、考勤与薪资。"""

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Q

from apps.core.models import BaseModel
from apps.core.workflow import StatusFlow


class HRRequest(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '申请'
    STATUS_FLOW = {
        'draft': {'cancelled', 'pending'},
        'pending': {'approved', 'cancelled', 'draft', 'rejected'},
        'approved': {'cancelled', 'draft'},
        'rejected': {'cancelled', 'draft', 'pending'},
        'cancelled': set(),
    }

    class Category(models.TextChoices):
        LEAVE = 'leave', '请假'
        BUSINESS_TRIP = 'business_trip', '出差'
        OUTING = 'outing', '外出'
        OVERTIME = 'overtime', '加班'

    class LeaveType(models.TextChoices):
        ANNUAL = 'annual', '年假'
        PERSONAL = 'personal', '事假'
        SICK = 'sick', '病假'
        COMP = 'comp', '调休'
        MARRIAGE = 'marriage', '婚假'
        MATERNITY = 'maternity', '产假/陪产假'
        BEREAVEMENT = 'bereavement', '丧假'
        OTHER = 'other', '其他假期'

    class Status(models.TextChoices):
        DRAFT = 'draft', '草稿'
        PENDING = 'pending', '待审批'
        APPROVED = 'approved', '已批准'
        REJECTED = 'rejected', '已驳回'
        CANCELLED = 'cancelled', '已取消'

    class Half(models.TextChoices):
        AM = 'am', '上午'
        PM = 'pm', '下午'

    class Transport(models.TextChoices):
        TRAIN = 'train', '高铁/火车'
        FLIGHT = 'flight', '飞机'
        CAR = 'car', '自驾/公车'
        OTHER = 'other', '其他'

    code = models.CharField(max_length=30, unique=True)
    category = models.CharField(max_length=20, choices=Category.choices)
    leave_type = models.CharField(max_length=20, choices=LeaveType.choices, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_requests')
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='hr_approvals'
    )
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='hr_requests')
    start_date = models.DateField()
    start_half = models.CharField(max_length=2, choices=Half.choices, default=Half.AM)
    end_date = models.DateField()
    end_half = models.CharField(max_length=2, choices=Half.choices, default=Half.PM)
    duration_days = models.DecimalField(max_digits=6, decimal_places=1, default=0)
    duration_hours = models.DecimalField(max_digits=6, decimal_places=1, default=0)
    destination = models.CharField(max_length=150, blank=True)
    transport = models.CharField(max_length=20, choices=Transport.choices, blank=True)
    estimated_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    reason = models.CharField(max_length=500)
    handover_note = models.CharField(max_length=300, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=500, blank=True)
    returned_early = models.BooleanField(default=False)
    actual_end_date = models.DateField(null=True, blank=True)
    actual_end_half = models.CharField(max_length=2, choices=Half.choices, blank=True)
    actual_days = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True)
    actual_hours = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True)
    return_note = models.CharField(max_length=500, blank=True)
    returned_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    returned_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=500, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_request'
        indexes = [
            models.Index(fields=['applicant', 'status', 'start_date'], name='lean_hr_applicant_status'),
            models.Index(fields=['approver', 'status'], name='lean_hr_approver_status'),
            models.Index(fields=['start_date', 'end_date'], name='lean_hr_date_range'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gt=F('start_date'))
                | (Q(end_date=F('start_date')) & (Q(start_half='am') | Q(end_half='pm'))),
                name='lean_hr_date_order',
            ),
            models.CheckConstraint(
                condition=Q(duration_days__gt=0) | Q(duration_hours__gt=0),
                name='lean_hr_positive_duration',
            ),
            models.CheckConstraint(
                condition=Q(estimated_cost__isnull=True) | Q(estimated_cost__gte=0),
                name='lean_hr_nonneg_cost',
            ),
        ]


class HRLeaveQuota(BaseModel):
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_leave_quotas')
    year = models.PositiveSmallIntegerField()
    annual_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('5.0'))
    carryover_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    note = models.CharField(max_length=300, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_leave_quota'
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'year'],
                condition=Q(is_deleted=False),
                name='lean_hr_quota_emp_year',
            ),
            models.CheckConstraint(
                condition=Q(year__gte=2000, year__lte=2100, annual_days__gte=0, carryover_days__gte=0),
                name='lean_hr_quota_nonneg',
            ),
        ]


class HRCompOffAdjustment(BaseModel):
    class Kind(models.TextChoices):
        OPENING = 'opening', '期初结余'
        MANUAL_ADD = 'manual_add', '手工增调'
        MANUAL_DEDUCT = 'manual_deduct', '手工扣减'

    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_comp_off_adjustments')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    hours = models.DecimalField(max_digits=7, decimal_places=1)
    effective_date = models.DateField()
    reason = models.CharField(max_length=500)

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_comp_off_adjustment'
        indexes = [models.Index(fields=['employee', 'effective_date'], name='lean_hr_compoff_emp_date')]
        constraints = [
            models.CheckConstraint(condition=~Q(hours=0), name='lean_hr_compoff_nonzero'),
        ]


class HRAttendancePeriod(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '考勤期'
    STATUS_FLOW = {
        'open': {'locked'},
        'locked': {'open'},
    }

    class Status(models.TextChoices):
        OPEN = 'open', '核对中'
        LOCKED = 'locked', '已锁定'

    month = models.CharField(max_length=7, unique=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    source_format = models.CharField(max_length=30, blank=True, default='')
    source_filename = models.CharField(max_length=250, blank=True, default='')
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    imported_at = models.DateTimeField(null=True, blank=True)
    locked_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    locked_at = models.DateTimeField(null=True, blank=True)
    lock_note = models.CharField(max_length=500, blank=True, default='')
    unlocked_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    unlocked_at = models.DateTimeField(null=True, blank=True)
    unlock_reason = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_attendance_period'
        indexes = [models.Index(fields=['month', 'status'], name='lean_hr_att_period_month')]


class HRAttendanceRecord(BaseModel):
    class ReviewStatus(models.TextChoices):
        MATCHED = 'matched', '核对无异常'
        PENDING_REVIEW = 'pending_review', '待人事核销'
        RESOLVED = 'resolved', '已核销确认'

    period = models.ForeignKey(HRAttendancePeriod, models.PROTECT, related_name='records')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_attendance_records')
    source_name = models.CharField(max_length=120, blank=True, default='')
    source_account = models.CharField(max_length=120, blank=True, default='')
    department = models.CharField(max_length=120, blank=True, default='')
    scheduled_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    actual_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    late_count = models.PositiveIntegerField(default=0)
    late_minutes = models.PositiveIntegerField(default=0)
    early_leave_count = models.PositiveIntegerField(default=0)
    early_leave_minutes = models.PositiveIntegerField(default=0)
    missing_card_count = models.PositiveIntegerField(default=0)
    absent_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    annual_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    personal_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    sick_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    comp_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    other_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    business_trip_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    outing_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    overtime_workday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_weekend_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_holiday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_comp_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    raw_remark = models.CharField(max_length=500, blank=True, default='')
    review_status = models.CharField(max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.MATCHED)
    effective_absent_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    effective_missing_cards = models.PositiveIntegerField(default=0)
    effective_late_count = models.PositiveIntegerField(default=0)
    effective_early_leave_count = models.PositiveIntegerField(default=0)
    auto_findings = models.JSONField(default=list, blank=True)
    resolution_note = models.CharField(max_length=500, blank=True, default='')
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_attendance_record'
        indexes = [models.Index(fields=['period', 'review_status'], name='lean_hr_att_rec_status')]
        constraints = [
            models.UniqueConstraint(
                fields=['period', 'employee'],
                condition=Q(is_deleted=False),
                name='lean_hr_att_rec_uniq_emp',
            ),
            models.CheckConstraint(
                condition=(
                    Q(scheduled_days__gte=0)
                    & Q(actual_days__gte=0)
                    & Q(absent_days__gte=0)
                    & Q(annual_leave_days__gte=0)
                    & Q(personal_leave_days__gte=0)
                    & Q(sick_leave_days__gte=0)
                    & Q(comp_leave_days__gte=0)
                    & Q(other_leave_days__gte=0)
                    & Q(business_trip_days__gte=0)
                    & Q(outing_days__gte=0)
                    & Q(overtime_workday_hours__gte=0)
                    & Q(overtime_weekend_hours__gte=0)
                    & Q(overtime_holiday_hours__gte=0)
                    & Q(overtime_comp_hours__gte=0)
                    & Q(effective_absent_days__gte=0)
                ),
                name='lean_hr_att_rec_nonneg',
            ),
        ]


class HRCompensationProfile(BaseModel):
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_compensation_profiles')
    base_salary = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    position_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    fixed_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    performance_base = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_base = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    travel_allowance_per_day = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    sick_leave_deduction_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('40.00'))
    late_deduction_per_time = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    early_leave_deduction_per_time = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    missing_card_deduction_per_time = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    social_security_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    social_security_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_fixed_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    effective_date = models.DateField()
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_compensation_profile'
        constraints = [
            models.UniqueConstraint(
                fields=['employee'],
                condition=Q(is_deleted=False),
                name='lean_hr_comp_prof_emp',
            ),
            models.CheckConstraint(
                condition=(
                    Q(base_salary__gte=0)
                    & Q(position_allowance__gte=0)
                    & Q(fixed_allowance__gte=0)
                    & Q(performance_base__gte=0)
                    & (Q(overtime_base__isnull=True) | Q(overtime_base__gte=0))
                    & Q(travel_allowance_per_day__gte=0)
                    & Q(sick_leave_deduction_rate__gte=0, sick_leave_deduction_rate__lte=100)
                    & Q(late_deduction_per_time__gte=0)
                    & Q(early_leave_deduction_per_time__gte=0)
                    & Q(missing_card_deduction_per_time__gte=0)
                    & Q(social_security_personal__gte=0)
                    & Q(housing_fund_personal__gte=0)
                    & Q(social_security_company__gte=0)
                    & Q(housing_fund_company__gte=0)
                    & Q(other_fixed_deduction__gte=0)
                ),
                name='lean_hr_comp_prof_nonneg',
            ),
        ]


class HRPayrollPeriod(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '工资表'
    STATUS_FLOW = {
        'draft': {'finance_review'},
        'finance_review': {'draft', 'pending_approval'},
        'pending_approval': {'draft', 'paid'},
        # 发放后发现算错，总经理或管理员撤回更正。
        'paid': {'draft'},
    }

    class RunType(models.TextChoices):
        MONTHLY = 'monthly', '月度薪资'
        BONUS = 'bonus', '年终奖 / 专项奖金'

    class Status(models.TextChoices):
        DRAFT = 'draft', '人事核算草稿'
        FINANCE_REVIEW = 'finance_review', '待财务复核'
        PENDING_APPROVAL = 'pending_approval', '待批准发放'
        PAID = 'paid', '已批准发放'

    month = models.CharField(max_length=7)
    run_type = models.CharField(max_length=20, choices=RunType.choices, default=RunType.MONTHLY)
    attendance_period = models.ForeignKey(
        HRAttendancePeriod, models.PROTECT, null=True, blank=True, related_name='payroll_periods'
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    submitted_at = models.DateTimeField(null=True, blank=True)
    finance_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+'
    )
    finance_confirmed_at = models.DateTimeField(null=True, blank=True)
    finance_note = models.CharField(max_length=500, blank=True, default='')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    approval_note = models.CharField(max_length=500, blank=True, default='')
    pay_date = models.DateField(null=True, blank=True)
    rejected_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    rejected_at = models.DateTimeField(null=True, blank=True)
    reject_reason = models.CharField(max_length=500, blank=True, default='')
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_payroll_period'
        indexes = [models.Index(fields=['month', 'status'], name='lean_hr_pay_period_month')]
        constraints = [
            models.UniqueConstraint(
                fields=['month', 'run_type'],
                condition=Q(is_deleted=False),
                name='lean_hr_payroll_month_type',
            )
        ]


class HRPayrollItem(BaseModel):
    period = models.ForeignKey(HRPayrollPeriod, models.PROTECT, related_name='items')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_payroll_items')
    attendance_record = models.ForeignKey(
        HRAttendanceRecord, models.PROTECT, null=True, blank=True, related_name='payroll_items'
    )
    scheduled_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    actual_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    daily_wage = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_hourly_wage = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    annual_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    personal_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    sick_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    comp_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    other_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    business_trip_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    outing_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    effective_absent_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    effective_late_count = models.PositiveIntegerField(default=0)
    effective_early_leave_count = models.PositiveIntegerField(default=0)
    effective_missing_cards = models.PositiveIntegerField(default=0)
    overtime_workday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_weekend_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_holiday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_comp_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    base_salary = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    position_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    fixed_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    performance_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    travel_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_addition = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    personal_leave_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    sick_leave_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    absent_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    violation_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    attendance_adjustment = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    attendance_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    gross_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    social_security_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    social_security_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    income_tax = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    net_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    employer_cost = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    adjustment_note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_payroll_item'
        constraints = [
            models.UniqueConstraint(
                fields=['period', 'employee'],
                condition=Q(is_deleted=False),
                name='lean_hr_pay_item_uniq_emp',
            ),
            models.CheckConstraint(
                condition=(
                    Q(base_salary__gte=0)
                    & Q(position_allowance__gte=0)
                    & Q(fixed_allowance__gte=0)
                    & Q(performance_pay__gte=0)
                    & Q(overtime_pay__gte=0)
                    & Q(travel_allowance__gte=0)
                    & Q(other_addition__gte=0)
                    & Q(attendance_deduction__gte=0)
                    & Q(gross_pay__gte=0)
                    & Q(social_security_personal__gte=0)
                    & Q(housing_fund_personal__gte=0)
                    & Q(social_security_company__gte=0)
                    & Q(housing_fund_company__gte=0)
                    & Q(income_tax__gte=0)
                    & Q(other_deduction__gte=0)
                    & Q(net_pay__gte=0)
                    & Q(employer_cost__gte=0)
                ),
                name='lean_hr_pay_item_nonneg',
            ),
        ]
