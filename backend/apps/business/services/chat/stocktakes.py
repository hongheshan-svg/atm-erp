"""盘点：说一句建盘点单，表格发到手机；填好实盘数发回来，核对差异后提交，另一个人点一下过账。"""

import io
from decimal import Decimal, InvalidOperation

from django.db.models import F
from django.shortcuts import get_object_or_404
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from rest_framework.exceptions import ValidationError

from apps.core.permissions import WAREHOUSE, has_role, roles

from ...models import ChatItem, Stock, StocktakeBatch
from .. import bom_import, warehouse_ops
from ..autopilot.base import child_key
from ..common import ZERO
from ..paper_reading import _key
from .actions import WHY, _tell, name_of, reachable, stamp, unchanged
from .items import offer, register
from .reports import Attachment

COUNT = 'count'
HEAD = ['盘点单号', '行号', '物料编码', '名称', '规格', '单位', '库位', '实盘数', '备注']
LIMIT = 1000


def sheet_of(batch, counted=None):
    """不写账面数：看着账面数填，容易照抄。counted：重盘时带上没动过的几行已经数好的数。"""
    counted = counted or {}
    book = Workbook()
    sheet = book.active
    sheet.title = '盘点表'
    sheet.append(HEAD)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for line in batch.lines.select_related('stock__item').order_by('stock__location', 'stock__item__code', 'pk'):
        item = line.stock.item
        texts = [batch.code, line.pk, item.code, item.name, item.specification, item.unit, line.stock.location]
        sheet.append([*map(str, texts), counted.get(line.stock_id), None])
        for cell in sheet[sheet.max_row][: len(texts)]:
            cell.data_type = 's'
    for index, width in enumerate((22, 10, 18, 24, 24, 8, 16, 12, 24), 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = 'A2'
    content = io.BytesIO()
    book.save(content)
    reply = Attachment(f'盘点表 {batch.code} 发给你了。只填“实盘数”，没有货填 0，填好把文件发回给我。')
    reply.filename, reply.content = f'盘点表 {batch.code}.xlsx', content.getvalue()
    return reply


def request(user, row):
    from .talk import _once, ask_again

    if not has_role(user, WAREHOUSE):
        return '盘点由仓库办理。'
    stocks = Stock.objects.filter(quantity__gt=0)
    place, wanted = '', _key(row['place'])
    if wanted:
        places = sorted(set(stocks.values_list('location', flat=True)))
        found = [p for p in places if _key(p) == wanted] or [p for p in places if wanted in _key(p)]
        if len(found) != 1:
            options = '、'.join((found or places)[:10])
            return ask_again(
                f'“{row["place"]}”{"对得上几个库位" if found else "没有找到这个库位"}：{options}。盘哪一个？'
            )
        place = found[0]
        stocks = stocks.filter(location=place)
    batch = StocktakeBatch.objects.filter(status='draft', location=place, created_by=user).order_by('-pk').first()
    if batch:
        return sheet_of(batch)
    count = stocks.count()
    if not count:
        return '没有可以盘点的库存。'
    if count > LIMIT:
        return ask_again(f'共 {count} 行，一次最多盘 {LIMIT} 行，请说清先盘哪个库位。')
    offer(
        user,
        'stocktake',
        _once(user, 'stocktake', place),
        f'盘点：{place or "全部库位"}，{count} 行',
        '确认后建盘点单，并把盘点表发给你。盘点期间这些物料请先不要收发，不然过不了账。',
        payload={'location': place},
        link='/inventory?section=stocktake',
        again=True,
    )
    return '请点卡片确认，盘点表随后发来。'


def _send(user, item, button):
    return sheet_of(StocktakeBatch.objects.get(pk=item.payload['batch'])) if button == 'ok' else ''


@register('stocktake', after=_send, visible=lambda user, item: has_role(user, WAREHOUSE))
def _stocktake(user, item, button, words, key):
    if button == 'no':
        return '好的，不盘了。'
    result = warehouse_ops.create_stocktake(user, key, {'location': item.payload['location']})
    item.payload['batch'] = result['id']
    return f'已建盘点单 {result["code"]}。'


def _number(value):
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 and number == round(number, 3) else None


def read(user, message):
    """填好的盘点表：每一行都要有实盘数，漏填的不当成“和账面一样”。"""
    from .papers import upload_of

    if not message.filename.lower().endswith('.xlsx'):
        raise ValidationError('请把我发给你的盘点表（.xlsx）填好发回来。')
    rows = [list(row) for row in bom_import.read_xlsx(upload_of(message).read(), len(HEAD), max_rows=LIMIT + 1)]
    # read_xlsx 多读一列，用来发现增加的列。
    widened = any(value not in (None, '') for row in rows for value in row[len(HEAD) :])
    rows = [row[: len(HEAD)] for row in rows]
    if widened or not rows or [str(value or '').strip() for value in rows[0]] != HEAD:
        raise ValidationError('表头和我发的盘点表不一样，请用原来的表填，不要增删列。')
    rows = [row for row in rows[1:] if any(value not in (None, '') for value in row)]
    codes = {str(row[0] or '').strip() for row in rows}
    batch = StocktakeBatch.objects.filter(code__in=codes).first() if len(codes) == 1 else None
    if batch is None:
        raise ValidationError('没有找到这张盘点单，请用原来的表填，不要改“盘点单号”。')
    if batch.status not in {'draft', 'submitted'}:
        raise ValidationError(f'盘点单 {batch.code} 已经过账或取消，不能再改。')
    lines = {str(line.pk): line for line in batch.lines.select_related('stock__item')}
    counted, problems = {}, []
    for index, row in enumerate(rows, 2):
        line, number = lines.get(str(row[1] or '').strip()), _number(row[7])
        if line is None or line.pk in counted:
            problems.append(f'第 {index} 行的“行号”改过或重复')
        elif number is None:
            blank = row[7] in (None, '')
            problems.append(f'第 {index} 行 {line.stock.item.name} {"没有填实盘数" if blank else "实盘数不是数字"}')
        else:
            counted[line.pk] = (line, number, str(row[8] or '').strip()[:300])
    if len(rows) < len(lines):
        problems.append(f'少了 {len(lines) - len(rows)} 行，请不要删行')
    if problems:
        more = f'\n……共 {len(problems)} 处' if len(problems) > 8 else ''
        raise ValidationError('盘点表还不能提交：\n' + '\n'.join(problems[:8]) + more + '\n没有货请填 0。')
    different = [(line, number, note) for line, number, note in counted.values() if number != line.book_quantity]
    if _moved(batch):
        return _ask_again(user, batch, {str(line.stock_id): f'{number:f}' for line, number, _ in counted.values()})
    facts = [f'共 {len(counted)} 行，{len(different)} 行有差异']
    facts += [f'• {_difference(line, number)}{f"（{note}）" if note else ""}' for line, number, note in different[:20]]
    facts += [f'另有 {len(different) - 20} 行差异，请到系统里看全。'] if len(different) > 20 else []
    offer(
        user,
        'counted',
        f'counted:{message.pk}',
        f'提交盘点：{batch.code}',
        '\n'.join(facts),
        buttons=[['ok', '提交', 1], ['no', '我再核对', 2]],
        payload={
            'batch': batch.pk,
            'lines': [
                {'line': line.pk, 'counted_quantity': f'{number:f}', 'note': note}
                for line, number, note in counted.values()
            ],
        },
        link='/inventory?section=stocktake',
    )
    return '盘点表读好了，请核对差异，没有问题点“提交”。'


def _moved(batch):
    """盘点以后又收发过的行；有一行变过，整张都过不了账。"""
    return list(batch.lines.exclude(book_quantity=F('stock__quantity')).select_related('stock__item'))


def _ask_again(user, batch, counted, *, again=True):
    moved = _moved(batch)
    names = [
        f'• {line.stock.item.name} {line.stock.item.specification}（{line.stock.location}）' for line in moved[:15]
    ]
    offer(
        user,
        'recount',
        f'recount:{batch.pk}',
        f'要重盘 {len(moved)} 行：{batch.code}',
        '\n'.join(
            [
                '盘点期间这些物料又收发过，这张盘点单过不了账：',
                *names,
                *([f'另有 {len(moved) - 15} 行'] if len(moved) > 15 else []),
                '点“重盘这几行”，我取消这张单、另建一张，没动过的行带上你数好的数。',
            ]
        ),
        buttons=[['ok', '重盘这几行', 1], ['no', '先不重盘', 2]],
        payload={'batch': batch.pk, 'counted': counted},
        link='/inventory?section=stocktake',
        again=again,
    )
    return '盘点期间有物料又收发过，这张单过不了账，请看卡片。'


def _send_again(user, item, button):
    if button != 'ok':
        return ''
    old = {line.stock_id: line.book_quantity for line in StocktakeBatch.objects.get(pk=item.payload['batch']).lines.all()}  # fmt: skip
    batch = StocktakeBatch.objects.get(pk=item.payload['new'])
    counted = {
        line.stock_id: Decimal(item.payload['counted'][str(line.stock_id)])
        for line in batch.lines.all()
        if str(line.stock_id) in item.payload['counted'] and old.get(line.stock_id) == line.book_quantity
    }
    blank = batch.lines.count() - len(counted)
    sheet = sheet_of(batch, counted)
    text = f'只要填空着的 {blank} 行，填好发回给我。' if blank else '没有要重新数的，直接把文件发回给我。'
    reply = Attachment(f'新的盘点表 {batch.code} 发给你了，没动过的 {len(counted)} 行已经带上数。{text}')
    reply.filename, reply.content = sheet.filename, sheet.content
    return reply


@register('recount', waiting=lambda user, item: _open(user, item), after=_send_again)
def _recount(user, item, button, words, key):
    if button == 'no':
        return '好的，这张盘点单先留着。要重盘时把盘点表再发给我一次。'
    old = get_object_or_404(StocktakeBatch, pk=item.payload['batch'])
    zero = old.lines.filter(book_quantity=ZERO).exists()
    reason = '盘点期间库存有变动，重新盘点'
    warehouse_ops.cancel_stocktake(user, child_key(key, 'cancel'), old.pk, {'reason': reason})
    data = {'location': old.location, 'note': f'接 {old.code} 重盘', 'include_zero': zero}
    result = warehouse_ops.create_stocktake(user, key, data)
    item.payload['new'] = result['id']
    return f'已取消 {old.code}，新建盘点单 {result["code"]}。'


def _difference(line, number):
    item, delta = line.stock.item, number - line.book_quantity
    return (
        f'{item.name} {item.specification}（{line.stock.location}）账面 {line.book_quantity.normalize():f}，'
        f'实盘 {number.normalize():f}，{"多" if delta > 0 else "少"} {abs(delta).normalize():f} {item.unit}'
    )


def _open(user, item):
    return (
        has_role(user, WAREHOUSE)
        and StocktakeBatch.objects.filter(pk=item.payload['batch'], status__in=['draft', 'submitted']).exists()
    )


@register('counted', waiting=_open)
def _counted(user, item, button, words, key):
    if button == 'no':
        return '好的，改好后把表重新发给我。'
    warehouse_ops.submit_stocktake(user, key, item.payload['batch'], {'lines': item.payload['lines']})
    others = [person for person in _checkers() if person.pk != user.pk]
    return '已提交，等另一个人核对过账。' if others else '已提交。没有别人能在这里核对，请到系统里过账。'


def _checkers():
    """总经理和仓库的人核对；所有项目经理都有权限，但不该都来打扰。"""
    return [p for p in reachable() if roles(p) & {'general_manager', 'warehouse'}]


def waiting(user, now):
    """别人提交的盘点单，请总经理或另一位仓管核对。"""
    for batch in StocktakeBatch.objects.filter(status='submitted', updated_by=user):
        # 提交以后又收发过，核对的人也过不了账，请提交的人重盘。
        if _moved(batch) and not ChatItem.objects.filter(user=user, key=f'recount:{batch.pk}').exists():
            _ask_again(
                user,
                batch,
                {
                    str(n.stock_id): f'{n.counted_quantity:f}'
                    for n in batch.lines.all()
                    if n.counted_quantity is not None
                },
                again=False,
            )
    if not roles(user) & {'general_manager', 'warehouse'}:
        return
    for batch in (
        StocktakeBatch.objects.filter(status='submitted').exclude(updated_by=user).select_related('updated_by')
    ):
        if _moved(batch):
            continue
        lines = list(batch.lines.exclude(variance_quantity=ZERO).select_related('stock__item'))
        facts = [f'提交人：{name_of(batch.updated_by)}', f'库位：{batch.location or "全部"}　有差异 {len(lines)} 行']
        if 'general_manager' in roles(user) and lines:
            value = sum(
                (n.stock.value * n.variance_quantity / n.stock.quantity for n in lines if n.stock.quantity), ZERO
            )
            facts.append(f'差异金额约 {value:,.2f} 元')
        facts += [f'• {_difference(line, line.counted_quantity)}' for line in lines[:20]]
        facts += [f'另有 {len(lines) - 20} 行，请到系统里看全。'] if len(lines) > 20 else []
        offer(
            user,
            'posting',
            f'posting:{batch.pk}:{stamp(batch)}',
            f'盘点待核对：{batch.code}',
            '\n'.join(facts),
            buttons=[['ok', '核对无误，过账', 1], ['no', '有问题', 2]],
            payload={'batch': batch.pk, 'at': stamp(batch), 'from': batch.updated_by_id},
            link='/inventory?section=stocktake',
        )


@register(
    'posting',
    waiting=lambda user, item: (
        bool(roles(user) & {'general_manager', 'warehouse'})
        and StocktakeBatch.objects.filter(pk=item.payload['batch'], status='submitted', updated_at=item.payload['at'])
        .exclude(updated_by=user)
        .exists()
    ),
    asks={'no': WHY},
)
def _posting(user, item, button, words, key):
    batch = unchanged(get_object_or_404(StocktakeBatch, pk=item.payload['batch']), item)
    if button == 'no':
        _tell(item, f'盘点单 {batch.code} 要再核对', words)
        return '已转告提交人。'
    result = warehouse_ops.approve_stocktake(user, key, batch.pk, {})
    _tell(item, f'盘点单 {batch.code} 已过账', f'调整了 {result["adjusted"]} 行库存。')
    return f'已过账，调整了 {result["adjusted"]} 行库存。'
