"""轻量只读项目排期甘特图与工程师任务负荷视图（完全复用项目与任务事实，不另建排程表）。"""

from datetime import timedelta

from django.db.models import Count, Sum
from django.utils import timezone

from apps.accounts.models import User
from apps.core.permissions import OPERATION_ROLES, projects_for, require_role

from ..models import Project, Task, TimeEntry
from .common import ZERO

PHASE_ORDER = (
    ('design', '设计'),
    ('purchase', '采购'),
    ('assembly', '装配'),
    ('test', '调试'),
    ('shipping', '发货'),
    ('site', '安装与终验收'),
)


def timeline(user, params):
    require_role(user, OPERATION_ROLES)
    today = timezone.localdate()
    status_filter = str(params.get('status') or '').strip()
    qs = projects_for(user, Project.objects.filter(is_stock_pool=False)).select_related('customer', 'manager', 'sale')
    if status_filter:
        qs = qs.filter(status=status_filter)
    else:
        qs = qs.filter(status__in=['active', 'delivering', 'warranty'])
    projects = list(qs.order_by('due_date', '-id')[:40])
    project_ids = [p.pk for p in projects]

    tasks = list(
        Task.objects.filter(project_id__in=project_ids)
        .exclude(status='cancelled')
        .select_related('assignee')
        .prefetch_related('co_assignees')
    )
    by_project = {}
    for task in tasks:
        by_project.setdefault(task.project_id, []).append(task)

    all_dates = [today]
    project_rows = []
    for p in projects:
        p_tasks = by_project.get(p.pk, [])
        start = p.kickoff_date or min(
            [timezone.localdate(p.created_at)] + [t.started_date for t in p_tasks if t.started_date]
        )
        due = p.due_date
        if not due:
            task_dues = [t.due_date for t in p_tasks if t.due_date]
            due = max(task_dues) if task_dues else start + timedelta(days=30)
        if due < start:
            due = start
        all_dates.extend([start, due])
        total = len(p_tasks)
        done = sum(1 for t in p_tasks if t.status == 'done')
        overdue = sum(1 for t in p_tasks if t.status == 'open' and t.due_date and t.due_date < today)
        phases = []
        for phase_key, phase_label in PHASE_ORDER:
            kinds = {'site', 'install', 'acceptance'} if phase_key == 'site' else {phase_key}
            phase_tasks = [t for t in p_tasks if t.kind in kinds]
            if not phase_tasks:
                continue
            starts = [t.started_date or timezone.localdate(t.created_at) for t in phase_tasks]
            ends = [t.completed_date or t.due_date or due for t in phase_tasks]
            p_start, p_end = min(starts), max(ends)
            if p_end < p_start:
                p_end = p_start
            p_done = sum(1 for t in phase_tasks if t.status == 'done')
            all_dates.extend([p_start, p_end])
            phases.append(
                {
                    'key': phase_key,
                    'label': phase_label,
                    'start': p_start.isoformat(),
                    'end': p_end.isoformat(),
                    'total': len(phase_tasks),
                    'done': p_done,
                    'overdue': sum(1 for t in phase_tasks if t.status == 'open' and t.due_date and t.due_date < today),
                }
            )
        project_rows.append(
            {
                'id': p.pk,
                'code': p.code,
                'name': p.name,
                'customer_name': p.customer_name,
                'manager_name': p.manager.display_name or p.manager.username,
                'status': p.status,
                'status_label': p.get_status_display(),
                'start': start.isoformat(),
                'end': due.isoformat(),
                'task_total': total,
                'task_done': done,
                'task_overdue': overdue,
                'progress_pct': round(done / total * 100) if total else 0,
                'phases': phases,
            }
        )

    # 工程师 / 成员任务负荷统计（当前未完成任务 + 逾期任务 + 近 30 天已确认工时）
    since_30 = today - timedelta(days=30)
    workload_map = {}
    for task in tasks:
        if task.status != 'open':
            continue
        is_overdue = bool(task.due_date and task.due_date < today)
        for person in task.assigned_people():
            entry = workload_map.setdefault(
                person.pk,
                {
                    'user': person.pk,
                    'name': person.display_name or person.username,
                    'department': getattr(person, 'department', '') or '',
                    'open_tasks': 0,
                    'overdue_tasks': 0,
                    'projects': set(),
                    'hours_30d': ZERO,
                },
            )
            entry['open_tasks'] += 1
            if is_overdue:
                entry['overdue_tasks'] += 1
            entry['projects'].add(task.project_id)

    for row in (
        TimeEntry.objects.filter(task__project_id__in=project_ids, date__gte=since_30)
        .values('user_id')
        .annotate(total_hours=Sum('hours'), task_cnt=Count('task_id', distinct=True))
    ):
        uid = row['user_id']
        if uid not in workload_map:
            person = User.objects.filter(pk=uid).first()
            if not person:
                continue
            workload_map[uid] = {
                'user': uid,
                'name': person.display_name or person.username,
                'department': getattr(person, 'department', '') or '',
                'open_tasks': 0,
                'overdue_tasks': 0,
                'projects': set(),
                'hours_30d': ZERO,
            }
        workload_map[uid]['hours_30d'] = row['total_hours'] or ZERO

    workload = sorted(
        [
            {
                'user': r['user'],
                'name': r['name'],
                'department': r['department'],
                'open_tasks': r['open_tasks'],
                'overdue_tasks': r['overdue_tasks'],
                'project_count': len(r['projects']),
                'hours_30d': f'{r["hours_30d"]:.1f}',
            }
            for r in workload_map.values()
        ],
        key=lambda r: (-r['overdue_tasks'], -r['open_tasks'], r['name']),
    )

    min_date = min(all_dates)
    max_date = max(all_dates)
    if (max_date - min_date).days < 14:
        max_date = min_date + timedelta(days=30)

    return {
        'today': today.isoformat(),
        'range_start': min_date.isoformat(),
        'range_end': max_date.isoformat(),
        'projects': project_rows,
        'workload': workload,
    }
