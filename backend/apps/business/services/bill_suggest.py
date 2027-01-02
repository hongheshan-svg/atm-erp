"""承兑汇票自动匹配：收票对到客户合同的应收，付票对到供应商采购单已确认的对账单，规则与银行流水一致。

支持财务逐条确认建议，也支持对确定票据（sure=True）一键自动匹配和财务助手自动入账；写入走 bills 原有路径。
"""

import hashlib
from collections import defaultdict

from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import APIException, ValidationError

from ..models import AcceptanceBill, BankMatch, BillMatch, Payment, Project
from . import bank_suggest, banking, bill_identity, bills
from .bank_suggest import AUTO_LIMIT, OPEN_PROJECTS, Context, _label, by_partner, message
from .common import audit, identity, text


def by_hand():
    """人工撤销过核销的票据不自动入账，留给财务复核。"""
    return Q(pk__in=BillMatch.objects.filter(reversal_of__isnull=False, bill__isnull=False).values('bill'))


def _payments(filters):
    """已手工登记、尚未核销的同一张票据的收付款。"""
    live = {'reversal_of__isnull': True, 'reversal__isnull': True}
    return (
        Payment.objects.filter(**filters, **live)
        .exclude(pk__in=BillMatch.objects.filter(**live).values('payment'))
        .exclude(pk__in=BankMatch.objects.filter(payment__isnull=False, **live).values('payment'))
        .select_related('entry__project', 'entry__purchase', 'reconciliation')
    )


def prepare_payments(rows):
    index = defaultdict(list)
    for bill in rows:
        for ref in {bill.bill_no, bill.reference_code}:
            index[ref].append(bill)
    found = {bill.pk: [] for bill in rows}
    for payment in _payments({'method__in': bill_identity.METHODS, 'reference__in': index.keys()}):
        for bill in index.get(payment.reference, ()):
            if (banking.cash_amount(payment) > 0) == (bill.direction == AcceptanceBill.Direction.IN):
                found[bill.pk].append(payment)
    return found


def _registered(bill, left, payments):
    signed = left if bill.direction == AcceptanceBill.Direction.IN else -left
    return [
        payment
        for payment in payments
        if banking.cash_amount(payment) == signed
        and (not bill.project_id or payment.entry.project_id == bill.project_id)
    ]


def suggest(bill, ctx=None, *, registered=True, prepared=None):
    left = bills.remaining(bill) if prepared is None else bill.net_remaining
    if bill.void_reason or left <= 0:
        return None
    ctx = ctx or Context()
    incoming = bill.direction == AcceptanceBill.Direction.IN
    payments = (prepared if prepared is not None else prepare_payments([bill]))[bill.pk]
    if payments:
        # 同一号码可能有多个子区间或不同流转日期，裸票号不能随意选其中一张。
        siblings = AcceptanceBill.objects.filter(
            bill_no=bill.bill_no, direction=bill.direction, void_reason=''
        ).exclude(pk=bill.pk)
        if any(p.reference in {other.bill_no, other.reference_code} for other in siblings for p in payments):
            return None
        if len(payments) > 1:
            return bank_suggest.registered_group(bill, payments, left, ctx)
        if (
            not registered
            or payments[0].method != bill.bill_type
            or (bill.account and payments[0].account not in ('', bill.account))
        ):
            return None
    found = _registered(bill, left, payments)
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
            'sure': True,
            'sole_project': True,
        }
    if payments:
        return None
    partner, basis = ctx.partner_for(bill.counterparty, incoming)
    if partner is None:
        return None
    return by_partner(
        ctx, partner, basis, incoming, left, bill.project_id, f'{bill.note} {bill.business_type}', bill.trade_date
    )


def tag_project(user, bill, ctx=None, *, prepared=None):
    """登记或导入后，往来单位（或备注单号）只对应一个项目时直接标归属项目（只打标签，不动钱）。"""
    if bill.project_id:
        return
    found = suggest(bill, ctx, registered=False, prepared=prepared)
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


def apply(actor, key, bill, found, reason):
    """按一条建议核销票据，走 bills 原有认领、匹配、批量核销写入。"""
    left = str(bills.remaining(bill))
    action = found['action']
    if action == 'match_registered':
        return bank_suggest.match_registered(actor, key, bill, found, reason)
    if action == 'match':
        result = bills.match(actor, key, bill.pk, {'payment': found['target'], 'reason': reason})
        return [result['id']]
    if action == 'allocate':
        body = {'entry': found['target'], 'amount': left, 'reason': reason}
        result = bills.match(actor, key, bill.pk, body, allocate=True)
        return [result['id']]
    if action == 'allocate_multi':
        created = []
        with transaction.atomic():
            for index, item in enumerate(found['items']):
                body = {'entry': item['entry'], 'amount': item['amount'], 'reason': reason}
                result = bills.match(actor, f'{key}:{index}', bill.pk, body, allocate=True)
                created.append(result['id'])
        return created
    result = bills.batch_match(actor, key, bill.pk, {'items': found['items'], 'reason': reason})
    return result['matches']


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
        try:
            apply(actor, inner, bill, found, reason)
            done.append({'id': bill_id, 'label': found['label']})
        except APIException as exc:
            failed.append({'id': bill_id, 'reason': message(exc.detail)})
    return {'count': len(done), 'done': done, 'failed': failed}


def auto_preview(project_id=None, limit=AUTO_LIMIT, *, include_extras=True):
    """预览当前可一键自动核销的确定票据（sure=True）、存在疑点、待先对账指引及联合结算/AI 状态。"""
    base = bills.with_remaining(AcceptanceBill.objects.filter(void_reason='')).filter(net_remaining__gt=0)
    if project_id:
        base = base.filter(project_id=project_id)
    excluded = by_hand()
    manual_count = base.filter(excluded).count()
    window = list(base.exclude(excluded).order_by('trade_date', 'pk')[: limit + 1])
    candidates = window[:limit]
    ctx = Context()
    ready, doubt, pending_rec = [], [], []
    ready_ids = set()
    prepared = prepare_payments(candidates)
    for bill in candidates:
        found = suggest(bill, ctx, prepared=prepared)
        if not found:
            continue
        if not found['action']:
            if found.get('pending_reconciliation'):
                pending_rec.append(
                    {
                        'id': bill.pk,
                        'date': bill.trade_date.isoformat(),
                        'counterparty': bill.counterparty,
                        'amount': str(bill.amount),
                        'label': found['label'],
                        'basis': found['basis'],
                        'guidance_link': found.get('guidance_link', '/finance?section=reconciliations'),
                    }
                )
            continue
        if found['sure']:
            ready_ids.add(bill.pk)
            ready.append(
                {
                    'id': bill.pk,
                    'date': bill.trade_date.isoformat(),
                    'counterparty': bill.counterparty,
                    'amount': str(bill.amount),
                    'remaining': str(bill.net_remaining),
                    'plan': bank_suggest.plan_id(found, bill.net_remaining),
                    'action': found['action'],
                    'label': found['label'],
                    'basis': found['basis'],
                }
            )
        else:
            doubt.append(
                {
                    'id': bill.pk,
                    'date': bill.trade_date.isoformat(),
                    'counterparty': bill.counterparty,
                    'amount': str(bill.amount),
                    'label': found['label'],
                    'reason': found.get('doubt') or found['basis'],
                }
            )
    unmatched_count = sum(1 for bill in candidates if bill.pk not in ready_ids)
    result = {
        'ready_count': len(ready),
        'doubt_count': len(doubt),
        'manual_count': manual_count,
        'pending_reconciliation_count': len(pending_rec),
        'unmatched_count': unmatched_count,
        'has_more': len(window) > limit,
        'ready': ready[:50],
        'doubt': doubt[:20],
        'pending_reconciliation': pending_rec[:20],
    }
    if include_extras:
        from apps.core import ai

        from . import smart_reconcile

        combos = smart_reconcile.combo_candidates(project_id=project_id, limit=limit)
        combo_bill_ids = {s['id'] for c in combos['ready'] for s in c['sources'] if s['kind'] == 'bill'}
        result.update(
            ai=ai.status(),
            combo_ready_count=combos['ready_count'],
            combo_doubt_count=combos['doubt_count'],
            combo_ready=combos['ready'],
            combo_doubt=combos['doubt'],
            unmatched_count=max(0, unmatched_count - len(combo_bill_ids)),
        )
    return result


def auto_apply(actor, key, data, *, expected=None):
    """立即对当前确定票据（sure=True）自动核销，跳过人工撤销过和存在疑点的票据。"""
    payload = data or {}
    if not isinstance(payload, dict) or set(payload) - {'ids', 'project', 'reason'}:
        raise ValidationError('请提交有效的自动匹配参数。')
    reason = text(payload, 'reason', default='') or '自动匹配核销'
    base = bills.with_remaining(AcceptanceBill.objects.filter(void_reason='')).filter(net_remaining__gt=0)
    if payload.get('project'):
        base = base.filter(project_id=identity(payload['project'], 'project'))
    excluded = by_hand()
    if payload.get('ids') is not None:
        raw_ids = payload['ids']
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= AUTO_LIMIT:
            raise ValidationError({'ids': f'请选择 1 至 {AUTO_LIMIT} 张承兑汇票。'})
        ids = list(dict.fromkeys(identity(value, 'bill') for value in raw_ids))
        allowed = set(base.filter(pk__in=ids).exclude(excluded).values_list('pk', flat=True))
        candidate_ids = [bill_id for bill_id in ids if bill_id in allowed]
    else:
        candidate_ids = list(
            base.exclude(excluded).order_by('trade_date', 'pk').values_list('pk', flat=True)[:AUTO_LIMIT]
        )

    done, skipped, failed = [], [], []
    for bill_id in candidate_ids:
        bill = AcceptanceBill.objects.filter(pk=bill_id).first()
        if bill is None or bill.void_reason or bills.remaining(bill) <= 0:
            continue
        found = suggest(bill)
        if expected is not None and (
            not found or expected.get(bill_id) != bank_suggest.plan_id(found, bills.remaining(bill))
        ):
            failed.append({'id': bill_id, 'reason': '原单或分摊发生变化，请重新核对。'})
            continue
        if not found or not found['action']:
            continue
        if not found['sure']:
            skipped.append(
                {
                    'id': bill_id,
                    'counterparty': bill.counterparty,
                    'label': found['label'],
                    'reason': found.get('doubt') or '存在疑点，请人工核对',
                }
            )
            continue
        inner = 'bill-auto:' + hashlib.sha256(f'{key}:{bill_id}'.encode()).hexdigest()
        try:
            apply(actor, inner, bill, found, f'{reason}：{found["basis"]}'[:500])
            done.append({'id': bill_id, 'action': found['action'], 'label': found['label']})
        except APIException as exc:
            failed.append({'id': bill_id, 'reason': message(exc.detail)})
    return {'count': len(done), 'done': done, 'skipped': skipped, 'failed': failed}
