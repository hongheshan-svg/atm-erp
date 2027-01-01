"""项目助手：每天查里程碑、逾期任务、缺料、预算和交付后续。

催进度、催料、催整改直接在项目评论里提醒对应的同事，催验收直接给客户发邮件；预算和成本只提醒负责人。

每个项目经理跟自己负责的项目，项目负责人不在岗的归兜底的人；金额沿用本人的可见范围。
"""

from collections import defaultdict
from datetime import timedelta

from django.utils import timezone

from apps.accounts.models import User
from apps.core.permissions import MANAGERS, PURCHASER_ROLES, has_role, projects_for, roles

from ...models import Delivery, DeliveryPunchItem, Project, Task
from ...task_milestones import AUTOMATIC, PHASES, node_label, stage_label
from .. import budgets, finance
from ..workbench import kitting_projects
from .base import Agent, Suggestion
from .notify import note, payload, tell

LIMIT = 20
FACT_ROWS = 5
MILESTONE_AHEAD_DAYS = 7
ASSEMBLY_AHEAD_DAYS = 14
ACCEPTANCE_WAIT_DAYS = 14
PUNCH_WAIT_DAYS = 14
MAIL_WITHIN_DAYS = 90  # 发货更久的不再自动给客户发信，多半是漏登验收


def _name(user):
    return user.display_name or user.username


def _due(task, today):
    days = (today - task.due_date).days
    return f'计划 {task.due_date}，' + (f'逾期 {days} 天' if days > 0 else f'还有 {-days} 天')


def _milestones(user, projects, tasks, today):
    phases = [kind for kind, _ in PHASES]
    labels = dict(PHASES)
    found = []
    for project in projects:
        if project.status not in {'active', 'delivering'}:
            continue
        opened = [task for task in tasks[project.pk] if task.status == 'open']
        risky = sorted(
            (
                task
                for task in opened
                if task.milestone and task.due_date and task.due_date <= today + timedelta(days=MILESTONE_AHEAD_DAYS)
            ),
            key=lambda task: (task.due_date, task.pk),
        )
        if not risky:
            continue
        first = risky[0]
        # 卡在哪：按阶段顺序找第一个还有未完成任务的阶段。
        by_phase = defaultdict(list)
        for task in opened:
            kind = 'site' if task.kind in {'install', 'acceptance'} else task.kind
            by_phase[kind].append(task)
        stuck = next((kind for kind in phases if by_phase[kind]), None)
        blocking = sorted(by_phase[stuck], key=lambda task: (task.due_date is None, task.due_date, task.pk))
        overdue = sum(bool(task.due_date and task.due_date < today) for task in blocking)
        facts = [(node_label(task), _due(task, today)) for task in risky[:FACT_ROWS]]
        facts += [(f'未完成：{task.title}', _name(task.assignee)) for task in blocking[:FACT_ROWS]]
        late = first.due_date < today
        # 已逾期的任务由“逾期任务”一项提醒，这里只提醒还没到期但卡着节点的人。
        waiting = [task for task in blocking if not (task.due_date and task.due_date < today)]
        people = {p for task in waiting for p in task.assigned_people() if p.pk != user.pk}
        body = f'{node_label(first)}{_due(first, today)}，以下任务完成后才能往下走，请尽快处理：\n' + '\n'.join(
            f'- {task.title}（{_name(task.assignee)}）' for task in waiting[:FACT_ROWS]
        )
        found.append(
            (
                first.due_date,
                project.pk,
                Suggestion(
                    kind='milestone_risk',
                    key=f'project:{project.pk}:{first.milestone}',
                    title=f'{project.name}：{node_label(first)}{"已延期" if late else "快到期"}',
                    reason=(
                        f'{_due(first, today)}。目前卡在{labels[stuck]}，'
                        f'该阶段还有 {len(blocking)} 项未完成，其中逾期 {overdue} 项。'
                    ),
                    facts=tuple(facts),
                    link=f'/projects/{project.pk}?tab=tasks',
                    payload=payload([note(project, people, body)]),
                    urgent=late,
                ),
            )
        )
    return [row[2] for row in sorted(found, key=lambda row: row[:2])[:LIMIT]]


def _overdue_tasks(user, projects, tasks, today):
    people = defaultdict(list)
    for project in projects:
        for task in tasks[project.pk]:
            if task.status != 'open' or not task.due_date or task.due_date >= today or task.milestone in AUTOMATIC:
                continue
            for person in task.assigned_people():
                # 本人的逾期任务已在工作台待办里。
                if person.pk != user.pk:
                    people[person].append((task.due_date, task.pk, project, task))
    rows = []
    for person, items in sorted(people.items(), key=lambda pair: (min(pair[1])[:2], pair[0].pk))[:LIMIT]:
        items.sort(key=lambda item: item[:2])
        oldest = (today - items[0][0]).days
        lines = [
            f'- {project.name}：{task.title}（{stage_label(task)}，计划 {day}，逾期 {(today - day).days} 天）'
            for day, _, project, task in items
        ]
        message = '\n'.join(
            [f'{_name(person)}，你好：以下任务已过计划日期，请更新进度，或回复新的完成日期和卡住的原因：', *lines]
        )
        by_project = defaultdict(list)
        for (day, _, project, task), line in zip(items, lines, strict=True):
            by_project[project].append(line)
        notes = [
            note(
                project,
                [person],
                '以下任务已过计划日期，请更新进度，或回复新的完成日期和卡住的原因：\n' + '\n'.join(rows_[:LIMIT]),
            )
            for project, rows_ in by_project.items()
        ]
        rows.append(
            Suggestion(
                kind='overdue_tasks',
                # 同一个人在不同经理的项目里都有逾期时，各提醒各的。
                key=f'user:{person.pk}:{user.pk}',
                title=f'{_name(person)} 有 {len(items)} 项任务逾期',
                reason=f'最早的一项已逾期 {oldest} 天。请更新进度或计划日期。',
                facts=tuple(
                    (f'{project.name}：{task.title}', f'逾期 {(today - day).days} 天')
                    for day, _, project, task in items[:FACT_ROWS]
                ),
                link=f'/projects/{items[0][2].pk}?tab=tasks',
                message=message,
                payload=payload(notes),
                urgent=oldest >= 7,
                members=tuple(str(task.pk) for _, _, _, task in items),
            )
        )
    return rows


def _shortages(user, projects, tasks, today):
    """缺料是否影响装配：齐套与缺料口径同工作台的齐套提醒。"""
    mine = {project.pk: project for project in projects}
    buyers = [
        person
        for person in User.objects.filter(is_active=True)
        if person.pk != user.pk and not (PURCHASER_ROLES | {'purchase_manager'}).isdisjoint(roles(person))
    ]
    found = []
    for row in kitting_projects(user):
        if row['id'] not in mine or not (row['shortage_lines'] or row['mismatch_lines']):
            continue
        dates = [
            task.due_date
            for task in tasks[row['id']]
            if task.status == 'open' and task.kind == 'assembly' and task.due_date
        ]
        start = min(dates, default=None)
        near = start is not None and start <= today + timedelta(days=ASSEMBLY_AHEAD_DAYS)
        if not near and not row['mismatch_lines']:
            continue
        plan = f'装配计划 {start}' if start else '装配任务还没排日期'
        message = (
            f'请帮忙确认项目“{row["project_name"]}”的缺料到货时间：{plan}，缺料 {row["shortage_lines"]} 行'
            f'（齐套率 {row["kitting_pct"]}%），其中 {row["mismatch_lines"]} 行承诺交期晚于需求日。'
        )
        found.append(
            (
                not near,
                start or today,
                row['id'],
                Suggestion(
                    kind='assembly_shortage',
                    key=f'project:{row["id"]}',
                    title=f'{row["project_name"]}：缺料影响装配',
                    reason=f'{plan}，目前齐套率 {row["kitting_pct"]}%。',
                    facts=(
                        ('缺料行数', str(row['shortage_lines'])),
                        ('承诺交期晚于需求日', f'{row["mismatch_lines"]} 行'),
                        ('到货待检', f'{row["quarantine_lines"]} 行'),
                    ),
                    link=f'/bom?project={row["id"]}&view=purchase',
                    message=message,
                    payload=payload([note(mine[row['id']], buyers, message)]),
                    urgent=near and start <= today + timedelta(days=MILESTONE_AHEAD_DAYS),
                ),
            )
        )
    return [row[3] for row in sorted(found, key=lambda row: row[:3])[:LIMIT]]


def budget_alerts(projects, *, limit=LIMIT):
    running = [project for project in projects if project.status in {'active', 'delivering'}]
    ids = [project.pk for project in running]
    actuals, committed, purchases = finance.costs(ids), budgets.commitments(ids), budgets.purchase_totals(ids)
    over, stale = [], []
    for project in running:
        report = budgets.analysis(
            project, actuals=actuals[project.pk], committed=committed[project.pk], purchase_net=purchases[project.pk]
        )
        link = f'/projects/{project.pk}?tab=cost'
        if report['over_budget']:
            over.append(
                Suggestion(
                    kind='over_budget',
                    key=f'project:{project.pk}',
                    title=f'{project.name}：成本超预算',
                    reason='；'.join(report['warnings']) + '。请确认原因，需要时修订预算。',
                    facts=(('预算合计', f'¥{report["budget_total"]}'), ('实际＋在途', f'¥{report["occupied_total"]}')),
                    link=link,
                    urgent=True,
                )
            )
        elif report['configured'] and report['forecast_stale']:
            when = timezone.localtime(project.forecast_at).date() if project.forecast_at else None
            stale.append(
                Suggestion(
                    kind='stale_forecast',
                    key=f'project:{project.pk}',
                    title=f'{project.name}：剩余成本估算该更新了',
                    reason=(f'上次更新 {when}，之后超过 30 天或项目有变动。' if when else '还没填过剩余成本估算。'),
                    link=link,
                )
            )
    return [*over[:limit], *stale[:limit]]


def _acceptance(ids, today):
    rows = []
    deliveries = (
        Delivery.objects.filter(
            project_id__in=ids,
            accepted_date__isnull=True,
            shipped_date__lte=today - timedelta(days=ACCEPTANCE_WAIT_DAYS),
        )
        .select_related('project__customer')
        .order_by('shipped_date', 'pk')[:LIMIT]
    )
    for delivery in deliveries:
        project = delivery.project
        days = (today - delivery.shipped_date).days
        rows.append(
            Suggestion(
                kind='pending_acceptance',
                key=f'delivery:{delivery.pk}',
                title=f'{project.name}：发货后还没验收',
                reason=f'{delivery.shipped_date} 发货 {delivery.quantity} 台，已过 {days} 天没有登记终验收。',
                facts=(('交付批次', delivery.code), ('客户', project.customer_name or '无')),
                link=f'/projects/{project.pk}?tab=deliveries',
                message=(
                    f'您好{"，" + project.customer_name if project.customer_name else ""}：我们 {delivery.shipped_date} 发出的 {delivery.quantity} 台设备，'
                    '麻烦协助确认安装调试情况和终验收时间。如有问题请直接告诉我们。谢谢！'
                ),
                payload={'to': 'partner', 'partner': project.customer_id, 'subject': '请协助确认设备验收'}
                if project.customer_id and days <= MAIL_WITHIN_DAYS
                else {},
                urgent=days >= 30,
            )
        )
    return rows


def _punches(user, ids, today):
    groups = defaultdict(list)
    for punch in (
        DeliveryPunchItem.objects.filter(
            status=DeliveryPunchItem.Status.OPEN, delivery__is_deleted=False, delivery__project_id__in=ids
        )
        .select_related('delivery__project', 'owner')
        .order_by('created_at', 'pk')
    ):
        project = punch.delivery.project
        age = (today - timezone.localtime(punch.created_at).date()).days
        if age >= PUNCH_WAIT_DAYS or (project.due_date and project.due_date < today):
            groups[project].append((punch, age))
    rows = []
    for project, items in sorted(groups.items(), key=lambda pair: (-pair[1][0][1], pair[0].pk))[:LIMIT]:
        rows.append(
            Suggestion(
                kind='punch_overdue',
                key=f'project:{project.pk}',
                title=f'{project.name}：整改项超期未关闭',
                reason=f'{len(items)} 项超过 {PUNCH_WAIT_DAYS} 天或项目已过交期，最早一项已提出 {items[0][1]} 天。',
                facts=tuple(
                    (punch.title, _name(punch.owner) if punch.owner else '未指定负责人')
                    for punch, _ in items[:FACT_ROWS]
                ),
                link=f'/projects/{project.pk}?tab=deliveries',
                payload=payload(
                    [
                        note(
                            project,
                            {punch.owner for punch, _ in items if punch.owner and punch.owner_id != user.pk},
                            '以下整改项超期未关闭，请处理并登记结果：\n'
                            + '\n'.join(
                                f'- {punch.title}（{_name(punch.owner)}，已提出 {age} 天）'
                                for punch, age in items[:LIMIT]
                                if punch.owner
                            ),
                        )
                    ]
                ),
                urgent=True,
                members=tuple(str(punch.pk) for punch, _ in items),
            )
        )
    return rows


def scope(user=None):
    rows = Project.objects.filter(status__in=['active', 'delivering', 'warranty'], is_stock_pool=False)
    return rows if user is None else projects_for(user, rows, MANAGERS)


def collect(user, today, desk=None):
    if not has_role(user, MANAGERS):
        return []
    rows = scope(user) if desk is None else desk.rows
    projects = list(rows.select_related('sale', 'forecast_by').order_by('pk'))
    if not projects:
        return []
    ids = [project.pk for project in projects]
    tasks = defaultdict(list)
    for task in (
        Task.objects.filter(project_id__in=ids)
        .exclude(status='cancelled')
        .select_related('assignee')
        .prefetch_related('co_assignees')
    ):
        tasks[task.project_id].append(task)
    return [
        *_milestones(user, projects, tasks, today),
        *_overdue_tasks(user, projects, tasks, today),
        *_shortages(user, projects, tasks, today),
        *budget_alerts(projects),
        *_acceptance(ids, today),
        *_punches(user, ids, today),
    ]


AGENT = Agent(
    name='project',
    label='项目助手',
    about='直接办：在项目里提醒卡住里程碑、任务逾期、缺料和整改超期的同事，给客户发确认验收邮件。留给人：超预算和成本估算。',
    roles=('manager', 'general_manager'),
    kinds={
        'milestone_risk': '里程碑延期',
        'overdue_tasks': '逾期任务',
        'assembly_shortage': '缺料影响装配',
        'over_budget': '预算超支',
        'stale_forecast': '成本估算过期',
        'pending_acceptance': '发货未验收',
        'punch_overdue': '整改超期',
    },
    collect=collect,
    scope=scope,
    apply=dict.fromkeys(('milestone_risk', 'overdue_tasks', 'assembly_shortage', 'punch_overdue'), tell),
    send={'pending_acceptance': None},
)
