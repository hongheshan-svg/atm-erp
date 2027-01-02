"""财务助手：每天查逾期应收、近期应付和资金、未认领流水、缺发票和对账差异。

钱已经实际收付的直接入账：银行流水里已有、并且只有一种对法的，走原有的认领、匹配、核销。
还没发生的（催款、付款）和对不准的只提醒。

款项口径复用经营报表和现金流预测（payment_terms.schedule、cashflow_forecast），不另算一套。
"""

import hashlib
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Q
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import FINANCE, has_role, projects_for, require_role

from ...models import (
    AcceptanceBill,
    BankRecord,
    Entry,
    Project,
    PurchaseOrder,
    Reconciliation,
    StockMove,
)
from .. import bank_suggest, bill_suggest, bills, cashflow_forecast, monthly, smart_reconcile
from ..banking import with_remaining
from ..common import RECEIPT_CREDIT_KINDS, ZERO
from ..payment_terms import due_amount, schedule, with_balances
from ..purchase_contract import fingerprint
from ..reconciliation import difference
from .base import Agent, Suggestion

LIMIT = 20
FACT_ROWS = 5
DUE_DAYS = 7
UNCLAIMED_DAYS = 5
INVOICE_WAIT_DAYS = 30
BANK_LIMIT = 500  # 一次最多核对几条流水或承兑；按工作日轮换，不随机抽取


def _money(value):
    return f'¥{value:,.2f}'


def _more(facts, total):
    if total > FACT_ROWS:
        facts.append(('其余', f'另有 {total - FACT_ROWS} 笔，打开原单查看'))
    return tuple(facts)


def _overdue_receivables(user, today, projects):
    entries = with_balances(
        Entry.objects.filter(
            kind='receivable', cancelled=False, due_date__lt=today, project__in=projects
        ).select_related('project__customer', 'project__sale')
    ).exclude(project__status='closed')
    groups = defaultdict(list)
    for entry in entries.order_by('due_date', 'pk'):
        amount = due_amount(entry, today)
        if amount > ZERO:
            groups[entry.project.customer_id or f'p{entry.project_id}'].append((entry, amount))
    rows = []
    for key, items in sorted(groups.items(), key=lambda pair: (pair[1][0][0].due_date, str(pair[0])))[:LIMIT]:
        first = items[0][0]
        name = first.project.customer_name or first.project.name
        total = sum((amount for _, amount in items), ZERO)
        days = (today - first.due_date).days
        lines = []
        for entry, amount in items:
            sale = getattr(entry.project, 'sale', None)
            source = f'合同 {sale.contract_number}' if sale and sale.contract_number else entry.project.name
            lines.append((source, entry.due_date, amount))
        # 发给客户的文字只写合同、约定日期和金额，不带项目编号、节点备注和任何内部信息。
        message = '\n'.join(
            [
                f'您好，{name}：',
                '我们核对到以下款项已过约定付款日期：',
                *(f'- {source}，应付日期 {day}，金额 {_money(amount)}' for source, day, amount in lines),
                f'合计 {_money(total)}。',
                '麻烦帮忙确认一下付款安排。如果已经付款，请告知付款日期和金额，方便我们核对。谢谢！',
            ]
        )
        facts = [('逾期合计', _money(total))]
        facts += [(f'{source}（应收 {day}）', _money(amount)) for source, day, amount in lines[:FACT_ROWS]]
        rows.append(
            Suggestion(
                kind='overdue_receivable',
                key=f'customer:{key}',
                title=f'{name} 有逾期应收，请催款',
                reason=f'共 {len(items)} 笔过了收款日，最早应于 {first.due_date} 收款，已过 {days} 天。',
                facts=_more(facts, len(lines)),
                link=f'/projects/{first.project_id}?tab=finance' if len(items) == 1 else '/finance?section=entries',
                message=message,
                urgent=days >= 30,
                members=tuple(str(entry.pk) for entry, _ in items),
            )
        )
    return rows


def _payables(user, today, projects):
    """7 天内到期（含已逾期）的采购应付按供应商合并，并和账户可用资金对照。"""
    horizon = today + timedelta(days=DUE_DAYS - 1)
    report = cashflow_forecast.forecast(user, {'horizon': 30}, today=today)
    week, overdue = report['weeks'][0], report['overdue']
    cash = report['opening_cash']['amount']
    entries = with_balances(
        Entry.objects.filter(kind='payable', cancelled=False, purchase__isnull=False, project__in=projects)
        .select_related('purchase__supplier')
        .order_by('due_date', 'pk')
    ).exclude(project__status='cancelled')
    groups = defaultdict(list)
    for entry in entries:
        for part in schedule(entry):
            if part['due_date'] <= horizon:
                groups[entry.purchase.supplier].append((entry, part['due_date'], part['amount']))
    funds = _money(Decimal(cash)) if cash is not None else '未登记账户期初余额，无法对照'
    rows = []
    ordered = sorted(groups.items(), key=lambda pair: (min(item[1] for item in pair[1]), pair[0].pk))
    evidence = bank_suggest.payment_evidence({entry for _, group in ordered[:LIMIT] for entry, _, _ in group})
    for supplier, items in ordered[:LIMIT]:
        items.sort(key=lambda item: (item[1], item[0].pk))
        first = items[0][1]
        total = sum((item[2] for item in items), ZERO)
        facts = [('本供应商到期合计', _money(total)), ('账户可用资金', funds)]
        suspects = {entry.pk: entry for entry, _, _ in items if evidence.get(entry.pk)}
        for entry in list(suspects.values())[:FACT_ROWS]:
            bank = evidence[entry.pk][0]
            facts.append((f'{entry.purchase.code} 疑似已付', f'核对流水 #{bank.pk} {bank.date}'))
        facts += [(f'{entry.purchase.code}（{day} 到期）', _money(amount)) for entry, day, amount in items[:FACT_ROWS]]
        rows.append(
            Suggestion(
                kind='payable_due',
                key=f'supplier:{supplier.pk}',
                title=f'{supplier.name} 有应付{"已逾期" if first < today else f"{DUE_DAYS} 天内到期"}',
                reason=(
                    f'{len(suspects)} 张 PO 有同额未核销银行支出，请先核回单和历史付款，勿重复付款。'
                    if suspects
                    else f'最早到期日 {first}。安排付款前请先完成对账。'
                ),
                facts=_more(facts, len(items)),
                link='/finance?section=entries',
                urgent=bool(suspects) or first < today,
                payload={'risk': 'payment_evidence'} if suspects else {},
                members=tuple(f'{entry.pk}:{day}' for entry, day, _ in items),
            )
        )
    if cash is not None:
        late = Decimal(overdue['payable']) + Decimal(overdue['refund_out'])
        coming = Decimal(week['total_outflow'])
        short = late + coming - Decimal(cash)
        if short > ZERO:
            rows.insert(
                0,
                Suggestion(
                    kind='cash_gap',
                    key=f'week:{today - timedelta(days=today.weekday())}',
                    title=f'账户可用资金不够付 {DUE_DAYS} 天内的支出',
                    reason=f'按现金流预测，到 {week["end_date"]} 要付的钱超过账户余额（不含还没到账的回款）。',
                    facts=(
                        ('账户可用资金', f'{funds}（截至 {report["opening_cash"]["as_of"]}）'),
                        ('已逾期应付和待退款', _money(late)),
                        (f'{DUE_DAYS} 天内预计支出（含工资和固定费用估算）', _money(coming)),
                        ('缺口', _money(short)),
                    ),
                    link='/finance?section=cashflow',
                    urgent=True,
                ),
            )
    return rows


def _by_hand():
    return bank_suggest.by_hand()


def _window(candidates, today):
    # 同日稳定，防止多轮取证因重复随机抽取产生不同结果。周末沿用周五，工作日依次轮转。
    rows = candidates.order_by('pk')
    batches = max(1, (rows.count() + BANK_LIMIT - 1) // BANK_LIMIT)
    workday = (today.toordinal() - 1) // 7 * 5 + min(today.weekday(), 4)
    start = workday % batches * BANK_LIMIT
    return rows[start : start + BANK_LIMIT]


def _settled_bank(today):
    """银行已经收付、系统里只对得上一笔款项（或唯一内部互转/费用/非经营往来）的流水。"""
    context = bank_suggest.Context()
    rows, seen_transfers = [], set()
    banks = _window(
        with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False))
        .filter(net_remaining__gt=0)
        .exclude(_by_hand()),
        today,
    )
    context.prepare_payments(banks)
    for bank in banks:
        found = bank_suggest.suggest(bank, context)
        if not (found and found['action'] and found['sure']):
            continue
        if found['action'] == 'internal_transfer':
            pair = frozenset((bank.pk, found['target']))
            if pair in seen_transfers:
                continue
            seen_transfers.add(pair)
        payload = {'bank': bank.pk, 'action': found['action'], 'label': found['label']}
        payload['plan'] = bank_suggest.plan_id(found, bank.net_remaining)
        if found['action'] == 'internal_transfer':
            payload['counterpart'] = found['target']
        rows.append(
            Suggestion(
                kind='bank_history',
                key=f'bank:{bank.pk}',
                title=f'{bank.date} {bank.counterparty or "无户名"} {"到账" if bank.amount > 0 else "付款"} {_money(abs(bank.amount))}',
                reason=f'{found["label"]}。{found["basis"]}。',
                facts=(('流水号', bank.reference), ('账户', bank.account)),
                link='/finance?section=bank',
                payload=payload,
            )
        )
    return sorted(rows, key=lambda row: row.payload['bank'])


def _settled_bills(today):
    """承兑汇票已经收付、系统里只有一种对法的票据。"""
    context = bank_suggest.Context()
    rows = []
    candidates = _window(
        bills.with_remaining(AcceptanceBill.objects.filter(void_reason=''))
        .filter(net_remaining__gt=0)
        .exclude(bill_suggest.by_hand()),
        today,
    )
    registered = bill_suggest.prepare_payments(candidates)
    for bill in candidates:
        found = bill_suggest.suggest(bill, context, prepared=registered)
        if not (found and found['action'] and found['sure']):
            continue
        direction = '收票' if bill.direction == AcceptanceBill.Direction.IN else '付票'
        rows.append(
            Suggestion(
                kind='bill_history',
                key=f'bill:{bill.pk}',
                title=f'{bill.trade_date} {bill.counterparty or "无对手方"} {direction} {_money(bill.amount)}',
                reason=f'{found["label"]}。{found["basis"]}。',
                facts=(('票据号', bill.bill_no), ('种类', bill.get_bill_type_display())),
                link='/finance?section=bills',
                payload={
                    'bill': bill.pk,
                    'action': found['action'],
                    'label': found['label'],
                    'plan': bank_suggest.plan_id(found, bill.net_remaining),
                },
            )
        )
    return sorted(rows, key=lambda row: row.payload['bill'])


def book(actor, key, payload):
    """按此刻的数据重新核对，还是同一种对法才入账。"""
    # 不先锁流水：原有入账按项目、款项、流水的顺序加锁并重新核对余额，先锁流水会和人工认领互相等待。
    bank = with_remaining(BankRecord.objects.all()).get(pk=payload['bank'])
    if BankRecord.objects.filter(pk=bank.pk).filter(_by_hand()).exists():
        raise ValidationError('这笔流水需要人工核对。')
    found = bank_suggest.suggest(bank)
    if (
        found
        and found['action'] == 'internal_transfer'
        and (
            found['target'] != payload.get('counterpart')
            or BankRecord.objects.filter(pk=found['target']).filter(_by_hand()).exists()
        )
    ):
        raise ValidationError('互转对方流水需要重新核对。')
    if not (
        found
        and found['sure']
        and (found['action'], found['label']) == (payload['action'], payload['label'])
        and payload.get('plan') == bank_suggest.plan_id(found, bank.net_remaining)
    ):
        raise ValidationError('这笔流水的对应关系有变化，请到银行流水核对。')
    matches = bank_suggest.apply(actor, key, bank, found, f'财务助手入账：{found["basis"]}'[:500])
    undo_hint = '撤销内部互转' if found['action'] == 'internal_transfer' else '解除匹配'
    result = (
        f'已核对 {len(matches)} 笔原收付款，没有新增收付款'
        if found['action'] == 'match_registered'
        else f'已入账：{found["label"]}'
    )
    return {
        'detail': f'{result}。有误可在银行流水里{undo_hint}，助手不会再动这一笔。',
        'matches': matches,
    }


def book_bill(actor, key, payload):
    """按此刻的数据重新核对承兑汇票，还是同一种对法才核销。"""
    bill = bills.with_remaining(AcceptanceBill.objects.all()).get(pk=payload['bill'])
    if AcceptanceBill.objects.filter(pk=bill.pk).filter(bill_suggest.by_hand()).exists():
        raise ValidationError('这张票据需要人工核对。')
    found = bill_suggest.suggest(bill)
    if not (
        found
        and found['sure']
        and (found['action'], found['label']) == (payload['action'], payload['label'])
        and payload.get('plan') == bank_suggest.plan_id(found, bill.net_remaining)
    ):
        raise ValidationError('这张票据的对应关系有变化，请到承兑汇票核对。')
    matches = bill_suggest.apply(actor, key, bill, found, f'财务助手核销：{found["basis"]}'[:500])
    return {
        'detail': f'已核销：{found["label"]}。有误可在承兑汇票里撤销票据核销，助手不会再动这一张。',
        'matches': matches,
    }


def _joint_history():
    """自动核对混合收付。财务看到每一笔来源和去向，整组一次确认。"""
    proposals = []
    used = set()
    for combo in smart_reconcile.combo_candidates()['ready']:
        used.update(item['id'] for item in combo['sources'] if item['kind'] == 'bank')
        direction = '到账' if combo['direction'] == 'in' else '已付'
        proposals.append(
            Suggestion(
                kind='joint_history',
                key=combo['key'],
                title=f'{combo["partner_name"]} · {direction} ¥{combo["total"]} 待联合核销',
                reason=f'{combo["basis"]}。请核对下列来源和去向，确认后整组核销。',
                facts=tuple(
                    [(f'来源 {n}', item['label']) for n, item in enumerate(combo['sources'], 1)]
                    + [
                        (f'去向 {n}', f'{item["label"]} · ¥{item["amount"]}')
                        for n, item in enumerate(combo['targets'], 1)
                    ]
                ),
                link='/finance?section=bank',
                payload={'key': combo['key'], 'plan': fingerprint(combo)},
            )
        )
    return proposals, used


def book_joint(actor, key, payload):
    require_role(actor, FINANCE)
    combo = next(
        (group for group in smart_reconcile.combo_candidates()['ready'] if group['key'] == payload.get('key')), None
    )
    if not combo or fingerprint(combo) != payload.get('plan'):
        raise ValidationError('联合核销的来源或对应款项已变动，请重新核对。')
    result = smart_reconcile._execute_combo(actor, key, combo, '财务助手联合核销：' + combo['basis'][:450])
    return {**result, 'detail': f'已核销 {combo["partner_name"]} 的流水及票据合计 ¥{combo["total"]}。'}


def _unclaimed_bank(today, settled=()):
    cutoff = today - timedelta(days=UNCLAIMED_DAYS)
    groups = defaultdict(list)
    for pk, name, amount, left, day in (
        with_remaining(BankRecord.objects.filter(void_reason=''))
        .filter(net_remaining__gt=0, date__lte=cutoff)
        .exclude(pk__in=settled)
        .order_by('date', 'pk')
        .values_list('pk', 'counterparty', 'amount', 'net_remaining', 'date')
    ):
        groups[(name, amount > 0)].append((day, left, pk))
    context = bank_suggest.Context()
    rows = []
    for (name, incoming), items in sorted(groups.items(), key=lambda pair: (pair[1][0][0], pair[0]))[:LIMIT]:
        first = items[0][0]
        total = sum((left for _, left, _ in items), ZERO)
        word = '到账' if incoming else '付款'
        partner, basis = context.partner_for(name, incoming)
        hint = f'{basis}，可以到银行流水里按建议认领。' if partner else '户名没对上往来单位，需要人工确认是哪笔业务。'
        rows.append(
            Suggestion(
                kind='unclaimed_bank',
                # 户名可能很长，取摘要当标识。
                key=f'{"in" if incoming else "out"}:'
                + hashlib.sha256(bank_suggest.normalize(name).encode()).hexdigest()[:32],
                title=f'{name or "无户名"} 的{word}还没认领',
                reason=f'{len(items)} 笔超过 {UNCLAIMED_DAYS} 天没认领，最早 {first}。{hint}',
                facts=_more(
                    [('未认领合计', _money(total)), *((str(day), _money(left)) for day, left, _ in items[:FACT_ROWS])],
                    len(items),
                ),
                link='/finance?section=bank',
                urgent=(today - first).days >= 30,
                members=tuple(str(pk) for _, _, pk in items),
            )
        )
    return rows


def _missing_invoices(today, projects, *, facts_now=None, approvals=None, pending=()):
    """收货超过 30 天仍没收到发票；发票先抵最早的收货。"""
    if facts_now is None:
        facts_now = monthly.purchase_facts(f'{today:%Y-%m}')
    open_orders = {pk: facts['invoiced'] for pk, facts in facts_now.items() if facts['uninvoiced'] > ZERO}
    if not open_orders:
        return []
    orders = {
        order.pk: order
        for order in PurchaseOrder.objects.filter(pk__in=open_orders, project__in=projects).select_related('supplier')
    }
    # 月结的先对账再开票：还没对账的不向供应商要票。
    suppliers = {order.supplier_id for order in orders.values() if order.monthly_settled}
    if approvals is None:
        approvals = monthly.confirmed_batch(suppliers)
    checked = {supplier: {pk for _, shares in approvals[supplier] for pk in shares} for supplier in suppliers}
    orders = {
        pk: order for pk, order in orders.items() if not order.monthly_settled or pk in checked[order.supplier_id]
    }
    receipts, credits = defaultdict(list), defaultdict(lambda: ZERO)
    for pk, source, move, kind, day, value, credit in (
        StockMove.objects.filter(
            Q(kind='receipt') | Q(kind__in=RECEIPT_CREDIT_KINDS), purchase_line__purchase_id__in=orders
        )
        .annotate(day=Coalesce('received_date', TruncDate('created_at')))
        .order_by('day', 'pk')
        .values_list('purchase_line__purchase_id', 'source_id', 'pk', 'kind', 'day', 'value', 'supplier_credit')
    ):
        if kind == 'receipt':
            receipts[pk].append((move, day, value))
        else:
            credits[source] += credit
    cutoff = today - timedelta(days=INVOICE_WAIT_DAYS)
    groups = defaultdict(list)
    for pk, order in orders.items():
        covered, waiting, first = open_orders[pk], ZERO, None
        for move, day, value in receipts[pk]:
            net = max(ZERO, value - credits[move])
            used = min(covered, net)
            covered -= used
            if net > used and day <= cutoff:
                waiting += net - used
                first = first or day
        if first:
            groups[order.supplier].append((first, order, waiting))
    rows = []
    ordered = sorted(groups.items(), key=lambda pair: (min(item[0] for item in pair[1]), pair[0].pk))
    for supplier, items in ordered[:LIMIT]:
        items.sort(key=lambda item: (item[0], item[1].pk))
        first = items[0][0]
        total = sum((item[2] for item in items), ZERO)
        message = '\n'.join(
            [
                f'您好，{supplier.name}：',
                '以下订单的货物我们已经收到，但还没收到发票：',
                *(f'- 订单 {order.code}，{day} 收货，未开票金额 {_money(amount)}' for day, order, amount in items),
                '麻烦尽快开具并寄给我们。如果已经寄出，请告知发票号码。谢谢！',
            ]
        )
        needs_review = supplier.pk in pending
        facts = [('未收发票合计', _money(total))]
        facts += [(f'{order.code}（{day} 收货）', _money(amount)) for day, order, amount in items[:FACT_ROWS]]
        rows.append(
            Suggestion(
                kind='missing_invoice',
                key=f'supplier:{supplier.pk}',
                title=f'{supplier.name} 的发票待核对' if needs_review else f'{supplier.name} 的发票还没收到',
                reason='存在已登记但未关联的进项票，请先核对原单，暂缓催票。'
                if needs_review
                else f'收货超过 {INVOICE_WAIT_DAYS} 天未开票，最早 {first} 收货。',
                facts=_more(facts, len(items)),
                link='/finance?section=invoices',
                message='' if needs_review else message,
                urgent=needs_review or (today - first).days >= 60,
                payload={'risk': 'pending_invoice'} if needs_review else {},
                members=tuple(str(order.pk) for _, order, _ in items),
            )
        )
    return rows


def _differences(user, today, projects):
    rows = []
    drafts = (
        Reconciliation.objects.filter(status='draft', entry__project__in=projects)
        .select_related('entry__project__customer', 'entry__purchase__supplier')
        .order_by('pk')
    )
    for statement in drafts:
        if 'balance' not in statement.snapshot or not difference(statement):
            continue
        entry = statement.entry
        partner = entry.purchase.supplier.name if entry.purchase_id else entry.project.customer_name
        rows.append(
            Suggestion(
                kind='reconciliation_diff',
                key=f'statement:{statement.pk}',
                title=f'对账单 {statement.code} 和对方金额对不上',
                reason=f'{partner or entry.project.name} 填报的余额与系统不一致，请核对收货、发票和收付款后再确认。',
                facts=(
                    ('系统余额', _money(Decimal(statement.snapshot['balance']))),
                    ('对方余额', _money(statement.counterparty_balance)),
                    ('差额', _money(difference(statement))),
                ),
                link='/finance?section=reconciliations',
                urgent=True,
            )
        )
        if len(rows) == LIMIT:
            return rows
    last_month = f'{date(today.year, today.month, 1) - timedelta(days=1):%Y-%m}'
    for row in monthly.overview(user, last_month)['rows']:
        if row['status'] != 'changed':
            continue
        rows.append(
            Suggestion(
                kind='reconciliation_diff',
                key=f'monthly:{row["supplier"]}:{row["kind"]}:{last_month}',
                title=f'{row["supplier_name"]} {last_month} {row["kind_label"]}对账后又有变动',
                reason='对账之后收退货、付款或发票变了，要请采购重新对账，之后才能按月结确认。',
                facts=(('当前期末余额', _money(Decimal(row['closing']))), ('对账人', row['confirmed_by'])),
                link=f'/purchases?section=monthly&month={last_month}',
            )
        )
    return rows[:LIMIT]


def _unlinked(user, waiting=None, approvals=None, billing=None):
    # 含启用规则前登记的历史发票。只生成可核对的关联清单，不在后台过账。
    from .. import invoice_funds, invoices

    if waiting == []:
        return
    report = invoices.match_suggestions(user, waiting=waiting, checked=approvals, billing=billing, include_review=False)
    groups = defaultdict(list)
    partners = {inv.pk: inv.partner_id for inv in waiting} if waiting is not None else {}
    for row in report['results']:
        groups[row['direction'], partners.get(row['invoice'], row['invoice'])].append(row)
    for (direction, partner_id), rows in groups.items():
        # 同单位按日期顺序逐批核对，前批占用的额度不得提前交给后批确认。
        batch = rows[:10]
        facts = []
        for row in batch:
            facts.append((row['invoice_number'], f'{row["invoice_date"]} · ¥{row["amount"]} · {row["basis"]}'))
            if row.get('parts'):
                facts.extend(('分摊', part) for part in row['parts'])
            else:
                facts.append(
                    (
                        '关联到',
                        ' · '.join(filter(None, [row['target_code'], row['target_name'], row.get('entry_title')])),
                    )
                )
        more = f' 另有 {len(rows) - len(batch)} 张将在下次巡检时重新核对。' if len(rows) > len(batch) else ''
        yield Suggestion(
            kind='invoice_link',
            key=f'link:{direction}:{partner_id}:{batch[0]["invoice"]}',
            title=f'{batch[0]["partner_name"]} · {len(batch)} 张{batch[0]["direction_label"]}待关联',
            reason='请逐笔核对票号、去向和金额。确认后只关联原单，不新增收付款或费用。' + more,
            facts=tuple(facts),
            link='/finance?section=invoices',
            payload={'links': [invoices.suggested_link(row) for row in batch], 'only_unlinked': True},
            members=tuple(str(row['invoice']) for row in batch),
        )
    rows = report['unmatched']
    if rows:
        yield Suggestion(
            kind='invoice_review',
            key='invoice:unmatched',
            title=f'{len(rows)} 张未关联发票需人工查找对应单据',
            reason=invoice_funds.summary(rows)
            + '可对助手说“用 AI 匹配发票”。请核对原单及已付记录，关联发票无需再次付款。',
            facts=tuple(
                (
                    row['invoice_number'],
                    ' · '.join(filter(None, [row['reason'] or '请核对销售合同', row.get('funds', {}).get('label')])),
                )
                for row in rows[:10]
            ),
            link='/finance?section=invoices',
            members=tuple(str(row['invoice']) for row in rows),
        )


def link_history(actor, key, payload):
    from .. import invoices

    result = invoices.link_invoices(actor, key, payload)
    return {'detail': f'已关联 {result["count"]} 张原发票，没有新增收付款或费用。', **result}


def collect(user, today, desk=None):
    if not has_role(user, FINANCE):
        return []
    projects = projects_for(user, Project.objects.all(), FINANCE)
    from .. import invoice_claims, invoices

    sources = invoices.expense_sources()
    issues = []
    paid = invoice_claims.paid_review(sources, issues=issues)
    waiting = invoices.waiting_rows(sources=sources, paid=paid)
    conflicts = [item for item in paid.values() if item['conflict']]
    claim_reviews = []
    if issues:
        claim_reviews.append(
            Suggestion(
                kind='invoice_review',
                key='invoice:claim-gaps',
                title=f'{len(issues)} 张已核付报销单的进项票未核齐',
                reason='请到发票台账的自动匹配中核对缺票、附件及单票金额。未核齐的整组不自动归单。',
                facts=tuple((r['claim'], r['reason']) for r in issues[:10]),
                link='/finance?section=invoices',
                members=tuple(r['claim'] + ':' + r['reason'] + ':' + str(len(r['missing'])) for r in issues),
            )
        )
    if conflicts:
        claim_reviews.append(
            Suggestion(
                kind='invoice_review',
                key='invoice:paid-claims',
                title=f'{len(conflicts)} 张已核付报销票另有采购或费用记录',
                reason='请到发票台账的自动匹配中核实原始凭证，避免重复记账。系统没有冲销任何记录。',
                facts=tuple((r['invoice_number'], f'报销单 {r["claim"]} · ¥{r["amount"]}') for r in conflicts[:10]),
                link='/finance?section=invoices',
                members=tuple(str(r['invoice']) for r in conflicts),
            )
        )
    facts = monthly.purchase_facts(f'{today:%Y-%m}')
    suppliers = {row['supplier'] for row in facts.values() if row['uninvoiced'] > ZERO}
    pending = {row.partner_id for row in waiting if row.direction == 'input'}
    suppliers.update(pending)
    billing = {}
    approvals = monthly.confirmed_batch(
        suppliers, current=facts if today == timezone.localdate() else None, billing=billing
    )
    settled = _settled_bank(today)
    settled_bills = _settled_bills(today)
    joint, combined_ids = _joint_history()
    settled_ids = [
        bank_id for row in settled for bank_id in (row.payload['bank'], row.payload.get('counterpart')) if bank_id
    ]
    return [
        *settled,
        *settled_bills,
        *joint,
        *_overdue_receivables(user, today, projects),
        *_payables(user, today, projects),
        *_unclaimed_bank(today, set(settled_ids) | combined_ids),
        *_missing_invoices(today, projects, facts_now=facts, approvals=approvals, pending=pending),
        *_unlinked(user, waiting, approvals, billing),
        *claim_reviews,
        *_differences(user, today, projects),
    ]


AGENT = Agent(
    name='finance',
    label='财务助手',
    about='直接办：银行流水与承兑汇票中只有一种对法的确定记录自动入账（含收付款认领/核销、内部互转、工资代发与代缴、公司费用、银行手续费与结息）。流水与承兑合付的自动核对整组，存量发票按单位准备关联清单，均由财务确认。留给人：新的付款和催款、存在疑点或对不准的流水、缺发票、对账差异。',
    roles=('finance',),
    kinds={
        'bank_history': '流水入账',
        'bill_history': '票据核销',
        'joint_history': '流水与票据联合核销',
        'overdue_receivable': '逾期应收',
        'cash_gap': '资金缺口',
        'payable_due': '到期应付',
        'unclaimed_bank': '未认领流水',
        'missing_invoice': '缺发票',
        'invoice_link': '批量关联原发票',
        'invoice_review': '发票关联复核',
        'reconciliation_diff': '对账差异',
    },
    collect=collect,
    apply={'bank_history': book, 'bill_history': book_bill, 'joint_history': book_joint, 'invoice_link': link_history},
    manual_apply=frozenset({'joint_history', 'invoice_link'}),
)
