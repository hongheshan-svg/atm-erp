"""供应商发来的报价单、对账单：读成一行行明细和抬头信息。

表格的每一格由程序从原文件读取；列名认不出时才让 AI 只回答“哪一列是什么”。PDF 和照片由 AI 逐字抄录。
含税与否、税率、币种都由程序从抄下来的原文判断，AI 不做换算，也不下结论。
"""

import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal

from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.models import Company

from . import ai_documents, layouts, sheets
from .paper_reading import _decimal, _key, _object

RATES = {Decimal(value) for value in ('1', '3', '6', '9', '13')}
EXCLUDED = re.compile(
    r'未税|(?:不|未)包?含(?:\d+(?:\.\d+)?[%％])?的?(?:增值)?税|税前(?!价税)|税另|另[加计]税|税费另|另[加计收]\d+(?:\.\d+)?[%％]'
)
INCLUDED = re.compile(r'(?<![不未])(?<!不包)(?<!未包)包?含(?:\d+(?:\.\d+)?[%％])?的?(?:增值)?税|税价合一|已税')
RATE = re.compile(
    r'(?:税率|增值税|税点|含|普票|专票)[^0-9%％]{0,4}(\d{1,2}(?:\.\d+)?)[%％]|(\d{1,2}(?:\.\d+)?)[%％]的?(?:增值税|税|专票|普票|专用发票)'
)
FOREIGN = re.compile(r'(?<![A-Za-z])(?:USD|EUR|JPY|HKD|GBP)(?![A-Za-z])|US\$|\$|美元|美金|欧元|€|日元|港币|港元|英镑')
TEXT_ROWS = ('备注', '说明', '注:', '注：', '付款', '结算', '交货', '报价有效', '有效期', '以上')


@dataclass
class Read:
    rows: list  # [{字段: 原文, 'row': 行号, 'doubt': 原因}]
    head: dict  # supplier, currency, tax_text, price_header, tax_rate, valid_until, payment_terms, lead_time, total
    by: str  # program 只用程序读；columns AI 只认了列；document AI 抄录
    scanned: bool = False
    provider: str = ''
    skipped: list = field(default_factory=list)  # 没有当作明细的行
    layout: dict = field(default_factory=dict)  # 仅复核同一份原件时复用，不跨文件套用


def _text(value):
    if isinstance(value, float):
        return format(Decimal(str(round(value, 6))).normalize(), 'f')
    return layouts._cell(value)


def _heading(value):
    """表头去掉括号里的单位和说明，例如 单价（元） → 单价。"""
    return re.sub(r'\([^()]*\)', '', layouts._heading(value))


def number(text):
    value = re.sub(r'(元|圆)(整)?$', '', str(text or '').strip())
    return _decimal(value) if value else None


def basis(text):
    """含税还是未税；两种说法都有返回 conflict，没有写返回空。"""
    plain = re.sub(r'\s', '', str(text or ''))
    excluded, included = bool(EXCLUDED.search(plain)), bool(INCLUDED.search(plain))
    if excluded and included:
        return 'conflict'
    return 'excluded' if excluded else 'included' if included else ''


def tax_basis(head):
    """价格列的列名优先；和其他地方的说法冲突时不下结论。"""
    column, text = basis(head.get('price_header')), basis(head.get('tax_text'))
    if 'conflict' in (column, text) or (column and text and column != text):
        return 'conflict'
    return column or text


def rate(text):
    """文字里写明的唯一增值税率（百分数）；没有或有好几个返回 None。"""
    found = {Decimal(a or b) for a, b in RATE.findall(re.sub(r'\s', '', str(text or '')))} & RATES
    return found.pop() if len(found) == 1 else None


def cell_rate(value):
    """税率列的值：13%、13、0.13 都认。"""
    number_ = number(str(value or '').rstrip('%％'))
    if number_ is None:
        return None
    if 0 < number_ < 1:
        number_ *= 100
    return number_ if number_ in RATES else None


def foreign(*texts):
    found = FOREIGN.search(' '.join(str(text or '') for text in texts))
    return found[0] if found else ''


def own_company():
    return Company.objects.values_list('name', flat=True).filter(pk=1).first() or ''


# ---- 表格 ----


def _by_synonym(columns, tables):
    """常见列名直接认，不用问 AI。需要有品名或规格，并且有单价、数量或金额。"""
    for title, rows in tables.items():
        for index, row in enumerate(rows[: layouts.SCAN]):
            headings = [_heading(value) for value in row]
            mapping, used = {}, set()
            for key, column in columns.items():
                found = [
                    n
                    for name in column['names']
                    for n, heading in enumerate(headings)
                    if heading == name and n not in used
                ]
                if key == 'unit_price':
                    # 含税、未税两列都有时取含税列。
                    found.sort(key=lambda n: {'included': 0, 'excluded': 2}.get(basis(layouts._cell(row[n])), 1))
                if found:
                    mapping[key] = [found[0]]
                    used.add(found[0])
            if (
                len(mapping) >= 3
                and {'name', 'specification', 'code'} & set(mapping)
                and {'unit_price', 'quantity', 'amount'} & set(mapping)
            ):
                return title, index, mapping
    return None


def _columns(source, columns, title, actor, *, supplement=False):
    found = _by_synonym(columns, source.sheets)
    if found:
        sheet, index, known = found
        required = (
            {'order', 'date', 'quantity', 'unit_price', 'amount'}
            if 'amount' in columns
            else {'order', 'quantity', 'unit_price'}
        )
        missing = (required & columns.keys()) - known.keys()
        if not supplement or not missing or not ai.status()['ready']:
            return (*found, 'program')
        # 只问未知表头，不发送供应商抬头和业务数据，不允许模型重排已识别的列。
        header = source.sheets[sheet][index]
        occupied = {n for numbers in known.values() for n in numbers}
        unknown = [n for n, value in enumerate(header) if n not in occupied and layouts._cell(value)]
        if 'unit_price' not in columns and 'amount' not in columns:
            # 仓库送货表不能将价格、金额等财务字段补认成采购号或数量。
            unknown = [
                n
                for n in unknown
                if not re.search(r'价|金额|税|货款|余额|成本|price|amount|cost', layouts._cell(header[n]), re.I)
            ]
        if not unknown:
            return (*found, 'program')
        wanted = [
            {'key': key, 'label': columns[key]['label'], 'hint': columns[key].get('hint', ''), 'required': False}
            for key in sorted(missing)
        ]
        try:
            _, _, added = layouts._ask(title, wanted, {'表头': [[header[n] for n in unknown]]}, source, actor)
        except ValidationError:
            return (*found, 'program')
        extra = {key: [unknown[indices[0]]] for key, indices in added.items() if key in missing and len(indices) == 1}
        return (sheet, index, {**known, **extra}, 'columns' if extra else 'program')
    if not ai.status()['ready']:
        raise ValidationError(
            {
                'file': '这份表格的表头认不出来，要靠 AI 认列，目前没有启用。请管理员在“设置 → AI 识别”里选择服务商，或手工处理。'
            }
        )
    wanted = [
        {'key': key, 'label': column['label'], 'hint': column.get('hint', ''), 'required': False}
        for key, column in columns.items()
    ]
    return (*layouts._ask(title, wanted, source.sheets, source, actor), 'columns')


def _labelled(lines, labels):
    """“付款方式：月结 30 天”，或者标签单独一格、内容在右边一格。"""
    for cells in lines:
        for index, cell in enumerate(cells):
            found = re.search(rf'(?:{labels})\s*[:：]\s*([^；;。\n]*)', cell)
            if found and found[1].strip():
                return found[1].strip()
            if found or re.fullmatch(rf'(?:{labels})', cell.strip()):
                if index + 1 < len(cells):
                    return cells[index + 1].strip()
    return ''


def _supplier(lines):
    named = _labelled(lines, '供应商名称|供应商|供货单位|供货方|供方|报价单位|报价方|销售方|卖方')
    if named:
        return named
    own = _key(own_company())
    for cells in lines:
        for index, cell in enumerate(cells):
            before = ''.join(cells[:index])[-8:] + cell[:8]
            if re.search(r'客户|需方|买方|收货|购货|采购方|致|TO', before, re.I):
                continue
            found = re.search(r'[\u4e00-\u9fa5（）()A-Za-z0-9]{2,}(?:公司|工厂|商行|经营部)', cell)
            if found and not (own and own == _key(found[0])):
                return found[0]
    return ''


def _statement_order(lines, header_index, header, where, rows):
    """单张 PO 写在抬头时，要求明确标签、唯一编号且明细没有另一套单号。"""
    label = r'(?:客户)?(?:采购单号|采购订单号|采购编号|原\s*PO(?:号)?|PO号|PO编号|PO\s*NO\.?|PO)'
    found = set()
    for line_no, cells in enumerate(lines):
        for i, cell in enumerate(cells):
            value = unicodedata.normalize('NFKC', cell).strip()
            hit = re.fullmatch(rf'{label}\s*(?::\s*(.*))?', value, re.I)
            if not hit:
                continue
            raw = hit[1] or (cells[i + 1] if i + 1 < len(cells) else '')
            code = unicodedata.normalize('NFKC', raw).strip().upper()
            pattern = r'[A-Z0-9][A-Z0-9_./-]{0,29}'
            if line_no >= header_index or not re.fullmatch(pattern, code):
                return {'order_conflict': True}
            # 有的表把多个编号拆在同一行的相邻格，不能只取第一个。
            following = cells[i + (1 if hit[1] else 2) :]
            if any(re.fullmatch(pattern, unicodedata.normalize('NFKC', v).strip().upper()) for v in following):
                return {'order_conflict': True}
            found.add(code)
    if not found:
        return {}
    if len(found) != 1:
        return {'order_conflict': True}
    code = found.pop()
    if 'order' in where:
        if any(unicodedata.normalize('NFKC', row['order']).strip().upper() != code for row in rows):
            return {'order_conflict': True}
        return {}
    if any(re.search(r'采购|订单|订货|\bPO\b', cell, re.I) for cell in header):
        return {'order_conflict': True}
    for row in rows:
        row['order'] = code
    return {'header_order': code}


def _table(source, columns, title, actor, *, supplement=False, layout=None):
    if layout:
        sheet, index, mapping, by = layout['sheet'], layout['index'], layout['mapping'], 'columns'
    else:
        sheet, index, mapping, by = _columns(source, columns, title, actor, supplement=supplement)
    table, copies = source.sheets[sheet], source.copies.get(sheet, ())
    header = [layouts._cell(value) for value in table[index]]
    where = {key: numbers[0] for key, numbers in mapping.items()}
    lines, rows, totals, skipped = [], [], [], []

    def distinct(row):
        return list(dict.fromkeys(text for text in map(_text, row) if text))

    lines.extend(distinct(row) for row in table[:index])
    for line, row in enumerate(table[index + 1 :], index + 2):
        cells = distinct(row)
        if not cells or [layouts._cell(value) for value in row] == header:
            continue
        values = {key: _text(row[n]) for key, n in where.items()}
        shared = [key for key in ('quantity', 'amount') if (line - 1, where.get(key)) in copies]
        values.update(dict.fromkeys(shared, ''))
        first = re.sub(r'\s', '', cells[0])
        summary = first.startswith(layouts.FOOTERS)
        if summary or first.startswith(TEXT_ROWS) or len(cells) == 1:
            lines.append(cells)
            if summary:
                totals.append(values.get('amount', ''))
                skipped.append(f'第 {line} 行“{cells[0][:20]}”是合计行')
            continue
        if not any(values.get(key) for key in ('name', 'specification', 'code')):
            lines.append(cells)
            skipped.append(f'第 {line} 行“{cells[0][:20]}”没有品名和规格')
            continue
        doubt = '数量或金额和上一行合并成了一格，请逐行核对' if shared else ''
        rows.append({**values, 'row': line, 'doubt': doubt})
    for name, other in source.sheets.items():
        if name != sheet:
            lines.extend(distinct(row) for row in other[: layouts.SCAN])
    price = where.get('unit_price')
    text = '；'.join(' '.join(cells) for cells in lines)
    head = {
        'supplier': _supplier(lines),
        'currency': foreign(text, *header, *(row.get('unit_price') for row in rows)),
        'tax_text': '；'.join(' '.join(cells) for cells in lines if '税' in ''.join(cells)),
        'price_header': header[price] if price is not None else '',
        'tax_rate': str(rate(text) or ''),
        'valid_until': _labelled(lines, '报价有效期至|报价有效期|有效期至|有效期'),
        'payment_terms': _labelled(lines, '付款条件|付款方式|付款条款|结算方式'),
        'lead_time': _labelled(lines, '交货周期|交货期|交货时间|货期|交期'),
        'lead_header': header[where['lead_time']] if where.get('lead_time') is not None else '',
        'amount_header': header[where['amount']] if where.get('amount') is not None else '',
        'total': totals[-1] if totals else '',
    }
    if 'order' in columns and 'amount' in columns:
        head.update(_statement_order(lines, index, header, where, rows))
    if supplement:
        if 'unit_price' in columns and 'amount' not in columns:
            head['inquiry_label'] = _labelled(lines, '询价单编号|询价单号|询价编号')
            head['inquiry_codes'] = sorted(set(re.findall(r'(?<![A-Z0-9])XJ[0-9]+(?![A-Z0-9])', text.upper())))
            head['merged_price'] = any(col == price for _, col in copies)
        head['multiple_sheets'] = any(name != sheet and len(other) > 1 for name, other in source.sheets.items())
        head['multiple_totals'] = len(totals) > 1
        head['number'] = _labelled(lines, '送货单号|发货单号|出库单号')
        head['order'] = _labelled(lines, '采购单号|采购订单号|原PO号|PO号')
        head['date'] = _labelled(lines, '送货日期|发货日期|出库日期')
        head['order_column'] = 'order' in where
    # 月度对账复验只读原件，程序认出的列也需留档，避免下一次意外触发模型。
    layout = (
        {'sheet': sheet, 'index': index, 'mapping': mapping}
        if by == 'columns' or (supplement and 'amount' in columns)
        else {}
    )
    return Read(rows, head, by, provider=ai.status()['name'] if by == 'columns' else '', skipped=skipped, layout=layout)


# ---- PDF 和照片 ----


def _document(source, rules, head_fields, line_fields, purpose, actor):
    schema = _object(head_fields, lines={'type': 'array', 'items': _object(line_fields)})
    parts, answers = ai_documents._ask(source, rules, schema, actor=actor, purpose=purpose)
    head = {}
    for name in head_fields:
        values = list(dict.fromkeys(str(a[name]).strip()[:200] for a in answers if str(a[name]).strip()))
        # 税务说法每页都要看，免得漏掉相互矛盾的备注。
        head[name] = '；'.join(values) if name in ('tax_text', 'currency') else (values[0] if values else '')
    rows = []
    for page, answer in zip(parts, answers, strict=True):
        for raw in answer['lines']:
            row = {name: str(raw[name]).strip()[:200] for name in line_fields}
            if not any(row.get(key) for key in ('name', 'specification', 'code')):
                continue
            checked = [row.get(key, '') for key in ('quantity', 'unit_price', 'amount')]
            rows.append({**row, 'row': len(rows) + 1, 'doubt': ai_documents._doubt(page, checked)})
    head['currency'] = foreign(
        head.get('currency'), head.get('price_header'), head.get('tax_text'), *(row.get('unit_price') for row in rows)
    )
    return Read(rows, head, 'document', any(page.scanned for page in parts), ai.status()['document_name'])


def read(
    upload, *, columns, title, rules, head_fields, line_fields, purpose, actor, limit, supplement=False, layout=None
):
    """columns: {字段: {label, names, hint}}，用于表格；head_fields/line_fields: {字段: 说明}，用于 PDF 和照片。"""
    source = sheets.read(upload)
    if layout and source.kind != sheets.TABLE:
        raise ValidationError({'file': '原件格式不符合已记录的表头，请人工核对。'})
    if source.kind == sheets.TABLE:
        result = _table(source, columns, title, actor, supplement=supplement, layout=layout)
    else:
        wording = '\n'.join(f'{name}：{label}' for name, label in {**head_fields, **line_fields}.items())
        result = _document(source, f'{rules}\n字段说明：\n{wording}', head_fields, line_fields, purpose, actor)
    if not result.rows:
        raise ValidationError({'file': '没有在文件里找到明细行，请确认文件，照片拍清楚后重试，或手工处理。'})
    if len(result.rows) > limit:
        raise ValidationError({'file': f'一次最多识别 {limit} 行明细，请拆分后上传。'})
    return result


def spec_key(value):
    """规格比对：忽略大小写、空格、括号和乘号写法；小数点、横线、斜杠保留，Φ1.5 和 Φ15 不能当成一样。"""
    return re.sub(r'[×＊*]', 'X', re.sub(r'[()（）、;；:：]', '', ai_documents._plain(value).upper()))
