"""进项票与报销原件共用一条核对路径，已核付的费用只读复用。"""

import hashlib
import re
from collections import defaultdict
from decimal import Decimal

from django.db import connection
from django.db.models import F, Q

from apps.core.api import Conflict

from ..models import CompanyExpense, Document, ExpenseClaim, Invoice
from . import paper_reading


def full(number):
    return bool(re.fullmatch('[0-9]{20}', number or ''))


def numbers(claim):
    return paper_reading.claim_numbers(claim.ticket_numbers, claim.detail)


def lock(numbers):
    # 跨目录合报时短票号也要互斥。核付和进项票归属仍只按完整票号自动判断。
    keys = {
        int.from_bytes(hashlib.sha256(f'lean-expense-ticket:{n}'.encode()).digest()[:8], signed=True)
        for n in numbers
        if re.fullmatch('[0-9]{8,20}', n or '')
    }
    with connection.cursor() as cursor:
        for key in sorted(keys):
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [key])


def active(wanted, *, paid_only=False):
    if not wanted:
        return {}
    states = ['paid'] if paid_only else ['submitted', 'approved', 'paid']
    # 兼容旧报销明细里的票号。先在数据库按标记缩小范围，再按完整号码比较。
    candidates = (
        ExpenseClaim.objects.filter(status__in=states)
        .filter(Q(ticket_numbers__overlap=list(wanted)) | Q(detail__contains='发票号') | Q(detail__contains='票号'))
        .select_related('entry', 'company_expense')
    )
    by_number = defaultdict(list)
    for claim in candidates:
        for n in numbers(claim) & wanted:
            by_number[n].append(claim)
    return by_number


def holds(rows):
    """仅供财务归单和写入检查使用。短票号缺少代码，仅同日同额时留待复核。"""
    rows = [i for i in rows if i.direction == 'input' and re.fullmatch('[0-9]{8,20}', i.invoice_number)]
    by_number = active({i.invoice_number for i in rows})
    found = {}
    for inv in rows:
        claims = by_number.get(inv.invoice_number, [])
        if not full(inv.invoice_number):
            claims = [c for c in claims if c.expense_date == inv.invoice_date and c.amount == inv.amount]
        if claims:
            found[inv.pk] = '、'.join(c.code for c in claims[:3]) + (' 等' if len(claims) > 3 else '')
    return found


def _ledger(wanted):
    by_number = defaultdict(list)
    for inv in (
        Invoice.objects.filter(direction='input', void_reason='', invoice_number__in=wanted)
        .select_related('partner')
        .prefetch_related('allocations')
    ):
        by_number[inv.invoice_number].append(inv)
    return by_number


def _mismatch(claim, item, inv):
    if inv.project_id and inv.project_id != claim.project_id:
        return '项目不一致'
    if Decimal(item['amount']) != inv.amount:
        return '单票金额不一致'
    if item['date'] != inv.invoice_date.isoformat():
        return '开票日期不一致'
    if item.get('seller') and paper_reading._key(item['seller']) != paper_reading._key(inv.partner.name):
        return '销售方不一致'
    return ''


def _original_problem(claim, attached):
    if not attached:
        return '没有上传发票附件'
    if not claim.ticket_items:
        return '旧识别结果缺少原件依据，请人工核对'
    if len(claim.ticket_items) != len(claim.ticket_numbers) or (
        {item['number'] for item in claim.ticket_items} != set(claim.ticket_numbers)
        or numbers(claim) != set(claim.ticket_numbers)
    ):
        return '票号与识别原件不一致'
    required = {item['sha256'] for item in claim.ticket_items}
    if not required.issubset(attached):
        return '缺少识别时的发票原件，或附件已更换'
    return ''


def automatic_problem(claim):
    """已导入的票必须逐张吻合。还没录入进项台账不妨碍员工先报销。"""
    if problem := _original_problem(claim, set(claim.documents.values_list('sha256', flat=True))):
        return problem
    invoices = _ledger({n for n in claim.ticket_numbers if full(n)})
    for item in claim.ticket_items:
        matches = invoices.get(item['number'], [])
        if len(matches) > 1 or (matches and _mismatch(claim, item, matches[0])):
            return '原票与台账无法唯一核对，请财务复核'
    return ''


def _check_group(claim, invoices, claims, attached):
    expected = set(claim.ticket_numbers)
    if len(expected) != len(claim.ticket_numbers) or numbers(claim) != expected or not all(map(full, expected)):
        return '票号不完整或明细与原件不一致'
    if any(len(claims[n]) != 1 for n in expected):
        return '同一票号出现在多份报销单'
    if claim.ticket_items:
        if problem := _original_problem(claim, attached):
            return problem
        items = claim.ticket_items
    elif len(expected) == 1:
        # 兼容升级前的单票，旧系统只保留合计金额和报销日期。
        items = [
            {'number': claim.ticket_numbers[0], 'amount': claim.ticket_total, 'date': claim.expense_date.isoformat()}
        ]
    else:
        return '旧报销缺少逐票金额和日期，请核对原件'
    if any(not invoices[n] for n in expected):
        return '进项台账尚未收齐整组发票'
    if any(len(invoices[n]) != 1 for n in expected):
        return '同票号有多张有效进项票'
    for item in items:
        n = item['number']
        if reason := _mismatch(claim, item, invoices[n][0]):
            return f'{n} · {reason}'
    source = claim.entry if claim.project_id else claim.company_expense
    if not source or source.cancelled or source.amount != claim.amount:
        return '核付费用无效或金额已变化'
    if claim.project_id and (source.project_id != claim.project_id or source.kind != 'expense'):
        return '原项目费用与报销单不符'
    if sum(invoices[n][0].amount for n in expected) != claim.amount:
        return '整组票面合计与核付金额不一致'
    return ''


def paid_review(sources, *, issues=None):
    """同一报销单所有原票一起核对，任一不明不抵扣其余票。撤销核付即时失效。"""
    paid = (
        ExpenseClaim.objects.filter(status='paid', ticket_clean=True, ticket_total=F('amount'))
        .exclude(ticket_numbers=[])
        .select_related('entry', 'company_expense')
        .order_by('pk')
    )
    rows = list(paid)
    wanted = {n for claim in rows for n in claim.ticket_numbers if full(n)}
    if not wanted:
        return {}
    invoices = _ledger(wanted)
    if not invoices:
        return {}
    claims = active(wanted)
    attached = defaultdict(set)
    for pk, digest in Document.objects.filter(expense_claim_id__in=[c.pk for c in rows if c.ticket_items]).values_list(
        'expense_claim_id', 'sha256'
    ):
        attached[pk].add(digest)
    result = {}
    for claim in rows:
        if not any(invoices.get(n) for n in claim.ticket_numbers):
            continue
        reason = _check_group(claim, invoices, claims, attached[claim.pk])
        if reason:
            if issues is not None:
                missing = [n for n in claim.ticket_numbers if not invoices.get(n)]
                issues.append(
                    {'claim': claim.code, 'count': len(claim.ticket_numbers), 'missing': missing, 'reason': reason}
                )
            continue
        for number in claim.ticket_numbers:
            inv = invoices[number][0]
            other = bool(
                inv.pk in sources
                or '[已转公司费用' in inv.note
                or inv.purchase_id
                or inv.entry_id
                or inv.allocations.exists()
            )
            result[inv.pk] = {
                'invoice': inv.pk,
                'invoice_number': number,
                'invoice_date': str(inv.invoice_date),
                'partner_name': inv.partner.name,
                'amount': str(inv.amount),
                'claim': claim.code,
                'claim_count': len(claim.ticket_numbers),
                'claim_amount': str(claim.amount),
                'project_cost': bool(claim.project_id),
                'conflict': other,
            }
    return result


def posted(wanted):
    """有效进项票已归采购，或已从发票生成公司费用。只返回号码，不向报销人披露财务单据。"""
    from .invoices import expense_sources

    wanted = {n for n in wanted if full(n)}
    if not wanted:
        return set()
    rows = list(
        Invoice.objects.filter(direction='input', void_reason='', invoice_number__in=wanted).prefetch_related(
            'allocations'
        )
    )
    if not rows:
        return set()
    sources = expense_sources()
    cancelled = set(
        CompanyExpense.objects.filter(pk__in=[sources.get(i.pk) for i in rows], cancelled=True).values_list(
            'pk', flat=True
        )
    )
    return {
        i.invoice_number
        for i in rows
        if i.purchase_id
        or i.entry_id
        or i.allocations.exists()
        or ((i.pk in sources or '[已转公司费用' in i.note) and sources.get(i.pk) not in cancelled)
    }


def check_payment(claim):
    wanted = {n for n in numbers(claim) if full(n)}
    if not wanted:
        return
    # 与发票归单和转费用使用相同的发票行锁。尚未导入的票通过票号锁串行。
    list(
        Invoice.objects.select_for_update()
        .filter(direction='input', invoice_number__in=wanted, void_reason='')
        .order_by('pk')
        .values_list('pk', flat=True)
    )
    lock(wanted)
    if active(wanted, paid_only=True) or posted(wanted):
        raise Conflict('相同完整票号已核付、关联采购或转为费用，请核对原件，避免重复入账。')
