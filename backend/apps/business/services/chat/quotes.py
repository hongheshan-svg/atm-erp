"""报价：客户技术要求整理成需求和要问的问题，附上类似项目的成本作参考；价格由销售自己定。"""

import io
import re
from decimal import Decimal

from django.shortcuts import get_object_or_404
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from rest_framework.exceptions import ValidationError

from apps.core.models import Company
from apps.core.permissions import SALES, has_role, require_role, sales_for

from ...models import Partner, SalesOrder
from .. import requirement_reading, sales, similar_projects
from ..paper_reading import _key
from . import which
from .actions import name_of, stamp, unchanged
from .items import offer, register
from .reports import Attachment

NEEDS = 'needs'
STATES = ('draft', 'quoted')


def _open_sales(user):
    if not has_role(user, SALES):
        return []
    rows = sales_for(user, SalesOrder.objects.filter(status__in=STATES))
    # 总经理也能改别人的，本人负责的排前面。
    return sorted(rows.select_related('customer').order_by('-pk')[:300], key=lambda sale: sale.manager_id != user.pk)


def _match(words, rows, *, by_customer=True):
    text = _key(words)
    coded = [row for row in rows if re.search(rf'{re.escape(_key(row.code))}(?!\d)', text)]
    if len(coded) == 1:
        return coded[0]
    named = [row for row in rows if len(text) >= 2 and (_key(row.name) in text or text in _key(row.name))]
    if len(named) > 1:
        named = [row for row in named if _key(row.customer.name) in text] or named
    if not named and by_customer:
        named = [row for row in rows if len(_key(row.customer.name)) >= 2 and _key(row.customer.name) in text]
    return named[0] if len(named) == 1 else None


def _customer(words):
    text = _key(words)
    rows = Partner.objects.filter(is_active=True, kind__in=['customer', 'both'])
    found = [row for row in rows if len(_key(row.name)) >= 2 and _key(row.name) in text]
    return found[0] if len(found) == 1 else None


def start(user, message):
    """对得上销售单就补需求；只认出客户时，另有设备名称就准备新建一张，免得写到同一客户的别的单上。"""
    if not has_role(user, SALES):
        return '客户技术要求由销售办理。'
    rows, texts = _open_sales(user), which.words_of(message)
    for words in texts:
        sale = _match(words, rows, by_customer=False)
        if sale:
            return _read(user, message, sale)
    for words in texts:
        customer = _customer(words)
        if customer is None:
            continue
        name, own = words.replace(customer.name, '').strip(), [row for row in rows if row.customer_id == customer.pk]
        if name or not own:
            name = name or f'{customer.name}新设备'
            return _read(user, message, SalesOrder(name=name[:150], customer=customer, manager=user, status='draft'))
        if len(own) == 1:
            return _read(user, message, own[0])
        return which.start(user, message, NEEDS)
    return which.start(user, message, NEEDS, new=True)


@which.handler(NEEDS, _open_sales, _match, '张销售单')
def _read(user, message, sale):
    from .papers import upload_of

    found = requirement_reading.read(user, sale, {}, upload_of(message))
    groups = {}
    for row in found['items']:
        groups.setdefault(row['label'], []).append(row)
    written = '\n'.join(
        f'【{label}】\n' + '\n'.join(f'- {row["requirement"]}' for row in rows) for label, rows in groups.items()
    )
    doubts = [f'{row["requirement"]}：{row["warning"]}' for row in found['items'] if row['warning']]
    questions = [row['question'] for row in found['questions']]
    facts = [
        f'客户：{sale.customer.name}',
        f'销售单：{sale.code} {sale.name}' if sale.pk else f'将新建销售单：{sale.name}',
        *(['注意：已有的需求说明会保留，新的接在后面'] if sale.requirements else []),
        *(['注意：这张单已报过价，保存后原报价作废，要重新报'] if sale.status == 'quoted' else []),
        written,
        *(['**要问客户的**', *(f'{i}. {text}' for i, text in enumerate(questions[:20], 1))] if questions else []),
        *(['**请对照原件**', *(f'• {text}' for text in doubts[:10])] if doubts else []),
        *found['notices'],
    ]
    offer(
        user,
        'needs',
        f'needs:{message.pk}:{sale.pk or "new"}',
        f'客户要求：{len(found["items"])} 条，{len(questions)} 个问题要问',
        '\n'.join(facts),
        buttons=[['ok', '存到销售单', 1], ['no', '不用存', 2]],
        payload={
            'sale': sale.pk,
            'at': stamp(sale) if sale.pk else '',
            'name': sale.name,
            'customer': sale.customer_id,
            'requirements': written[:15000],
            'keywords': found['keywords'],
        },
        link=f'/sales/{sale.pk}' if sale.pk else '/sales',
        again=True,
    )
    return '客户要求整理好了，请核对卡片。'


def _reference(user, item, button):
    if button != 'ok':
        return ''
    ask_price(user, SalesOrder.objects.get(pk=item.payload['sale']), item.payload['keywords'])
    return ''


def _can_quote(user, item):
    pk = item.payload.get('sale')
    return has_role(user, SALES) and (not pk or sales_for(user, SalesOrder.objects.filter(pk=pk)).exists())


@register('needs', after=_reference, visible=_can_quote)
def _needs(user, item, button, words, key):
    if button == 'no':
        return '好的，没有保存。'
    note = item.payload['requirements']
    if not item.payload['sale']:
        data = {
            'name': item.payload['name'],
            'customer': item.payload['customer'],
            'manager': user.pk,
            'requirements': note,
        }
        item.payload['sale'] = sales.create(user, key, data)['id']
        return f'已新建销售单 {SalesOrder.objects.get(pk=item.payload["sale"]).code}，需求已保存。'
    sale = unchanged(get_object_or_404(SalesOrder, pk=item.payload['sale']), item)
    data = {
        'requirements': '\n\n'.join(filter(None, [sale.requirements, note])),
        'expected_updated_at': stamp(sale),
        'reason': '按客户技术要求更新需求',
    }
    sales.edit(user, key, sale.pk, data)
    return f'需求已保存到销售单 {sale.code}。'


# ---- 报价 ----


def _similar(user, sale, keywords):
    """类似项目的合同额和实际成本；只列本人能看的，不替人算价。"""
    if not keywords:
        return []
    rows = similar_projects.search(user, sale, ' '.join(keywords))['results'][:5]
    lines = []
    for row in rows:
        parts = [f'合同 {Decimal(row["contract_amount"]):,.2f}'] if row.get('contract_amount') else []
        parts += [f'实际成本 {Decimal(row["actual_cost"]):,.2f}'] if Decimal(row.get('actual_cost') or 0) else []
        parts += [f'{row["days"]} 天'] if row.get('days') else []
        lines.append(f'• {row["code"]} {row["name"]}：{"，".join([*parts, row["status"]])}')
    return ['**类似项目，供参考**', *lines] if lines else ['没有找到类似的项目可以参考。']


def _about(sale):
    return [f'客户：{sale.customer.name}', f'销售单：{sale.code} {sale.name}　数量：{sale.equipment_quantity} 台']


def ask_price(user, sale, keywords=()):
    facts = _about(sale)
    total = sales.estimate_total(sale)
    facts += [f'已测算成本：{total:,.2f} 元'] if total is not None else []
    offer(
        user,
        'price',
        f'price:{sale.pk}:{stamp(sale)}',
        f'报多少：{sale.name}'[:120],
        '\n'.join([*facts, *_similar(user, sale, list(keywords)), '价格请你定，我不替你算。']),
        buttons=[['ok', '填报价', 1], ['no', '先不报', 2]],
        payload={'sale': sale.pk, 'at': stamp(sale)},
        link=f'/sales/{sale.pk}',
        again=True,
    )


def amount_of(words):
    """“58万”“580,000 元”→ 金额；说了两个数，或小得不像设备价又没写单位的，返回 None。"""
    found = re.findall(r'(?<![\d.])(\d[\d,]*(?:\.\d+)?)\s*(万|元|块)?', words.replace('，', ','))
    if len(found) != 1:
        return None
    number, unit = Decimal(found[0][0].replace(',', '')), found[0][1]
    number = number * 10000 if unit == '万' else number
    return round(number, 2) if number >= 1000 or unit in {'元', '块'} and number > 0 else None


def request(user, row, words):
    """“拧紧工作站报价 58 万”；没有说金额就给参考，等本人定。"""
    from .talk import _once, ask_again

    if not has_role(user, SALES):
        return '报价由销售办理。'
    sale = _match(row['project'] or row['excerpt'], _open_sales(user))
    if sale is None:
        return ask_again('没有对上是哪张销售单，请说清销售单号或设备名称；还没建单的，把客户的技术要求发给我。')
    if not row['count']:
        ask_price(user, sale, [word for word in (row['item'], sale.name) if word])
        return '参考资料在卡片里，点“填报价”后回复金额。'
    amount = amount_of(row['count'])
    if amount is None:
        return ask_again('没有认出报价金额，请说清楚，例如“58 万”或“580000 元”。')
    before = f'（原报价 {sale.quote_amount:,.2f}）' if sale.quote_amount else ''
    payload = {'sale': sale.pk, 'at': stamp(sale), 'amount': f'{amount:.2f}'}
    offer(
        user,
        'quoted',
        _once(user, 'quoted', payload),
        f'报价 {amount:,.2f} 元',
        '\n'.join([*_about(sale), f'金额：{amount:,.2f} 元{before}']),
        payload=payload,
        link=f'/sales/{sale.pk}',
        again=True,
    )
    return '请核对金额，点“确认”才会保存。'


def _price_open(user, item):
    return SalesOrder.objects.filter(pk=item.payload['sale'], status__in=STATES, updated_at=item.payload['at']).exists()


def _save_quote(user, key, item, amount):
    sale = unchanged(get_object_or_404(SalesOrder, pk=item.payload['sale']), item)
    sales.quote(user, key, sale.pk, {'amount': f'{amount:.2f}'})
    return f'已报价 {amount:,.2f} 元，销售单 {sale.code}。报价单随后发来。'


def _paper(user, item, button):
    return (
        quotation(user, SalesOrder.objects.select_related('customer').get(pk=item.payload['sale']))
        if button == 'ok'
        else ''
    )


@register('price', visible=_can_quote, waiting=_price_open, after=_paper, asks={'ok': '请回复报价金额，例如“58 万”。'})
def _price(user, item, button, words, key):
    if button == 'no':
        return '好的，先不报。要报的时候说一句“某某设备报价 58 万”。'
    amount = amount_of(words)
    if amount is None:
        raise ValidationError('没有认出金额，请再点一次“填报价”，回复例如“58 万”或“580000 元”。')
    return _save_quote(user, key, item, amount)


@register('quoted', visible=_can_quote, waiting=_price_open, after=_paper)
def _quoted(user, item, button, words, key):
    return _save_quote(user, key, item, Decimal(item.payload['amount'])) if button == 'ok' else '好的，没有保存。'


def quotation(user, sale):
    """给客户看的报价单初稿，口径与页面打印的报价单一致；系统里没有的条件留空，由销售补。"""
    require_role(user, SALES)
    company = Company.objects.filter(pk=1).first()
    book = Workbook()
    sheet = book.active
    sheet.title = '报价单'
    rows = [
        (company.name if company else '', ''),
        ('报价单', ''),
        ('客户', sale.customer.name),
        ('项目', sale.name),
        ('编号', sale.code),
        ('日期', timezone.localdate().isoformat()),
        ('数量', f'{sale.equipment_quantity} 台'),
        ('含税总价（元）', sale.quote_amount),
        ('预计交期', sale.due_date.isoformat() if sale.due_date else '双方合同另行约定'),
        ('质保期', f'终验收合格之日起 {sale.warranty_months} 个月'),
        ('付款方式', ''),
        ('报价有效期', '自报价日起 30 日内'),
        ('技术要求', sale.requirements),
        ('业务负责人', name_of(sale.manager)),
    ]
    for label, value in rows:
        sheet.append([label, value])
        for cell in sheet[sheet.max_row]:
            cell.alignment = Alignment(wrap_text=True, vertical='top')
            if isinstance(cell.value, str):
                cell.data_type = 's'
        sheet.cell(sheet.max_row, 1).font = Font(bold=True)
        if isinstance(value, Decimal):
            sheet.cell(sheet.max_row, 2).number_format = '#,##0.00'
    sheet.column_dimensions['A'].width, sheet.column_dimensions['B'].width = 22, 80
    content = io.BytesIO()
    book.save(content)
    blank = '、'.join(label for label, value in rows[2:] if value == '')
    note = f'{blank}还空着，请补好' if blank else '请核对'
    reply = Attachment(f'报价单初稿发给你了。{note}，确认无误再发给客户。')
    reply.filename, reply.content = f'报价单 {sale.code}.xlsx', content.getvalue()
    return reply
