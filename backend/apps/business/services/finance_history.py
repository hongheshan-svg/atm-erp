"""历史接续只投影原业务单。核对后沿用原收付款、银行匹配和冲销流程。"""

import hashlib
from collections import Counter, defaultdict
from decimal import Decimal
from unicodedata import normalize

from django.core import signing
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import FINANCE, require_role

from ..models import BankMatch, BankRecord, Entry, Invoice, InvoiceAllocation, Payment, Project, Reconciliation
from . import bank_identity, banking, finance, reconciliation
from .common import ZERO, audit, day, event_date, fields, identity, number, text

SALT = 'finance.history.review'


def _name(value):
    # 不去掉公司后缀，防止把相近供应商合在一起。
    return ''.join(normalize('NFKC', value or '').split()).casefold()


def _source(e):
    if e.purchase_id:
        return e.purchase.supplier.name, e.purchase.order_date, e.purchase.code
    sale = getattr(e.project, 'sale', None)
    partner = e.project.customer.name if e.project.customer_id else ''
    if sale and not sale.is_deleted and e.kind == 'receivable' and not e.task_id:
        return partner, sale.contract_date or e.due_date, sale.contract_number or sale.code
    return partner, e.due_date, e.title


def _entries():
    return (
        Entry.objects.filter(cancelled=False, kind__in=['payable', 'receivable'])
        .exclude(project__status='cancelled')
        .select_related('project__customer', 'project__sale', 'purchase__supplier')
    )


def _summed(qs):
    return dict(qs.order_by().values('entry_id').annotate(s=Sum('amount')).values_list('entry_id', 's'))


def _flow_key(name, amount):
    return _name(name), amount


def review(actor, params):
    require_role(actor, FINANCE)
    cutoff = day(params, 'cutoff', optional=True) or timezone.localdate()
    page = identity(params.get('page', 1), 'page')
    project = identity(params['project'], 'project') if params.get('project') else None
    state = params.get('state', 'open')
    if state not in ('all', 'open', 'settled', 'suggested', 'ambiguous', 'unreceived'):
        raise ValidationError({'state': '请选择有效的核对范围。'})
    query = _name(params.get('search', ''))
    # 在全公司做唯一性判定，再按项目、日期和分页展示。筛选不能把一对多伪装成唯一。
    bank_index = defaultdict(list)
    references = defaultdict(list)
    registered = defaultdict(list)
    reserved = set()
    banks = banking.with_remaining(
        BankRecord.objects.filter(void_reason='', needs_review=False, date__lte=timezone.localdate())
    ).filter(net_remaining__gt=0)
    for b in banks.only('id', 'date', 'counterparty', 'project_id', 'amount', 'reference', 'account', 'source'):
        for ref in bank_identity.references(b):
            references[b.account, ref].append(b)
        signed = b.net_remaining if b.amount > ZERO else -b.net_remaining
        bank_index[_flow_key(b.counterparty, signed)].append(b)
    pending_payments = bank_identity.unmatched(
        Payment.objects.filter(method='bank', reversal_of=None, reversal=None).exclude(reference='')
    )
    for p in pending_payments.select_related('entry'):
        for bank in references.get((p.account, p.reference), []):
            if bank_identity.reference_matches(bank, p.reference, p.date) and banking.cash_amount(p) * bank.amount > 0:
                reserved.add(bank.pk)
                if p.amount > 0:
                    registered[p.entry_id].append((bank, p))
    entries = list(_entries().order_by('due_date', 'pk'))
    paid = _summed(Payment.objects.all())
    counts = Counter()
    rows = []
    for e in entries:
        net = e.amount - e.credit_amount
        if not net and not paid.get(e.pk):
            continue
        partner, date, code = _source(e)
        amount = paid.get(e.pk, ZERO)
        left = net - amount
        key = _flow_key(partner, left if e.kind == 'receivable' else -left)
        if left > ZERO:
            counts[key] += 1
        if date > cutoff or (project and e.project_id != project):
            continue
        original = e.purchase.original_po if e.purchase_id else ''
        if query and not any(
            query in _name(v) for v in (original, code, partner, e.project.code, e.project.name, e.title, str(e.pk))
        ):
            continue
        rows.append(
            (
                e,
                key,
                {
                    'entry': e.pk,
                    'project': e.project.code,
                    'partner': partner,
                    'code': code,
                    'original_po': original,
                    'kind': e.kind,
                    'title': e.title,
                    'date': str(date),
                    'due': str(e.due_date),
                    'net': str(net),
                    'paid': str(amount),
                    'balance': str(left),
                    'settled': left == ZERO,
                    'receipt': e.purchase.get_status_display() if e.purchase_id else '',
                    'purchase': e.purchase_id,
                    'pending_delivery': bool(e.purchase_id and e.purchase.status in ('approved', 'partial')),
                    'payment_status': (
                        '待退款' if left < 0 else '已结清' if not left else '部分收付' if amount else '未收付'
                    ),
                },
            )
        )
    results = []
    for e, k, row in rows:
        pool = bank_index.get(k, []) if k[0] and Decimal(row['balance']) > ZERO else []
        candidate = None
        hint = ''
        existing = registered.get(e.pk, [])
        if existing:
            b, p = existing[0]
            if len(existing) != 1 or p.amount > b.net_remaining:
                hint = '已有多笔登记或金额不符，请到银行流水逐笔匹配'
            elif not k[0] or k[0] != _name(b.counterparty) or b.project_id and b.project_id != e.project_id:
                hint = '已有登记，户名或项目不符，请核对凭证'
            elif e.purchase_id and b.date < e.purchase.order_date:
                hint = '已有登记早于下单日期，请核对预付'
            else:
                candidate = {
                    'id': b.pk,
                    'date': str(b.date),
                    'reference': b.reference,
                    'amount': str(p.amount),
                    'payment': p.pk,
                }
                hint = '已登记收付，账户与流水号一致，只需匹配'
        elif pool:
            b = pool[0]
            if len(pool) > 1 or counts[k] > 1:
                hint = '同名同额有多笔，需核对凭证'
            elif b.pk in reserved:
                hint = '该流水已有未匹配登记，请先核对原款项'
            elif b.project_id and b.project_id != e.project_id:
                hint = '银行流水已指定其他项目'
            elif e.purchase_id and b.date < e.purchase.order_date:
                hint = '支出早于下单日，请核实预付'
            elif b.net_remaining != abs(b.amount):
                hint = '流水已经部分认领，请核对分摊'
            else:
                candidate = {'id': b.pk, 'date': str(b.date), 'reference': b.reference}
                hint = '同名同额、方向一致且双方唯一，待核凭证'
        if (state == 'settled' and not row['settled']) or (state == 'open' and row['settled']):
            continue
        if (state == 'suggested' and not candidate) or (state == 'ambiguous' and (not hint or candidate)):
            continue
        if state == 'unreceived' and not row['pending_delivery']:
            continue
        results.append({**row, 'bank': candidate, 'hint': hint})
    size = 50
    batch = results[(page - 1) * size : page * size]
    ids = [r['entry'] for r in batch]
    purchase_invoices = dict(
        Invoice.objects.filter(
            purchase_id__in=[r['purchase'] for r in batch if r['purchase']],
            entry=None,
            allocations=None,
            void_reason='',
        )
        .order_by()
        .values('purchase_id')
        .annotate(s=Sum('amount'))
        .values_list('purchase_id', 's')
    )
    invoices = _summed(Invoice.objects.filter(entry_id__in=ids, void_reason='', allocations=None))
    allocated = _summed(InvoiceAllocation.objects.filter(entry_id__in=ids, invoice__void_reason=''))
    statements = defaultdict(list)
    for rec in (
        Reconciliation.objects.filter(entry_id__in=ids, status__in=['draft', 'confirmed'])
        .exclude(kind='refund')
        .prefetch_related('payments')
        .order_by('pk')
    ):
        credit = rec.approved_amount - reconciliation.used(rec)
        if credit > ZERO:
            statements[rec.entry_id].append({'id': rec.pk, 'code': rec.code, 'status': rec.status, 'left': str(credit)})
    for row in batch:
        eid = row['entry']
        row['invoiced'] = str(
            invoices.get(eid, ZERO) + allocated.get(eid, ZERO) + purchase_invoices.get(row['purchase'], ZERO)
        )
        row['statements'] = statements[eid]
    return {'results': batch, 'count': len(results), 'page': page, 'page_size': size, 'cutoff': str(cutoff)}


def _parse(data):
    fields(data, {'items', 'token', 'reason', 'project'})
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValidationError({'items': '请提交 1 至 100 行。'})
    seen = set()
    parsed = []
    for row in items:
        fields(row, {'entry', 'bank', 'amount', 'reconciliation', 'date', 'reference'})
        entry = identity(row.get('entry'), 'entry')
        bank = identity(row['bank'], 'bank') if row.get('bank') else None
        rec = identity(row['reconciliation'], 'reconciliation') if row.get('reconciliation') else None
        if bank and (row.get('reference') or row.get('date')):
            raise ValidationError('银行日期和流水号由原流水提供，不能另填。')
        ref = '' if bank else text(row, 'reference', maximum=100)
        date = None if bank else event_date(row)
        pair = entry, bank or _name(ref)
        if pair in seen:
            raise ValidationError('同一款项和同一凭据不能重复，请合并金额。')
        seen.add(pair)
        parsed.append((entry, bank, number(row.get('amount'), 'amount', positive=True), rec, date, ref))
    return parsed


def _lock(rows):
    ids = {r[0] for r in rows}
    banks = {r[1] for r in rows if r[1]}
    project_ids = Entry.objects.filter(pk__in=ids).values('project_id')
    list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by('pk'))
    list(Entry.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    list(Reconciliation.objects.select_for_update().filter(pk__in=[r[3] for r in rows if r[3]]).order_by('pk'))
    accounts = set(BankRecord.objects.filter(pk__in=banks).values_list('account', flat=True))
    if any(not r[1] for r in rows):
        accounts.add('')
    bank_identity.lock_accounts(accounts)
    list(BankRecord.objects.select_for_update().filter(pk__in=banks).order_by('pk'))


def _plan(rows, project=None):
    entries = _entries().in_bulk({r[0] for r in rows})
    banks = banking.with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False)).in_bulk(
        {r[1] for r in rows if r[1]}
    )
    claimed, added, authorized = Counter(), Counter(), Counter()
    # 同一现金原凭证跨项目或跨应付重复出现，不能自动拆成多笔新收付。
    refs = {_name(ref) for _, bid, _, _, _, ref in rows if not bid}
    occupied = {}
    if refs:
        for owner, ref in (
            Payment.objects.filter(reversal_of=None, reversal=None, method='cash')
            .exclude(reference='')
            .values_list('entry_id', 'reference')
        ):
            if _name(ref) in refs:
                occupied.setdefault(_name(ref), set()).add(owner)
    evidence = set()
    plan = []
    for idx, (eid, bid, amount, rid, date, ref) in enumerate(rows, 1):
        e = entries.get(eid)
        bank = banks.get(bid)
        label = f'第 {idx} 行'
        if not e or (bid and not bank):
            raise ValidationError(f'{label}款项或流水不可用，请核对编号、作废状态和户名。')
        if project and e.project_id != project:
            raise Conflict(f'{label}属于其他项目。跨项目核对请先清除项目筛选。')
        partner, _, code = _source(e)
        incoming = e.kind == 'receivable'
        balance = finance.balance(e)
        payment = None
        if bank:
            date, ref = bank.date, bank.reference
            if date > timezone.localdate() or (bank.amount > 0) != incoming:
                raise Conflict(f'{label}流水日期或收支方向不符。')
            if bank.project_id and bank.project_id != e.project_id:
                raise Conflict(f'{label}流水已指定其他项目。')
            if not _name(partner) or _name(bank.counterparty) != _name(partner):
                raise Conflict(f'{label}户名不同，代收代付请到银行流水页面核实。')
            if e.purchase_id and date < e.purchase.order_date:
                raise Conflict(f'{label}早于下单日期，请核实预付业务。')
            matched = BankMatch.objects.filter(bank=bank, payment__entry=e, reversal_of=None, reversal=None)
            existing = bank_identity.unmatched(bank_identity.bank_payments(bank))
            if matched.exists():
                if matched.aggregate(s=Sum('amount'))['s'] != amount:
                    raise Conflict(f'{label}已有不同金额的匹配，请先查原记录。')
                action = 'skip'
            elif existing.exists():
                candidates = list(existing.filter(entry=e, amount=amount, method='bank')[:2])
                if len(candidates) != 1:
                    raise Conflict(f'{label}同一银行流水已有登记，请先匹配已有收付款。')
                action, payment = 'match', candidates[0].pk
            else:
                if Payment.objects.filter(entry=e, date=date, amount=amount, reversal_of=None, reversal=None).exists():
                    raise Conflict(f'{label}该款项已有同日同额登记，请核对原凭证。')
                action = 'receive' if incoming else 'pay'
            if action != 'skip':
                claimed[bid] += amount
                if claimed[bid] > bank.net_remaining:
                    raise Conflict(f'{label}分配总额超过银行待认领余额。')
        else:
            # 非银行历史现金必须有原始凭据，绝不把银行流水再次作为现金补录。
            if not _name(ref) or occupied.get(_name(ref), set()) - {eid}:
                raise Conflict(f'{label}历史现金凭证为空或已用于其他款项，请核对原始凭证，不能重复登记。')
            occupied.setdefault(_name(ref), set()).add(eid)
            prior = Payment.objects.filter(entry=e, reversal_of=None, reversal=None)
            # 相同票据换大小写、全半角或空格仍为同一凭证。
            prior_ids = [p.pk for p in prior.only('pk', 'reference') if _name(p.reference) == _name(ref)]
            hit = prior.filter(pk__in=prior_ids)
            if hit.exists():
                if hit.count() != 1 or not hit.filter(method='cash', amount=amount, date=date).exists():
                    raise Conflict(f'{label}历史凭证已登记，日期、金额或方式不一致。')
                action = 'skip'
            elif prior.filter(amount=amount, date=date).exists():
                raise Conflict(f'{label}该款项已有同日同额收付，请核实。')
            else:
                action = 'cash'
        if action in ('receive', 'pay', 'cash'):
            if (eid, date, amount) in evidence:
                raise Conflict(f'{label}同一款项同日同额重复，请核对原凭证。')
            evidence.add((eid, date, amount))
            added[eid] += amount
            if added[eid] > balance:
                raise Conflict(f'{label}超出未结余额，不能重复登记。')
            if not incoming:
                if not rid:
                    raise Conflict(f'{label}采购付款请先完成对账并填写已确认对账单 ID。')
                authorized[rid] += amount
                reconciliation.authorize_payment(e, {'reconciliation': rid}, authorized[rid], False)
            elif rid:
                raise ValidationError(f'{label}收款无需填写采购对账单。')
        plan.append(
            {
                'entry': eid,
                'bank': bid,
                'reconciliation': rid,
                'payment': payment,
                'amount': str(amount),
                'date': date.isoformat(),
                'reference': ref,
                'code': code,
                'project': e.project.code,
                'partner': partner,
                'title': e.title,
                'kind': e.kind,
                'before': str(balance),
                'left': str(balance - added[eid]),
                'bank_remaining': str(bank.net_remaining) if bank else None,
                'action': action,
            }
        )
    return plan


def reconcile(actor, key, data, *, confirm=False):
    require_role(actor, FINANCE)
    rows = _parse(data)
    project = identity(data['project'], 'project') if data.get('project') else None
    if not confirm:
        plan = _plan(rows, project)
        return {'rows': plan, 'token': signing.dumps([actor.pk, project, plan], salt=SALT, compress=True)}

    def execute(user):
        if not isinstance(data.get('token'), str):
            raise Conflict('请先预览并核对明细。')
        try:
            snapshot = signing.loads(data.get('token') or '', salt=SALT, max_age=900)
        except (signing.BadSignature, TypeError, AttributeError) as exc:
            raise Conflict('预览无效或已过期，请重新核对。') from exc
        _lock(rows)
        plan = _plan(rows, project)
        if snapshot != [user.pk, project, plan]:
            raise Conflict('单据、余额或核对内容已变化，请重新预览。')
        reason = '历史接续 · ' + text(data, 'reason', maximum=450)
        counts = Counter()
        for i, row in enumerate(plan):
            action = row['action']
            counts[action] += 1
            if action == 'skip':
                continue
            sub = 'history:' + hashlib.sha256(f'{key}:{i}'.encode()).hexdigest()
            eid, bid, amt = row['entry'], row['bank'], row['amount']
            if action == 'match':
                banking.match(user, sub, bid, {'payment': row['payment'], 'reason': reason})
            elif action == 'receive':
                banking.match(user, sub, bid, {'entry': eid, 'amount': amt, 'reason': reason}, allocate=True)
            elif action == 'pay':
                item = {'reconciliation': row['reconciliation'], 'amount': amt}
                banking.batch_match(user, sub, bid, {'items': [item], 'reason': reason})
            else:
                finance.pay(
                    user,
                    sub,
                    eid,
                    {
                        'method': 'cash',
                        'date': row['date'],
                        'reference': row['reference'],
                        'amount': amt,
                        'reason': reason,
                        'reconciliation': row['reconciliation'],
                    },
                )
            audit(
                user, 'history.reconcile', Entry.objects.get(pk=eid), action=action, bank=bid, amount=amt, reason=reason
            )
        return {
            'created': counts['pay'] + counts['receive'] + counts['cash'],
            'matched': counts['match'],
            'skipped': counts['skip'],
        }

    return banking.bank_action(actor, key, 'history.reconcile', data, execute)
