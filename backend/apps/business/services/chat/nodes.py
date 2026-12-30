"""关键节点提醒：每天早上一张“今天要跟进”，前一步做完当场通知下一步的人，批件没人理再催。"""

from datetime import timedelta

from django.db.models import F

from apps.core.permissions import FINANCE, PURCHASER_ROLES, has_role, roles

from ...models import ChatItem, Delivery, Entry, Project, PurchaseOrder, Task
from ...task_milestones import AUTOMATIC, PHASES
from .. import buy_kinds
from ..common import ZERO
from ..finance import split_balance
from ..payment_terms import with_balances
from .actions import my_tasks
from .items import OPEN, offer

AHEAD = 3
PROJECT_DAYS = {14, 7, 3, 1, 0}
UNACCEPTED = 14
ASKING = (
    'purchase', 'pochange', 'poreversal', 'bomrev', 'pm_monthly', 'pm_reconcile', 'pm_logistics', 'monthly',
    'bankverify', 'quarantine', 'draft', 'award', 'hr', 'claimed', 'hours', 'done', 'postpone', 'issue', 'return',
    'fix', 'fixed', 'auto', 'posting', 'costs', 'payment',
)  # fmt: skip
REMIND_AFTER = timedelta(hours=20)
REMIND_TIMES = 3
RANK = {kind: index for index, (kind, _) in enumerate(PHASES)}
MORNING = 8 * 60 + 30


def _section(title, lines, limit=8):
    if not lines:
        return []
    more = [f'• 另有 {len(lines) - limit} 项，请到系统里看'] if len(lines) > limit else []
    return [f'**{title}（{len(lines)}）**', *(f'• {line}' for line in lines[:limit]), *more]


def _coming_tasks(user, today):
    tasks = my_tasks(user).filter(due_date__gt=today, due_date__lte=today + timedelta(days=AHEAD))
    return [
        f'{task.due_date:%m-%d} {task.project.name}：{task.title}' for task in tasks if task.milestone not in AUTOMATIC
    ]


def _projects(user, today):
    """本人负责的项目：快到交期、该发货、发了货迟迟没验收。"""
    lines = []
    mine = Project.objects.filter(manager=user, is_stock_pool=False, status__in=['active', 'delivering'])
    for project in mine.order_by('due_date', 'pk'):
        left = (project.due_date - today).days if project.due_date else None
        if left in PROJECT_DAYS:
            open_tasks = project.tasks.filter(status='open').count()
            lines.append(
                f'{project.name}：{"今天" if not left else f"还有 {left} 天"}到交期，未完成任务 {open_tasks} 项'
            )
        elif left is not None and left < 0 and today.weekday() == 0:
            lines.append(f'{project.name}：已超过交期 {-left} 天')
    waiting = Delivery.objects.filter(
        project__in=mine, accepted_date=None, shipped_date__lte=today - timedelta(days=UNACCEPTED)
    ).select_related('project')
    for row in waiting if today.weekday() == 0 else ():
        lines.append(f'{row.project.name}：{row.shipped_date} 发货后还没有验收')
    return lines


def _arrivals(user, today):
    """采购看自己下的单，仓库看今天要到的货。"""
    rows = PurchaseOrder.objects.filter(status__in=['approved', 'partial'], project__is_stock_pool=False)
    rows = rows.select_related('supplier', 'project').order_by('due_date', 'pk')
    lines = []
    if roles(user) & (PURCHASER_ROLES | {'purchase_manager'}):
        for row in buy_kinds.scope(user, rows).filter(created_by=user, due_date__lte=today + timedelta(days=AHEAD)):
            late = (today - row.due_date).days
            when = f'已晚 {late} 天' if late > 0 else '今天到' if not late else f'{row.due_date:%m-%d} 到'
            lines.append(f'{when}：{row.original_po} {row.supplier.name}（{row.project.name}）')
    elif 'warehouse' in roles(user):
        lines = [f'今天到：{row.original_po} {row.supplier.name}（{row.project.name}）' for row in rows.filter(due_date=today)]  # fmt: skip
    return lines


def _money_due(user, today):
    """财务看全部款项。只提醒，付款仍到系统里办。"""
    if 'finance' not in roles(user) or not has_role(user, FINANCE):
        return []
    entries = Entry.objects.filter(
        due_date__in=[today, today + timedelta(days=AHEAD)] if today.weekday() else _week(today), cancelled=False
    ).select_related('project__customer', 'purchase__supplier')
    lines = []
    for entry in with_balances(entries.order_by('due_date', 'pk')):
        left = split_balance(entry, today)
        amount = left.get('receivable') or left.get('payable') or ZERO
        if amount > ZERO:
            partner = entry.purchase.supplier if entry.purchase_id else entry.project.customer
            verb = '该收' if 'receivable' in left else '该付'
            lines.append(f'{entry.due_date:%m-%d} {verb} {amount:,.2f}：{partner.name if partner else entry.title}')
    return lines


def _week(today):
    return [today + timedelta(days=days) for days in range(7)]


def morning(user, now):
    """工作日早上汇成一张，没有事就不发。"""
    today, clock = now.date(), now.hour * 60 + now.minute
    if now.weekday() > 4 or not MORNING <= clock <= 12 * 60:
        return
    key = f'morning:{today}'
    if ChatItem.objects.filter(user=user, key=key).exists():
        return
    coming = _coming_tasks(user, today)
    proj = _projects(user, today)
    arr = _arrivals(user, today)
    money = _money_due(user, today)
    waiting = ChatItem.objects.filter(user=user, status=OPEN, kind__in=ASKING).count()
    counts = [
        *([f'到期任务 {len(coming)}'] if coming else []),
        *([f'项目节点 {len(proj)}'] if proj else []),
        *([f'到货 {len(arr)}'] if arr else []),
        *([f'收付款 {len(money)}'] if money else []),
        *([f'待审批 {waiting}'] if waiting else []),
    ]
    parts = [
        *([f'> 今日重点：{" ｜ ".join(counts)}'] if counts else []),
        *_section(f'⏰ {AHEAD} 天内到期任务', coming),
        *_section('📌 项目节点', proj),
        *_section('📦 到货跟踪', arr),
        *_section('💰 收付款到期', money),
    ]
    if waiting:
        parts.append(f'还有 {waiting} 件事等你点，回复“待办”重新发卡片。')
    if parts:
        offer(user, 'news', key, '今天要跟进', '\n'.join(parts), buttons=[['ok', '知道了', 1]], link='/workbench')


def ready(user, now):
    """前面几步都做完了，当场告诉接手的人可以开始。只看最近三天刚做完的，旧项目不翻出来。"""
    if not 8 <= now.hour < 21:
        return
    recent = now.date() - timedelta(days=AHEAD)
    for task in my_tasks(user).exclude(milestone=''):
        rank = RANK.get(task.kind)
        if not rank or task.milestone in AUTOMATIC:
            continue
        before = Task.objects.filter(
            project=task.project_id, kind__in=[kind for kind in RANK if RANK[kind] < rank]
        ).exclude(status='cancelled')
        previous = before.filter(kind=PHASES[rank - 1][0])
        if before.exclude(status='done').exists() or not previous.filter(completed_date__gte=recent).exists():
            continue
        offer(
            user,
            'news',
            f'ready:{task.pk}',
            f'可以开始了：{task.title}',
            f'{task.project.code} {task.project.name}\n{PHASES[rank - 1][1]}已经全部完成。\n计划日期：{task.due_date or "未定"}',
            buttons=[['ok', '知道了', 1]],
            link=f'/projects/{task.project_id}?tab=tasks',
        )


def remind(now):
    """等人点的卡片隔天早上再发一次，最多三次。"""
    if now.weekday() > 4 or not MORNING <= now.hour * 60 + now.minute <= 18 * 60:
        return
    rows = ChatItem.objects.filter(status=OPEN, kind__in=ASKING, asking='', sent_at__lt=now - REMIND_AFTER)
    rows.filter(reminded__lt=REMIND_TIMES).update(sent_at=None, round=F('round') + 1, reminded=F('reminded') + 1)
