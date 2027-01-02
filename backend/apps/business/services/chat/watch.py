"""主动找人：有事等谁点，就把卡片发给谁。每两分钟看一次。"""

from collections import defaultdict
from datetime import time, timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db.models import Sum
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.permissions import BUSINESS_PURCHASE_APPROVERS, PURCHASERS, has_role

from ...models import AutoRecord, ChatMessage, ExpenseClaim, HRRequest, PurchaseOrder, TimeDraft, TimeEntry
from ...task_milestones import AUTOMATIC
from .. import approval_flows, boss_approval, buy_kinds, expenses, hr, supply, workbench
from ..autopilot import runner
from ..autopilot.base import reason_of
from ..task_supervision import supervisor_id
from . import (
    approvals,
    awards,
    briefing,
    costs,
    nodes,
    payments,
    punches,
    reminders,
    reports,
    shipping,
    slips,
    stocktakes,
)
from .actions import my_tasks, name_of, stamp
from .items import offer, tidy

MORNING, EVENING, NIGHT = time(8, 30), time(17, 30), time(21, 0)
FULL_DAY = 8


def people():
    """绑定了企业微信、并且和机器人说过话的人；没说过话的发不出去。网页上的助手不靠这里，本人打开时再看。"""
    return (
        get_user_model()
        .objects.filter(
            is_active=True, pk__in=ChatMessage.objects.exclude(msgid__startswith=ChatMessage.WEB).values('user')
        )
        .exclude(wecom_userid='')
        .order_by('pk')
    )


def talking():
    return set(people().values_list('pk', flat=True))


def run(bot=None):
    tidy()
    nodes.remind(timezone.localtime())
    for person in people():
        run_for(person)


def run_for(person):
    now = timezone.localtime()
    for find in (
        _purchases,
        approvals.ready,
        _drafts,
        awards.ready,
        _requests,
        _claims,
        _hours,
        _records,
        stocktakes.waiting,
        shipping.ready,
        slips.ready,
        punches.ready,
        _tasks,
        _fill,
        nodes.ready,
        nodes.morning,
        costs.ready,
        briefing.ready,
        briefing.cash_ready,
        briefing.priority_ready,
        payments.ready,
        reports.due,
        reminders.ready,
    ):
        try:
            find(person, now)
        except Exception as exc:
            reason_of(exc)


def _purchases(user, now):
    if not has_role(user, BUSINESS_PURCHASE_APPROVERS):
        return
    # 谁能批由工作台的待审批口径决定，避免两处各写一份。
    query = SimpleNamespace(user=user, query_params={'bucket': 'approvals', 'page_size': '20'})
    rows = workbench.summary(query).get('approvals') or {'results': []}
    ids = [row['id'] for row in rows['results'] if row['status'] == 'submitted' and not row.get('self_requested')]
    orders = list(
        PurchaseOrder.objects.filter(pk__in=ids)
        .select_related('project', 'supplier', 'created_by')
        .prefetch_related('lines__item')
    )
    instances = approval_flows.active_instances([f'purchaseorder:{o.pk}' for o in orders])
    for order in orders:
        step = approval_flows.current_step(instances.get(f'purchaseorder:{order.pk}'))
        needs_boss = boss_approval.purchase_line(order, supply.total(order)) is not None
        extra_alerts = (
            ['注意：这张单超过总经理审批金额，你批准后会转给总经理。']
            if needs_boss and not boss_approval.is_boss(user)
            else []
        )
        total, facts = _order_facts(
            order,
            step_label=step.get('label', '') if step else '',
            extra_alerts=extra_alerts,
        )
        offer(
            user,
            'purchase',
            f'purchase:{order.pk}:{stamp(order)}',
            f'采购待批：{order.original_po} · ¥{total:,.2f}',
            '\n'.join(facts),
            buttons=[['ok', '批准', 1], ['no', '退回', 2]],
            payload={'id': order.pk, 'at': stamp(order)},
            link=f'/purchases/{order.pk}',
        )


def _order_facts(order, *, step_label='', extra_alerts=()):
    lines = list(order.lines.all())
    total = sum(line.quantity * line.unit_price for line in lines)
    alerts = [*extra_alerts, *(f'注意：{warning}' for warning in supply.bom_review(order)['bom_warnings'][:5])]
    meta = [
        *([f'当前节点：{step_label}'] if step_label else []),
        f'项目：{order.project.code} {order.project.name}',
        f'供应商：{order.supplier.name}',
        f'申请人：{name_of(order.created_by)}',
        f'交期：{order.due_date or "未定"}',
    ]
    item_lines = [
        f'• {line.item.name} {line.item.specification} × {line.quantity.normalize():f}'
        f'，单价 {line.unit_price.normalize():f}'
        for line in lines[:12]
    ]
    if len(lines) > 12:
        item_lines.append(f'另有 {len(lines) - 12} 行，请到系统里看全。')
    facts = [*alerts, *meta]
    if item_lines:
        if len(item_lines) > 3:
            facts.append(f'**采购明细（{len(lines)} 行）**')
        facts.extend(item_lines)
    return total, facts


def _drafts(user, now):
    """采购草稿放了半小时还没提交的，问本人要不要提交；退回过的要先改，不在这里催。"""
    if not has_role(user, PURCHASERS):
        return
    rows = buy_kinds.scope(user, PurchaseOrder.objects.all()).filter(
        created_by=user,
        status='draft',
        project__status__in=['active', 'delivering', 'warranty'],
        updated_at__lt=now - timedelta(minutes=30),
        updated_at__gt=now - timedelta(days=30),
    )
    for order in rows.select_related('project', 'supplier', 'created_by').prefetch_related('lines__item')[:20]:
        submitted = AuditLog.objects.filter(operation='purchase.submit', resource=f'purchaseorder:{order.pk}')
        lines = list(order.lines.all())
        if not lines or any(line.unit_price <= 0 for line in lines) or submitted.exists():
            continue
        total, facts = _order_facts(order)
        offer(
            user,
            'draft',
            f'draft:{order.pk}:{stamp(order)}',
            f'采购草稿要提交吗：{order.original_po}，{total:.2f} 元',
            '\n'.join(facts),
            buttons=[['ok', '提交审批', 1], ['no', '先不提交', 2]],
            payload={'id': order.pk, 'at': stamp(order)},
            link=f'/purchases/{order.pk}',
        )


def _requests(user, now):
    rows = hr.pending_approvals_for(user, HRRequest.objects.select_related('applicant', 'project'))
    # 人事行政和管理员能批所有人的，只提醒指定给本人的，免得一件事惊动几个人。
    half = {'am': '上午', 'pm': '下午'}
    for row in rows.filter(approver=user):
        facts = [
            f'{row.start_date} {half[row.start_half]} 至 {row.end_date} {half[row.end_half]}，{row.duration_days} 天',
            *([f'目的地：{row.destination}'] if row.destination else []),
            f'原因：{row.reason}',
        ]
        if row.category == 'overtime':
            facts[0] = f'{row.start_date}，{row.duration_hours} 小时'
        label = row.get_leave_type_display() or row.get_category_display()
        offer(
            user,
            'hr',
            f'hr:{row.pk}:{stamp(row)}',
            f'{name_of(row.applicant)}申请{label}',
            '\n'.join(facts),
            buttons=[['ok', '批准', 1], ['no', '驳回', 2]],
            payload={'id': row.pk, 'at': stamp(row)},
            link='/hr?section=legacy',
        )


def _claims(user, now):
    if not has_role(user, expenses.CLAIM_APPROVERS):
        return
    rows = expenses.visible_claims(user, ExpenseClaim.objects.select_related('applicant', 'project'))
    for claim in rows.filter(status='submitted').exclude(applicant=user):
        # 项目报销只找项目经理；公司报销找人事行政和财务。
        if not expenses.can_approve_claim(user, claim) or (claim.project_id and claim.project.manager_id != user.pk):
            continue
        facts = [
            f'类别：{claim.get_category_display()}',
            f'日期：{claim.expense_date}',
            f'项目：{claim.project.code} {claim.project.name}' if claim.project_id else '项目：不挂项目',
            f'事由：{claim.title}',
            claim.detail[:300],
        ]
        offer(
            user,
            'claimed',
            f'claimed:{claim.pk}:{stamp(claim)}',
            f'{name_of(claim.applicant)}报销 {claim.amount:.2f} 元',
            '\n'.join(filter(None, facts)),
            buttons=[['ok', '通过', 1], ['no', '驳回', 2]],
            payload={'id': claim.pk, 'at': stamp(claim)},
            link='/finance?section=expenses',
        )


def _hours(user, now):
    """每天早上把昨天及以前的草稿汇成一张；一个个点太烦。"""
    if now.time() < MORNING:
        return
    drafts = (
        TimeDraft.objects.filter(status='pending', date__lt=now.date(), task__project__status__in=['active', 'delivering', 'warranty'])
        .exclude(user=user)
        .select_related('task__project', 'user')
        .order_by('date', 'user', 'pk')
    )  # fmt: skip
    mine = [draft for draft in drafts if supervisor_id(draft.task) == user.pk][:30]
    if not mine:
        return
    totals = defaultdict(float)
    for draft in mine:
        totals[draft.date, name_of(draft.user)] += float(draft.hours)
    alerts = [f'注意：{person} {day} 合计 {total:g} 小时' for (day, person), total in totals.items() if total > 12]
    facts = [
        *alerts,
        *(
            f'• {d.date:%m-%d} {name_of(d.user)}：{d.task.project.name} {d.task.title} {d.hours.normalize():f} 小时'
            for d in mine
        ),
    ]
    offer(
        user,
        'hours',
        f'hours:{now.date()}',
        f'{len(mine)} 条工时待确认',
        '\n'.join(facts),
        buttons=[['ok', '全部确认', 1], ['no', '全部退回', 2]],
        payload={'ids': [draft.pk for draft in mine]},
        link='/workbench',
    )


def _records(user, now):
    for row in runner._own(AutoRecord.objects.filter(done=False), user):
        rule = runner.RULES.get(row.rule)
        lines = row.data.get('proposal') or []
        if not rule or not rule.apply or not lines:
            continue
        facts = [row.detail, *(f'• {line["label"]}：{line["before"]} → {line["after"]}' for line in lines)]
        offer(
            user,
            'auto',
            f'auto:{row.pk}:{stamp(row)}',
            row.title,
            '\n'.join(facts),
            buttons=[['ok', rule.apply_label, 1], ['no', '先不改', 2]],
            payload={'record': row.pk, 'at': stamp(row)},
            link=row.link,
        )


def _tasks(user, now):
    """到期和过期的任务，工作日早上问一次；过期的每周一再问。"""
    today = now.date()
    if now.weekday() > 4 or now.time() < MORNING:
        return
    for task in my_tasks(user).filter(due_date__lte=today):
        if task.milestone in AUTOMATIC:
            continue
        year, week, _ = today.isocalendar()
        offer(
            user,
            'mytask',
            f'mytask:{task.pk}:{task.due_date}:{year}-{week}',
            f'{"已过期" if task.due_date < today else "今天到期"}：{task.title}',
            f'{task.project.code} {task.project.name}\n计划日期：{task.due_date}',
            buttons=[['ok', '做完了', 1], ['later', '还没有', 2]],
            payload={'task': task.pk},
            link=f'/projects/{task.project_id}?tab=tasks',
        )


def _fill(user, now):
    """工作日下班时问一次今天的工时；填过、请假出差的不问。"""
    today = now.date()
    if now.weekday() > 4 or not EVENING <= now.time() < NIGHT:
        return
    away = HRRequest.objects.filter(
        applicant=user,
        status='approved',
        category__in=['leave', 'business_trip'],
        start_date__lte=today,
        end_date__gte=today,
    )
    tasks = [task for task in my_tasks(user) if task.milestone not in AUTOMATIC]
    if not tasks or away.exists():
        return
    booked = TimeDraft.objects.filter(user=user, date=today).exclude(status='rejected').exists()
    if booked or TimeEntry.objects.filter(user=user, date=today).aggregate(total=Sum('hours'))['total']:
        return
    buttons = [[f't:{task.pk}', task.title[:10], 1] for task in tasks[:4]]
    facts = [f'• {task.title}（{task.project.name}）' for task in tasks[:4]]
    offer(
        user,
        'fill',
        f'fill:{today}',
        f'今天干了哪项？点一下填 {FULL_DAY} 小时',
        '\n'.join(facts),
        buttons=[*buttons, ['more', '干了几项', 2], ['none', '今天不填', 2]],
        payload={'date': today.isoformat(), 'hours': str(FULL_DAY)},
    )
