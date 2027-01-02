"""按财务可读原账交叉核对。相同户名和金额不代表同一笔业务。"""

import re
from collections import Counter, defaultdict

from django.db.models import Count

from apps.core.permissions import FINANCE, require_role

from ..models import BankMatch, BankRecord, Invoice, InvoiceAllocation, Payment
from . import invoice_claims
from .invoice_matching import mentions
from .purchase_contract import fingerprint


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


def _proof(inv, payment, bank, link, target, hint):
    """一张数电票、一笔全额核销和原单。回单流水号本身不是发票号。"""
    entry = payment.entry
    number = inv.invoice_number
    if (
        not invoice_claims.full(number)
        or hint.get('days', 91) > 90
        or abs((payment.date - inv.invoice_date).days) > 90
        or hint.get('has_expense')
        or bank.net_remaining != 0
        or link.payment_id != payment.pk
        or link.amount != inv.amount
        or (bank.project_id and bank.project_id != entry.project_id)
        or (inv.project_id and inv.project_id != entry.project_id)
        or entry.amount - entry.credit_amount != inv.amount
    ):
        return {}
    texts = (bank.reason, payment.reference, payment.reason)
    marked = rf'\s*(?:数电票|发票)(?:号(?:码)?)?\s*[:：#]?\s*{number}\s*'
    if not any(re.fullmatch(marked, text) for text in texts):
        return {}
    # 多票、冲红和更正等带有其他指示的原始凭证要人工看。
    for text in texts:
        if re.search('作废|撤销|退[款票]|红冲|冲红|更正|重开|冲销|错票|无效', text):
            return {}
        if any(value != number for value in re.findall(r'[0-9]{20,}', text)):
            return {}
    return {
        'entry': entry.pk,
        'project': entry.project_id,
        'match': link.pk,
        'digest': fingerprint(
            [
                inv.pk,
                target,
                entry.pk,
                entry.project_id,
                bank.pk,
                link.pk,
                payment.pk,
                bank.date,
                payment.date,
                bank.account,
                bank.reference,
                texts,
                inv.amount,
            ]
        ),
    }


def lock_origins(hints):
    """按业务服务相同顺序批量锁住原收付款、流水，随后必须重读凭证。"""
    settled = [hint for hint in hints if hint.get('settled')]
    if not settled:
        return False
    for model, field in ((Payment, 'payment'), (BankRecord, 'bank')):
        ids = [hint[field] for hint in settled]
        list(model.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    return True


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


def _trace(inv, hint, links, invoiced):
    """部分或多笔核销只追溯实际有效的分配。不能从流水剩余推断应付或发票分摊。"""
    if not links or (len(links) == 1 and links[0].amount == inv.amount):
        return
    parts = []
    for link in links:
        entry = link.payment.entry
        project = entry.project
        order = entry.purchase if entry.kind == 'payable' else getattr(project, 'sale', None)
        parts.append(
            {
                'payment': link.payment_id,
                'date': str(link.payment.date),
                'match': link.pk,
                'entry': entry.pk,
                'amount': f'{link.amount:.2f}',
                'order': order.code if order and not order.is_deleted else '',
                'project': project.code,
                'has_invoice': entry.pk in invoiced,
            }
        )
    applied = sum(link.amount for link in links)
    used = sum(part['has_invoice'] for part in parts)
    hint.update(applied=f'{applied:.2f}', distributions=parts)
    hint['label'] += f'，已分配至 {len(parts)} 笔收付款共 ¥{applied:.2f}'
    if used:
        hint['label'] += f'，其中 {used} 笔原款项已有关联发票'


def index(user, rows):
    """双向查重包含已归单发票、已用完流水及本次筛选范围以外的记录。"""
    require_role(user, FINANCE)
    return _index(rows)


def _index(rows):
    from . import banking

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
            'date', 'counterparty', 'amount', 'project_id', 'reason', 'account', 'reference'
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
    singles = [
        banks[0].pk for banks in grouped.values() if len(banks) == 1 and banks[0].net_remaining < abs(banks[0].amount)
    ]
    live = (
        BankMatch.objects.filter(
            bank_id__in=singles,
            payment__isnull=False,
            reversal=None,
            reversal_of=None,
            amount__gt=0,
            payment__is_deleted=False,
            payment__reversal=None,
            payment__reversal_of=None,
            payment__amount__gt=0,
            payment__entry__cancelled=False,
            payment__entry__is_deleted=False,
        )
        .select_related('payment__entry__purchase', 'payment__entry__project__sale')
        .order_by('pk')
    )
    links = defaultdict(list)
    for link in live:
        links[link.bank_id].append(link)

    entry_ids = {link.payment.entry_id for group in links.values() for link in group}
    invoiced = set(Invoice.objects.filter(entry_id__in=entry_ids, void_reason='').values_list('entry_id', flat=True))
    invoiced.update(
        InvoiceAllocation.objects.filter(
            entry_id__in=entry_ids, invoice__void_reason='', invoice__is_deleted=False
        ).values_list('entry_id', flat=True)
    )

    def multiple(query, field):
        return set(query.order_by().values(field).annotate(n=Count('pk')).filter(n__gt=1).values_list(field, flat=True))

    payment_ids = [link.payment_id for values in links.values() for link in values]
    split = multiple(
        BankMatch.objects.filter(payment_id__in=payment_ids, reversal=None, reversal_of=None), 'payment_id'
    )
    shared = multiple(
        Payment.objects.filter(
            entry_id__in=Payment.objects.filter(pk__in=payment_ids).values('entry_id'), reversal=None, reversal_of=None
        ),
        'entry_id',
    )
    repeated = multiple(
        Invoice.objects.filter(
            void_reason='',
            invoice_number__in=[
                inv.invoice_number for inv in rows if payment_ids and invoice_claims.full(inv.invoice_number)
            ],
        ),
        'invoice_number',
    )
    for inv in rows:
        key = keys.get(inv.pk)
        if not key:
            continue
        hint = _bank_hint(inv, grouped[key], counts[key], expenses) if grouped[key] else {}
        if any(bank.pk in expenses for bank in grouped[key]):
            hint['has_expense'] = True
        related = links.get(hint.get('bank'), [])
        _trace(inv, hint, related, invoiced)
        matches = payments[inv.direction, inv.partner_id, inv.amount]
        number = inv.invoice_number.strip()
        if len(number) >= 8 and counts[key] == 1 and len(matches) == 1:
            payment, target = matches[0]
            if (not inv.project_id or inv.project_id == payment.entry.project_id) and (
                mentions(payment.reference, number) or mentions(payment.reason, number)
            ):
                hint.update(payment=payment.pk, payment_date=str(payment.date), target=target)
            if (
                len(related) == 1
                and number not in repeated
                and payment.pk not in split
                and payment.entry_id not in shared
                and (proof := _proof(inv, payment, grouped[key][0], related[0], target, hint))
            ):
                hint.update(payment=payment.pk, payment_date=str(payment.date), target=target, settled=proof)
                hint['label'] += '，完整数电票号与原收付款核销记录一致'
        if hint:
            result.setdefault(inv.pk, {}).update(hint)
    return result


def link_guards(rows):
    # 采购复核触发归单时只向业务服务提供拦截标志和原单约束，不能回传财务明细。
    return {
        pk: {
            **{key: item[key] for key in ('claim', 'has_expense', 'payment', 'target') if key in item},
            'distributions': bool(item.get('distributions')),
        }
        for pk, item in _index(rows).items()
    }


def hold_reason(hint, rule_hit):
    if hint.get('claim'):
        return f'报销单 {hint["claim"]} 已有相同票号，请核对原件，勿重复转费用。'
    if hint.get('has_expense'):
        return '同额流水已关联费用，请核对原凭证，避免重复记账。'
    if hint.get('distributions'):
        return '同额流水已有部分或多笔分配，请财务核对原收付款和已有发票，不要按流水余额补付款。'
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
    traced = sum(bool(row.get('funds', {}).get('distributions')) for row in rows)
    return (
        '同户名、同方向、同额流水线索（按发票计）：'
        + '、'.join(f'{label} {n} 张' for label, n in counts.most_common())
        + '。仅供核对，不代表已付款或已收款。'
        + (f'其中 {traced} 张有部分或多笔分配，请先核对原收付款。' if traced else '')
    )
