"""仓库作业增强：库位间调拨（保持精确加权平均成本）与批量库位盘点单（快照 -> 实盘 -> 差异审阅 -> 原子过账）。"""

from uuid import uuid4

from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    BUSINESS_MANAGERS,
    BUSINESS_STOCKTAKE_APPROVERS,
    ENGINEERS,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    WAREHOUSE,
    has_role,
    require_role,
)

from ..models import Stock, StockMove, StocktakeBatch, StocktakeLine
from .common import (
    ZERO,
    audit,
    fields,
    identity,
    location_value,
    lock_items,
    lookup,
    move_date,
    number,
    purchase_price,
    rounded,
    save,
    text,
)
from .inventory import take_value
from .procurement_rules import require_stock_review, stock_reviewing

STOCKTAKE_READERS = PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS
STOCKTAKE_APPROVERS = BUSINESS_STOCKTAKE_APPROVERS


def transfer(actor, key, data):
    """同物料库位间原子调拨：按源库位加权平均成本等额转出与转入，净成本与全仓总数不变。"""

    def execute(user):
        fields(data, {'stock', 'quantity', 'target_location', 'new_location', 'reason', 'date'})
        moved_on = move_date(data)
        source_ref = lookup(Stock, data.get('stock'), 'stock')
        target_location = location_value(
            {'location': data.get('target_location', ''), 'new_location': data.get('new_location', False)}
        )
        if target_location == source_ref.location:
            raise ValidationError({'target_location': '目标库位不能与源库位相同。'})
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        reason = text(data, 'reason', default='') or f'库位调拨：{source_ref.location} → {target_location}'

        lock_items([source_ref.item_id])
        target_obj, _ = Stock.objects.get_or_create(
            item_id=source_ref.item_id,
            location=target_location,
            defaults={'created_by': user, 'updated_by': user},
        )
        # 按主键升序锁两个库位行，避免反向并发调拨死锁。
        locked = {
            s.pk: s
            for s in Stock.objects.select_for_update().filter(pk__in=[source_ref.pk, target_obj.pk]).order_by('pk')
        }
        src = locked[source_ref.pk]
        dst = locked[target_obj.pk]
        if qty > src.quantity:
            raise Conflict(f'{src.item.name}（{src.location}）可用库存不足，当前 {src.quantity}。')
        val = take_value(src, qty)
        src.quantity -= qty
        src.value -= val
        dst.quantity += qty
        dst.value += val
        save(src, user)
        save(dst, user)
        out_move = save(
            StockMove(
                stock=src,
                kind='transfer',
                quantity=-qty,
                value=-val,
                reason=reason,
                remark=f'调出至 {dst.location}',
                received_date=moved_on,
            ),
            user,
        )
        in_move = save(
            StockMove(
                stock=dst,
                source=out_move,
                kind='transfer',
                quantity=qty,
                value=val,
                reason=reason,
                remark=f'由 {src.location} 调入',
                received_date=moved_on,
            ),
            user,
        )
        return {
            **audit(
                user, 'stock.transfer', out_move, target_stock=dst.pk, target_location=dst.location, quantity=str(qty)
            ),
            'in_move': in_move.pk,
            'target_stock': dst.pk,
        }

    return perform(
        actor=actor,
        key=key,
        operation='stock.transfer',
        payload=data,
        authorize=lambda user: require_role(user, WAREHOUSE),
        execute=execute,
    )


def _serialize_batch(batch):
    return {
        'id': batch.pk,
        'code': batch.code,
        'location': batch.location,
        'status': batch.status,
        'status_label': batch.get_status_display(),
        'note': batch.note,
        'line_count': getattr(batch, 'line_count', None) if hasattr(batch, 'line_count') else batch.lines.count(),
        'variance_count': getattr(batch, 'variance_count', None)
        if hasattr(batch, 'variance_count')
        else batch.lines.exclude(variance_quantity=ZERO).count(),
        'created_by_name': (batch.created_by.display_name or batch.created_by.username) if batch.created_by else '',
        'approved_by_name': (batch.approved_by.display_name or batch.approved_by.username) if batch.approved_by else '',
        'approved_at': batch.approved_at,
        'cancel_reason': batch.cancel_reason,
        'created_at': batch.created_at,
    }


def list_stocktakes(user, params):
    require_role(user, STOCKTAKE_READERS)
    qs = (
        StocktakeBatch.objects.select_related('created_by', 'approved_by')
        .annotate(
            line_count=Count('lines', filter=Q(lines__is_deleted=False), distinct=True),
            variance_count=Count(
                'lines', filter=Q(lines__is_deleted=False) & ~Q(lines__variance_quantity=ZERO), distinct=True
            ),
        )
        .order_by('-id')
    )
    status = str(params.get('status') or '').strip()
    if status:
        qs = qs.filter(status=status)
    rows = [_serialize_batch(b) for b in qs[:100]]
    return {'count': len(rows), 'results': rows}


def create_stocktake(actor, key, data):
    def execute(user):
        fields(data, {'location', 'note', 'include_zero'})
        loc = text(data, 'location', default='', maximum=80)
        note = text(data, 'note', default='', maximum=500)
        include_zero = data.get('include_zero', False)
        if not isinstance(include_zero, bool):
            raise ValidationError({'include_zero': '必须为布尔值。'})
        stocks_qs = Stock.objects.select_related('item').order_by('location', 'item__code', 'pk')
        if loc:
            stocks_qs = stocks_qs.filter(location=loc)
        if not include_zero:
            stocks_qs = stocks_qs.filter(quantity__gt=0)
        stocks = list(stocks_qs[:1000])
        if not stocks:
            raise Conflict('当前筛选范围内没有可盘点的库存行。')
        code = f'PD{timezone.localdate().strftime("%Y%m%d")}-{uuid4().hex[:6].upper()}'
        batch = save(StocktakeBatch(code=code, location=loc, note=note), user)
        for stock in stocks:
            save(
                StocktakeLine(
                    batch=batch,
                    stock=stock,
                    book_quantity=stock.quantity,
                    counted_quantity=stock.quantity,
                    variance_quantity=ZERO,
                ),
                user,
            )
        return {**audit(user, 'stocktake.create', batch, lines=len(stocks)), 'code': batch.code, 'lines': len(stocks)}

    return perform(
        actor=actor,
        key=key,
        operation='stocktake.create',
        payload=data,
        authorize=lambda user: require_role(user, WAREHOUSE),
        execute=execute,
    )


def stocktake_detail(user, batch_id):
    require_role(user, STOCKTAKE_READERS)
    batch = get_object_or_404(StocktakeBatch.objects.select_related('created_by', 'approved_by'), pk=identity(batch_id))
    lines = [
        {
            'id': line.pk,
            'stock': line.stock_id,
            'item': line.stock.item_id,
            'item_code': line.stock.item.code,
            'item_name': line.stock.item.name,
            'specification': line.stock.item.specification,
            'unit': line.stock.item.unit,
            'location': line.stock.location,
            'book_quantity': str(line.book_quantity),
            'current_quantity': str(line.stock.quantity),
            'counted_quantity': str(line.counted_quantity) if line.counted_quantity is not None else '',
            'variance_quantity': str(line.variance_quantity),
            'note': line.note,
        }
        for line in batch.lines.select_related('stock__item').order_by('stock__location', 'stock__item__code', 'pk')
    ]
    return {**_serialize_batch(batch), 'lines': lines}


def submit_stocktake(actor, key, batch_id, data):
    def execute(user):
        fields(data, {'lines', 'note'})
        batch = get_object_or_404(StocktakeBatch.objects.select_for_update(), pk=identity(batch_id))
        if batch.status not in {'draft', 'submitted'}:
            raise Conflict('盘点单已审核或取消，不能再修改实盘数。')
        raw_lines = data.get('lines')
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ValidationError({'lines': '请提交实盘明细列表。'})
        line_map = {line.pk: line for line in batch.lines.select_for_update(of=('self',)).select_related('stock')}
        for idx, row in enumerate(raw_lines):
            if not isinstance(row, dict):
                raise ValidationError({'lines': {idx: '明细行格式无效。'}})
            fields(row, {'line', 'counted_quantity', 'note'})
            line_id = identity(row.get('line'), 'line')
            line = line_map.get(line_id)
            if line is None:
                raise ValidationError({'lines': {idx: '盘点行不属于该盘点单。'}})
            counted = number(row.get('counted_quantity'), 'counted_quantity', 3)
            line.counted_quantity = counted
            line.variance_quantity = counted - line.book_quantity
            if 'note' in row:
                line.note = text(row, 'note', default='', maximum=300)
            save(line, user)
        if 'note' in data:
            batch.note = text(data, 'note', default='', maximum=500)
        batch.status = StocktakeBatch.Status.SUBMITTED
        save(batch, user)
        return audit(user, 'stocktake.submit', batch, lines=len(raw_lines))

    return perform(
        actor=actor,
        key=key,
        operation='stocktake.submit',
        payload={'batch': batch_id, 'data': data},
        authorize=lambda user: require_role(user, WAREHOUSE),
        execute=execute,
    )


def approve_stocktake(actor, key, batch_id, data):
    def execute(user):
        fields(data, {'reason', 'unit_costs'})
        batch = get_object_or_404(StocktakeBatch.objects.select_for_update(), pk=identity(batch_id))
        if batch.status != StocktakeBatch.Status.SUBMITTED:
            raise Conflict('仅待审核过账的盘点单可以审核过账。')
        reason = text(data, 'reason', default='') or f'批量盘点过账 {batch.code}'
        unit_costs = data.get('unit_costs') or {}
        if not isinstance(unit_costs, dict):
            raise ValidationError({'unit_costs': '零库存盘盈单价映射格式无效。'})

        lines = list(
            batch.lines.select_for_update(of=('self',)).select_related('stock__item').order_by('stock__item_id', 'pk')
        )
        item_ids = sorted({line.stock.item_id for line in lines})
        lock_items(item_ids)
        stocks = {
            s.pk: s
            for s in Stock.objects.select_for_update().filter(pk__in=[line.stock_id for line in lines]).order_by('pk')
        }
        if stock_reviewing() and batch.created_by_id == user.pk:
            raise PermissionDenied('盘点人不能审核自己的盘点单，请由其他仓管或经理审核。')
        adjusted, changed = 0, ZERO
        for line in lines:
            if line.counted_quantity is None:
                raise Conflict(f'物料 {line.stock.item.code} 尚未录入实盘数。')
            stock = stocks[line.stock_id]
            if stock.quantity != line.book_quantity:
                raise Conflict(
                    f'物料 {stock.item.code}（{stock.location}）在盘点期间库存已变化（账面 {line.book_quantity} → 当前 {stock.quantity}），请取消重开或单独盘点。'
                )
            qty = line.counted_quantity
            delta_qty = qty - stock.quantity
            line.variance_quantity = delta_qty
            if delta_qty == ZERO:
                continue
            if stock.quantity == ZERO and qty > ZERO:
                if not has_role(user, BUSINESS_MANAGERS):
                    raise PermissionDenied('盘点包含零库存盘盈，需由经理或总经理填写单位成本后过账。')
                raw_cost = unit_costs.get(str(line.pk))
                if raw_cost in (None, ''):
                    raise ValidationError({'unit_costs': f'请为零库存盘盈物料 {stock.item.code} 提供单位成本。'})
                new_value = rounded(qty * purchase_price(raw_cost, 'unit_cost'))
            else:
                new_value = rounded(stock.value * qty / stock.quantity) if stock.quantity else ZERO
            delta_val = new_value - stock.value
            changed += abs(delta_val)
            stock.quantity = qty
            stock.value = new_value
            save(stock, user)
            save(
                StockMove(
                    stock=stock,
                    kind='count',
                    quantity=delta_qty,
                    value=delta_val,
                    reason=f'{reason}{f"：{line.note}" if line.note else ""}'[:500],
                ),
                user,
            )
            save(line, user)
            adjusted += 1

        require_stock_review(user, changed, '本次盘点')
        batch.status = StocktakeBatch.Status.APPROVED
        batch.approved_by = user
        batch.approved_at = timezone.now()
        save(batch, user)
        return {**audit(user, 'stocktake.approve', batch, adjusted=adjusted, reason=reason), 'adjusted': adjusted}

    return perform(
        actor=actor,
        key=key,
        operation='stocktake.approve',
        payload={'batch': batch_id, 'data': data},
        authorize=lambda user: require_role(user, STOCKTAKE_APPROVERS),
        execute=execute,
    )


def cancel_stocktake(actor, key, batch_id, data):
    def execute(user):
        fields(data, {'reason'})
        batch = get_object_or_404(StocktakeBatch.objects.select_for_update(), pk=identity(batch_id))
        if batch.status not in {'draft', 'submitted'}:
            raise Conflict('仅未过账的盘点单可以取消。')
        batch.status = StocktakeBatch.Status.CANCELLED
        batch.cancel_reason = text(data, 'reason')
        save(batch, user)
        return audit(user, 'stocktake.cancel', batch, reason=batch.cancel_reason)

    return perform(
        actor=actor,
        key=key,
        operation='stocktake.cancel',
        payload={'batch': batch_id, 'data': data},
        authorize=lambda user: require_role(user, WAREHOUSE),
        execute=execute,
    )
