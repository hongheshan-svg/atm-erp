"""商业承兑 / 银行承兑汇票台账服务：登记、归属项目、认领到账、批量核销应付、匹配与撤销。"""

import hashlib
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Case, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import FINANCE, require_role

from ..models import AcceptanceBill, BankMatch, BankRecord, BillMatch, Entry, Payment, Project, Reconciliation
from . import bank_identity, banking, bill_identity, finance
from .common import ZERO, audit, day, event_date, fields, identity, lookup, number, project_action, rounded, save, text
from .reconciliation import used as reconciliation_used

BILL_TYPES = {AcceptanceBill.BillType.BANK, AcceptanceBill.BillType.COMMERCIAL}
DIRECTIONS = {AcceptanceBill.Direction.IN, AcceptanceBill.Direction.OUT}


def with_remaining(queryset):
    matched = Coalesce(Sum('matches__amount'), Value(0), output_field=DecimalField(max_digits=18, decimal_places=2))
    return queryset.annotate(
        net_remaining=Case(
            When(void_reason='', then=F('amount') - matched),
            default=Value(0),
            output_field=DecimalField(max_digits=18, decimal_places=2),
        )
    )


def remaining(bill):
    if bill.void_reason:
        return Decimal('0.00')
    if hasattr(bill, 'list_matches'):
        matched = sum((m.amount for m in bill.list_matches), ZERO)
    else:
        matched = bill.matches.aggregate(total=Sum('amount'))['total'] or ZERO
    return (bill.amount - matched).quantize(Decimal('0.01'))


@contextmanager
def duplicate_bill():
    try:
        with transaction.atomic():
            yield
    except IntegrityError as exc:
        if 'lean_bill_unique_active' in str(exc) or 'import_fingerprint' in str(exc):
            raise Conflict('已存在相同方向、票据包号码、子票区间与交易日期的有效承兑汇票记录。') from exc
        raise


def bill_action(actor, key, operation, payload, execute):
    return perform(
        actor=actor,
        key=key,
        operation=operation,
        payload=payload,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def _optional_date(data, field):
    if data.get(field) in (None, ''):
        return None
    return day(data, field)


def _package(bill_type, bill_no):
    return AcceptanceBill.objects.filter(bill_type=bill_type, bill_no=bill_no, void_reason='')


def _redeemed(query):
    return BankMatch.objects.filter(bill__in=query).aggregate(total=Sum('amount'))['total'] or ZERO


def _available(query):
    values = query.aggregate(
        received=Sum('amount', filter=Q(direction='in')), sent=Sum('amount', filter=Q(direction='out'))
    )
    return (values['received'] or ZERO) - (values['sent'] or ZERO) - _redeemed(query)


def _source_balance(bill, package):
    used = package.filter(endorsed_from=bill).aggregate(total=Sum('amount'))['total'] or ZERO
    return bill.amount - used - _redeemed(package.filter(pk=bill.pk))


def unlinked(bill):
    return (
        _package(bill.bill_type, bill.bill_no).filter(direction='out', endorsed_from=None).order_by('trade_date', 'pk')
    )


def available(bill):
    package = _package(bill.bill_type, bill.bill_no)
    if package.filter(direction='in').exclude(pk=bill.pk).exists() and unlinked(bill).exists():
        return ZERO
    return max(ZERO, min(_source_balance(bill, package), _available(package)))


def endorse(actor, key, bill_id, data):
    def execute(user):
        existing = data.get('outgoing')
        fields(
            data,
            {'outgoing', 'reason'}
            if existing
            else {'amount', 'counterparty', 'trade_date', 'sub_range', 'project', 'reason'},
        )
        source = lookup(AcceptanceBill, bill_id)
        bill_identity.lock(source.bill_no)
        bill = AcceptanceBill.objects.select_for_update().get(pk=source.pk)
        out = None
        if existing:
            out = unlinked(bill).select_for_update().filter(pk=identity(existing, 'outgoing')).first()
            if not out or out.amount > _source_balance(bill, _package(bill.bill_type, bill.bill_no)):
                raise Conflict('原付票已关联、票号不符或超过该张收票剩余额度。')
        when = out.trade_date if out else event_date(data, 'trade_date')
        if (
            bill.void_reason
            or bill.direction != 'in'
            or when < bill.trade_date
            or (bill.maturity_date and when > bill.maturity_date)
        ):
            raise Conflict('请核对原收票、背书日期和到期日。')
        if out:
            reason = text(data, 'reason')
            out.endorsed_from = bill
            save(out, user)
            return audit(user, 'bill.link_endorsement', out, source=bill.pk, reason=reason)
        if unlinked(bill).exists():
            raise Conflict('同票号已有未关联的历史付票，请核对原背书，不要重复登记。')
        if number(data.get('amount'), 'amount', positive=True) > available(bill):
            raise Conflict('本次背书金额超过可用票额。')
        record = {k: value for k, value in data.items() if k != 'reason'}
        record.update(
            bill_type=bill.bill_type,
            bill_no=bill.bill_no,
            maturity_date=str(bill.maturity_date) if bill.maturity_date else None,
            direction='out',
            business_type='背书转让',
            acceptor=bill.acceptor,
            note=text(data, 'reason'),
        )
        out = insert_bill(user, record, endorsed_from=bill)
        return audit(user, 'bill.endorse', out, source=bill.pk, reason=out.note)

    return bill_action(actor, key, 'bill.endorse', {'id': bill_id, 'data': data}, execute)


def redeem(actor, key, bill_id, data):
    # 到期到账只连接银行证据，应收由 BillMatch 独立核销。
    def execute(user):
        fields(data, {'bank', 'amount', 'reason'})
        source = lookup(AcceptanceBill, bill_id)
        evidence = lookup(BankRecord, data.get('bank'), 'bank')
        amount = number(data.get('amount'), 'amount', positive=True)
        bank_identity.lock_accounts([evidence.account])
        bill_identity.lock(source.bill_no)
        bank = BankRecord.objects.select_for_update().get(pk=evidence.pk)
        bill = AcceptanceBill.objects.select_for_update().get(pk=source.pk)
        banking.check_review(bank)
        if bill.direction != 'in' or bill.void_reason or bank.void_reason or bank.amount <= ZERO:
            raise Conflict('请选择有效收票和已核实的银行入账流水。')
        if not bill.maturity_date or not max(bill.maturity_date, bill.trade_date) <= bank.date <= timezone.localdate():
            raise Conflict('请核对到期日和银行到账日，提前贴现不能作为到期兑付。')
        if bank.project_id and bank.project_id != bill.project_id:
            raise Conflict('银行流水的项目与收票不一致，请先核对归属。')
        if BankMatch.objects.filter(bill=bill, bank=bank, reversal_of=None, reversal=None).exists():
            raise Conflict('本票已关联该流水，不能重复兑付。')
        reserved = sum((abs(p.amount) for p in bank_identity.unmatched(bank_identity.bank_payments(bank))), ZERO)
        if amount > banking.remaining(bank) - reserved:
            raise Conflict('银行待核销余额不足或已有手工收付登记，请先核对原凭证。')
        if amount > available(bill):
            raise Conflict('兑付金额超过本票或票据包扣除背书、已兑付后的在手余额。')
        link = save(BankMatch(bank=bank, bill=bill, amount=amount, reason=text(data, 'reason')), user)
        return audit(user, 'bill.redeem', link, bill=bill.pk, bank=bank.pk, amount=str(amount))

    return bill_action(actor, key, 'bill.redeem', {'id': bill_id, 'data': data}, execute)


def insert_bill(user, data, *, import_evidence=None, defer_project=False, endorsed_from=None):
    fields(
        data,
        {
            'bill_type',
            'direction',
            'bill_no',
            'sub_range',
            'amount',
            'trade_date',
            'issue_date',
            'maturity_date',
            'counterparty',
            'drawer',
            'acceptor',
            'payee',
            'account',
            'business_type',
            'project',
            'note',
        },
    )
    bill_type = text(data, 'bill_type', maximum=30)
    if bill_type not in BILL_TYPES:
        raise ValidationError({'bill_type': '请选择银行承兑或商业承兑。'})
    direction = text(data, 'direction', maximum=10)
    if direction not in DIRECTIONS:
        raise ValidationError({'direction': '请选择收票或付票。'})
    bill_no = text(data, 'bill_no', maximum=64)
    sub_range = text(data, 'sub_range', default='', maximum=35)
    amount = number(data.get('amount'), 'amount', positive=True)
    trade_date = event_date(data, 'trade_date')
    issue_date = _optional_date(data, 'issue_date')
    maturity_date = _optional_date(data, 'maturity_date')
    if issue_date and maturity_date and maturity_date < issue_date:
        raise ValidationError({'maturity_date': '票据到期日不能早于出票日期。'})
    counterparty = text(data, 'counterparty', maximum=150)
    drawer = text(data, 'drawer', default='', maximum=150)
    acceptor = text(data, 'acceptor', default='', maximum=150)
    payee = text(data, 'payee', default='', maximum=150)
    account = text(data, 'account', default='', maximum=100)
    business_type = text(data, 'business_type', default='', maximum=40)
    note = text(data, 'note', default='', maximum=500)
    project = lookup(Project, data['project'], 'project') if data.get('project') not in (None, '') else None

    extra = {}
    if import_evidence:
        extra['import_fingerprint'] = import_evidence.get('fingerprint')
        extra['source'] = import_evidence.get('source') or {}

    bill_identity.lock(bill_no)
    if direction == 'out':
        package = _package(bill_type, bill_no)
        if package.filter(direction='in').exists() and amount > _available(package):
            raise Conflict('付票超过本票据包的在手余额，请核对背书和兑付记录。')
    with duplicate_bill():
        bill = save(
            AcceptanceBill(
                endorsed_from=endorsed_from,
                bill_type=bill_type,
                direction=direction,
                bill_no=bill_no,
                sub_range=sub_range,
                amount=amount,
                trade_date=trade_date,
                issue_date=issue_date,
                maturity_date=maturity_date,
                counterparty=counterparty,
                drawer=drawer,
                acceptor=acceptor,
                payee=payee,
                account=account,
                business_type=business_type,
                project=project,
                note=note,
                **extra,
            ),
            user,
        )
    audit(
        user,
        'bill.create',
        bill,
        bill_type=bill.bill_type,
        direction=bill.direction,
        bill_no=bill.bill_no,
        sub_range=bill.sub_range,
        amount=str(bill.amount),
    )
    from .bill_suggest import tag_project

    if not defer_project:
        tag_project(user, bill)
    return bill


def create(actor, key, data):
    def execute(user):
        bill = insert_bill(user, data)
        return {'id': bill.pk}

    return bill_action(actor, key, 'bill.create', data, execute)


def set_project(actor, key, bill_id, data):
    def execute(user):
        fields(data, {'project', 'reason'})
        initial = lookup(AcceptanceBill, bill_id)
        bill_identity.lock(initial.bill_no)
        bill = AcceptanceBill.objects.select_for_update().get(pk=initial.pk)
        if bill.bank_redemptions.filter(reversal_of=None, reversal=None).exists():
            raise Conflict('已关联兑付流水，请先在银行流水撤销匹配。')
        if bill.void_reason or remaining(bill) != bill.amount:
            raise Conflict('已作废或已核销的承兑汇票不能直接调整归属项目，请先撤销票据核销。')
        project = lookup(Project, data['project'], 'project') if data.get('project') not in (None, '') else None
        reason = text(data, 'reason', default='') or '调整归属项目'
        before = bill.project_id
        bill.project = project
        save(bill, user)
        return audit(user, 'bill.set-project', bill, before=before, after=bill.project_id, reason=reason)

    return bill_action(actor, key, 'bill.set-project', {'id': bill_id, 'data': data}, execute)


def void(actor, key, bill_id, data):
    def execute(user):
        fields(data, {'reason'})
        initial = lookup(AcceptanceBill, bill_id)
        bill_identity.lock(initial.bill_no)
        bill = AcceptanceBill.objects.select_for_update().get(pk=initial.pk)
        if bill.bank_redemptions.filter(reversal_of=None, reversal=None).exists():
            raise Conflict('已关联兑付流水，请先在银行流水撤销匹配。')
        if bill.void_reason or remaining(bill) != bill.amount:
            raise Conflict('承兑汇票已作废或还有有效核销，请先撤销票据核销。')
        if bill.direction == 'in' and (
            bill.endorsements.filter(void_reason='').exists()
            or _available(_package(bill.bill_type, bill.bill_no)) < bill.amount
        ):
            raise Conflict('该票据包已背书或兑付，请先核实并撤销下游记录。')
        bill.void_reason = text(data, 'reason')
        save(bill, user)
        return audit(user, 'bill.void', bill, reason=bill.void_reason)

    return bill_action(actor, key, 'bill.void', {'id': bill_id, 'data': data}, execute)


def match_record(user, bill, payment, reason):
    if bill.void_reason or payment.reversal_of_id or Payment.objects.filter(reversal_of=payment).exists():
        raise Conflict('已作废承兑汇票或已冲销收付款流水不能核销。')
    if bill.project_id and bill.project_id != payment.entry.project_id:
        raise Conflict('此承兑汇票已指定其他项目，不能跨项目核销。')
    if payment.bill_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
        raise Conflict('该收付款流水已关联承兑汇票。')
    if payment.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
        raise Conflict('该收付款流水已匹配银行流水，不能重复关联承兑汇票。')
    cash = banking.cash_amount(payment)
    if (bill.direction == AcceptanceBill.Direction.IN and cash <= ZERO) or (
        bill.direction == AcceptanceBill.Direction.OUT and cash >= ZERO
    ):
        raise Conflict('收付款方向与承兑汇票收付方向不一致。')
    if abs(cash) > remaining(bill):
        raise Conflict('收付款金额超过承兑汇票待核销余额。')
    if payment.method != bill.bill_type:
        raise Conflict(f'请核对收付款的结算方式，应为「{bill.get_bill_type_display()}」。')
    if bill.account and payment.account and payment.account != bill.account:
        raise Conflict('收付款账户标识与承兑汇票本方账号不一致。')
    if payment.reference and payment.reference not in {bill.bill_no, bill.reference_code}:
        raise Conflict('收付款流水号与承兑汇票号码不一致，请核对原记录。')
    result = save(BillMatch(bill=bill, payment=payment, amount=abs(cash), reason=reason), user)
    return audit(user, 'bill.match', result)


def match(actor, key, bill_id, data, *, allocate=False):
    source = lookup(Entry if allocate else Payment, data.get('entry' if allocate else 'payment'))
    entry = source if allocate else source.entry

    def execute(user, project):
        fields(data, {'entry', 'amount', 'reason', 'reconciliation'} if allocate else {'payment', 'reason'})
        Entry.objects.select_for_update().get(pk=entry.pk)
        target = lookup(AcceptanceBill, bill_id)
        bill_identity.lock(target.bill_no)
        bill = AcceptanceBill.objects.select_for_update().get(pk=target.pk)
        reason = text(data, 'reason', default='') or ('认领承兑汇票' if allocate else '匹配承兑汇票')
        if allocate:
            if bill.direction != AcceptanceBill.Direction.IN or bill.void_reason:
                raise Conflict('只能认领有效的收票记录；付票请批量核销应付或匹配已有付款流水。')
            amount = number(data.get('amount'), 'amount', positive=True)
            if amount > remaining(bill):
                raise Conflict('认领金额超过承兑汇票待认领余额。')
            bill_identity.check_claim(bill)
            is_refund = entry.kind != 'receivable'
            inner_key = hashlib.sha256(f'{bill.pk}:{key}'.encode()).hexdigest()
            result = finance.pay(
                user,
                f'bill-allocation:{inner_key}',
                entry.pk,
                {
                    'amount': str(amount),
                    'date': bill.trade_date.isoformat(),
                    'reason': reason,
                    'method': bill.bill_type,
                    'account': bill.account,
                    'reference': bill.reference_code,
                    **({'reconciliation': data['reconciliation']} if data.get('reconciliation') else {}),
                },
                refund=is_refund,
                bank_allocation=True,
            )
            payment = Payment.objects.get(pk=result['id'])
        else:
            payment = Payment.objects.select_for_update().get(pk=source.pk)
        return match_record(user, bill, payment, reason)

    return project_action(
        actor,
        key,
        'bill.allocate' if allocate else 'bill.match',
        entry.project_id,
        {'bill': bill_id, 'data': data},
        FINANCE,
        execute,
    )


def batch_match(actor, key, bill_id, data):
    """用一笔付票（背书转让/开票）一次原子付款并核销多笔已确认应付对账单。"""
    bill_ref = lookup(AcceptanceBill, bill_id)

    def execute(user):
        fields(data, {'items', 'reason'})
        raw_items = data.get('items')
        if not isinstance(raw_items, list) or not raw_items:
            raise ValidationError({'items': '请至少选择一笔要核销的应付对账单。'})
        if len(raw_items) > 100:
            raise ValidationError({'items': '单次批量核销最多 100 笔。'})
        reason = text(data, 'reason', default='') or '承兑汇票批量核销应付'
        parsed = []
        seen = set()
        for index, row in enumerate(raw_items):
            if not isinstance(row, dict):
                raise ValidationError({'items': {index: '明细格式错误。'}})
            fields(row, {'reconciliation', 'amount'})
            rec_id = identity(row.get('reconciliation'), 'reconciliation')
            if rec_id in seen:
                raise ValidationError({'items': {index: {'reconciliation': '对账单重复。'}}})
            seen.add(rec_id)
            amt = number(row['amount'], 'amount', positive=True) if row.get('amount') not in (None, '') else None
            parsed.append((rec_id, amt))
        recs = list(
            Reconciliation.objects.filter(pk__in=[rid for rid, _ in parsed])
            .select_related('entry__project')
            .order_by('pk')
        )
        if len(recs) != len(parsed):
            raise ValidationError({'items': '存在无效或已删除的对账单。'})
        project_ids = sorted({rec.entry.project_id for rec in recs})
        entry_ids = sorted({rec.entry_id for rec in recs})
        list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by('pk'))
        list(Entry.objects.select_for_update().filter(pk__in=entry_ids).order_by('pk'))
        rec_map = {
            r.pk: r
            for r in Reconciliation.objects.select_for_update(of=('self',))
            .select_related('entry__project')
            .filter(pk__in=seen)
            .order_by('pk')
        }
        bill_identity.lock(bill_ref.bill_no)
        bill = AcceptanceBill.objects.select_for_update().get(pk=bill_ref.pk)
        if bill.void_reason or bill.direction != AcceptanceBill.Direction.OUT:
            raise Conflict('按已确认应付对账单批量核销必须使用有效的付票记录。')
        plan = []
        total_amt = Decimal('0.00')
        for rec_id, explicit_amt in parsed:
            rec = rec_map[rec_id]
            if rec.status != 'confirmed':
                raise Conflict(f'对账单 {rec.code} 尚未确认，不能用于批量付款核销。')
            if rec.entry.kind != 'payable':
                raise Conflict(f'对账单 {rec.code} 不是应付类对账单。')
            if bill.project_id and bill.project_id != rec.entry.project_id:
                raise Conflict(f'此承兑汇票已指定其他项目，不能核销对账单 {rec.code}。')
            avail = rec.approved_amount - reconciliation_used(rec)
            if avail <= ZERO:
                raise Conflict(f'对账单 {rec.code} 可用核准金额已用完。')
            amt = avail if explicit_amt is None else explicit_amt
            if amt > avail:
                raise Conflict(f'对账单 {rec.code} 核销金额超过剩余可用核准金额（{avail:.2f} 元）。')
            plan.append((rec, amt))
            total_amt += amt
        if total_amt > remaining(bill):
            raise Conflict(f'本次批量核销总额 {total_amt:.2f} 元超过承兑汇票待核销余额 {remaining(bill):.2f} 元。')
        bill_identity.check_claim(bill)
        matched_ids = []
        for rec, amt in plan:
            sub_key = hashlib.sha256(f'{bill.pk}:{key}:rec:{rec.pk}'.encode()).hexdigest()
            pay_res = finance.pay(
                user,
                f'bill-batch:{sub_key}',
                rec.entry_id,
                {
                    'amount': str(amt),
                    'date': bill.trade_date.isoformat(),
                    'reason': reason,
                    'method': bill.bill_type,
                    'account': bill.account,
                    'reference': bill.reference_code,
                    'reconciliation': rec.pk,
                },
                bank_allocation=True,
            )
            payment = Payment.objects.get(pk=pay_res['id'])
            res = match_record(user, bill, payment, reason)
            matched_ids.append(res['id'])
        audit(
            user,
            'bill.batch_match',
            bill,
            count=len(matched_ids),
            matches=matched_ids,
            total_amount=f'{total_amt:.2f}',
            reason=reason,
        )
        return {'bill': bill.pk, 'count': len(matched_ids), 'total_amount': f'{total_amt:.2f}', 'matches': matched_ids}

    return bill_action(actor, key, 'bill.batch_match', {'bill': bill_id, 'data': data}, execute)


def unmatch(actor, key, match_id, data):
    initial = lookup(BillMatch, match_id)

    def execute(user, project):
        fields(data, {'reason'})
        if project.status == 'closed':
            raise Conflict('项目已结项，不能撤销承兑汇票核销。')
        Entry.objects.select_for_update().get(pk=initial.payment.entry_id)
        bill = AcceptanceBill.objects.select_for_update().get(pk=initial.bill_id)
        if bill.project_id and bill.project.status == 'closed':
            raise Conflict('承兑汇票所属项目已结项，不能撤销核销。')
        source = BillMatch.objects.select_for_update().get(pk=initial.pk)
        if source.reversal_of_id or BillMatch.objects.filter(reversal_of=source).exists():
            raise Conflict('此票据核销已撤销。')
        reversal = save(
            BillMatch(
                bill=source.bill,
                payment=source.payment,
                amount=-source.amount,
                reason=text(data, 'reason'),
                reversal_of=source,
            ),
            user,
        )
        return audit(user, 'bill.unmatch', reversal, original=source.pk)

    return project_action(
        actor,
        key,
        'bill.unmatch',
        initial.payment.entry.project_id,
        {'match': match_id, 'data': data},
        FINANCE,
        execute,
    )


def check_close(project, *, lock=True):
    """结项前的承兑汇票检查。lock=False 供只读推进检查使用。"""
    qs = AcceptanceBill.objects.filter(
        Q(project=project) | Q(matches__payment__entry__project=project),
        void_reason='',
    ).distinct()
    if lock:
        qs = list(
            AcceptanceBill.objects.filter(pk__in=qs.values('pk'))
            .select_for_update()
            .order_by('pk')
            .values_list('pk', flat=True)
        )
    if with_remaining(AcceptanceBill.objects.filter(pk__in=qs)).exclude(net_remaining=0).exists():
        raise Conflict('项目还有未认领或未核销的承兑汇票，请处理后结项。')


def _money(value):
    return f'{rounded(value):.2f}'


def pool_snapshot(today=None):
    """按票据包号码汇总在手未背书承兑汇票池与待核销汇总（返回 Decimal 与 date，供预测与摘要共用）。"""
    today = today or timezone.localdate()
    expiring_cutoff = today + timedelta(days=30)

    active = list(
        with_remaining(AcceptanceBill.objects.filter(void_reason=''))
        .select_related('project')
        .order_by('trade_date', 'pk')
    )
    in_total = ZERO
    out_total = ZERO
    unmatched_in = ZERO
    unmatched_in_count = 0
    unmatched_out = ZERO
    unmatched_out_count = 0
    by_bill_no = {}
    redemptions = {
        (r['bill__bill_type'], r['bill__bill_no']): r['total']
        for r in BankMatch.objects.filter(bill__void_reason='')
        .values('bill__bill_type', 'bill__bill_no')
        .annotate(total=Sum('amount'))
    }

    for bill in active:
        rem = max(ZERO, bill.net_remaining)
        slot = by_bill_no.setdefault((bill.bill_type, bill.bill_no), {'in': ZERO, 'out': ZERO, 'rep': None})
        if bill.direction == AcceptanceBill.Direction.IN:
            in_total += bill.amount
            slot['in'] += bill.amount
            if slot['rep'] is None or (bill.maturity_date is not None and slot['rep'].maturity_date is None):
                slot['rep'] = bill
            elif bill.maturity_date is not None:
                slot['rep'] = bill
            if rem > ZERO:
                unmatched_in += rem
                unmatched_in_count += 1
        else:
            out_total += bill.amount
            slot['out'] += bill.amount
            if rem > ZERO:
                unmatched_out += rem
                unmatched_out_count += 1

    on_hand_total = ZERO
    on_hand_bank = ZERO
    on_hand_commercial = ZERO
    expiring_30d = ZERO
    matured_on_hand = ZERO
    items = []

    for (kind, bill_no), slot in by_bill_no.items():
        on_hand = max(ZERO, slot['in'] - slot['out'] - redemptions.get((kind, bill_no), ZERO))
        rep = slot['rep']
        if on_hand <= ZERO or rep is None:
            continue
        on_hand_total += on_hand
        if rep.bill_type == AcceptanceBill.BillType.BANK:
            on_hand_bank += on_hand
        else:
            on_hand_commercial += on_hand
        mat = rep.maturity_date
        if mat is not None:
            if mat < today:
                matured_on_hand += on_hand
            elif mat <= expiring_cutoff:
                expiring_30d += on_hand
        items.append(
            {
                'bill_id': rep.pk,
                'bill_no': bill_no,
                'bill_type': rep.bill_type,
                'bill_type_label': rep.get_bill_type_display(),
                'on_hand': rounded(on_hand),
                'maturity_date': mat,
                'acceptor': rep.acceptor,
                'counterparty': rep.counterparty,
                'project': rep.project_id,
                'project_code': rep.project.code if rep.project_id else '',
            }
        )

    items.sort(key=lambda row: (row['maturity_date'] is None, row['maturity_date'] or today, -row['on_hand']))
    return {
        'as_of': today,
        'in_total': rounded(in_total),
        'out_total': rounded(out_total),
        'redeemed': rounded(sum(redemptions.values(), ZERO)),
        'on_hand_total': rounded(on_hand_total),
        'on_hand_bank': rounded(on_hand_bank),
        'on_hand_commercial': rounded(on_hand_commercial),
        'on_hand_count': len(items),
        'unmatched_in': rounded(unmatched_in),
        'unmatched_in_count': unmatched_in_count,
        'unmatched_out': rounded(unmatched_out),
        'unmatched_out_count': unmatched_out_count,
        'expiring_30d': rounded(expiring_30d),
        'matured_on_hand': rounded(matured_on_hand),
        'items': items,
    }


def pool_summary(today=None):
    """返回可序列化的在手承兑汇票池与待核销摘要。"""
    snap = pool_snapshot(today)
    return {
        'as_of': snap['as_of'].isoformat(),
        'in_total': _money(snap['in_total']),
        'out_total': _money(snap['out_total']),
        'redeemed': _money(snap['redeemed']),
        'on_hand_total': _money(snap['on_hand_total']),
        'on_hand_bank': _money(snap['on_hand_bank']),
        'on_hand_commercial': _money(snap['on_hand_commercial']),
        'on_hand_count': snap['on_hand_count'],
        'unmatched_in': _money(snap['unmatched_in']),
        'unmatched_in_count': snap['unmatched_in_count'],
        'unmatched_out': _money(snap['unmatched_out']),
        'unmatched_out_count': snap['unmatched_out_count'],
        'expiring_30d': _money(snap['expiring_30d']),
        'matured_on_hand': _money(snap['matured_on_hand']),
        'items': [
            {
                'bill_id': row['bill_id'],
                'bill_no': row['bill_no'],
                'bill_type': row['bill_type'],
                'bill_type_label': row['bill_type_label'],
                'on_hand': _money(row['on_hand']),
                'maturity_date': row['maturity_date'].isoformat() if row['maturity_date'] else '',
                'acceptor': row['acceptor'],
                'counterparty': row['counterparty'],
                'project': row['project'],
                'project_code': row['project_code'],
            }
            for row in snap['items'][:50]
        ],
    }
