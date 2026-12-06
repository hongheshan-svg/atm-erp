"""Read-only customer reconciliation projection built from sales, deliveries, receivables and payments."""

import io
from decimal import Decimal

from django.db.models import DecimalField, Prefetch, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment
from rest_framework.exceptions import ValidationError

from apps.core.permissions import (
    GLOBAL_PROJECT_ROLES,
    MONEY_READERS,
    SALES_READERS,
    has_role,
    projects_for,
    require_role,
    sales_for,
)

from ..models import Entry, Invoice, Project, Reconciliation, SalesOrder
from . import finance, reconciliation, tabular
from .common import ZERO, identity

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 20
STATUS_LABELS = {
    'refund': '待退款',
    'settled': '已结清',
    'awaiting': '待起算',
    'overdue': '已逾期',
    'open': '待收款',
}


def _readable_sales(user):
    """与销售列表和项目合同额同一口径：销售经理只看本人签约单，项目经理只看本人销售或负责/参与项目。"""
    require_role(user, SALES_READERS)
    queryset = sales_for(user, SalesOrder.objects.filter(project_id__isnull=False))
    if not has_role(user, GLOBAL_PROJECT_ROLES & MONEY_READERS):
        if has_role(user, MONEY_READERS):
            allowed_projects = projects_for(user, Project.objects.all(), MONEY_READERS)
            queryset = queryset.filter(Q(manager=user) | Q(project__in=allowed_projects))
        else:
            queryset = queryset.filter(manager=user)
    return queryset


def _bool_param(params, key):
    raw = str(params.get(key, '')).strip().lower()
    if not raw:
        return False
    if raw in {'true', '1', 'yes'}:
        return True
    if raw in {'false', '0', 'no'}:
        return False
    raise ValidationError({key: '请传入 true 或 false。'})


def _positive_int(params, key, default, *, maximum=None):
    raw = str(params.get(key, '')).strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) < 1:
        raise ValidationError({key: '请传入正整数。'})
    value = int(raw)
    return min(value, maximum) if maximum else value


def _collect_rows(user, params):
    sales_qs = _readable_sales(user).select_related('customer', 'project')
    customer = str(params.get('customer', '')).strip()
    if customer:
        sales_qs = sales_qs.filter(customer_id=identity(customer, 'customer'))
    project_param = str(params.get('project', '')).strip()
    if project_param:
        sales_qs = sales_qs.filter(project_id=identity(project_param, 'project'))
    search = str(params.get('search', '')).strip()
    only_unsettled = _bool_param(params, 'only_unsettled')
    overdue_only = _bool_param(params, 'overdue')

    entries = (
        Entry.objects.filter(kind='receivable', project__sale__in=sales_qs)
        .select_related('project', 'project__customer', 'project__sale', 'project__sale__customer')
        .prefetch_related(
            'project__deliveries',
            Prefetch(
                'reconciliations',
                queryset=Reconciliation.objects.exclude(status='void').prefetch_related('payments').order_by('-id'),
                to_attr='_active_reconciliations',
            ),
        )
        .annotate(
            net_paid=Coalesce(
                Sum('payments__amount'), Value(ZERO), output_field=DecimalField(max_digits=18, decimal_places=2)
            )
        )
        .order_by('project__sale__customer_id', 'project__sale__id', 'id')
    )
    if search:
        entries = entries.filter(
            Q(title__icontains=search)
            | Q(project__code__icontains=search)
            | Q(project__name__icontains=search)
            | Q(project__sale__code__icontains=search)
            | Q(project__sale__contract_number__icontains=search)
            | Q(project__sale__name__icontains=search)
            | Q(project__sale__customer__name__icontains=search)
        )

    today = timezone.localdate()
    can_view_rec_detail = has_role(user, MONEY_READERS)
    sale_ids = list(sales_qs.values_list('pk', flat=True))
    invoiced_by_sale = {
        row['sale_id']: row['total'] or ZERO
        for row in Invoice.objects.filter(direction=Invoice.Direction.OUTPUT, void_reason='', sale_id__in=sale_ids)
        .values('sale_id')
        .annotate(total=Sum('amount'))
    }
    invoiced_by_entry = {
        row['entry_id']: row['total'] or ZERO
        for row in Invoice.objects.filter(
            direction=Invoice.Direction.OUTPUT, void_reason='', entry__project__sale__in=sale_ids
        )
        .values('entry_id')
        .annotate(total=Sum('amount'))
    }
    rows = []
    seen_sales = {}
    receivable_total = ZERO
    paid_total = ZERO
    balance_total = ZERO
    overdue_total = ZERO
    refund_total = ZERO

    for entry in entries:
        project = entry.project
        sale = project.sale
        paid = finance.paid(entry)
        balance = finance.balance(entry)
        net_amount = entry.amount - entry.credit_amount
        awaiting = entry.awaiting_trigger
        is_overdue = bool(balance > ZERO and not awaiting and entry.due_date and entry.due_date < today)
        if only_unsettled and balance == ZERO:
            continue
        if overdue_only and not is_overdue:
            continue
        if balance < ZERO:
            status_code = 'refund'
        elif balance == ZERO:
            status_code = 'settled'
        elif awaiting:
            status_code = 'awaiting'
        elif is_overdue:
            status_code = 'overdue'
        else:
            status_code = 'open'

        deliveries = list(project.deliveries.all())
        shipped_qty = sum(d.quantity for d in deliveries)
        accepted_qty = sum(d.quantity for d in deliveries if d.accepted_date)
        recs = getattr(entry, '_active_reconciliations', [])
        rec_items = [
            {
                'id': rec.pk,
                'code': rec.code,
                'kind': rec.kind,
                'status': rec.status,
                'approved_amount': f'{rec.approved_amount:.2f}',
                **(
                    {'remaining_amount': f'{rec.approved_amount - reconciliation.used(rec):.2f}'}
                    if can_view_rec_detail
                    else {}
                ),
            }
            for rec in recs
        ]
        latest_rec = rec_items[0] if rec_items else None

        seen_sales.setdefault(sale.pk, (project.status, sale.contract_amount))
        receivable_total += net_amount
        paid_total += paid
        if balance > ZERO:
            balance_total += balance
            if is_overdue:
                overdue_total += balance
        elif balance < ZERO:
            refund_total += -balance

        sale_invoiced = invoiced_by_sale.get(sale.pk, ZERO)
        entry_invoiced = invoiced_by_entry.get(entry.pk, ZERO)
        sale_uninvoiced = max(ZERO, sale.contract_amount - sale_invoiced)
        rows.append(
            {
                'entry': entry.pk,
                'sale': sale.pk,
                'sale_code': sale.code,
                'contract_number': sale.contract_number or '',
                'sale_name': sale.name,
                'customer': sale.customer_id,
                'customer_name': sale.customer.name,
                'project': project.pk,
                'project_code': project.code,
                'project_name': project.name,
                'project_status': project.status,
                'contract_amount': f'{sale.contract_amount:.2f}',
                'equipment_quantity': project.equipment_quantity,
                'shipped_quantity': shipped_qty,
                'accepted_quantity': accepted_qty,
                'title': entry.title,
                'due_date': str(entry.due_date) if entry.due_date else None,
                'planned_date': str(entry.planned_date) if entry.planned_date else None,
                'trigger': entry.trigger,
                'trigger_label': entry.get_trigger_display() if entry.trigger else '',
                'trigger_days': entry.trigger_days,
                'awaiting_trigger': awaiting,
                'overdue': is_overdue,
                'status': status_code,
                'status_label': STATUS_LABELS[status_code],
                'amount': f'{entry.amount:.2f}',
                'credit_amount': f'{entry.credit_amount:.2f}',
                'net_amount': f'{net_amount:.2f}',
                'paid': f'{paid:.2f}',
                'balance': f'{balance:.2f}',
                'invoiced_amount': f'{sale_invoiced:.2f}',
                'uninvoiced_amount': f'{sale_uninvoiced:.2f}',
                'entry_invoiced_amount': f'{entry_invoiced:.2f}',
                'reconciliations': rec_items,
                'latest_reconciliation': latest_rec,
            }
        )

    contract_total = sum(
        (amount for status, amount in seen_sales.values() if status != 'cancelled'),
        Decimal('0.00'),
    )
    invoiced_total = sum(
        (invoiced_by_sale.get(sid, ZERO) for sid, (st, _) in seen_sales.items() if st != 'cancelled'),
        Decimal('0.00'),
    )
    uninvoiced_total = max(ZERO, contract_total - invoiced_total)
    totals = {
        'sale_count': len(seen_sales),
        'row_count': len(rows),
        'contract_amount': f'{contract_total:.2f}',
        'receivable_amount': f'{receivable_total:.2f}',
        'paid_amount': f'{paid_total:.2f}',
        'balance_amount': f'{balance_total:.2f}',
        'overdue_amount': f'{overdue_total:.2f}',
        'refund_amount': f'{refund_total:.2f}',
        'invoiced_amount': f'{invoiced_total:.2f}',
        'uninvoiced_amount': f'{uninvoiced_total:.2f}',
    }
    return rows, totals


def listing(user, params):
    """按销售合同分页：同一合同的全部收款节点总在同一页，count 为合同数，results 仍为节点行。"""
    rows, totals = _collect_rows(user, params)
    page = _positive_int(params, 'page', 1)
    page_size = _positive_int(params, 'page_size', DEFAULT_PAGE_SIZE, maximum=MAX_PAGE_SIZE)
    sale_order = list(dict.fromkeys(row['sale'] for row in rows))
    start = (page - 1) * page_size
    page_sales = set(sale_order[start : start + page_size])
    return {
        'count': len(sale_order),
        'page': page,
        'page_size': page_size,
        'totals': totals,
        'results': [row for row in rows if row['sale'] in page_sales],
    }


def export(user, params, file_format='xlsx'):
    rows, totals = _collect_rows(user, params)
    headers = [
        '客户名称',
        '销售单号',
        '合同编号',
        '项目编号',
        '项目名称',
        '合同金额',
        '交付进度',
        '收款节点',
        '状态',
        '到期日',
        '原应收',
        '抵减/取消',
        '净应收',
        '已回款',
        '待收/待退余额',
        '对账单状态',
        '合同已开票',
        '合同未开票',
    ]
    body = []
    for row in rows:
        due = (
            f'预计 {row["due_date"] or row["planned_date"] or "—"}（待{row["trigger_label"]} + {row["trigger_days"]} 天）'
            if row['awaiting_trigger']
            else (row['due_date'] or '—')
        )
        rec = row['latest_reconciliation']
        rec_text = f'{rec["code"]}（{"已确认" if rec["status"] == "confirmed" else "待确认"}）' if rec else '—'
        body.append(
            [
                row['customer_name'],
                row['sale_code'],
                row['contract_number'],
                row['project_code'],
                row['project_name'],
                row['contract_amount'],
                f'已发 {row["shipped_quantity"]}/{row["equipment_quantity"]} · 已验收 {row["accepted_quantity"]}',
                row['title'],
                row['status_label'],
                due,
                row['amount'],
                row['credit_amount'],
                row['net_amount'],
                row['paid'],
                row['balance'],
                rec_text,
                row['invoiced_amount'],
                row['uninvoiced_amount'],
            ]
        )
    body.append(
        [
            '合计',
            f'共 {totals["sale_count"]} 单',
            '',
            '',
            f'共 {totals["row_count"]} 个节点',
            totals['contract_amount'],
            '',
            '',
            f'其中逾期 {totals["overdue_amount"]}',
            '',
            '',
            '',
            totals['receivable_amount'],
            totals['paid_amount'],
            totals['balance_amount'],
            f'待退客户款 {totals["refund_amount"]}',
            totals['invoiced_amount'],
            totals['uninvoiced_amount'],
        ]
    )
    numeric = {5, 10, 11, 12, 13, 14, 16, 17}
    if file_format != 'xlsx':
        return tabular.document('customer-reconciliation', headers, body, file_format, numeric=numeric)
    return _merged_workbook(headers, body, rows, numeric)


# 合同级列（客户、销售单、合同、项目、合同额、交付进度、合同开票）在同一合同的节点行之间纵向合并。
CONTRACT_COLUMNS = (0, 1, 2, 3, 4, 5, 6, 16, 17)


def _merged_workbook(headers, body, rows, numeric):
    """Excel 按合同合并单元格；CSV 无法合并，仍逐节点完整输出。写入值沿用 tabular 的防公式与数值规则。"""
    tabular.check_export_size(len(body))
    book = Workbook()
    sheet = book.active
    sheet.title = '数据'
    sheet.append(headers)
    for row in body:
        values = [tabular.cell(v) for v in row]
        sheet.append([tabular.spreadsheet_number(v) if i in numeric else v for i, v in enumerate(values)])
    top = Alignment(vertical='top', wrap_text=True)
    start = 0
    while start < len(rows):
        end = start
        while end + 1 < len(rows) and rows[end + 1]['sale'] == rows[start]['sale']:
            end += 1
        if end > start:
            first, last = start + 2, end + 2  # 表头占第 1 行
            for column in CONTRACT_COLUMNS:
                sheet.merge_cells(start_row=first, end_row=last, start_column=column + 1, end_column=column + 1)
                sheet.cell(row=first, column=column + 1).alignment = top
        start = end + 1
    output = io.BytesIO()
    book.save(output)
    response = HttpResponse(
        output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="customer-reconciliation.xlsx"'
    response['Cache-Control'] = 'no-store'
    return response
