"""采购协同服务：按供应商催货看板、催货跟进登记、跨项目缺料汇总与原子按项目批量生单。"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import (
    PURCHASE_MONEY_READERS,
    PURCHASE_READERS,
    PURCHASERS,
    projects_for,
    require_project,
    require_role,
)

from ..models import Partner, Project, PurchaseLine, PurchaseOrder
from ..serializers import ambiguous_people, person_name
from . import bom, buy_kinds, supply
from .common import (
    ZERO,
    audit,
    day,
    fields,
    identity,
    integer,
    lookup,
    number,
    price_text,
    purchase_price,
    rounded,
    save,
    state,
    text,
)
from .payment_terms import terms
from .procurement_rules import active_agreements

OPEN_PO_STATUSES = ('approved', 'partial')
ACTIVE_PROJECT_STATUSES = ('active', 'delivering', 'warranty')
MAX_BATCH_LINES = 200


def _open_qty(line):
    return max(ZERO, line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity)


def _latest_expedite_notes(purchase_ids):
    """按采购单批量读取最近一次催货/交期调整记录，避免 N+1。"""
    if not purchase_ids:
        return {}
    resources = [f'purchaseorder:{pk}' for pk in purchase_ids]
    ambiguous = ambiguous_people()
    latest = {}
    logs = (
        AuditLog.objects.filter(
            resource__in=resources,
            operation__in=['purchase.expedite', 'purchase.delivery_plan'],
        )
        .select_related('actor')
        .order_by('-created_at', '-id')
    )
    for log in logs:
        if log.resource in latest:
            continue
        latest[log.resource] = {
            'date': timezone.localtime(log.created_at).strftime('%Y-%m-%d %H:%M'),
            'actor': person_name(log.actor, ambiguous) if log.actor_id else '',
            'note': str(log.detail.get('reason') or ''),
            'operation': log.operation,
        }
    return latest


def expedite_board(user, params):
    """按供应商聚合已批准/部分收货的未到齐采购明细（不含单价与金额，保障仓管/生产可读）。"""
    require_role(user, PURCHASE_READERS)
    scope = str(params.get('scope') or 'all').strip()
    if scope not in {'all', 'overdue', '3d', '7d'}:
        raise ValidationError({'scope': '请选择全部、已逾期、3天内或7天内。'})
    raw_supplier = str(params.get('supplier') or '').strip()
    raw_project = str(params.get('project') or '').strip()
    search = str(params.get('search') or '').strip()

    allowed_projects = projects_for(user, Project.objects.all(), PURCHASE_READERS)
    qs = (
        PurchaseLine.objects.filter(
            purchase__is_deleted=False,
            purchase__status__in=OPEN_PO_STATUSES,
            purchase__project__in=allowed_projects,
            quantity__gt=F('received_quantity') + F('cancelled_quantity') - F('replace_quantity'),
        )
        .select_related('purchase__supplier', 'purchase__project', 'item', 'bom_line')
        .order_by('due_date', 'purchase__due_date', 'purchase__code', 'pk')
    )
    qs = buy_kinds.scope(user, qs, 'purchase__')
    if raw_supplier and raw_supplier != 'all':
        qs = qs.filter(purchase__supplier_id=identity(raw_supplier, 'supplier'))
    if raw_project and raw_project != 'all':
        qs = qs.filter(purchase__project_id=identity(raw_project, 'project'))
    if search:
        qs = qs.filter(
            Q(purchase__code__icontains=search)
            | Q(purchase__supplier__name__icontains=search)
            | Q(purchase__project__code__icontains=search)
            | Q(purchase__project__name__icontains=search)
            | Q(item__code__icontains=search)
            | Q(item__name__icontains=search)
            | Q(item__specification__icontains=search)
            | Q(item__drawing_number__icontains=search)
        )

    today = timezone.localdate()
    in_3d = today + timedelta(days=3)
    in_7d = today + timedelta(days=7)

    raw_lines = [line for line in qs if _open_qty(line) > ZERO]
    notes = _latest_expedite_notes({line.purchase_id for line in raw_lines})

    overdue_total = due_3d_total = due_7d_total = open_total = 0
    by_supplier = {}

    for line in raw_lines:
        po = line.purchase
        due = line.due_date or po.due_date
        overdue_days = (today - due).days if due else 0
        is_overdue = bool(due and due < today)
        is_3d = bool(due and today <= due <= in_3d)
        is_7d = bool(due and today <= due <= in_7d)

        open_total += 1
        if is_overdue:
            overdue_total += 1
        if is_3d:
            due_3d_total += 1
        if is_7d:
            due_7d_total += 1

        if scope == 'overdue' and not is_overdue:
            continue
        if scope == '3d' and not (is_overdue or is_3d):
            continue
        if scope == '7d' and not (is_overdue or is_7d):
            continue

        sup = po.supplier
        bucket = by_supplier.setdefault(
            sup.pk,
            {
                'supplier': sup.pk,
                'supplier_code': sup.code,
                'supplier_name': sup.name,
                'contact': sup.contact,
                'phone': sup.phone,
                'overdue_lines': 0,
                'due_3d_lines': 0,
                'due_7d_lines': 0,
                'total_lines': 0,
                'earliest_due_date': None,
                'lines': [],
            },
        )
        bucket['total_lines'] += 1
        if is_overdue:
            bucket['overdue_lines'] += 1
        if is_3d:
            bucket['due_3d_lines'] += 1
        if is_7d:
            bucket['due_7d_lines'] += 1
        if due and (bucket['earliest_due_date'] is None or due < bucket['earliest_due_date']):
            bucket['earliest_due_date'] = due

        open_q = _open_qty(line)
        bucket['lines'].append(
            {
                'id': line.pk,
                'purchase': po.pk,
                'purchase_code': po.code,
                'purchase_status': po.status,
                'project': po.project_id,
                'project_code': po.project.code,
                'project_name': po.project.name,
                'item': line.item_id,
                'item_code': line.item.code,
                'item_name': line.item.name,
                'specification': line.item.specification,
                'drawing_number': line.item.drawing_number,
                'brand': line.item.brand,
                'unit': line.item.unit,
                'assembly_unit': line.bom_line.assembly_unit if line.bom_line_id else '',
                'quantity': str(line.quantity),
                'received_quantity': str(line.received_quantity),
                'pending_quantity': str(line.pending_quantity),
                'open_quantity': str(open_q),
                'due_date': due.isoformat() if due else None,
                'overdue': is_overdue,
                'overdue_days': overdue_days if is_overdue else 0,
                'days_left': (due - today).days if (due and not is_overdue) else None,
                'latest_note': notes.get(f'purchaseorder:{po.pk}'),
            }
        )

    suppliers = list(by_supplier.values())
    for sup in suppliers:
        sup['lines'].sort(key=lambda r: (r['due_date'] or '9999-12-31', r['purchase_code'], r['id']))
        sup['earliest_due_date'] = sup['earliest_due_date'].isoformat() if sup['earliest_due_date'] else None
    suppliers.sort(key=lambda s: (-s['overdue_lines'], s['earliest_due_date'] or '9999-12-31', s['supplier_name']))

    return {
        'today': today.isoformat(),
        'scope': scope,
        'summary': {
            'total_open_lines': open_total,
            'overdue_lines': overdue_total,
            'due_3d_lines': due_3d_total,
            'due_7d_lines': due_7d_total,
            'supplier_count': len(suppliers),
        },
        'suppliers': suppliers,
    }


def record_expedite(actor, key, purchase_id, data):
    """登记供应商催货跟进记录，可选同步更新单条未到齐明细的承诺交期。"""

    def execute(user, purchase):
        fields(data, {'note', 'line', 'due_date'})
        state(purchase.project, set(ACTIVE_PROJECT_STATUSES))
        state(purchase, set(OPEN_PO_STATUSES))
        note = text(data, 'note', maximum=500)
        detail = {'reason': note}
        if data.get('line') is not None or data.get('due_date'):
            if data.get('line') is None or not data.get('due_date'):
                raise ValidationError('更新承诺交期时须同时指定明细行与新交期。')
            line_id = identity(data.get('line'), 'line')
            line = get_object_or_404(purchase.lines.select_for_update(), pk=line_id)
            if _open_qty(line) <= ZERO:
                raise Conflict('该明细已全部到货或取消，不能再修改交期。')
            new_due = day(data, 'due_date')
            before_due = line.due_date or purchase.due_date
            line.due_date = new_due
            save(line, user)
            save(purchase, user)
            detail.update(
                {
                    'line': line.pk,
                    'item': f'{line.item.code} {line.item.name}',
                    'before_due_date': before_due.isoformat() if before_due else None,
                    'after_due_date': new_due.isoformat(),
                    'lines': [{'id': line.pk, 'due_date': new_due.isoformat()}],
                }
            )
        return audit(user, 'purchase.expedite', purchase, **detail)

    return supply.purchase_action(actor, key, 'purchase.expedite', purchase_id, data, PURCHASERS, execute)


def _latest_prices(item_ids):
    """批量查询每个物料的历史已批/收货供应商及各自最近采购单价（按最近下单倒序去重）。"""
    if not item_ids:
        return {}
    prices = {}
    for item_id, unit_price, sup_id, sup_name, order_date in (
        PurchaseLine.objects.filter(
            item_id__in=list(item_ids),
            unit_price__gt=0,
            purchase__is_deleted=False,
            purchase__status__in=['approved', 'partial', 'received'],
            purchase__supplier__is_active=True,
            purchase__supplier__kind__in=['supplier', 'both'],
        )
        .order_by('-purchase__order_date', '-purchase__created_at', '-pk')
        .values_list(
            'item_id',
            'unit_price',
            'purchase__supplier_id',
            'purchase__supplier__name',
            'purchase__order_date',
        )
    ):
        entry = prices.setdefault(
            item_id,
            {
                'price': price_text(unit_price),
                'supplier': sup_id,
                'supplier_name': sup_name,
                'seen_suppliers': set(),
                'history_suppliers': [],
            },
        )
        if sup_id not in entry['seen_suppliers']:
            entry['seen_suppliers'].add(sup_id)
            entry['history_suppliers'].append(
                {
                    'supplier': sup_id,
                    'supplier_name': sup_name,
                    'unit_price': price_text(unit_price),
                    'last_order_date': order_date.isoformat() if order_date else None,
                }
            )
    for entry in prices.values():
        entry.pop('seen_suppliers', None)
    return prices


def consolidated_demand(user, params):
    """跨项目 BOM 缺料汇总视图：按物料聚合多个在执行项目的缺口，便于集中谈价与按项目批量生单。"""
    require_role(user, PURCHASERS | PURCHASE_MONEY_READERS)
    part_type = str(params.get('part_type') or '').strip()
    brand = str(params.get('brand') or '').strip()
    search = str(params.get('search') or '').strip().lower()
    multi_only = str(params.get('multi_only') or '').lower() in {'true', '1', 'yes'}
    raw_project = str(params.get('project') or '').strip()

    proj_qs = projects_for(
        user,
        Project.objects.filter(status__in=ACTIVE_PROJECT_STATUSES, is_stock_pool=False).order_by('due_date', 'code'),
        PURCHASERS | PURCHASE_MONEY_READERS,
    )
    if raw_project and raw_project != 'all':
        proj_qs = proj_qs.filter(pk=identity(raw_project, 'project'))

    eligible_projects, viewer = list(proj_qs), buy_kinds.Viewer(user)
    by_item = {}
    used_projects = {}

    for proj in eligible_projects:
        demand = bom.demand(proj)
        own = viewer.own_items({row['item'] for row in demand})
        for row in demand:
            if row['item'] not in own:
                continue
            short_qty = Decimal(row['shortage'])
            if short_qty <= ZERO or row.get('is_active') is False:
                continue
            if part_type and row.get('part_type') != part_type:
                continue
            if brand and row.get('brand') != brand:
                continue
            if search:
                haystack = ' '.join(
                    str(row.get(k) or '')
                    for k in ('item_code', 'item_name', 'specification', 'drawing_number', 'brand')
                ).lower()
                if search not in haystack and search not in proj.code.lower() and search not in proj.name.lower():
                    continue
            used_projects[proj.pk] = {'id': proj.pk, 'code': proj.code, 'name': proj.name}
            entry = by_item.setdefault(
                row['item'],
                {
                    'item': row['item'],
                    'item_code': row['item_code'],
                    'item_name': row['item_name'],
                    'specification': row['specification'],
                    'brand': row['brand'],
                    'part_type': row['part_type'],
                    'drawing_number': row['drawing_number'],
                    'unit': row['unit'],
                    'total_shortage': ZERO,
                    'earliest_required_date': None,
                    'stale_stock': row.get('stale_stock'),
                    'project_ids': set(),
                    'allocations': [],
                },
            )
            entry['total_shortage'] += short_qty
            entry['project_ids'].add(proj.pk)
            req = row.get('required_date')
            if req and (entry['earliest_required_date'] is None or req < entry['earliest_required_date']):
                entry['earliest_required_date'] = req
            entry['allocations'].append(
                {
                    'project': proj.pk,
                    'project_code': proj.code,
                    'project_name': proj.name,
                    'bom_line': row['bom_line'],
                    'assembly_unit': row['assembly_unit'],
                    'quantity': row['quantity'],
                    'shortage': row['shortage'],
                    'required_date': req,
                    'cancelled_order': row['cancelled_order'],
                }
            )

    item_ids = list(by_item.keys())
    prices = _latest_prices(item_ids)
    agreements = active_agreements(item_ids) if item_ids else {}

    items_out = []
    multi_count = 0
    for item_id, entry in by_item.items():
        proj_count = len(entry.pop('project_ids'))
        if proj_count >= 2:
            multi_count += 1
        if multi_only and proj_count < 2:
            continue
        entry['allocations'].sort(key=lambda a: (a['required_date'] or '9999-12-31', a['project_code'], a['bom_line']))
        last = prices.get(item_id)
        item_agreements = [
            {
                'supplier': agr.supplier_id,
                'supplier_name': agr.supplier.name,
                'unit_price': price_text(agr.unit_price),
            }
            for (_sup, agr_item), agr in agreements.items()
            if agr_item == item_id
        ]
        history_suppliers = last['history_suppliers'] if last else []
        supplier_ids = {agr['supplier'] for agr in item_agreements} | {row['supplier'] for row in history_suppliers}
        items_out.append(
            {
                **entry,
                'total_shortage': str(entry['total_shortage']),
                'project_count': proj_count,
                'last_price': last['price'] if last else None,
                'last_supplier': last['supplier_name'] if last else '',
                'last_supplier_id': last['supplier'] if last else None,
                'history_suppliers': history_suppliers,
                'multi_supplier': len(supplier_ids) >= 2,
                'agreements': item_agreements,
            }
        )

    items_out.sort(
        key=lambda r: (-r['project_count'], r['earliest_required_date'] or '9999-12-31', r['item_code']),
    )
    return {
        'project_count': len(used_projects),
        'item_count': len(items_out),
        'multi_project_items': multi_count,
        'projects': sorted(used_projects.values(), key=lambda p: p['code']),
        'items': items_out,
    }


def batch_create(actor, key, data):
    """跨项目缺料批量生单（合单可选）：同一事务内锁住全部涉及项目，按项目与供应商原子生成采购草稿。

    - consolidate=True（合单模式）：仅允许同一供应商，同型号或任意明细存在不同供应商时拒绝合单；生成合单批次与合并发单清单。
    - consolidate=False（分别独立建单）：允许不同物料或同型号不同行分别指定不同供应商，按 (项目, 供应商) 独立生成采购草稿，不打合单标记。
    """
    if not isinstance(data, dict):
        raise ValidationError('请求体必须为 JSON 对象。')

    def authorize(user):
        require_role(user, PURCHASERS)

    def execute(user):
        fields(
            data,
            {
                'supplier',
                'consolidate',
                'due_date',
                'payment_due_date',
                'payment_term',
                'payment_days',
                'warranty_months',
                'note',
                'lines',
            },
        )
        consolidate = data.get('consolidate', True)
        if not isinstance(consolidate, bool):
            raise ValidationError({'consolidate': '必须为布尔值。'})
        raw_top_supplier = data.get('supplier')
        top_supplier = (
            lookup(Partner, raw_top_supplier, 'supplier', is_active=True, kind__in=['supplier', 'both'])
            if raw_top_supplier not in (None, '')
            else None
        )
        due_date = day(data, 'due_date')
        payment_due = day(data, 'payment_due_date') if data.get('payment_due_date') else None
        warranty_months = integer(data, 'warranty_months', 12, minimum=1, maximum=120)
        base_note = text(data, 'note', default='', maximum=400)

        raw_lines = data.get('lines')
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ValidationError({'lines': '请至少勾选一条待采购的 BOM 明细。'})
        if len(raw_lines) > MAX_BATCH_LINES:
            raise ValidationError({'lines': f'单次最多包含 {MAX_BATCH_LINES} 条明细。'})

        grouped = {}
        seen_bom = set()
        suppliers_by_item = {}
        all_supplier_ids = set()
        for idx, row in enumerate(raw_lines):
            if not isinstance(row, dict):
                raise ValidationError({'lines': {idx: '明细格式不正确。'}})
            fields(row, {'project', 'item', 'bom_line', 'quantity', 'unit_price', 'due_date', 'supplier'})
            proj_id = identity(row.get('project'), 'project')
            item_id = identity(row.get('item'), 'item')
            if row.get('bom_line') is None:
                raise ValidationError({'lines': {idx: {'bom_line': '批量缺料下单必须关联具体 BOM 行。'}}})
            bom_id = identity(row.get('bom_line'), 'bom_line')
            if bom_id in seen_bom:
                raise ValidationError({'lines': {idx: '同一 BOM 行不能重复提交。'}})
            seen_bom.add(bom_id)
            raw_line_sup = row.get('supplier')
            if raw_line_sup not in (None, ''):
                line_sup_id = identity(raw_line_sup, 'supplier')
            elif top_supplier is not None:
                line_sup_id = top_supplier.pk
            else:
                raise ValidationError({'lines': {idx: {'supplier': '请为该明细选择供应商。'}}})
            suppliers_by_item.setdefault(item_id, set()).add(line_sup_id)
            all_supplier_ids.add(line_sup_id)
            qty = number(row.get('quantity'), 'quantity', 3, positive=True)
            price = purchase_price(row.get('unit_price'))
            line_due = day(row, 'due_date') if row.get('due_date') else None
            grouped.setdefault((proj_id, line_sup_id), []).append(
                {
                    'item': item_id,
                    'bom_line': bom_id,
                    'quantity': str(qty),
                    'unit_price': price_text(price),
                    **({'due_date': line_due.isoformat()} if line_due else {}),
                }
            )

        if consolidate:
            if any(len(sids) > 1 for sids in suppliers_by_item.values()):
                raise ValidationError(
                    {
                        'lines': '同型号物料选择了不同供应商，不能合单；请取消勾选「合并为同一合单」改为分别独立建单，或统一供应商。'
                    }
                )
            if len(all_supplier_ids) > 1 or (top_supplier is not None and all_supplier_ids != {top_supplier.pk}):
                raise ValidationError(
                    {
                        'supplier': '合单采购只允许选择同一家供应商，不同供应商不能合单；请取消勾选「合并为同一合单」改为分别独立建单。'
                    }
                )

        suppliers_map = {
            p.pk: p
            for p in Partner.objects.filter(pk__in=all_supplier_ids, is_active=True, kind__in=['supplier', 'both'])
        }
        if len(suppliers_map) != len(all_supplier_ids):
            raise ValidationError({'supplier': '部分所选供应商不存在、已停用或不是供应商，请刷新后重试。'})

        agreed_by_sup = {}
        for sid, sup_obj in suppliers_map.items():
            agreed = terms(data, sup_obj)
            if agreed['payment_term'] != 'manual' and payment_due:
                raise ValidationError({'payment_due_date': '自动账期按实际收货计算，请清空指定付款日期。'})
            agreed_by_sup[sid] = agreed

        sorted_project_ids = sorted({pid for pid, _ in grouped})
        locked_projects = {
            p.pk: p for p in Project.objects.select_for_update().filter(pk__in=sorted_project_ids).order_by('pk')
        }
        if len(locked_projects) != len(sorted_project_ids):
            raise ValidationError({'lines': '部分项目不存在或已被删除，请刷新后重试。'})
        for pid in sorted_project_ids:
            require_project(user, locked_projects[pid], PURCHASERS)

        batch_ref = f'HB-{timezone.localdate().strftime("%Y%m%d")}-{key[:6].upper()}' if consolidate else ''
        if consolidate:
            note_text = f'[合单 {batch_ref}] {base_note}'.strip() if base_note else f'[合单 {batch_ref}]'
        else:
            note_text = base_note

        orders_out = []
        consolidated = {}
        grand_total = ZERO
        created_orders = []

        for pid, sid in sorted(grouped.keys()):
            project = locked_projects[pid]
            agreed = agreed_by_sup[sid]
            po_payload = {
                'project': pid,
                'supplier': sid,
                'due_date': due_date.isoformat(),
                'payment_term': agreed['payment_term'],
                'payment_days': agreed['payment_days'],
                'warranty_months': warranty_months,
                'note': note_text,
                'from_demand': True,
                'lines': grouped[(pid, sid)],
                **({'payment_due_date': payment_due.isoformat()} if payment_due else {}),
            }
            created = supply.build_purchase(user, project, po_payload)
            ids = [row['id'] for row in created.get('split', [created])]
            made = (
                PurchaseOrder.objects.filter(pk__in=ids)
                .select_related('project', 'supplier')
                .prefetch_related('lines__item')
            )
            created_orders.extend(made.order_by('pk'))
        for po in created_orders:
            po_total = supply.total(po)
            grand_total += po_total
            orders_out.append(
                {
                    'id': po.pk,
                    'code': po.code,
                    'kind_label': po.get_kind_display(),
                    'status': po.status,
                    'project': po.project_id,
                    'project_code': po.project.code,
                    'project_name': po.project.name,
                    'supplier': po.supplier_id,
                    'supplier_name': po.supplier.name,
                    'due_date': po.due_date.isoformat() if po.due_date else None,
                    'line_count': po.lines.count(),
                    'total_amount': f'{po_total:.2f}',
                }
            )
            if consolidate:
                for line in po.lines.all():
                    ckey = (line.item_id, price_text(line.unit_price))
                    bucket = consolidated.setdefault(
                        ckey,
                        {
                            'item': line.item_id,
                            'item_code': line.item.code,
                            'item_name': line.item.name,
                            'specification': line.item.specification,
                            'brand': line.item.brand,
                            'unit': line.item.unit,
                            'unit_price': price_text(line.unit_price),
                            'total_quantity': ZERO,
                            'subtotal': ZERO,
                            'projects': [],
                        },
                    )
                    bucket['total_quantity'] += line.quantity
                    bucket['subtotal'] += rounded(line.quantity * line.unit_price)
                    bucket['projects'].append(
                        {
                            'project_code': po.project.code,
                            'purchase_code': po.code,
                            'quantity': str(line.quantity),
                        }
                    )

        consolidated_out = [
            {
                **row,
                'total_quantity': str(row['total_quantity']),
                'subtotal': f'{row["subtotal"]:.2f}',
            }
            for row in sorted(consolidated.values(), key=lambda r: (r['item_code'], r['unit_price']))
        ]
        supplier_infos = [
            {
                'id': sup.pk,
                'code': sup.code,
                'name': sup.name,
                'contact': sup.contact,
                'phone': sup.phone,
            }
            for sup in sorted(suppliers_map.values(), key=lambda s: s.pk)
        ]
        return {
            'consolidated': consolidate,
            'batch_ref': batch_ref,
            'supplier': supplier_infos[0] if len(supplier_infos) == 1 else None,
            'suppliers': supplier_infos,
            'due_date': due_date.isoformat(),
            'order_count': len(orders_out),
            'grand_total': f'{grand_total:.2f}',
            'orders': orders_out,
            'consolidated_lines': consolidated_out,
        }

    return perform(
        actor=actor,
        key=key,
        operation='purchase.batch_create',
        payload=data,
        authorize=authorize,
        execute=execute,
    )
