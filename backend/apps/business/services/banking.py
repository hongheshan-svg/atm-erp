"""Bank evidence and allocation reuse Payment; bank records do not post a second cash ledger."""

import hashlib
import re
from contextlib import contextmanager

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.db.models import DecimalField, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Abs, Coalesce
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import FINANCE, require_role

from ..models import (
    BankMatch,
    BankOffset,
    BankRecord,
    CompanyExpense,
    Entry,
    HRPayrollItem,
    HRPayrollPeriod,
    Payment,
    Project,
    Reconciliation,
)
from . import bank_identity, finance
from .common import ZERO, audit, event_date, fields, identity, lookup, number, project_action, save, text
from .reconciliation import signed_number
from .reconciliation import used as reconciliation_used


def remaining(bank):
    if hasattr(bank, 'net_remaining'):
        return bank.net_remaining
    matched = bank.matches.aggregate(total=Sum('amount'))['total'] or ZERO
    returned = bank.returned_funds.aggregate(total=Sum('amount'))['total'] or ZERO
    refunds = bank.return_sources.aggregate(total=Sum('amount'))['total'] or ZERO
    return abs(bank.amount) - matched - returned - refunds


def with_remaining(queryset):
    def total(model, field):
        values = (
            model.objects.filter(**{field: OuterRef('pk')}).values(field).annotate(total=Sum('amount')).values('total')
        )
        return Coalesce(Subquery(values), Value(ZERO), output_field=DecimalField(max_digits=18, decimal_places=2))

    return queryset.annotate(
        net_remaining=Abs(F('amount'))
        - total(BankMatch, 'bank')
        - total(BankOffset, 'source')
        - total(BankOffset, 'returned')
    )


def cash_amount(payment):
    return payment.amount if payment.entry.kind == 'receivable' else -payment.amount


def check_review(bank):
    if bank.needs_review:
        raise Conflict('此银行流水缺少对方户名，请先核实户名并记录依据。')


def review(actor, key, bank_id, data):
    from .bank_import import UNKNOWN  # bank_import 依赖本模块，调用时再取，避免循环导入。

    def execute(user):
        fields(data, {'counterparty', 'reason'})
        bank = BankRecord.objects.select_for_update().get(pk=bank_id)
        if not bank.needs_review or bank.void_reason:
            raise Conflict('仅可核实待核实且未作废的银行流水。')
        name = text(data, 'counterparty', maximum=150)
        if name == UNKNOWN:
            raise Conflict('请填写核实后的实际户名。')
        reason = text(data, 'reason', default='') or '核实户名'
        bank.counterparty = name
        bank.needs_review = False
        save(bank, user)
        return audit(user, 'bank.review', bank, counterparty=name, reason=reason)

    return bank_action(actor, key, 'bank.review', {'id': bank_id, 'data': data}, execute)


def set_project(actor, key, bank_id, data):
    """调整或清空银行流水的归属项目（自动标错或登记时选错）；已有生效匹配时须先撤销匹配。"""

    def execute(user):
        fields(data, {'project', 'reason'})
        bank = BankRecord.objects.select_for_update().get(pk=bank_id)
        if bank.void_reason:
            raise Conflict('已作废的银行流水不能调整项目。')
        raw = data.get('project')
        project = None if raw in (None, '') else lookup(Project, raw, 'project')
        if (project and project.pk) == bank.project_id:
            raise ValidationError({'project': '归属项目没有变化。'})
        # 与「作废误录」同一口径：还有任何净认领、匹配、退回或互转占用金额，就不能改项目。
        if remaining(bank) != abs(bank.amount):
            raise Conflict('此流水已有认领、匹配或退回关联，请先撤销后再调整项目。')
        reason = text(data, 'reason', default='') or ('清空归属项目' if project is None else '调整归属项目')
        before = bank.project_id
        bank.project = project
        save(bank, user)
        return audit(user, 'bank.set-project', bank, before=before, after=bank.project_id, reason=reason)

    return bank_action(actor, key, 'bank.set-project', {'id': bank_id, 'data': data}, execute)


def batch_review(actor, key, data):
    """财务一次原子批量核实多条缺失户名银行流水的对方户名（如月度手续费、银行结息等）。"""
    from .bank_import import UNKNOWN

    def execute(user):
        fields(data, {'ids', 'counterparty', 'reason'})
        raw_ids = data.get('ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValidationError({'ids': '请至少选择一条待核实户名的银行流水。'})
        if len(raw_ids) > 100:
            raise ValidationError({'ids': '单次批量核实最多支持 100 条银行流水。'})
        ids = []
        seen = set()
        for idx, raw_id in enumerate(raw_ids):
            bid = identity(raw_id, f'ids.{idx}')
            if bid in seen:
                raise ValidationError({'ids': '存在重复的银行流水 ID。'})
            seen.add(bid)
            ids.append(bid)
        name = text(data, 'counterparty', maximum=150)
        if name == UNKNOWN:
            raise Conflict('请填写核实后的实际户名。')
        reason = text(data, 'reason', default='') or '批量核实户名'
        accounts = list(BankRecord.objects.filter(pk__in=ids).values_list('account', flat=True))
        if len(accounts) != len(ids):
            raise ValidationError({'ids': '存在无效或已删除的银行流水。'})
        bank_identity.lock_accounts(accounts)
        banks = list(BankRecord.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
        if len(banks) != len(ids):
            raise ValidationError({'ids': '存在无效或已删除的银行流水。'})
        for bank in banks:
            if not bank.needs_review or bank.void_reason:
                raise Conflict(f'银行流水（ID {bank.pk}）已作废或不属于待核实户名状态，请刷新后重试。')
        for bank in banks:
            bank.counterparty = name
            bank.needs_review = False
            save(bank, user)
            audit(user, 'bank.review', bank, counterparty=name, reason=reason)
        audit(
            user,
            'bank.batch_review',
            banks[0],
            count=len(banks),
            ids=[b.pk for b in banks],
            counterparty=name,
            reason=reason,
        )
        return {'count': len(banks), 'ids': [b.pk for b in banks], 'counterparty': name}

    return bank_action(actor, key, 'bank.batch_review', {'data': data}, execute)


def bank_action(actor, key, operation, payload, execute):
    return perform(
        actor=actor,
        key=key,
        operation=operation,
        payload=payload,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


DUPLICATE_REFERENCE = '此账户和银行流水号已登记，请核对流水号或打开原记录。'


@contextmanager
def duplicate_reference():
    """A competing insert may win after our precheck but before full_clean validates the constraint."""
    duplicate = {'reference': DUPLICATE_REFERENCE}
    try:
        yield
    except DjangoValidationError as exc:
        constraint = next(c for c in BankRecord._meta.constraints if c.name == 'lean_bank_reference_unique')
        if exc.messages == [constraint.get_violation_error_message()]:
            raise Conflict(duplicate) from exc
        raise
    except IntegrityError as exc:
        cause = exc.__cause__
        sqlstate = getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None)
        constraint = getattr(getattr(cause, 'diag', None), 'constraint_name', None)
        if sqlstate == '23505' and constraint == 'lean_bank_reference_unique':
            raise Conflict(duplicate) from exc
        raise


def insert_record(user, data, *, import_evidence=None, defer_project=False):
    """Validate and insert one bank record inside the caller's perform (transaction, authorization, receipt).

    Callers wrap it in duplicate_reference(). A signed bank import calls it once per new row under its single
    batch perform, which already re-fetched and authorized the user and holds the import and account locks.
    """
    duplicate = {'reference': DUPLICATE_REFERENCE}
    fields(data, {'project', 'amount', 'date', 'account', 'reference', 'counterparty', 'reason'})
    project = lookup(Project, data['project'], 'project') if data.get('project') else None
    # An actual bank movement must be recordable even if its project is already closed.
    if project:
        Project.objects.select_for_update().get(pk=project.pk)
    amount = signed_number(data.get('amount'), 'amount')
    if not amount:
        raise Conflict('银行金额不能为零，收入填正数，支出填负数。')
    account = text(data, 'account', maximum=100)
    reference = text(data, 'reference', maximum=100)
    reason_val = text(data, 'reason', default='') or '登记银行流水'
    if not import_evidence:
        compact_ref = re.sub(r'[\s-]', '', reference)
        if re.fullmatch(r'\d{28,32}(?::\d+-\d+)?', compact_ref) or re.search(
            r'承兑汇票|电票背书|银承背书|商承背书', f'{reference} {reason_val}'
        ):
            raise ValidationError(
                {
                    'reference': (
                        '检测到电子承兑汇票票据号或承兑背书记录，请到「收付款 → 承兑汇票」登记，'
                        '切勿混入银行流水以免造成银行账户推算余额偏差。'
                    )
                }
            )
    date = event_date(data)
    bank_identity.lock_accounts([account])
    if BankRecord.objects.filter(account=account, reference=reference, void_reason='').exists():
        raise Conflict(duplicate)
    # Imports resolve their own aliases first (bank_import.existing); only a manual entry can add a
    # second copy of a recorded Huaxia transfer under the other reference spelling.
    alias = not import_evidence and bank_identity.recorded_aliases(account, reference, date).order_by('pk').first()
    if alias:
        raise Conflict(
            {
                'reference': (
                    f'此账户已登记同一笔银行流水（记录 ID {alias.pk}，流水号“{alias.reference}”，{alias.date}）：'
                    '华夏银行核心流水号与“日期:核心流水号”视为同一笔交易，请打开原记录核对，不要重复登记。'
                )
            }
        )
    bank = save(
        BankRecord(
            project=project,
            amount=amount,
            date=date,
            account=account,
            reference=reference,
            counterparty=text(data, 'counterparty', maximum=150),
            reason=text(data, 'reason', default='') or '登记银行流水',
            # Internal signed-import evidence is part of the first insert, never a public request field.
            **(import_evidence or {}),
        ),
        user,
    )
    audit(user, 'bank.create', bank)
    from .bank_accounts import register

    # 账号未登记时补一条本公司账户；导入流水带着按文件格式识别出的银行，顺带补上开户行。
    register(user, account, (import_evidence or {}).get('source', {}).get('bank', ''))
    # 对方户名或历史账号只对上唯一项目时直接标项目（不动钱）；认领、核销仍由财务确认。
    from .bank_suggest import tag_project

    # 新登记的流水还没有任何匹配，未匹配金额就是全额；导入时整批共用一个往来单位索引。
    bank.net_remaining = abs(bank.amount)
    if not defer_project:
        tag_project(user, bank)
    return bank


def create(actor, key, data):
    with duplicate_reference():
        return bank_action(actor, key, 'bank.create', data, lambda user: {'id': insert_record(user, data).pk})


def closed_project(bank):
    return (bank.project_id and bank.project.status == 'closed') or bank.matches.filter(
        payment__isnull=False, payment__entry__project__status='closed'
    ).exists()


def return_unclaimed(actor, key, bank_id, data, *, reverse=False):
    def execute(user):
        fields(data, {'offset', 'reason'} if reverse else {'returned', 'amount', 'reason'})
        original = (
            lookup(BankOffset, data.get('offset'), 'offset', source_id=bank_id, kind=BankOffset.Kind.RETURN)
            if reverse
            else None
        )
        returned_id = original.returned_id if original else lookup(BankRecord, data.get('returned'), 'returned').pk
        bank_identity.lock_accounts(
            BankRecord.objects.filter(pk__in=[bank_id, returned_id]).values_list('account', flat=True)
        )
        records = {
            b.pk: b for b in BankRecord.objects.select_for_update().filter(pk__in=[bank_id, returned_id]).order_by('pk')
        }
        source, returned = records[bank_id], records[returned_id]
        reason = text(data, 'reason')
        if reverse:
            original = BankOffset.objects.select_for_update().get(pk=original.pk)
            if original.reversal_of_id or BankOffset.objects.filter(reversal_of=original).exists():
                raise Conflict('该退回关联已撤销。')
            if closed_project(source) or closed_project(returned):
                raise Conflict('相关项目已结项，请先重新打开。')
            amount = -original.amount
        else:
            check_review(source)
            check_review(returned)
            amount = number(data.get('amount'), 'amount', positive=True)
            if source.void_reason or returned.void_reason or source.amount <= 0 or returned.amount >= 0:
                raise Conflict('请选择原银行收入及实际退回的银行支出记录。')
            if source.account != returned.account or source.counterparty != returned.counterparty:
                raise Conflict('退回账户或对方户名不一致，请核对银行记录。')
            if source.project_id and returned.project_id and source.project_id != returned.project_id:
                raise Conflict('退回记录属于其他项目。')
            if amount > min(remaining(source), remaining(returned)):
                raise Conflict('退回金额超过原未认领款或实际支出的未匹配余额。')
            for bank in (source, returned):
                reserved = sum(
                    (abs(p.amount) for p in bank_identity.unmatched(bank_identity.bank_payments(bank))), ZERO
                )
                if amount > remaining(bank) - reserved:
                    raise Conflict(
                        '该银行流水已有手工登记但尚未匹配的收付款，本次退回会占用已登记金额；'
                        '请先匹配已有收付款，原登记有误请先冲销，仅未使用的余款可关联退回。'
                    )
        offset = save(
            BankOffset(
                source=source,
                returned=returned,
                kind=BankOffset.Kind.RETURN,
                amount=amount,
                reason=reason,
                reversal_of=original,
            ),
            user,
        )
        return audit(user, 'bank.return-unclaimed.reverse' if reverse else 'bank.return-unclaimed', offset)

    return bank_action(
        actor,
        key,
        'bank.return-unclaimed.reverse' if reverse else 'bank.return-unclaimed',
        {'bank': bank_id, 'data': data},
        execute,
    )


def internal_transfer(actor, key, bank_id, data, *, reverse=False):
    """不同公司银行账户之间的内部资金互转（一出一入成对抵消），不虚增收入与费用。"""

    def execute(user):
        fields(data, {'offset', 'reason'} if reverse else {'counterpart', 'amount', 'reason'})
        if reverse:
            offset_id = identity(data.get('offset'), 'offset')
            original = get_object_or_404(
                BankOffset.objects.filter(Q(source_id=bank_id) | Q(returned_id=bank_id)),
                pk=offset_id,
                kind=BankOffset.Kind.TRANSFER,
            )
            pair_ids = [original.source_id, original.returned_id]
            bank_identity.lock_accounts(BankRecord.objects.filter(pk__in=pair_ids).values_list('account', flat=True))
            records = {b.pk: b for b in BankRecord.objects.select_for_update().filter(pk__in=pair_ids).order_by('pk')}
            source, returned = records[original.source_id], records[original.returned_id]
            original = BankOffset.objects.select_for_update().get(pk=original.pk)
            if original.reversal_of_id or BankOffset.objects.filter(reversal_of=original).exists():
                raise Conflict('该内部互转关联已撤销。')
            if closed_project(source) or closed_project(returned):
                raise Conflict('相关项目已结项，请先重新打开。')
            offset = save(
                BankOffset(
                    source=source,
                    returned=returned,
                    kind=BankOffset.Kind.TRANSFER,
                    amount=-original.amount,
                    reason=text(data, 'reason'),
                    reversal_of=original,
                ),
                user,
            )
            return audit(user, 'bank.internal-transfer.reverse', offset)

        other_id = lookup(BankRecord, data.get('counterpart'), 'counterpart').pk
        if other_id == bank_id:
            raise Conflict('请选择另一笔不同账户的银行流水进行内部互转核销。')
        pair_ids = [bank_id, other_id]
        bank_identity.lock_accounts(BankRecord.objects.filter(pk__in=pair_ids).values_list('account', flat=True))
        records = {b.pk: b for b in BankRecord.objects.select_for_update().filter(pk__in=pair_ids).order_by('pk')}
        first, second = records[bank_id], records[other_id]
        check_review(first)
        check_review(second)
        if first.void_reason or second.void_reason:
            raise Conflict('已作废的银行流水不能进行内部互转核销。')
        if first.amount * second.amount >= ZERO:
            raise Conflict('内部账户互转必须为一笔银行收入与一笔银行支出配对。')
        incoming, outgoing = (first, second) if first.amount > ZERO else (second, first)
        if incoming.account == outgoing.account:
            raise Conflict('内部账户互转必须为不同银行账户之间的一出一入；同账户退回请使用「关联未认领款退回」。')
        if incoming.project_id or outgoing.project_id:
            raise Conflict('已指定项目的银行流水不能按内部账户互转核销。')
        amount = number(data.get('amount'), 'amount', positive=True)
        if amount > min(remaining(incoming), remaining(outgoing)):
            raise Conflict('互转金额超过收款或付款流水的待匹配余额。')
        for bank in (incoming, outgoing):
            reserved = sum((abs(p.amount) for p in bank_identity.unmatched(bank_identity.bank_payments(bank))), ZERO)
            if amount > remaining(bank) - reserved:
                raise Conflict(
                    '该银行流水已有手工登记但尚未匹配的收付款，本次互转核销会占用已登记金额；'
                    '请先匹配已有收付款，原登记有误请先冲销。'
                )
        reason = text(data, 'reason', default='') or '内部账户互转核销'
        offset = save(
            BankOffset(
                source=incoming,
                returned=outgoing,
                kind=BankOffset.Kind.TRANSFER,
                amount=amount,
                reason=reason,
            ),
            user,
        )
        return audit(
            user,
            'bank.internal-transfer',
            offset,
            source=incoming.pk,
            returned=outgoing.pk,
            amount=str(amount),
        )

    return bank_action(
        actor,
        key,
        'bank.internal-transfer.reverse' if reverse else 'bank.internal-transfer',
        {'bank': bank_id, 'data': data},
        execute,
    )


def void(actor, key, bank_id, data):
    def execute(user):
        fields(data, {'reason'})
        bank_identity.lock_accounts([lookup(BankRecord, bank_id).account])
        bank = BankRecord.objects.select_for_update().get(pk=bank_id)
        if bank.void_reason or remaining(bank) != abs(bank.amount):
            raise Conflict('银行记录已作废或还有有效匹配，请先撤销匹配。')
        bank.void_reason = text(data, 'reason')
        save(bank, user)
        return audit(user, 'bank.void', bank, reason=bank.void_reason)

    return bank_action(actor, key, 'bank.void', {'id': bank_id, 'data': data}, execute)


def match_record(user, bank, payment, reason):
    check_review(bank)
    if bank.void_reason or payment.reversal_of_id or Payment.objects.filter(reversal_of=payment).exists():
        raise Conflict('已作废银行记录或已冲销流水不能匹配。')
    if bank.project_id and bank.project_id != payment.entry.project_id:
        raise Conflict('此银行记录已指定其他项目，不能跨项目匹配。')
    if payment.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
        raise Conflict('该收付款流水已匹配银行记录。')
    cash = cash_amount(payment)
    if cash * bank.amount <= 0 or abs(cash) > remaining(bank):
        raise Conflict('银行方向或未匹配金额与收付款不一致。')
    if payment.method != 'bank' or payment.account != bank.account:
        raise Conflict('请核对收付款的银行结算方式和账户标识。')
    if payment.reference and not bank_identity.reference_matches(bank, payment.reference, payment.date):
        raise Conflict('银行流水号不一致，请核对原始记录。')
    reserved = sum(
        (abs(p.amount) for p in bank_identity.unmatched(bank_identity.bank_payments(bank)).exclude(pk=payment.pk)), ZERO
    )
    if abs(cash) > remaining(bank) - reserved:
        raise Conflict('银行余额还需匹配同笔已登记收付款，请先核对这些记录，不能重复占用其金额。')
    result = save(BankMatch(bank=bank, payment=payment, amount=abs(cash), reason=reason), user)
    return audit(user, 'bank.match', result)


def match(actor, key, bank_id, data, *, allocate=False):
    source = lookup(Entry if allocate else Payment, data.get('entry' if allocate else 'payment'))
    entry = source if allocate else source.entry

    def execute(user, project):
        fields(data, {'entry', 'amount', 'reason', 'reconciliation'} if allocate else {'payment', 'reason'})
        Entry.objects.select_for_update().get(pk=entry.pk)
        bank_identity.lock_accounts([lookup(BankRecord, bank_id).account])
        bank = BankRecord.objects.select_for_update().get(pk=bank_id)
        check_review(bank)
        reason = text(data, 'reason', default='') or ('认领银行流水' if allocate else '匹配银行流水')
        if allocate:
            if bank.amount <= 0 or bank.void_reason:
                raise Conflict('只能认领有效的银行收入；支出请匹配已经核准登记的付款流水。')
            amount = number(data.get('amount'), 'amount', positive=True)
            if amount > remaining(bank):
                raise Conflict('认领金额超过银行待认领余额。')
            # Re-checked after the entry and bank locks: a manual record of this same transfer must be
            # matched, not claimed again. Matched records are already within the bank's remaining amount.
            registered = (
                bank_identity.unmatched(bank_identity.bank_payments(bank))
                .select_related('entry')
                .order_by('pk')
                .first()
            )
            if registered:
                raise Conflict(
                    f'该银行流水已在款项“{registered.entry.title}”手工登记过收付款（流水ID {registered.pk}），'
                    '请先用“匹配已有收付款”把该笔匹配到此银行记录；匹配后若仍有待认领余额，可继续认领到其他款项。'
                    '原登记有误请先冲销后再认领。'
                )
            is_refund = entry.kind != 'receivable'
            inner_key = hashlib.sha256(f'{bank.pk}:{key}'.encode()).hexdigest()
            result = finance.pay(
                user,
                f'bank-allocation:{inner_key}',
                entry.pk,
                {
                    'amount': str(amount),
                    'date': bank.date.isoformat(),
                    'reason': reason,
                    'method': 'bank',
                    'account': bank.account,
                    'reference': bank.reference,
                    **({'reconciliation': data['reconciliation']} if data.get('reconciliation') else {}),
                },
                refund=is_refund,
                bank_allocation=True,
            )
            payment = Payment.objects.get(pk=result['id'])
        else:
            payment = Payment.objects.select_for_update().get(pk=source.pk)
        return match_record(user, bank, payment, reason)

    return project_action(
        actor,
        key,
        'bank.allocate' if allocate else 'bank.match',
        entry.project_id,
        {'bank': bank_id, 'data': data},
        FINANCE,
        execute,
    )


# 工资表各部分应付合计：社保、公积金按单位加个人一并代缴，个税为代扣个税。
PAYROLL_PARTS = {
    '': ('实发工资', ('net_pay',)),
    'social_security': ('社保', ('social_security_personal', 'social_security_company')),
    'housing_fund': ('公积金', ('housing_fund_personal', 'housing_fund_company')),
    'income_tax': ('个税', ('income_tax',)),
}


def payroll_unmatched(periods):
    """各工资表各部分的应付合计、已核销与未核销金额：{period_id: {part: (total, matched, unmatched)}}。"""
    ids = [period.pk for period in periods]
    sums = {}
    for name in {name for _, names in PAYROLL_PARTS.values() for name in names}:
        sums[name] = dict(
            HRPayrollItem.objects.filter(period__in=ids)
            .values('period_id')
            .annotate(total=Sum(name))
            .values_list('period_id', 'total')
        )
    matched = {}
    for period_id, part, total in (
        BankMatch.objects.filter(payroll_period__in=ids)
        .values('payroll_period_id', 'payroll_part')
        .annotate(total=Sum('amount'))
        .values_list('payroll_period_id', 'payroll_part', 'total')
    ):
        matched[(period_id, part)] = total or ZERO
    result = {}
    for period_id in ids:
        result[period_id] = {}
        for part, (_, names) in PAYROLL_PARTS.items():
            total = sum((sums[name].get(period_id) or ZERO for name in names), ZERO)
            done = matched.get((period_id, part), ZERO)
            result[period_id][part] = (total, done, max(ZERO, total - done))
    return result


def match_payroll(actor, key, bank_id, data):
    """将银行出账流水与已批准发放的月度工资表匹配核销：实发工资代发，或社保、公积金、个税代缴。"""
    fields(data, {'payroll_period', 'part', 'amount', 'reason'})
    period_id = lookup(HRPayrollPeriod, data.get('payroll_period'), 'payroll_period').pk
    part = data.get('part') or ''
    if part not in PAYROLL_PARTS:
        raise ValidationError({'part': '请选择实发工资、社保、公积金或个税。'})
    label = PAYROLL_PARTS[part][0]

    def execute(user):
        bank_ref = lookup(BankRecord, bank_id, 'bank')
        bank_identity.lock_accounts([bank_ref.account])
        bank = BankRecord.objects.select_for_update().get(pk=bank_ref.pk)
        check_review(bank)
        if bank.void_reason or bank.amount >= ZERO:
            raise Conflict('工资核销必须匹配有效的银行支出流水（负金额）。')
        period = HRPayrollPeriod.objects.select_for_update().get(pk=period_id)
        if period.status != HRPayrollPeriod.Status.PAID:
            raise Conflict('仅已批准发放的月度工资表可以与银行流水匹配核销。')
        _, _, unmatched = payroll_unmatched([period])[period.pk][part]
        amount = number(data.get('amount'), 'amount', positive=True)
        if amount > remaining(bank):
            raise Conflict('核销金额超过该银行流水的待匹配余额。')
        if amount > unmatched:
            raise Conflict(f'核销金额超过 {period.month} 工资表未核销{label}余额（剩余 {unmatched:.2f} 元）。')
        default = f'核销 {period.month} 月度工资代发' if not part else f'核销 {period.month} {label}代缴'
        reason = text(data, 'reason', default='') or default
        created = save(
            BankMatch(bank=bank, payroll_period=period, payroll_part=part, amount=amount, reason=reason), user
        )
        return audit(
            user, 'bank.match', created, payroll_period=period.pk, month=period.month, part=part, amount=str(amount)
        )

    return bank_action(actor, key, 'bank.match_payroll', {'bank': bank_id, 'data': data}, execute)


def match_company_expense(actor, key, bank_id, data):
    """将银行出账流水与公司级运营费用匹配核销。"""
    fields(data, {'company_expense', 'amount', 'reason'})
    exp_id = lookup(CompanyExpense, data.get('company_expense'), 'company_expense').pk

    def execute(user):
        bank_ref = lookup(BankRecord, bank_id, 'bank')
        bank_identity.lock_accounts([bank_ref.account])
        bank = BankRecord.objects.select_for_update().get(pk=bank_ref.pk)
        check_review(bank)
        if bank.void_reason or bank.amount >= ZERO:
            raise Conflict('公司费用核销必须匹配有效的银行支出流水（负金额）。')
        exp = CompanyExpense.objects.select_for_update().get(pk=exp_id)
        if exp.cancelled:
            raise Conflict('已取消的公司费用不能核销银行流水。')
        already = exp.bank_matches.aggregate(total=Sum('amount'))['total'] or ZERO
        unmatched = max(ZERO, exp.amount - already)
        amount = number(data.get('amount'), 'amount', positive=True)
        if amount > remaining(bank):
            raise Conflict('核销金额超过该银行流水的待匹配余额。')
        if amount > unmatched:
            raise Conflict(f'核销金额超过该公司费用未核销余额（剩余 {unmatched:.2f} 元）。')
        reason = text(data, 'reason', default='') or f'核销公司费用：{exp.title}'
        created = save(BankMatch(bank=bank, company_expense=exp, amount=amount, reason=reason), user)
        return audit(user, 'bank.match', created, company_expense=exp.pk, amount=str(amount))

    return bank_action(actor, key, 'bank.match_company_expense', {'bank': bank_id, 'data': data}, execute)


def match_non_operating(actor, key, bank_id, data):
    """核销非项目、非经营费用类银行往来（银行结息、贷款本息、备用金存取、员工借还、手续费、认证/押金等）。"""
    fields(data, {'kind', 'amount', 'reason'})
    kind = text(data, 'kind', maximum=30)
    if kind not in BankMatch.NonOperatingKind.values:
        raise ValidationError({'kind': '请选择有效的非经营往来分类。'})

    def execute(user):
        bank_ref = lookup(BankRecord, bank_id, 'bank')
        bank_identity.lock_accounts([bank_ref.account])
        bank = BankRecord.objects.select_for_update().get(pk=bank_ref.pk)
        check_review(bank)
        if bank.void_reason:
            raise Conflict('已作废的银行流水不能核销。')
        if bank.project_id:
            raise Conflict('已指定项目的银行流水请通过项目收付款匹配或认领，不能按非经营往来核销。')
        amount = number(data.get('amount'), 'amount', positive=True)
        if amount > remaining(bank):
            raise Conflict('核销金额超过该银行流水的待匹配余额。')
        reserved = sum((abs(p.amount) for p in bank_identity.unmatched(bank_identity.bank_payments(bank))), ZERO)
        if amount > remaining(bank) - reserved:
            raise Conflict('该银行流水已有手工登记但尚未匹配的收付款，请先匹配或冲销原登记。')
        label = BankMatch.NonOperatingKind(kind).label
        reason = text(data, 'reason', default='') or f'非经营往来核销：{label}'
        created = save(BankMatch(bank=bank, non_operating_kind=kind, amount=amount, reason=reason), user)
        from .boss_approval import other_paid

        other_paid(user, created, bank)
        return audit(user, 'bank.match_non_operating', created, kind=kind, amount=str(amount))

    return bank_action(actor, key, 'bank.match_non_operating', {'bank': bank_id, 'data': data}, execute)


def batch_match(actor, key, bank_id, data):
    """一笔汇总银行流水一次原子批量核销多笔已确认应付对账授权（自动生成付款并匹配）或多笔既有未匹配收付款。"""

    def execute(user):
        fields(data, {'items', 'reason', 'original_po'})
        original_po = text(data, 'original_po', maximum=30) if 'original_po' in data else ''
        raw_items = data.get('items')
        if not isinstance(raw_items, list) or not raw_items:
            raise ValidationError({'items': '请至少选择一条待核销的应付对账单或收付款流水。'})
        if len(raw_items) > 100:
            raise ValidationError({'items': '单次批量核销最多支持 100 笔记录。'})
        reason = text(data, 'reason', default='') or '批量核销银行流水'

        has_rec = any(isinstance(row, dict) and row.get('reconciliation') is not None for row in raw_items)
        has_pay = any(isinstance(row, dict) and row.get('payment') is not None for row in raw_items)
        if original_po and not has_rec:
            raise ValidationError({'original_po': '按原 PO 付款请选择应付对账单。'})
        if has_rec and has_pay:
            raise ValidationError({'items': '批量核销每次仅支持同一种模式（全部按已确认对账单，或全部按既有收付款）。'})
        if not has_rec and not has_pay:
            raise ValidationError({'items': '每条明细必须指定 reconciliation 或 payment。'})

        bank_ref = lookup(BankRecord, bank_id, 'bank')
        if has_rec:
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
                raw_amt = row.get('amount')
                amt = number(raw_amt, 'amount', positive=True) if raw_amt not in (None, '') else None
                parsed.append((rec_id, amt))
            recs = list(
                Reconciliation.objects.filter(pk__in=[rid for rid, _ in parsed])
                .select_related('entry__project')
                .order_by('pk')
            )
            if len(recs) != len(parsed):
                raise ValidationError({'items': '存在无效或已删除的对账单。'})
            # 严格遵循全局锁序：Projects -> Entries -> BankAccount -> BankRecord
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
            bank_identity.lock_accounts([bank_ref.account])
            bank = BankRecord.objects.select_for_update().get(pk=bank_ref.pk)
            check_review(bank)
            if bank.void_reason or bank.amount >= ZERO:
                raise Conflict('按已确认应付对账单批量核销必须使用有效的银行支出流水（负金额）。')
            plan = []
            total_amt = ZERO
            for rec_id, explicit_amt in parsed:
                rec = rec_map[rec_id]
                if rec.status != 'confirmed':
                    raise Conflict(f'对账单 {rec.code} 尚未确认，不能用于批量付款核销。')
                if original_po and (not rec.entry.purchase_id or rec.entry.purchase.original_po != original_po):
                    raise Conflict('对账单不属于所选原 PO，请重新核对。')
                if rec.entry.kind != 'payable':
                    raise Conflict(f'对账单 {rec.code} 不是应付类对账单。')
                if bank.project_id and bank.project_id != rec.entry.project_id:
                    raise Conflict(f'此银行流水已指定其他项目，不能核销对账单 {rec.code}。')
                avail = rec.approved_amount - reconciliation_used(rec)
                if avail <= ZERO:
                    raise Conflict(f'对账单 {rec.code} 可用核准金额已用完。')
                amt = avail if explicit_amt is None else explicit_amt
                if amt > avail:
                    raise Conflict(f'对账单 {rec.code} 核销金额超过剩余可用核准金额（{avail:.2f} 元）。')
                plan.append((rec, amt))
                total_amt += amt
            if total_amt > remaining(bank):
                raise Conflict(f'本次批量核销总额 {total_amt:.2f} 元超过银行流水待匹配余额 {remaining(bank):.2f} 元。')
            registered = (
                bank_identity.unmatched(bank_identity.bank_payments(bank))
                .select_related('entry')
                .order_by('pk')
                .first()
            )
            if registered:
                raise Conflict(
                    f'该银行流水已有手工登记但尚未匹配的收付款（{registered.entry.title}，流水ID {registered.pk}），'
                    '请先使用「匹配已有收付款」或按收付款批量匹配。'
                )
            matched_ids = []
            for rec, amt in plan:
                sub_key = hashlib.sha256(f'{bank.pk}:{key}:rec:{rec.pk}'.encode()).hexdigest()
                pay_res = finance.pay(
                    user,
                    f'bank-batch:{sub_key}',
                    rec.entry_id,
                    {
                        'amount': str(amt),
                        'date': bank.date.isoformat(),
                        'reason': reason,
                        'method': 'bank',
                        'account': bank.account,
                        'reference': bank.reference,
                        'reconciliation': rec.pk,
                    },
                    bank_allocation=True,
                )
                payment = Payment.objects.get(pk=pay_res['id'])
                res = match_record(user, bank, payment, reason)
                matched_ids.append(res['id'])
        else:
            pay_ids = []
            seen = set()
            for index, row in enumerate(raw_items):
                if not isinstance(row, dict):
                    raise ValidationError({'items': {index: '明细格式错误。'}})
                fields(row, {'payment'})
                pid = identity(row.get('payment'), 'payment')
                if pid in seen:
                    raise ValidationError({'items': {index: {'payment': '收付款流水重复。'}}})
                seen.add(pid)
                pay_ids.append(pid)
            payments = list(Payment.objects.filter(pk__in=pay_ids).select_related('entry__project').order_by('pk'))
            if len(payments) != len(pay_ids):
                raise ValidationError({'items': '存在无效的收付款流水。'})
            project_ids = sorted({p.entry.project_id for p in payments})
            entry_ids = sorted({p.entry_id for p in payments})
            list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by('pk'))
            list(Entry.objects.select_for_update().filter(pk__in=entry_ids).order_by('pk'))
            pay_map = {
                p.pk: p
                for p in Payment.objects.select_for_update(of=('self',))
                .select_related('entry__project')
                .filter(pk__in=pay_ids)
                .order_by('pk')
            }
            bank_identity.lock_accounts([bank_ref.account])
            bank = BankRecord.objects.select_for_update().get(pk=bank_ref.pk)
            check_review(bank)
            total_amt = sum((abs(cash_amount(pay_map[pid])) for pid in pay_ids), ZERO)
            if total_amt > remaining(bank):
                raise Conflict(f'本次批量匹配总额 {total_amt:.2f} 元超过银行流水待匹配余额 {remaining(bank):.2f} 元。')
            matched_ids = []
            for pid in pay_ids:
                res = match_record(user, bank, pay_map[pid], reason)
                matched_ids.append(res['id'])

        audit(
            user,
            'bank.batch_match',
            bank,
            count=len(matched_ids),
            matches=matched_ids,
            total_amount=f'{total_amt:.2f}',
            reason=reason,
        )
        return {'bank': bank.pk, 'count': len(matched_ids), 'total_amount': f'{total_amt:.2f}', 'matches': matched_ids}

    return bank_action(actor, key, 'bank.batch_match', {'bank': bank_id, 'data': data}, execute)


def unmatch(actor, key, match_id, data):
    initial = lookup(BankMatch, match_id)

    if initial.payment_id is None:

        def execute_non_payment(user):
            fields(data, {'reason'})
            bank_identity.lock_accounts([initial.bank.account])
            BankRecord.objects.select_for_update().get(pk=initial.bank_id)
            source = BankMatch.objects.select_for_update().get(pk=initial.pk)
            if source.reversal_of_id or BankMatch.objects.filter(reversal_of=source).exists():
                raise Conflict('此匹配已撤销，不能重复撤销。')
            reverse = save(
                BankMatch(
                    bank=source.bank,
                    payroll_period=source.payroll_period,
                    payroll_part=source.payroll_part,
                    company_expense=source.company_expense,
                    bill_id=source.bill_id,
                    non_operating_kind=source.non_operating_kind,
                    amount=-source.amount,
                    reversal_of=source,
                    reason=text(data, 'reason'),
                ),
                user,
            )
            from .boss_approval import other_unmatched

            if not source.bill_id:
                other_unmatched(user, source)
            return audit(user, 'bank.unmatch', reverse)

        return bank_action(actor, key, 'bank.unmatch', {'match': match_id, 'data': data}, execute_non_payment)

    def execute(user, project):
        fields(data, {'reason'})
        if project.status == 'closed':
            raise Conflict('项目已结项，请先重新打开后撤销银行匹配。')
        Entry.objects.select_for_update().get(pk=initial.payment.entry_id)
        bank_identity.lock_accounts([initial.bank.account])
        bank = BankRecord.objects.select_for_update().get(pk=initial.bank_id)
        if closed_project(bank):
            raise Conflict('此银行记录涉及已结项项目，请先重新打开相关项目后撤销匹配。')
        source = BankMatch.objects.select_for_update().get(pk=initial.pk)
        if source.reversal_of_id or BankMatch.objects.filter(reversal_of=source).exists():
            raise Conflict('此匹配已撤销，不能重复撤销。')
        reverse = save(
            BankMatch(
                bank=source.bank,
                payment=source.payment,
                amount=-source.amount,
                reversal_of=source,
                reason=text(data, 'reason'),
            ),
            user,
        )
        return audit(user, 'bank.unmatch', reverse)

    return project_action(
        actor,
        key,
        'bank.unmatch',
        initial.payment.entry.project_id,
        {'match': match_id, 'data': data},
        FINANCE,
        execute,
    )


def check_close(project, *, lock=True):
    """结项前的对账与银行款项检查。lock=False 供只读的推进检查使用：不加任何锁，判断与提示相同。"""
    if Reconciliation.objects.filter(entry__project=project, status__in=['pm_review', 'draft']).exists():
        raise Conflict('项目还有待采购经理复核、待确认或存在差异的对账单，请处理或作废后结项。')
    banks = BankRecord.objects.filter(
        Q(project=project) | Q(matches__payment__entry__project=project), void_reason=''
    ).distinct()
    if lock:
        # bank_identity 锁序：调用方已锁项目和款项，这里先锁排序后的全部账户，再按主键锁流水行，
        # 与导入、认领、退回同序，避免交叉等待。新的项目流水或匹配都要先拿项目锁，账户集合不会再增加。
        bank_identity.lock_accounts(banks.values_list('account', flat=True))
        banks = list(
            BankRecord.objects.filter(pk__in=banks.values('pk'))
            .select_for_update()
            .order_by('pk')
            .values_list('pk', flat=True)
        )
    # 加锁时先锁行、再另起一条语句一次算出余额：锁等待期间别人提交的认领也能看到，又不用逐条查三次。
    if with_remaining(BankRecord.objects.filter(pk__in=banks)).exclude(net_remaining=0).exists():
        raise Conflict('项目还有未认领或未匹配的银行款项，请处理后结项。')
    from . import bills

    bills.check_close(project, lock=lock)
