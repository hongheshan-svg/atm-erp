"""人事助手：每天查合同与试用期到期、考勤、卡住的工资表和假期余额。

合同和试用期到期直接用企业微信通知本人；续签、转正由人定，考勤、假期余额和工资表影响发薪，只提醒负责人。

标题、说明和拟好的文字里一律不写工资金额。
"""

from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.core.permissions import HR_ADMINS, has_role

from ...models import HRAttendancePeriod, HRAttendanceRecord, HRCompensationProfile, HRPayrollPeriod
from ..hr_quota import quota_overview
from .base import Agent, Suggestion

LIMIT = 20
NOTICE_DAYS = 30
ATTENDANCE_FROM_DAY = 3
STUCK_DAYS = 3


def _name(user):
    return user.display_name or user.username


def _lifecycle(today):
    """与工作台的到期提醒同一窗口，另外保留过期超过 30 天仍在职、档案没更新的劳动合同。"""
    soon = today + timedelta(days=NOTICE_DAYS)
    people = User.objects.filter(is_active=True).filter(
        Q(contract_end_date__lte=soon) | Q(probation_end_date__range=(today - timedelta(days=NOTICE_DAYS), soon))
    )
    found = []
    for person in people:
        for kind, label, day in (
            ('probation', '试用期', person.probation_end_date),
            ('contract', '劳动合同', person.contract_end_date),
        ):
            if not day or day > soon or (kind == 'probation' and day < today - timedelta(days=NOTICE_DAYS)):
                continue
            left = (day - today).days
            word = f'还有 {left} 天到期' if left > 0 else '今天到期' if left == 0 else f'已过期 {-left} 天'
            action = '转正评估' if kind == 'probation' else '续签或终止手续'
            found.append(
                (
                    left,
                    person.pk,
                    Suggestion(
                        kind=kind,
                        key=f'user:{person.pk}:{day}',
                        title=f'{_name(person)} 的{label}{word}',
                        reason=f'到期日 {day}，请办理{action}，办完后在账号资料里更新日期。',
                        facts=(('部门', person.department or '未填写'), ('到期日', str(day))),
                        link='/settings?section=users',
                        message=f'{_name(person)}，你好：你的{label}到期日是 {day}。请抽空和人事确认{action}的安排，谢谢！',
                        payload={'to': 'user', 'user': person.pk, 'subject': f'{label}到期提醒'},
                        urgent=left <= 7,
                    ),
                )
            )
    found.sort(key=lambda row: row[:2])
    return [
        *[row[2] for row in found if row[2].kind == 'contract'][:LIMIT],
        *[row[2] for row in found if row[2].kind == 'probation'][:LIMIT],
    ]


def _attendance(today):
    rows = []
    month = f'{today.replace(day=1) - timedelta(days=1):%Y-%m}'
    used = HRAttendancePeriod.objects.exists() or HRCompensationProfile.objects.exists()
    if (
        used
        and today.day >= ATTENDANCE_FROM_DAY
        and not HRAttendanceRecord.objects.filter(period__month=month, period__is_deleted=False).exists()
    ):
        rows.append(
            Suggestion(
                kind='attendance_missing',
                key=f'month:{month}',
                title=f'{month} 考勤还没导入',
                reason='没有考勤就算不出当月工资。请导出考勤表后在考勤页导入。',
                link='/hr?section=attendance',
                urgent=today.day >= 10,
            )
        )
    pending = HRAttendanceRecord.objects.filter(
        period__is_deleted=False,
        period__status=HRAttendancePeriod.Status.OPEN,
        review_status=HRAttendanceRecord.ReviewStatus.PENDING_REVIEW,
    )
    months = list(pending.values('period__month').annotate(total=Count('pk')).order_by('period__month')[:LIMIT])
    if not months:
        return rows
    names = {}
    for row in pending.select_related('employee', 'period').order_by('period__month', 'employee_id'):
        names.setdefault(row.period.month, []).append(_name(row.employee))
    for row in months:
        month = row['period__month']
        shown = '、'.join(names[month][:10]) + ('等' if row['total'] > 10 else '')
        rows.append(
            Suggestion(
                kind='attendance_pending',
                key=f'month:{month}',
                title=f'{month} 考勤有 {row["total"]} 人的异常没核销',
                reason='异常核销完才能锁定考勤、生成工资。',
                facts=(('待核销人员', shown),),
                link='/hr?section=attendance',
                urgent=month < f'{today.replace(day=1) - timedelta(days=1):%Y-%m}',
            )
        )
    return rows


def _payroll(today):
    steps = {
        'draft': ('人事核算草稿', '核对后提交财务复核'),
        'finance_review': ('等财务复核', '请提醒财务复核'),
        'pending_approval': ('等批准发放', '请提醒有批准权限的负责人处理'),
    }
    rows = []
    periods = (
        HRPayrollPeriod.objects.exclude(status=HRPayrollPeriod.Status.PAID)
        .annotate(people=Count('items', filter=Q(items__is_deleted=False)))
        .order_by('month', 'pk')
    )
    for period in periods:
        since = {
            'draft': period.rejected_at or period.created_at,
            'finance_review': period.submitted_at,
            'pending_approval': period.finance_confirmed_at,
        }[period.status] or period.updated_at
        days = (today - timezone.localtime(since).date()).days
        if days < STUCK_DAYS:
            continue
        label, action = steps[period.status]
        facts = [('工资表', f'{period.month} {period.get_run_type_display()}'), ('人数', f'{period.people} 人')]
        if period.status == 'draft' and period.reject_reason:
            facts.append(('退回原因', period.reject_reason))
        rows.append(
            Suggestion(
                kind='payroll_stuck',
                key=f'payroll:{period.pk}:{period.status}',
                title=f'{period.month} {period.get_run_type_display()}停在“{label}”',
                reason=f'这一步已经停了 {days} 天，{action}。',
                facts=tuple(facts),
                link='/hr?section=payroll',
                urgent=days >= 7,
            )
        )
    return rows[:LIMIT]


def _leave(user, today):
    found = []
    for row in quota_overview(user, {'year': str(today.year)})['rows']:
        problems, facts = [], []
        if row['annual_overdrawn']:
            problems.append('年假超休' if row['quota_configured'] else '已休年假但没设置额度')
            facts.append(('年假剩余（天）', row['annual_remaining_days']))
            facts.append(('年假已休（天）', row['annual_used_days']))
        if row['comp_overdrawn']:
            problems.append('调休超用')
            facts.append(('调休剩余（小时）', row['comp_available_hours']))
        if problems:
            found.append(
                Suggestion(
                    kind='leave_balance',
                    key=f'user:{row["employee"]}:{today.year}',
                    title=f'{row["employee_name"]} {"、".join(problems)}',
                    reason='余额为负，请核对考勤记录和额度，确认是录错还是确实超休。',
                    facts=tuple(facts),
                    link='/hr?section=quotas',
                )
            )
    return found[:LIMIT]


def collect(user, today, desk=None):
    if not has_role(user, HR_ADMINS):
        return []
    return [*_lifecycle(today), *_attendance(today), *_payroll(today), *_leave(user, today)]


AGENT = Agent(
    name='hr',
    label='人事助手',
    about='直接办：合同、试用期快到期时用企业微信通知本人。留给人：续签和转正、考勤、假期余额、工资表。',
    roles=('hr_admin',),
    kinds={
        'contract': '合同到期',
        'probation': '试用期到期',
        'attendance_missing': '考勤未导入',
        'attendance_pending': '考勤异常未核销',
        'payroll_stuck': '工资表停滞',
        'leave_balance': '假期余额异常',
    },
    collect=collect,
    send={'contract': None, 'probation': None},
)
