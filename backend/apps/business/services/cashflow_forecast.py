"""未来 30/60/90 天资金滚动预测（现金流日历，纯只读投影）。

权限口径：全公司级现金流预测仅对系统管理员、财务及已显式授权经营报表的总经理开放。
数据来源：
1. 未结应收/应付/费用明细（复用 payment_terms.schedule 与已收货账期到期日，区分已触发确定回款与待触发预计回款）；
2. 已批准/部分收货的在途未到货采购（扣除已预付超额部分，按预计到货日+账期推算付款日，避免重复计提）；
3. 月度固定工资估算（按最近一期工资表的企业全口径人工支出与发薪日推算，跳过当月已发放工资）；
4. 公司固定运营费用估算（按近 3 个完整自然月 CompanyExpense 均值推算）。
"""

import calendar
from datetime import timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.db.models import DecimalField, F, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.permissions import ADMIN, FINANCE, has_role, reports_allowed

from ..models import (
    AcceptanceBill,
    CompanyExpense,
    Entry,
    ExpenseClaim,
    HRPayrollItem,
    HRPayrollPeriod,
    PurchaseOrder,
)
from . import bills, payment_terms
from .common import ZERO, rounded

ALLOWED_HORIZONS = {30, 60, 90}
DEFAULT_PAY_DAY = 15
DEFAULT_COMPANY_EXPENSE_DAY = 25


def can_view_cashflow(user):
    """全公司资金预测权限：管理员、财务，或已显式授权经营报表的总经理。"""
    return has_role(user, ADMIN | FINANCE) or reports_allowed(user)


def _money(value):
    return f'{rounded(value):.2f}'


def _parse_horizon(params):
    raw = params.get('horizon') if params else None
    if raw in (None, ''):
        return 90
    if isinstance(raw, bool) or not str(raw).strip().isdigit():
        raise ValidationError({'horizon': '预测周期仅支持 30、60 或 90 天。'})
    value = int(str(raw).strip())
    if value not in ALLOWED_HORIZONS:
        raise ValidationError({'horizon': '预测周期仅支持 30、60 或 90 天。'})
    return value


def _month_date(year, month, day):
    last_day = calendar.monthrange(year, month)[1]
    return timezone.localdate().replace(year=year, month=month, day=min(day, last_day))


def _payroll_baseline():
    """取最近一期工资表作为月度固定人工流出基线，返回 (月度金额, 参考月份, 发薪日, 已发放月份集合)。"""
    paid_months = set(
        HRPayrollPeriod.objects.filter(status=HRPayrollPeriod.Status.PAID).values_list('month', flat=True)
    )
    latest = HRPayrollPeriod.objects.filter(status=HRPayrollPeriod.Status.PAID).order_by('-month', '-pk').first()
    if latest is None:
        latest = (
            HRPayrollPeriod.objects.filter(
                status__in=[
                    HRPayrollPeriod.Status.PENDING_APPROVAL,
                    HRPayrollPeriod.Status.FINANCE_REVIEW,
                ]
            )
            .order_by('-month', '-pk')
            .first()
        )
    if latest is None:
        return ZERO, '', DEFAULT_PAY_DAY, paid_months
    agg = HRPayrollItem.objects.filter(period=latest).aggregate(
        employer=Sum('employer_cost'),
        net=Sum('net_pay'),
    )
    monthly = agg['employer'] or agg['net'] or ZERO
    pay_day = latest.pay_date.day if latest.pay_date else DEFAULT_PAY_DAY
    return rounded(monthly), latest.month, pay_day, paid_months


def _company_expense_baseline(today):
    """取近 3 个完整自然月的公司日常费用月均值（仅按有发生记录的月份求均，避免新上线系统被空月稀释）。"""
    first_of_this = today.replace(day=1)
    start_3m = first_of_this - relativedelta(months=3)
    by_month = {}
    for dt, amount in CompanyExpense.objects.filter(
        cancelled=False,
        date__gte=start_3m,
        date__lt=first_of_this,
    ).values_list('date', 'amount'):
        key = dt.strftime('%Y-%m')
        by_month[key] = by_month.get(key, ZERO) + amount
    if not by_month:
        return ZERO, 0
    avg = rounded(sum(by_month.values(), ZERO) / Decimal(len(by_month)))
    return avg, len(by_month)


def _iter_months(start_date, end_date):
    cur = start_date.replace(day=1)
    end_first = end_date.replace(day=1)
    while cur <= end_first:
        yield cur.year, cur.month
        cur = cur + relativedelta(months=1)


def forecast(user, params=None, *, today=None):
    """生成未来 30/60/90 天按周滚动的现金流预测、逾期积压池与明细项。"""
    if not can_view_cashflow(user):
        raise PermissionDenied('仅系统管理员、财务或获授权查看经营报表的总经理可查看公司级现金流预测。')

    horizon = _parse_horizon(params or {})
    today = today or timezone.localdate()
    horizon_end = today + timedelta(days=horizon - 1)

    # 构建按 7 天滚动的周桶
    weeks = []
    cursor = today
    idx = 1
    while cursor <= horizon_end:
        w_end = min(horizon_end, cursor + timedelta(days=6))
        weeks.append(
            {
                'index': idx,
                'label': f'第{idx}周 ({cursor.strftime("%m/%d")}-{w_end.strftime("%m/%d")})',
                'start_date': cursor,
                'end_date': w_end,
                'confirmed_inflow': ZERO,
                'pending_inflow': ZERO,
                'payable_outflow': ZERO,
                'committed_po_outflow': ZERO,
                'payroll_outflow': ZERO,
                'company_expense_outflow': ZERO,
                'items': [],
            }
        )
        cursor = w_end + timedelta(days=1)
        idx += 1

    def locate_week(target_date):
        if target_date < today or target_date > horizon_end:
            return None
        return weeks[(target_date - today).days // 7]

    overdue_receivable = ZERO
    overdue_payable = ZERO
    overdue_refund_in = ZERO
    overdue_refund_out = ZERO
    overdue_items = []

    # 1. 未结应收 / 应付 / 费用（复用 payment_terms.schedule）
    amount_field = DecimalField(max_digits=18, decimal_places=2)
    open_entries = (
        payment_terms.with_sources(
            Entry.objects.filter(cancelled=False)
            .select_related('project', 'project__customer', 'purchase', 'purchase__supplier')
            .annotate(net_paid=Coalesce(Sum('payments__amount'), Value(ZERO), output_field=amount_field))
        )
        .exclude(amount=F('credit_amount') + F('net_paid'))
        .order_by('due_date', 'pk')
    )

    po_prepaid_excess = {}

    for entry in open_entries:
        bal = entry.amount - entry.credit_amount - entry.net_paid
        project = entry.project
        partner_name = ''
        if entry.purchase_id and entry.purchase.supplier_id:
            partner_name = entry.purchase.supplier.name
        elif project and project.customer_id:
            partner_name = project.customer.name
        entry_path = f'/projects/{project.pk}?tab=finance' if project else '/finance?section=entries'

        if entry.purchase_id and entry.kind == 'payable' and bal > ZERO:
            excess = payment_terms.prepaid_excess(entry)
            if excess > ZERO:
                po_prepaid_excess[entry.purchase_id] = po_prepaid_excess.get(entry.purchase_id, ZERO) + excess

        # 负余额：应收负余额=待退客户款（流出），应付/费用负余额=待收供应商退款（流入）
        if bal < ZERO:
            refund_amt = -bal
            due = entry.due_date
            if entry.kind == 'receivable':
                if due < today:
                    overdue_refund_out += refund_amt
                    overdue_items.append(
                        {
                            'direction': 'out',
                            'kind': 'refund_out',
                            'kind_label': '待退客户款',
                            'due_date': due.isoformat(),
                            'title': entry.title,
                            'project': entry.project_id,
                            'project_code': project.code if project else '',
                            'partner_name': partner_name,
                            'amount': refund_amt,
                            'path': entry_path,
                        }
                    )
                else:
                    bucket = locate_week(due)
                    if bucket is not None:
                        bucket['payable_outflow'] += refund_amt
                        bucket['items'].append(
                            {
                                'direction': 'out',
                                'kind': 'refund_out',
                                'kind_label': '待退客户款',
                                'due_date': due.isoformat(),
                                'title': entry.title,
                                'project': entry.project_id,
                                'project_code': project.code if project else '',
                                'partner_name': partner_name,
                                'amount': refund_amt,
                                'pending': False,
                                'path': entry_path,
                            }
                        )
            else:
                if due < today:
                    overdue_refund_in += refund_amt
                    overdue_items.append(
                        {
                            'direction': 'in',
                            'kind': 'refund_in',
                            'kind_label': '待收退款',
                            'due_date': due.isoformat(),
                            'title': entry.title,
                            'project': entry.project_id,
                            'project_code': project.code if project else '',
                            'partner_name': partner_name,
                            'amount': refund_amt,
                            'path': entry_path,
                        }
                    )
                else:
                    bucket = locate_week(due)
                    if bucket is not None:
                        bucket['confirmed_inflow'] += refund_amt
                        bucket['items'].append(
                            {
                                'direction': 'in',
                                'kind': 'refund_in',
                                'kind_label': '待收退款',
                                'due_date': due.isoformat(),
                                'title': entry.title,
                                'project': entry.project_id,
                                'project_code': project.code if project else '',
                                'partner_name': partner_name,
                                'amount': refund_amt,
                                'pending': False,
                                'path': entry_path,
                            }
                        )
            continue

        # 已取消项目不再预测正向回款或常规付款（退款已在上方处理）
        if project and project.status == 'cancelled':
            continue

        for slot in payment_terms.schedule(entry):
            due = slot['due_date']
            amt = slot['amount']
            pending = bool(slot.get('pending'))
            if amt <= ZERO or due is None:
                continue
            if entry.kind == 'receivable':
                if due < today:
                    if pending:
                        # 尚未触发起算事件但预计日期已过：放进第 1 周待触发预计回款，不虚增已逾期确定应收
                        bucket = weeks[0]
                        bucket['pending_inflow'] += amt
                        bucket['items'].append(
                            {
                                'direction': 'in',
                                'kind': 'receivable_pending',
                                'kind_label': '待触发预计回款',
                                'due_date': due.isoformat(),
                                'title': entry.title,
                                'project': entry.project_id,
                                'project_code': project.code if project else '',
                                'partner_name': partner_name,
                                'amount': amt,
                                'pending': True,
                                'path': entry_path,
                            }
                        )
                    else:
                        overdue_receivable += amt
                        overdue_items.append(
                            {
                                'direction': 'in',
                                'kind': 'receivable',
                                'kind_label': '逾期应收',
                                'due_date': due.isoformat(),
                                'title': entry.title,
                                'project': entry.project_id,
                                'project_code': project.code if project else '',
                                'partner_name': partner_name,
                                'amount': amt,
                                'path': entry_path,
                            }
                        )
                else:
                    bucket = locate_week(due)
                    if bucket is not None:
                        if pending:
                            bucket['pending_inflow'] += amt
                        else:
                            bucket['confirmed_inflow'] += amt
                        bucket['items'].append(
                            {
                                'direction': 'in',
                                'kind': 'receivable_pending' if pending else 'receivable',
                                'kind_label': '待触发预计回款' if pending else '应收回款',
                                'due_date': due.isoformat(),
                                'title': entry.title,
                                'project': entry.project_id,
                                'project_code': project.code if project else '',
                                'partner_name': partner_name,
                                'amount': amt,
                                'pending': pending,
                                'path': entry_path,
                            }
                        )
            else:
                kind_label = '采购应付' if entry.kind == 'payable' else '项目费用应付'
                if due < today:
                    overdue_payable += amt
                    overdue_items.append(
                        {
                            'direction': 'out',
                            'kind': entry.kind,
                            'kind_label': f'逾期{kind_label}',
                            'due_date': due.isoformat(),
                            'title': entry.title,
                            'project': entry.project_id,
                            'project_code': project.code if project else '',
                            'partner_name': partner_name,
                            'amount': amt,
                            'path': entry_path,
                        }
                    )
                else:
                    bucket = locate_week(due)
                    if bucket is not None:
                        bucket['payable_outflow'] += amt
                        bucket['items'].append(
                            {
                                'direction': 'out',
                                'kind': entry.kind,
                                'kind_label': kind_label,
                                'due_date': due.isoformat(),
                                'title': entry.title,
                                'project': entry.project_id,
                                'project_code': project.code if project else '',
                                'partner_name': partner_name,
                                'amount': amt,
                                'pending': False,
                                'path': entry_path,
                            }
                        )

    # 2. 已批准 / 部分收货的在途未到货采购（按预计到货日 + 采购账期推算付款日，并扣减该采购单已预付超额部分）
    open_pos = (
        PurchaseOrder.objects.filter(status__in=['approved', 'partial'])
        .exclude(project__status='cancelled')
        .select_related('project', 'supplier')
        .prefetch_related('lines')
        .order_by('due_date', 'pk')
    )
    for po in open_pos:
        prepaid_left = po_prepaid_excess.get(po.pk, ZERO)
        po_slots = []
        for line in po.lines.all():
            net_ordered = rounded((line.quantity + line.replace_quantity - line.cancelled_quantity) * line.unit_price)
            received_val = rounded(line.received_quantity * line.unit_price)
            unreceived = max(ZERO, net_ordered - received_val)
            if unreceived <= ZERO:
                continue
            arrival = max(today, line.due_date or po.due_date or today)
            if po.payment_term == 'manual':
                maturity = max(today, po.payment_due_date or arrival)
            else:
                maturity = payment_terms.due_date(arrival, po.payment_term, po.payment_days)
            po_slots.append((maturity, unreceived))
        po_slots.sort(key=lambda pair: pair[0])
        grouped = {}
        for maturity, unreceived in po_slots:
            if prepaid_left > ZERO:
                used = min(prepaid_left, unreceived)
                prepaid_left -= used
                unreceived -= used
            if unreceived <= ZERO:
                continue
            grouped[maturity] = grouped.get(maturity, ZERO) + unreceived
        for maturity, amt in grouped.items():
            bucket = locate_week(maturity)
            if bucket is None:
                continue
            bucket['committed_po_outflow'] += amt
            bucket['items'].append(
                {
                    'direction': 'out',
                    'kind': 'committed_po',
                    'kind_label': '在途采购预计付款',
                    'due_date': maturity.isoformat(),
                    'title': f'{po.code} 在途采购',
                    'project': po.project_id,
                    'project_code': po.project.code if po.project_id else '',
                    'partner_name': po.supplier.name if po.supplier_id else '',
                    'amount': amt,
                    'pending': True,
                    'path': f'/purchases/{po.pk}',
                }
            )

    # 2b. 已审批、待财务核付的员工报销：随时要付，计入第一周的应付流出
    first_bucket = locate_week(today)
    if first_bucket is not None:
        for claim in (
            ExpenseClaim.objects.filter(status=ExpenseClaim.Status.APPROVED)
            .select_related('applicant', 'project')
            .order_by('expense_date', 'pk')
        ):
            first_bucket['payable_outflow'] += claim.amount
            first_bucket['items'].append(
                {
                    'direction': 'out',
                    'kind': 'expense_claim',
                    'kind_label': '待核付报销',
                    'due_date': today.isoformat(),
                    'title': f'{claim.code} {claim.title}',
                    'project': claim.project_id,
                    'project_code': claim.project.code if claim.project_id else '',
                    'partner_name': claim.applicant.display_name or claim.applicant.username,
                    'amount': claim.amount,
                    'pending': False,
                    'path': '/finance?section=expenses',
                }
            )

    # 2c. 在手未背书承兑汇票到期托收预测：银承计入已触发确定回款，商承计入待触发预计回款；已过到期日单列不重复计入未来周
    bill_snap = bills.pool_snapshot(today)
    bills_in_horizon = ZERO
    for row in bill_snap['items']:
        mat = row['maturity_date']
        if mat is None:
            continue
        bucket = locate_week(mat)
        if bucket is None:
            continue
        amt = row['on_hand']
        bills_in_horizon += amt
        is_bank = row['bill_type'] == AcceptanceBill.BillType.BANK
        if is_bank:
            bucket['confirmed_inflow'] += amt
        else:
            bucket['pending_inflow'] += amt
        bucket['items'].append(
            {
                'direction': 'in',
                'kind': 'bill_maturity_bank' if is_bank else 'bill_maturity_commercial',
                'kind_label': '银承到期托收' if is_bank else '商承到期托收',
                'due_date': mat.isoformat(),
                'title': f'票据 {row["bill_no"]}',
                'project': row['project'],
                'project_code': row['project_code'],
                'partner_name': row['acceptor'] or row['counterparty'],
                'amount': amt,
                'pending': not is_bank,
                'path': f'/finance?section=bills&resource=acceptance-bills&focus={row["bill_id"]}',
            }
        )

    # 3. 固定月度工资与公司日常运营费用估算
    payroll_monthly, payroll_source_month, payroll_pay_day, paid_months = _payroll_baseline()
    company_exp_monthly, company_exp_months = _company_expense_baseline(today)

    for year, month in _iter_months(today, horizon_end):
        m_key = f'{year:04d}-{month:02d}'
        if payroll_monthly > ZERO and m_key not in paid_months:
            pay_day = _month_date(year, month, payroll_pay_day)
            bucket = locate_week(pay_day)
            if bucket is not None:
                bucket['payroll_outflow'] += payroll_monthly
                bucket['items'].append(
                    {
                        'direction': 'out',
                        'kind': 'estimated_payroll',
                        'kind_label': '月度工资估算',
                        'due_date': pay_day.isoformat(),
                        'title': f'{m_key} 预计工资与社保公积金支出（参考 {payroll_source_month}）',
                        'project': None,
                        'project_code': '',
                        'partner_name': '全体员工',
                        'amount': payroll_monthly,
                        'pending': True,
                        'path': '/hr?section=payroll',
                    }
                )
        if company_exp_monthly > ZERO:
            exp_day = _month_date(year, month, DEFAULT_COMPANY_EXPENSE_DAY)
            bucket = locate_week(exp_day)
            if bucket is not None:
                bucket['company_expense_outflow'] += company_exp_monthly
                bucket['items'].append(
                    {
                        'direction': 'out',
                        'kind': 'estimated_company_expense',
                        'kind_label': '公司固定费用估算',
                        'due_date': exp_day.isoformat(),
                        'title': f'{m_key} 预计公司房租水电/日常运营费用（近 {company_exp_months} 月均值）',
                        'project': None,
                        'project_code': '',
                        'partner_name': '公司日常运营',
                        'amount': company_exp_monthly,
                        'pending': True,
                        'path': '/finance?section=expenses',
                    }
                )

    # 4. 序列化周桶、累计现金流与总汇总
    cum_net = ZERO
    cum_conservative = ZERO
    total_confirmed_in = ZERO
    total_pending_in = ZERO
    total_payable_out = ZERO
    total_committed_out = ZERO
    total_payroll_out = ZERO
    total_company_out = ZERO
    min_cum_net = None
    min_cum_week = None

    serialized_weeks = []
    for w in weeks:
        w_in = w['confirmed_inflow'] + w['pending_inflow']
        w_out = w['payable_outflow'] + w['committed_po_outflow'] + w['payroll_outflow'] + w['company_expense_outflow']
        w_net = w_in - w_out
        w_cons_net = w['confirmed_inflow'] - w_out
        cum_net += w_net
        cum_conservative += w_cons_net

        total_confirmed_in += w['confirmed_inflow']
        total_pending_in += w['pending_inflow']
        total_payable_out += w['payable_outflow']
        total_committed_out += w['committed_po_outflow']
        total_payroll_out += w['payroll_outflow']
        total_company_out += w['company_expense_outflow']

        if min_cum_net is None or cum_net < min_cum_net:
            min_cum_net = cum_net
            min_cum_week = w['label']

        w_items = sorted(w['items'], key=lambda row: (-row['amount'], row['due_date']))[:30]
        serialized_weeks.append(
            {
                'index': w['index'],
                'label': w['label'],
                'start_date': w['start_date'].isoformat(),
                'end_date': w['end_date'].isoformat(),
                'confirmed_inflow': _money(w['confirmed_inflow']),
                'pending_inflow': _money(w['pending_inflow']),
                'total_inflow': _money(w_in),
                'payable_outflow': _money(w['payable_outflow']),
                'committed_po_outflow': _money(w['committed_po_outflow']),
                'payroll_outflow': _money(w['payroll_outflow']),
                'company_expense_outflow': _money(w['company_expense_outflow']),
                'total_outflow': _money(w_out),
                'net_cashflow': _money(w_net),
                'conservative_net': _money(w_cons_net),
                'cumulative_net': _money(cum_net),
                'cumulative_conservative': _money(cum_conservative),
                'items': [{**row, 'amount': _money(row['amount'])} for row in w_items],
            }
        )

    overdue_items.sort(key=lambda row: (-row['amount'], row['due_date']))
    total_inflow = total_confirmed_in + total_pending_in
    total_outflow = total_payable_out + total_committed_out + total_payroll_out + total_company_out

    from .bank_accounts import projected_balances

    balances, missing_accounts = projected_balances()
    opening_cash = {
        # 期初可用资金建议值：各启用账户「期初余额 + 之后流水」之和；前端带入输入框，财务仍可改。
        'amount': _money(sum((row['balance'] for row in balances), ZERO)) if balances else None,
        'as_of': max(row['as_of'] for row in balances).isoformat() if balances else '',
        'accounts': [
            {
                'label': row['label'],
                'balance': _money(row['balance']),
                'opening_balance': _money(row['opening_balance']),
                'opening_date': row['opening_date'].isoformat(),
                'as_of': row['as_of'].isoformat(),
            }
            for row in balances
        ],
        'missing': missing_accounts,
    }

    return {
        'generated_at': timezone.localtime().isoformat(),
        'as_of': today.isoformat(),
        'opening_cash': opening_cash,
        'on_hand_bills': {
            'total': _money(bill_snap['on_hand_total']),
            'bank': _money(bill_snap['on_hand_bank']),
            'commercial': _money(bill_snap['on_hand_commercial']),
            'count': bill_snap['on_hand_count'],
            'expiring_30d': _money(bill_snap['expiring_30d']),
            'matured': _money(bill_snap['matured_on_hand']),
            'in_horizon': _money(bills_in_horizon),
        },
        'horizon_days': horizon,
        'summary': {
            'confirmed_inflow': _money(total_confirmed_in),
            'pending_inflow': _money(total_pending_in),
            'total_inflow': _money(total_inflow),
            'payable_outflow': _money(total_payable_out),
            'committed_po_outflow': _money(total_committed_out),
            'payroll_outflow': _money(total_payroll_out),
            'company_expense_outflow': _money(total_company_out),
            'total_outflow': _money(total_outflow),
            'net_cashflow': _money(total_inflow - total_outflow),
            'conservative_net': _money(total_confirmed_in - total_outflow),
            'min_cumulative_net': _money(min_cum_net if min_cum_net is not None else ZERO),
            'min_cumulative_week': min_cum_week or '',
        },
        'overdue': {
            'receivable': _money(overdue_receivable),
            'payable': _money(overdue_payable),
            'refund_in': _money(overdue_refund_in),
            'refund_out': _money(overdue_refund_out),
            'items': [{**row, 'amount': _money(row['amount'])} for row in overdue_items[:15]],
        },
        'assumptions': {
            'payroll_monthly': _money(payroll_monthly),
            'payroll_source_month': payroll_source_month,
            'payroll_pay_day': payroll_pay_day,
            'company_expense_monthly': _money(company_exp_monthly),
            'company_expense_months': company_exp_months,
        },
        'weeks': serialized_weeks,
    }
