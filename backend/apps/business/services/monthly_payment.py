"""供应商月结付款：一次登记几种付款方式（转账、承兑、现金），分到当月已确认的各张对账单。

只登记财务已经付出去的钱，不发起付款。额度、对账是否仍有效、审付分离、重复登记和期间锁都由原有的
finance.pay / banking.batch_match / bills.batch_match 判断；这里只负责拆分，并保证整次登记要么全部成功要么全部不入账。
"""

import uuid
from decimal import Decimal

from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import FINANCE, require_role

from ..bank_codes import masked
from ..models import AcceptanceBill, BankAccount, BankRecord, Entry, Partner, Payment, Reconciliation
from . import bank_identity, banking, bill_identity, bills, boss_approval, finance, payment_terms, reconciliation
from .common import ZERO, event_date, fields, identity, lookup, number, text
from .monthly import bounds, lock_projects

METHODS = {
    'bank': '银行转账',
    'bank_acceptance': '银行承兑',
    'commercial_acceptance': '商业承兑',
    'cash': '现金',
    'other': '其他',
}
MAX_LINES = 20
RECENT = 100


def by_method(payments):
    """按付款方式汇总净付款；冲销行没有方式，算回原来那笔的方式里。"""
    totals = {}
    for method, original, amount in payments.values_list('method', 'reversal_of__method').annotate(total=Sum('amount')):
        name = original if original is not None else method
        totals[name] = totals.get(name, ZERO) + amount
    order = [*METHODS, *sorted(set(totals) - set(METHODS))]
    return [
        {'method': name, 'label': METHODS.get(name, '未注明方式'), 'amount': f'{totals[name]:.2f}'}
        for name in order
        if totals.get(name)
    ]


def _statements(supplier, month, kind=''):
    rows = Reconciliation.objects.filter(
        entry__purchase__supplier_id=supplier, settlement_month=month, kind='settlement', status='confirmed'
    )
    return rows.filter(entry__purchase__kind=kind) if kind else rows


def _due(entry, available):
    """按收货批次的到期日列出可付金额，合计不超过这张对账单还能付的额度。"""
    result = []
    for slot in payment_terms.schedule(entry):
        amount = min(slot['amount'], available)
        if amount > ZERO:
            result.append({'due_date': str(slot['due_date'] or ''), 'amount': f'{amount:.2f}'})
            available -= amount
    if available > ZERO:
        result.append({'due_date': '', 'amount': f'{available:.2f}'})
    return result


def options(user, supplier, month, kind=''):
    """kind 为空是标准件、非标件一起付。登记付款要用的资料：可付的对账单、还没核销的银行支出和付票、已付各方式合计。"""
    require_role(user, FINANCE)
    supplier = identity(supplier, 'supplier')
    bounds(month)
    partner = lookup(Partner, supplier, 'supplier')
    statements = list(
        reconciliation.with_snapshot_sources(_statements(supplier, month, kind))
        .select_related('entry__purchase', 'entry__project')
        .order_by('pk')
    )
    orders, blocked, projects = [], [], set()
    active = reconciliation.active_settlements({statement.entry_id for statement in statements})
    issues = reconciliation.settlement_issues(statements)
    for statement in statements:
        entry = statement.entry
        left = min(statement.approved_amount - reconciliation.used(statement), finance.balance(entry))
        if left <= ZERO:
            continue
        row = {
            'reconciliation': statement.pk,
            'code': statement.code,
            'purchase': entry.purchase_id,
            'purchase_code': entry.purchase.code,
            'project': entry.project_id,
            'project_name': entry.project.name,
            'available': f'{left:.2f}',
        }
        if entry.project.status == 'closed':
            blocked.append({**row, 'reason': '项目已结项，请先重新打开项目'})
        elif not reconciliation.current(statement):
            blocked.append({**row, 'reason': '对账后收退货、付款或发票有变动，请重新对账'})
        elif issue := issues.get(statement.pk):
            blocked.append({**row, 'available': '0.00', 'reason': issue})
        elif active.get(entry.pk) != statement:
            original = active.get(entry.pk)
            reason = (
                f'该应付已有结算依据 {original.code}（{original.settlement_month or "单笔"}），额度不重复累计'
                if original
                else '请刷新对账状态'
            )
            blocked.append({**row, 'available': '0.00', 'reason': reason})
        else:
            projects.add(entry.project_id)
            orders.append({**row, 'due': _due(entry, left)})
    banks = [
        {
            'id': bank.pk,
            'date': str(bank.date),
            'account': masked(bank.account),
            'reference': bank.reference,
            'project': bank.project_id,
            'remaining': f'{bank.net_remaining:.2f}',
        }
        for bank in banking.with_remaining(
            BankRecord.objects.filter(amount__lt=0, void_reason='', needs_review=False, counterparty=partner.name)
        )
        .filter(net_remaining__gt=0)
        .order_by('-date', '-pk')[:RECENT]
        if not bank.project_id or bank.project_id in projects
    ]
    notes = [
        {
            'id': bill.pk,
            'date': str(bill.trade_date),
            'method': bill.bill_type,
            'reference': bill.reference_code,
            'project': bill.project_id,
            'remaining': f'{bills.remaining(bill):.2f}',
        }
        for bill in bills.with_remaining(
            AcceptanceBill.objects.filter(
                direction=AcceptanceBill.Direction.OUT, void_reason='', counterparty=partner.name
            )
        ).order_by('-trade_date', '-pk')[:RECENT]
        if bills.remaining(bill) > ZERO and (not bill.project_id or bill.project_id in projects)
    ]
    paid = Payment.objects.filter(entry__purchase__supplier_id=supplier)
    on_statements = paid.filter(reconciliation__in=statements) | paid.filter(reversal_of__reconciliation__in=statements)
    # 超过总经理审批金额、还没批的，登记前就说明；已经付出去的流水和票据仍可核销。
    planned = [
        (statement.entry, boss_approval.spent(statement.entry) + Decimal(row['available']))
        for row in orders
        for statement in statements
        if statement.pk == row['reconciliation']
    ]
    missing = [] if boss_approval.is_boss(user) else boss_approval.missing(planned)
    # 已经用过的额度保留，尚未使用的额度只累计本月唯一有效依据。
    approved = sum(
        (s.approved_amount if active.get(s.entry_id) == s else reconciliation.used(s) for s in statements), ZERO
    )
    return {
        'supplier': supplier,
        'month': month,
        'approval_notice': boss_approval.why_not(missing) if missing else '',
        'approved': f'{approved:.2f}',
        'available': f'{sum((Decimal(row["available"]) for row in orders), ZERO):.2f}',
        'paid': by_method(on_statements),
        'orders': orders,
        'blocked': blocked,
        'banks': banks,
        'bills': notes,
        'accounts': [
            {'account': row.account, 'label': f'{row.alias or row.bank} {masked(row.account)}'.strip()}
            for row in BankAccount.objects.filter(is_active=True)
        ],
    }


def _lines(data):
    raw = data.get('payments')
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_LINES:
        raise ValidationError({'payments': f'请填写 1 至 {MAX_LINES} 笔付款。'})
    lines, chosen = [], set()
    for index, row in enumerate(raw):
        where = f'第 {index + 1} 笔付款'
        fields(row, {'method', 'amount', 'date', 'account', 'reference', 'bank', 'bill'})
        method = text(row, 'method', maximum=30)
        if method not in METHODS:
            raise ValidationError({'payments': f'{where}：请选择付款方式。'})
        line = {'method': method, 'amount': number(row.get('amount'), 'amount', positive=True), 'where': where}
        source = next((key for key in ('bank', 'bill') if row.get(key)), None)
        if source:
            if (source == 'bank') != (method == 'bank') or method in {'cash', 'other'}:
                raise ValidationError({'payments': f'{where}：所选流水或票据与付款方式不一致。'})
            line[source] = identity(row[source], source)
            if (source, line[source]) in chosen:
                raise ValidationError({'payments': f'{where}：同一笔流水或票据只能选一次。'})
            chosen.add((source, line[source]))
        else:
            line['date'] = event_date(row)
            line['account'] = text(row, 'account', default='', maximum=100)
            line['reference'] = text(row, 'reference', default='', maximum=100)
            if method == 'bank' and not (line['account'] and line['reference']):
                raise ValidationError({'payments': f'{where}：银行转账请填写付款账户和银行流水号。'})
            if method in bill_identity.METHODS and not line['reference']:
                raise ValidationError({'payments': f'{where}：承兑汇票请填写票据号码。'})
        lines.append(line)
    return lines


def _orders(data, supplier, month):
    raw = data.get('orders')
    if not isinstance(raw, list) or not raw or len(raw) > 200:
        raise ValidationError({'orders': '请填写本次付到哪些采购单。'})
    amounts = {}
    for row in raw:
        fields(row, {'reconciliation', 'amount'})
        pk = identity(row.get('reconciliation'), 'reconciliation')
        if pk in amounts:
            raise ValidationError({'orders': '采购单重复。'})
        amounts[pk] = number(row.get('amount'), 'amount', positive=True)
    found = {row.pk: row for row in _statements(supplier, month).select_related('entry').filter(pk__in=amounts)}
    if len(found) != len(amounts):
        raise Conflict('有采购单不在本月已确认的对账里，请刷新后重新填写。')
    # 保持页面上的顺序（按到期先后），各付款方式依次填入。
    return [{'statement': found[pk], 'left': amount} for pk, amount in amounts.items()]


def _load(lines):
    """锁住本次用到的全部票据和账户，再读流水、票据；顺序与单笔登记一致，避免互相等待。"""
    for line in lines:
        if 'bank' in line:
            line['source'] = lookup(BankRecord, line['bank'], 'bank')
        elif 'bill' in line:
            line['source'] = lookup(AcceptanceBill, line['bill'], 'bill')
    numbers = {
        bill_identity.number_of(line['source'].bill_no if 'bill' in line else line['reference'])
        for line in lines
        if 'bill' in line or line['method'] in bill_identity.METHODS
    }
    bank_identity.lock_accounts([f'acceptance-bill:{value}' for value in numbers])
    bank_identity.lock_accounts([line['source'].account if 'source' in line else line['account'] for line in lines])
    for line in lines:
        where = line['where']
        if 'source' in line:
            source = line['source']
            source.refresh_from_db()
            if 'bill' in line and source.bill_type != line['method']:
                raise ValidationError({'payments': f'{where}：所选票据是{source.get_bill_type_display()}。'})
            left = (banking if 'bank' in line else bills).remaining(source)
            if line['amount'] > left:
                raise Conflict(f'{where}：所选流水或票据只剩 {left:.2f} 元没有核销。')
            line['project'] = source.project_id
            continue
        line['project'] = None
        if line['method'] == 'bank':
            known = bank_identity.manual_context(line['account'], line['reference'], line['date'], incoming=False)[0]
            if known:
                raise Conflict(f'{where}：这笔银行流水已经在系统里，请改为从已有流水中选择，避免重复入账。')
        elif line['method'] in bill_identity.METHODS:
            known = AcceptanceBill.objects.filter(
                direction=AcceptanceBill.Direction.OUT,
                bill_no=bill_identity.number_of(line['reference']),
                void_reason='',
            )
            if any(line['reference'] in {bill.bill_no, bill.reference_code} for bill in known):
                raise Conflict(f'{where}：这张票据已经在系统里，请改为从已有票据中选择，避免重复入账。')


def _split(lines, orders):
    """把每笔付款依次填进各采购单。指定了项目的流水或票据只能付该项目，先分它们。"""
    for line in sorted(lines, key=lambda row: row['project'] is None):
        left, parts = line['amount'], []
        for order in orders:
            if left <= ZERO:
                break
            if order['left'] <= ZERO or line['project'] not in (None, order['statement'].entry.project_id):
                continue
            part = min(left, order['left'])
            order['left'] -= part
            left -= part
            parts.append((order['statement'], part))
        if left > ZERO:
            raise Conflict(f'{line["where"]}：所选流水或票据指定了项目，该项目的采购单本次分配不够 {left:.2f} 元。')
        line['parts'] = parts


def pay(actor, key, data):
    def execute(user):
        fields(data, {'supplier', 'month', 'payments', 'orders', 'reason'})
        supplier = identity(data.get('supplier'), 'supplier')
        month = text(data, 'month', maximum=7)
        bounds(month)
        reason = text(data, 'reason', default='') or f'{month} 月结付款'
        lines = _lines(data)
        lock_projects(supplier)
        orders = _orders(data, supplier, month)
        list(
            Entry.objects.select_for_update()
            .filter(pk__in=[order['statement'].entry_id for order in orders])
            .order_by('pk')
        )
        ids = [order['statement'].entry_id for order in orders]
        if len(ids) != len(set(ids)):
            raise Conflict('同一应付存在重复付款依据，请刷新并按采购单核对。')
        active = reconciliation.active_settlements(ids)
        for order in orders:
            statement = order['statement']
            if statement != active.get(statement.entry_id):
                raise Conflict('付款依据已失效或与原应付重复，请刷新核对。')
        total = sum((line['amount'] for line in lines), ZERO)
        planned = sum((order['left'] for order in orders), ZERO)
        if total != planned:
            raise Conflict(f'各种方式合计 {total:.2f} 元，分到采购单合计 {planned:.2f} 元，两边要相等。')
        _load(lines)
        _split(lines, orders)
        # 银行流水和票据是已经付出去的钱，不拦；手工登记的几张单合起来判断，不能拆小了绕过审批。
        manual = {}
        for line in lines:
            for statement, part in line['parts'] if 'source' not in line else ():
                paid = manual.get(statement.entry_id, (statement.entry, ZERO))[1]
                manual[statement.entry_id] = (statement.entry, paid + part)
        boss_approval.require_payment(
            user, [(entry, boss_approval.spent(entry) + part) for entry, part in manual.values()]
        )
        for index, line in enumerate(lines):

            def inner(name, index=index):
                return str(uuid.uuid5(uuid.NAMESPACE_URL, f'{user.pk}:{key}:monthly-pay:{index}:{name}'))

            if 'source' in line:
                items = [{'reconciliation': statement.pk, 'amount': str(part)} for statement, part in line['parts']]
                module = banking if 'bank' in line else bills
                module.batch_match(user, inner('match'), line['source'].pk, {'items': items, 'reason': reason})
                continue
            for statement, part in line['parts']:
                finance.pay(
                    user,
                    inner(statement.pk),
                    statement.entry_id,
                    {
                        'amount': str(part),
                        'date': str(line['date']),
                        'method': line['method'],
                        'account': line['account'],
                        'reference': line['reference'],
                        'reason': reason,
                        'reconciliation': statement.pk,
                    },
                )
        methods = {}
        for line in lines:
            methods[line['method']] = methods.get(line['method'], ZERO) + line['amount']
        result = {
            'paid_total': f'{total:.2f}',
            'methods': [
                {'method': name, 'label': METHODS[name], 'amount': f'{methods[name]:.2f}'}
                for name in METHODS
                if name in methods
            ],
            'orders': len(orders),
        }
        AuditLog.objects.create(
            actor=user,
            operation='supplier.monthly_pay',
            resource=f'supplier:{supplier}',
            detail={**result, 'month': month, 'reason': reason},
        )
        return result

    return perform(
        actor=actor,
        key=key,
        operation='supplier.monthly_pay',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
