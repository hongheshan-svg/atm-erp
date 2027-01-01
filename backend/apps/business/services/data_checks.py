"""Read-only checklist of historical records that today's rules would reject.

The rules added in this release only guard new operations; records written before them may still hold
those patterns. This module only lists them so finance can correct each record with the existing reversal,
void and cancel actions on the original form. It never writes, merges or repairs anything.

Every category is one grouped/windowed query plus a fixed number of preload queries, so the number of
queries does not grow with the number of problem records.
"""

from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    DecimalField,
    Exists,
    F,
    Func,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
    Window,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, NullIf, Substr
from django.utils import timezone
from django.utils.http import content_disposition_header
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict

from ..models import (
    AcceptanceBill,
    BankMatch,
    BankRecord,
    BillMatch,
    BOMLine,
    Delivery,
    Entry,
    Payment,
    PurchaseLine,
    PurchaseWarranty,
    Reconciliation,
    StockMove,
    TimeEntry,
)
from . import bank_accounts, bank_identity, bills, deletions, finance, tabular
from .banking import with_remaining
from .common import ZERO

CATEGORIES = {
    'duplicate-payments': '同一款项重复登记的银行收付款',
    'claim-manual': '认领与手工登记重复',
    'duplicate-banks': '疑似重复的银行记录',
    'bank-aliases': '华夏流水号不同写法的同一笔',
    'bank-balance-drift': '与银行对账单余额冲突的手工流水',
    'unmatched-bills': '未核销承兑汇票',
    'warranty-links': '采购质保关联异常',
    'deleted-open': '已删除但仍在办的记录',
    'duplicate-settlements': '同一应付存在多份结算依据',
    'bom-links': '采购明细缺少 BOM 关联',
    'unpriced-work': '未计人工成本的有效工时',
}
NOTICE = '只读核查，不会修改任何数据；请用原单上的冲销、作废、取消等动作处理。'
HEADERS = ['类别', '记录类型', '记录ID', '编号/标题', '项目编号', '金额', '问题说明', '原单路径']
FIELDS = ['category_label', 'record_type_label', 'record_id', 'title', 'project_code', 'amount', 'problem', 'path']
MONEY = DecimalField(max_digits=18, decimal_places=2)
# Cash direction: receipt or supplier refund received.
INCOMING = bank_identity.incoming_payments()
# Same "no import evidence" rule as bank_import.manual_suspect.
MANUAL_BANK = Q(import_fingerprint__isnull=True) & ~Q(source__has_key='bank') & ~Q(reference__startswith='IMPORT-')
LABELS = {resource: label for resource, (_, label) in deletions.RESOURCES.items()} | {
    'warranties': '采购质保',
    'time-entries': '工时',
    'acceptance-bills': '承兑汇票',
}


def finance_path(resource, pk):
    section = 'bank' if resource == 'bank-records' else 'bills' if resource == 'acceptance-bills' else resource
    return f'/finance?section={section}&resource={resource}&focus={pk}&project=all'


def row(category, resource, pk, title, project, amount, problem, path):
    return {
        'category': category,
        'category_label': CATEGORIES[category],
        'record_type': resource,
        'record_type_label': LABELS[resource],
        'record_id': pk,
        'title': title,
        'project_code': project.code if project else '',
        'amount': None if amount is None else f'{amount:.2f}',
        'problem': problem,
        'path': path,
    }


def direction(incoming):
    return '收入' if incoming else '支出'


def bank_payments():
    """Unreversed payments carrying a reference, with their cash direction and live bank/bill match."""
    live_bank = BankMatch.objects.filter(payment=OuterRef('pk'), reversal_of__isnull=True, reversal__isnull=True)
    live_bill = BillMatch.objects.filter(payment=OuterRef('pk'), reversal_of__isnull=True, reversal__isnull=True)
    return (
        Payment.objects.filter(reversal_of__isnull=True, reversal__isnull=True)
        .exclude(reference='')
        .annotate(
            incoming=Case(When(INCOMING, then=Value(True)), default=Value(False), output_field=BooleanField()),
            matched=Exists(live_bank) | Exists(live_bill),
        )
        .select_related('entry__project')
    )


def payment_title(payment):
    return f'{payment.entry.title} · 流水号 {payment.reference}'


def duplicate_payments():
    identity = [F('entry_id'), F('account'), F('reference'), F('incoming')]
    records = (
        bank_payments()
        .filter(matched=False)
        .annotate(copies=Window(Count('pk'), partition_by=identity))
        .filter(copies__gte=2)
        .order_by('entry_id', 'account', 'reference', 'pk')
    )
    return [
        row(
            'duplicate-payments',
            'payments',
            payment.pk,
            payment_title(payment),
            payment.entry.project,
            payment.amount,
            f'款项「{payment.entry.title}」下有 {payment.copies} 条同账户「{payment.account or "未填写"}」、'
            f'同流水号「{payment.reference}」的{direction(payment.incoming)}收付款，均未冲销且未匹配银行，'
            '可能重复登记；请核对银行流水后对重复的一笔使用“冲销”。',
            finance_path('payments', payment.pk),
        )
        for payment in records
    ]


def claim_manual():
    identity = [F('account'), F('reference'), F('incoming')]

    def count(matched):
        return Window(
            Sum(Case(When(matched=matched, then=Value(1)), default=Value(0), output_field=IntegerField())),
            partition_by=identity,
        )

    records = (
        bank_payments()
        .annotate(group_matched=count(True), group_open=count(False))
        .filter(group_matched__gte=1, group_open__gte=1)
        .order_by('account', 'reference', 'pk')
    )
    return [
        row(
            'claim-manual',
            'payments',
            payment.pk,
            payment_title(payment),
            payment.entry.project,
            payment.amount,
            f'同账户「{payment.account or "未填写"}」、同流水号「{payment.reference}」的{direction(payment.incoming)}'
            f'已有 {payment.group_matched} 条收付款匹配了银行流水，本条手工登记未匹配银行，'
            f'可能重复计{"收" if payment.incoming else "付"}；属于同一笔到账的请在银行流水中“匹配已有收付款”，'
            '重复登记的请冲销本条，确为另一笔交易请核对流水号。',
            finance_path('payments', payment.pk),
        )
        for payment in records
        if not payment.matched
    ]


def duplicate_banks():
    identity = [F('account'), F('date'), F('amount')]
    records = (
        BankRecord.objects.filter(void_reason='')
        .annotate(manual=Case(When(MANUAL_BANK, then=Value(1)), default=Value(0), output_field=IntegerField()))
        .annotate(
            copies=Window(Count('pk'), partition_by=identity),
            manual_copies=Window(Sum('manual'), partition_by=identity),
        )
        .filter(copies__gte=2, manual_copies__gte=1)
        .select_related('project')
        .order_by('account', 'date', 'amount', 'pk')
    )
    return [
        row(
            'duplicate-banks',
            'bank-records',
            bank.pk,
            f'{bank.account} · 流水号 {bank.reference}',
            bank.project,
            bank.amount,
            f'与另外 {bank.copies - 1} 条未作废银行记录同账户、同日期（{bank.date}）、同金额'
            f'（{direction(bank.amount > 0)} {abs(bank.amount):.2f}），其中 {bank.manual_copies} 条为手工录入、'
            f'无导入证据，本条为{"手工录入" if bank.manual else "导入记录"}，疑似同一笔交易重复登记；'
            '请核对银行原始流水，误录的记录先撤销匹配再作废。',
            finance_path('bank-records', bank.pk),
        )
        for bank in records
    ]


def bank_aliases():
    """Live bank records of one Huaxia transfer, written as core number and as "bank date:core number".

    Same identity as bank_identity.recorded_aliases, which now rejects such a second manual record: one
    account, one bank date and one core number. A prefixed reference carries its own bank date; an
    imported Huaxia row also keeps its core number in source.original_reference. Other banks' vouchers
    are not unique transaction numbers and keep their own reference. A prefix that is not a real date
    never equals a stored bank date, so it cannot join another record.
    """
    prefixed = Q(reference__regex=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}:.+$')
    day = Case(
        When(prefixed, then=Substr('reference', 1, 10)),
        default=Func(F('date'), Value('YYYY-MM-DD'), function='to_char'),
        output_field=CharField(),
    )
    core = Case(
        When(prefixed, then=Substr('reference', 12)),
        When(source__bank='HXB', then=Coalesce(NullIf(KT('source__original_reference'), Value('')), F('reference'))),
        default=F('reference'),
        output_field=CharField(),
    )
    records = (
        with_remaining(BankRecord.objects.filter(void_reason=''))
        .annotate(alias_day=day, alias_core=core)
        .annotate(copies=Window(Count('pk'), partition_by=[F('account'), F('alias_day'), F('alias_core')]))
        .filter(copies__gte=2)
        .select_related('project')
        .order_by('account', 'alias_day', 'alias_core', 'pk')
    )
    rows = []
    for bank in records:
        used = abs(bank.amount) - bank.net_remaining
        state = f'本条已认领、匹配或退回 {used:.2f} 元' if used else '本条尚未认领、匹配或退回'
        rows.append(
            row(
                'bank-aliases',
                'bank-records',
                bank.pk,
                f'{bank.account} · 流水号 {bank.reference}',
                bank.project,
                bank.amount,
                f'与另外 {bank.copies - 1} 条未作废银行记录是同一笔华夏交易：同账户、银行日期 {bank.alias_day}、'
                f'核心流水号「{bank.alias_core}」，只是流水号写成了核心号或“日期:核心号”两种写法。{state}。'
                '请对照银行原始流水只保留一条。误录且未使用的一条直接“作废误录银行记录”；已认领或匹配的先“撤销银行匹配”，'
                '对应收付款与保留那条重复计入的到收付款流水“冲销付款”，否则改为匹配到保留的那条，再作废本条。',
                finance_path('bank-records', bank.pk),
            )
        )
    return rows


def bank_balance_drift():
    """Live manual bank records dated inside an account's continuous imported statement span."""
    today = timezone.localdate()
    accounts = sorted(
        set(
            BankRecord.objects.filter(void_reason='', source__has_key='balance')
            .order_by()
            .values_list('account', flat=True)
            .distinct()
        )
    )
    states = bank_accounts.statement_states(accounts, today)
    rows = []
    for account in accounts:
        stmt = states.get(account)
        if not stmt or not stmt['chain_ok'] or not stmt['inside_manual']:
            continue
        start_d, end_d = stmt['opening_date'], stmt['closing_date']
        for bank in stmt['inside_manual']:
            rows.append(
                row(
                    'bank-balance-drift',
                    'bank-records',
                    bank.pk,
                    f'{bank.account} · 流水号 {bank.reference}',
                    bank.project,
                    bank.amount,
                    f'本条为手工录入流水（{bank.date}，{direction(bank.amount > 0)} {abs(bank.amount):.2f} 元），'
                    f'日期位于该账户连续导入的银行对账单区间（{start_d} 至 {end_d}）内，且原始银行对账单余额链已连贯不含此笔；'
                    '会导致推算余额与银行对账单偏差。若实为承兑汇票或误录，请先撤销匹配、冲销对应收付款后再作废本条银行记录。',
                    finance_path('bank-records', bank.pk),
                )
            )
    return rows


def warranty_links():
    reversed_receipt = Exists(StockMove.all_objects.filter(source_id=OuterRef('receipt_id'), kind='receipt_reversal'))
    reversed_replacement = Exists(
        StockMove.all_objects.filter(source_id=OuterRef('replacement_id'), kind='receipt_reversal')
    )
    returned_undone = Exists(StockMove.all_objects.filter(undoes_id=OuterRef('returned_id')))
    records = (
        PurchaseWarranty.objects.annotate(
            return_cases=Window(Count('pk'), partition_by=[F('returned_id')]),
            expense_cases=Window(Count('pk'), partition_by=[F('expense_id')]),
            receipt_reversed=reversed_receipt,
            replacement_reversed=reversed_replacement,
            returned_is_undone=returned_undone,
        )
        .select_related(
            'receipt__purchase_line__purchase__project',
            'receipt__stock__item',
            'replacement',
            'returned',
            'expense',
        )
        .order_by('pk')
    )
    rows = []
    for case in records:
        problems, amount = [], None
        if case.receipt_reversed:
            problems.append(f'原收货流水 ID {case.receipt_id} 已被反审冲回，质保单仍指向已冲回收货')
        if case.status == 'replaced' and not case.replacement_id:
            problems.append('质保状态为“已更换”，但未关联换货补发收货流水')
        if case.replacement_id and case.replacement_reversed:
            problems.append(f'换货补发收货流水 ID {case.replacement_id} 已被反审冲回')
        if case.returned_id and (case.returned.undoes_id or case.returned_is_undone):
            problems.append(f'关联退货流水 ID {case.returned_id} 已被撤销或是撤销流水，不能作为有效退货')
            amount = abs(case.returned.value)
        if case.returned_id and case.return_cases > 1:
            problems.append(
                f'退货流水 ID {case.returned_id} 同时关联了 {case.return_cases} 张质保单，退货可能被重复计算'
            )
            amount = abs(case.returned.value)
        if case.returned_id and -case.returned.quantity > case.quantity:
            problems.append(f'关联退货数量 {-case.returned.quantity} 超过本质保单报修数量 {case.quantity}')
            amount = abs(case.returned.value)
        if case.expense_id and case.expense.cancelled:
            problems.append(f'关联费用「{case.expense.title}」已取消')
            amount = case.expense.amount
        if case.expense_id and case.expense_cases > 1:
            problems.append(f'费用「{case.expense.title}」同时关联了 {case.expense_cases} 张质保单，费用可能被重复计算')
            amount = case.expense.amount
        if not problems:
            continue
        purchase = case.receipt.purchase_line.purchase
        rows.append(
            row(
                'warranty-links',
                'warranties',
                case.pk,
                f'{purchase.code} · {case.receipt.stock.item.name} · 报修 {case.date}',
                purchase.project,
                amount,
                '；'.join(problems)
                + '。请核对原始退货与费用单据，由采购在质保处理中改选对应本单的记录；系统不会自动解除关联。',
                f'/purchases?resource=purchases&focus={purchase.pk}',
            )
        )
    return rows


def explain(obj):
    try:
        deletions.check_open(obj)
    except Conflict as exc:
        return f'已移入“已删除记录”，但按现行在办规则仍在办：{exc.detail}'
    return ''


def deleted_open():
    """Records moved to "已删除记录" that the current in-progress rule (deletions.check_open) would keep."""

    def hidden(model):
        # Same rule as the list filter: a record.delete with no later record.restore (restored rows are live).
        return model.objects.alias(_removed=deletions.removed(model)).filter(_removed=True)

    def annotated_entries(ids):
        paid = (
            Payment.objects.filter(entry=OuterRef('pk')).values('entry').annotate(total=Sum('amount')).values('total')
        )
        return {
            entry.pk: entry
            for entry in Entry.objects.filter(pk__in=ids)
            .annotate(
                net_paid=Coalesce(Subquery(paid), Value(ZERO), output_field=MONEY),
                has_draft=Exists(Reconciliation.objects.filter(entry=OuterRef('pk'), status='draft')),
            )
            .select_related('project')
        }

    rows = []
    entries = annotated_entries(hidden(Entry).values('pk'))
    draft_problem = None
    for entry in sorted(entries.values(), key=lambda value: value.pk):
        if finance.balance(entry):
            # check_open stops at the balance check, before its per-entry reconciliation lookup.
            problem = explain(entry)
        elif entry.has_draft:
            # With a zero balance check_open looks up draft reconciliations once per entry; that explanation
            # does not depend on the entry, so one call keeps the query count bounded.
            if draft_problem is None:
                draft_problem = explain(entry)
            problem = draft_problem
        else:
            continue
        if problem:
            rows.append(
                row(
                    'deleted-open',
                    'entries',
                    entry.pk,
                    entry.title,
                    entry.project,
                    entry.amount,
                    problem,
                    finance_path('entries', entry.pk),
                )
            )

    payments = list(hidden(Payment).order_by('pk'))
    owners = annotated_entries({payment.entry_id for payment in payments})
    for payment in payments:
        payment.entry = owners[payment.entry_id]
        problem = explain(payment)
        if problem:
            rows.append(
                row(
                    'deleted-open',
                    'payments',
                    payment.pk,
                    payment_title(payment) if payment.reference else payment.entry.title,
                    payment.entry.project,
                    payment.amount,
                    problem,
                    finance_path('payments', payment.pk),
                )
            )

    statements = hidden(Reconciliation).select_related('entry__project').prefetch_related('payments')
    for statement in statements.order_by('pk'):
        problem = explain(statement)
        if problem:
            rows.append(
                row(
                    'deleted-open',
                    'reconciliations',
                    statement.pk,
                    f'{statement.code} · {statement.entry.title}',
                    statement.entry.project,
                    statement.approved_amount,
                    problem,
                    finance_path('reconciliations', statement.pk),
                )
            )

    matches = list(
        hidden(BankMatch).select_related('payment__entry', 'payroll_period', 'company_expense').order_by('pk')
    )
    # Removed bank records and the banks of removed matches, in one query with the remaining amount.
    banks = (
        with_remaining(BankRecord.objects.annotate(removed=deletions.removed(BankRecord)))
        .filter(Q(removed=True) | Q(pk__in={match.bank_id for match in matches}))
        .select_related('project')
        .order_by('pk')
        .in_bulk()
    )
    for bank in (bank for bank in banks.values() if bank.removed):
        problem = explain(bank)
        if problem:
            rows.append(
                row(
                    'deleted-open',
                    'bank-records',
                    bank.pk,
                    f'{bank.account} · 流水号 {bank.reference}',
                    bank.project,
                    bank.amount,
                    problem,
                    finance_path('bank-records', bank.pk),
                )
            )
    for match in matches:
        match.bank = banks[match.bank_id]
        problem = explain(match)
        if problem:
            if match.payment_id:
                target_label = match.payment.entry.title
            elif match.payroll_period_id:
                target_label = f'月度工资 · {match.payroll_period.month} · {match.get_payroll_part_display()}'
            elif match.bill_id:
                target_label = f'承兑到期兑付 · {match.bill.reference_code}'
            elif match.company_expense_id:
                target_label = f'公司费用 · {match.company_expense.title}'
            else:
                target_label = f'非经营往来 · {match.get_non_operating_kind_display()}'
            rows.append(
                row(
                    'deleted-open',
                    'bank-matches',
                    match.pk,
                    f'{match.bank.account} · 流水号 {match.bank.reference} → {target_label}',
                    match.bank.project,
                    match.amount,
                    problem,
                    finance_path('bank-records', match.bank_id),
                )
            )

    for delivery in hidden(Delivery).select_related('project').order_by('pk'):
        problem = explain(delivery)
        if problem:
            rows.append(
                row(
                    'deleted-open',
                    'deliveries',
                    delivery.pk,
                    delivery.code,
                    delivery.project,
                    None,
                    problem,
                    f'/projects/{delivery.project_id}?tab=deliveries&section=deliveries&resource=deliveries'
                    f'&focus={delivery.pk}',
                )
            )
    return rows


def unmatched_bills():
    records = (
        bills.with_remaining(AcceptanceBill.objects.filter(void_reason=''))
        .filter(~Q(net_remaining=0))
        .select_related('project')
        .order_by('trade_date', 'pk')
    )
    rows = []
    for bill in records:
        action = (
            '认领到账或匹配已有收款' if bill.direction == AcceptanceBill.Direction.IN else '批量核销应付或匹配已有付款'
        )
        mat = f'，到期日 {bill.maturity_date}' if bill.maturity_date else ''
        if bill.maturity_date and bill.maturity_date < timezone.localdate():
            mat += '，已过到期日，请核对历史兑付、背书和银行凭证，勿重复登记'
        if bill.net_remaining < 0:
            problem = (
                f'该承兑汇票原金额 {bill.amount:.2f} 元，累计核销超出票面 {-bill.net_remaining:.2f} 元'
                f'（交易日 {bill.trade_date}{mat}）；请到「收付款 → 承兑汇票」撤销多核销的匹配。'
            )
        else:
            problem = (
                f'该承兑汇票原金额 {bill.amount:.2f} 元，尚有 {bill.net_remaining:.2f} 元未核销（交易日 {bill.trade_date}{mat}）；'
                f'请到「收付款 → 承兑汇票」办理{action}，误录记录请直接作废。'
            )
        rows.append(
            row(
                'unmatched-bills',
                'acceptance-bills',
                bill.pk,
                f'{bill.get_bill_type_display()} · {bill.get_direction_display()} · {bill.counterparty} · {bill.reference_code}',
                bill.project,
                bill.net_remaining,
                problem,
                finance_path('acceptance-bills', bill.pk),
            )
        )
    return rows


def duplicate_settlements():
    # 仅标记需要人工核对的历史凭据，不推定重复支付或作废有付款的记录。
    from . import reconciliation

    records = Reconciliation.objects.filter(kind='settlement', status='confirmed', entry__purchase__isnull=False)
    entries = records.values('entry_id').annotate(n=Count('pk')).filter(n__gt=1).values('entry_id')
    groups = {}
    for rec in reconciliation.with_snapshot_sources(records.filter(entry_id__in=entries).order_by('pk')):
        if rec.approved_amount > reconciliation.used(rec) and reconciliation.current(rec):
            groups.setdefault(rec.entry_id, []).append(rec)
    result = []
    for group in groups.values():
        first = group[0]
        entry = first.entry
        balance = finance.balance(entry)
        if len(group) < 2 or balance <= 0:
            continue
        # 部分收货时整单余额可能远高于可付额。只统计去重后被排除的候选额度。
        excess = sum(min(balance, r.approved_amount - reconciliation.used(r)) for r in group[1:])
        result.append(
            row(
                'duplicate-settlements',
                'reconciliations',
                first.pk,
                entry.purchase.code,
                entry.project,
                max(ZERO, excess),
                f'所列金额为排除的候选额度，不能认定已重复付款。余额 {balance:.2f} 元，付款选择仅保留 {first.code}。请核对原付款、冲销和银行凭证，勿重复补录。'
                + '涉及依据 '
                + '、'.join(f'{r.settlement_month or "单笔"} {r.code}' for r in group),
                finance_path('reconciliations', first.pk),
            )
        )
    return result


def bom_links():
    from django.db.models import F

    lines = (
        PurchaseLine.objects.filter(
            bom_line=None,
            service_task=None,
            revision_role='',
            quantity__gt=F('cancelled_quantity'),
            purchase__status__in=['approved', 'partial', 'received'],
            purchase__is_deleted=False,
        )
        .select_related('purchase__project', 'item')
        .order_by('pk')
    )
    indexed = {}
    for project, item, unit in BOMLine.objects.values_list('project_id', 'item_id', 'assembly_unit'):
        indexed.setdefault((project, item), []).append(unit or '未分单元')
    result = []
    for line in lines:
        project = line.purchase.project
        units = indexed.get((project.pk, line.item_id), [])
        hint = (
            '无同项目同料候选，核对备件或超 BOM 原因'
            if not units
            else (
                ('唯一候选，仍需核图号和版本' if len(units) == 1 else '多个候选，需工程确认')
                + ' · '
                + '、'.join(sorted(units))
            )
        )
        result.append(
            row(
                'bom-links',
                'purchases',
                line.purchase_id,
                f'{line.purchase.code} / 行 {line.pk} / {line.item.code}',
                project,
                None,
                hint + '。由项目负责人在采购单选择「补关联 BOM」或「关联售后任务」。',
                f'/purchases?resource=purchases&focus={line.purchase_id}',
            )
        )
    return result


def unpriced_work():
    items = TimeEntry.objects.filter(reversal=None, reversal_of=None, hourly_cost=0).select_related('task__project')
    return [
        row(
            'unpriced-work',
            'time-entries',
            item.pk,
            f'{item.date} · 工时 {item.pk}',
            item.task.project,
            None,
            f'{item.hours} 小时未计人工。先核实适用标准和生效日期，禁止再次导入工时。',
            f'/projects/{item.task.project_id}',
        )
        for item in items.order_by('date', 'pk')
    ]


CHECKS = {
    'duplicate-payments': duplicate_payments,
    'claim-manual': claim_manual,
    'duplicate-banks': duplicate_banks,
    'bank-aliases': bank_aliases,
    'bank-balance-drift': bank_balance_drift,
    'unmatched-bills': unmatched_bills,
    'warranty-links': warranty_links,
    'deleted-open': deleted_open,
    'duplicate-settlements': duplicate_settlements,
    'bom-links': bom_links,
    'unpriced-work': unpriced_work,
}


def category(value):
    if value in (None, ''):
        return next(iter(CATEGORIES))
    if value not in CATEGORIES:
        raise ValidationError({'category': '请选择有效的核查类别。'})
    return value


def report(selected):
    """Counts of every category and the rows of the selected one. Reads only."""
    selected = category(selected)
    results = {key: check() for key, check in CHECKS.items()}
    return {
        'category': selected,
        'notice': NOTICE,
        'categories': [{'key': key, 'label': label, 'count': len(results[key])} for key, label in CATEGORIES.items()],
        'rows': results[selected],
    }


def export(selected, file_format):
    selected = category(selected)
    if file_format not in {'csv', 'xlsx'}:
        raise ValidationError({'file_format': '请选择 csv 或 xlsx。'})
    rows = CHECKS[selected]()
    response = tabular.document(
        'data-checks',
        HEADERS,
        [[record[field] for field in FIELDS] for record in rows],
        file_format,
        numeric={FIELDS.index('amount'), FIELDS.index('record_id')},
    )
    name = f'历史数据核查_{CATEGORIES[selected]}_{timezone.localdate():%Y-%m-%d}.{file_format}'
    response['Content-Disposition'] = content_disposition_header(True, name)
    return response
