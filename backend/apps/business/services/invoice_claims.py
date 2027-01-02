"""进项票与报销原件共用一条核对路径，已核付的费用只读复用。"""

import hashlib
import re
from collections import defaultdict

from django.db import connection
from django.db.models import F, Q

from apps.core.api import Conflict

from ..models import CompanyExpense, ExpenseClaim, Invoice
from . import paper_reading


def full(number):
    return bool(re.fullmatch('[0-9]{20}', number or ''))


def numbers(claim):
    return paper_reading.claim_numbers(claim.ticket_numbers, claim.detail)


def lock(numbers):
    # 核付两张不同报销单时可能尚无对应进项票可锁。按一致顺序串行核对完整票号。
    keys = {
        int.from_bytes(hashlib.sha256(f'lean-expense-ticket:{n}'.encode()).digest()[:8], signed=True)
        for n in numbers
        if full(n)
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


def paid_review(sources):
    """只认一票一单、原始识别签名核验通过、核付费用仍有效的完整电子票。撤销核付即时失效。"""
    paid = ExpenseClaim.objects.filter(
        status='paid', ticket_clean=True, ticket_numbers__len=1, ticket_total=F('amount')
    )
    wanted = {nums[0] for nums in paid.values_list('ticket_numbers', flat=True) if full(nums[0])}
    if not wanted:
        return {}
    claims = active(wanted)
    invoices = defaultdict(list)
    for inv in (
        Invoice.objects.filter(direction='input', void_reason='', invoice_number__in=wanted)
        .select_related('partner')
        .prefetch_related('allocations')
    ):
        invoices[inv.invoice_number].append(inv)
    result = {}
    for number, group in invoices.items():
        if len(group) != 1 or len(claims.get(number, [])) != 1:
            continue
        inv, claim = group[0], claims[number][0]
        if (
            claim.status != 'paid'
            or not claim.ticket_clean
            or claim.ticket_numbers != [number]
            or claim.ticket_total != inv.amount
            or claim.amount != inv.amount
            or claim.expense_date != inv.invoice_date
            or numbers(claim) != {number}
            or (inv.project_id and claim.project_id != inv.project_id)
        ):
            continue
        source = claim.entry if claim.project_id else claim.company_expense
        if not source or source.cancelled or source.amount != inv.amount:
            continue
        if claim.project_id and (source.project_id != claim.project_id or source.kind != 'expense'):
            continue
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
            'partner_name': inv.partner.name,
            'amount': str(inv.amount),
            'claim': claim.code,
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
