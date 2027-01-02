"""送货单收货：对上采购单出卡片；有几张单让本人点，数量不对回一句实收数，不用登录系统。"""

import hashlib
import re
import unicodedata
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.core.permissions import WAREHOUSE, has_role

from ...models import PurchaseLine, PurchaseOrder, Stock, StockMove
from .. import buy_kinds, paper_reading, supply
from ..common import DEFAULT_LOCATION, location_value
from ..paper_reading import _key, _remaining
from .items import offer, register

LINK = '/inventory?section=receipts'
MANUAL = '，请到“库存 → 待收货”里手工收货。'
HOW = '请回复行号和实收数，例如“2 收 8，3 收 0”；没说到的行按卡片上的数。要换库位就加一句“放 A-01”。'
UNIT = r'\s*(?:个|件|只|套|台|米|根|支|块|片|条|kg|m|pcs)?'
VERB = r'(?:实收|收到|收了|收|到了|只有|是)'
COUNT = re.compile(
    rf'第?\s*(\d{{1,3}})(?:\s*(?:行|项|号)\s*|\s*[:=]\s*|\s+|(?=\s*{VERB})){VERB}?\s*(\d+(?:\.\d+)?){UNIT}', re.I
)
ALONE = re.compile(rf'{VERB}?\s*(\d+(?:\.\d+)?){UNIT}', re.I)
PLACE = re.compile(r'(?:库位|放到|放在|放)\s*[:]?\s*(.+)')


def _location(purchase):
    """这张单子上次收到哪里，就还放哪里；没有就看物料最近放在哪里。"""
    moves = StockMove.objects.filter(kind='receipt').select_related('stock').order_by('-pk')
    last = moves.filter(purchase_line__purchase=purchase).first()
    last = last or moves.filter(stock__item__in=purchase.lines.values('item')).first()
    return last.stock.location if last else DEFAULT_LOCATION


def read(user, message):
    found = paper_reading.read_delivery(user, _upload(message))
    rows = found['purchases']
    rows = [row for row in rows if row['by_order']] or [row for row in rows if row['lines']]
    if not rows:
        return (
            '没有找到对应的待收货采购单'
            + MANUAL
            + (f'\n{found["notices"][0]}' if found.get('order') and found['notices'] else '')
        )
    if len(rows) == 1:
        return _start(user, message.pk, rows[0], found['number'], found['notices'])
    shown = rows[:4]
    combined = found.get('combined')
    has_multi = bool(combined and len(combined.get('orders') or ()) >= 2)
    facts = [f'供应商：{shown[0]["supplier"]}']
    for index, row in enumerate(shown, 1):
        off = f'，{len(row["unmatched"])} 行对不上' if row['unmatched'] else ''
        facts.append(f'{index}. {row["code"]}　{row["project"]}　对上 {len(row["lines"])} 行{off}')
    facts += [f'另有 {len(rows) - 4} 张没有列出{MANUAL}'] if len(rows) > 4 else []
    if has_multi:
        facts.append(
            f'★ 可跨单合并收货：按交期自动拆分到 {len(combined["orders"])} 张采购单（共对上 {combined["matched_line_count"]} 行）'
        )
    # 先连续列出与按钮编号对应的采购单，再逐行提示，避免警告挤占第二张采购单的位置。
    facts.extend(f'注意：{notice}' for notice in found['notices'])
    multi_btn = [['multi', f'合并跨单收货（{len(combined["orders"])}单）', 1]] if has_multi else []
    offer(
        user,
        'receipt_order',
        f'receipt-order:{message.pk}',
        '送的是哪张采购单的货？',
        '\n'.join(facts),
        buttons=multi_btn
        + [[f'p:{index}', f'第 {index} 张', 1] for index in range(1, len(shown) + 1)]
        + [['no', '都不是', 2]],
        payload={
            'message': message.pk,
            'rows': [{name: row[name] for name in ('id', 'code', 'lines', 'unmatched')} for row in shown],
            'combined': combined,
            'number': found['number'],
            'notices': found['notices'],
        },
        link=LINK,
    )
    if has_multi:
        return '这家供应商有几张待收货的采购单，可点“合并跨单收货”，或点卡片告诉我是哪一张。'
    return '这家供应商有几张待收货的采购单，请点卡片告诉我是哪一张。'


def _upload(message):
    from .papers import upload_of

    return upload_of(message)


def _visible(user, item):
    if not has_role(user, WAREHOUSE):
        return False
    if item.kind == 'multi_receipt':
        ids = {o['id'] for o in item.payload.get('orders', ())}
    elif item.kind == 'receipt_order':
        ids = {row['id'] for row in item.payload['rows']}
        if item.payload.get('combined'):
            ids |= {o['id'] for o in item.payload['combined'].get('orders', ())}
    else:
        ids = {item.payload['purchase']}
    return buy_kinds.scope(user, PurchaseOrder.objects.filter(pk__in=ids)).count() == len(ids)


@register('receipt_order', visible=_visible)
def _order(user, item, button, words, key):
    if button == 'no':
        return '好的，没有入库' + MANUAL
    payload = item.payload
    if button == 'multi' and payload.get('combined'):
        if payload['combined'].get('unmatched') or any(
            ln.get('note') for order in payload['combined']['orders'] for ln in order['lines']
        ):
            return '有未核实的送货明细，不能合并入库' + MANUAL
        return _start_multi(user, payload['message'], payload['combined'], payload['number'], payload['notices'])
    return _start(user, payload['message'], payload['rows'][int(button[2:]) - 1], payload['number'], payload['notices'])


def _start_multi(user, message_id, combined, number, notices):
    orders = combined['orders']
    first_po = PurchaseOrder.objects.get(pk=orders[0]['id'])
    loc = _location(first_po)
    all_line_ids = [ln['line'] for o in orders for ln in o['lines']]
    line_map = {pl.pk: pl for pl in PurchaseLine.objects.filter(pk__in=all_line_ids).select_related('item', 'purchase')}
    facts = [
        f'供应商：{combined["supplier"]}',
        f'跨单收货：共 {len(orders)} 张采购单，放到库位 {loc}',
    ]
    for o in orders:
        facts.append(f'【{o["code"]}】{o["project"]}')
        for ln in o['lines']:
            pl = line_map[ln['line']]
            facts.append(f'  • {pl.item.name} {pl.item.specification} × {ln["quantity"]} {pl.item.unit}')
    if combined.get('unmatched'):
        unm = '；'.join(f'{u["label"]} × {u["quantity"] or "?"}' for u in combined['unmatched'][:4])
        facts.append(f'未匹配不入库：{unm}')
    facts += [f'注意：{n}' for n in notices]
    offer(
        user,
        'multi_receipt',
        f'multi-receipt:{message_id}',
        f'确认跨单合并收货（共 {len(orders)} 张采购单）',
        '\n'.join(facts),
        buttons=[['ok', f'确认全部入库（{len(orders)}单）', 1], ['no', '先不入库', 2]],
        payload={'orders': orders, 'location': loc, 'number': number},
        link=LINK,
    )
    return '已按交期先后拆分到多张采购单，请清点实物无误后点“确认全部入库”。'


@register('multi_receipt', visible=_visible)
def _multi_receipt(user, item, button, words, key):
    if button == 'no':
        return '好的，没有入库' + MANUAL
    orders = item.payload['orders']
    if any(line.get('note') for order in orders for line in order['lines']):
        return '有未核实的送货明细，不能合并入库' + MANUAL
    loc = item.payload['location']
    number = item.payload.get('number') or ''
    codes = []
    with transaction.atomic():
        for idx, o in enumerate(orders):
            sub_key = hashlib.sha256(f'{key}:mrecv:{idx}:{o["id"]}'.encode()).hexdigest()
            supply.receive(
                user,
                f'multi-recv:{sub_key}',
                o['id'],
                {
                    'location': loc,
                    'lines': [{'line': ln['line'], 'quantity': ln['quantity']} for ln in o['lines']],
                    **({'reason': f'送货单 {number} 跨单收货'} if number else {'reason': '送货单跨单合并收货'}),
                },
            )
            codes.append(o['code'])
    return f'已完成跨单合并收货入库（共 {len(codes)} 张采购单：{"、".join(codes[:6])}）。'


def _start(user, message_id, row, number, notices):
    if not row['lines']:
        labels = '、'.join(line['label'] for line in row['unmatched'][:5])
        return f'采购单 {row["code"]} 里对不上：{labels}{MANUAL}'
    lines = []
    for line in row['lines']:
        read = Decimal(line['quantity']) > 0
        lines.append(
            {
                'line': line['line'],
                'quantity': line['quantity'] if read else None,
                'noted': line['quantity'] if read else None,
                'note': line['note'],
            }
        )
    state = {
        'message': message_id,
        'purchase': row['id'],
        'lines': lines,
        'location': _location(PurchaseOrder.objects.get(pk=row['id'])),
        'number': number,
        'notices': notices,
        'unmatched': [f'{line["label"]} × {line["quantity"] or "?"}' for line in row['unmatched']],
    }
    return _card(user, state, 0)


def _card(user, state, step):
    purchase = PurchaseOrder.objects.select_related('supplier', 'project').get(pk=state['purchase'])
    items = {line.pk: line.item for line in PurchaseLine.objects.filter(purchase=purchase).select_related('item')}
    unread = [index for index, line in enumerate(state['lines'], 1) if line['quantity'] is None]
    facts = [
        f'供应商：{purchase.supplier.name}',
        f'项目：{purchase.project.code} · {purchase.project.name}',
        f'放到：{state["location"]}' + ('（新库位，以前没用过，请核对没有写错）' if state.get('new') else ''),
    ]
    for index, line in enumerate(state['lines'], 1):
        item, count = items[line['line']], line['quantity']
        amount = '数量没有读准' if count is None else f'× {count} {item.unit}'
        changed = f'，送货单 {line["noted"]}' if line['noted'] and count != line['noted'] else ''
        note = f'（{line["note"]}）' if line['note'] else ''
        facts.append(f'{index}. {item.name} {item.specification} {amount}{changed}{note}')
    if state['unmatched']:
        facts.append(f'采购单里对不上、不会入库：{"；".join(state["unmatched"][:5])}')
    facts += [f'注意：{notice}' for notice in state['notices']]
    ready = not unread
    data = {
        'location': state['location'],
        **({'new_location': True} if state.get('new') else {}),
        'lines': [
            {
                'line': line['line'],
                'quantity': line['quantity'],
                **(
                    {'remark': f'送货单 {line["noted"]}，实收 {line["quantity"]}'}
                    if line['noted'] and line['noted'] != line['quantity']
                    else {}
                ),
            }
            for line in state['lines']
            if line['quantity'] and Decimal(line['quantity']) > 0
        ],
        **({'reason': f'送货单 {state["number"]}'} if state['number'] else {}),
    }
    offer(
        user,
        'receipt',
        f'receipt:{state["message"]}' + (f':{step}' if step else ''),
        f'收货：采购单 {purchase.original_po}',
        '\n'.join(facts),
        buttons=([['ok', '建新库位并入库' if state.get('new') else '数量一致，入库', 1]] if ready else [])
        + [['fix', '改数量或库位' if ready else '报实收数', 2 if ready else 1], ['no', '先不入库', 2]],
        payload={'purchase': purchase.pk, 'data': data, 'state': state, 'step': step},
        link=LINK,
    )
    if unread:
        return f'送货单读好了，第 {"、".join(map(str, unread))} 行的数量没读准，请清点后点“报实收数”告诉我。'
    return '请再核对一次新卡片，没有问题点“入库”。' if step else '送货单读好了。请清点实物，数量一致再点“入库”。'


def _corrected(state, words):
    """按本人说的改数量和库位；有一处听不懂就都不改。"""
    state = {**state, 'lines': [dict(line) for line in state['lines']]}
    rows, said = state['lines'], set()
    words = unicodedata.normalize('NFKC', words)
    for part in filter(None, (part.strip() for part in re.split(r'[,;、。\n]', words))):
        place, count = PLACE.fullmatch(part), COUNT.fullmatch(part)
        alone = ALONE.fullmatch(part) if len(rows) == 1 else None
        if place:
            names = Stock.objects.order_by().values_list('location', flat=True).distinct()
            found = [name for name in names if _key(name) == _key(place[1])]
            if len(found) > 1:
                raise ValidationError(f'“{place[1]}”对得上几个库位：{"、".join(found[:5])}，请说准确的写法。')
            # 没用过的库位照写，在新卡片上标明，由本人再确认。
            state['new'] = not found and place[1] != DEFAULT_LOCATION
            state['location'] = location_value({'location': found[0] if found else place[1]}, allow_new=True)
            continue
        if not count and not alone:
            raise ValidationError(f'“{part}”没有听懂。请再点一次，{HOW[1:]}')
        index, value = (int(count[1]), count[2]) if count else (1, alone[1])
        if not 1 <= index <= len(rows) or index in said:
            raise ValidationError(f'第 {index} 行说了两次，或卡片上没有这一行。')
        said.add(index)
        number = Decimal(value)
        if number != round(number, 3):
            raise ValidationError(f'第 {index} 行的数量最多三位小数。')
        left = _remaining(PurchaseLine.objects.get(pk=rows[index - 1]['line']))
        if number > left:
            raise ValidationError(f'第 {index} 行最多还能收 {left.normalize():f}，多送的请采购先补单。')
        rows[index - 1] |= {'quantity': f'{number.normalize():f}', 'note': ''}
    if all(line['quantity'] is not None and Decimal(line['quantity']) == 0 for line in rows):
        raise ValidationError('实收都是 0，不用入库，请点“先不入库”。')
    return state


@register('receipt', visible=_visible, asks={'fix': HOW})
def _receipt(user, item, button, words, key):
    if button == 'no':
        return '好的，没有入库。清点好以后把送货单重新发给我。'
    if button == 'fix':
        return _card(user, _corrected(item.payload['state'], words), item.payload['step'] + 1)
    supply.receive(user, key, item.payload['purchase'], item.payload['data'])
    told = _tell_buyer(user, item)
    return '已收货入库。' + (f'数量不一致的已告诉{told}。' if told else '')


def _tell_buyer(user, item):
    """少送、多送、对不上的，告诉下单的人去跟供应商核对。"""
    from .actions import name_of

    state = item.payload.get('state')  # 升级前发出的卡片没有这一项
    if not state:
        return ''
    names = {line.pk: line.item for line in PurchaseLine.objects.filter(purchase=state['purchase']).select_related('item')}  # fmt: skip
    facts = [
        f'• {names[line["line"]].name} {names[line["line"]].specification}：送货单 {line["noted"]}，实收 {line["quantity"]}'
        for line in state['lines']
        if line['noted'] and line['noted'] != line['quantity']
    ]
    facts += [f'• 采购单里没有对上，没有入库：{label}' for label in state['unmatched']]
    purchase = PurchaseOrder.objects.select_related('supplier').get(pk=state['purchase'])
    buyer = get_user_model().objects.filter(pk=purchase.created_by_id, is_active=True).first()
    if not facts or buyer is None or buyer.pk == user.pk or not buy_kinds.sees(buyer, purchase):
        return ''
    offer(
        buyer,
        'news',
        f'short:{item.pk}:{item.round}',
        f'到货和送货单不一致：{purchase.original_po}',
        '\n'.join([f'供应商：{purchase.supplier.name}', *facts, '请和供应商核对。']),
        buttons=[['ok', '知道了', 1]],
        link='/purchases',
    )
    return name_of(buyer)
