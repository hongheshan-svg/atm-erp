"""库存收发存汇总：按物料列出期初、本期收入、本期发出、期末，收入按来源、发出按去向分类。

借鉴复式库存的思路但不改库存结构：每条库存流水本身带正负号（收为正、发为负），按业务日期累加即得期初和期末；
收入、发出按流水类型归类，就是复式库存里「对方库位」（供应商、项目、盘点差异、报废……）的口径。
库位调拨在同一物料内一出一进、合计为零，不计入收发。业务日期取登记时填写的收货、领料等日期，没有填写的按登记日期。

平衡核对：全部流水按物料累计后应等于当前库存结存；不一致的物料数在 checks.mismatched 中返回，正常应为 0。
金额只对能看库存成本的岗位返回（见 can_read_stock_value），仓管只看数量。
"""

from datetime import date
from decimal import Decimal

from django.db.models import OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import MANAGERS, STOCK_VALUE_READERS, WAREHOUSE, can_read_stock_value, require_role

from ..models import Item, Stock, StockMove
from . import buy_kinds, tabular

ZERO = Decimal('0')
READERS = WAREHOUSE | STOCK_VALUE_READERS | MANAGERS
KINDS = dict(StockMove.Kind.choices)
INTERNAL = {StockMove.Kind.TRANSFER}


def period(params):
    today = timezone.localdate()
    try:
        start = date.fromisoformat(params.get('start')) if params.get('start') else today.replace(day=1)
        end = date.fromisoformat(params.get('end')) if params.get('end') else today
    except ValueError as exc:
        raise ValidationError({'start': '日期格式应为 YYYY-MM-DD。'}) from exc
    if start > end:
        raise ValidationError({'start': '开始日期不能晚于结束日期。'})
    if (end - start).days > 366 * 3:
        raise ValidationError({'start': '一次最多查询三年。'})
    return start, end


def moves():
    return StockMove.objects.annotate(day=Coalesce('received_date', TruncDate('created_at')))


def with_issued_on(slips):
    """领料单的业务日期 issued_on：同一张单的领料流水日期相同，取其中一条；没有填写的按登记当天。"""
    issued = StockMove.objects.filter(slip=OuterRef('pk'), kind='issue').order_by('pk').values('received_date')[:1]
    return slips.annotate(issued_on=Coalesce(Subquery(issued), TruncDate('created_at')))


def totals(queryset, *keys):
    return {
        tuple(row[key] for key in keys): (row['quantity'] or ZERO, row['value'] or ZERO)
        for row in queryset.values(*keys).annotate(quantity=Sum('quantity'), value=Sum('value'))
    }


def build(params, only=None):
    start, end = period(params)
    search = (params.get('search') or '').strip()
    items = Item.all_objects.all()
    if search:
        items = items.filter(Q(code__icontains=search) | Q(name__icontains=search) | Q(specification__icontains=search))
    item_filter = {'stock__item__in': items} if search else {}
    base = moves().filter(**item_filter)
    if only is not None:
        base = base.filter(stock__item__in=only)
    opening = totals(base.filter(day__lt=start), 'stock__item')
    closing = totals(base.filter(day__lte=end), 'stock__item')
    split = {}
    # 同一类型可能有正有负（如盘点、反审冲回），按每条流水的方向分开计入收入或发出。
    detailed = (
        base.filter(day__gte=start, day__lte=end)
        .exclude(kind__in=INTERNAL)
        .values('stock__item', 'kind')
        .annotate(
            in_quantity=Sum('quantity', filter=Q(quantity__gt=0)),
            in_value=Sum('value', filter=Q(quantity__gt=0)),
            out_quantity=Sum('quantity', filter=Q(quantity__lt=0)),
            out_value=Sum('value', filter=Q(quantity__lt=0)),
            value_only=Sum('value', filter=Q(quantity=0)),
        )
    )
    for row in detailed:
        bucket = split.setdefault(row['stock__item'], {})
        kind = row['kind']
        if row['in_quantity']:
            entry = bucket.setdefault(('in', kind), [ZERO, ZERO])
            entry[0] += row['in_quantity']
            entry[1] += row['in_value'] or ZERO
        if row['out_quantity']:
            entry = bucket.setdefault(('out', kind), [ZERO, ZERO])
            entry[0] -= row['out_quantity']
            entry[1] -= row['out_value'] or ZERO
        if row['value_only']:
            # 只调金额不动数量的流水（如成本调整）：按金额方向计入收入或发出金额。
            side = 'in' if row['value_only'] > 0 else 'out'
            entry = bucket.setdefault((side, kind), [ZERO, ZERO])
            entry[1] += abs(row['value_only'])
    item_ids = {key[0] for key in opening} | {key[0] for key in closing} | set(split)
    names = {item.pk: item for item in Item.all_objects.filter(pk__in=item_ids)}
    rows = []
    by_kind = {}
    for item_id in item_ids:
        open_q, open_v = opening.get((item_id,), (ZERO, ZERO))
        close_q, close_v = closing.get((item_id,), (ZERO, ZERO))
        bucket = split.get(item_id, {})
        in_q = sum((v[0] for (side, _), v in bucket.items() if side == 'in'), ZERO)
        in_v = sum((v[1] for (side, _), v in bucket.items() if side == 'in'), ZERO)
        out_q = sum((v[0] for (side, _), v in bucket.items() if side == 'out'), ZERO)
        out_v = sum((v[1] for (side, _), v in bucket.items() if side == 'out'), ZERO)
        if not any((open_q, open_v, close_q, close_v, in_q, in_v, out_q, out_v)):
            continue
        for (side, kind), (quantity, value) in bucket.items():
            total = by_kind.setdefault((side, kind), [ZERO, ZERO])
            total[0] += quantity
            total[1] += value
        item = names[item_id]
        rows.append(
            {
                'item': item_id,
                'item_code': item.code,
                'item_name': item.name,
                'specification': item.specification,
                'unit': item.unit,
                'opening_quantity': open_q,
                'opening_value': open_v,
                'in_quantity': in_q,
                'in_value': in_v,
                'out_quantity': out_q,
                'out_value': out_v,
                'closing_quantity': close_q,
                'closing_value': close_v,
                'in_detail': {KINDS.get(kind, kind): str(v[0]) for (side, kind), v in bucket.items() if side == 'in'},
                'out_detail': {KINDS.get(kind, kind): str(v[0]) for (side, kind), v in bucket.items() if side == 'out'},
            }
        )
    rows.sort(key=lambda row: row['item_code'])
    return start, end, rows, by_kind


def checks():
    """全部流水累计与当前库存结存逐物料比对，返回不一致的物料数（正常为 0）。"""
    ledger = totals(moves(), 'stock__item')
    stocks = {
        row['item']: (row['quantity'] or ZERO, row['value'] or ZERO)
        for row in Stock.objects.values('item').annotate(quantity=Sum('quantity'), value=Sum('value'))
    }
    mismatched = [
        item_id
        for item_id in set(stocks) | {key[0] for key in ledger}
        if ledger.get((item_id,), (ZERO, ZERO))[0] != stocks.get(item_id, (ZERO, ZERO))[0]
    ]
    return {'mismatched': len(mismatched)}


def money_text(value, visible):
    return str(value.quantize(Decimal('0.01'))) if visible else None


def summary(user, params):
    require_role(user, READERS)
    visible = can_read_stock_value(user)
    start, end, rows, by_kind = build(params)
    own = buy_kinds.Viewer(user).own_items({row['item'] for row in rows})
    if len(own) < len(rows):
        # 只管一类的采购员：另一类物料只看数量，合计和构成也只算自己这一类。
        by_kind = build(params, own)[3]
    totals_row = {
        key: sum((row[key] for row in rows if row['item'] in own), ZERO)
        for key in (
            'opening_value',
            'in_value',
            'out_value',
            'closing_value',
        )
    }
    flows = [
        {
            'side': side,
            'kind': kind,
            'label': KINDS.get(kind, kind),
            'value': money_text(value, visible),
        }
        for (side, kind), (_, value) in sorted(by_kind.items(), key=lambda pair: (pair[0][0] != 'in', pair[0][1]))
    ]
    result_rows = []
    for row in rows:
        shown = {**row}
        for key in ('opening_value', 'in_value', 'out_value', 'closing_value'):
            shown[key] = money_text(row[key], visible and row['item'] in own)
        for key in ('opening_quantity', 'in_quantity', 'out_quantity', 'closing_quantity'):
            shown[key] = str(row[key])
        result_rows.append(shown)
    balanced = (
        totals_row['opening_value'] + totals_row['in_value'] - totals_row['out_value'] == totals_row['closing_value']
    )
    return {
        'start': start.isoformat(),
        'end': end.isoformat(),
        'value_visible': visible,
        'rows': result_rows,
        'totals': {key: money_text(value, visible) for key, value in totals_row.items()},
        'flows': flows,
        'balanced': balanced,
        'checks': checks(),
    }


EXPORT_COLUMNS = [
    ('物料编码', 'item_code'),
    ('物料名称', 'item_name'),
    ('规格', 'specification'),
    ('单位', 'unit'),
    ('期初数量', 'opening_quantity'),
    ('期初金额', 'opening_value'),
    ('本期收入数量', 'in_quantity'),
    ('本期收入金额', 'in_value'),
    ('本期发出数量', 'out_quantity'),
    ('本期发出金额', 'out_value'),
    ('期末数量', 'closing_quantity'),
    ('期末金额', 'closing_value'),
    ('收入构成', 'in_detail'),
    ('发出构成', 'out_detail'),
]


def export(user, params, file_format):
    data = summary(user, params)
    tabular.check_export_size(len(data['rows']))
    columns = [column for column in EXPORT_COLUMNS if data['value_visible'] or not column[1].endswith('_value')]
    describe = lambda detail: '；'.join(f'{label} {quantity}' for label, quantity in detail.items())  # noqa: E731
    body = [[describe(row[key]) if key.endswith('_detail') else row[key] for _, key in columns] for row in data['rows']]
    numeric = {index for index, (_, key) in enumerate(columns) if key.endswith(('_quantity', '_value'))}
    return tabular.document(
        f'stock-summary-{data["start"]}-{data["end"]}',
        [label for label, _ in columns],
        body,
        file_format,
        numeric=numeric,
    )
