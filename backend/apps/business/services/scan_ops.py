"""仓库扫码极速作业解析服务（只读）：支持系统二维码 ERP|<编码>|<库位>、前缀码与纯编码解析。"""

from datetime import timedelta

from django.db.models import Max, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import (
    ENGINEERS,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    can_read_stock_value,
    has_role,
    projects_for,
    require_role,
)

from ..models import Item, Project, PurchaseOrder, Stock, StockMove
from . import buy_kinds
from .common import ZERO, average_price, price_text, rounded

SCAN_READERS = PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS
STALE_DAYS = 90


def parse_scan_code(raw):
    """解析扫码枪/摄像头扫入的原始字符串，返回 (hint_kind, code, location_hint)。"""
    text = str(raw or '').strip()
    if not text:
        raise ValidationError({'code': '请输入或扫入物料编码、二维码、采购单号、项目号或库位。'})
    if len(text) > 160:
        raise ValidationError({'code': '扫码内容过长，请确认扫描了正确的标签。'})

    if text.startswith('ERP|'):
        parts = text.split('|')
        code = (parts[1] if len(parts) > 1 else '').strip()
        loc = (parts[2] if len(parts) > 2 else '').strip()
        if not code:
            raise ValidationError({'code': '二维码标签缺少物料编码。'})
        return 'item', code, loc

    upper = text.upper()
    for prefix, kind in (('ITEM:', 'item'), ('PO:', 'purchase'), ('PRJ:', 'project'), ('LOC:', 'location')):
        if upper.startswith(prefix):
            body = text[len(prefix) :].strip()
            if not body:
                raise ValidationError({'code': '扫码内容不能为空。'})
            return kind, body, ''

    return 'auto', text, ''


def _serialize_stocks(stocks, *, show_value):
    stock_list = list(stocks)
    if not stock_list:
        return []
    stock_ids = [s.pk for s in stock_list]
    last_moves = dict(
        StockMove.objects.filter(stock_id__in=stock_ids)
        .values('stock_id')
        .annotate(last_at=Max('created_at'))
        .values_list('stock_id', 'last_at')
    )
    today = timezone.localdate()
    cutoff = today - timedelta(days=STALE_DAYS)
    rows = []
    for s in stock_list:
        last_dt = last_moves.get(s.pk) or s.updated_at or s.created_at
        last_day = timezone.localdate(last_dt) if last_dt else None
        stale_days = (today - last_day).days if last_day else 0
        row = {
            'stock': s.pk,
            'item': s.item_id,
            'item_code': s.item.code,
            'item_name': s.item.name,
            'specification': s.item.specification,
            'drawing_number': s.item.drawing_number,
            'brand': s.item.brand,
            'unit': s.item.unit,
            'part_type': s.item.part_type,
            'location': s.location,
            'quantity': str(s.quantity),
            'last_move_date': last_day.isoformat() if last_day else None,
            'stale_days': max(0, stale_days),
            'is_stale': bool(s.quantity > ZERO and last_day and last_day <= cutoff),
        }
        if show_value:
            unit_cost = average_price(s.value / s.quantity) if s.quantity > ZERO else ZERO
            row['unit_cost'] = price_text(unit_cost)
            row['stock_value'] = f'{rounded(s.value):.2f}'
        rows.append(row)
    return rows


def _item_payload(item, loc_hint, *, show_value):
    qs = Stock.objects.filter(item=item).select_related('item').order_by('location', 'pk')
    all_rows = _serialize_stocks(qs, show_value=show_value)
    if loc_hint:
        # 匹配的库位排在最前，方便扫码领料/查库优先命中标签上的库位。
        loc_lower = loc_hint.lower()
        all_rows.sort(key=lambda r: (r['location'].lower() != loc_lower, r['location'], r['stock']))
    total_qty = sum((s.quantity for s in qs), ZERO)
    payload = {
        'kind': 'item',
        'location_hint': loc_hint,
        'item': {
            'id': item.pk,
            'code': item.code,
            'name': item.name,
            'specification': item.specification,
            'drawing_number': item.drawing_number,
            'drawing_revision': item.drawing_revision,
            'brand': item.brand,
            'unit': item.unit,
            'part_type': item.part_type,
            'is_active': item.is_active,
        },
        'total_quantity': str(total_qty),
        'stocks': all_rows,
    }
    if show_value:
        total_val = sum((s.value for s in qs), ZERO)
        payload['total_value'] = f'{rounded(total_val):.2f}'
    return payload


def _purchase_payload(po):
    """返回采购单待收明细摘要，严格不含任何单价或合同金额。"""
    lines = []
    for line in po.lines.select_related('item').order_by('pk'):
        open_qty = max(
            ZERO,
            line.quantity
            + line.replace_quantity
            - line.received_quantity
            - line.cancelled_quantity
            - line.pending_quantity,
        )
        lines.append(
            {
                'line': line.pk,
                'item': line.item_id,
                'item_code': line.item.code,
                'item_name': line.item.name,
                'specification': line.item.specification,
                'drawing_number': line.item.drawing_number,
                'unit': line.item.unit,
                'quantity': str(line.quantity),
                'received_quantity': str(line.received_quantity),
                'pending_quantity': str(line.pending_quantity),
                'cancelled_quantity': str(line.cancelled_quantity),
                'open_quantity': str(open_qty),
                'revision_pending': bool(line.revision_pending),
            }
        )
    return {
        'kind': 'purchase',
        'purchase': {
            'id': po.pk,
            'code': po.code,
            'status': po.status,
            'project': po.project_id,
            'project_code': po.project.code if po.project_id else '',
            'project_name': po.project.name if po.project_id else '',
            'supplier_name': po.supplier.name if po.supplier_id else '',
            'due_date': po.due_date.isoformat() if po.due_date else None,
            'lines': lines,
        },
    }


def resolve_scan(user, raw_code):
    """统一扫码解析：识别物料/库位标签、采购单号、项目号或库位编码，严格遵守岗位范围与成本脱敏。"""
    require_role(user, SCAN_READERS)
    hint, code, loc_hint = parse_scan_code(raw_code)
    show_value = can_read_stock_value(user)

    if hint in {'auto', 'item'}:
        item = Item.objects.filter(code__iexact=code).first()
        if item is None and hint == 'auto':
            # 支持扫图号直接定位（仅当图号唯一匹配某物料时避免误命中）。
            matches = list(Item.objects.filter(drawing_number__iexact=code)[:2])
            if len(matches) == 1:
                item = matches[0]
        if item is not None:
            return {
                'query': str(raw_code).strip(),
                **_item_payload(item, loc_hint, show_value=show_value and buy_kinds.sees_item(user, item)),
            }
        if hint == 'item':
            return {
                'kind': 'unknown',
                'query': str(raw_code).strip(),
                'message': f'未找到编码为「{code}」的物料。',
            }

    if hint in {'auto', 'purchase'} and has_role(user, PURCHASE_READERS):
        allowed_projects = projects_for(user, Project.objects.all(), PURCHASE_READERS)
        po = (
            buy_kinds.scope(user, PurchaseOrder.objects.select_related('project', 'supplier'))
            .filter(code__iexact=code, project__in=allowed_projects)
            .first()
        )
        if po is not None:
            return {'query': str(raw_code).strip(), **_purchase_payload(po)}
        if hint == 'purchase':
            return {
                'kind': 'unknown',
                'query': str(raw_code).strip(),
                'message': f'未找到编号为「{code}」的可见采购单。',
            }

    if hint in {'auto', 'project'}:
        allowed_projects = projects_for(user, Project.objects.all(), SCAN_READERS)
        project = allowed_projects.filter(code__iexact=code).first()
        if project is not None:
            return {
                'kind': 'project',
                'query': str(raw_code).strip(),
                'project': {
                    'id': project.pk,
                    'code': project.code,
                    'name': project.name,
                    'status': project.status,
                    'due_date': project.due_date.isoformat() if project.due_date else None,
                },
            }
        if hint == 'project':
            return {
                'kind': 'unknown',
                'query': str(raw_code).strip(),
                'message': f'未找到编号为「{code}」的可见项目。',
            }

    if hint in {'auto', 'location'}:
        loc_stocks = (
            Stock.objects.filter(location__iexact=code, quantity__gt=ZERO)
            .select_related('item')
            .order_by('item__code', 'pk')
        )
        rows = _serialize_stocks(loc_stocks[:100], show_value=show_value)
        if rows:
            matched_location = rows[0]['location']
            return {
                'kind': 'location',
                'query': str(raw_code).strip(),
                'location': matched_location,
                'total_lines': loc_stocks.count(),
                'stocks': rows,
            }
        # 若该库位存在但库存全为 0，也如实返回空库位结果
        if Stock.objects.filter(Q(location__iexact=code)).exists():
            matched_location = Stock.objects.filter(location__iexact=code).values_list('location', flat=True).first()
            return {
                'kind': 'location',
                'query': str(raw_code).strip(),
                'location': matched_location,
                'total_lines': 0,
                'stocks': [],
            }

    return {
        'kind': 'unknown',
        'query': str(raw_code).strip(),
        'message': f'未找到与「{code}」匹配的物料、采购单、项目或库位。',
    }
