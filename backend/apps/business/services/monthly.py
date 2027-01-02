"""Supplier month projection from receipt, return and payment facts."""

import calendar
import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db.models import Count, F, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_PURCHASE_MANAGER,
    PURCHASE_MONEY_READERS,
    PURCHASE_ROLES,
    has_role,
    projects_for,
    require_role,
    scoped_project_ids,
)

from ..models import (
    Entry,
    Invoice,
    InvoiceAllocation,
    Partner,
    Payment,
    Project,
    PurchaseOrder,
    Reconciliation,
    StockMove,
    SupplierStatement,
)
from . import buy_kinds, tabular
from .common import ZERO, audit, fields, identity, price_text, save, text
from .purchase_contract import fingerprint


def bounds(month):
    try:
        start = date.fromisoformat(f'{month}-01')
    except (TypeError, ValueError):
        raise ValidationError({'month': '月份格式为 YYYY-MM。'})
    if start > timezone.localdate():
        raise ValidationError({'month': '不能核对未来月份。'})
    return start, min(start.replace(day=calendar.monthrange(start.year, start.month)[1]), timezone.localdate())


def entry_totals(entry, month, *, excluded_statement=None):
    start, end = bounds(month)
    opening, received, returned, paid = ZERO, ZERO, ZERO, ZERO
    for move in (move for line in entry.purchase.lines.all() for move in line.stockmove_set.all()):
        day = move.received_date or timezone.localdate(move.created_at)
        amount = (
            move.value
            if move.kind == 'receipt'
            else -move.supplier_credit
            if move.kind in ('purchase_return', 'receipt_reversal')
            else ZERO
        )
        if day < start:
            opening += amount
        elif day <= end:
            # 反审冲回是撤销原收货，按负数计入冲回当月的收货，不算退货。
            if move.kind in ('receipt', 'receipt_reversal'):
                received += amount
            else:
                returned -= amount
    for payment in entry.payments.all():
        if excluded_statement and payment.reconciliation_id == excluded_statement:
            continue
        if payment.date < start:
            opening -= payment.amount
        elif payment.date <= end:
            paid += payment.amount
    return {
        key: format(value, '.2f')
        for key, value in {
            'opening': opening,
            'received': received,
            'returned': returned,
            'paid': paid,
            'closing': opening + received - returned - paid,
        }.items()
    }


FACTS = ('opening', 'received', 'returned', 'paid')
INVOICING = ('invoiced', 'uninvoiced')
STATEMENT_MONTHS = 24
STATEMENT_LABELS = {
    'pending': '未对账',
    'pending_review': '待采购经理复核',
    'rejected': '采购经理已退回',
    'confirmed': '已对账',
    'changed': '对账后有变动',
}


def invoiced_totals(purchases):
    """{采购单: 累计有效进项发票金额}。发票常在次月才开出，不按发票日期截到对账月份。"""
    ids = list(purchases)
    totals = {
        row['purchase_id']: row['total'] or ZERO
        for row in Invoice.objects.filter(direction=Invoice.Direction.INPUT, void_reason='', purchase_id__in=ids)
        .order_by()
        .values('purchase_id')
        .annotate(total=Sum('amount'))
    }
    for row in (
        InvoiceAllocation.objects.filter(invoice__void_reason='', entry__purchase_id__in=ids)
        .order_by()
        .values('entry__purchase_id')
        .annotate(total=Sum('amount'))
    ):
        pk = row['entry__purchase_id']
        totals[pk] = totals.get(pk, ZERO) + row['total']
    return totals


def uninvoiced_amount(delivered, invoiced):
    """截至对账月末的净收货中还没有收到发票的部分；次月才到的货不影响本月对账。"""
    return max(ZERO, delivered - invoiced)


def purchase_facts(month, supplier=None, kind='', *, suppliers=None):
    """kind 为空是标准件、非标件都算。{采购单: 期初、收货、退货、净付款、收票进度、非本月对账单付款、当月发生笔数}，口径与 summary 相同，在数据库内汇总。"""
    start, end = bounds(month)
    moves = StockMove.objects.filter(
        purchase_line__purchase__entry__isnull=False, kind__in=['receipt', 'purchase_return', 'receipt_reversal']
    )
    payments = Payment.objects.filter(entry__purchase__isnull=False, date__lte=end)
    if suppliers is not None:
        moves = moves.filter(purchase_line__purchase__supplier_id__in=suppliers)
        payments = payments.filter(entry__purchase__supplier_id__in=suppliers)
    if supplier is not None:
        moves = moves.filter(purchase_line__purchase__supplier_id=supplier)
        payments = payments.filter(entry__purchase__supplier_id=supplier)
    if kind:
        moves = moves.filter(purchase_line__purchase__kind=kind)
        payments = payments.filter(entry__purchase__kind=kind)
    result = {}

    def bucket(row):
        return result.setdefault(
            row['purchase'],
            {
                'supplier': row['supplier'],
                'kind': row['buy_kind'],
                'project': row['project_key'],
                **dict.fromkeys((*FACTS, *INVOICING, 'opening_outside', 'paid_outside'), ZERO),
                'activity': 0,
            },
        )

    before, within = Q(day__lt=start), Q(day__gte=start)
    for row in (
        moves.annotate(day=Coalesce('received_date', TruncDate('created_at')))
        .filter(day__lte=end)
        .order_by()
        .values(
            'kind',
            purchase=F('purchase_line__purchase_id'),
            supplier=F('purchase_line__purchase__supplier_id'),
            buy_kind=F('purchase_line__purchase__kind'),
            project_key=F('purchase_line__purchase__project_id'),
        )
        .annotate(
            value_before=Sum('value', filter=before),
            value_within=Sum('value', filter=within),
            credit_before=Sum('supplier_credit', filter=before),
            credit_within=Sum('supplier_credit', filter=within),
            activity=Count('pk', filter=within),
        )
    ):
        facts = bucket(row)
        facts['activity'] += row['activity']
        if row['kind'] == 'receipt':
            facts['opening'] += row['value_before'] or ZERO
            facts['opening_outside'] += row['value_before'] or ZERO
            facts['received'] += row['value_within'] or ZERO
            continue
        facts['opening'] -= row['credit_before'] or ZERO
        facts['opening_outside'] -= row['credit_before'] or ZERO
        if row['kind'] == 'receipt_reversal':
            facts['received'] -= row['credit_within'] or ZERO
        else:
            facts['returned'] += row['credit_within'] or ZERO
    # 此时还没扣付款，期初＋收货－退货就是截至月末的净收货。
    delivered = {pk: facts['opening'] + facts['received'] - facts['returned'] for pk, facts in result.items()}
    before, within = Q(date__lt=start), Q(date__gte=start)
    # 冲销流水本身不带对账单，按被冲销的原付款归属。
    # 凡按已确认月度对账单核销的付款（含银行回单日期早于对账月的预付核销）均属正常付款结果，不视作对账后变动。
    authorized = Q(reconciliation__settlement_month__gt='') | Q(reversal_of__reconciliation__settlement_month__gt='')
    for row in (
        payments.order_by()
        .values(
            purchase=F('entry__purchase_id'),
            supplier=F('entry__purchase__supplier_id'),
            buy_kind=F('entry__purchase__kind'),
            project_key=F('entry__project_id'),
        )
        .annotate(
            paid_before=Sum('amount', filter=before),
            paid_before_authorized=Sum('amount', filter=before & authorized),
            paid_within=Sum('amount', filter=within),
            paid_authorized=Sum('amount', filter=within & authorized),
            activity=Count('pk', filter=within),
        )
    ):
        facts = bucket(row)
        facts['activity'] += row['activity']
        paid_before = row['paid_before'] or ZERO
        paid_before_auth = row['paid_before_authorized'] or ZERO
        facts['opening'] -= paid_before
        facts['opening_outside'] -= paid_before - paid_before_auth
        facts['paid'] += row['paid_within'] or ZERO
        facts['paid_outside'] += (row['paid_within'] or ZERO) - (row['paid_authorized'] or ZERO)
    invoiced = invoiced_totals(result)
    for purchase, facts in result.items():
        facts['invoiced'] = invoiced.get(purchase, ZERO)
        facts['uninvoiced'] = uninvoiced_amount(delivered.get(purchase, ZERO), facts['invoiced'])
    return result


def confirmed_uninvoiced(supplier):
    """[(月份, {采购单: 金额})]，从早到晚：采购已对账且经采购经理复核、供应商还没开票的金额，供应商据此开票，发票据此关联采购单。

    对账后收退货有变动的月份不算；之后又退了货的，以现在还没收票的净收货为限。
    """
    return confirmed_batch([supplier])[supplier]


def confirmed_batch(suppliers, *, current=None, billing=None):
    """一次只读扫描按月和采购类别批量汇总。按供应商隔离有效额度，绝不跨次复用。"""
    result = {pk: [] for pk in suppliers}
    groups, periods = defaultdict(list), defaultdict(set)
    statements = (
        SupplierStatement.objects.filter(supplier_id__in=result, void_reason='')
        .exclude(~Q(review_status=SupplierStatement.ReviewStatus.APPROVED), prior_checks={})
        .select_related('created_by', 'reviewed_by')
        .order_by('supplier_id', '-month', '-pk')
    )
    for statement in statements:
        rows = groups[statement.supplier_id]
        if len(rows) < STATEMENT_MONTHS:
            rows.append(statement)
            periods[statement.month, statement.kind].add(statement.supplier_id)
    if not groups:
        return result
    month_now = f'{timezone.localdate():%Y-%m}'
    today = current if current is not None else purchase_facts(month_now, suppliers=groups)
    grouped = defaultdict(dict)
    for (month, kind), ids in periods.items():
        facts = today if month == month_now and not kind else purchase_facts(month, kind=kind, suppliers=ids)
        for pk, row in facts.items():
            grouped[row['supplier'], month, kind][pk] = row
    for supplier, rows in groups.items():
        result[supplier] = _confirmed_shares(supplier, rows, today, grouped, billing)
    return result


def _billing_month(statement, facts, shares):
    # 月份归单需逐张 PO 核实本月实际净收货，不能直接拿累计未开票额或某一批的合计代替。
    net = {pk: row['received'] - row['returned'] for pk, row in facts.items() if row['received'] or row['returned']}
    current = {pk: shares.get(pk, ZERO) for pk in net}
    issue = ''
    if not (statement.review_status == 'approved' and statement.reviewed_by_id and statement.reviewed_at):
        issue = '缺少有效采购经理复核记录'
    elif not net or any(value <= 0 for value in net.values()):
        issue = '当月没有净收货或存在跨期退货'
    elif statement.order_checks and (
        not net.keys() <= approved_sources(statement, facts).keys()
        or len(valid_orders(statement, facts)) != len(statement.order_checks)
    ):
        issue = '仍有未复核或已变动的采购批次'
    elif net != current or any(facts[pk]['uninvoiced'] != value for pk, value in net.items()):
        issue = '净收货与本期可收票额不一致，请核对历史发票和退货'
    elif not statement.prior_checks and statement.uninvoiced != sum(net.values(), ZERO):
        issue = '复核时未收票额与本月净收货不一致'
    return {
        'statement': statement.pk,
        'token': review_token(statement),
        'kind': statement.kind,
        'net': net,
        'available': current,
        'issue': issue,
    }


def _confirmed_shares(supplier, statements, today, grouped, billing=None):
    result, taken = [], {}
    for statement in reversed(statements):
        all_facts = facts = grouped[supplier, statement.month, statement.kind]
        if statement.order_checks:
            valid = set(approved_sources(statement, facts))
            facts = {pk: row for pk, row in facts.items() if pk in valid}
        elif statement_state(statement, supplier_totals(facts.values()).get(supplier))['status'] != 'confirmed':
            continue
        shares = {}
        for pk, row in facts.items():
            left = min(row['uninvoiced'], today[pk]['uninvoiced'] if pk in today else ZERO) - taken.get(pk, ZERO)
            if left > 0:
                shares[pk] = left
                taken[pk] = taken.get(pk, ZERO) + left
        if billing is not None:
            billing.setdefault((supplier, statement.month), []).append(_billing_month(statement, all_facts, shares))
        if shares:
            result.append((statement.month, shares))
    return result


def supplier_totals(purchases, group=lambda facts: facts['supplier']):
    """按供应商（或 group 指定的分组）合计；一张采购单各项全为零时不计入，与 summary 的明细行一致。"""
    result = {}
    for facts in purchases:
        if not any(facts[key] for key in FACTS):
            continue
        total = result.setdefault(
            group(facts),
            {
                **dict.fromkeys((*FACTS, *INVOICING, 'opening_outside', 'paid_outside'), ZERO),
                'activity': 0,
                'orders': 0,
            },
        )
        for key in (*FACTS, *INVOICING, 'opening_outside', 'paid_outside', 'activity'):
            total[key] += facts[key]
        total['orders'] += 1
    for total in result.values():
        total['closing'] = total['opening'] + total['received'] - total['returned'] - total['paid']
    return result


def check_hash(totals):
    """登记对账时核对页面上看到的金额是否仍是最新；不含每天变化的截至日期，也不含发票：先对账，后开票。"""
    return fingerprint({key: format(totals[key] if totals else ZERO, '.2f') for key in (*FACTS, 'paid_outside')})


def _statement_unchanged(statement, totals):
    if not totals:
        return all(getattr(statement, k) == ZERO for k in ('opening', 'received', 'returned', 'paid_outside'))
    # 按已确认月度对账单核销的早日期银行流水（如 3 月银行预付核销 4 月对账单）属正常付款，不视作期初变动；
    # 同时兼容历史已按现金日期落库的 opening。
    opening_ok = statement.opening in (totals['opening_outside'], totals['opening'])
    return (
        opening_ok
        and statement.received == totals['received']
        and statement.returned == totals['returned']
        and statement.paid_outside == totals['paid_outside']
    )


def review_token(statement):
    # 即使整月合计未变，换批、退回重提或审批阶段推进也必须刷新。
    return fingerprint([statement.pk, statement.updated_at.isoformat(), statement.order_checks, str(statement.closing)])


def statement_state(statement, totals):
    snapshot = {'check_hash': check_hash(totals)}
    if statement is None:
        return {
            **snapshot,
            'status': 'pending',
            'status_label': STATEMENT_LABELS['pending'],
            'review_status': '',
            'submitted_by': '',
            'submitted_at': None,
            'reviewed_by': '',
            'reviewed_at': None,
            'review_note': '',
            'confirmed_by': '',
            'confirmed_at': None,
            'check_reason': '',
            'checked_uninvoiced': None,
        }
    unchanged = _statement_unchanged(statement, totals)
    # 发票在对账之后才开，登记、作废或重开都不改变已确认的金额。
    if statement.review_status == SupplierStatement.ReviewStatus.REJECTED:
        status = 'rejected'
    elif statement.review_status == SupplierStatement.ReviewStatus.PENDING_REVIEW:
        status = 'pending_review' if unchanged else 'changed'
    else:
        status = 'confirmed' if unchanged else 'changed'
    submitter = statement.created_by
    reviewer = statement.reviewed_by
    submitted_name = (submitter.display_name or submitter.username) if submitter else ''
    reviewed_name = (reviewer.display_name or reviewer.username) if reviewer else ''
    return {
        **snapshot,
        'status': status,
        'status_label': STATEMENT_LABELS[status],
        'review_status': statement.review_status,
        'submitted_by': submitted_name,
        'submitted_at': statement.created_at.isoformat(),
        'reviewed_by': reviewed_name,
        'reviewed_at': statement.reviewed_at.isoformat() if statement.reviewed_at else None,
        'review_note': statement.review_note,
        'review_token': review_token(statement),
        'legacy_review': status == 'confirmed' and not reviewer,
        'confirmed_by': reviewed_name or ('历史沿用，未记录复核人' if status == 'confirmed' else ''),
        'confirmed_at': (statement.reviewed_at or statement.created_at).isoformat(),
        'check_reason': statement.reason,
        'checked_uninvoiced': None if statement.uninvoiced is None else format(statement.uninvoiced, '.2f'),
    }


def live_statements(month):
    return SupplierStatement.objects.filter(month=month, void_reason='').select_related('created_by', 'reviewed_by')


def order_hash(row, *, use_cash_opening=False):
    opening_key = 'opening' if use_cash_opening else 'opening_outside'
    return fingerprint(
        {
            'opening': format(row[opening_key], '.2f'),
            'received': format(row['received'], '.2f'),
            'returned': format(row['returned'], '.2f'),
            'paid_outside': format(row['paid_outside'], '.2f'),
        }
    )


def valid_orders(statement, facts):
    return {
        pk
        for pk, row in facts.items()
        if any(row[k] for k in FACTS)
        and statement.order_checks.get(str(pk)) in (order_hash(row), order_hash(row, use_cash_opening=True))
    }


def approved_sources(statement, facts):
    if not statement:
        return {}
    sources = {
        pk: statement.prior_checks[str(pk)][1]
        for pk, row in facts.items()
        if str(pk) in statement.prior_checks
        and any(row[k] for k in FACTS)
        and statement.prior_checks[str(pk)][0] == order_hash(row)
    }
    if statement.review_status == SupplierStatement.ReviewStatus.APPROVED:
        sources.update(dict.fromkeys(valid_orders(statement, facts), statement.pk))
    return sources


def _state(statement, own, both, facts, *, visible=None):
    if statement and statement.order_checks:
        valid = valid_orders(statement, facts)
        approved = set(approved_sources(statement, facts))
        if statement.review_status == SupplierStatement.ReviewStatus.REJECTED:
            result = {
                **statement_state(statement, own),
                'status': 'rejected',
                'status_label': STATEMENT_LABELS['rejected'],
            }
            if visible is not None:
                result['checked_purchases'] = sorted(approved & visible)
            return result
        if statement.review_status == SupplierStatement.ReviewStatus.PENDING_REVIEW:
            status = 'changed' if len(valid) != len(statement.order_checks) else 'pending_review'
            result = {
                **statement_state(statement, own),
                'status': status,
                'status_label': STATEMENT_LABELS[status],
            }
            if visible is not None:
                result['checked_purchases'] = sorted(approved & visible)
                result['pending_review_purchases'] = sorted(valid & visible)
            return result
        status = 'confirmed' if own and len(approved) == own['orders'] else 'partial'
        if len(valid) != len(statement.order_checks):
            status = 'changed'
        result = {
            **statement_state(statement, own),
            'status': status,
            'status_label': '部分已对账' if status == 'partial' else STATEMENT_LABELS[status],
        }
        if visible is not None:
            result['checked_purchases'] = sorted(approved & visible)
        return result
    # 分类前的整月登记须按两类合计核对。
    if statement is None or statement.kind:
        return statement_state(statement, own)
    # 合对的未开票金额包含另一类，不单独显示。
    return {**statement_state(statement, both), 'check_hash': check_hash(own), 'checked_uninvoiced': None}


def _carried_statements(month, candidates):
    """为「当月无收退货与付款、且当月尚未单独登记对账」的供应商，核验是否可自动沿用前期已复核通过的对账。

    严格满足全部条件才沿用（避免遗漏任何补录、新增收退货或未经对账的付款）：
    1. 存在早于本月的最新有效且已复核通过的 SupplierStatement（若为分批勾选对账，须覆盖当前全部未清采购单）；
    2. 自该前期月末至本月末之间没有任何新的采购收货、退货或反审冲回；
    3. 自该前期月末至本月末之间没有任何未经已确认对账单授权的付款；
    4. 本月期初余额精确等于前期已核对期末余额减去期间已授权付款（防止事后倒填早期流水导致余额漂移）。
    """
    if not candidates:
        return {}
    _, end = bounds(month)
    supplier_ids = {c[0] for c in candidates}
    prev_by_key = {}
    for st in (
        SupplierStatement.objects.filter(
            supplier_id__in=supplier_ids,
            month__lt=month,
            void_reason='',
        )
        .select_related('created_by', 'reviewed_by')
        .order_by('-month', '-kind')
    ):
        prev_by_key.setdefault((st.supplier_id, st.kind), []).append(st)

    picked = []
    for supplier_id, kind, own, both, own_rows in candidates:
        if not own or own['activity'] > 0:
            continue
        options = []
        for k in (kind, ''):
            options.extend(prev_by_key.get((supplier_id, k), ()))
        if not options:
            continue
        # 优先取最近月份；同月优先取按类别对账的记录。若最近前期对账尚在待复核或已退回，不跳过它沿用更早月份。
        options.sort(key=lambda st: (st.month, 1 if st.kind else 0), reverse=True)
        prev = options[0]
        if prev.review_status != SupplierStatement.ReviewStatus.APPROVED:
            continue
        if not prev.kind and (not both or both['activity'] > 0):
            continue
        if prev.order_checks:
            open_keys = {str(pk) for pk, r in own_rows.items() if any(r[f] for f in FACTS)}
            if not open_keys.issubset(prev.order_checks.keys() | prev.prior_checks.keys()):
                continue
        picked.append((supplier_id, kind, own, both, prev, bounds(prev.month)[1]))

    if not picked:
        return {}

    matched_suppliers = {item[0] for item in picked}
    last_move = {}
    last_move_all = {}
    for row in (
        StockMove.objects.filter(
            purchase_line__purchase__entry__isnull=False,
            purchase_line__purchase__supplier_id__in=matched_suppliers,
            kind__in=['receipt', 'purchase_return', 'receipt_reversal'],
        )
        .annotate(day=Coalesce('received_date', TruncDate('created_at')))
        .filter(day__lte=end)
        .order_by()
        .values(
            supplier=F('purchase_line__purchase__supplier_id'),
            buy_kind=F('purchase_line__purchase__kind'),
        )
        .annotate(last_day=Max('day'))
    ):
        key = (row['supplier'], row['buy_kind'])
        last_move[key] = row['last_day']
        prev_all = last_move_all.get(row['supplier'])
        if prev_all is None or (row['last_day'] and row['last_day'] > prev_all):
            last_move_all[row['supplier']] = row['last_day']

    no_new_goods = []
    for item in picked:
        supplier_id, kind, own, both, prev, prev_end = item
        latest = last_move.get((supplier_id, kind)) if prev.kind else last_move_all.get(supplier_id)
        if latest is not None and latest > prev_end:
            continue
        no_new_goods.append(item)

    if not no_new_goods:
        return {}

    min_prev_end = min(item[5] for item in no_new_goods)
    pay_suppliers = {item[0] for item in no_new_goods}
    payments_by_supplier = {}
    for row in (
        Payment.objects.filter(
            entry__purchase__isnull=False,
            entry__purchase__supplier_id__in=pay_suppliers,
            date__gt=min_prev_end,
            date__lte=end,
        )
        .order_by()
        .values(
            'date',
            'amount',
            supplier=F('entry__purchase__supplier_id'),
            buy_kind=F('entry__purchase__kind'),
            rec_status=F('reconciliation__status'),
            rev_rec_status=F('reversal_of__reconciliation__status'),
        )
    ):
        payments_by_supplier.setdefault(row['supplier'], []).append(row)

    result = {}
    for supplier_id, kind, own, both, prev, prev_end in no_new_goods:
        auth_paid_after = ZERO
        has_unauth = False
        for pay in payments_by_supplier.get(supplier_id, ()):
            if pay['date'] <= prev_end:
                continue
            if prev.kind and pay['buy_kind'] != kind:
                continue
            if pay['rec_status'] == 'confirmed' or pay['rev_rec_status'] == 'confirmed':
                auth_paid_after += pay['amount']
            else:
                has_unauth = True
                break
        if has_unauth:
            continue
        ref_total = own if prev.kind else both
        approved_total = prev.closing + sum((Decimal(r[2]) for r in prev.prior_checks.values()), ZERO)
        if ref_total is not None and ref_total['opening'] == approved_total - auth_paid_after:
            result[(supplier_id, kind)] = prev
    return result


def _carried_state(prev, own, own_rows=None, *, visible=None):
    base = statement_state(prev, own)
    result = {
        **base,
        'check_hash': check_hash(own),
        'status': 'confirmed',
        'status_label': STATEMENT_LABELS['confirmed'],
        'carried_from': prev.month,
        'checked_uninvoiced': None if not prev.kind or prev.uninvoiced is None else format(prev.uninvoiced, '.2f'),
    }
    if visible is not None and own_rows is not None:
        result['checked_purchases'] = sorted(
            pk for pk in visible if pk in own_rows and any(own_rows[pk][f] for f in FACTS)
        )
    return result


def _carried_statement_for(supplier, month, kind):
    facts = purchase_facts(month, supplier)
    own_rows = {pk: row for pk, row in facts.items() if row['kind'] == kind}
    own = supplier_totals(own_rows.values()).get(supplier)
    both = supplier_totals(facts.values()).get(supplier)
    return _carried_statements(month, [(supplier, kind, own, both, own_rows)]).get((supplier, kind))


def statement_of(supplier, month, kind, *, visible=None, viewer=None):
    """一家供应商一类采购的对账状态；按全部项目判断，不受查看人项目范围影响。"""
    facts = purchase_facts(month, supplier)
    own_rows = {pk: row for pk, row in facts.items() if row['kind'] == kind}
    own = supplier_totals(own_rows.values()).get(supplier)
    both = supplier_totals(facts.values()).get(supplier)
    # 倒序时按类别对的排在前面，分类以前合对的（类别为空）垫底。
    statement = live_statements(month).filter(supplier_id=supplier, kind__in=[kind, '']).order_by('-kind').first()
    if statement is None and own and own['activity'] == 0:
        carried = _carried_statements(month, [(supplier, kind, own, both, own_rows)]).get((supplier, kind))
        if carried is not None:
            return _carried_state(carried, own, own_rows, visible=visible)
    state = _state(statement, own, both, own_rows, visible=visible)
    if viewer and state['status'] == 'pending_review':
        from . import approval_flows

        instance = approval_flows.active_instance(f'supplierstatement:{statement.pk}')
        state['can_review'] = may_review(viewer, statement, instance)
    return state


def kinds_present(user, supplier, month):
    """这家供应商本月有往来或余额、且本人能看的类别。"""
    found = {row['kind'] for row in purchase_facts(month, supplier).values() if any(row[key] for key in FACTS)}
    return [kind for kind in buy_kinds.KINDS if kind in found and buy_kinds.allowed(user, kind)]


def kind_for(user, supplier, month, value, *, strict=False):
    """本次对的是哪一类。没有指定时：只有一类就用那一类；两类都有的，查询先显示第一类，写入（strict）要求选定。"""
    if value not in (None, ''):
        if value not in buy_kinds.KINDS:
            raise ValidationError({'kind': '请选择标准件或非标件。'})
        if not buy_kinds.allowed(user, value):
            raise PermissionDenied(f'{buy_kinds.LABELS[value]}由{buy_kinds.LABELS[value][:-1]}采购员对账。')
        return value
    present = kinds_present(user, supplier, month)
    if strict and len(present) > 1:
        raise ValidationError({'kind': '这家供应商标准件、非标件都有供货，请分别对账。'})
    return (present or buy_kinds.kinds_of(user))[0]


def require_checked(supplier, month, kind, purchases=None):
    """月结付款依据以采购完成对账并经采购经理复核为前提；调用前须已锁定相关项目。"""
    state = statement_of(supplier, month, kind, visible=purchases)
    validate_checked(state, month, kind, purchases)


def validate_checked(state, month, kind, purchases):
    # 同月多张应付可以共用一次实时查询，逐 PO 核验前批已复核范围。
    status = state['status']
    if purchases and purchases.issubset(state.get('checked_purchases', [])):
        return
    if status == 'pending_review':
        raise Conflict(
            f'该供应商 {month} {buy_kinds.LABELS[kind]}对账单尚待采购经理复核，请先由采购经理复核通过后再由财务确认。'
        )
    if status == 'rejected':
        raise Conflict(
            f'该供应商 {month} {buy_kinds.LABELS[kind]}对账单已被采购经理退回，请采购重新核对并经采购经理复核后再确认。'
        )
    if purchases and 'checked_purchases' in state:
        raise Conflict('所选采购单尚未对账或对账后有变动，请采购先核对并经采购经理复核这些 PO。')
    if status == 'partial':
        raise Conflict('本月仅部分对账，请勾选已对账的 PO 或等待采购完成其余对账。')
    if status == 'pending':
        raise Conflict(
            f'采购尚未完成该供应商 {month} {buy_kinds.LABELS[kind]}的对账，请采购核对收货、退货并经采购经理复核后再确认。'
        )
    if status == 'changed':
        raise Conflict(f'该供应商 {month} 对账后收退货或付款有变动，请采购重新对账并经采购经理复核后再确认。')


def overview(user, month):
    """当月有往来或仍有余额的全部供应商；金额按查看人可读项目汇总，对账状态按全部项目判断。"""
    require_role(user, PURCHASE_MONEY_READERS)
    _, end = bounds(month)
    facts = purchase_facts(month)
    purchases = list(facts.values())
    grouped = {}
    for pk, row in facts.items():
        grouped.setdefault((row['supplier'], row['kind']), {})[pk] = row

    def pair(facts):
        return facts['supplier'], facts['kind']

    everything, both = supplier_totals(purchases, pair), supplier_totals(purchases)
    allowed = scoped_project_ids(user, PURCHASE_MONEY_READERS)
    visible = supplier_totals(
        (
            row
            for row in purchases
            if (allowed is None or row['project'] in allowed) and buy_kinds.allowed(user, row['kind'])
        ),
        pair,
    )
    partners = {
        row['id']: row
        for row in Partner.all_objects.filter(pk__in={pk for pk, _ in visible}).values(
            'id', 'name', 'code', 'invoice_type'
        )
    }
    statements = {(row.supplier_id, row.kind): row for row in live_statements(month)}
    carry_candidates = [
        (pk, kind, everything[pk, kind], both.get(pk), grouped[pk, kind])
        for pk, kind in visible
        if (statements.get((pk, kind)) or statements.get((pk, ''))) is None and everything[pk, kind]['activity'] == 0
    ]
    carried_map = _carried_statements(month, carry_candidates)
    from . import approval_flows

    instances = approval_flows.active_instances(
        f'supplierstatement:{st.pk}'
        for st in statements.values()
        if st.review_status == SupplierStatement.ReviewStatus.PENDING_REVIEW
    )

    def _row_state(pk, kind):
        stmt = statements.get((pk, kind)) or statements.get((pk, ''))
        if stmt is None and (pk, kind) in carried_map:
            return _carried_state(carried_map[(pk, kind)], everything[pk, kind])
        state = _state(stmt, everything[pk, kind], both.get(pk), grouped[pk, kind])
        if stmt and state['status'] == 'pending_review':
            state['can_review'] = may_review(user, stmt, instances.get(f'supplierstatement:{stmt.pk}'))
        if stmt and allowed is None and stmt.kind:
            state['batch_closing'] = str(stmt.closing)
            state['batch_size'] = len(stmt.order_checks)
        return state

    rows = [
        {
            'supplier': pk,
            'supplier_name': partners[pk]['name'],
            'supplier_code': partners[pk]['code'],
            'kind': kind,
            'kind_label': buy_kinds.LABELS[kind],
            'no_invoice': partners[pk]['invoice_type'] == 'none',
            'orders': total['orders'],
            'active': total['activity'] > 0,
            **{key: format(total[key], '.2f') for key in (*FACTS, 'closing', *INVOICING)},
            **_row_state(pk, kind),
        }
        for (pk, kind), total in visible.items()
    ]
    rows.sort(
        key=lambda row: (not row['active'], row['supplier_name'], row['supplier'], buy_kinds.KINDS.index(row['kind']))
    )
    return {'month': month, 'through': str(end), 'rows': rows}


def export_overview(user, month, file_format='xlsx'):
    report = overview(user, month)
    headers = [
        '供应商编码',
        '供应商',
        '类别',
        '对账月份',
        '截至日期',
        '采购单数',
        '期初',
        '收货',
        '退货',
        '净付款',
        '期末',
        '累计已收票',
        '已到货未收票',
        '当月有往来',
        '对账状态',
        '对账人',
        '对账说明',
    ]
    tabular.check_export_size(len(report['rows']))
    rows = [
        [
            row['supplier_code'],
            row['supplier_name'],
            row['kind_label'],
            report['month'],
            report['through'],
            row['orders'],
            *(row[key] for key in (*FACTS, 'closing', *INVOICING)),
            '是' if row['active'] else '否',
            row['status_label'],
            row['confirmed_by'],
            row['check_reason'],
        ]
        for row in report['rows']
    ]
    return tabular.document(
        f'supplier-monthly-all-{month}', headers, rows, file_format, numeric={5, 6, 7, 8, 9, 10, 11, 12}
    )


def output_purchases(params):
    """打印、导出和上传比对共用。只有参数缺省才表示整月。"""
    if any(key.startswith('purchases[') for key in params):
        raise ValidationError({'purchases': '请用 purchases 传入逗号分隔的采购单编号。'})
    if 'purchases' not in params:
        return None
    if hasattr(params, 'getlist') and len(params.getlist('purchases')) != 1:
        raise ValidationError({'purchases': '请用逗号分隔采购单编号。'})
    value = params['purchases']
    if isinstance(value, str):
        return value.split(',')
    return value if isinstance(value, list) else []


def summary(user, supplier, month, kind='', *, purchases=None):
    """一家供应商一类采购的月度对账；kind 见 kind_for。"""

    require_role(user, PURCHASE_MONEY_READERS)
    start, end = bounds(month)
    if not str(supplier).isdigit():
        raise ValidationError({'supplier': '请选择供应商。'})
    kind = kind_for(user, int(supplier), month, kind)
    entries_meta = list(
        Entry.objects.filter(
            purchase__supplier_id=supplier,
            purchase__kind=kind,
            project__in=projects_for(user, Project.objects.all(), PURCHASE_MONEY_READERS),
        )
        .values(
            'pk', 'purchase_id', 'purchase__code', 'purchase__source_po', 'project_id', 'project__name', 'project__code'
        )
        .order_by('project_id', 'id')
    )
    entry_ids = [item['pk'] for item in entries_meta]
    purchase_to_entry = {item['purchase_id']: item['pk'] for item in entries_meta if item['purchase_id']}
    buckets = {pk: [ZERO, ZERO, ZERO, ZERO] for pk in entry_ids}
    delivered = dict.fromkeys(entry_ids, ZERO)
    if entry_ids:
        for purchase_id, move_kind, received_date, created_at, value, supplier_credit in StockMove.objects.filter(
            purchase_line__purchase_id__in=list(purchase_to_entry),
            kind__in=['receipt', 'purchase_return', 'receipt_reversal'],
        ).values_list(
            'purchase_line__purchase_id',
            'kind',
            'received_date',
            'created_at',
            'value',
            'supplier_credit',
        ):
            day = received_date or timezone.localdate(created_at)
            amount = value if move_kind == 'receipt' else -supplier_credit
            row_totals = buckets[purchase_to_entry[purchase_id]]
            if day <= end:
                delivered[purchase_to_entry[purchase_id]] += amount
            if day < start:
                row_totals[0] += amount
            elif day <= end:
                if move_kind in ('receipt', 'receipt_reversal'):
                    row_totals[1] += amount
                else:
                    row_totals[2] -= amount
        for entry_id, pay_date, amount in Payment.objects.filter(entry_id__in=entry_ids).values_list(
            'entry_id', 'date', 'amount'
        ):
            row_totals = buckets[entry_id]
            if pay_date < start:
                row_totals[0] -= amount
            elif pay_date <= end:
                row_totals[3] += amount
    rows = []
    for meta in entries_meta:
        opening, received, returned, paid = buckets[meta['pk']]
        closing = opening + received - returned - paid
        if opening == ZERO and received == ZERO and returned == ZERO and paid == ZERO and closing == ZERO:
            continue
        rows.append(
            {
                'entry': meta['pk'],
                'purchase': meta['purchase_id'],
                'code': meta['purchase__code'],
                'original_po': meta['purchase__source_po'] or meta['purchase__code'],
                'project_code': meta['project__code'],
                'project': meta['project_id'],
                'project_name': meta['project__name'],
                'opening': format(opening, '.2f'),
                'received': format(received, '.2f'),
                'returned': format(returned, '.2f'),
                'paid': format(paid, '.2f'),
                'closing': format(closing, '.2f'),
            }
        )
    if len(rows) > 200:
        raise ValidationError('本月有余额或发生额的供应商应付超过200单，请分批在原应付页面核对。')
    if purchases is not None:
        chosen = selected_orders({'purchases': purchases}, {'rows': rows})
        rows = [row for row in rows if row['purchase'] in chosen]
        entry_ids = [row['entry'] for row in rows]
    invoiced = invoiced_totals(row['purchase'] for row in rows)
    for row in rows:
        received_invoices = invoiced.get(row['purchase'], ZERO)
        row['invoiced'] = format(received_invoices, '.2f')
        row['uninvoiced'] = format(uninvoiced_amount(delivered[row['entry']], received_invoices), '.2f')
    totals = {
        key: str(sum((Decimal(row[key]) for row in rows), ZERO))
        for key in ('opening', 'received', 'returned', 'paid', 'closing', 'invoiced', 'uninvoiced')
    }
    result = {
        'supplier': int(supplier),
        'kind': kind,
        'month': month,
        'through': str(end),
        'rows': rows,
        'totals': totals,
    }
    groups = {}
    for row in rows:
        groups.setdefault(row['original_po'], []).append(row)
    po_totals = [
        {
            'original_po': code,
            'projects': [row['project_code'] for row in parts],
            **{key: format(sum(Decimal(row[key]) for row in parts), '.2f') for key in totals},
        }
        for code, parts in groups.items()
        if len(parts) > 1 or parts[0]['code'] != code
    ]
    from .monthly_payment import by_method

    # 只作展示，不进快照：付款方式不影响对账是否一致。
    paid_methods = by_method(Payment.objects.filter(entry_id__in=entry_ids, date__gte=start, date__lte=end))
    return {
        **result,
        'kind_label': buy_kinds.LABELS[kind],
        'kinds': [
            {'value': value, 'label': buy_kinds.LABELS[value]} for value in kinds_present(user, int(supplier), month)
        ],
        'po_totals': po_totals,
        'paid_methods': paid_methods,
        'snapshot_hash': fingerprint(result),
    }


def detail_rows(user, supplier, month, kind='', *, purchases=None, with_orders=False):
    """kind 为空是本人能看的全部类别。查询该供应商在指定月份内的每一笔收货、退货及反审冲回物料明细（供供应商逐行核账导出）。"""
    require_role(user, PURCHASE_MONEY_READERS)
    start, end = bounds(month)
    if not str(supplier).isdigit():
        raise ValidationError({'supplier': '请选择供应商。'})
    allowed_projects = projects_for(user, Project.objects.all(), PURCHASE_MONEY_READERS)
    moves = (
        StockMove.objects.filter(
            purchase_line__purchase__supplier_id=supplier,
            project__in=allowed_projects,
            kind__in=['receipt', 'purchase_return', 'receipt_reversal'],
        )
        .select_related('purchase_line__purchase', 'purchase_line__item', 'project')
        .order_by('received_date', 'created_at', 'pk')
    )
    if kind:
        kind_for(user, int(supplier), month, kind)
        moves = moves.filter(purchase_line__purchase__kind=kind)
    if purchases is not None:
        moves = moves.filter(purchase_line__purchase_id__in=purchases)
    moves = buy_kinds.scope(user, moves, 'purchase_line__purchase__')
    kind_labels = {'receipt': '采购收货', 'purchase_return': '采购退货', 'receipt_reversal': '反审冲回'}
    result = []
    for move in moves:
        day = move.received_date or timezone.localdate(move.created_at)
        if day < start or day > end:
            continue
        line = move.purchase_line
        item = line.item
        amount = move.value if move.kind == 'receipt' else -move.supplier_credit
        result.append(
            {
                'date': day.isoformat(),
                'kind': kind_labels.get(move.kind, move.kind),
                **({'order_id': line.purchase_id, 'buy_kind': line.purchase.kind} if with_orders else {}),
                'po_code': line.purchase.code,
                'original_po': line.purchase.original_po,
                'project_name': move.project.name if move.project_id else '',
                'item_code': item.code,
                'item_name': item.name,
                'specification': item.specification,
                'drawing_number': item.drawing_number,
                'unit': item.unit,
                'quantity': str(move.quantity),
                'unit_price': price_text(line.unit_price),
                'amount': f'{amount:.2f}',
                'remark': move.remark or move.reason,
            }
        )
    return result


def receipts_hash(user, supplier, month, kind=''):
    """当月收退货的指纹：比对对账单以后有没有再收货、退货或改数量。"""
    return fingerprint(
        [
            [row[key] for key in ('date', 'kind', 'po_code', 'item_code', 'quantity', 'unit_price', 'amount')]
            for row in detail_rows(user, supplier, month, kind)
        ]
    )


def export(user, supplier, month, file_format='xlsx', *, detail=False, kind='', purchases=None):
    """导出供应商月度对账单（与界面查询同一口径与权限范围，附带期末合计与进项收票进度；detail=True 附加物料逐行收退货明细）。"""
    report = summary(user, supplier, month, kind, purchases=purchases)
    partner_name = Partner.all_objects.filter(pk=report['supplier']).values_list('name', flat=True).first() or ''
    file_id = f'{report["supplier"]}-{report["month"]}-{report["kind"]}'
    if purchases is not None:
        file_id += f'-selected-{len(purchases)}'
    headers = [
        '供应商',
        '类别',
        '对账月份',
        '截至日期',
        '项目',
        '采购单',
        '期初',
        '收货',
        '退货',
        '净付款',
        '期末',
        '累计已收票',
        '已到货未收票',
        '原PO号',
    ]
    rows = [
        [
            partner_name or f'供应商 #{report["supplier"]}',
            report['kind_label'],
            report['month'],
            report['through'],
            row['project_name'],
            row['code'],
            row['opening'],
            row['received'],
            row['returned'],
            row['paid'],
            row['closing'],
            row['invoiced'],
            row['uninvoiced'],
            row['original_po'],
        ]
        for row in report['rows']
    ]
    totals = report['totals']
    rows.append(
        [
            partner_name or f'供应商 #{report["supplier"]}',
            report['kind_label'],
            report['month'],
            report['through'],
            '合计',
            ('所选' if purchases is not None else '共') + f' {len(report["rows"])} 单',
            totals['opening'],
            totals['received'],
            totals['returned'],
            totals['paid'],
            totals['closing'],
            totals['invoiced'],
            totals['uninvoiced'],
            '',
        ]
    )
    if detail:
        details = detail_rows(user, supplier, month, report['kind'], purchases=purchases)
        d_headers = [
            '日期',
            '类型',
            '采购单',
            '项目',
            '物料编码',
            '物料名称',
            '规格型号',
            '单位',
            '数量',
            '单价',
            '对账金额',
            '备注/送货说明',
            '原PO号',
        ]
        d_rows = [
            [
                row['date'],
                row['kind'],
                row['po_code'],
                row['project_name'],
                row['item_code'],
                row['item_name'],
                row['specification'],
                row['unit'],
                row['quantity'],
                row['unit_price'],
                row['amount'],
                row['remark'],
                row['original_po'],
            ]
            for row in details
        ]
        if file_format == 'csv':
            return tabular.document(
                f'supplier-monthly-detail-{file_id}',
                d_headers,
                d_rows,
                'csv',
                numeric={8, 9, 10},
            )
        return tabular.document(
            f'supplier-monthly-detail-{file_id}',
            headers,
            rows,
            file_format,
            numeric={6, 7, 8, 9, 10, 11, 12},
            sheet_name='月度汇总',
            extra_sheets=[('收退货明细', d_headers, d_rows, {8, 9, 10})],
        )
    return tabular.document(
        f'supplier-monthly-{file_id}',
        headers,
        rows,
        file_format,
        numeric={6, 7, 8, 9, 10, 11, 12},
    )


def lock_projects(supplier):
    # Match the normal project-before-entry locking order across every affected order.
    project_ids = PurchaseOrder.objects.filter(supplier_id=supplier).values('project_id')
    list(Project.objects.filter(pk__in=project_ids).select_for_update().order_by('pk'))


def selected_orders(data, report):
    if 'purchases' not in data:
        return None
    values = data['purchases']
    if not isinstance(values, list) or not 1 <= len(values) <= 200:
        raise ValidationError({'purchases': '请勾选 1 至 200 张采购单。'})
    chosen = {identity(v, 'purchases') for v in values}
    if len(chosen) != len(values) or not chosen.issubset(row['purchase'] for row in report['rows']):
        raise Conflict('所选采购单重复或不在当前供应商、月份、采购类别及可见项目内，请刷新。')
    return chosen


def mark(user, supplier, month, kind, totals, reason, checks=None, *, approved=False, prior_checks=None):
    """登记对账；采购员提交后待采购经理复核，采购经理本人提交直接复核生效。同月同类原有标记作废留痕。"""
    SupplierStatement.objects.filter(supplier_id=supplier, month=month, kind__in=[kind, ''], void_reason='').update(
        void_reason='重新对账', updated_by=user, updated_at=timezone.now()
    )
    return save(
        SupplierStatement(
            supplier_id=supplier,
            month=month,
            kind=kind,
            order_checks=checks or {},
            prior_checks=prior_checks or {},
            opening=totals['opening_outside'],
            **{
                field: totals[field]
                for field in ('received', 'returned', 'paid', 'closing', 'paid_outside', 'uninvoiced')
            },
            reason=reason,
            review_status=(
                SupplierStatement.ReviewStatus.APPROVED if approved else SupplierStatement.ReviewStatus.PENDING_REVIEW
            ),
            reviewed_by=user if approved else None,
            reviewed_at=timezone.now() if approved else None,
            review_note='采购经理对账并复核' if approved else '',
        ),
        user,
    )


def check(actor, key, data):
    """采购核对收货、退货与供应商账单一致后提交对账：
    - 采购员提交后进入「待采购经理复核」，经采购经理复核通过后才可关联先到发票并由财务确认；
    - 采购经理本人提交视为已过采购经理节点，直接生效并流转至财务确认。
    """

    def execute(user):
        fields(data, {'supplier', 'month', 'kind', 'expected_snapshot', 'reason', 'purchases'})
        reason = text(data, 'reason', default='')
        supplier = identity(data.get('supplier'), 'supplier')
        month = text(data, 'month', maximum=7)
        lock_projects(supplier)
        kind = kind_for(user, supplier, month, data.get('kind'), strict=True)
        facts = purchase_facts(month, supplier, kind)
        chosen, checks = None, {}
        prior = live_statements(month).filter(supplier_id=supplier, kind__in=[kind, '']).order_by('-kind').first()
        sources = approved_sources(prior, facts)
        if prior and prior.review_status == SupplierStatement.ReviewStatus.PENDING_REVIEW:
            raise Conflict('本月已有待采购经理复核的对账单，请先完成复核或撤销。')
        if 'purchases' in data:
            report = summary(user, supplier, month, kind)
            if data.get('expected_snapshot') != report['snapshot_hash']:
                raise Conflict('采购单明细或金额已变化，请刷新后重新勾选。')
            chosen = selected_orders(data, report)
            if prior and not prior.kind:
                raise Conflict('旧版合并对账请先由采购经理撤销，再分批对账。')
            if (
                prior
                and not prior.order_checks
                and prior.review_status == SupplierStatement.ReviewStatus.APPROVED
                and statement_of(supplier, month, kind)['status'] == 'confirmed'
            ):
                raise Conflict('本月已经完成整月对账，请刷新。')
            if sources.keys() & chosen:
                raise Conflict('所选 PO 已有对账记录，请刷新后只勾选待对账的 PO。')
        totals = supplier_totals(facts.values()).get(supplier)
        if totals is None:
            raise Conflict('该供应商本月没有收退货、付款或期初余额可核对。')
        if chosen is None and data.get('expected_snapshot') != check_hash(totals):
            raise Conflict('收退货或付款已变化，请刷新后重新核对。')
        from .invoices import link_waiting

        reason = reason or '收货、退货与供应商账单核对无误'
        if chosen is None and sources:
            chosen = {pk for pk, row in facts.items() if any(row[k] for k in FACTS)} - sources.keys()
            if not chosen:
                raise Conflict('本月已全部复核，无需重复提交。')
        if chosen:
            checks = {str(pk): order_hash(facts[pk]) for pk in chosen}
            totals = supplier_totals(facts[pk] for pk in chosen)[supplier]
        approved = has_role(user, BUSINESS_PURCHASE_MANAGER)
        statement = mark(
            user,
            supplier,
            month,
            kind,
            totals,
            reason,
            checks,
            approved=approved,
            prior_checks={
                str(pk): [
                    order_hash(facts[pk]),
                    source,
                    format(
                        facts[pk]['opening'] + facts[pk]['received'] - facts[pk]['returned'] - facts[pk]['paid'], '.2f'
                    ),
                ]
                for pk, source in sources.items()
            },
        )
        from . import approval_flows

        inst = approval_flows.start(
            user,
            'supplier_reconciliation',
            f'supplierstatement:{statement.pk}',
            amount=abs(statement.closing),
        )
        if inst is not None:
            if approval_flows.current_stage(inst) == 'review':
                approved = False
                statement.review_status = SupplierStatement.ReviewStatus.PENDING_REVIEW
                statement.reviewed_by = None
                statement.reviewed_at = None
                statement.review_note = ''
            else:
                approved = True
                statement.review_status = SupplierStatement.ReviewStatus.APPROVED
                statement.reviewed_by = user
                statement.reviewed_at = timezone.now()
                statement.review_note = '发起人具备复核权限，自动通过'
            save(statement, user)
        linked = link_waiting(user, supplier, month, chosen if chosen is not None else facts.keys()) if approved else 0
        after = purchase_facts(month, supplier, kind) if linked else facts
        left = sum((r['uninvoiced'] for pk, r in after.items() if chosen is None or pk in chosen), ZERO)
        done = audit(
            user,
            'supplier.monthly_check',
            statement,
            supplier=supplier,
            month=month,
            kind=kind,
            closing=str(totals['closing']),
            uninvoiced=str(totals['uninvoiced']),
            linked_invoices=linked,
            purchases=sorted(chosen or []),
            review_status=statement.review_status,
            reason=reason,
        )
        return {
            **done,
            'linked': linked,
            'to_invoice': f'{left:.2f}',
            'review_status': statement.review_status,
            'needs_pm_review': not approved,
            'review_token': review_token(statement),
        }

    return perform(
        actor=actor,
        key=key,
        operation='supplier.monthly_check',
        payload=data,
        authorize=lambda user: require_role(user, PURCHASE_ROLES),
        execute=execute,
    )


def may_review(user, statement, instance):
    from . import approval_flows

    if not user.is_active or user.pk == statement.created_by_id:
        return False
    if instance is not None:
        return approval_flows.can_approve(user, instance, stage='review')[0]
    return has_role(user, BUSINESS_PURCHASE_MANAGER)


def review(actor, key, data):
    """采购经理复核通过采购员提交的月度对账单，通过后自动关联先到发票并开放财务确认。"""

    def execute(user):
        fields(data, {'supplier', 'month', 'kind', 'expected_snapshot', 'reason', 'review_token'})
        reason = text(data, 'reason', default='') or '采购经理复核通过'
        supplier = identity(data.get('supplier'), 'supplier')
        month = text(data, 'month', maximum=7)
        lock_projects(supplier)
        kind = kind_for(user, supplier, month, data.get('kind'), strict=True)
        statement = (
            SupplierStatement.objects.select_for_update()
            .filter(supplier_id=supplier, month=month, kind__in=[kind, ''], void_reason='')
            .order_by('-kind')
            .first()
        )
        if statement is None or statement.review_status != SupplierStatement.ReviewStatus.PENDING_REVIEW:
            raise Conflict('该供应商本月没有待采购经理复核的对账单，请刷新。')
        if data.get('review_token') != review_token(statement):
            raise Conflict('复核批次已变化，请刷新并核对本批采购单和金额。')
        if user.pk == statement.created_by_id:
            raise PermissionDenied('提交人不能复核自己的对账单。')
        facts = purchase_facts(month, supplier, statement.kind or kind)
        own = supplier_totals(facts.values()).get(supplier)
        if own is None:
            raise Conflict('该供应商本月没有可复核的收退货或资金记录。')
        if statement.order_checks:
            valid = valid_orders(statement, facts)
            if len(valid) != len(statement.order_checks):
                raise Conflict('采购提交后收退货或付款有变动，请退回由采购重新核对。')
            chosen = {int(pk) for pk in statement.order_checks}
        else:
            if not _statement_unchanged(statement, own):
                raise Conflict('采购提交后收退货或付款有变动，请退回由采购重新核对。')
            if data.get('expected_snapshot') and data.get('expected_snapshot') != check_hash(own):
                raise Conflict('收退货或付款已变化，请刷新后重新复核。')
            chosen = None
        from . import approval_flows

        inst = approval_flows.active_instance(f'supplierstatement:{statement.pk}')
        if not may_review(user, statement, inst):
            raise PermissionDenied('当前审批节点不由你复核。')
        stage_done = True
        if inst is not None:
            _, stage_done, _, _ = approval_flows.advance(user, inst, note=reason, stage='review')
        if stage_done:
            statement.review_status = SupplierStatement.ReviewStatus.APPROVED
            statement.reviewed_by = user
            statement.reviewed_at = timezone.now()
            statement.review_note = reason
        else:
            statement.review_note = reason
        save(statement, user)
        from .invoices import link_waiting

        linked = (
            link_waiting(user, supplier, month, chosen if chosen is not None else facts.keys()) if stage_done else 0
        )
        after = purchase_facts(month, supplier, statement.kind or kind) if linked else facts
        left = sum((r['uninvoiced'] for pk, r in after.items() if chosen is None or pk in chosen), ZERO)
        done = audit(
            user,
            'supplier.monthly_review',
            statement,
            supplier=supplier,
            month=month,
            kind=statement.kind or kind,
            linked_invoices=linked,
            reason=reason,
        )
        return {**done, 'linked': linked, 'to_invoice': f'{left:.2f}', 'review_status': statement.review_status}

    from apps.core.permissions import BUSINESS_FINANCE, BUSINESS_MANAGERS

    from . import approval_flows

    review_roles = (
        (BUSINESS_PURCHASE_MANAGER | BUSINESS_MANAGERS | BUSINESS_FINANCE)
        if approval_flows.is_configured('supplier_reconciliation')
        else BUSINESS_PURCHASE_MANAGER
    )
    return perform(
        actor=actor,
        key=key,
        operation='supplier.monthly_review',
        payload=data,
        authorize=lambda user: require_role(user, review_roles),
        execute=execute,
    )


def reject(actor, key, data):
    """采购经理退回待复核的供应商月度对账单，由采购重新核对后再次提交。"""

    def execute(user):
        fields(data, {'supplier', 'month', 'kind', 'reason', 'review_token'})
        reason = text(data, 'reason')
        supplier = identity(data.get('supplier'), 'supplier')
        month = text(data, 'month', maximum=7)
        lock_projects(supplier)
        kind = kind_for(user, supplier, month, data.get('kind'), strict=True)
        statement = (
            SupplierStatement.objects.select_for_update()
            .filter(supplier_id=supplier, month=month, kind__in=[kind, ''], void_reason='')
            .order_by('-kind')
            .first()
        )
        if statement is None or statement.review_status != SupplierStatement.ReviewStatus.PENDING_REVIEW:
            raise Conflict('该供应商本月没有待采购经理复核的对账单，请刷新。')
        if data.get('review_token') != review_token(statement):
            raise Conflict('复核批次已变化，请刷新并核对本批采购单和金额。')
        if user.pk == statement.created_by_id:
            raise PermissionDenied('提交人不能复核自己的对账单。')
        from . import approval_flows

        resource = f'supplierstatement:{statement.pk}'
        if not may_review(user, statement, approval_flows.active_instance(resource)):
            raise PermissionDenied('当前审批节点不由你退回。')
        approval_flows.close(user, resource, status='rejected', note=reason)
        statement.review_status = SupplierStatement.ReviewStatus.REJECTED
        statement.reviewed_by = user
        statement.reviewed_at = timezone.now()
        statement.review_note = reason
        save(statement, user)
        return audit(
            user,
            'supplier.monthly_reject',
            statement,
            supplier=supplier,
            month=month,
            kind=statement.kind or kind,
            reason=reason,
        )

    return perform(
        actor=actor,
        key=key,
        operation='supplier.monthly_reject',
        payload=data,
        authorize=lambda user: require_role(user, BUSINESS_PURCHASE_MANAGER),
        execute=execute,
    )


def uncheck(actor, key, data):
    def execute(user):
        fields(data, {'supplier', 'month', 'kind', 'reason'})
        reason = text(data, 'reason')
        supplier = identity(data.get('supplier'), 'supplier')
        month = text(data, 'month', maximum=7)
        lock_projects(supplier)
        kind = kind_for(user, supplier, month, data.get('kind'), strict=True)
        statement = (
            SupplierStatement.objects.filter(supplier_id=supplier, month=month, kind__in=[kind, ''], void_reason='')
            .order_by('-kind')
            .first()
        )
        if statement is None:
            raise Conflict('该供应商本月尚未对账或已撤销，请刷新。')
        if not statement.kind and buy_kinds.limited(user):
            raise Conflict('这个月是标准件、非标件合在一起对的账，请采购经理撤销后各自重新对账。')
        if (
            statement.prior_checks or statement.review_status == SupplierStatement.ReviewStatus.APPROVED
        ) and not has_role(user, BUSINESS_PURCHASE_MANAGER):
            raise PermissionDenied('该月度对账单已由采购经理复核通过，须由采购经理撤销。')
        authorized = list(
            Reconciliation.objects.filter(
                entry__purchase__supplier_id=supplier,
                entry__purchase__kind__in=[statement.kind] if statement.kind else buy_kinds.KINDS,
                settlement_month=month,
                status='confirmed',
            )
            .order_by('pk')
            .values_list('code', flat=True)
        )
        if authorized:
            raise Conflict(
                f'财务已按本月对账生成付款依据（{"、".join(authorized[:5])}{" 等" if len(authorized) > 5 else ""}），'
                '请财务先作废这些对账单，再撤销对账。'
            )
        from . import approval_flows

        approval_flows.close(user, f'supplierstatement:{statement.pk}', note=reason)
        statement.void_reason = reason
        save(statement, user)
        return audit(user, 'supplier.monthly_uncheck', statement, supplier=supplier, month=month, reason=reason)

    return perform(
        actor=actor,
        key=key,
        operation='supplier.monthly_uncheck',
        payload=data,
        authorize=lambda user: require_role(user, PURCHASE_ROLES),
        execute=execute,
    )


def confirm(actor, key, data):

    from . import reconciliation

    def execute(user):
        fields(
            data,
            {
                'supplier',
                'month',
                'kind',
                'expected_snapshot',
                'counterparty_balance',
                'reason',
                'purchases',
                'review_token',
            },
        )
        reason = text(data, 'reason', default='') or '月结确认'
        supplier = identity(data.get('supplier'), 'supplier')
        lock_projects(supplier)
        kind = kind_for(user, supplier, data.get('month'), data.get('kind'), strict=True)
        report = summary(user, data.get('supplier'), data.get('month'), kind)
        if data.get('expected_snapshot') != report['snapshot_hash']:
            raise Conflict('收退货或资金事实已变化，请重新查询月度对账。')
        chosen = selected_orders(data, report)
        if chosen:
            rows = [row for row in report['rows'] if row['purchase'] in chosen]
            report = {
                **{key: report[key] for key in ('supplier', 'month', 'kind', 'kind_label', 'through', 'snapshot_hash')},
                'rows': rows,
                'totals': {key: str(sum(Decimal(row[key]) for row in rows)) for key in report['totals']},
            }
        if reconciliation.signed_number(data.get('counterparty_balance'), 'counterparty_balance') != Decimal(
            report['totals']['closing']
        ):
            raise Conflict('月度期末余额与供应商不一致，请核对原收退货或资金记录后重试。')
        created, reused, no_invoice = [], [], False
        if not report['rows']:
            raise Conflict('该供应商本月没有收退货、付款或期初余额可核对。')
        require_checked(supplier, report['month'], kind, chosen)
        stmt = (
            live_statements(report['month'])
            .filter(
                supplier_id=supplier,
                kind__in=[kind, ''],
            )
            .order_by('-kind')
            .first()
        )
        if stmt is None:
            stmt = _carried_statement_for(supplier, report['month'], kind)
        if 'review_token' in data and (not stmt or review_token(stmt) != data['review_token']):
            raise Conflict('对账批次已更新，请重新核对供应商和金额。')
        previous = {}
        if stmt and stmt.prior_checks:
            previous = SupplierStatement.objects.filter(
                pk__in={value[1] for value in stmt.prior_checks.values()},
                supplier_id=supplier,
                month=stmt.month,
                kind=stmt.kind,
                review_status=SupplierStatement.ReviewStatus.APPROVED,
            ).in_bulk()
        has_advances = any(Decimal(row['closing']) < 0 for row in report['rows'])
        advance_count = sum(1 for row in report['rows'] if Decimal(row['closing']) < 0)
        active = reconciliation.active_settlements([row['entry'] for row in report['rows']])
        for row in report['rows']:
            if Decimal(row['closing']) <= 0:
                # 预付负余额或零余额采购单不自动跨单抵扣或生成付款授权，财务按原单核对退款或抵扣；
                # 其余正向应付采购单正常生成本单对账授权，避免单一预付采购单阻断整月对账。
                continue
            entry = Entry.objects.select_for_update().get(pk=row['entry'])
            provisional = reconciliation.Reconciliation(
                entry=entry, kind='settlement', settlement_month=report['month']
            )
            snap = reconciliation.snapshot(provisional)
            eligible = Decimal(snap['eligible'])
            if eligible <= 0:
                limit = snap['invoice_match']['limit']
                no_invoice = no_invoice or (limit is not None and Decimal(limit) <= 0)
                continue
            prior = stmt.prior_checks.get(str(row['purchase'])) if stmt else None
            source = previous.get(prior[1]) if prior else stmt
            if not source or source.review_status != SupplierStatement.ReviewStatus.APPROVED:
                raise Conflict('找不到本单复核依据，请重新核对。')
            # 持有项目及应付锁。重试、跨月结转、已部分使用的授权都只占一次额度。
            if entry.pk in active:
                reused.append(active[entry.pk].pk)
                continue
            result = reconciliation.create(
                user,
                str(uuid.uuid5(uuid.NAMESPACE_URL, f'{key}:entry:{entry.pk}')),
                {
                    'entry': entry.pk,
                    'kind': 'settlement',
                    'settlement_month': report['month'],
                    'counterparty_balance': snap['balance'],
                    'approved_amount': str(eligible),
                    'basis': f'供应商 {report["supplier"]} 月度核对 {report["month"]} {report["kind_label"]}',
                    'reason': reason,
                },
                # Same entry, kind and month under the locks held since the provisional snapshot above.
                prepared=snap,
                from_monthly=source,
            )
            reconciliation.action(
                user,
                str(uuid.uuid5(uuid.NAMESPACE_URL, f'{key}:confirm:{entry.pk}')),
                result['id'],
                {'reason': reason},
                checked=True,
            )
            created.append(result['id'])
        if no_invoice and not created and not reused:
            raise Conflict('对账金额已确认，供应商的发票还没到。公司规则要求见票付款，请登记发票后再确认。')
        from .boss_approval import statements_confirmed

        confirmed = reconciliation.Reconciliation.objects.filter(pk__in=created).select_related(
            'entry__purchase__supplier'
        )
        approval = statements_confirmed(
            user,
            confirmed.prefetch_related('payments').order_by('pk'),
            f'{Partner.all_objects.get(pk=supplier).name} {report["month"]} {report["kind_label"]}月结',
        )
        AuditLog.objects.create(
            actor=user,
            operation='supplier.monthly_confirm',
            resource=f'supplier:{report["supplier"]}',
            detail={
                'report': report,
                'reconciliations': created,
                'reused': reused,
                'has_advances': has_advances,
                'advance_count': advance_count,
                'reason': reason,
            },
        )
        return {
            'reconciliations': created,
            'reused': reused,
            'requires_advance_review': has_advances,
            'advance_count': advance_count,
            'boss_approval': bool(approval and approval.status == 'pending'),
        }

    return perform(
        actor=actor,
        key=key,
        operation='supplier.monthly_confirm',
        payload=data,
        authorize=lambda user: require_role(user, BUSINESS_FINANCE),
        execute=execute,
    )
