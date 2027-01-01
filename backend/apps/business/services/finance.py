from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import FINANCE

from ..models import Document, Entry, Payment, PaymentEvidence, StockMove, TimeEntry
from . import bank_identity, bill_identity
from .common import (
    MATERIAL_KINDS,
    RECEIPT_CREDIT_KINDS,
    ZERO,
    audit,
    day,
    event_date,
    fields,
    integer,
    lookup,
    number,
    project_action,
    rounded,
    save,
    state,
    text,
)
from .payment_terms import due_amount


def paid(entry):
    if hasattr(entry, 'net_paid'):
        return entry.net_paid
    return entry.payments.aggregate(total=Sum('amount'))['total'] or ZERO


def balance(entry):
    return entry.amount - entry.credit_amount - paid(entry)


BALANCE_KEYS = ['receivable', 'payable', 'overdue_receivable', 'overdue_payable', 'refund_out', 'refund_in']


def split_balance(entry, today):
    """One entry's outstanding balance as receivable/payable, its overdue part, or a refund owed.

    经营报表按项目汇总、收付款页按当前筛选汇总，两处共用这一条规则，口径不会分叉。
    """
    remaining = balance(entry)
    incoming = entry.kind == 'receivable'
    key = 'receivable' if incoming else 'payable'
    if remaining > ZERO:
        return {key: remaining, 'overdue_' + key: due_amount(entry, today)}
    if remaining < ZERO:
        return {'refund_out' if incoming else 'refund_in': -remaining}
    return {}


def balances(entries):
    """Outstanding totals for an already filtered entry queryset; the caller owns the scoping."""
    today = timezone.localdate()
    totals = dict.fromkeys(BALANCE_KEYS, ZERO)
    for entry in entries:
        for key, value in split_balance(entry, today).items():
            totals[key] += value
    return {key: str(rounded(value)) for key, value in totals.items()}


def duplicate_bank_payment(entry, account, reference, amount, date, *, incoming):
    """Reject a manual record of a bank transfer that is already registered and not yet matched to the bank.

    Payments already matched to a bank record are bounded by that record, so a remainder of the same transfer
    may still be registered and matched; the bank remainder caps how much more can be recorded.
    """
    from .banking import remaining

    banks, payments = bank_identity.manual_context(account, reference, date, incoming=incoming)
    unmatched = bank_identity.unmatched(payments)
    if unmatched.filter(entry=entry).exists():
        raise Conflict(
            '此款项已登记同账户、同银行流水号的同方向收付款，请核对是否重复登记；'
            '确为另一笔交易请核对流水号，原登记有误请先冲销。'
        )
    if banks:
        pending = sum((abs(payment.amount) for payment in unmatched), ZERO)
        left = sum((remaining(bank) for bank in banks), ZERO) - pending
        if amount > left:
            raise Conflict(
                f'该银行流水尚未匹配的金额只剩 {max(left, ZERO):.2f} 元，不足以再登记 {amount:.2f} 元；'
                '请核对是否重复登记，已到账部分请在银行流水中“认领到账”或“匹配已有收付款”。'
            )


def entry_action(actor, key, operation, entry_id, data, execute):
    entry = lookup(Entry, entry_id)

    def perform(user, project):
        current = get_object_or_404(Entry.objects.select_for_update(), pk=entry.pk, project=project)
        result = execute(user, current)
        # save() of this entry (cancel, due-date change) already restored hidden activity in this transaction.
        if not getattr(current, '_activity_restored', False) and balance(current) != ZERO:
            from .deletions import restore_entry_activity

            restore_entry_activity(user, current)
        return result

    return project_action(actor, key, operation, entry.project_id, {'entry': entry.pk, 'data': data}, FINANCE, perform)


def _closed_service_receivable(entry):
    """已结项项目仅允许对过保收费售后产生的应收单登记收款或冲销，其他款项仍须先重新打开项目。"""
    return entry.kind == 'receivable' and entry.task_id is not None and entry.task.kind == 'service'


def pay(actor, key, entry_id, data, *, refund=False, bank_allocation=False):
    operation = 'entry.refund' if refund else 'entry.pay'

    def execute(user, entry):
        fields(data, {'amount', 'date', 'reason', 'method', 'account', 'reference', 'document', 'reconciliation'})
        # Cancelled projects must remain able to settle refunds; closed projects must reopen first
        # except for paid out-of-warranty service receivables created directly after closure.
        if entry.project.status == 'closed' and not _closed_service_receivable(entry):
            raise Conflict('项目已结项，请先重新打开。')
        amount = number(data.get('amount'), 'amount', positive=True)
        account = text(data, 'account', default='', maximum=100)
        reference = text(data, 'reference', default='', maximum=100)
        remaining = balance(entry)
        if refund:
            if remaining >= 0 or amount > -remaining:
                raise Conflict('退款超过当前应退余额。')
            amount = -amount
        elif remaining <= 0 or amount > remaining:
            raise Conflict('收款超过当前未收余额。' if entry.kind == 'receivable' else '付款超过当前未付余额。')
        if entry.kind == 'payable' and entry.purchase_id and not refund and not bank_allocation:
            # 银行流水匹配只是登记已经发生的转账，不在此拦截；手工登记付款视为付款操作，适用审付分离。
            from .procurement_rules import purchase_approvers, require_separate_payer

            require_separate_payer(user, entry.amount, purchase_approvers(entry.purchase), '本采购单')
        from . import boss_approval
        from .reconciliation import authorize_payment

        going_out = boss_approval.outgoing(entry, refund=refund)
        if going_out and not bank_allocation:
            boss_approval.require_payment(user, [(entry, boss_approval.spent(entry) + abs(amount))])
        statement = authorize_payment(entry, data, amount, refund)
        method = text(data, 'method', default='', maximum=30)
        if method not in {'', 'bank', 'bank_acceptance', 'commercial_acceptance', 'cash', 'other'}:
            raise ValidationError({'method': '请选择银行转账、银行承兑、商业承兑、现金或其他。'})
        document = (
            lookup(Document, data['document'], 'document', project=entry.project, category='receipt')
            if data.get('document')
            else None
        )
        date = event_date(data)
        # 正常收付款说明选填，缺省记为动作名；退款属于纠错，仍须写明原因。
        reason = (
            text(data, 'reason')
            if refund
            else text(data, 'reason', default='') or ('登记收款' if entry.kind == 'receivable' else '登记付款')
        )
        bill_payment = method in bill_identity.METHODS
        if not bank_allocation and not reference and (bill_payment or method == 'bank'):
            # 没有号码就认不出与银行流水、承兑台账或已有登记是同一笔，会重复入账。
            raise ValidationError(
                {
                    'reference': '承兑汇票收付款请填写票据号码。'
                    if bill_payment
                    else '银行转账请填写银行流水号；现金收付请把结算方式改为“现金”。'
                }
            )
        if not bank_allocation and method == 'bank' and not account:
            # 银行流水按「账户 + 流水号」识别，缺账户时有流水号也对不上。
            raise ValidationError({'account': '银行转账请填写本方账户，须与银行流水的账户一致。'})
        if bill_payment and not bank_allocation:
            bill_identity.lock(reference)
        # Project/entry locks alone do not serialize the same bank transfer split across projects.
        # Allocation already holds this account lock; transaction advisory locks are reentrant.
        if reference or method == 'bank':
            bank_identity.lock_accounts([account])
        if bill_payment and not bank_allocation:
            bill_identity.check_manual(entry, reference, abs(amount), incoming=(entry.kind == 'receivable') != refund)
        elif not bank_allocation and reference:
            duplicate_bank_payment(
                entry, account, reference, abs(amount), date, incoming=(entry.kind == 'receivable') != refund
            )
        payment = save(
            Payment(
                entry=entry,
                reconciliation=statement,
                amount=amount,
                date=date,
                reason=reason,
                method=method,
                account=account,
                reference=reference,
                document=document,
            ),
            user,
        )
        audit(user, operation, entry, payment=payment.pk, amount=str(amount))
        if going_out and bank_allocation:
            boss_approval.paid_already(user, entry, date)
        return {'id': payment.pk}

    return entry_action(actor, key, operation, entry_id, data, execute)


def attach_evidence(actor, key, payment_id, data):
    original = lookup(Payment, payment_id)

    def execute(user, entry):
        fields(data, {'document', 'reason'})
        source = get_object_or_404(Payment.objects.select_for_update(), pk=original.pk, entry=entry)
        document = lookup(Document, data.get('document'), 'document', project=entry.project, category='receipt')
        if source.document_id == document.pk or source.evidence.filter(document=document).exists():
            raise Conflict('此凭证已关联到该流水，请刷新查看。')
        reason = text(data, 'reason', default='') or '补充收付凭证'
        evidence = save(PaymentEvidence(payment=source, document=document, reason=reason), user)
        audit(user, 'payment.evidence', source, document=document.pk, reason=evidence.reason)
        return {'id': evidence.pk}

    return entry_action(
        actor, key, 'payment.evidence', original.entry_id, {'payment': original.pk, 'data': data}, execute
    )


def reverse(actor, key, payment_id, data):
    original = lookup(Payment, payment_id)

    def execute(user, entry):
        fields(data, {'date', 'reason'})
        if entry.project.status == 'closed' and not _closed_service_receivable(entry):
            raise Conflict('项目已结项，请先重新打开。')
        if original.reference or original.method == 'bank':
            bank_identity.lock_accounts([original.account])
        source = get_object_or_404(Payment.objects.select_for_update(), pk=original.pk, entry=entry)
        if source.reversal_of_id or Payment.objects.filter(reversal_of=source).exists():
            raise Conflict('此流水不能再次冲销。')
        if source.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
            raise Conflict('该流水已与银行记录核对，请先撤销银行匹配，再冲销原流水。')
        if source.bill_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
            raise Conflict('该流水已与承兑汇票核对，请先撤销票据核销，再冲销原流水。')
        if paid(entry) - source.amount < 0:
            raise Conflict('冲销会使净付款为负，请先处理关联退款。')
        date = event_date(data)
        if date < source.date:
            raise ValidationError({'date': '冲销日期不能早于原收付款日期。'})
        payment = save(
            Payment(
                entry=entry,
                amount=-source.amount,
                date=date,
                reason=text(data, 'reason'),
                reversal_of=source,
            ),
            user,
        )
        return audit(user, 'payment.reverse', payment, original=source.pk)

    return entry_action(
        actor, key, 'payment.reverse', original.entry_id, {'payment': original.pk, 'data': data}, execute
    )


def expense(actor, key, data):
    def execute(user, project):
        fields(data, {'project', 'title', 'amount', 'due_date', 'paid', 'method'})
        state(project, {'active', 'delivering', 'warranty'})
        paid_now = data.get('paid', False)
        if not isinstance(paid_now, bool):
            raise ValidationError({'paid': '请选择是否已当场支付。'})
        # 已当场支付：到期日即实际支付日，同一事务内按全额登记付款，省去再找到这笔费用登记付款。
        due_date = event_date(data, 'due_date') if paid_now else day(data, 'due_date')
        method = text(data, 'method', default='', maximum=30) if paid_now else ''
        if paid_now and method not in {'bank', 'bank_acceptance', 'commercial_acceptance', 'cash', 'other'}:
            raise ValidationError({'method': '请选择银行转账、银行承兑、商业承兑、现金或其他。'})
        if not paid_now and data.get('method'):
            raise ValidationError({'method': '未当场支付时不填写支付方式。'})
        entry = save(
            Entry(
                project=project,
                kind='expense',
                title=text(data, 'title', maximum=150),
                amount=number(data.get('amount'), 'amount', positive=True),
                due_date=due_date,
            ),
            user,
        )
        from . import boss_approval

        if paid_now:
            boss_approval.require_payment(user, [(entry, entry.amount)])
        else:
            boss_approval.request_payment(user, [(entry, entry.amount)])
        result = audit(user, 'expense.create', entry, **({'paid': True} if paid_now else {}))
        if paid_now:
            payment = save(
                Payment(entry=entry, amount=entry.amount, date=due_date, reason='费用当场支付', method=method),
                user,
            )
            audit(user, 'entry.pay', entry, payment=payment.pk, amount=str(entry.amount))
        return result

    return project_action(actor, key, 'expense.create', data.get('project'), data, FINANCE, execute)


def cancel_expense(actor, key, entry_id, data):
    def execute(user, entry):
        fields(data, {'reason'})
        if entry.kind != 'expense' or entry.cancelled or entry.project.status == 'closed':
            raise Conflict('此费用当前不能取消。')
        if hasattr(entry, 'logistics_expense'):
            raise Conflict('该费用由「快递与物流费」单据生成，请前往「采购 → 快递与物流费」办理作废。')
        reason = text(data, 'reason')
        entry.cancelled = True
        entry.credit_amount = entry.amount
        save(entry, user)
        from .boss_approval import entry_closed

        entry_closed(user, entry, f'费用已取消：{reason}')
        return audit(user, 'expense.cancel', entry, reason=reason)

    return entry_action(actor, key, 'expense.cancel', entry_id, data, execute)


def adjust_due_date(actor, key, entry_id, data):
    """调整应收节点到期日（如合同约定发货后/验收后 N 天付款）：只改到期日，金额与已收流水不变，前后值留审计。"""

    def execute(user, entry):
        fields(data, {'due_date', 'reason', 'expected_due_date'})
        if entry.kind != 'receivable' or entry.cancelled:
            raise Conflict('只有未取消的应收款项可以调整到期日；采购应付按采购账期和实际收货计算。')
        if entry.project.status in {'closed', 'cancelled'}:
            raise Conflict('项目已结项或取消，不能调整到期日。')
        if balance(entry) <= ZERO:
            raise Conflict('该应收已结清或待退款，无需调整到期日。')
        expected = day(data, 'expected_due_date')
        if expected != entry.due_date:
            raise Conflict('到期日已被他人调整，请刷新后重试。')
        target = day(data, 'due_date')
        if target == entry.due_date:
            raise ValidationError({'due_date': '新到期日与当前到期日相同。'})
        reason = text(data, 'reason')
        before = entry.due_date
        entry.due_date = target
        if entry.awaiting_trigger:
            # 起算事件未发生时调整的是预计日期；事件发生后仍按事件日期加天数重算。
            entry.planned_date = target
        save(entry, user)
        return audit(user, 'entry.due_date', entry, before=before.isoformat(), after=target.isoformat(), reason=reason)

    return entry_action(actor, key, 'entry.due_date', entry_id, data, execute)


def cost(project):
    return costs([project.pk])[project.pk]


def costs(project_ids, *, work=None):
    """Shared grouped projection for project detail, budgets and management reports."""
    from django.db.models import Q

    result = {
        pk: dict(
            materials=ZERO,
            purchase_return_variance=ZERO,
            labor=ZERO,
            expenses=ZERO,
            auxiliary=ZERO,
            service_materials=ZERO,
            service_labor=ZERO,
            service_expenses=ZERO,
        )
        for pk in project_ids
    }
    moves = (
        StockMove.objects.filter(project_id__in=project_ids)
        .values('project_id')
        .annotate(
            materials=Sum('value', filter=Q(kind__in=MATERIAL_KINDS)),
            service_materials=Sum('value', filter=Q(kind__in=MATERIAL_KINDS, task__kind='service')),
            # 采购退货、反审冲回都按平均成本出库、按原价冲减应付，两者之差计入项目价差。
            returned=Sum('value', filter=Q(kind__in=RECEIPT_CREDIT_KINDS)),
            credit=Sum('supplier_credit', filter=Q(kind__in=RECEIPT_CREDIT_KINDS)),
        )
    )
    for row in moves:
        result[row['project_id']]['materials'] = -(row['materials'] or ZERO)
        result[row['project_id']]['service_materials'] = -(row['service_materials'] or ZERO)
        result[row['project_id']]['purchase_return_variance'] = -(row['returned'] or ZERO) - (row['credit'] or ZERO)
    effective = Q(reversal=None, reversal_of=None)
    coverage = (
        {
            'total_hours': Sum('hours', filter=effective),
            'missing': Sum('hours', filter=effective & Q(hourly_cost=0)),
        }
        if work is not None
        else {}
    )
    for row in (
        TimeEntry.objects.filter(task__project_id__in=project_ids)
        .values('task__project_id')
        .annotate(
            total=Sum('cost'),
            service_total=Sum('cost', filter=Q(task__kind='service')),
            **coverage,
        )
    ):
        if work is not None and row['total_hours']:
            work[row['task__project_id']] = row
        result[row['task__project_id']]['labor'] = row['total'] or ZERO
        result[row['task__project_id']]['service_labor'] = row['service_total'] or ZERO
    for row in (
        Entry.objects.filter(project_id__in=project_ids, kind='expense', cancelled=False)
        .values('project_id')
        .annotate(
            total=Sum('amount'),
            service_total=Sum(
                'amount',
                filter=Q(task__kind='service')
                | Q(expense_claim__category='service')
                | Q(expense_claim__task__kind='service'),
            ),
        )
    ):
        result[row['project_id']]['expenses'] = row['total'] or ZERO
        result[row['project_id']]['service_expenses'] = row['service_total'] or ZERO
    from . import auxiliary

    for pk, value in auxiliary.shares().items():
        if pk in result:
            result[pk]['auxiliary'] = value
    output = {}
    for pk, values in result.items():
        total = sum(
            values[name] for name in ('materials', 'purchase_return_variance', 'auxiliary', 'labor', 'expenses')
        )
        service_total = values['service_materials'] + values['service_labor'] + values['service_expenses']
        delivery_total = total - service_total
        output[pk] = {
            key: str(rounded(value))
            for key, value in {
                **values,
                'total': total,
                'service_total': service_total,
                'delivery_total': delivery_total,
            }.items()
        }
    return output


def record_contract(user, project, milestones):
    """Record validated sales milestones in the caller's signing transaction."""
    for row in milestones:
        save(Entry(project=project, kind='receivable', planned_date=row['due_date'], **row), user)
    sync_triggers(user, project)


def milestone_values(row):
    """签约与补充协议共用的收款节点校验：到期日填预计日期，可选起算事件和事件后天数。"""
    fields(row, {'title', 'amount', 'due_date', 'trigger', 'trigger_days'})
    trigger = row.get('trigger') or ''
    if trigger not in Entry.Trigger.values and trigger != '':
        raise ValidationError({'trigger': '请选择有效的收款起算事件。'})
    raw_days = row.get('trigger_days')
    days = integer({'trigger_days': raw_days or 0}, 'trigger_days', 0, maximum=365) if trigger else 0
    if not trigger and row.get('trigger_days') not in (None, '', 0, '0'):
        raise ValidationError({'trigger_days': '未选择起算事件时不能填写事件后天数。'})
    return {
        'title': text(row, 'title', maximum=150),
        'amount': number(row.get('amount'), 'amount', positive=True),
        'due_date': day(row, 'due_date'),
        'trigger': trigger,
        'trigger_days': days,
    }


def trigger_dates(project):
    """各起算事件在本项目实际发生的日期；尚未发生的事件不出现。只读交付与签约事实，不另记台账。"""
    from .execution import shipped_quantity

    result = {}
    sale = getattr(project, 'sale', None)
    if sale and not sale.is_deleted and sale.status == 'signed' and sale.contract_date:
        result['signed'] = sale.contract_date
    deliveries = list(project.deliveries.all())
    if deliveries:
        result['first_shipment'] = min(row.shipped_date for row in deliveries)
        if shipped_quantity(project) >= project.equipment_quantity:
            result['all_shipped'] = max(row.shipped_date for row in deliveries)
            if all(row.accepted_date for row in deliveries):
                result['all_accepted'] = max(row.accepted_date for row in deliveries)
                result['warranty_end'] = max(row.warranty_until for row in deliveries)
    return result


def sync_triggers(user, project):
    """起算事件发生后确定带起算事件的应收节点到期日；在签约、发货、验收的事务里调用。

    到期日 = 事件日期 + 天数，并记录起算日期。已起算的节点不再随交付记录变化：交付批次只能在验收后整理删除，
    回改会让已经通知客户的到期日漂移；之后的调整由财务「调整到期日」并留痕。
    """
    from datetime import timedelta

    dates = trigger_dates(project)
    changed = []
    pending = (
        project.entries.select_for_update()
        .filter(kind='receivable', cancelled=False, triggered_on__isnull=True)
        .exclude(trigger='')
    )
    for entry in pending:
        happened = dates.get(entry.trigger)
        if happened is None:
            continue
        before = entry.due_date
        entry.due_date = happened + timedelta(days=entry.trigger_days)
        entry.triggered_on = happened
        save(entry, user)
        audit(
            user,
            'entry.trigger',
            entry,
            trigger=entry.trigger,
            triggered_on=happened.isoformat(),
            before=before.isoformat(),
            after=entry.due_date.isoformat(),
        )
        changed.append(entry.pk)
    return changed
