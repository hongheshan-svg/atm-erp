"""按财务可读原账交叉核对。相同户名和金额不代表同一笔业务。"""

from collections import Counter, defaultdict

from apps.core.permissions import FINANCE, require_role

from ..models import BankMatch, BankRecord, Invoice, Payment
from . import invoice_claims
from .invoice_matching import mentions


def _key(direction, name, amount):
    return (name.strip(), amount if direction == 'output' else -amount)


def _payments(amounts):
    groups = defaultdict(list)
    payments = Payment.objects.filter(
        amount__in=amounts,
        amount__gt=0,
        reversal=None,
        reversal_of=None,
        entry__cancelled=False,
    ).select_related('entry__purchase', 'entry__project__sale')
    for item in payments:
        entry = item.entry
        if entry.kind == 'payable' and entry.purchase_id:
            groups['input', entry.purchase.supplier_id, item.amount].append((item, entry.purchase_id))
        elif entry.kind == 'receivable' and (sale := getattr(entry.project, 'sale', None)):
            groups['output', sale.customer_id, item.amount].append((item, sale.pk))
    return groups


def _bank_hint(inv, banks, count, expenses):
    hint = {'banks': len(banks), 'invoices': count}
    if count != 1 or len(banks) != 1:
        return {**hint, 'status': '多笔待核', 'label': f'{count} 张有效发票对应 {len(banks)} 笔同额流水，需核对原件'}
    bank = banks[0]
    if bank.project_id and inv.project_id and bank.project_id != inv.project_id:
        return {**hint, 'status': '项目不符', 'label': '同额流水项目不符，请核对原件'}
    balance = bank.net_remaining
    if not 0 <= balance <= inv.amount:
        return {**hint, 'status': '余额异常', 'label': '同额流水余额异常，请核对原件'}
    status = '未核销' if balance == inv.amount else '部分核销' if balance else '余额已用完'
    days = abs((inv.invoice_date - bank.date).days)
    label = f'{bank.date} · {status} · 流水剩余 ¥{balance:.2f} · 与开票日相差 {days} 天'
    if days > 90:
        label += '，注意跨期'
    if bank.pk in expenses:
        label += '，已关联费用，请核对原凭证'
    return {
        **hint,
        'status': status,
        'bank': bank.pk,
        'bank_date': str(bank.date),
        'remaining': f'{balance:.2f}',
        'days': days,
        'label': label,
        'has_expense': bank.pk in expenses,
    }


def index(user, rows):
    """双向查重包含已归单发票、已用完流水及本次筛选范围以外的记录。"""
    from . import banking

    require_role(user, FINANCE)
    claims = invoice_claims.holds(rows)
    result = {pk: {'claim': code} for pk, code in claims.items()}
    keys = {i.pk: _key(i.direction, i.partner.name, i.amount) for i in rows if i.amount > 0 and i.partner.name.strip()}
    if not keys:
        return result
    signed = {amount for _, amount in keys.values()}
    amounts = {abs(amount) for amount in signed}
    counts = Counter(
        _key(*r)
        for r in Invoice.objects.filter(amount__in=amounts, void_reason='').values_list(
            'direction', 'partner__name', 'amount'
        )
    )
    grouped = defaultdict(list)
    wanted = set(keys.values())
    for bank in banking.with_remaining(
        BankRecord.objects.filter(void_reason='', needs_review=False, amount__in=signed).only(
            'date', 'counterparty', 'amount', 'project_id'
        )
    ):
        key = (bank.counterparty.strip(), bank.amount)
        if key in wanted:
            grouped[key].append(bank)
    expenses = set(
        BankMatch.objects.filter(
            bank_id__in=[b.pk for group in grouped.values() for b in group],
            company_expense__cancelled=False,
            reversal=None,
            reversal_of=None,
            amount__gt=0,
        ).values_list('bank_id', flat=True)
    )
    payments = _payments(amounts)
    for inv in rows:
        key = keys.get(inv.pk)
        if not key:
            continue
        hint = _bank_hint(inv, grouped[key], counts[key], expenses) if grouped[key] else {}
        matches = payments[inv.direction, inv.partner_id, inv.amount]
        number = inv.invoice_number.strip()
        if len(number) >= 8 and counts[key] == 1 and len(matches) == 1:
            payment, target = matches[0]
            if (not inv.project_id or inv.project_id == payment.entry.project_id) and (
                mentions(payment.reference, number) or mentions(payment.reason, number)
            ):
                hint.update(payment=payment.pk, payment_date=str(payment.date), target=target)
        if hint:
            result.setdefault(inv.pk, {}).update(hint)
    return result


def hold_reason(hint, rule_hit):
    if hint.get('claim'):
        return f'报销单 {hint["claim"]} 已有相同票号，请核对原件，勿重复转费用。'
    if hint.get('has_expense'):
        return '同额流水已关联费用，请核对原凭证，避免重复记账。'
    if rule_hit and hint.get('payment') and hint['target'] != rule_hit.get('target'):
        return '原收付款指向其他单据，请核对原凭证。'
    return ''


def annotate(report, evidence):
    for row in report:
        if item := evidence.get(row['invoice']):
            row['funds'] = item


def summary(rows):
    counts = Counter(r['funds']['status'] for r in rows if r.get('funds', {}).get('status'))
    if not counts:
        return ''
    return (
        '同户名、同方向、同额流水线索（按发票计）：'
        + '、'.join(f'{label} {n} 张' for label, n in counts.most_common())
        + '。仅供核对，不代表已付款或已收款。'
    )
