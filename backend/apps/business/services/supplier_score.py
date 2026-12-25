"""供应商评分卡：用已有的收货、退货、质保和采购单价自动打分，不需要人工录入。

- 交期（40 分）：收货批次按「实际收货日 ≤ 明细承诺交期（无则采购单交期）」计准时率。
- 质量（40 分）：100% − 退货率（采购退货数量 / 收货数量）− 每批次质保问题率，最低 0。
- 价格（20 分）：本供应商各物料单价与同期全部供应商同物料加权均价之比（价格指数，100 为持平），
  指数 ≤ 100 满分，每高 1 点扣 1 分，最低 0；没有可比物料时按满分的一半计。
总分 ≥ 85 为 A，≥ 70 为 B，≥ 60 为 C，其余为 D；收货少于 3 批时只给参考分，不评级。
"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import F, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import PURCHASE_MONEY_READERS, require_role

from ..models import Partner, PurchaseLine, PurchaseWarranty, StockMove
from . import buy_kinds
from .common import ZERO

MIN_BATCHES = 3
ACTIVE = ['approved', 'partial', 'received']


def window(params):
    try:
        months = int(params.get('months') or 12)
    except (TypeError, ValueError) as exc:
        raise ValidationError({'months': '请输入月数。'}) from exc
    if not 1 <= months <= 36:
        raise ValidationError({'months': '统计月数须在 1 到 36 之间。'})
    return months, timezone.localdate() - timedelta(days=months * 31)


def grade(score, batches):
    if batches < MIN_BATCHES:
        return ''
    return 'A' if score >= 85 else 'B' if score >= 70 else 'C' if score >= 60 else 'D'


def pct(value):
    return None if value is None else str(Decimal(value).quantize(Decimal('0.1')))


def scores(supplier_ids=None, *, since, kind=None):
    """kind 有值时只算这一类采购。"""
    receipts = StockMove.objects.filter(kind='receipt', received_date__gte=since, purchase_line__isnull=False)
    if kind:
        receipts = receipts.filter(purchase_line__purchase__kind=kind)
    if supplier_ids is not None:
        receipts = receipts.filter(purchase_line__purchase__supplier_id__in=supplier_ids)
    receipts = receipts.annotate(
        supplier=F('purchase_line__purchase__supplier_id'),
        promised=Coalesce('purchase_line__due_date', 'purchase_line__purchase__due_date'),
    ).values('pk', 'supplier', 'quantity', 'received_date', 'promised')
    stats = {}
    for row in receipts:
        current = stats.setdefault(
            row['supplier'],
            {'batches': 0, 'on_time': 0, 'received': ZERO, 'returned': ZERO, 'warranty': 0, 'late_days': 0},
        )
        current['batches'] += 1
        current['received'] += row['quantity']
        if row['promised'] is None or row['received_date'] <= row['promised']:
            current['on_time'] += 1
        else:
            current['late_days'] += (row['received_date'] - row['promised']).days
    returns = StockMove.objects.annotate(day=Coalesce('received_date', TruncDate('created_at'))).filter(
        kind='purchase_return', day__gte=since, source__purchase_line__isnull=False
    )
    if kind:
        returns = returns.filter(source__purchase_line__purchase__kind=kind)
    if supplier_ids is not None:
        returns = returns.filter(source__purchase_line__purchase__supplier_id__in=supplier_ids)
    for row in returns.values(supplier=F('source__purchase_line__purchase__supplier_id')).annotate(
        total=Sum('quantity')
    ):
        if row['supplier'] in stats:
            stats[row['supplier']]['returned'] += -row['total']
    warranties = PurchaseWarranty.objects.filter(date__gte=since, receipt__purchase_line__isnull=False)
    if kind:
        warranties = warranties.filter(receipt__purchase_line__purchase__kind=kind)
    if supplier_ids is not None:
        warranties = warranties.filter(receipt__purchase_line__purchase__supplier_id__in=supplier_ids)
    for row in warranties.values(supplier=F('receipt__purchase_line__purchase__supplier_id')):
        if row['supplier'] in stats:
            stats[row['supplier']]['warranty'] += 1
    prices = price_index(supplier_ids, since=since, kind=kind)
    result = {}
    for supplier, row in stats.items():
        on_time = Decimal(row['on_time']) / row['batches'] * 100
        return_rate = row['returned'] / row['received'] * 100 if row['received'] > ZERO else ZERO
        warranty_rate = Decimal(row['warranty']) / row['batches'] * 100
        quality = max(ZERO, Decimal(100) - return_rate - warranty_rate)
        index = prices.get(supplier)
        price_score = Decimal(10) if index is None else max(ZERO, Decimal(20) - max(ZERO, index - 100))
        total = on_time * Decimal('0.4') + quality * Decimal('0.4') + price_score
        result[supplier] = {
            'batches': row['batches'],
            'on_time_rate': pct(on_time),
            'average_late_days': pct(Decimal(row['late_days']) / (row['batches'] - row['on_time']))
            if row['batches'] > row['on_time']
            else '0.0',
            'return_rate': pct(return_rate),
            'warranty_cases': row['warranty'],
            'quality_rate': pct(quality),
            'price_index': pct(index),
            'score': pct(total),
            'grade': grade(total, row['batches']),
        }
    return result


def price_index(supplier_ids, *, since, kind=None):
    """{供应商: 价格指数}：按数量加权，同物料至少两家供应商有成交时才可比。"""
    lines = list(
        PurchaseLine.objects.filter(
            purchase__status__in=ACTIVE, purchase__order_date__gte=since, **({'purchase__kind': kind} if kind else {})
        ).values('item_id', 'unit_price', 'quantity', supplier=F('purchase__supplier_id'))
    )
    by_item = {}
    for line in lines:
        by_item.setdefault(line['item_id'], []).append(line)
    paid, benchmark = {}, {}
    for rows in by_item.values():
        if len({row['supplier'] for row in rows}) < 2:
            continue
        quantity = sum((row['quantity'] for row in rows), ZERO)
        average = sum((row['unit_price'] * row['quantity'] for row in rows), ZERO) / quantity
        for row in rows:
            if supplier_ids is not None and row['supplier'] not in supplier_ids:
                continue
            paid[row['supplier']] = paid.get(row['supplier'], ZERO) + row['unit_price'] * row['quantity']
            benchmark[row['supplier']] = benchmark.get(row['supplier'], ZERO) + average * row['quantity']
    return {key: paid[key] / benchmark[key] * 100 for key in paid if benchmark[key] > ZERO}


def scorecard(user, params):
    require_role(user, PURCHASE_MONEY_READERS)
    months, since = window(params)
    rows = scores(since=since, kind=buy_kinds.limited(user))
    suppliers = {
        row['pk']: row for row in Partner.objects.filter(pk__in=rows).values('pk', 'code', 'name').order_by('code')
    }
    result = [
        {'supplier': pk, 'code': info['code'], 'name': info['name'], **rows[pk]} for pk, info in suppliers.items()
    ]
    result.sort(key=lambda row: (row['grade'] == '', -Decimal(row['score'])))
    return {'months': months, 'since': since.isoformat(), 'min_batches': MIN_BATCHES, 'results': result}


def supplier_grades(supplier_ids, kind=None):
    """给询价比价等界面用的简要评级：{供应商: {'grade', 'score', 'on_time_rate'}}，按近 12 个月计。"""
    rows = scores(set(supplier_ids), since=timezone.localdate() - timedelta(days=372), kind=kind)
    return {key: {k: row[k] for k in ('grade', 'score', 'on_time_rate', 'batches')} for key, row in rows.items()}
