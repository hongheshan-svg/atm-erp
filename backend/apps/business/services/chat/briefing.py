"""对话查风险。AI 只识别问题，凭据、归属和办理入口每次按当前账号重查。"""

import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db.models import DecimalField, F, Min, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.core.permissions import FINANCE, MANAGERS, PURCHASE_READERS, has_role, scope_by_project

from ...models import AgentSetting, ChatItem, Delivery, Entry, PurchaseOrder, Reconciliation, Task, TimeEntry
from .. import bank_suggest, buy_kinds, cashflow_forecast, finance, procurement_rules, reconciliation, workbench
from ..agents import project as project_agent
from ..common import live_receipts
from . import items
from .actions import name_of

PO = re.compile(r'(?<![a-z0-9_-])PO\d[a-z0-9]*(?:-[a-z0-9]+)*(?![a-z0-9_-])', re.I)
PROJECT = re.compile(r'(?<![a-z0-9_-])[a-z]+\d[a-z0-9]*(?:-[a-z0-9]+)*(?![a-z0-9_-])', re.I)
MONEY = re.compile('付款|付过|付没|付了|已付|未付|应付|核销|银行|流水|发票|收票|重付|账款|打款|打过款|结清|付重')
DENIED = '当前岗位无权查看这类明细。'
LIMIT = 10


class RiskReply(str):
    # 页面只在当次响应展示明细，不把过去的权限带到以后的会话中。
    private = True


def _entries(orders=None):
    rows = Entry.objects.filter(kind='payable', cancelled=False, purchase__isnull=False)
    if orders is not None:
        rows = rows.filter(purchase__in=orders)
    return (
        rows.select_related('purchase__supplier')
        .annotate(
            net_paid=Coalesce(Sum('payments__amount'), 0, output_field=DecimalField(max_digits=18, decimal_places=2))
        )
        .order_by('pk')
    )


def _bank_text(bank, order, first):
    marked = []
    if bank.needs_review:
        marked.append('流水待复核')
    if first and bank.date < first:
        marked.append('早于收货')
    if order.order_date and bank.date < order.order_date:
        marked.append('早于下单')
    paid = bank_suggest._digits((bank.source or {}).get('counterparty_account') or '')
    filed = bank_suggest._digits(order.supplier.bank_account or '')
    if paid.isdigit() and filed.isdigit():
        marked.append('账号一致' if paid == filed else '账号不符')
    else:
        marked.append('账号待核')
    return f'#{bank.pk} {bank.date}（{"、".join(marked)}）'


def _finance_line(entry, banks, first):
    if not entry:
        return '未找到有效采购应付，请财务核对原单。'
    left = finance.balance(entry)
    rows = [f'净付 ¥{entry.net_paid:.2f}，余额 ¥{left:.2f}，收票 ¥{procurement_rules.invoiced_amount(entry):.2f}']
    if left <= 0:
        return rows[0] + '。无需再付。'
    if banks:
        labels = [_bank_text(bank, entry.purchase, first) for bank in banks[:3]]
        rows.append(f'同额未核销支出 {len(banks)} 笔，' + '、'.join(labels) + '。先核回单，勿重复付款')
    else:
        rows.append('未找到同额未核销支出，仍需查合并付款、承兑和历史记录')
    statements = [
        st
        for st in Reconciliation.objects.filter(entry=entry, status='confirmed', kind='settlement')
        .select_related('entry__purchase')
        .prefetch_related('payments')
        .order_by('pk')
        if st.approved_amount > reconciliation.used(st)
    ]
    if not statements:
        rows.append('无剩余结算依据，请采购、财务核对')
    if len(statements) > 1:
        rows.append(f'有 {len(statements)} 份结算依据，额度不能叠加')
    issues = reconciliation.settlement_issues(statements[:3])
    for st in statements[:3]:
        issue = issues.get(st.pk)
        if not issue and not reconciliation.current(st):
            issue = '原业务有变动，请重新对账'
        rows.append(f'{st.code} {issue or "请财务核实流水归属"}')
    return '。'.join(rows)


def orders_for(user, codes, money):
    if not has_role(user, PURCHASE_READERS) or (money and not has_role(user, FINANCE)):
        return DENIED
    if len(codes) > LIMIT:
        return f'一次最多核对 {LIMIT} 个 PO，请分批发送。'
    query = Q()
    for code in codes:
        query |= Q(code__iexact=code) | Q(source_po__iexact=code)
    allowed = scope_by_project(user, PurchaseOrder.objects.filter(query), 'project', PURCHASE_READERS)
    orders = list(
        buy_kinds.scope(user, allowed)
        .select_related('supplier', 'project', 'created_by')
        .prefetch_related('lines')
        .order_by('pk')[: LIMIT + 1]
    )
    if len(orders) > LIMIT:
        return '原 PO 对应超过 10 张分单，请在采购订单按原 PO 查询或分批发送内部单号。'
    entries = {e.purchase_id: e for e in _entries(orders)} if money else {}
    evidence = bank_suggest.payment_evidence(entries.values())
    first = dict(
        live_receipts()
        .filter(purchase_line__purchase__in=orders)
        .values('purchase_line__purchase_id')
        .annotate(first=Min('received_date'))
        .values_list('purchase_line__purchase_id', 'first')
    )
    rows = []
    seen = set()
    for order in orders:
        seen.update([order.code.upper(), order.original_po.upper()])
        lines = list(order.lines.all())
        received = sum(line.received_quantity > line.returned_quantity for line in lines)
        who = name_of(order.created_by) if order.created_by else '采购'
        label = order.code if order.original_po == order.code else f'{order.original_po} / {order.code}'
        rows.append(
            f'[{label}](/purchases?resource=purchases&project=all&focus={order.pk}) · '
            f'{order.project.code} · {order.supplier.name} · {order.get_status_display()} · 经办 {who}'
        )
        rows.append(
            f'有净收货 {received}/{len(lines)} 行，首次有效收货 {first.get(order.pk) or "暂无日期"}，'
            f'未关联 BOM {sum(not line.bom_line_id for line in lines)} 行'
        )
        if money:
            entry = entries.get(order.pk)
            rows.append(_finance_line(entry, evidence.get(entry.pk) if entry else [], first.get(order.pk)))
    missing = [code for code in codes if code not in seen]
    if missing:
        rows.append('未找到或不可见 ' + '、'.join(missing))
    if money and entries:
        rows.append('[财务核对银行流水](/finance?section=bank) · 只查证据，未核销。')
    return '\n'.join(rows)


def payment_rows(user):
    if not has_role(user, FINANCE):
        return []
    entries = list(_entries().exclude(amount=F('credit_amount') + F('net_paid')))
    evidence = bank_suggest.payment_evidence(entries)
    return [(entry, evidence[entry.pk]) for entry in entries if evidence.get(entry.pk)]


def payment_detail(entry, banks):
    first = live_receipts().filter(purchase_line__purchase_id=entry.purchase_id).aggregate(day=Min('received_date'))
    return _finance_line(entry, banks, first['day'])


def payment_risks(user):
    if not has_role(user, FINANCE):
        return DENIED
    rows = [
        f'{entry.purchase.code} · ¥{finance.balance(entry):.2f} · '
        f'{len(banks)} 笔同额支出 {banks[0].date} #{banks[0].pk}'
        for entry, banks in payment_rows(user)
    ]
    return '\n'.join(
        [
            f'{len(rows)} 张未结 PO 有同供应商同额未核销支出。仅作线索，请先核回单，勿重复付款。',
            *rows[:LIMIT],
            '发“核对付款 PO单号”查明细，合并付款和承兑需另核。 [核对流水](/finance?section=bank)',
        ]
    )


def project_rows(user, today, code='', *, mine=False):
    if not has_role(user, MANAGERS):
        return []
    scope = project_agent.scope(user)
    if mine:
        scope = scope.filter(manager=user)
    if code:
        scope = scope.filter(code__iexact=code)
    projects = {p.pk: p for p in scope.select_related('manager', 'sale', 'forecast_by').order_by('due_date', 'pk')}
    if not projects:
        return []
    flags = defaultdict(list)
    for p in projects.values():
        if p.status in {'active', 'delivering'} and p.due_date and p.due_date <= today + timedelta(days=7):
            flags[p.pk].append(f'交期 {p.due_date}，请确认交付')
    for row in workbench.kitting_projects(user):
        if row['id'] in projects and (row['shortage_lines'] or row['mismatch_lines'] or row['quarantine_lines']):
            flags[row['id']].append(
                f'缺料 {row["shortage_lines"]} 行、版本异常 {row["mismatch_lines"]} 行、'
                f'隔离 {row["quarantine_lines"]} 行，请核对齐套'
            )
    for alert in project_agent.budget_alerts(projects.values(), limit=None):
        pk = int(alert.key.split(':')[1])
        flags[pk].append(project_agent.AGENT.kinds[alert.kind])
    hours = TimeEntry.objects.filter(task__project_id__in=projects, hourly_cost=0, reversal_of=None, reversal=None)
    for pk in hours.values_list('task__project_id', flat=True).distinct():
        flags[pk].append('工时未计价，请核对人工成本')
    tasks = Task.objects.filter(project_id__in=projects, status='open').filter(
        Q(kind='service') | Q(due_date__lt=today)
    )
    for pk, kind, due in tasks.values_list('project_id', 'kind', 'due_date'):
        flags[pk].append(('售后' if kind == 'service' else '任务') + ('逾期' if due and due < today else '待跟进'))
    deliveries = Delivery.objects.filter(
        project_id__in=projects, warranty_until__range=(today, today + timedelta(days=30))
    )
    for pk, until in deliveries.values_list('project_id', 'warranty_until').order_by('warranty_until'):
        flags[pk].append(f'质保 {until} 到期')
    return [
        (p.pk, f'{p.code} · {name_of(p.manager)}', '，'.join(dict.fromkeys(flags[p.pk])))
        for p in projects.values()
        if flags[p.pk] or code
    ]


def project_risks(user, code='', *, mine=False):
    if not has_role(user, MANAGERS):
        return DENIED
    rows = project_rows(user, timezone.localdate(), code, mine=mine)
    if code and not rows:
        return '未找到可见的在办或质保项目，请核对项目编号。'
    if code and not rows[0][2]:
        return rows[0][1] + ' · 本次检查未发现需提示的项目风险。'
    rows = [f'{name} · {detail}' for _, name, detail in rows]
    return '\n'.join(
        [
            f'在办及质保项目有 {len(rows)} 个需关注。',
            *rows[:LIMIT],
            '发“项目编号 项目体检”查单个项目。 [打开项目](/projects)',
        ]
    )


def spoken(user, words, *, classified=False):
    text = words.strip(' 。！!？?')
    codes = list(dict.fromkeys(match.upper() for match in PO.findall(text)))
    if not classified and re.search('撤销|反审|录入|登记|申请|修改|作废|打开|怎么|如何', text):
        return ''
    if codes and (classified or MONEY.search(text) or re.search('查证|联查|追溯|风险|核对|查单|到货情况', text)):
        return orders_for(user, codes, bool(MONEY.search(text)))
    if re.fullmatch(r'(?:查一下|查看|查|我的)?(?:付款风险|重复付款预警|重复付款风险|疑似已付)', text):
        return payment_risks(user)
    if classified and not PROJECT.search(text) and re.search('重付|付重|重复付|重复打款|疑似已付', text):
        return payment_risks(user)
    if classified or re.fullmatch(r'(?:查一下|查看|查|我的)?(?:[A-Za-z]+\d[\w-]*\s*)?项目(?:体检|风险|预警)', text):
        ids = PROJECT.findall(text)
        if len(ids) == 1:
            return project_risks(user, ids[0])
        if not ids and re.fullmatch(r'(?:查一下|查看|查|我的)?项目(?:体检|风险|预警)', text):
            return project_risks(user, mine='我的' in text)
        return '请发一个准确项目编号加“项目体检”，或直接发“项目风险”“付款风险”。'
    return ''


def _enabled(user):
    return (
        has_role(user, {'manager', 'general_manager'})
        and AgentSetting.objects.filter(name='project', enabled=True).exists()
    )


def cash_review(user, days=30):
    """现金流页面同口径。逾期池单列，承兑、应收和流水不再相加。"""
    report = cashflow_forecast.forecast(user, {'horizon': days})
    opening, summary, overdue = report['opening_cash'], report['summary'], report['overdue']
    complete = opening['complete'] and opening['amount'] is not None
    lines = [
        f'**资金预测 · {report["as_of"]} 起 {days} 天**',
        f'预计流入 ¥{summary["total_inflow"]}（含待确认 ¥{summary["pending_inflow"]}），'
        f'预计流出 ¥{summary["total_outflow"]}，净流量 ¥{summary["net_cashflow"]}。',
        f'不计待确认流入时净流量 ¥{summary["conservative_net"]}。',
        f'另列逾期应收 ¥{overdue["receivable"]}、逾期应付 ¥{overdue["payable"]}，未重复加入预测。',
    ]
    signals = []
    if complete:
        low = Decimal(opening['amount']) + Decimal(summary['min_cumulative_net'])
        lines.append(
            f'期初可用 ¥{opening["amount"]}，预计周末余额最低 ¥{low:.2f}（{summary["min_cumulative_week"]}）。'
        )
        if low < 0:
            signals.append('预计周末资金不足，请先核对回款日期和到期应付。')
    else:
        lines.append('账户余额资料不完整，无法判断资金是否足够。请财务核对期初和流水覆盖。')
    if Decimal(overdue['receivable']) > 0:
        signals.append('存在逾期应收，请核对催收进度。')
    if Decimal(overdue['payable']) > 0:
        signals.append('存在逾期应付，请先核实付款记录。')
    return '\n'.join([*lines, *signals, '[现金流预测](/finance?section=cashflow)']), signals


def _cash_enabled(user):
    return (
        has_role(user, {'finance', 'general_manager'})
        and cashflow_forecast.can_view_cashflow(user)
        and AgentSetting.objects.filter(name='finance', enabled=True).exists()
    )


def cash_ready(user, now):
    if now.weekday() > 4 or not 8 <= now.hour < 18 or not _cash_enabled(user):
        return
    day = now.date().isoformat()
    key = f'cash-risk:{day}'
    if not cache.add(f'chat:{key}:{user.pk}', 1, 1800) or ChatItem.objects.filter(user=user, key=key).exists():
        return
    if cash_review(user)[1]:
        items.offer(
            user,
            'cash_risk',
            key,
            '资金风险待查看',
            '核对未来 30 天资金和逾期往来。仅提醒，不会发起付款。',
            buttons=[['check', '查看风险', 1], ['no', '知道了', 2]],
            payload={'day': day},
            link='/finance?section=cashflow',
        )


@items.register(
    'cash_risk',
    visible=lambda user, item: _cash_enabled(user),
    waiting=lambda user, item: item.payload['day'] == timezone.localdate().isoformat(),
)
def _check_cash(user, item, button, words, key):
    return cash_review(user)[0] if button == 'check' else '已收起今日提醒。'


def _managed_only(user):
    return not has_role(user, {'general_manager'})


def ready(user, now):
    if now.weekday() > 4 or not 8 <= now.hour < 18 or not _enabled(user):
        return
    day = now.date().isoformat()
    if not cache.add(f'chat:risk:{day}:{user.pk}', 1, 1800):
        return
    if ChatItem.objects.filter(user=user, key=f'project-risk:{day}').exists():
        return
    mine = _managed_only(user)
    if project_rows(user, now.date(), mine=mine):
        items.offer(
            user,
            'project_risk',
            f'project-risk:{day}',
            '负责项目有风险待查看' if mine else '在办或质保项目有风险待查看',
            '点击查看当前缺料、交期、成本和售后风险。仅提示，不更改单据。',
            buttons=[['check', '查看风险', 1], ['no', '知道了', 2]],
            payload={'day': day},
            link='/projects',
        )


@items.register(
    'project_risk',
    visible=lambda user, item: _enabled(user),
    waiting=lambda user, item: (
        item.payload['day'] == timezone.localdate().isoformat()
        and bool(project_rows(user, timezone.localdate(), mine=_managed_only(user)))
    ),
)
def _check(user, item, button, words, key):
    return project_risks(user, mine=_managed_only(user)) if button == 'check' else '已收起今日提醒。'


def _priority_rows(user):
    from apps.core import ai

    from ..agents import priorities

    if not ai.priority_enabled():
        return []
    return priorities.summary(user, priorities.current(user))['rows']


def priority_ready(user, now):
    from apps.core import ai

    if now.weekday() > 4 or not 8 <= now.hour < 18 or not ai.priority_enabled():
        return
    day = now.date().isoformat()
    key = f'agent-priority:{day}'
    if not cache.add(f'chat:{key}:{user.pk}', 1, 1800) or ChatItem.objects.filter(user=user, key=key).exists():
        return
    if any(row['urgent'] or row['blocked'] for row in _priority_rows(user)):
        items.offer(
            user,
            'agent_priority',
            key,
            '岗位助手 · 今日重点',
            '有紧急或受阻事项。点击查看当前建议，不会办理或入账。',
            buttons=[['check', '查看重点', 1], ['no', '知道了', 2]],
            payload={'day': day},
            link='/',
        )


@items.register(
    'agent_priority',
    visible=lambda user, item: item.payload['day'] == timezone.localdate().isoformat(),
    waiting=lambda user, item: bool(_priority_rows(user)),
)
def check_priority(user, item, button, words, key):
    if button != 'check':
        return '已收起今日提醒。'
    lines = ['**今日重点**']
    for index, row in enumerate(_priority_rows(user), 1):
        lines.append(
            f'{index}. {row["label"]} · {row["groups"]} 组（{row["documents"]} 条）\n'
            f'{row["reason"]}。' + (f'[去核对]({row["link"]})' if row['link'] else '')
        )
    return '\n\n'.join(lines) if len(lines) > 1 else '没有要你处理的事项。'
