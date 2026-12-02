"""员工自助工时草稿填报、主管批量确认入账与企微考勤工时核对视图。"""

from decimal import Decimal

from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    FINANCE,
    HR_ADMINS,
    MANAGERS,
    OPERATION_ROLES,
    has_role,
    projects_for,
    require_project,
    require_role,
)

from ..models import HRAttendancePeriod, HRAttendanceRecord, Project, Task, TimeDraft, TimeEntry
from ..task_milestones import AUTOMATIC
from .common import ZERO, audit, event_date, fields, identity, lookup, number, rounded, save, state, text
from .execution import OPEN_PROJECT, participant
from .hr_attendance import parse_month
from .task_supervision import can_confirm_task

COMPARE_READERS = MANAGERS | HR_ADMINS | FINANCE


def _serialize_draft(draft, user):
    return {
        'id': draft.pk,
        'task': draft.task_id,
        'task_title': draft.task.title,
        'project': draft.task.project_id,
        'project_code': draft.task.project.code,
        'project_name': draft.task.project.name,
        'user': draft.user_id,
        'user_name': draft.user.display_name or draft.user.username,
        'date': draft.date.isoformat(),
        'hours': str(draft.hours),
        'reason': draft.reason,
        'status': draft.status,
        'status_label': draft.get_status_display(),
        'review_note': draft.review_note,
        'reviewed_by_name': (draft.reviewed_by.display_name or draft.reviewed_by.username) if draft.reviewed_by else '',
        'reviewed_at': draft.reviewed_at,
        'time_entry': draft.time_entry_id,
        'can_confirm': draft.status == 'pending' and can_confirm_task(user, draft.task),
        'created_at': draft.created_at,
    }


def list_drafts(user, params):
    require_role(user, OPERATION_ROLES)
    visible_projects = projects_for(user, Project.objects.all())
    qs = (
        TimeDraft.objects.filter(task__project__in=visible_projects)
        .select_related('task__project', 'user', 'reviewed_by')
        .prefetch_related('task__project__members')
        .order_by('-id')
    )
    status = str(params.get('status') or '').strip()
    if status:
        if status not in TimeDraft.Status.values:
            raise ValidationError({'status': '请选择有效的草稿状态。'})
        qs = qs.filter(status=status)
    mine = str(params.get('mine') or '').lower()
    if mine in {'true', '1'}:
        qs = qs.filter(user=user)
    rows = []
    for draft in qs[:200]:
        if draft.user_id == user.pk or can_confirm_task(user, draft.task):
            rows.append(_serialize_draft(draft, user))
    return {'count': len(rows), 'results': rows}


def submit_draft(actor, key, data):
    """项目参与成员自助填报待确认工时草稿（不直接入成本账，须经专业主管或项目经理确认）。"""
    fields(data, {'task', 'date', 'hours', 'reason'})
    task_ref = lookup(Task, data.get('task'), 'task')

    def authorize(user):
        require_role(user, OPERATION_ROLES)
        task = get_object_or_404(Task.objects.select_related('project'), pk=task_ref.pk)
        require_project(user, task.project, OPERATION_ROLES)

    def execute(user):
        task = get_object_or_404(Task.objects.select_for_update(of=('self',)).select_related('project'), pk=task_ref.pk)
        project = task.project
        allowed_states = OPEN_PROJECT | ({'closed'} if task.kind == 'service' else set())
        state(project, allowed_states)
        state(task, {'open', 'done'})
        if task.milestone in AUTOMATIC:
            raise Conflict('此节点是业务汇总，请在具体执行任务填报工时。')
        participant(project, user, 'user')
        work_date = event_date(data)
        if project.contract_date and work_date < project.contract_date:
            raise ValidationError({'date': '工时日期不能早于项目签约日期。'})
        hours = number(data.get('hours'), 'hours', positive=True)
        if hours > 24:
            raise ValidationError({'hours': '单条工时不能超过 24 小时。'})
        draft = save(
            TimeDraft(
                task=task,
                user=user,
                date=work_date,
                hours=hours,
                reason=text(data, 'reason', default='') or '自助填报工时',
            ),
            user,
        )
        return audit(user, 'time_draft.submit', draft, task=task.pk, hours=str(hours), date=work_date.isoformat())

    return perform(
        actor=actor,
        key=key,
        operation='time_draft.submit',
        payload=data,
        authorize=authorize,
        execute=execute,
    )


def confirm_batch(actor, key, data):
    """专业主管或项目经理批量确认或驳回员工工时草稿；确认时原子生成正式不可变 TimeEntry。"""
    fields(data, {'ids', 'action', 'note'})
    raw_ids = data.get('ids')
    if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100:
        raise ValidationError({'ids': '请选择 1 至 100 条工时草稿。'})
    ids = sorted({identity(v, 'ids') for v in raw_ids})
    decision = str(data.get('action') or 'confirm')
    if decision not in {'confirm', 'reject'}:
        raise ValidationError({'action': '请选择 confirm（确认入账）或 reject（驳回）。'})
    note = text(data, 'note', default='', maximum=300)

    def authorize(user):
        require_role(user, OPERATION_ROLES)

    def execute(user):
        drafts = list(
            TimeDraft.objects.select_for_update(of=('self',))
            .filter(pk__in=ids)
            .select_related('task__project', 'user')
            .prefetch_related('task__project__members')
            .order_by('pk')
        )
        if len(drafts) != len(ids):
            raise Conflict('部分工时草稿不存在或已删除，请刷新后重试。')
        for draft in drafts:
            if draft.status != 'pending':
                raise Conflict(f'草稿 #{draft.pk} 已处理（{draft.get_status_display()}），请刷新列表。')
            if not can_confirm_task(user, draft.task):
                raise PermissionDenied(f'无权确认任务「{draft.task.title}」的工时草稿。')
            allowed_states = OPEN_PROJECT | ({'closed'} if draft.task.kind == 'service' else set())
            state(draft.task.project, allowed_states)
            state(draft.task, {'open', 'done'})

        if decision == 'reject':
            now = timezone.now()
            for draft in drafts:
                draft.status = TimeDraft.Status.REJECTED
                draft.reviewed_by = user
                draft.reviewed_at = now
                draft.review_note = note or '驳回重填'
                save(draft, user)
                audit(user, 'time_draft.reject', draft, note=draft.review_note)
            return {'action': 'reject', 'count': len(drafts), 'ids': ids}

        # 锁定涉及人员，防止同一人同一天并发确认突破 24 小时上限
        person_ids = sorted({draft.user_id for draft in drafts})
        people = {
            p.pk: p
            for p in User.objects.select_for_update(no_key=True)
            .filter(pk__in=person_ids, is_active=True)
            .order_by('pk')
        }
        now = timezone.now()
        created_entries = []
        for draft in drafts:
            person = people.get(draft.user_id)
            if person is None:
                raise Conflict(f'员工 #{draft.user_id} 已停用，无法确认工时。')
            recorded = (
                TimeEntry.objects.filter(user=person, date=draft.date).aggregate(total=Sum('hours'))['total'] or ZERO
            )
            if recorded + draft.hours > 24:
                raise Conflict(
                    f'{person.display_name or person.username} 在 {draft.date} 净工时超过 24 小时，整批未入账。'
                )
            entry = save(
                TimeEntry(
                    task=draft.task,
                    user=person,
                    date=draft.date,
                    hours=draft.hours,
                    hourly_cost=person.hourly_cost,
                    cost=rounded(draft.hours * person.hourly_cost),
                    reason=draft.reason or '自助工时确认入账',
                ),
                user,
            )
            draft.status = TimeDraft.Status.CONFIRMED
            draft.reviewed_by = user
            draft.reviewed_at = now
            draft.review_note = note
            draft.time_entry = entry
            save(draft, user)
            audit(user, 'time_draft.confirm', draft, time_entry=entry.pk, hours=str(draft.hours))
            created_entries.append(entry.pk)
        return {'action': 'confirm', 'count': len(created_entries), 'entries': created_entries}

    return perform(
        actor=actor,
        key=key,
        operation=f'time_draft.{decision}_batch',
        payload={'ids': ids, 'action': decision, 'note': note},
        authorize=authorize,
        execute=execute,
    )


def attendance_compare(user, params):
    """企业微信月度考勤出勤/加班总工时 vs 项目已确认工时核对视图（只读）。"""
    require_role(user, COMPARE_READERS)
    month, _, _ = parse_month(params.get('month') or timezone.localdate().strftime('%Y-%m'))
    year, mon = int(month[:4]), int(month[5:7])
    period = HRAttendancePeriod.objects.filter(month=month).first()
    att_map = {}
    if period:
        for rec in HRAttendanceRecord.objects.filter(period=period).select_related('employee'):
            ot = (
                rec.overtime_workday_hours
                + rec.overtime_weekend_hours
                + rec.overtime_holiday_hours
                + rec.overtime_comp_hours
            )
            att_map[rec.employee_id] = {
                'actual_days': rec.actual_days,
                'overtime_hours': ot,
                'attendance_hours': (rec.actual_days * Decimal('8')) + ot,
            }

    visible_projects = (
        projects_for(user, Project.objects.all()) if has_role(user, OPERATION_ROLES) else Project.objects.all()
    )
    proj_hours = {
        row['user_id']: row['total'] or ZERO
        for row in TimeEntry.objects.filter(task__project__in=visible_projects, date__year=year, date__month=mon)
        .values('user_id')
        .annotate(total=Sum('hours'))
    }

    user_ids = sorted(set(att_map) | set(proj_hours))
    users = User.objects.filter(Q(pk__in=user_ids) | Q(is_active=True)).order_by('display_name', 'username')
    rows = []
    for emp in users:
        att = att_map.get(emp.pk)
        p_hrs = proj_hours.get(emp.pk, ZERO)
        a_hrs = att['attendance_hours'] if att else ZERO
        if a_hrs == ZERO and p_hrs == ZERO:
            continue
        ratio = round(float(p_hrs / a_hrs * 100), 1) if a_hrs > ZERO else None
        rows.append(
            {
                'employee': emp.pk,
                'employee_name': emp.display_name or emp.username,
                'department': emp.department or '',
                'actual_days': str(att['actual_days']) if att else '0.0',
                'overtime_hours': str(att['overtime_hours']) if att else '0.0',
                'attendance_hours': f'{a_hrs:.1f}',
                'project_hours': f'{p_hrs:.1f}',
                'unallocated_hours': f'{max(ZERO, a_hrs - p_hrs):.1f}',
                'coverage_pct': ratio,
            }
        )
    return {
        'month': month,
        'attendance_imported': period is not None,
        'count': len(rows),
        'results': rows,
    }
