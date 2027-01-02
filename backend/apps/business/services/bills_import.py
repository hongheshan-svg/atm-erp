"""承兑汇票导入：同时支持 ERP 标准模板（XLSX/CSV）与银行原始电票导出表（CSV/XLSX/XLS）。"""

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

import xlrd
from django.core import signing
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.models import Company
from apps.core.permissions import FINANCE, project_allowed, require_role

from ..models import AcceptanceBill, BankAccount, Project
from . import bills, layouts
from .bank_suggest import Context
from .bom_import import MAX_BYTES, UnknownFormat, message, read_xlsx
from .import_feedback import template_hint
from .import_guides import guide, template_document

BILL_MAX_ROWS = 3000
BILL_MAX_COLS = 36
FOOTER_PREFIXES = ('合计', '汇总', '总计', '共', '打印时间', '制表时间', '查询时间')

STANDARD_COLUMNS = [
    ('票据种类', 'bill_type'),
    ('收付方向', 'direction'),
    ('票据包号码', 'bill_no'),
    ('子票区间', 'sub_range'),
    ('交易金额', 'amount'),
    ('交易日期', 'trade_date'),
    ('交易对手', 'counterparty'),
    ('票据出票日期', 'issue_date'),
    ('票据到期日', 'maturity_date'),
    ('出票人全称', 'drawer'),
    ('承兑行/人全称', 'acceptor'),
    ('收款人全称', 'payee'),
    ('本方账号', 'account'),
    ('业务类型', 'business_type'),
    ('项目编号', 'project'),
    ('备注', 'note'),
]
STANDARD_HEADERS = [label for label, _ in STANDARD_COLUMNS]

# 其他格式的票据清单：比标准模板多一个“处理结果”，没有它就分不清哪些票被拒签、撤回或失败。
RESULT_HINT = '票据是否签收成功，例如 签收成功、已签收；拒绝签收、撤回、失败的会跳过。文件里没有时必须由人核实'
FOREIGN_COLUMNS = [
    {
        'key': key,
        'label': label,
        'required': '必填'
        if key in {'bill_type', 'direction', 'bill_no', 'amount', 'trade_date', 'counterparty'}
        else '',
        'hint': {
            'bill_type': '银行承兑汇票或商业承兑汇票',
            'direction': '收票还是付票，也可能叫操作类型；不是业务类型',
            'bill_no': '票据（包）号码，通常 30 位',
            'counterparty': '把票交给我方或从我方收票的单位，不是出票人或承兑人，除非文件里只有这一方',
            'business_type': '例如 背书转让、贴现、质押、提示付款',
            'project': '系统项目编号',
        }.get(key, ''),
    }
    for label, key in STANDARD_COLUMNS
] + [{'key': 'process_result', 'label': '处理结果', 'required': '必填', 'hint': RESULT_HINT}]
SIGNED = {'已签收', '背书已签收', '提示收票已签收', '签收'}

BILL_TYPE_MAP = {
    '银承': AcceptanceBill.BillType.BANK,
    '银行承兑': AcceptanceBill.BillType.BANK,
    '银行承兑汇票': AcceptanceBill.BillType.BANK,
    '电子银行承兑汇票': AcceptanceBill.BillType.BANK,
    '电银': AcceptanceBill.BillType.BANK,
    'AC01': AcceptanceBill.BillType.BANK,
    'bank_acceptance': AcceptanceBill.BillType.BANK,
    '商承': AcceptanceBill.BillType.COMMERCIAL,
    '商业承兑': AcceptanceBill.BillType.COMMERCIAL,
    '商业承兑汇票': AcceptanceBill.BillType.COMMERCIAL,
    '电子商业承兑汇票': AcceptanceBill.BillType.COMMERCIAL,
    '电商': AcceptanceBill.BillType.COMMERCIAL,
    'AC02': AcceptanceBill.BillType.COMMERCIAL,
    'commercial_acceptance': AcceptanceBill.BillType.COMMERCIAL,
}
DIRECTION_MAP = {
    '收票': AcceptanceBill.Direction.IN,
    '收入': AcceptanceBill.Direction.IN,
    '签收': AcceptanceBill.Direction.IN,
    '转入': AcceptanceBill.Direction.IN,
    '背书入': AcceptanceBill.Direction.IN,
    'in': AcceptanceBill.Direction.IN,
    '付票': AcceptanceBill.Direction.OUT,
    '支出': AcceptanceBill.Direction.OUT,
    '申请': AcceptanceBill.Direction.OUT,
    '转出': AcceptanceBill.Direction.OUT,
    '背书出': AcceptanceBill.Direction.OUT,
    'out': AcceptanceBill.Direction.OUT,
}
BILL_TYPE_LABELS = dict(AcceptanceBill.BillType.choices)
DIRECTION_LABELS = dict(AcceptanceBill.Direction.choices)
NON_SETTLEMENT_BIZ = {'提示付款', '贴现', '质押', '解质押', '追索', '保证'}
SCIENTIFIC_RE = re.compile(r'^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$')


def _text(value):
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip().lstrip('\t')


def _parse_amount(value):
    raw = _text(value).replace(',', '')
    if not raw:
        raise ValidationError('交易金额不能为空。')
    try:
        parsed = Decimal(raw)
        if (
            not parsed.is_finite()
            or parsed <= 0
            or parsed >= Decimal('1e16')
            or parsed != parsed.quantize(Decimal('.01'))
        ):
            raise ValueError
        return parsed.quantize(Decimal('.01'))
    except (ValueError, InvalidOperation) as exc:
        raise ValidationError('交易金额须为大于 0 的有效数字，最多两位小数。') from exc


def _parse_date(value, label, *, required=True, no_future=False):
    raw = _text(value)
    if not raw:
        if required:
            raise ValidationError(f'{label}不能为空。')
        return ''
    cleaned = raw.replace('/', '-').split(' ')[0]
    if re.fullmatch(r'\d{8}', cleaned):
        cleaned = f'{cleaned[:4]}-{cleaned[4:6]}-{cleaned[6:8]}'
    try:
        parsed = datetime.strptime(cleaned, '%Y-%m-%d').date()
    except ValueError as exc:
        raise ValidationError(f'{label}格式不正确（请使用 YYYY-MM-DD）。') from exc
    if no_future and parsed > timezone.localdate():
        raise ValidationError(f'{label}不能晚于今天。')
    return parsed.isoformat()


def _check_not_scientific(value, label):
    if value and SCIENTIFIC_RE.match(value):
        raise ValidationError(
            f'{label}被表格软件转换成了科学计数法（{value}），请按文本保留完整号码或直接上传网银原始文件。'
        )


def _decode_csv(content):
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            text_content = content.decode(encoding)
            return list(csv.reader(io.StringIO(text_content)))
        except UnicodeDecodeError:
            continue
    raise ValidationError({'file': 'CSV 文件编码不支持，请使用 UTF-8 或银行导出的原始编码（GBK/GB18030）。'})


def _read_xls(content):
    book = xlrd.open_workbook(file_contents=content, on_demand=True)
    try:
        if book.nsheets != 1:
            raise ValidationError({'file': '请保留一个工作表。'})
        sheet = book.sheet_by_index(0)
        if sheet.nrows > BILL_MAX_ROWS or sheet.ncols > BILL_MAX_COLS:
            raise ValidationError({'file': f'表格最多 {BILL_MAX_ROWS} 行、{BILL_MAX_COLS} 列。'})
        rows = []
        for r in range(sheet.nrows):
            row = []
            for c in range(sheet.ncols):
                cell_type = sheet.cell_type(r, c)
                val = sheet.cell_value(r, c)
                if cell_type == xlrd.XL_CELL_DATE:
                    val = xlrd.xldate_as_datetime(val, book.datemode).date().isoformat()
                elif cell_type == xlrd.XL_CELL_NUMBER and val == int(val) and abs(val) < 1e15:
                    val = str(int(val))
                row.append(val)
            rows.append(row)
        return rows
    finally:
        book.release_resources()


def _read_upload(upload):
    if upload is None or not hasattr(upload, 'read'):
        raise ValidationError({'file': '请选择承兑汇票标准模板（CSV/XLSX）或银行导出的电票明细文件（CSV/XLS/XLSX）。'})
    content = upload.read(MAX_BYTES + 1)
    if not content or len(content) > MAX_BYTES:
        raise ValidationError({'file': '文件不能为空且不能超过 5 MB。'})
    suffix = Path(upload.name).suffix.lower()
    try:
        if suffix == '.csv':
            rows = _decode_csv(content)
            if len(rows) > BILL_MAX_ROWS:
                raise ValidationError({'file': f'一次最多导入 {BILL_MAX_ROWS} 行。'})
        elif suffix == '.xlsx':
            rows = read_xlsx(content, BILL_MAX_COLS, max_rows=BILL_MAX_ROWS)
        elif suffix == '.xls':
            rows = _read_xls(content)
        else:
            raise UnknownFormat({'file': '仅支持 CSV、XLSX 或 XLS 格式的承兑汇票文件。'})
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError({'file': '表格损坏、加密或格式不支持，请重新下载模板或重新从网银导出。'}) from exc
    if not rows:
        raise ValidationError({'file': '表格不能为空。'})
    return content, rows


def _trim_header(row):
    header = [_text(v) for v in row]
    while header and not header[-1]:
        header.pop()
    return header


def _detect_bank_raw(rows):
    """识别银行企业网银导出的新一代电票/承兑汇票明细表头，返回 (header_idx, col_map)。"""
    amount_keys = ('交易金额（元）', '交易金额(元)', '交易金额', '票面金额（元）', '票面金额(元)', '票面金额')
    for idx, row in enumerate(rows[:15]):
        header = _trim_header(row)
        cols = {name: i for i, name in enumerate(header) if name}
        amt_col = next((cols[k] for k in amount_keys if k in cols), None)
        if amt_col is None:
            continue
        bill_no_col = cols.get('票据包号码', cols.get('票据号码'))
        counterparty_col = cols.get('交易对手名称', cols.get('交易对手'))
        if (
            bill_no_col is not None
            and counterparty_col is not None
            and '票据种类' in cols
            and '交易日期' in cols
            and '操作类型' in cols
        ):
            return (
                idx,
                {
                    'bill_no': bill_no_col,
                    'sub_range': cols.get('子票区间'),
                    'org_name': cols.get('机构名称'),
                    'account': cols.get('账号', cols.get('本方账号')),
                    'bill_type': cols['票据种类'],
                    'amount': amt_col,
                    'counterparty': counterparty_col,
                    'maturity_date': cols.get('票据到期日', cols.get('到期日期')),
                    'issue_date': cols.get('票据出票日期', cols.get('出票日期')),
                    'drawer_account': cols.get('出票人账号'),
                    'drawer': cols.get('出票人全称'),
                    'drawer_bank_no': cols.get('出票人开户行行号'),
                    'acceptor': cols.get('承兑行/人全称', cols.get('承兑人全称')),
                    'acceptor_account': cols.get('承兑行/人账号'),
                    'acceptor_bank_no': cols.get('承兑行/人开户行号'),
                    'payee_account': cols.get('收款人账号'),
                    'payee': cols.get('收款人全称'),
                    'payee_bank_no': cols.get('收款人开户行行号'),
                    'trade_date': cols['交易日期'],
                    'op_type': cols['操作类型'],
                    'biz_type': cols.get('业务类型'),
                    'process_result': cols.get('处理结果'),
                    'note': cols.get('备注'),
                    'op_action': cols.get('操作'),
                    'auto_sign': cols.get('是否自动签收'),
                    'history_status': cols.get('票据历史状态'),
                },
            )
    return None, None


def _cell(row, col_idx):
    if col_idx is None or col_idx >= len(row):
        return ''
    return _text(row[col_idx])


def _bank_row_skip_reason(biz_type, process_result, op_action):
    """银行电票查询导出包含失败、拒绝签收及非收付票交易；这些行自动跳过并在预览注明原因。"""
    if biz_type in NON_SETTLEMENT_BIZ:
        return f'非收付票交易（{biz_type}，跳过）'
    if '失败' in process_result or re.search(r'未成功|不成功|未签收|待签收|未生效|待确认|处理中', process_result):
        return f'交易未生效（{process_result}，跳过）'
    if re.search(r'拒绝|撤销|拒签|撤回|退回|作废', op_action + process_result):
        return f'交易未生效（{process_result or op_action}，跳过）'
    if process_result and '成功' not in process_result and process_result not in SIGNED | {'对方已签收'}:
        return f'交易未生效（{process_result}，跳过）'
    return ''


def _fingerprint(data):
    identity = [
        data['bill_type'],
        data['direction'],
        data['bill_no'],
        data['sub_range'],
        data['trade_date'],
        data['amount'],
        data['counterparty'],
        data['account'],
    ]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def _existing_bill(data, *, lock=False):
    queryset = AcceptanceBill.objects.select_for_update() if lock else AcceptanceBill.objects.all()
    return (
        queryset.filter(
            void_reason='',
            direction=data['direction'],
            bill_no=data['bill_no'],
            sub_range=data['sub_range'],
            trade_date=data['trade_date'],
        )
        .order_by('pk')
        .first()
    )


def _validate_lengths(data):
    limits = [
        ('bill_no', 64, '票据包号码'),
        ('sub_range', 35, '子票区间'),
        ('counterparty', 150, '交易对手'),
        ('drawer', 150, '出票人全称'),
        ('acceptor', 150, '承兑行/人全称'),
        ('payee', 150, '收款人全称'),
        ('account', 100, '本方账号'),
        ('business_type', 40, '业务类型'),
        ('note', 500, '备注'),
    ]
    for field, limit, label in limits:
        if len(data.get(field) or '') > limit:
            raise ValidationError(f'{label}超过 {limit} 字符，请核对原文件。')


def _display_row(data, bill_type_code, direction_code):
    return {
        'trade_date': data.get('trade_date', ''),
        'bill_type': BILL_TYPE_LABELS.get(bill_type_code, bill_type_code),
        'direction': DIRECTION_LABELS.get(direction_code, direction_code),
        'bill_no': data.get('bill_no', ''),
        'sub_range': data.get('sub_range', ''),
        'counterparty': data.get('counterparty', ''),
        'amount': data.get('amount', ''),
        'maturity_date': data.get('maturity_date', ''),
        'acceptor': data.get('acceptor', ''),
        'account': data.get('account', ''),
        'note': data.get('note', ''),
    }


INTAKE_COLUMNS = [
    *STANDARD_COLUMNS,
    ('机构名称', 'org_name'),
    ('处理结果', 'process_result'),
    ('操作', 'operation_action'),
    ('票据历史状态', 'history_status'),
]


def _resolve_project(actor, code):
    if not code:
        return None
    project = Project.objects.filter(code=code).first()
    if project is None or not project_allowed(actor, project, FINANCE):
        raise ValidationError('项目编号不存在或不在你的权限范围内。')
    return project.pk


def _adapt(actor, upload, mapping, original):
    upload.seek(0)
    return layouts.adapt(actor, 'bills', '承兑汇票清单', FOREIGN_COLUMNS, upload, mapping=mapping, original=original)


def _known(rows):
    """既不是标准模板也不是网银原表时报错；拿错其他导入模板的直接指出，不去问 AI。"""
    header0 = _trim_header(rows[0])
    if header0 == STANDARD_HEADERS or _detect_bank_raw(rows)[0] is not None:
        return
    hint = template_hint(header0)
    if hint:
        raise ValidationError(
            {
                'file': f'这是{hint["title"]}模板，请到{hint["title"]}导入入口。{hint["entry"]}。切换后请重新选择文件。',
                'template_hint': hint,
            }
        )
    raise UnknownFormat(
        {
            'file': '未识别支持的承兑汇票表头。请上传系统下载的标准承兑汇票模板，或直接上传银行导出的原始电票明细表（含票据包号码、票据种类、交易金额、交易对手名称、交易日期、操作类型等列）。'
        }
    )


def _foreign_result(value):
    if not value:
        raise ValidationError(
            '没有处理结果，无法确认这张票是否签收成功。请对应“处理结果”列；'
            '文件里没有这一列时，逐张核实后在“处理结果”统一填写 签收成功。'
        )
    if '成功' in value and re.search(r'[未不待]', value):
        return f'失败：{value}'
    return '签收成功' if value in SIGNED else value


def parse(actor, upload):
    return _parse(actor, upload, None)[:3]


def _parse(actor, upload, mapping):
    adapted = None
    if mapping:
        adapted = _adapt(actor, upload, mapping, None)
    else:
        try:
            content, rows = _read_upload(upload)
            _known(rows)
        except UnknownFormat as exc:
            adapted = _adapt(actor, upload, None, exc)
    if adapted:
        upload.seek(0)
        content = upload.read()
        keys = [column['key'] for column in FOREIGN_COLUMNS]
        rows = [[''], *adapted.padded(keys)]
        if len(rows) > BILL_MAX_ROWS:
            raise ValidationError({'file': f'一次最多导入 {BILL_MAX_ROWS} 行。'})
    sha = hashlib.sha256(content).hexdigest()
    filename = Path(upload.name).name

    header0 = _trim_header(rows[0])
    bank_idx, col_map = _detect_bank_raw(rows) if not adapted else (None, None)
    if adapted:
        mode, start_idx = 'foreign', 1
        col_map = defaultdict(lambda: None, {key: index for index, key in enumerate(keys)})
        col_map.update(op_type=col_map['direction'], biz_type=col_map['business_type'])
    elif header0 == STANDARD_HEADERS:
        mode = 'template'
        start_idx = 1
    else:
        mode = 'bank_raw'
        start_idx = bank_idx + 1
    if mode == 'template':
        col_map = {key: i for i, (_, key) in enumerate(STANDARD_COLUMNS)}
    records = []
    errors = []
    seen_keys = set()
    income_amt = expense_amt = Decimal('0.00')
    income_count = expense_count = 0
    bank_bill_count = commercial_bill_count = 0
    skipped_invalid = skipped_existing = 0

    for row_no, row in enumerate(rows[start_idx:], start_idx + 1):
        if not any(_text(v) for v in row):
            continue
        first_non_empty = next((_text(v) for v in row if _text(v)), '')
        if first_non_empty.startswith(FOOTER_PREFIXES):
            continue
        try:
            if mode != 'template':
                raw_type = _cell(row, col_map['bill_type'])
                raw_op = _cell(row, col_map['op_type'])
                biz_type = _cell(row, col_map['biz_type'])
                process_result = _cell(row, col_map['process_result'])
                if adapted:
                    process_result = _foreign_result(process_result)
                op_action = _cell(row, col_map['op_action'])
                bill_no = _cell(row, col_map['bill_no'])
                sub_range = _cell(row, col_map['sub_range'])
                account = _cell(row, col_map['account'])
                counterparty = _cell(row, col_map['counterparty'])
                drawer = _cell(row, col_map['drawer'])
                acceptor = _cell(row, col_map['acceptor'])
                payee = _cell(row, col_map['payee'])
                note = _cell(row, col_map['note'])
                raw_amount = _cell(row, col_map['amount'])
                raw_trade_date = _cell(row, col_map['trade_date'])
                raw_issue_date = _cell(row, col_map['issue_date'])
                raw_maturity_date = _cell(row, col_map['maturity_date'])
                project_code = _cell(row, col_map['project']) if adapted else ''

                skip_status = _bank_row_skip_reason(biz_type, process_result, op_action)
                if skip_status:
                    bill_type_code = BILL_TYPE_MAP.get(raw_type, raw_type)
                    direction_code = DIRECTION_MAP.get(raw_op, raw_op)
                    preview_data = _display_row(
                        {
                            'trade_date': raw_trade_date,
                            'bill_no': bill_no,
                            'sub_range': sub_range,
                            'counterparty': counterparty,
                            'amount': raw_amount,
                            'maturity_date': raw_maturity_date,
                            'acceptor': acceptor,
                            'account': account,
                            'note': note,
                        },
                        bill_type_code,
                        direction_code,
                    )
                    records.append(
                        {
                            'row': row_no,
                            'status': skip_status,
                            'skip': 'invalid',
                            'data': preview_data,
                            'payload': None,
                            'source': {},
                            'fingerprint': '',
                        }
                    )
                    skipped_invalid += 1
                    continue

                source = {
                    'mode': mode,
                    'file': filename,
                    'file_sha256': sha,
                    'row': row_no,
                    'org_name': _cell(row, col_map['org_name']),
                    'drawer_account': _cell(row, col_map['drawer_account']),
                    'drawer_bank_no': _cell(row, col_map['drawer_bank_no']),
                    'acceptor_account': _cell(row, col_map['acceptor_account']),
                    'acceptor_bank_no': _cell(row, col_map['acceptor_bank_no']),
                    'payee_account': _cell(row, col_map['payee_account']),
                    'payee_bank_no': _cell(row, col_map['payee_bank_no']),
                    'operation_type': raw_op,
                    'business_type': biz_type,
                    'process_result': process_result,
                    'operation_action': op_action,
                    'auto_sign': _cell(row, col_map['auto_sign']),
                    'history_status': _cell(row, col_map['history_status']),
                }
            else:
                if any(_text(v) for v in row[len(STANDARD_COLUMNS) :]):
                    raise ValidationError('数据列数不能超过表头。')
                padded = list(row[: len(STANDARD_COLUMNS)]) + [''] * max(0, len(STANDARD_COLUMNS) - len(row))
                raw_map = {key: _text(val) for (_, key), val in zip(STANDARD_COLUMNS, padded, strict=True)}
                raw_type = raw_map['bill_type']
                raw_op = raw_map['direction']
                bill_no = raw_map['bill_no']
                sub_range = raw_map['sub_range']
                raw_amount = raw_map['amount']
                raw_trade_date = raw_map['trade_date']
                counterparty = raw_map['counterparty']
                raw_issue_date = raw_map['issue_date']
                raw_maturity_date = raw_map['maturity_date']
                drawer = raw_map['drawer']
                acceptor = raw_map['acceptor']
                payee = raw_map['payee']
                account = raw_map['account']
                biz_type = raw_map['business_type']
                project_code = raw_map['project']
                note = raw_map['note']
                source = {'mode': 'template', 'file': filename, 'file_sha256': sha, 'row': row_no}

            bill_type = BILL_TYPE_MAP.get(raw_type)
            if not bill_type:
                raise ValidationError('票据种类须填写银行承兑（银承）或商业承兑（商承）。')
            direction = DIRECTION_MAP.get(raw_op)
            if not direction:
                raise ValidationError('收付方向须填写收票（签收）或付票（申请）。')
            if not adapted:
                for field in ('bill_no', 'account'):
                    index = col_map[field]
                    value = row[index] if index is not None and index < len(row) else None
                    if isinstance(value, (int, float)) and abs(value) >= 10**15:
                        raise ValidationError('票号或账号以长数字保存，可能已丢失精度。请从原始文件按文本重新导出。')
            _check_not_scientific(bill_no, '票据包号码')
            _check_not_scientific(account, '本方账号')
            if not bill_no:
                raise ValidationError('票据包号码不能为空。')
            if not counterparty:
                raise ValidationError('交易对手不能为空。')

            parsed_amount = _parse_amount(raw_amount)
            trade_date = _parse_date(raw_trade_date, '交易日期', required=True, no_future=True)
            issue_date = _parse_date(raw_issue_date, '票据出票日期', required=False)
            maturity_date = _parse_date(raw_maturity_date, '票据到期日', required=False)
            if issue_date and maturity_date and maturity_date < issue_date:
                raise ValidationError('票据到期日不能早于出票日期。')

            project_id = _resolve_project(actor, project_code)
            payload = {
                'bill_type': bill_type,
                'direction': direction,
                'bill_no': bill_no,
                'sub_range': sub_range,
                'amount': str(parsed_amount),
                'trade_date': trade_date,
                'issue_date': issue_date,
                'maturity_date': maturity_date,
                'counterparty': counterparty,
                'drawer': drawer,
                'acceptor': acceptor,
                'payee': payee,
                'account': account,
                'business_type': biz_type,
                'note': note,
                **({'project': project_id} if project_id is not None else {}),
            }
            _validate_lengths(payload)

            dedup_key = (direction, bill_no, sub_range, trade_date)
            if dedup_key in seen_keys:
                raise ValidationError('文件内有重复的有效票据记录，请核对原文件。')
            seen_keys.add(dedup_key)

            prior = _existing_bill(payload)
            if prior is not None:
                if prior.bill_type != bill_type or prior.amount != parsed_amount:
                    raise ValidationError(
                        '已有相同方向、票据包号码、子票区间与交易日期的有效记录，但金额或票据种类不同，请核对原记录。'
                    )
                status = '已登记（跳过）'
                skip_flag = 'existing'
                skipped_existing += 1
            else:
                status = '可导入'
                skip_flag = ''
                if direction == AcceptanceBill.Direction.IN:
                    income_amt += parsed_amount
                    income_count += 1
                else:
                    expense_amt += parsed_amount
                    expense_count += 1
                if bill_type == AcceptanceBill.BillType.BANK:
                    bank_bill_count += 1
                else:
                    commercial_bill_count += 1

            records.append(
                {
                    'row': row_no,
                    'status': status,
                    'skip': skip_flag,
                    'data': {
                        **_display_row(payload, bill_type, direction),
                        'project': project_code,
                        'drawer': drawer,
                        'payee': payee,
                        'issue_date': issue_date,
                        'business_type': biz_type,
                        **{
                            key: source.get(key, '')
                            for key in ('org_name', 'process_result', 'operation_action', 'history_status')
                        },
                    },
                    'payload': payload,
                    'source': source,
                    'fingerprint': _fingerprint(payload),
                }
            )
        except ValidationError as exc:
            errors.append({'row': row_no, 'message': message(exc.detail)})

    if not records and not errors:
        errors.append({'row': 0, 'message': '文件没有可导入明细。请确认数据行不为空。'})

    mode_label = {'bank_raw': '银行原始电票明细表', 'foreign': '其他格式的票据清单'}.get(mode, '标准承兑汇票模板')
    new_count = income_count + expense_count
    skip_parts = []
    if skipped_invalid:
        skip_parts.append(f'跳过未生效/非收付票 {skipped_invalid} 笔')
    if skipped_existing:
        skip_parts.append(f'跳过已登记 {skipped_existing} 笔')
    skip_note = f'；{"，".join(skip_parts)}' if skip_parts else ''
    summary = {
        'mode': mode,
        'income': str(income_amt),
        'expense': str(expense_amt),
        'income_count': income_count,
        'expense_count': expense_count,
        'bank_bill_count': bank_bill_count,
        'commercial_bill_count': commercial_bill_count,
        'skipped_invalid': skipped_invalid,
        'skipped_existing': skipped_existing,
        'check': f'已识别为{mode_label}：本次可新增 {new_count} 笔（银行承兑 {bank_bill_count} 笔、商业承兑 {commercial_bill_count} 笔）{skip_note}。',
    }
    return records, errors, summary, adapted


def layout(actor):
    require_role(actor, FINANCE)
    result = guide('acceptance-bills', STANDARD_COLUMNS)
    for column in result['columns']:
        key = column['key']
        column['table_keys'] = ['project_name'] if key == 'project' else [key]
    return result


def template(actor, file_format):
    return template_document('acceptance-bills-template', layout(actor), file_format)


def is_bill_sheet(rows):
    return bool(rows and (_trim_header(rows[0]) == STANDARD_HEADERS or _detect_bank_raw(rows)[0] is not None))


def _range(value):
    if value and (found := re.fullmatch(r'(\d+)\s*[-~至]\s*(\d+)', value)):
        low, high = map(int, found.groups())
        if 0 < low <= high:
            return low, high
    return None


def _check_intake(records, *, lock=False):
    # 收件目录只接续无争议的新票。作废后重开、同号不同日或无法区分的子票留给台账人工核实。
    from . import bill_identity

    active = [item for item in records if item['payload']]
    numbers = {item['payload']['bill_no'] for item in active}
    existing = AcceptanceBill.objects.filter(bill_no__in=numbers).order_by('pk')
    if lock:
        for number in sorted(numbers):
            bill_identity.lock(number)
        existing = existing.select_for_update()
    seen = defaultdict(list)
    for bill in existing:
        seen[bill.bill_no, bill.direction].append((bill.sub_range, bill))
    for item in active:
        data = item['payload']
        label = f'第 {item["row"]} 行'
        family = seen[data['bill_no'], data['direction']]
        span = _range(data['sub_range'])
        duplicate = False
        for prior_range, prior in family:
            other = _range(prior_range)
            if span and other and (span[1] < other[0] or other[1] < span[0]):
                continue
            if (
                prior
                and not prior.void_reason
                and prior_range == data['sub_range']
                and str(prior.trade_date) == data['trade_date']
                and prior.amount == Decimal(data['amount'])
                and prior.bill_type == data['bill_type']
                and prior.counterparty == data['counterparty']
                and (not prior.account or not data['account'] or prior.account == data['account'])
                and (not data.get('project') or data['project'] == prior.project_id)
            ):
                duplicate = True
                continue
            raise ValidationError(f'{label}：同方向票号存在已作废、子票重叠或原记录不一致，请到承兑汇票台账核对。')
        if duplicate != (item['skip'] == 'existing'):
            raise ValidationError(f'{label}：台账状态已变化，请重新处理。')
        if not duplicate:
            family.append((data['sub_range'], None))


def _bank_final(item):
    source, data = item['source'], item['payload']
    if source.get('mode') != 'bank_raw' or data['business_type'] not in ('背书转让', '提示收票', '出票'):
        return False
    if not data['account'] or (data['sub_range'] and not _range(data['sub_range'])):
        return False
    result = source['process_result'].replace(',', '，')
    if data['direction'] == 'out':
        return result in ('票交所处理成功，对方同意签收', '对方已签收')
    return result in ('签收成功', '票交所处理成功', '票交所处理成功，对方同意签收') and source['operation_action'] in (
        '同意签收',
        '签收',
    )


def _manual_reason(records, *, lock=False):
    new = [r for r in records if not r['skip']]
    if not new:
        return ''
    for item in new:
        data = item['payload']
        if item['source'].get('mode') != 'bank_raw':
            continue
        span = _range(data['sub_range'])
        if span and span[1] - span[0] + 1 != Decimal(data['amount']) * 100:
            return f'第 {item["row"]} 行子票区间按分计算与交易金额不一致，请核对原件。'
        if re.search('撤回|撤销|作废|拒签|拒绝|失败|未成功|待签收|未签收', item['source']['history_status']):
            return f'第 {item["row"]} 行票据历史状态与签收凭据有冲突，请核对原件。'
    if not all(_bank_final(r) for r in new):
        return '只有具备明确签收凭据、本方账号和有效分段的网银原表能自动登记。'
    accounts = {r['payload']['account'] for r in new}
    profiles = Company.objects.filter(pk=1)
    own = BankAccount.objects.filter(is_active=True, account__in=accounts).order_by('pk')
    if lock:
        profiles = profiles.select_for_update()
        own = own.select_for_update()
    company = profiles.values_list('name', flat=True).first()
    enabled = set(own.values_list('account', flat=True))
    for r in new:
        if r['payload']['account'] not in enabled:
            return f'第 {r["row"]} 行本方账号未登记或已停用，请在「本公司银行账户」核对。'
        org = r['source'].get('org_name')
        if org and (not company or company == '我的公司' or company.strip() != org):
            return f'第 {r["row"]} 行机构名称与公司资料不一致，请核对原件。'
    return ''


def preview(actor, upload, *, mapping=None, intake=False):
    require_role(actor, FINANCE)
    records, errors, summary, adapted = _parse(actor, upload, mapping)
    if intake and not errors:
        _check_intake(records)
        reason = summary['manual_reason'] = _manual_reason(records)
        summary['automatic'] = not reason and any(not r['skip'] for r in records)
        evidence = [(r['row'], r['payload'], r['skip'], r['source']) for r in records]
        summary['review_id'] = hashlib.sha256(json.dumps([evidence, reason], sort_keys=True).encode()).hexdigest()
    token = (
        signing.dumps(
            {
                'actor': actor.pk,
                'intake': intake,
                'manual_reason': summary.get('manual_reason', ''),
                'records': [
                    {
                        'row': r['row'],
                        'skip': r['skip'],
                        'payload': r['payload'],
                        'source': r['source'],
                        'fingerprint': r['fingerprint'],
                    }
                    for r in records
                ],
                'nonce': str(uuid4()),
                'layout': adapted.layout if adapted else None,
            },
            salt='bill-import',
            compress=True,
        )
        if not errors
        else None
    )
    columns = [
        {'key': key, 'label': label}
        for key, label in [
            ('trade_date', '交易日期'),
            ('bill_type', '票据种类'),
            ('direction', '收付方向'),
            ('bill_no', '票据包号码'),
            ('sub_range', '子票区间'),
            ('counterparty', '交易对手'),
            ('amount', '交易金额'),
            ('maturity_date', '票据到期日'),
            ('acceptor', '承兑行/人'),
            ('note', '备注'),
        ]
    ]
    return {
        'rows': [{'row': r['row'], 'status': r['status'], 'data': r['data']} for r in records],
        'columns': columns,
        'row_count': len(records),
        'count': len(records),
        'errors': errors,
        'notices': [],
        'summary': summary,
        'can_import': not errors,
        'token': token,
        **({'recognized': adapted.info} if adapted else {}),
    }


def confirm(actor, token, *, key=None):
    require_role(actor, FINANCE)
    if not isinstance(token, str) or len(token) > 10 * 1024 * 1024:
        raise ValidationError('请重新预览文件。')
    try:
        batch = signing.loads(token, salt='bill-import', max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError('预览已过期或被修改，请重新上传。') from exc
    if batch['actor'] != actor.pk:
        raise ValidationError('预览不属于当前用户。')

    def execute(user):
        with transaction.get_connection().cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [731960919])
        if batch.get('intake'):
            if _manual_reason(batch['records'], lock=True) != batch['manual_reason']:
                raise ValidationError('本方账户或公司资料已变化，请重新处理后核对。')
            _check_intake(batch['records'], lock=True)
        created = skipped_existing = skipped_invalid = 0
        from .bill_suggest import prepare_payments, tag_project

        inserted = []
        results = []
        for item in batch['records']:
            if item['skip'] == 'invalid' or not item['payload']:
                skipped_invalid += 1
                continue
            payload = item['payload']
            if payload.get('project') is not None:
                project = Project.objects.filter(pk=payload['project']).first()
                if project is None or not project_allowed(user, project, FINANCE):
                    raise ValidationError(f'第 {item["row"]} 行：项目不存在或不在你的权限范围内。')
            prior = _existing_bill(payload, lock=True)
            if prior is not None:
                if prior.bill_type != payload['bill_type'] or prior.amount != Decimal(payload['amount']):
                    raise ValidationError(
                        f'第 {item["row"]} 行：已有相同方向、票据包号码、子票区间与交易日期的有效记录，但金额或票据种类不同，请核对原记录。'
                    )
                skipped_existing += 1
                continue
            if item['skip'] == 'existing':
                raise ValidationError('预览时已登记的票据发生变化，请重新预览。')
            bill = bills.insert_bill(
                user,
                payload,
                import_evidence={'fingerprint': item['fingerprint'], 'source': item['source']},
                defer_project=True,
            )
            created += 1
            results.append({'id': bill.pk})
            bill.net_remaining = bill.amount
            inserted.append(bill)
        # 同批票据可能共用裸票号，全部写入后再核对分段和登记。
        ctx = Context()
        prepared = prepare_payments(inserted)
        for bill in inserted:
            tag_project(user, bill, ctx, prepared=prepared)
        layouts.confirm(user, batch.get('layout'))
        return {
            'resource': 'acceptance-bills',
            'count': created,
            'skipped': skipped_existing + skipped_invalid,
            'skipped_existing': skipped_existing,
            'skipped_invalid': skipped_invalid,
            'results': results,
        }

    return perform(
        actor=actor,
        key=key or f'bill-import-batch:{batch["nonce"]}',
        operation='import.acceptance-bills',
        payload={'nonce': batch['nonce'], 'count': len(batch['records'])},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
