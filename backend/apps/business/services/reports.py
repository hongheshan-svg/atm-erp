"""Read-only operating report & executive cockpit; all metrics reuse source projections."""

from datetime import timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework import serializers

from ..models import (
    AcceptanceBill,
    BankRecord,
    CompanyExpense,
    Entry,
    HRPayrollItem,
    HRPayrollPeriod,
    Payment,
    Project,
    PurchaseOrder,
    SalesOrder,
    Stock,
    TimeEntry,
)
from . import budgets, finance
from .common import ZERO, rounded
from .payment_terms import with_balances

HUNDRED = Decimal('100')


class ReportFilters(serializers.Serializer):
    search = serializers.CharField(required=False, default='', allow_blank=True, max_length=150)
    status = serializers.ChoiceField(choices=['', *Project.Status.values], required=False, default='')
    risk = serializers.ChoiceField(choices=['', 'over_budget', 'overdue', 'unbudgeted'], required=False, default='')
    page = serializers.IntegerField(min_value=1, max_value=1000000, required=False, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=200, required=False, default=20)


def _margin_pct(contract, cost_val):
    if contract <= ZERO:
        return None
    return str(rounded((contract - cost_val) * HUNDRED / contract))


def data_health(today):
    """全公司只读检查，不返回银行账号、人员或单据内容。"""
    from .bank_accounts import coverage
    from .banking import with_remaining
    from .payment_terms import AWAITING_TRIGGER

    balances, missing, stale, unknown, complete = coverage(today)
    bank = BankRecord.objects.filter(void_reason='', date__lte=today)
    last = bank.aggregate(last=Max('date'))['last']
    issues = []

    def add(key, label, count, action, amount=None):
        if count:
            issues.append(
                {
                    'key': key,
                    'label': label,
                    'count': count,
                    'action': action,
                    'amount': None if amount is None else str(rounded(amount)),
                }
            )

    add('opening', '账户未填有效期初', len(missing), 'bank')
    add('accounts', '未设置启用的银行账户', int(not balances and not missing), 'bank')
    add('unlisted', '流水账户未启用或未建档', unknown, 'bank')
    conflicts = [record for row in balances for record in row.get('conflicts', ())]
    add(
        'bank_conflict',
        '手工银行流水与对账单余额冲突',
        len(conflicts),
        'bank',
        sum((abs(record.amount) for record in conflicts), ZERO),
    )
    drift_rows = [row for row in balances if row.get('drift') and not row.get('conflicts')]
    add(
        'bank_drift',
        '账户期初推算与银行对账单余额不一致',
        len(drift_rows),
        'bank',
        sum((abs(row['drift']) for row in drift_rows), ZERO),
    )
    add('coverage', '账户余额依据早于昨天', stale, 'bank')
    if not last or last < today.replace(day=1):
        add('currency', '本月尚无有效银行流水', 1, 'bank')
    for incoming, label in [(True, '收入'), (False, '支出')]:
        subset = bank.filter(amount__gt=0) if incoming else bank.filter(amount__lt=0)
        pending = with_remaining(subset).filter(net_remaining__gt=0).aggregate(n=Count('pk'), s=Sum('net_remaining'))
        add('in' if incoming else 'out', '银行' + label + '待认领', pending['n'], 'bank', pending['s'])
    open_items = with_balances(Entry.objects.filter(cancelled=False).exclude(project__status='cancelled'))
    overdue = open_items.filter(kind='receivable', due_date__lt=today).filter(AWAITING_TRIGGER)
    add('pending', '预计日已过、未触发回款', overdue.count(), 'entries')
    unpaid = open_items.filter(kind='payable', purchase__status__in=['received', 'partial'], net_paid=0)
    add('history', '已收货或部分收货、尚无净付款', unpaid.count(), 'history')
    po = PurchaseOrder.objects.filter(status__in=['approved', 'partial']).exclude(project__status='cancelled')
    add('late', '超过计划交期仍未收齐', po.filter(due_date__lt=today).count(), 'purchases')
    add(
        'missing_entry',
        '在途采购缺有效应付，预测待核',
        po.filter(Q(entry__isnull=True) | Q(entry__cancelled=True) | Q(entry__is_deleted=True)).count(),
        'entries',
    )
    first = today.replace(day=1)
    start = first - relativedelta(months=3)
    if not HRPayrollPeriod.objects.filter(
        status='paid', month__gte=start.strftime('%Y-%m'), month__lte=today.strftime('%Y-%m')
    ).exists():
        add('payroll', '近期缺少已发工资记录', 1, 'payroll')
    months = (
        CompanyExpense.objects.filter(cancelled=False, date__gte=start, date__lt=first).dates('date', 'month').count()
    )
    add('expenses', '近三个完整月缺公司费用的月份', 3 - months, 'expenses')
    # 只提示已有项目消耗迹象却没有登记人工的项目，避免把所有在执行项目当成异常。
    from ..models import StockMove
    from . import bills

    issued = StockMove.objects.filter(kind='issue', project_id__isnull=False).values('project_id')
    labor = TimeEntry.objects.filter(task__project_id__isnull=False, reversal_of=None, reversal=None)
    missing_rate = labor.filter(hourly_cost=0).aggregate(n=Count('task__project_id', distinct=True), hours=Sum('hours'))
    if missing_rate['n']:
        add('labor_rate', f'已登记 {missing_rate["hours"]:.2f} 小时但人工费率为零的项目', missing_rate['n'], 'projects')
    expired = (
        bills.with_remaining(AcceptanceBill.objects.filter(void_reason='', maturity_date__lt=today))
        .filter(net_remaining__gt=0)
        .aggregate(n=Count('pk'), amount=Sum('net_remaining'))
    )
    add('expired_bills', '已到期仍有未核销额的承兑（收票与付票合计）', expired['n'], 'bills', expired['amount'])
    labor = labor.values('task__project_id')
    costs = Project.objects.filter(
        pk__in=issued,
        is_stock_pool=False,
        status__in=['active', 'delivering', 'warranty'],
        sale__status='signed',
        sale__is_deleted=False,
    ).exclude(pk__in=labor)
    add('cost', '已领料但未登记工时的签约项目', costs.count(), 'projects')
    return {
        'issues': issues,
        'as_of': str(today),
        'last_bank_date': str(last or ''),
        'accounts': len(balances) + len(missing),
        'complete': complete,
        'balance': str(rounded(sum((r['balance'] for r in balances), ZERO))) if complete else None,
    }


def company_overview(today=None):
    """老板经营驾驶舱：全公司级只读汇总（在手订单积压、商机报价、库存与呆滞资金、全口径人工成本、公司费用与近 6 个月现金收支趋势）。"""
    today = today or timezone.localdate()
    backlog_qs = Project.objects.filter(
        status__in=['active', 'delivering'], is_stock_pool=False, project_type__in=Project.DELIVERY_TYPES
    ).select_related('sale')
    backlog_amount = ZERO
    backlog_count = 0
    for prj in backlog_qs:
        backlog_count += 1
        sale = getattr(prj, 'sale', None)
        if sale and not sale.is_deleted and sale.status == 'signed':
            backlog_amount += sale.contract_amount

    quoted_qs = SalesOrder.objects.filter(status='quoted')
    quoted_count = quoted_qs.count()
    quoted_amount = quoted_qs.aggregate(total=Sum('quote_amount'))['total'] or ZERO

    stock_total_value = Stock.objects.filter(quantity__gt=0).aggregate(total=Sum('value'))['total'] or ZERO
    stale_cutoff = today - timedelta(days=90)
    stale_stock_value = (
        Stock.objects.filter(quantity__gt=0)
        .annotate(last_move=Max(Coalesce('moves__received_date', TruncDate('moves__created_at'))))
        .alias(last_day=Coalesce('last_move', TruncDate('created_at')))
        .filter(last_day__lte=stale_cutoff)
        .aggregate(total=Sum('value'))['total']
        or ZERO
    )

    latest_paid = HRPayrollPeriod.objects.filter(status=HRPayrollPeriod.Status.PAID).order_by('-month').first()
    latest_payroll = None
    if latest_paid:
        agg = HRPayrollItem.objects.filter(period=latest_paid).aggregate(
            gross=Sum('gross_pay'),
            net=Sum('net_pay'),
            employer=Sum('employer_cost'),
        )
        latest_payroll = {
            'month': latest_paid.month,
            'pay_date': str(latest_paid.pay_date) if latest_paid.pay_date else '',
            'employee_count': HRPayrollItem.objects.filter(period=latest_paid).count(),
            'gross_total': str(rounded(agg['gross'] or ZERO)),
            'net_total': str(rounded(agg['net'] or ZERO)),
            'employer_cost_total': str(rounded(agg['employer'] or ZERO)),
        }

    year_prefix = f'{today.year}-'
    ytd_payroll_employer = (
        HRPayrollItem.objects.filter(
            period__status=HRPayrollPeriod.Status.PAID, period__month__startswith=year_prefix
        ).aggregate(total=Sum('employer_cost'))['total']
        or ZERO
    )
    ytd_company_expense = (
        CompanyExpense.objects.filter(cancelled=False, date__year=today.year).aggregate(total=Sum('amount'))['total']
        or ZERO
    )
    # 「税费社保」类公司费用常是社保、公积金扣款，与工资全口径里的企业社保公积金重叠；合计人工与费用时另列不相加。
    ytd_tax_social = (
        CompanyExpense.objects.filter(
            cancelled=False, date__year=today.year, category=CompanyExpense.Category.TAX_SOCIAL
        ).aggregate(total=Sum('amount'))['total']
        or ZERO
    )

    # 近 6 个月趋势：新签合同、客户回款、采购/费用付款、已发工资实发/全口径、公司运营费用
    months = []
    first_of_this_month = today.replace(day=1)
    for offset in range(5, -1, -1):
        m_start = first_of_this_month - relativedelta(months=offset)
        months.append((m_start.strftime('%Y-%m'), m_start, (m_start + relativedelta(months=1)) - timedelta(days=1)))
    range_start = months[0][1]

    signed_by_m, cancelled_by_m = {}, {}
    for s_date, amt, status in SalesOrder.objects.filter(
        status='signed', contract_date__range=(range_start, today)
    ).values_list('contract_date', 'contract_amount', 'project__status'):
        if s_date:
            key = s_date.strftime('%Y-%m')
            signed_by_m[key] = signed_by_m.get(key, ZERO) + amt
            if status == 'cancelled':
                cancelled_by_m[key] = cancelled_by_m.get(key, ZERO) + amt

    receipts_by_m = {}
    payments_by_m = {}
    for p_date, kind, amt in (
        Payment.objects.filter(date__gte=range_start, date__lte=today)
        .exclude(method__in=['bank_acceptance', 'commercial_acceptance'])
        .values_list('date', 'entry__kind', 'amount')
    ):
        key = p_date.strftime('%Y-%m')
        if kind == 'receivable':
            receipts_by_m[key] = receipts_by_m.get(key, ZERO) + amt
        else:
            payments_by_m[key] = payments_by_m.get(key, ZERO) + amt

    payroll_net_by_m = {}
    payroll_emp_by_m = {}
    # 与收付款同一现金口径：工资按实际发放日所在月份计入（缺发放日的历史工资表按所属月份）。
    month_keys = {m[0] for m in months}
    for row in (
        HRPayrollItem.objects.filter(period__status=HRPayrollPeriod.Status.PAID)
        .filter(Q(period__pay_date__gte=range_start) | Q(period__pay_date__isnull=True, period__month__in=month_keys))
        .values('period__month', 'period__pay_date')
        .annotate(net=Sum('net_pay'), employer=Sum('employer_cost'))
    ):
        key = row['period__pay_date'].strftime('%Y-%m') if row['period__pay_date'] else row['period__month']
        payroll_net_by_m[key] = payroll_net_by_m.get(key, ZERO) + (row['net'] or ZERO)
        payroll_emp_by_m[key] = payroll_emp_by_m.get(key, ZERO) + (row['employer'] or ZERO)

    comp_exp_by_m = {}
    for e_date, amt in CompanyExpense.objects.filter(
        cancelled=False, date__gte=range_start, date__lte=today
    ).values_list('date', 'amount'):
        key = e_date.strftime('%Y-%m')
        comp_exp_by_m[key] = comp_exp_by_m.get(key, ZERO) + amt

    from .banking import with_remaining

    bank_in_by_m = {}
    bank_out_by_m = {}
    bank_unmatched_by_m = {}
    for bank_row in with_remaining(BankRecord.objects.filter(void_reason='', date__gte=range_start, date__lte=today)):
        key = bank_row.date.strftime('%Y-%m')
        if bank_row.amount > ZERO:
            bank_in_by_m[key] = bank_in_by_m.get(key, ZERO) + bank_row.amount
        else:
            bank_out_by_m[key] = bank_out_by_m.get(key, ZERO) + (-bank_row.amount)
        if bank_row.net_remaining > ZERO:
            bank_unmatched_by_m[key] = bank_unmatched_by_m.get(key, ZERO) + bank_row.net_remaining

    trend = []
    for m_key, _, _ in months:
        inflow = receipts_by_m.get(m_key, ZERO)
        out_biz = payments_by_m.get(m_key, ZERO)
        out_pay = payroll_net_by_m.get(m_key, ZERO)
        out_comp = comp_exp_by_m.get(m_key, ZERO)
        bank_in = bank_in_by_m.get(m_key, ZERO)
        bank_out = bank_out_by_m.get(m_key, ZERO)
        trend.append(
            {
                'month': m_key,
                'signed': str(rounded(signed_by_m.get(m_key, ZERO))),
                'cancelled_signed': str(rounded(cancelled_by_m.get(m_key, ZERO))),
                'effective_signed': str(rounded(signed_by_m.get(m_key, ZERO) - cancelled_by_m.get(m_key, ZERO))),
                'receipts': str(rounded(inflow)),
                'payments': str(rounded(out_biz)),
                'payroll_net': str(rounded(out_pay)),
                'payroll_employer': str(rounded(payroll_emp_by_m.get(m_key, ZERO))),
                'company_expenses': str(rounded(out_comp)),
                'net_cashflow': str(rounded(inflow - out_biz - out_pay - out_comp)),
                'bank_inflow': str(rounded(bank_in)),
                'bank_outflow': str(rounded(bank_out)),
                'bank_net': str(rounded(bank_in - bank_out)),
                'bank_unmatched': str(rounded(bank_unmatched_by_m.get(m_key, ZERO))),
            }
        )

    return {
        'health': data_health(today),
        'backlog_count': backlog_count,
        'backlog_amount': str(rounded(backlog_amount)),
        'quoted_pipeline_count': quoted_count,
        'quoted_pipeline_amount': str(rounded(quoted_amount)),
        'stock_total_value': str(rounded(stock_total_value)),
        'stale_stock_value': str(rounded(stale_stock_value)),
        'latest_payroll': latest_payroll,
        'ytd_payroll_employer_cost': str(rounded(ytd_payroll_employer)),
        'ytd_company_expense': str(rounded(ytd_company_expense)),
        'ytd_company_tax_social': str(rounded(ytd_tax_social)),
        'monthly_trend': trend,
    }


def charts(rows, top=10):
    """图表用汇总：按全部筛选项目（不受分页影响）统计风险灯、项目状态，并取合同额最高的项目对比成本。"""
    risk_counts = dict.fromkeys(['red', 'yellow', 'green'], 0)
    status_counts = {}
    for row in rows:
        risk_counts[row['risk_level']] += 1
        status_counts[row['status']] = status_counts.get(row['status'], 0) + 1
    ranked = sorted(
        (row for row in rows if Decimal(row['contract_amount']) > ZERO),
        key=lambda row: (-Decimal(row['contract_amount']), -row['id']),
    )
    return {
        'risk_counts': risk_counts,
        'status_counts': status_counts,
        'top_projects': [
            {
                key: row[key]
                for key in ['id', 'code', 'name', 'contract_amount', 'actual_cost', 'gross_margin_pct', 'risk_level']
            }
            for row in ranked[:top]
        ],
    }


def summary(params, *, export=False):
    filters = ReportFilters(data=params)
    filters.is_valid(raise_exception=True)
    values = filters.validated_data
    projects = Project.objects.filter(is_stock_pool=False).select_related('manager', 'sale').order_by('-pk')
    if values['search']:
        projects = projects.filter(Q(code__icontains=values['search']) | Q(name__icontains=values['search']))
    if values['status']:
        projects = projects.filter(status=values['status'])
    projects = list(projects)
    ids = [project.pk for project in projects]
    work = {}
    actuals = finance.costs(ids, work=work)
    commitments, purchases = budgets.commitments(ids), budgets.purchase_totals(ids)
    balances = {pk: dict.fromkeys(finance.BALANCE_KEYS, ZERO) for pk in ids}
    today = timezone.localdate()
    for entry in with_balances(Entry.objects.filter(project_id__in=ids)):
        for key, value in finance.split_balance(entry, today).items():
            balances[entry.project_id][key] += value
    rows = []
    for project in projects:
        budget = budgets.analysis(
            project, actuals=actuals[project.pk], committed=commitments[project.pk], purchase_net=purchases[project.pk]
        )
        sale = getattr(project, 'sale', None)
        if sale and sale.is_deleted:
            sale = None
        # 取消项目时销售单仍保留「已签约」事实（重新打开要恢复原合同），合同额按项目状态排除。
        contract = sale.contract_amount if sale and sale.status == 'signed' and project.status != 'cancelled' else ZERO
        overdue = bool(project.due_date and project.due_date < today and project.status in ['active', 'delivering'])
        flags = {'over_budget': budget['over_budget'], 'overdue': overdue, 'unbudgeted': not budget['configured']}
        if values['risk'] and not flags[values['risk']]:
            continue
        actual_val = Decimal(budget['actual_total'])
        occupied_val = Decimal(budget['occupied_total'])
        forecast_val = Decimal(budget['forecast_total']) if budget['forecast_total'] is not None else occupied_val
        gross_profit = contract - actual_val if contract > ZERO else ZERO
        gross_margin = _margin_pct(contract, actual_val)
        projected_margin = _margin_pct(contract, forecast_val)
        service_val = Decimal(actuals[project.pk].get('service_total', '0.00'))
        delivery_val = Decimal(actuals[project.pk].get('delivery_total', budget['actual_total']))
        budget_total_dec = Decimal(budget['budget_total']) if budget['budget_total'] is not None else None
        hours = work.get(project.pk, {})
        unpriced = hours.get('missing') or ZERO
        labor_gap = bool(unpriced or (not hours and Decimal(actuals[project.pk]['materials']) > 0))
        if (
            flags['over_budget']
            or flags['overdue']
            or (projected_margin is not None and Decimal(projected_margin) < Decimal('10'))
        ):
            risk_level = 'red'
        elif (
            labor_gap
            or flags['unbudgeted']
            or (budget_total_dec and budget_total_dec > ZERO and occupied_val / budget_total_dec >= Decimal('0.85'))
        ):
            risk_level = 'yellow'
        else:
            risk_level = 'green'
        rows.append(
            {
                'id': project.pk,
                'code': project.code,
                'name': project.name,
                'manager': project.manager.display_name or project.manager.username,
                'status': project.status,
                'due_date': project.due_date,
                'project_type': project.project_type,
                'contract_number': sale.contract_number if sale else None,
                'contract_amount': str(rounded(contract)),
                'actual_cost': budget['actual_total'],
                'delivery_cost': str(rounded(delivery_val)),
                'service_cost': str(rounded(service_val)),
                'committed_cost': budget['committed_total'],
                'budget': budget['budget_total'],
                'estimated_cost': budget['quote_estimate']['total'] if budget['quote_estimate'] else None,
                'occupied_cost': budget['occupied_total'],
                'forecast_cost': str(rounded(forecast_val)),
                'gross_profit': str(rounded(gross_profit)),
                'gross_margin_pct': gross_margin,
                'projected_margin_pct': projected_margin,
                'risk_level': risk_level,
                'warnings': budget['warnings'],
                'hours': str(hours.get('total_hours') or ZERO),
                'unpriced_hours': str(unpriced),
                'labor_incomplete': labor_gap,
                **flags,
                **{key: str(rounded(value)) for key, value in balances[project.pk].items()},
            }
        )
    totals = {
        key: str(rounded(sum((Decimal(row[key]) for row in rows), ZERO)))
        for key in [
            'contract_amount',
            'actual_cost',
            'delivery_cost',
            'service_cost',
            'committed_cost',
            'gross_profit',
            *finance.BALANCE_KEYS,
        ]
    }
    total_contract = Decimal(totals['contract_amount'])
    # 项目成本合计保留内部投入，销售毛利率只使用已计入合同额的项目成本；拆出合同项目成本与内部投入，避免“合同额-实际成本≠毛利”的误解。
    total_actual = total_contract - Decimal(totals['gross_profit'])
    internal_actual = Decimal(totals['actual_cost']) - total_actual
    totals.update(
        contract_actual_cost=str(rounded(total_actual)),
        internal_actual_cost=str(rounded(internal_actual)),
        gross_margin_pct=_margin_pct(total_contract, total_actual),
        projects=len(rows),
        active_projects=sum(row['status'] in ['active', 'delivering', 'warranty'] for row in rows),
        over_budget=sum(row['over_budget'] for row in rows),
        overdue=sum(row['overdue'] for row in rows),
        unbudgeted=sum(row['unbudgeted'] for row in rows),
    )
    size = values['page_size']
    start = (values['page'] - 1) * size
    return {
        'generated_at': timezone.now(),
        'filters': values,
        'summary': totals,
        'charts': None if export else charts(rows),
        'count': len(rows),
        'page': values['page'],
        'page_size': size,
        'results': rows if export else rows[start : start + size],
    }
