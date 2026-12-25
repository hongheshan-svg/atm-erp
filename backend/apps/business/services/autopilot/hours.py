"""工时：按在办任务生成草稿；导入当月考勤后，合计不超过考勤的自动确认。

考勤只有整月合计，对不出某一天，所以按“当月工时合计不超过考勤工时”判断。
"""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import APIException

from apps.core.periods import mutation_lock
from apps.core.permissions import MANAGERS

from ...models import HRAttendanceRecord, HRRequest, Task, TimeDraft, TimeEntry
from ...task_milestones import AUTOMATIC
from .. import time_drafts
from ..common import ZERO, audit, save
from ..execution import OPEN_PROJECT, participant
from ..task_supervision import can_confirm_task
from .base import Option, Rule, child_key, note, options_of, reason_of, sweep

DAY_HOURS = Decimal('8')


def _last_workday(today):
    day = today - timedelta(days=1)
    while day.weekday() > 4:
        day -= timedelta(days=1)
    return day


def _generate(setting):
    """上一个工作日只有一项在办任务、没有请假出差、也没填工时的人，生成 8 小时草稿。"""
    day = _last_workday(timezone.localdate())
    if day < timezone.localdate(setting.since):
        return
    away = HRRequest.objects.filter(status='approved', start_date__lte=day).exclude(category='overtime')
    away = away.filter(Q(actual_end_date__gte=day) | Q(actual_end_date__isnull=True, end_date__gte=day))
    people = (
        get_user_model()
        .objects.filter(is_active=True)
        .exclude(pk__in=away.values('applicant'))
        .exclude(pk__in=TimeEntry.objects.filter(date=day).values('user'))
        # 填过、被退回或删掉的都不再生成。
        .exclude(pk__in=TimeDraft.all_objects.filter(date=day).values('user'))
    )
    for person in people:
        tasks = list(
            Task.objects.filter(
                Q(assignee=person) | Q(co_assignees=person),
                status='open',
                started_date__lte=day,
                project__status__in=OPEN_PROJECT,
            )
            .exclude(milestone__in=AUTOMATIC)
            .select_related('project')
            .distinct()[:2]
        )
        if len(tasks) != 1 or not can_confirm_task(setting.actor, tasks[0]):
            continue
        try:
            participant(tasks[0].project, person, 'user')
            with transaction.atomic():
                mutation_lock()
                draft = save(
                    TimeDraft(
                        task=tasks[0],
                        user=person,
                        date=day,
                        hours=DAY_HOURS,
                        reason='系统按在办任务生成，按一天 8 小时计；不对请主管驳回后重填',
                    ),
                    setting.actor,
                )
                audit(setting.actor, 'time_draft.generate', draft, task=tasks[0].pk, date=day.isoformat())
        except APIException:
            continue


def _confirm(setting):
    this_month = timezone.localdate().replace(day=1)
    drafts = (
        TimeDraft.objects.filter(status='pending', date__lt=this_month, created_at__gte=setting.since)
        .exclude(user=setting.actor)
        .select_related('task__project', 'user')
        .prefetch_related('task__project__members')
        .order_by('pk')
    )
    groups = {}
    for draft in drafts:
        groups.setdefault((draft.user, f'{draft.date:%Y-%m}'), []).append(draft)
    keys = []
    for (person, month), rows in groups.items():
        record = HRAttendanceRecord.objects.filter(period__month=month, employee=person).first()
        rows = [draft for draft in rows if can_confirm_task(setting.actor, draft.task)]
        if record is None or not rows:
            continue
        key, link = f'time:{person.pk}:{month}', '/workbench'
        keys.append(key)
        title = f'{person.display_name or person.username} {month} 工时'
        first = date.fromisoformat(f'{month}-01')
        following = (first + timedelta(days=32)).replace(day=1)
        during = {'user': person, 'date__gte': first, 'date__lt': following}
        booked = TimeEntry.objects.filter(**during).aggregate(total=Sum('hours'))['total'] or ZERO
        pending = TimeDraft.objects.filter(status='pending', **during).aggregate(total=Sum('hours'))['total'] or ZERO
        overtime = sum(getattr(record, f'overtime_{kind}_hours') for kind in ('workday', 'weekend', 'holiday', 'comp'))
        present = record.actual_days * DAY_HOURS + overtime
        why = ''
        if record.review_status == 'pending_review':
            why = '考勤还没有核对完'
        elif booked + pending > present:
            why = f'工时合计 {booked + pending} 小时，超过考勤 {present} 小时'
        if not why:
            try:
                for start in range(0, len(rows), 100):
                    ids = [draft.pk for draft in rows[start : start + 100]]
                    time_drafts.confirm_batch(
                        setting.actor,
                        child_key('time', *ids),
                        {'ids': ids, 'action': 'confirm', 'note': '自动确认：当月工时合计不超过考勤'},
                    )
            except Exception as exc:
                why = reason_of(exc).rstrip('。')
        total = sum((draft.hours for draft in rows), ZERO)
        note(
            setting,
            key,
            title,
            f'没有自动确认：{why}。' if why else f'已自动确认 {len(rows)} 条，共 {total} 小时；考勤 {present} 小时。',
            done=not why,
            link=link,
        )
    sweep(setting, keys)


def run(setting):
    if options_of(setting, RULE)['generate']:
        _generate(setting)
    _confirm(setting)


RULE = Rule(
    name='time',
    label='工时自动确认',
    brief='每月工时没超过考勤的，自动确认入账',
    about='导入上月考勤后，每人当月工时合计不超过考勤工时的，草稿自动确认入账，并计入项目成本；超过的留给主管。考勤只有整月合计，对不出具体哪一天。',
    actor_label='以谁的名义确认',
    roles=frozenset(MANAGERS),
    run=run,
    options={
        'generate': Option(
            '同时生成草稿：上一个工作日只有一项在办任务、没请假出差、也没填工时的人，按 8 小时生成', 'bool', False
        )
    },
)
