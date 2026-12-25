"""通用委外收发：材料发给外协厂（喷涂、电镀、热处理、机加等）加工，回厂后按原成本入库，随时可查各供应商代管余额。"""

from decimal import Decimal

from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    ENGINEERS,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    WAREHOUSE,
    can_read_stock_value,
    require_project,
    require_role,
)

from ..models import Item, Partner, Project, Stock, StockMove
from . import buy_kinds
from .common import (
    ZERO,
    audit,
    fields,
    identity,
    location_value,
    lock_stocks,
    lookup,
    move_date,
    number,
    rounded,
    save,
    text,
)
from .inventory import take_value

KINDS = ('outsource_issue', 'outsource_return')
BALANCE_READERS = PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS


def _partner(data):
    partner = lookup(Partner, data.get('partner'), 'partner')
    if partner.kind == 'customer':
        raise ValidationError({'partner': '请选择供应商（外协加工厂）。'})
    return partner


def _project(user, data):
    if data.get('project') in (None, ''):
        return None
    project = get_object_or_404(Project.objects.select_for_update(), pk=identity(data.get('project'), 'project'))
    require_project(user, project, WAREHOUSE)
    if project.status in {'closed', 'cancelled'}:
        raise Conflict('关联项目已结项或取消，不能登记委外收发。')
    return project


def custody(partner_id, item_id):
    totals = StockMove.objects.filter(partner_id=partner_id, stock__item_id=item_id, kind__in=KINDS).aggregate(
        quantity=Sum('quantity'), value=Sum('value')
    )
    return -(totals['quantity'] or ZERO), -(totals['value'] or ZERO)


def issue(actor, key, data):
    def execute(user):
        fields(data, {'partner', 'stock', 'quantity', 'project', 'reason', 'remark', 'date'})
        partner = _partner(data)
        project = _project(user, data)
        source = lookup(Stock, data.get('stock'), 'stock')
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        reason = text(data, 'reason', default='') or f'委外发料：{partner.name}'
        stock = lock_stocks([source.item_id], source.location, user)[source.item_id]
        if qty > stock.quantity:
            raise Conflict(f'{stock.item.name}（{stock.location}）可用库存不足，当前 {stock.quantity}。')
        value = take_value(stock, qty)
        stock.quantity -= qty
        stock.value -= value
        save(stock, user)
        move = save(
            StockMove(
                stock=stock,
                project=project,
                partner=partner,
                kind='outsource_issue',
                quantity=-qty,
                value=-value,
                reason=reason,
                remark=text(data, 'remark', default='')[:500],
                received_date=move_date(data),
            ),
            user,
        )
        return audit(user, 'stock.outsource_issue', move, partner=partner.pk, quantity=str(qty))

    return perform(
        actor=actor,
        key=key,
        operation='stock.outsource_issue',
        payload=data,
        authorize=lambda user: require_role(user, WAREHOUSE),
        execute=execute,
    )


def return_material(actor, key, data):
    def execute(user):
        fields(data, {'partner', 'item', 'quantity', 'location', 'new_location', 'project', 'reason', 'remark', 'date'})
        partner = _partner(data)
        project = _project(user, data)
        item = lookup(Item, data.get('item'), 'item')
        location = location_value(data)
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        stock = lock_stocks([item.pk], location, user)[item.pk]
        held_qty, held_value = custody(partner.pk, item.pk)
        if qty > held_qty:
            raise Conflict(f'{item.name} 在 {partner.name} 处的代管余额只有 {held_qty}，回料数量超出。')
        value = held_value if qty == held_qty else rounded(held_value * qty / held_qty)
        stock.quantity += qty
        stock.value += value
        save(stock, user)
        move = save(
            StockMove(
                stock=stock,
                project=project,
                partner=partner,
                kind='outsource_return',
                quantity=qty,
                value=value,
                reason=text(data, 'reason', default='') or f'委外回料：{partner.name}',
                remark=text(data, 'remark', default='')[:500],
                received_date=move_date(data),
            ),
            user,
        )
        return audit(user, 'stock.outsource_return', move, partner=partner.pk, quantity=str(qty))

    return perform(
        actor=actor,
        key=key,
        operation='stock.outsource_return',
        payload=data,
        authorize=lambda user: require_role(user, WAREHOUSE),
        execute=execute,
    )


def balance(user, params):
    require_role(user, BALANCE_READERS)
    moves = StockMove.objects.filter(kind__in=KINDS)
    partner = params.get('partner')
    if partner:
        moves = moves.filter(partner_id=identity(partner, 'partner'))
    search = str(params.get('search') or '').strip()[:100]
    if search:
        moves = moves.filter(
            Q(partner__name__icontains=search)
            | Q(stock__item__code__icontains=search)
            | Q(stock__item__name__icontains=search)
        )
    rows = (
        moves.values(
            'partner_id',
            'partner__name',
            'stock__item_id',
            'stock__item__code',
            'stock__item__name',
            'stock__item__unit',
        )
        .annotate(
            net_qty=Sum('quantity'),
            net_val=Sum('value'),
            issued=Sum('quantity', filter=Q(kind='outsource_issue')),
            returned=Sum('quantity', filter=Q(kind='outsource_return')),
        )
        .order_by('partner__name', 'stock__item__code')
    )
    show_value = can_read_stock_value(user)
    own = buy_kinds.Viewer(user).own_items({row['stock__item_id'] for row in rows})
    results = []
    for row in rows:
        held = -(row['net_qty'] or ZERO)
        if held == ZERO and params.get('include_settled') not in {'true', '1'}:
            continue
        result = {
            'partner': row['partner_id'],
            'partner_name': row['partner__name'],
            'item': row['stock__item_id'],
            'item_code': row['stock__item__code'],
            'item_name': row['stock__item__name'],
            'unit': row['stock__item__unit'],
            'issued': str(-(row['issued'] or ZERO)),
            'returned': str(row['returned'] or ZERO),
            'held': str(held),
        }
        if show_value and row['stock__item_id'] in own:
            result['value'] = str(-(row['net_val'] or Decimal('0')))
        results.append(result)
    return {'count': len(results), 'results': results, 'value_visible': show_value}
