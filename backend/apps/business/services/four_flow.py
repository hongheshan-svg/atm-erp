"""只读「四流合一」进度投影：销售（合同→发货→开票→回款）与采购（采购→收货→收票→付款）。"""

from decimal import Decimal

from django.db.models import DecimalField, Exists, OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce

from apps.core.permissions import MONEY_READERS, projects_for, require_project, require_role

from ..models import Delivery, Entry, Invoice, InvoiceAllocation, Payment, Project, PurchaseLine
from .common import ZERO, identity, rounded

HUNDRED = Decimal('100')
APPROVED_PURCHASE_STATUSES = ('approved', 'partial', 'received')


def _pct(numerator, denominator):
    if denominator <= ZERO:
        return 0.0
    val = float(rounded(numerator * HUNDRED / denominator))
    return round(min(100.0, max(0.0, val)), 1)


def _money(value):
    return f'{rounded(value):.2f}'


def _build_project_rows(projects):
    """批量 O(1) 查询计算一组项目的销售/采购四流数据，避免 N+1。"""
    project_list = list(projects)
    if not project_list:
        return []

    project_ids = [p.pk for p in project_list]
    sale_to_project = {}
    for p in project_list:
        sale = getattr(p, 'sale', None)
        if sale and not sale.is_deleted and sale.status == 'signed':
            sale_to_project[sale.pk] = p.pk

    # 1. 交付发货与验收台数
    delivery_stats = {}
    for row in (
        Delivery.objects.filter(project_id__in=project_ids)
        .values('project_id')
        .annotate(
            shipped=Coalesce(Sum('quantity'), Value(0)),
            accepted=Coalesce(Sum('quantity', filter=Q(accepted_date__isnull=False)), Value(0)),
        )
    ):
        delivery_stats[row['project_id']] = (int(row['shipped'] or 0), int(row['accepted'] or 0))

    # 2. 已批准/部分收货/已收货采购净额与净收货金额
    ordered_by_project = {pk: ZERO for pk in project_ids}
    received_by_project = {pk: ZERO for pk in project_ids}
    for line in PurchaseLine.objects.filter(
        purchase__project_id__in=project_ids,
        purchase__is_deleted=False,
        purchase__status__in=APPROVED_PURCHASE_STATUSES,
    ).values(
        'purchase__project_id',
        'quantity',
        'replace_quantity',
        'cancelled_quantity',
        'received_quantity',
        'returned_quantity',
        'unit_price',
    ):
        pid = line['purchase__project_id']
        net_ordered_qty = max(
            ZERO,
            line['quantity'] + line['replace_quantity'] - line['cancelled_quantity'] - line['returned_quantity'],
        )
        net_received_qty = max(ZERO, line['received_quantity'] - line['returned_quantity'])
        ordered_by_project[pid] += rounded(net_ordered_qty * line['unit_price'])
        received_by_project[pid] += rounded(net_received_qty * line['unit_price'])

    # 3. 有效销项/进项发票（按发票去重，归属到项目；有分摊明细的发票只按分摊汇总，避免与直连字段重复计入）
    output_inv_by_project = {pk: ZERO for pk in project_ids}
    input_inv_by_project = {pk: ZERO for pk in project_ids}
    inv_cond = (
        Q(project_id__in=project_ids)
        | Q(purchase__project_id__in=project_ids)
        | Q(entry__project_id__in=project_ids)
    )
    if sale_to_project:
        inv_cond |= Q(sale_id__in=list(sale_to_project))
    has_alloc = Exists(InvoiceAllocation.objects.filter(invoice=OuterRef('pk')))
    seen_invoices = set()
    for inv_id, direction, amount, proj_id, sale_id, po_proj_id, entry_proj_id in (
        Invoice.objects.filter(void_reason='')
        .annotate(_has_alloc=has_alloc)
        .filter(_has_alloc=False)
        .filter(inv_cond)
        .values_list(
            'pk', 'direction', 'amount', 'project_id', 'sale_id', 'purchase__project_id', 'entry__project_id'
        )
    ):
        if inv_id in seen_invoices:
            continue
        seen_invoices.add(inv_id)
        target_pid = proj_id or po_proj_id or entry_proj_id or sale_to_project.get(sale_id)
        if target_pid not in output_inv_by_project:
            continue
        if direction == Invoice.Direction.OUTPUT:
            output_inv_by_project[target_pid] += amount
        else:
            input_inv_by_project[target_pid] += amount

    for project_id, direction, amount in InvoiceAllocation.objects.filter(
        entry__project_id__in=project_ids, invoice__void_reason=''
    ).values_list('entry__project_id', 'invoice__direction', 'amount'):
        if direction == Invoice.Direction.OUTPUT:
            output_inv_by_project[project_id] += amount
        else:
            input_inv_by_project[project_id] += amount

    # 4. 应收/采购应付已收付金额（净额，含冲销与退款）
    sales_paid_by_project = {pk: ZERO for pk in project_ids}
    purchase_paid_by_project = {pk: ZERO for pk in project_ids}
    for row in (
        Payment.objects.filter(entry__project_id__in=project_ids)
        .values('entry__project_id')
        .annotate(
            sales_paid=Coalesce(
                Sum('amount', filter=Q(entry__kind='receivable')),
                Value(ZERO),
                output_field=DecimalField(max_digits=18, decimal_places=2),
            ),
            purchase_paid=Coalesce(
                Sum('amount', filter=Q(entry__kind='payable', entry__purchase__isnull=False)),
                Value(ZERO),
                output_field=DecimalField(max_digits=18, decimal_places=2),
            ),
        )
    ):
        pid = row['entry__project_id']
        sales_paid_by_project[pid] = row['sales_paid'] or ZERO
        purchase_paid_by_project[pid] = row['purchase_paid'] or ZERO

    # 5. 应收总计（扣除合同减额）
    receivable_by_project = {pk: ZERO for pk in project_ids}
    for row in (
        Entry.objects.filter(project_id__in=project_ids, kind='receivable', cancelled=False)
        .values('project_id')
        .annotate(
            total=Coalesce(Sum('amount'), Value(ZERO), output_field=DecimalField(max_digits=18, decimal_places=2)),
            credit=Coalesce(
                Sum('credit_amount'), Value(ZERO), output_field=DecimalField(max_digits=18, decimal_places=2)
            ),
        )
    ):
        receivable_by_project[row['project_id']] = max(ZERO, (row['total'] or ZERO) - (row['credit'] or ZERO))

    rows = []
    for p in project_list:
        sale = getattr(p, 'sale', None)
        has_signed_sale = bool(sale and not sale.is_deleted and sale.status == 'signed')
        contract_amount = sale.contract_amount if has_signed_sale else ZERO
        equip_qty = max(1, int(p.equipment_quantity or 1))
        shipped_qty, accepted_qty = delivery_stats.get(p.pk, (0, 0))
        shipped_ratio = Decimal(min(shipped_qty, equip_qty)) / Decimal(equip_qty)
        shipped_amount = rounded(contract_amount * shipped_ratio) if contract_amount > ZERO else ZERO
        sales_invoiced = output_inv_by_project[p.pk]
        sales_paid = max(ZERO, sales_paid_by_project[p.pk])

        shipped_uninvoiced = max(ZERO, shipped_amount - sales_invoiced)
        invoiced_unpaid = max(ZERO, sales_invoiced - sales_paid)
        contract_unpaid = max(ZERO, contract_amount - sales_paid)

        ordered_amount = ordered_by_project[p.pk]
        received_amount = received_by_project[p.pk]
        purchase_invoiced = input_inv_by_project[p.pk]
        purchase_paid = max(ZERO, purchase_paid_by_project[p.pk])

        received_uninvoiced = max(ZERO, received_amount - purchase_invoiced)
        paid_uninvoiced = max(ZERO, purchase_paid - purchase_invoiced)
        received_unpaid = max(ZERO, received_amount - purchase_paid)

        gap_total = shipped_uninvoiced + invoiced_unpaid + paid_uninvoiced + received_uninvoiced

        rows.append(
            {
                'project': {
                    'id': p.pk,
                    'code': p.code,
                    'name': p.name,
                    'status': p.status,
                    'customer_name': p.customer.name if p.customer_id else '',
                    'has_signed_sale': has_signed_sale,
                },
                'sales': {
                    'contract_amount': _money(contract_amount),
                    'equipment_quantity': equip_qty,
                    'shipped_quantity': shipped_qty,
                    'accepted_quantity': accepted_qty,
                    'shipped_amount': _money(shipped_amount),
                    'invoiced_amount': _money(sales_invoiced),
                    'receivable_total': _money(receivable_by_project[p.pk]),
                    'paid_amount': _money(sales_paid),
                    'shipped_uninvoiced': _money(shipped_uninvoiced),
                    'invoiced_unpaid': _money(invoiced_unpaid),
                    'contract_unpaid': _money(contract_unpaid),
                    'shipped_pct': _pct(Decimal(min(shipped_qty, equip_qty)), Decimal(equip_qty)),
                    'invoiced_pct': _pct(sales_invoiced, contract_amount),
                    'paid_pct': _pct(sales_paid, contract_amount),
                },
                'purchase': {
                    'ordered_amount': _money(ordered_amount),
                    'received_amount': _money(received_amount),
                    'invoiced_amount': _money(purchase_invoiced),
                    'paid_amount': _money(purchase_paid),
                    'received_uninvoiced': _money(received_uninvoiced),
                    'paid_uninvoiced': _money(paid_uninvoiced),
                    'received_unpaid': _money(received_unpaid),
                    'received_pct': _pct(received_amount, ordered_amount),
                    'invoiced_pct': _pct(purchase_invoiced, ordered_amount),
                    'paid_pct': _pct(purchase_paid, ordered_amount),
                },
                '_gap_total': gap_total,
            }
        )
    return rows


def _alerts_for(sales, purchase):
    alerts = []
    if Decimal(sales['shipped_uninvoiced']) > ZERO:
        alerts.append(
            {
                'side': 'sales',
                'key': 'shipped_uninvoiced',
                'level': 'warning',
                'label': '已发货未开票',
                'amount': sales['shipped_uninvoiced'],
            }
        )
    if Decimal(sales['invoiced_unpaid']) > ZERO:
        alerts.append(
            {
                'side': 'sales',
                'key': 'invoiced_unpaid',
                'level': 'danger',
                'label': '已开票未回款',
                'amount': sales['invoiced_unpaid'],
            }
        )
    if Decimal(purchase['paid_uninvoiced']) > ZERO:
        alerts.append(
            {
                'side': 'purchase',
                'key': 'paid_uninvoiced',
                'level': 'danger',
                'label': '已付款未收票（供应商欠票）',
                'amount': purchase['paid_uninvoiced'],
            }
        )
    if Decimal(purchase['received_uninvoiced']) > ZERO:
        alerts.append(
            {
                'side': 'purchase',
                'key': 'received_uninvoiced',
                'level': 'warning',
                'label': '已收货未收票',
                'amount': purchase['received_uninvoiced'],
            }
        )
    return alerts


def project_four_flow(user, project):
    """单个项目的四流合一视图：严格按 MONEY_READERS + 项目范围校验。"""
    require_project(user, project, MONEY_READERS)
    row = _build_project_rows([project])[0]
    return {
        'project': row['project'],
        'sales': row['sales'],
        'purchase': row['purchase'],
        'alerts': _alerts_for(row['sales'], row['purchase']),
    }


def portfolio_four_flow(user, params):
    """收付款模块的跨项目四流合一汇总与差异项目清单。"""
    require_role(user, MONEY_READERS)
    qs = projects_for(
        user,
        Project.objects.filter(is_stock_pool=False).exclude(status='cancelled').select_related('customer', 'sale'),
        MONEY_READERS,
    )
    raw_project = str(params.get('project') or '').strip()
    if raw_project and raw_project != 'all':
        qs = qs.filter(pk=identity(raw_project, 'project'))

    rows = _build_project_rows(qs)

    s_contract = s_shipped = s_invoiced = s_paid = s_rec = ZERO
    s_shipped_uninv = s_inv_unpaid = ZERO
    p_ordered = p_received = p_invoiced = p_paid = ZERO
    p_rec_uninv = p_paid_uninv = p_rec_unpaid = ZERO
    equip_total = shipped_total = accepted_total = 0

    gap_projects = []
    for row in rows:
        s, p = row['sales'], row['purchase']
        s_contract += Decimal(s['contract_amount'])
        s_shipped += Decimal(s['shipped_amount'])
        s_invoiced += Decimal(s['invoiced_amount'])
        s_paid += Decimal(s['paid_amount'])
        s_rec += Decimal(s['receivable_total'])
        s_shipped_uninv += Decimal(s['shipped_uninvoiced'])
        s_inv_unpaid += Decimal(s['invoiced_unpaid'])
        equip_total += s['equipment_quantity']
        shipped_total += s['shipped_quantity']
        accepted_total += s['accepted_quantity']

        p_ordered += Decimal(p['ordered_amount'])
        p_received += Decimal(p['received_amount'])
        p_invoiced += Decimal(p['invoiced_amount'])
        p_paid += Decimal(p['paid_amount'])
        p_rec_uninv += Decimal(p['received_uninvoiced'])
        p_paid_uninv += Decimal(p['paid_uninvoiced'])
        p_rec_unpaid += Decimal(p['received_unpaid'])

        if row['_gap_total'] > ZERO:
            gap_projects.append(
                {
                    **row['project'],
                    'sales': s,
                    'purchase': p,
                    'gap_total': _money(row['_gap_total']),
                }
            )

    gap_projects.sort(key=lambda item: (-Decimal(item['gap_total']), item['code']))
    sales_summary = {
        'contract_amount': _money(s_contract),
        'equipment_quantity': equip_total,
        'shipped_quantity': shipped_total,
        'accepted_quantity': accepted_total,
        'shipped_amount': _money(s_shipped),
        'invoiced_amount': _money(s_invoiced),
        'receivable_total': _money(s_rec),
        'paid_amount': _money(s_paid),
        'shipped_uninvoiced': _money(s_shipped_uninv),
        'invoiced_unpaid': _money(s_inv_unpaid),
        'contract_unpaid': _money(max(ZERO, s_contract - s_paid)),
        'shipped_pct': _pct(s_shipped, s_contract),
        'invoiced_pct': _pct(s_invoiced, s_contract),
        'paid_pct': _pct(s_paid, s_contract),
    }
    purchase_summary = {
        'ordered_amount': _money(p_ordered),
        'received_amount': _money(p_received),
        'invoiced_amount': _money(p_invoiced),
        'paid_amount': _money(p_paid),
        'received_uninvoiced': _money(p_rec_uninv),
        'paid_uninvoiced': _money(p_paid_uninv),
        'received_unpaid': _money(p_rec_unpaid),
        'received_pct': _pct(p_received, p_ordered),
        'invoiced_pct': _pct(p_invoiced, p_ordered),
        'paid_pct': _pct(p_paid, p_ordered),
    }
    return {
        'project_count': len(rows),
        'gap_count': len(gap_projects),
        'sales': sales_summary,
        'purchase': purchase_summary,
        'alerts': _alerts_for(sales_summary, purchase_summary),
        'projects': gap_projects[:30],
    }
