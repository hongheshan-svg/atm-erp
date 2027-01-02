"""税务系统（电子税务局 / 数电票平台）「全量发票查询导出结果」与发票台账导入列之间的互转。

税务原表没有方向、往来单位编码等 ERP 字段：方向按本公司是销方还是购方判断，往来单位按税号、名称匹配。
无法登记的行（作废、红字、往来单位未建档等）逐行说明原因后跳过，不阻断同一文件里的其他发票。
"""

import csv
import io
import re
from collections import Counter
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.models import Company

from ..models import Invoice, Partner
from . import ai_documents, layouts, sheets
from .bom_import import MAX_BYTES, UnknownFormat, read_file, read_xlsx
from .invoice_matching import Matcher

BASE_SHEET = '发票基础信息'
HEADERS = [
    '序号',
    '发票代码',
    '发票号码',
    '数电发票号码',
    '销方识别号',
    '销方名称',
    '购方识别号',
    '购买方名称',
    '开票日期',
    '金额',
    '税额',
    '价税合计',
    '发票来源',
    '发票票种',
    '发票状态',
    '是否正数发票',
    '发票风险等级',
    '开票人',
    '备注',
]
NUMERIC = {9, 10, 11}
REQUIRED = {'销方识别号', '销方名称', '购方识别号', '购买方名称', '开票日期', '金额', '税额'}
NUMBER_HEADERS = ('数电发票号码', '发票号码')
DETAIL_HEADER = '货物或应税劳务名称'
# 本系统的台账导出页和导入模板页都有这些列；与税务格式页同在一个文件时，两页须一致。
OWN_HEADERS = {'方向', '发票类型', '发票号码', '开票日期', '含税金额'}
MAX_COLUMNS = 40
MAX_DETAIL_ROWS = 10000
MAX_INVOICES = 1000
CENT = Decimal('0.01')
RATES = [Decimal(value) for value in ('0', '1', '1.5', '3', '5', '6', '9', '10', '11', '13', '16', '17')]
RED_ORIGINAL = re.compile(r'被红冲蓝字[^:：\d]*[:：]?\s*(\d{8,20})')


def _text(value):
    if value is None:
        return ''
    if isinstance(value, datetime | date):
        return value.isoformat()[:10]
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _amount(value):
    try:
        result = Decimal(_text(value).replace(',', ''))
        return result.quantize(CENT, rounding=ROUND_HALF_UP) if result.is_finite() else None
    except InvalidOperation:
        return None


def _tax_id(value):
    return re.sub(r'\s', '', str(value or '')).upper()


def _name(value):
    return re.sub(r'\s', '', str(value or '')).replace('（', '(').replace('）', ')').casefold()


def _sheets(upload):
    """读出全部工作表；读不了时返回空，由通用导入按原有规则给出具体的文件错误。"""
    upload.seek(0)
    content = upload.read(MAX_BYTES + 1)
    upload.seek(0)
    if not content or len(content) > MAX_BYTES:
        return {}
    suffix = Path(upload.name).suffix.lower()
    try:
        if suffix == '.xlsx':
            return read_xlsx(content, MAX_COLUMNS, max_rows=MAX_DETAIL_ROWS, every_sheet=True)
        if suffix == '.csv':
            for encoding in ('utf-8-sig', 'gb18030'):
                try:
                    return {'': list(csv.reader(io.StringIO(content.decode(encoding))))[:MAX_DETAIL_ROWS]}
                except UnicodeDecodeError:
                    continue
    except Exception:  # noqa: BLE001 - 损坏文件的错误种类很多，统一交给 read_file 报告
        return {}
    return {}


def _table(rows):
    """定位表头（容许上方有标题行），返回 [(原文件行号, {表头: 值})]；不是税务原表时返回 None。"""
    for index, row in enumerate(rows[:10]):
        headers = [_text(value) for value in row]
        if REQUIRED <= set(headers) and any(name in headers for name in NUMBER_HEADERS):
            return [
                (number, {name: value for name, value in zip(headers, values, strict=False) if name})
                for number, values in enumerate(rows[index + 1 :], index + 2)
                if any(value not in (None, '') for value in values)
            ]
    return None


def _number(row):
    for name in NUMBER_HEADERS:
        value = row.get(name)
        if _text(value):
            return value
    return ''


def _is_invoice(row):
    """去掉「合计行」这类汇总行。"""
    return not _text(row.get('序号')).startswith('合计') and bool(_text(_number(row)) or _text(row.get('销方名称')))


def _rates(details):
    """{发票号码: {明细税率}}；基础信息页没有税率，从明细页取。"""
    result = {}
    for _, row in details:
        raw = _text(row.get('税率'))
        match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(%?)', raw)
        if not match:
            # 免税、不征税等文字按 0 处理。
            rate = Decimal('0')
        else:
            rate = Decimal(match[1])
            if not match[2] and rate < 1:
                rate *= 100
        result.setdefault(_text(_number(row)), set()).add(rate)
    return result


def _own_numbers(rows):
    """本系统台账页 / 模板页中的发票号码；不是这类页面返回 None。"""
    headers = [_text(value) for value in rows[0]] if rows else []
    if not OWN_HEADERS <= set(headers):
        return None
    index = headers.index('发票号码')
    return {_text(row[index]) for row in rows[1:] if len(row) > index and _text(row[index])}


def _listed(numbers):
    numbers = sorted(numbers)
    return '、'.join(numbers[:5]) + (f' 等 {len(numbers)} 张' if len(numbers) > 5 else '')


def _check_own_pages(sheets, sheet, numbers):
    """台账导出文件有两页发票，导入读税务格式页；只改了另一页时报错，不能悄悄按旧内容导入。"""
    for title, rows in sheets.items():
        own = _own_numbers(rows)
        # 空白模板页没有填写内容，不构成冲突。
        if not own or own == numbers:
            continue
        added, removed = own - numbers, numbers - own
        detail = '；'.join(
            part
            for part in (
                f'「{title}」有而「{sheet}」没有：{_listed(added)}' if added else '',
                f'「{sheet}」有而「{title}」没有：{_listed(removed)}' if removed else '',
            )
            if part
        )
        raise ValidationError(
            {
                'file': f'文件里有两页发票且内容不一致，导入读取的是「{sheet}」页，在「{title}」页的增删不会生效。{detail}。'
                f'登记新发票请点“下载模板”，在空白模板里填写；或直接上传税务系统导出的原文件。'
            }
        )


def _merge(details):
    """只有明细页时，同一张发票的多行货物合并成一张。"""
    merged = {}
    for number, row in details:
        key = _text(_number(row))
        if key not in merged:
            merged[key] = (number, dict(row))
            continue
        target = merged[key][1]
        for name in ('金额', '税额', '价税合计'):
            if name in row:
                left, right = _amount(target.get(name)), _amount(row.get(name))
                target[name] = None if left is None or right is None else left + right
    return list(merged.values())


def _tax_rate(net, tax, rates):
    if len(rates) == 1:
        return next(iter(rates))
    # 没有明细或一票多税率：按税额倒推；与法定税率算出的税额相差几分钱内的取法定税率，其余记综合税率。
    for rate in RATES:
        if not rates and abs(net * rate / 100 - tax) <= Decimal('0.05'):
            return rate
    return (tax / net * 100).quantize(CENT, rounding=ROUND_HALF_UP)


def _invoice_type(value):
    if '专用' in value:
        return '增值税专票'
    return '增值税普票' if '普通' in value else '其他票据'


class _Partners:
    """整批只读一次往来单位，按税号、名称各建一份索引。"""

    def __init__(self):
        self.by_tax, self.by_name = {}, {}
        for partner in Partner.objects.order_by('pk'):
            if _tax_id(partner.tax_id):
                self.by_tax.setdefault(_tax_id(partner.tax_id), []).append(partner)
            self.by_name.setdefault(_name(partner.name), []).append(partner)

    def find(self, direction, tax_id, name):
        """返回 (往来单位, 不能匹配的原因)。"""
        role, wrong = (
            ('客户', Partner.Kind.SUPPLIER)
            if direction == Invoice.Direction.OUTPUT
            else ('供应商', Partner.Kind.CUSTOMER)
        )
        label = f'「{name}」（税号 {tax_id}）' if tax_id else f'「{name}」'
        found = self.by_tax.get(tax_id, []) if tax_id else []
        if not found:
            same = self.by_name.get(_name(name), []) if name else []
            found = [p for p in same if not tax_id or not _tax_id(p.tax_id)]
            if same and not found:
                return None, f'{role}{label}与往来单位 {same[0].code} 同名但税号不同，请核对往来单位的税号'
        if not found:
            return None, f'往来单位中没有{role}{label}，请先在基础资料建档后重新导入'
        usable = [p for p in found if p.kind != wrong]
        if not usable:
            return None, f'往来单位 {found[0].code}{label}不是{role}，请先把类型改为“客户及供应商”'
        if len(usable) > 1:
            usable = [p for p in usable if _name(p.name) == _name(name)]
        if len(usable) != 1:
            return None, f'{role}{label}对应多个往来单位，请先合并或修正税号'
        return usable[0], ''


def _company():
    return Company.objects.filter(pk=1).first() or Company()


def _registered(direction, number):
    return Invoice.objects.filter(direction=direction, invoice_number=number, void_reason='').exists()


def _direction(row, company):
    """本公司是销方为销项，是购方为进项；税号优先，没有税号时比对名称。"""
    own_tax, own_name = _tax_id(company.tax_id), _name(company.name)
    for direction, tax_header, name_header in (
        (Invoice.Direction.OUTPUT, '销方识别号', '销方名称'),
        (Invoice.Direction.INPUT, '购方识别号', '购买方名称'),
    ):
        tax = _tax_id(_text(row.get(tax_header)))
        if (tax == own_tax) if own_tax and tax else (_name(_text(row.get(name_header))) == own_name):
            return direction
    return None


def _unregistrable(row, direction, number, raw_number, net, tax, total):
    """作废、红字和无法识别的行：返回跳过原因，可以登记时返回空。"""
    status = _text(row.get('发票状态'))
    if not number:
        return '没有发票号码'
    if isinstance(raw_number, int | float) and abs(raw_number) >= 10**15 or re.search(r'\d[eE]\+?\d', number):
        return '发票号码已被表格软件改写成数值，末位不准确，请直接上传税务系统导出的原文件'
    if direction is None:
        return '销方和购方都不是本公司'
    if None in (net, tax, total):
        return '金额、税额或价税合计不是有效数字'
    live = '；台账中该发票仍有效，请到发票台账作废' if _registered(direction, number) else ''
    if '作废' in status:
        return f'税务状态为“{status}”，不登记{live}'
    if _text(row.get('是否正数发票')) == '否' or total < 0:
        original = RED_ORIGINAL.search(_text(row.get('备注')))
        detail = f'（对应蓝字发票 {original[1]}）' if original else ''
        if original and _registered(direction, original[1]):
            return f'红字发票不自动登记{detail}；台账中该蓝字发票仍有效，全额红冲的请作废，部分红冲的请作废后按余额重登'
        return f'红字发票不自动登记{detail}，请核对蓝字发票是否需要作废或按余额重登'
    if '红冲' in status and '部分' not in status:
        return f'税务状态为“{status}”，与红字发票相抵，不登记{live}'
    if total == 0:
        return '价税合计为 0，不登记'
    if abs(net + tax - total) > CENT:
        return f'金额 {net} 加税额 {tax} 不等于价税合计 {total}'
    return ''


# 认列用：外来开票清单、台账对到税务原表的这些列，再走同一套方向、往来单位和作废红字判断。
FOREIGN_COLUMNS = [
    {'key': '发票号码', 'label': '发票号码', 'required': '必填', 'hint': '数电发票号码为 20 位'},
    {'key': '开票日期', 'label': '开票日期', 'required': '必填'},
    {'key': '销方名称', 'label': '销方名称', 'required': '必填', 'hint': '开票的一方，也叫销售方、卖方'},
    {'key': '销方识别号', 'label': '销方税号'},
    {'key': '购买方名称', 'label': '购买方名称', 'required': '必填', 'hint': '收票的一方，也叫购方、买方、客户'},
    {'key': '购方识别号', 'label': '购方税号'},
    {'key': '金额', 'label': '不含税金额', 'required': '必填', 'hint': '未税金额，不是价税合计'},
    {'key': '税额', 'label': '税额', 'required': '必填'},
    {'key': '价税合计', 'label': '价税合计', 'hint': '含税总金额'},
    {'key': '发票票种', 'label': '发票种类'},
    {'key': '发票状态', 'label': '发票状态', 'hint': '正常、作废、红冲等'},
    {'key': '备注', 'label': '备注'},
]


def _plain_number(value):
    return re.sub(r'[,，¥￥\s]', '', value)


def _from_documents(source, actor):
    """PDF、照片里的发票排成税务原表的行；第几张发票就是第几行。"""
    rows, notices, scanned = [], [], False
    for number, (page, row, doubt) in enumerate(ai_documents.invoices(source, actor), 2):
        rows.append(
            {
                '发票代码': row['code'],
                '发票号码': row['number'],
                '开票日期': row['date'],
                '销方名称': row['seller_name'],
                '销方识别号': row['seller_tax_id'],
                '购买方名称': row['buyer_name'],
                '购方识别号': row['buyer_tax_id'],
                '金额': _plain_number(row['net']),
                '税额': _plain_number(row['tax']) or '0',
                '价税合计': _plain_number(row['total']),
                '发票票种': row['type'],
                '备注': row['note'],
            }
        )
        if doubt:
            notices.append({'row': number, 'message': f'第 {page} 页发票 {row["number"]}：{doubt}'})
    headers = list(rows[0])
    info = {
        'by': 'ai',
        'provider': ai.status()['document_name'],
        'confirmed': True,
        'columns': [],
        'notices': notices,
        'doubtful': bool(notices),
    }
    table = [headers, *([row[name] for name in headers] for row in rows)]
    return {'识别结果': table}, layouts.Adapted([], info, None, True)


def recognise(actor, upload, columns, mapping):
    """返回 (转换结果, 认列结果)。税务原表直接转换；系统模板两项都为 None，由通用导入处理。"""
    keys = [key for _, key in columns]
    if sheets.is_text(upload):
        tables, adapted = _from_documents(sheets.read(upload), actor)
        return convert(upload, keys, tables), adapted
    found = None if mapping else convert(upload, keys)
    if found is not None:
        return found, None
    upload.seek(0)
    head = upload.read(8)
    upload.seek(0)
    if head.startswith((b'%PDF-', b'\xff\xd8\xff', b'\x89PNG')):
        tables, adapted = _from_documents(sheets.read(upload), actor)
        return convert(upload, keys, tables), adapted
    if not mapping:
        try:
            read_file(upload, [label for label, _ in columns], template_variants(), return_headers=True)
            return None, None
        except UnknownFormat as exc:
            original = exc
        except ValidationError:
            # 模板用错入口、行数超限等，由通用导入给出原来的提示。
            return None, None
        finally:
            upload.seek(0)
    else:
        original = None
    adapted = layouts.adapt(
        actor, 'tax-invoices', '发票清单', FOREIGN_COLUMNS, upload, mapping=mapping, original=original
    )
    names = [column['key'] for column in FOREIGN_COLUMNS]
    return convert(upload, keys, {adapted.info['sheet']: [names, *adapted.padded(names)]}), adapted


def template_variants():
    from .transfers import accepted_schemas

    return [[label for label, _ in variant] for variant in accepted_schemas('invoices')]


def convert(upload, keys, tables=None):
    """识别税务原表并转成发票导入行；不是税务原表返回 None。

    返回 {'records': [{'row', 'data', 'reason', 'matches'}], 'message'}，reason 非空的行只展示、不导入。
    """
    given = tables
    pages = tables or _sheets(upload)
    tables = {title: _table(rows) for title, rows in pages.items()}
    tables = {title: rows for title, rows in tables.items() if rows is not None}
    if not tables:
        return None
    recognised = pages is given
    details, detail_sheet, sheet, source = [], None, None, []
    for title, rows in tables.items():
        rows = [(number, row) for number, row in rows if _is_invoice(row)]
        if any(DETAIL_HEADER in row for _, row in rows):
            details, detail_sheet = rows, title
            if sheet is None:
                sheet, source = title, None
        else:
            sheet, source = title, rows
    if source is None:
        source = _merge(details)
    numbers = {_text(_number(row)) for _, row in source} - {''}
    _check_own_pages(pages, sheet, numbers)
    # 税务原表自带两页发票；在其中一页删了行、另一页没删时，说明实际读的是哪一页。
    mismatch = ''
    if details and sheet != detail_sheet:
        in_details = {_text(_number(row)) for _, row in details} - {''}
        if numbers != in_details:
            mismatch = (
                f'注意：「{sheet}」与「{detail_sheet}」两页的发票不一致，本次以「{sheet}」为准；'
                f'在「{detail_sheet}」里删除或新增的行不会生效，需要增删请改「{sheet}」。'
            )
    if not source:
        raise ValidationError({'file': '税务导出文件里没有发票明细。'})
    if len(source) > MAX_INVOICES:
        raise ValidationError(
            {'file': f'一次最多导入 {MAX_INVOICES} 张发票，本文件有 {len(source)} 张；请在税务系统按开票日期分段导出。'}
        )
    company = _company()
    directions = [_direction(row, company) for _, row in source]
    if not any(directions):
        raise ValidationError(
            {
                'file': '文件中的销方和购方都不是本公司，无法判断销项还是进项。'
                '请管理员先在「设置 → 公司资料」填写与税务系统一致的公司名称和纳税人识别号，再重新上传。'
            }
        )
    rates, partners, orders = _rates(details), _Partners(), Matcher()
    records, counts, amount = [], Counter(), Decimal('0')
    for (line, row), direction in zip(source, directions, strict=True):
        raw_number = _number(row)
        number = _text(raw_number)
        net, tax = _amount(row.get('金额')), _amount(row.get('税额'))
        total = _amount(row.get('价税合计'))
        if total is None and net is not None and tax is not None:
            total = net + tax
        reason = _unregistrable(row, direction, number, raw_number, net, tax, total)
        own_is_seller = direction != Invoice.Direction.INPUT
        other = ('购方识别号', '购买方名称') if own_is_seller else ('销方识别号', '销方名称')
        name = _text(row.get(other[1]))
        note = re.sub(r'\s*[\r\n]+\s*', '；', _text(row.get('备注')))
        partner = None
        if not reason:
            partner, reason = partners.find(direction, _tax_id(_text(row.get(other[0]))), name)
        # 已登记的发票稍后会跳过，不能占用节点和余额。
        order = None
        if partner and not _registered(direction, number):
            order = orders.suggest(direction, partner, note, total, tax_preview=True)
        # 分到几张采购单的不填单号，登记时按同样的规则自动分配。
        code = order['target_code'] if order and order['target'] else ''
        data = {
            'direction': {'output': '销项开票', 'input': '进项收票'}.get(direction, ''),
            'invoice_type': _invoice_type(_text(row.get('发票票种'))),
            'invoice_number': number,
            'invoice_date': _text(row.get('开票日期')).replace('/', '-')[:10],
            'amount': '' if total is None else str(total),
            'tax_rate': str(_tax_rate(net, tax, rates.get(number, set()))) if net and tax is not None else '',
            'tax_amount': '' if tax is None else str(tax),
            'sale': code if own_is_seller else '',
            'purchase': '' if own_is_seller else code,
            'entry': str(order['entry']) if order and order['entry'] else '',
            # 不登记的行没有匹配到编码，直接显示原表名称，便于核对是哪一家。
            'partner': partner.code if partner else name,
            'note': note[:500],
        }
        records.append(
            {
                'row': line,
                'data': {key: data.get(key, '') for key in keys},
                'reason': reason,
                'matches': {
                    'partner': name if partner else '',
                    (
                        'sale' if own_is_seller else 'purchase'
                    ): f'{order["target_name"] if order["target"] else order["target_code"]}（{order["basis"]}）'
                    if order
                    else '',
                    'entry': order['entry_title'] if order else '',
                },
            }
        )
        if not reason:
            counts[direction] += 1
            counts['linked'] += bool(order)
            amount += total
    place = f'工作表「{sheet}」' if sheet else '文件'
    usable = counts['output'] + counts['input']
    skipped = len(records) - usable
    return {
        'records': records,
        'message': f'已识别为{"发票清单" if recognised else "税务系统导出的发票清单"}，按{place}读取 {len(records)} 张发票：'
        f'销项 {counts["output"]} 张、进项 {counts["input"]} 张可登记，价税合计 {amount:.2f} 元；自动关联单据 {counts["linked"]} 张'
        + (f'；另有 {skipped} 张不登记，原因见下方。' if skipped else '。')
        + mismatch,
    }


def export_sheet(rows):
    """台账导出附带一页税务格式，表头与税务系统「发票基础信息」一致，便于逐列核对，也可重新导入。"""
    company = _company()
    own = [company.tax_id, company.name]
    body = []
    for index, row in enumerate(rows, 1):
        other = [row['partner_tax_id'], row['partner_name']]
        electronic = len(row['invoice_number']) == 20 and row['invoice_number'].isdigit()
        body.append(
            [
                index,
                '',
                '' if electronic else row['invoice_number'],
                row['invoice_number'] if electronic else '',
                *(own + other if row['direction'] == Invoice.Direction.OUTPUT else other + own),
                row['invoice_date'],
                row['amount_excl_tax'],
                row['tax_amount'],
                row['amount'],
                '',
                {'vat_special': '增值税专用发票', 'vat_normal': '增值税普通发票'}.get(row['invoice_type'], '其他票据'),
                '作废' if row['voided'] else '正常',
                '是',
                '',
                '',
                row['note'],
            ]
        )
    return (BASE_SHEET, HEADERS, body, NUMERIC)
