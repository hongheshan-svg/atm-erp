"""库存补货参数：每月按实际到货天数和领用量重算采购周期、安全库存；变化小的直接改，变化大的列出来等人确认。"""

import math
from datetime import timedelta
from decimal import Decimal

from django.db.models import Min
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import PURCHASERS

from ...models import Item, PurchaseLine, StockMove
from ..common import ZERO
from ..masterdata import masterdata
from .base import Option, Rule, child_key, note, options_of, reason_of, recorded, sweep

SAMPLES = 3  # 至少到过几次货、领过几次料才算
RECENT = 10  # 采购周期只看最近几次
USAGE_DAYS = 180
SPARE = Decimal('1.5')  # 安全库存 = 日均用量 × 采购周期 × 1.5
LISTED = 50
LABELS = {'lead_days': '采购周期（天）', 'safety_stock': '安全库存'}


def lead_days(today):
    """{物料: 天数}：最近几次从下单到第一次收货，取八成到货都赶得上的天数。"""
    history = {}
    rows = (
        PurchaseLine.objects.filter(
            purchase__is_deleted=False,
            purchase__status__in=['partial', 'received'],
            purchase__order_date__gte=today - timedelta(days=730),
            stockmove__kind='receipt',
        )
        .annotate(arrived=Min('stockmove__received_date'))
        .order_by('-purchase__order_date', '-pk')
        .values_list('item_id', 'purchase__order_date', 'arrived')
    )
    for item, ordered, arrived in rows:
        if arrived and arrived >= ordered:
            history.setdefault(item, []).append((arrived - ordered).days)
    result = {}
    for item, days in history.items():
        days = sorted(days[:RECENT])
        if len(days) >= SAMPLES:
            result[item] = min(365, max(1, days[math.ceil(len(days) * 0.8) - 1]))
    return result


def daily_usage(today):
    """{物料: 日均净领用}；领过至少几次、用过至少 30 天才算。"""
    start = today - timedelta(days=USAGE_DAYS)
    used, times, first = {}, {}, {}
    for item, kind, quantity, at in StockMove.objects.filter(
        kind__in=['issue', 'return'], created_at__date__gte=start
    ).values_list('stock__item_id', 'kind', 'quantity', 'created_at'):
        used[item] = used.get(item, ZERO) - quantity
        times[item] = times.get(item, 0) + (kind == 'issue')
        day = timezone.localdate(at)
        first[item] = min(first.get(item, day), day)
    return {
        item: total / max(30, (today - first[item]).days)
        for item, total in used.items()
        if total > 0 and times[item] >= SAMPLES
    }


def _small(before, after, percent):
    return before > 0 and abs(after - before) * 100 <= before * percent


def proposals(today):
    """[(物料, 字段, 现在, 建议)]。没设过安全库存的物料不建议备库，那是要不要备的决定。"""
    leads, usage = lead_days(today), daily_usage(today)
    for item in Item.objects.filter(pk__in={*leads, *usage}, is_active=True).order_by('code'):
        days = leads.get(item.pk)
        if days and days != item.lead_days:
            yield item, 'lead_days', Decimal(item.lead_days), Decimal(days)
        lead = days or item.lead_days
        if item.safety_stock > 0 and item.pk in usage and lead:
            stock = Decimal(math.ceil(usage[item.pk] * lead * SPARE))
            if stock != item.safety_stock:
                yield item, 'safety_stock', item.safety_stock, stock


def _text(value):
    return format(value.normalize(), 'f')


def _value(field, value):
    return int(Decimal(value)) if field == 'lead_days' else str(value)


def run(setting):
    today = timezone.localdate()
    month = f'{today:%Y-%m}'
    if recorded(setting.name, f'stock:{month}'):
        return
    percent, changed, large = options_of(setting, RULE)['percent'], [], []
    for item, field, before, after in proposals(today):
        label = f'{item.code} {item.name} {LABELS[field]}'
        if _small(before, after, percent):
            try:
                masterdata(
                    setting.actor,
                    child_key('stock', month, item.pk, field),
                    Item,
                    {field: _value(field, after)},
                    item.pk,
                )
            except Exception as exc:
                reason_of(exc)
            else:
                changed.append(f'{label} {_text(before)} → {_text(after)}')
                continue
        large.append({'id': item.pk, 'field': field, 'label': label, 'before': _text(before), 'after': _text(after)})
    detail = f'直接改了 {len(changed)} 项' + (f'：{"；".join(changed[:20])}' if changed else '')
    detail += f'{"；其余见操作审计" if len(changed) > 20 else ""}。'
    note(setting, f'stock:{month}', f'{month} 补货参数', detail, done=True, link='/masterdata?section=items')
    sweep(setting, [f'large:{month}'])
    if large:
        more = f'，先列 {LISTED} 项' if len(large) > LISTED else ''
        note(
            setting,
            f'large:{month}',
            f'{month} 有 {len(large)} 项补货参数变化较大',
            f'超过 {percent}% 或以前没填过{more}。核对后点“全部采用”，个别不对的到物料里改。',
            done=False,
            link='/masterdata?section=items',
            data={'proposal': large[:LISTED]},
        )


def apply(user, record, key):
    rows = record.data.get('proposal') or []
    if not rows:
        raise ValidationError('没有要采用的参数。')
    for row in rows:
        item = Item.objects.filter(pk=row['id'], is_active=True).first()
        if item is None or _text(Decimal(getattr(item, row['field']))) != row['before']:
            raise Conflict(f'{row["label"]}已经改过，请到物料里核对。')
        masterdata(
            user,
            child_key(key, row['id'], row['field']),
            Item,
            {row['field']: _value(row['field'], row['after'])},
            item.pk,
        )
    return f'已采用 {len(rows)} 项参数。'


RULE = Rule(
    name='stock',
    label='补货参数自动更新',
    brief='每月按实际到货和领用，更新采购周期和安全库存',
    about='每月一次，按最近几次实际到货天数重算采购周期，按近 180 天领用量重算安全库存（日均用量 × 采购周期 × 1.5）。变化在下面的幅度以内直接改，超过的、以前没填过采购周期的列出来等人确认。没设安全库存的物料不会自动开始备库。',
    actor_label='以谁的名义修改',
    roles=frozenset(PURCHASERS),
    run=run,
    apply=apply,
    apply_label='全部采用',
    options={'percent': Option('变化多少以内直接改（%）', 'percent', 30)},
)
