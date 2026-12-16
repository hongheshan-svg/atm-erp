"""承兑汇票与手工收付款的同一票据识别，供手工登记、认领和批量核销共用。

票据号码全国唯一，不比对账户；收付款可能只填票据号码，也可能填「号码:子票区间」。
锁顺序：项目 / 款项 → 票据号码 → 承兑汇票行 → 银行账户。
"""

from apps.core.api import Conflict

from ..models import AcceptanceBill, BankMatch, BillMatch, Payment
from . import bank_identity
from .common import ZERO

METHODS = {AcceptanceBill.BillType.BANK, AcceptanceBill.BillType.COMMERCIAL}


def number_of(reference):
    return reference.split(':', 1)[0].strip()


def lock(reference):
    """同一票据号码的手工登记与认领、核销排队进行，后到的一方能看到前一方的结果。"""
    bank_identity.lock_accounts([f'acceptance-bill:{number_of(reference)}'])


def _unmatched(references, incoming):
    """同方向、未冲销、未关联任何票据或银行流水的手工登记；银承、商承选错也算同一张票。"""
    live = {'reversal_of__isnull': True, 'reversal__isnull': True}
    received = bank_identity.incoming_payments()
    return (
        Payment.objects.filter(received if incoming else ~received, method__in=METHODS, reference__in=references)
        .filter(**live)
        .exclude(pk__in=BillMatch.objects.filter(**live).values('payment'))
        .exclude(pk__in=BankMatch.objects.filter(payment__isnull=False, **live).values('payment'))
    )


def check_manual(entry, reference, amount, *, incoming):
    """手工登记承兑收付款：同一款项已登记过，或超过台账中该票据的待核销余额时拒绝。调用方须已 lock()。"""
    from .bills import remaining

    direction = AcceptanceBill.Direction.IN if incoming else AcceptanceBill.Direction.OUT
    same_number = AcceptanceBill.objects.filter(
        direction=direction, bill_no=number_of(reference), void_reason=''
    ).order_by('pk')
    bills = [bill for bill in same_number if reference in {bill.bill_no, bill.reference_code}]
    references = {reference} | {value for bill in bills for value in (bill.bill_no, bill.reference_code)}
    registered = _unmatched(references, incoming)
    if registered.filter(entry=entry).exists():
        raise Conflict(
            '此款项已登记同一票据号码的同方向收付款，请核对是否重复登记；'
            '确为另一张票据请核对票据号码，原登记有误请先冲销。'
        )
    if bills:
        pending = sum((abs(payment.amount) for payment in registered), ZERO)
        left = max(sum((remaining(bill) for bill in bills), ZERO) - pending, ZERO)
        if amount > left:
            raise Conflict(
                f'该承兑汇票尚未核销的金额只剩 {left:.2f} 元，不足以再登记 {amount:.2f} 元；'
                '请核对是否重复登记，台账中已有的票据请在“承兑汇票”中认领、核销或“匹配已有收付款”。'
            )


def check_claim(bill):
    """认领或核销会新增收付款：这张票据已手工登记过的，须先匹配，不能再记一笔。调用方须已 lock()。"""
    registered = (
        _unmatched({bill.bill_no, bill.reference_code}, bill.direction == AcceptanceBill.Direction.IN)
        .select_related('entry')
        .order_by('pk')
        .first()
    )
    if registered:
        raise Conflict(
            f'该承兑汇票已在款项“{registered.entry.title}”手工登记过收付款（流水ID {registered.pk}），'
            '请先用“匹配已有收付款”把该笔匹配到此票据；匹配后若仍有余额，可继续认领或核销。'
            '原登记有误请先冲销后再操作。'
        )
