"""经营关注视图：30/60/90 天资金缺口预测（含发薪日估算与银行余额提示）、账龄段汇总与逾期排行、采购逾期与呆滞库存金额。"""

from datetime import timedelta
from decimal import Decimal

from django.core.paginator import Paginator
from django.db.models import F, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from ..models import BankRecord, Entry, HRCompensationProfile, HRPayrollItem, HRPayrollPeriod, PurchaseLine, Stock
from . import tabular
from .common import ZERO, rounded
from .payment_terms import due_entries, schedule, with_balances

CASH_WINDOWS = {'cash30': 30, 'cash60': 60, 'cash90': 90}


def _monthly_payroll_estimate():
    """估算每月刚性薪资现金流出（含实发工资、代扣税险及企业社保公积金）：优先取最近一期已发工资全口径总额，否则取在职薪资方案基准估算。"""
    latest = HRPayrollPeriod.objects.filter(status=HRPayrollPeriod.Status.PAID).order_by('-month').first()
    if latest:
        total = HRPayrollItem.objects.filter(period=latest).aggregate(total=Sum('employer_cost'))['total'] or ZERO
        if total > ZERO:
            return total, f'按最近已发工资全口径（{latest.month}）估算'
    profiles = HRCompensationProfile.objects.filter(employee__is_active=True).aggregate(
        base=Sum('base_salary'),
        pos=Sum('position_allowance'),
        fixed=Sum('fixed_allowance'),
        perf=Sum('performance_base'),
        ss_co=Sum('social_security_company'),
        hf_co=Sum('housing_fund_company'),
    )
    est = sum((profiles[k] or ZERO for k in ('base', 'pos', 'fixed', 'perf', 'ss_co', 'hf_co')), ZERO)
    return est, '按当前在职薪资档案全口径估算'


def _latest_bank_balance_hint():
    """从已导入含余额证据的最新银行流水汇总各账户期末余额参考（仅提示，不替代网银实时余额）。"""
    latest_by_acct = {}
    for acct, b_date, pk, source in (
        BankRecord.objects.filter(void_reason='', source__has_key='balance')
        .order_by('account', '-date', '-id')
        .values_list('account', 'date', 'id', 'source')
    ):
        if acct in latest_by_acct:
            continue
        raw = (source or {}).get('balance')
        try:
            latest_by_acct[acct] = (str(b_date), Decimal(str(raw)))
        except Exception:
            continue
    total = sum((val for _, val in latest_by_acct.values()), ZERO)
    return {
        'account_count': len(latest_by_acct),
        'total_balance': str(rounded(total)),
        'accounts': [{'account': k, 'as_of': d, 'balance': str(rounded(v))} for k, (d, v) in latest_by_acct.items()],
    }


def projection(params, *, export=False):
    view = params.get('view', 'cash30')
    today = timezone.localdate()
    rows = []
    extra_summary = {}

    if view in CASH_WINDOWS or view == 'aging':
        window_days = CASH_WINDOWS.get(view, 30)
        entries = with_balances(
            Entry.objects.select_related('project', 'project__customer', 'purchase__supplier')
        ).annotate(remaining=F('amount') - F('credit_amount') - F('net_paid'))
        if view == 'aging':
            entries = due_entries(entries, today - timedelta(days=1))
        else:
            entries = due_entries(entries, today + timedelta(days=window_days), include_awaiting=True).filter(
                Q(due_date__gte=today) | (Q(purchase__isnull=False) & ~Q(purchase__payment_term='manual'))
            )

        inflow = outflow = ZERO
        rec_bands = {'1–30天': ZERO, '31–60天': ZERO, '61–90天': ZERO, '90天以上': ZERO}
        pay_bands = {'1–30天': ZERO, '31–60天': ZERO, '61–90天': ZERO, '90天以上': ZERO}
        overdue_customers = {}
        overdue_suppliers = {}

        for entry in entries:
            partner_name = (
                entry.purchase.supplier.name
                if entry.purchase_id and entry.purchase.supplier_id
                else entry.project.customer.name
                if entry.project_id and entry.project.customer_id
                else ''
            )
            for part in schedule(entry):
                due = part['due_date']
                pending = part.get('pending', False)
                if (view in CASH_WINDOWS and today <= due <= today + timedelta(days=window_days)) or (
                    view == 'aging' and due < today and not pending
                ):
                    days = (today - due).days
                    band = (
                        '1–30天' if days <= 30 else '31–60天' if days <= 60 else '61–90天' if days <= 90 else '90天以上'
                    )
                    amt = part['amount']
                    if view in CASH_WINDOWS:
                        if entry.kind == 'receivable':
                            inflow += amt
                        else:
                            outflow += amt
                    else:
                        if entry.kind == 'receivable':
                            rec_bands[band] += amt
                            if partner_name:
                                overdue_customers[partner_name] = overdue_customers.get(partner_name, ZERO) + amt
                        else:
                            pay_bands[band] += amt
                            if partner_name:
                                overdue_suppliers[partner_name] = overdue_suppliers.get(partner_name, ZERO) + amt
                    rows.append(
                        {
                            'id': entry.pk,
                            'kind': entry.kind,
                            'partner': partner_name,
                            'source': entry.title,
                            'project': entry.project.name,
                            'date': str(due),
                            'amount': str(amt),
                            'status': (
                                f'预计待收 · 待{entry.get_trigger_display()}'
                                if pending
                                else ('待收' if entry.kind == 'receivable' else '待付')
                                + (f' · 逾期 {days} 天' if days > 0 else '')
                            ),
                            'age_band': band,
                        }
                    )
        if view in CASH_WINDOWS:
            monthly_est, est_note = _monthly_payroll_estimate()
            months_count = window_days // 30
            payroll_est = rounded(monthly_est * months_count)
            net_gap = rounded(inflow - outflow - payroll_est)
            extra_summary = {
                'window_days': window_days,
                'inflow': str(rounded(inflow)),
                'outflow': str(rounded(outflow)),
                'payroll_outflow': str(payroll_est),
                'payroll_note': f'{est_note} × {months_count} 个月',
                'net_gap': str(net_gap),
                'bank_balance_hint': _latest_bank_balance_hint(),
            }
            definition = (
                f'未来 {window_days} 天内按原应收应付剩余到期批次汇总流入与流出，并叠加刚性月度发薪估算（{est_note}）；'
                '采购未收货部分不计入到期，不含负余额退款；待起算收款节点按预计日期列入回款预测、不计逾期。'
            )
        else:
            extra_summary = {
                'receivable_total': str(rounded(sum(rec_bands.values(), ZERO))),
                'payable_total': str(rounded(sum(pay_bands.values(), ZERO))),
                'receivable_bands': {k: str(rounded(v)) for k, v in rec_bands.items()},
                'payable_bands': {k: str(rounded(v)) for k, v in pay_bands.items()},
                'top_overdue_customers': [
                    {'name': name, 'amount': str(rounded(amt))}
                    for name, amt in sorted(overdue_customers.items(), key=lambda x: -x[1])[:5]
                ],
                'top_overdue_suppliers': [
                    {'name': name, 'amount': str(rounded(amt))}
                    for name, amt in sorted(overdue_suppliers.items(), key=lambda x: -x[1])[:5]
                ],
            }
            definition = (
                '按原应收应付的逾期剩余到期批次分账龄段汇总，拆列应收与应付及逾期前五往来单位，净付款先抵最早到期。'
            )
    elif view == 'late_purchase':
        for line in (
            PurchaseLine.objects.filter(
                purchase__status__in=['approved', 'partial'],
                quantity__gt=F('received_quantity') + F('cancelled_quantity') + F('pending_quantity'),
            )
            .alias(due=Coalesce('due_date', 'purchase__due_date'))
            .filter(due__lt=today)
            .select_related('purchase__project', 'purchase__supplier', 'item')
        ):
            due = line.due_date or line.purchase.due_date
            if due < today:
                rows.append(
                    {
                        'id': line.pk,
                        'partner': line.purchase.supplier.name,
                        'source': f'{line.purchase.code} · {line.item.code} · {line.item.name}',
                        'project': line.purchase.project.name,
                        'date': str(due),
                        'amount': str(line.quantity - line.received_quantity - line.cancelled_quantity),
                        'status': f'未收数量 · 逾期 {(today - due).days} 天',
                    }
                )
        definition = '批准且未完成的采购明细，按最近维护的逐行承诺交期判断；数量包含待检隔离后尚未合格入库部分。'
    elif view == 'stale_stock':
        stale_value_total = ZERO
        for stock in (
            Stock.objects.filter(quantity__gt=0)
            .annotate(last_move=Max('moves__created_at'))
            .alias(last_day=TruncDate(Coalesce('last_move', 'created_at')))
            .filter(last_day__lte=today - timedelta(days=90))
            .select_related('item')
        ):
            last = timezone.localdate(stock.last_move or stock.created_at)
            if (today - last).days >= 90:
                stale_value_total += stock.value
                rows.append(
                    {
                        'id': stock.pk,
                        'source': f'{stock.item.code} · {stock.item.name} · {stock.location}',
                        'project': '共享库存',
                        'date': str(last),
                        'amount': str(stock.quantity),
                        'value': str(rounded(stock.value)),
                        'status': f'{stock.item.unit} · 占用 ¥{rounded(stock.value)} · {(today - last).days} 天无移动',
                    }
                )
        extra_summary = {'stale_count': len(rows), 'stale_value': str(rounded(stale_value_total))}
        definition = '有库存且90天无库存移动的库位余额及占用资金；这是呆滞候选，不等于不可用、减值或某项目专属库存。'
    else:
        raise ValidationError({'view': '未知报表视图。'})

    rows.sort(key=lambda r: (r['date'], r['id']))

    if export:
        tabular.check_export_size(len(rows))
        file_format = str(params.get('file_format') or 'xlsx')
        if view == 'aging':
            headers = ['方向', '往来单位', '来源单据', '项目', '到期日', '金额(元)', '状态', '账龄段']
            body = [
                [
                    '应收' if r.get('kind') == 'receivable' else '应付',
                    r.get('partner', ''),
                    r['source'],
                    r['project'],
                    r['date'],
                    r['amount'],
                    r['status'],
                    r.get('age_band', ''),
                ]
                for r in rows
            ]
            return tabular.document('report-aging', headers, body, file_format, numeric={5})
        if view == 'stale_stock':
            headers = ['物料与库位', '最后移动日', '库存数量', '库存金额(元)', '状态说明']
            body = [[r['source'], r['date'], r['amount'], r.get('value', '0.00'), r['status']] for r in rows]
            return tabular.document('report-stale-stock', headers, body, file_format, numeric={2, 3})
        headers = ['往来单位', '来源单据/物料', '项目', '日期', '金额/数量', '状态']
        body = [[r.get('partner', ''), r['source'], r['project'], r['date'], r['amount'], r['status']] for r in rows]
        return tabular.document(f'report-{view}', headers, body, file_format, numeric={4})

    try:
        page, size = int(params.get('page', 1)), int(params.get('page_size', 10))
        if page < 1 or not 1 <= size <= 200:
            raise ValueError
    except (TypeError, ValueError):
        raise ValidationError('页码及每页数量无效。')
    selected = Paginator(rows, size).get_page(page)
    return {
        'results': list(selected),
        'count': len(rows),
        'page': selected.number,
        'summary': extra_summary,
        'definition': definition,
    }
