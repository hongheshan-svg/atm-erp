"""只读分析服务：项目超支归因/工程变更损失账 + 跨项目同料借调与替代料视图（零写库、零新表）。"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import Avg, Max, Min, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import (
    BOM_WRITERS,
    MONEY_READERS,
    PRODUCTION_MANAGERS,
    PURCHASERS,
    WAREHOUSE,
    require_project,
)

from ..models import (
    BOMLine,
    Item,
    Project,
    PurchaseLine,
    RevisionChange,
    Stock,
    StockMove,
    TimeEntry,
)
from . import bom, finance
from .common import ZERO, average_price, identity, move_day, price_text, rounded
from .procurement_rules import active_agreements

BORROW_READERS = BOM_WRITERS | PURCHASERS | WAREHOUSE | PRODUCTION_MANAGERS
APPROVED_PO_STATUSES = ('approved', 'partial', 'received')


def _fmt(val):
    return f'{rounded(val):.2f}'


def project_variance(user, project):
    """项目超支归因与工程变更损失账（只读，严格校验 MONEY_READERS + 项目范围）。"""
    require_project(user, project, MONEY_READERS)

    # 1. 工程改版与质量报废损失
    scrap_moves = list(
        StockMove.objects.filter(project=project, kind__in=['scrap', 'rework'])
        .select_related('stock__item')
        .order_by('-created_at', '-pk')
    )
    scrap_cost = ZERO
    rework_move_cost = ZERO
    ecn_details = []
    for move in scrap_moves:
        amt = max(ZERO, -move.value)
        if move.kind == 'scrap':
            scrap_cost += amt
            kind_label = '旧版报废'
        else:
            rework_move_cost += amt
            kind_label = '送修改制出库'
        if amt > ZERO:
            ecn_details.append(
                {
                    'date': move_day(move).isoformat(),
                    'kind': kind_label,
                    'item_code': move.stock.item.code,
                    'item_name': move.stock.item.name,
                    'reason': move.reason or '',
                    'amount': _fmt(amt),
                }
            )

    rework_lines = list(
        PurchaseLine.objects.filter(
            purchase__project=project,
            purchase__is_deleted=False,
            purchase__status__in=APPROVED_PO_STATUSES,
            revision_role__in=['rework_stock', 'rework_issued'],
        )
        .select_related('purchase', 'item')
        .order_by('-purchase__order_date', '-purchase__created_at', '-pk')
    )
    rework_purchase = ZERO
    for line in rework_lines:
        net_qty = max(
            ZERO,
            line.quantity + line.replace_quantity - line.cancelled_quantity - line.returned_quantity,
        )
        amt = rounded(net_qty * line.unit_price)
        rework_purchase += amt
        if amt > ZERO:
            ecn_details.append(
                {
                    'date': line.purchase.order_date.isoformat(),
                    'kind': '返修采购单',
                    'item_code': line.item.code,
                    'item_name': line.item.name,
                    'reason': line.purchase.code,
                    'amount': _fmt(amt),
                }
            )

    revision_count = RevisionChange.objects.filter(project=project).count()
    ecn_total = scrap_cost + rework_move_cost + rework_purchase

    # 2. 采购涨价偏差（相对同期协议价或历史采购均价）
    po_lines = list(
        PurchaseLine.objects.filter(
            purchase__project=project,
            purchase__is_deleted=False,
            purchase__status__in=APPROVED_PO_STATUSES,
        )
        .select_related('purchase__supplier', 'item')
        .order_by('purchase__order_date', 'purchase__created_at', 'pk')
    )
    item_ids = {line.item_id for line in po_lines}
    agreements = active_agreements(item_ids) if item_ids else {}
    # 同物料在其他项目/历史订单的平均单价作为参考基线
    hist_avg = {}
    if item_ids:
        for row in (
            PurchaseLine.objects.filter(
                item_id__in=list(item_ids),
                purchase__is_deleted=False,
                purchase__status__in=APPROVED_PO_STATUSES,
            )
            .exclude(purchase__project=project)
            .values('item_id')
            .annotate(avg_price=Avg('unit_price'))
        ):
            if row['avg_price'] is not None:
                hist_avg[row['item_id']] = average_price(row['avg_price'])

    net_price_var = ZERO
    price_overrun = ZERO
    price_savings = ZERO
    price_drivers = []
    for line in po_lines:
        net_qty = max(
            ZERO,
            line.quantity + line.replace_quantity - line.cancelled_quantity - line.returned_quantity,
        )
        if net_qty <= ZERO:
            continue
        agr = agreements.get((line.purchase.supplier_id, line.item_id))
        if agr is not None:
            baseline = agr.unit_price
            basis = '协议价'
        elif line.item_id in hist_avg:
            baseline = hist_avg[line.item_id]
            basis = '历史均价'
        else:
            continue
        diff = rounded((line.unit_price - baseline) * net_qty)
        net_price_var += diff
        if diff > ZERO:
            price_overrun += diff
            price_drivers.append(
                {
                    'purchase_code': line.purchase.code,
                    'supplier_name': line.purchase.supplier.name,
                    'item_code': line.item.code,
                    'item_name': line.item.name,
                    'quantity': str(net_qty),
                    'unit': line.item.unit,
                    'baseline_price': price_text(baseline),
                    'basis': basis,
                    'actual_price': price_text(line.unit_price),
                    'variance': _fmt(diff),
                }
            )
        elif diff < ZERO:
            price_savings += -diff
    price_drivers.sort(key=lambda r: -Decimal(r['variance']))

    # 3. 人工与费用偏差 + Top 工时任务
    costs = finance.cost(project)
    labor_actual = Decimal(costs['labor'])
    expense_actual = Decimal(costs['expenses'])
    actual_total = Decimal(costs['total'])
    service_total = Decimal(costs['service_total'])

    budget_configured = project.budget_materials is not None
    labor_budget = project.budget_labor if budget_configured else None
    expense_budget = project.budget_expenses if budget_configured else None
    budget_total = (
        (project.budget_materials + project.budget_labor + project.budget_expenses) if budget_configured else None
    )
    labor_overrun = max(ZERO, labor_actual - labor_budget) if labor_budget is not None else ZERO
    expense_overrun = max(ZERO, expense_actual - expense_budget) if expense_budget is not None else ZERO

    top_tasks = [
        {
            'task_id': row['task_id'],
            'title': row['task__title'],
            'kind': row['task__kind'],
            'hours': str(row['hours'] or ZERO),
            'cost': _fmt(row['cost'] or ZERO),
        }
        for row in (
            TimeEntry.objects.filter(task__project=project)
            .values('task_id', 'task__title', 'task__kind')
            .annotate(hours=Sum('hours'), cost=Sum('cost'))
            .order_by('-cost', 'task_id')[:6]
        )
    ]

    identifiable_loss = ecn_total + price_overrun + service_total

    return {
        'project': {'id': project.pk, 'code': project.code, 'name': project.name},
        'summary': {
            'actual_total': _fmt(actual_total),
            'budget_total': _fmt(budget_total) if budget_total is not None else None,
            'budget_variance': _fmt(actual_total - budget_total) if budget_total is not None else None,
            'identifiable_loss': _fmt(identifiable_loss),
        },
        'ecn_loss': {
            'revision_count': revision_count,
            'scrap_cost': _fmt(scrap_cost),
            'rework_move_cost': _fmt(rework_move_cost),
            'rework_purchase': _fmt(rework_purchase),
            'total': _fmt(ecn_total),
            'details': ecn_details[:15],
        },
        'price_variance': {
            'net_variance': _fmt(net_price_var),
            'overrun_total': _fmt(price_overrun),
            'savings_total': _fmt(price_savings),
            'drivers': price_drivers[:10],
        },
        'labor_expense': {
            'labor_actual': _fmt(labor_actual),
            'labor_budget': _fmt(labor_budget) if labor_budget is not None else None,
            'labor_overrun': _fmt(labor_overrun),
            'expense_actual': _fmt(expense_actual),
            'expense_budget': _fmt(expense_budget) if expense_budget is not None else None,
            'expense_overrun': _fmt(expense_overrun),
            'top_tasks': top_tasks,
        },
        'service_erosion': {
            'materials': costs['service_materials'],
            'labor': costs['service_labor'],
            'expenses': costs['service_expenses'],
            'total': costs['service_total'],
        },
    }


def bom_borrowing(user, project, params):
    """跨项目同料借调与同规格/同图号在库替代料视图（只读，不含任何单价或成本金额）。"""
    require_project(user, project, BORROW_READERS)
    item_id = identity(params.get('item'), 'item')
    item = get_object_or_404(Item.objects, pk=item_id)

    my_lines = list(BOMLine.objects.filter(project=project, item=item))
    if not my_lines:
        raise ValidationError({'item': '该物料不在本项目 BOM 中。'})
    my_req_dates = [line.required_date for line in my_lines if line.required_date]
    my_earliest = min(my_req_dates) if my_req_dates else project.due_date

    total_stock = Stock.objects.filter(item=item, quantity__gt=ZERO).aggregate(total=Sum('quantity'))['total'] or ZERO
    claims = bom.claimed_by_others_by_item(project, {item.pk: total_stock}).get(item.pk, {})
    donor_ids = [pid for pid, qty in claims.items() if pid != project.pk and qty > ZERO]

    borrowable = []
    if donor_ids:
        donor_projects = {
            p.pk: p for p in Project.objects.filter(pk__in=donor_ids).only('id', 'code', 'name', 'status', 'due_date')
        }
        donor_reqs = dict(
            BOMLine.objects.filter(project_id__in=donor_ids, item=item)
            .values('project_id')
            .annotate(earliest=Min('required_date'))
            .values_list('project_id', 'earliest')
        )
        for pid in donor_ids:
            dp = donor_projects.get(pid)
            if dp is None:
                continue
            their_date = donor_reqs.get(pid) or dp.due_date
            later = bool(my_earliest and their_date and their_date > my_earliest)
            borrowable.append(
                {
                    'project': dp.pk,
                    'project_code': dp.code,
                    'project_name': dp.name,
                    'project_status': dp.status,
                    'project_due_date': dp.due_date.isoformat() if dp.due_date else None,
                    'their_required_date': their_date.isoformat() if their_date else None,
                    'claimed_quantity': str(claims[pid]),
                    'later_than_mine': later,
                    'days_slack': (their_date - my_earliest).days if (my_earliest and their_date) else None,
                }
            )
        borrowable.sort(key=lambda r: (not r['later_than_mine'], -(r['days_slack'] or -99999), r['project_code']))

    # 同图号其他版本 / 同规格 / 同品牌同类在库可用物料（不含成本金额）
    cond = Q(pk__in=[])
    if item.drawing_number:
        cond |= Q(item__drawing_number=item.drawing_number)
    if item.specification:
        cond |= Q(item__specification=item.specification)
    if item.brand and item.product_category:
        cond |= Q(item__brand=item.brand, item__product_category=item.product_category, item__part_type=item.part_type)

    now = timezone.now()
    stale_cutoff = now - timedelta(days=bom.STALE_STOCK_DAYS)
    substitutes = []
    if item.drawing_number or item.specification or (item.brand and item.product_category):
        agg = {}
        for row in (
            Stock.objects.filter(quantity__gt=ZERO, item__is_active=True)
            .exclude(item_id=item.pk)
            .filter(cond)
            .select_related('item')
            .annotate(last_move_at=Max('moves__created_at'))
        ):
            sub_item = row.item
            bucket = agg.setdefault(
                sub_item.pk,
                {'item': sub_item, 'quantity': ZERO, 'locations': [], 'idle_days': 0},
            )
            bucket['quantity'] += row.quantity
            if row.location and row.location not in bucket['locations'] and len(bucket['locations']) < 3:
                bucket['locations'].append(row.location)
            last_at = row.last_move_at or row.updated_at
            if last_at and last_at <= stale_cutoff:
                bucket['idle_days'] = max(bucket['idle_days'], (now - last_at).days)

        for entry in agg.values():
            sub_item = entry['item']
            if item.drawing_number and sub_item.drawing_number == item.drawing_number:
                reason, rank = '同图号其他版本', 0
            elif item.specification and sub_item.specification == item.specification:
                reason, rank = '同规格在库', 1
            else:
                reason, rank = '同品牌同类在库', 2
            substitutes.append(
                {
                    'item': sub_item.pk,
                    'item_code': sub_item.code,
                    'item_name': sub_item.name,
                    'specification': sub_item.specification,
                    'brand': sub_item.brand,
                    'drawing_number': sub_item.drawing_number,
                    'drawing_revision': sub_item.drawing_revision,
                    'unit': sub_item.unit,
                    'stock_quantity': str(entry['quantity']),
                    'locations': entry['locations'],
                    'idle_days': entry['idle_days'],
                    'match_reason': reason,
                    '_rank': rank,
                }
            )
        substitutes.sort(key=lambda r: (r['_rank'], -r['idle_days'], -Decimal(r['stock_quantity']), r['item_code']))
        for r in substitutes:
            r.pop('_rank', None)

    return {
        'project': {'id': project.pk, 'code': project.code, 'name': project.name},
        'item': {
            'id': item.pk,
            'code': item.code,
            'name': item.name,
            'specification': item.specification,
            'drawing_number': item.drawing_number,
            'unit': item.unit,
        },
        'my_required_date': my_earliest.isoformat() if my_earliest else None,
        'total_stock': str(total_stock),
        'borrowable_projects': borrowable,
        'substitute_stocks': substitutes[:12],
    }
