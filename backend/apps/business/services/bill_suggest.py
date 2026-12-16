"""承兑汇票自动匹配：收票对到客户合同的应收，付票对到供应商采购单已确认的对账单，规则与银行流水一致。

只给建议和标归属项目，不自动入账；确认时按最新数据重新计算，再走 bills 原有的认领、匹配、核销写入。
"""

import hashlib

from django.db.models import Q
from rest_framework.exceptions import APIException, ValidationError

from ..models import AcceptanceBill, BankMatch, BillMatch, Payment, Project
from . import banking, bills
from .bank_suggest import OPEN_PROJECTS, Context, _label, _message, by_partner
from .common import audit, identity, text


def _registered(bill, left):
    """已手工登记、尚未核销的同一张票据的收付款。"""
    live = {'reversal_of__isnull': True, 'reversal__isnull': True}
    payments = (
        Payment.objects.filter(method=bill.bill_type, reference__in={bill.bill_no, bill.reference_code}, **live)
        .filter(Q(account='') | Q(account=bill.account) if bill.account else Q())
        .exclude(pk__in=BillMatch.objects.filter(**live).values('payment'))
        .exclude(pk__in=BankMatch.objects.filter(payment__isnull=False, **live).values('payment'))
        .select_related('entry__project')
    )
    signed = left if bill.direction == AcceptanceBill.Direction.IN else -left
    return [
        payment
        for payment in payments
        if banking.cash_amount(payment) == signed
        and (not bill.project_id or payment.entry.project_id == bill.project_id)
    ]


def suggest(bill, ctx=None, *, registered=True):
    left = bills.remaining(bill)
    if bill.void_reason or left <= 0:
        return None
    ctx = ctx or Context()
    incoming = bill.direction == AcceptanceBill.Direction.IN
    found = _registered(bill, left) if registered else []
    if len(found) == 1:
        payment = found[0]
        return {
            'action': 'match',
            'project': payment.entry.project_id,
            'project_label': _label(payment.entry.project),
            'target': payment.pk,
            'label': f'匹配已登记的收付款：{payment.entry.title} · {left:.2f}',
            'basis': '已按同一票据号码登记收付款，金额一致',
            'exact': True,
            'sole_project': True,
        }
    partner, basis = ctx.partner_for(bill.counterparty, incoming)
    if partner is None:
        return None
    return by_partner(ctx, partner, basis, incoming, left, bill.project_id, f'{bill.note} {bill.business_type}')


def tag_project(user, bill, ctx=None):
    """登记或导入后，往来单位（或备注单号）只对应一个项目时直接标归属项目（只打标签，不动钱）。"""
    if bill.project_id:
        return
    found = suggest(bill, ctx, registered=False)
    # 仅凭金额从多个项目里猜中的不标：标了项目就不能再认领到别的项目，猜错会拦住财务。
    if (
        found
        and found['sole_project']
        and Project.objects.filter(pk=found['project'], status__in=OPEN_PROJECTS).exists()
    ):
        AcceptanceBill.objects.filter(pk=bill.pk, project__isnull=True).update(project_id=found['project'])
        bill.project_id = found['project']
        audit(user, 'bill.auto_project', bill, project=found['project'], basis=found['basis'])


def with_suggestions(queryset):
    ctx = Context()
    open_rows = queryset.filter(void_reason='', net_remaining__gt=0)
    return queryset.filter(pk__in=[bill.pk for bill in open_rows if suggest(bill, ctx)])


def confirm(actor, key, data):
    """逐条确认建议，各条互不影响。"""
    if not isinstance(data, dict) or set(data) - {'ids', 'reason'}:
        raise ValidationError('请提交要确认的承兑汇票和说明。')
    ids = data.get('ids')
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
        raise ValidationError({'ids': '请选择 1 至 200 张承兑汇票。'})
    reason = text(data, 'reason', default='') or '确认系统匹配建议'
    done, failed = [], []
    for bill_id in dict.fromkeys(identity(value, 'bill') for value in ids):
        bill = AcceptanceBill.objects.filter(pk=bill_id).first()
        # 前一条入账会改变款项余额，每条都用新的上下文重新计算。
        found = suggest(bill) if bill else None
        if not found or not found['action']:
            failed.append({'id': bill_id, 'reason': '已没有可直接确认的建议，请刷新后人工处理。'})
            continue
        inner = 'bill-suggest:' + hashlib.sha256(f'{key}:{bill_id}'.encode()).hexdigest()
        left = str(bills.remaining(bill))
        try:
            if found['action'] == 'match':
                bills.match(actor, inner, bill_id, {'payment': found['target'], 'reason': reason})
            elif found['action'] == 'allocate':
                body = {'entry': found['target'], 'amount': left, 'reason': reason}
                bills.match(actor, inner, bill_id, body, allocate=True)
            else:
                items = [{'reconciliation': found['target'], 'amount': left}]
                bills.batch_match(actor, inner, bill_id, {'items': items, 'reason': reason})
            done.append({'id': bill_id, 'label': found['label']})
        except APIException as exc:
            failed.append({'id': bill_id, 'reason': _message(exc.detail)})
    return {'count': len(done), 'done': done, 'failed': failed}
