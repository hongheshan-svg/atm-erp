"""Bank-native imports: retain evidence, preview without writes, atomic deduplicated confirmation."""

import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

import xlrd
from django.core import signing
from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.periods import check_record
from apps.core.permissions import FINANCE, require_role

from ..models import BankRecord
from . import bank_identity, banking, deletions, layouts
from .bom_import import MAX_BYTES, UnknownFormat, message, read_xlsx
from .common import audit, save

ICBC = [
    '凭证号',
    '对方账号',
    '交易时间',
    '借贷标志',
    '对方单位',
    '对方行号',
    '用途',
    '摘要',
    '附言',
    '回单个性化信息',
    '转入金额',
    '转出金额',
    '支付凭证种类',
    '余额',
]
HXB = [
    '序号',
    '交易日期',
    '交易时间',
    '支出金额',
    '收入金额',
    '余额',
    '对方账号',
    '对方户名',
    '对方行名',
    '核心流水号',
    '交易描述',
    '摘要',
    '凭证号码',
    '明细标注',
    '记账日期',
]
CMB = [
    '交易日',
    '交易时间',
    '借方金额',
    '贷方金额',
    '余额',
    '摘要',
    '流水号',
    '收(付)方名称',
    '收(付)方账号',
    '用途',
]
CCB = [
    '交易时间',
    '借方发生额',
    '贷方发生额',
    '余额',
    '对方户名',
    '对方账号',
    '摘要',
    '账户明细编号-交易流水号',
    '备注',
]
ABC = [
    '交易日期',
    '交易时间',
    '收入金额',
    '支出金额',
    '本次余额',
    '对方户名',
    '对方账号',
    '交易流水号',
    '摘要',
    '用途',
]
NBCB = [
    '交易时间',
    '收入',
    '支出',
    '账户余额',
    '对方户名',
    '对方账号',
    '银行流水号',
    '用途',
    '摘要',
]
# OTHER：不是上面几家的网银原表，由 layouts 认列读入。
OTHER = 'OTHER'
SUPPORTED_BANKS = {'ICBC', 'HXB', 'CMB', 'CCB', 'ABC', 'NBCB', OTHER}
BANKS_WITH_REF = {'HXB', 'CMB', 'CCB', 'ABC', 'NBCB', OTHER}
BANK_LABELS = {
    'ICBC': '工商银行',
    'HXB': '华夏银行',
    'CMB': '招商银行',
    'CCB': '建设银行',
    'ABC': '农业银行',
    'NBCB': '宁波银行',
    OTHER: '其他格式的银行',
}
FOREIGN_COLUMNS = [
    {'key': 'date', 'label': '交易日期', 'required': '必填', 'hint': '日期和时间在同一列时也对应这里'},
    {'key': 'time', 'label': '交易时间', 'hint': '单独一列的时间'},
    {'key': 'incoming', 'label': '收入金额', 'hint': '贷方发生额、转入、存入'},
    {'key': 'outgoing', 'label': '支出金额', 'hint': '借方发生额、转出、支取'},
    {'key': 'amount', 'label': '交易金额', 'hint': '收入支出合在一列时用；分两列时不要用'},
    {'key': 'direction', 'label': '收支方向', 'hint': '借贷标志、收/支，与交易金额配合使用'},
    {'key': 'balance', 'label': '余额', 'required': '必填', 'hint': '交易后的账户余额'},
    {'key': 'reference', 'label': '银行流水号', 'hint': '每笔不同的交易流水号；凭证号、序号不算'},
    {'key': 'counterparty', 'label': '对方户名'},
    {'key': 'counterparty_account', 'label': '对方账号'},
    {'key': 'own_account', 'label': '本方账号', 'hint': '本公司自己的账号，不是对方的'},
    {'key': 'details', 'label': '摘要和用途', 'hint': '可以多列：摘要、用途、附言、备注'},
]
INCOMING, OUTGOING = {'贷', '贷方', '收', '收入', '转入', '存入', '入账', 'C', 'CR', '+'}, {
    '借', '借方', '支', '支出', '转出', '支取', '出账', 'D', 'DR', '-',
}  # fmt: skip
MAX_COLS = 22
BANK_MAX_ROWS = 3000
FOOTER_PREFIXES = ('合计', '汇总', '总计', '共', '打印时间', '制表时间', '查询时间')
UNKNOWN_BANK = (
    '未识别支持的银行原始表头（支持工行、华夏、招行、建行、农行、宁波银行），请勿删除标题、汇总或调整列顺序。'
)
UNKNOWN = '原流水未提供户名（待核实）'
LOCKED_SKIP = '已登记（锁账期内保留原记录，跳过）'
IMPORTED_SKIP = '已导入（跳过）'
DELETED_SKIP = '原记录已删除（跳过）'
SKIPS = {LOCKED_SKIP, IMPORTED_SKIP, DELETED_SKIP}


def string(value):
    return '' if value is None else str(value).strip()


def amount(value):
    raw = string(value).replace(',', '') or '0'
    try:
        result = Decimal(raw)
        if not result.is_finite() or abs(result) >= Decimal('1e16') or result != result.quantize(Decimal('.01')):
            raise ValueError
        return result.quantize(Decimal('.01')) if result else Decimal('0.00')
    except (ValueError, InvalidOperation) as exc:
        raise ValidationError('金额须为有效数字，最多两位小数。') from exc


def read(upload):
    if upload is None or not hasattr(upload, 'read'):
        raise ValidationError('请选择银行导出的 XLSX 或 XLS 原始流水（支持工行、华夏、招行、建行、农行、宁波银行）。')
    content = upload.read(MAX_BYTES + 1)
    if not content or len(content) > MAX_BYTES:
        raise ValidationError('文件不能为空且不能超过 5 MB。')
    try:
        suffix = Path(upload.name).suffix.lower()
        if suffix == '.xlsx':
            rows = read_xlsx(content, MAX_COLS, max_rows=BANK_MAX_ROWS)
        elif suffix == '.xls':
            book = xlrd.open_workbook(file_contents=content, on_demand=True)
            try:
                if book.nsheets != 1:
                    raise UnknownFormat('请保留一个工作表。')
                sheet = book.sheet_by_index(0)
                if sheet.nrows > BANK_MAX_ROWS or sheet.ncols > MAX_COLS:
                    raise ValidationError(f'表格最多 {BANK_MAX_ROWS} 行、{MAX_COLS} 列。')
                rows = [sheet.row_values(i) for i in range(sheet.nrows)]
            finally:
                book.release_resources()
        else:
            raise UnknownFormat('仅支持 XLSX / XLS 原始银行流水。')
    except ValidationError:
        raise
    except Exception as exc:
        raise UnknownFormat('表格损坏、加密或格式不支持，请重新导出。') from exc
    rows = [(row + [''] * MAX_COLS)[:MAX_COLS] for row in rows]
    return content, rows


def fingerprint(account, value, source):
    # Keep identifiers (including leading zeroes) intact; normalize only parsed time and money.
    if source['bank'] not in SUPPORTED_BANKS:
        raise ValueError('unsupported bank')
    stamp = datetime.strptime(source['timestamp'], '%Y-%m-%d %H:%M:%S').isoformat(sep=' ')
    identity = [
        source['bank'],
        string(account),
        stamp,
        str(amount(value)),
        str(amount(source['balance'])),
        string(source['counterparty_account']),
        string(source['original_reference']),
    ]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def normalized(record):
    source = record['source']
    canonical = fingerprint(record['data']['account'], record['data']['amount'], source)
    reference = (
        f'IMPORT-{source["bank"]}-{canonical[:40]}'
        if source['bank'] == 'ICBC' or not source['original_reference']
        else f'{record["data"]["date"]}:{source["original_reference"]}'
    )
    return {**record, 'fingerprint': canonical, 'data': {**record['data'], 'reference': reference}}


def bank_reference(record):
    """The bank's own transaction number, when this row's identity is built from it."""
    source = record['source']
    return source['original_reference'] if source['bank'] in BANKS_WITH_REF and source['original_reference'] else ''


def manual_suspect(record, queryset):
    """A manual bank record (no import evidence) that may be this row but cannot be compared by reference."""
    if bank_reference(record):
        # Huaxia rows carry a real bank number and manual records always have one: the same number is matched
        # in existing(), a different number is a different transfer.
        return
    data = record['data']
    candidates = (
        queryset.filter(
            account=data['account'],
            date=data['date'],
            amount=data['amount'],
            void_reason='',
            import_fingerprint__isnull=True,
        )
        .exclude(source__has_key='bank')
        # System import identities name one specific earlier imported row, so they are distinct references.
        .exclude(reference__startswith='IMPORT-')
        .order_by('pk')
    )
    suspect = candidates.first()
    if not suspect:
        return
    raise ValidationError(
        f'第 {record["row"]} 行：与手工银行记录 ID {suspect.pk}（{suspect.date}，{suspect.amount}，'
        f'流水号“{suspect.reference}”）同账户、同日期、同金额，疑似同一笔交易，整批未导入。'
        '该行银行原始流水没有可比对的流水号，无法自动确认；请核对后作废误录的手工记录'
        '（已认领的先撤销匹配）再重新预览，以导入记录为准认领。'
    )


def same_in_other_format(one, other):
    """同一笔交易从网银原表和其他格式各导入一次：账户、日期、金额已相同，再比余额和时间。

    两边都是网银原表时按原有标识判断，不走这里。
    """
    if OTHER not in {one['bank'], other['bank']} or amount(one['balance']) != amount(other['balance']):
        return False
    times = {source['timestamp'][11:] for source in (one, other)}
    # 对账单、PDF 常常只有日期没有时间。
    return len(times) == 1 or '00:00:00' in times


def existing(record, *, lock=False):
    data = record['data']
    queryset = BankRecord.objects.select_for_update() if lock else BankRecord.objects.all()
    direct = Q(import_fingerprint=record['fingerprint']) | Q(
        account=data['account'], reference__in=[data['reference'], record['legacy_reference']], void_reason=''
    )
    if bank_reference(record):
        # Huaxia identities are "date:core reference"; a manual record of that day typed with the bare
        # core reference is the same transfer and follows the same date/amount/name checks below.
        direct |= Q(account=data['account'], reference=bank_reference(record), date=data['date'], void_reason='')
    # Older fingerprints contain the raw timestamp. Rebuild from stored evidence, never from
    # the new file's spelling, and leave historical evidence/matches untouched (also when locked).
    historical = Q(account=data['account'], date=data['date'], amount=data['amount']) & (
        Q(import_fingerprint__isnull=False) | Q(source__has_key='bank')
    )
    matches = []
    for found in queryset.filter(direct | historical).order_by('pk'):
        expected = ['account', 'amount', 'date']
        if any(str(getattr(found, field)) != data[field] for field in expected):
            raise ValidationError(f'第 {record["row"]} 行：已有相同标识但日期或金额不同，请核对原记录。')
        if found.import_fingerprint or found.source:
            try:
                prior = fingerprint(found.account, found.amount, found.source)
                if datetime.strptime(found.source['timestamp'], '%Y-%m-%d %H:%M:%S').date() != found.date:
                    raise ValueError('evidence date differs')
            except (KeyError, TypeError, ValueError, ValidationError) as exc:
                raise ValidationError(
                    f'第 {record["row"]} 行：已有同账户、日期和金额的导入记录原始证据不足，请先核对原记录。'
                ) from exc
            if prior != record['fingerprint'] and same_in_other_format(found.source, record['source']):
                matches.append(found)
                continue
            if prior != record['fingerprint']:
                if found.import_fingerprint == record['fingerprint'] or found.reference in {
                    data['reference'],
                    record['legacy_reference'],
                }:
                    raise ValidationError(f'第 {record["row"]} 行：银行流水号重复但原始内容不同。')
                continue
        elif found.counterparty != data['counterparty']:
            raise ValidationError(f'第 {record["row"]} 行：已有记录户名不同，请先核实。')
        matches.append(found)
    if len(matches) > 1:
        raise ValidationError(f'第 {record["row"]} 行：存在多条相同交易的导入记录，请先核对原记录及认领情况。')
    if not matches:
        manual_suspect(record, queryset)
    return matches[0] if matches else None


def kept_locked(found):
    """An earlier record without import evidence whose bank date is locked keeps its original content.

    Attaching evidence would modify a locked-period raw record (save -> check_record). Preview and confirm
    skip it instead of failing the whole batch; the evidence is attached by a re-import after reopening.
    """
    if found.import_fingerprint:
        return False
    try:
        check_record(found)
    except Conflict:
        return True
    return False


def deleted_matches(matched):
    """Rows whose same transaction is an administrator-deleted record.

    Bank records are ledger rows: deletion only hides them from the list and they stay in every identity check,
    so these rows are skipped like any recorded transaction. Name the hidden record so the user can find it.
    """
    if not matched:
        return []
    hidden = set(
        BankRecord.objects.filter(pk__in={prior.pk for _, prior in matched})
        .alias(_removed=deletions.removed(BankRecord))
        .filter(_removed=True)
        .values_list('pk', flat=True)
    )
    notices = []
    for record, prior in matched:
        if prior.pk in hidden:
            record['status'] = DELETED_SKIP
            notices.append(
                {
                    'row': record['row'],
                    'message': (
                        f'第 {record["row"]} 行：与已删除的银行流水（记录 ID {prior.pk}，流水号“{prior.reference}”）'
                        '是同一笔交易，此前已登记、后由管理员删除，本次跳过，不会重复导入。'
                        '如需核对，请管理员在“银行流水与认领”的“已删除记录”中查看原始记录。'
                    ),
                }
            )
    return notices


def own_account(value):
    cleaned = string(value)
    if not cleaned:
        return ''
    if not re.fullmatch(r'\d{6,40}', cleaned):
        raise ValidationError('本方银行账号须为 6 至 40 位数字。')
    return cleaned


def _resolve_account(detected, manual_account, bank):
    if detected:
        if manual_account and manual_account != detected:
            raise ValidationError(
                f'填写的本方账号（{manual_account}）与银行原文件账号（{detected}）不一致，系统以原文件为准，请核对。'
            )
        return detected
    if manual_account:
        return manual_account
    label = BANK_LABELS.get(bank, bank)
    raise ValidationError(
        {
            'detail': (
                f'已识别为{label}流水，但原文件未包含本方账号。'
                '请填写本方银行账号（6 至 40 位数字）后重新预览，或重新导出含本方账号的原始流水。'
            ),
            'account_required': 'true',
            'detected_bank': bank,
        }
    )


def _detect_icbc(headers):
    for idx, header in enumerate(headers[:10]):
        if header[:14] == ICBC:
            return idx
    return None


def _extract_icbc_account(tx_rows):
    primary = {a for row in tx_rows for a in re.findall(r'业务发生账号[:：]\s*(\d{6,40})', string(row[9]))}
    if len(primary) > 1:
        raise ValidationError('无法唯一识别工行本方账号，请使用单一账户的原始流水。')
    if len(primary) == 1:
        return primary.pop()
    fallback = set()
    for row in tx_rows:
        info = string(row[9])
        if not info:
            continue
        fallback.update(re.findall(r'(?:计息账户账号|缴费卡账号)[:：]\s*(\d{6,40})', info))
        flag = string(row[3])
        if flag == '贷':
            fallback.update(re.findall(r'收款人[账帐]号[:：]\s*(\d{6,40})', info))
        elif flag == '借':
            fallback.update(re.findall(r'付款人[账帐]号[:：]\s*(\d{6,40})', info))
    if len(fallback) > 1:
        raise ValidationError('无法唯一识别工行本方账号，请使用单一账户的原始流水。')
    return fallback.pop() if fallback else ''


def _detect_hxb(headers):
    for idx, header in enumerate(headers[:25]):
        if header[:15] == HXB:
            return idx
    return None


def _extract_hxb_meta(meta_rows):
    currency = None
    account = ''
    summary_vals = {}
    summary_row = None
    for r_idx, row in enumerate(meta_rows):
        cells = [string(v) for v in row]
        for idx, cell in enumerate(cells):
            if not cell:
                continue
            label = cell.rstrip('：:')
            nxt = cells[idx + 1] if idx + 1 < len(cells) else ''
            if '币种' in cell:
                val = re.sub(r'^.*币种[:：]?\s*', '', cell) or nxt
                if val:
                    currency = val
            elif any(k in cell for k in ('账号', '账户')) and '对方' not in cell:
                val = re.sub(r'^.*(?:账号|账户)[:：]?\s*', '', cell) or nxt
                if val:
                    if not re.fullmatch(r'\d{6,40}', val):
                        raise ValidationError('华夏账号或币种不支持；仅支持人民币。')
                    account = val
            elif label in {'收入总金额', '收入总笔数', '支出总金额', '支出总笔数'}:
                summary_vals[label] = row[idx + 1] if idx + 1 < len(row) else ''
                if summary_row is None:
                    summary_row = r_idx + 1
    if currency not in {'人民币', 'CNY', 'RMB'}:
        raise ValidationError('华夏账号或币种不支持；仅支持人民币。')
    return account, summary_vals, summary_row or max(len(meta_rows), 1)


def _parse_count(value):
    raw = string(value).replace(',', '')
    if not raw:
        raise ValueError('empty count')
    parsed = Decimal(raw)
    if not parsed.is_finite() or parsed < 0 or parsed != int(parsed):
        raise ValueError(f'bad count: {value!r}')
    return int(parsed)


def _extract_metadata_account(meta_rows):
    """从银行流水表头上方元信息行提取本方人民币账号（未提供时返回空串交由人工账号兜底校验）。"""
    for row in meta_rows:
        cells = [string(v) for v in row]
        for idx, cell in enumerate(cells):
            if '币种' in cell:
                val = re.sub(r'^.*币种[:：]?\s*', '', cell) or (cells[idx + 1] if idx + 1 < len(cells) else '')
                if val and val not in {'人民币', 'CNY', 'RMB'}:
                    raise ValidationError(f'暂不支持外币流水（{val}）；仅支持人民币。')
    for row in meta_rows:
        cells = [string(v) for v in row]
        for idx, cell in enumerate(cells):
            if any(k in cell for k in ('账号', '账户', '卡号')) and '对方' not in cell:
                hit = re.search(r'(\d{6,40})', cell)
                if hit:
                    return hit.group(1)
                if idx + 1 < len(cells):
                    hit = re.search(r'(\d{6,40})', cells[idx + 1])
                    if hit:
                        return hit.group(1)
    return ''


def _parse_stamp(raw_date, raw_time=''):
    if isinstance(raw_date, datetime):
        return raw_date.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(raw_date, date):
        t = string(raw_time) or '00:00:00'
        return datetime.strptime(f'{raw_date.isoformat()} {t}', '%Y-%m-%d %H:%M:%S').strftime('%Y-%m-%d %H:%M:%S')
    d = string(raw_date).replace('/', '-')
    t = string(raw_time)
    if t and re.fullmatch(r'\d{6}', t):
        t = f'{t[:2]}:{t[2:4]}:{t[4:6]}'
    if re.fullmatch(r'\d{8}', d):
        d = f'{d[:4]}-{d[4:6]}-{d[6:8]}'
    combined = f'{d} {t}'.strip() if t else d
    if re.fullmatch(r'\d{4}-\d{1,2}-\d{1,2}', combined):
        combined = f'{combined} 00:00:00'
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
        try:
            return datetime.strptime(combined, fmt).strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            continue
    raise ValueError(f'bad timestamp: {combined}')


def _detect_extra_bank(rows, headers):
    """识别招商、建行、农行、宁波银行企业网银标准表头并返回 (bank, start_row, col_map)。"""
    for idx, header in enumerate(headers[:15]):
        cols = {name: i for i, name in enumerate(header) if name}
        if {'交易日', '借方金额', '贷方金额', '余额', '流水号'}.issubset(cols) and (
            '收(付)方名称' in cols or '对方户名' in cols
        ):
            return (
                'CMB',
                idx + 1,
                {
                    'date': cols['交易日'],
                    'time': cols.get('交易时间'),
                    'incoming': cols['贷方金额'],
                    'outgoing': cols['借方金额'],
                    'balance': cols['余额'],
                    'ref': cols['流水号'],
                    'name': cols.get('收(付)方名称', cols.get('对方户名')),
                    'cp_acct': cols.get('收(付)方账号', cols.get('对方账号')),
                    'details': [cols[k] for k in ('摘要', '用途', '业务摘要') if k in cols],
                },
            )
        if {'交易时间', '借方发生额', '贷方发生额', '余额'}.issubset(cols) and (
            '账户明细编号-交易流水号' in cols or '交易流水号' in cols
        ):
            return (
                'CCB',
                idx + 1,
                {
                    'date': cols['交易时间'],
                    'time': None,
                    'incoming': cols['贷方发生额'],
                    'outgoing': cols['借方发生额'],
                    'balance': cols['余额'],
                    'ref': cols.get('账户明细编号-交易流水号', cols.get('交易流水号')),
                    'name': cols.get('对方户名'),
                    'cp_acct': cols.get('对方账号'),
                    'details': [cols[k] for k in ('摘要', '备注', '用途') if k in cols],
                },
            )
        if {'交易日期', '收入金额', '支出金额', '本次余额'}.issubset(cols):
            return (
                'ABC',
                idx + 1,
                {
                    'date': cols['交易日期'],
                    'time': cols.get('交易时间'),
                    'incoming': cols['收入金额'],
                    'outgoing': cols['支出金额'],
                    'balance': cols['本次余额'],
                    'ref': cols.get('交易流水号', cols.get('日志号')),
                    'name': cols.get('对方户名'),
                    'cp_acct': cols.get('对方账号'),
                    'details': [cols[k] for k in ('摘要', '用途', '附言') if k in cols],
                },
            )
        if {'交易时间', '收入', '支出', '账户余额'}.issubset(cols) and ('银行流水号' in cols or '流水号' in cols):
            return (
                'NBCB',
                idx + 1,
                {
                    'date': cols['交易时间'],
                    'time': None,
                    'incoming': cols['收入'],
                    'outgoing': cols['支出'],
                    'balance': cols['账户余额'],
                    'ref': cols.get('银行流水号', cols.get('流水号')),
                    'name': cols.get('对方户名'),
                    'cp_acct': cols.get('对方账号'),
                    'details': [cols[k] for k in ('用途', '摘要', '附言') if k in cols],
                },
            )
    return None, None, None


def _foreign_rows(adapted):
    """把认列结果排成 _detect_extra_bank 那样的列，后面的逐行校验、去重和余额核对都是同一套。"""
    found = {column['key'] for column in adapted.info['columns'] if column['source']} | set(adapted.info['defaults'])
    if not {'date', 'balance'} <= found or not ({'incoming', 'outgoing'} <= found or 'amount' in found):
        raise ValidationError('没有对应上交易日期、余额，以及收入和支出（或交易金额），请核对列对应关系。')
    split = {'incoming', 'outgoing'} <= found
    # 有的银行把支出写成负数：整列都不是正数时按支出理解。
    spent = [amount(data.get('outgoing')) for _, data in adapted.rows if data.get('outgoing')] if split else []
    flip = bool(spent) and all(value <= 0 for value in spent)
    rows, problems = {}, {}
    for line, data in adapted.rows:
        try:
            if split:
                incoming, outgoing = amount(data.get('incoming')), amount(data.get('outgoing'))
                outgoing = -outgoing if flip else outgoing
            else:
                value, word = amount(data.get('amount')), string(data.get('direction')).upper()
                if word and word not in INCOMING | OUTGOING:
                    raise ValidationError(f'看不懂收支方向“{word}”。')
                # 没有方向列时看正负号；有方向列时金额一般不带符号。
                value = (abs(value) if word in INCOMING else -abs(value)) if word else value
                incoming, outgoing = max(value, 0), max(-value, 0)
        except ValidationError as exc:
            problems[line] = message(exc.detail)
            continue
        rows[line] = [
            data.get('date', ''),
            data.get('time', ''),
            str(incoming),
            str(outgoing),
            data.get('balance', ''),
            data.get('reference', ''),
            data.get('counterparty', ''),
            data.get('counterparty_account', ''),
            data.get('details', ''),
        ]
    if 'direction' not in found and not split and all(string(row[3]) == '0' for row in rows.values()):
        raise ValidationError('交易金额没有正负号，也没有对应收支方向，分不清收入和支出。')
    return rows, problems


FOREIGN_MAP = dict(date=0, time=1, incoming=2, outgoing=3, balance=4, ref=5, name=6, cp_acct=7, details=[8])


def _foreign_account(adapted, manual_account):
    own = {re.sub(r'\s', '', string(data.get('own_account'))) for _, data in adapted.rows} - {''}
    if len(own) > 1:
        raise ValidationError('文件里有多个本方账号，请按账户分开导出。')
    detected = own_account(own.pop()) if own else _extract_metadata_account(adapted.above)
    return _resolve_account(detected, manual_account, OTHER)


def parse(upload, *, manual_account='', actor=None, mapping=None):
    records, errors, summary, notices, _ = _parse(upload, manual_account, actor, mapping)
    return records, errors, summary, notices


def _adapt(actor, upload, mapping, original):
    upload.seek(0)
    return layouts.adapt(actor, 'bank', '银行流水', FOREIGN_COLUMNS, upload, mapping=mapping, original=original)


def identify_account(rows):
    """分拣只依据标准网银表头和本方账号。返回 None 表示非已知网银表，空串表示缺少账号。"""
    headers = [[string(value) for value in row] for row in rows[:25]]
    if (index := _detect_icbc(headers)) is not None:
        return _extract_icbc_account(rows[index + 1 :])
    if (index := _detect_hxb(headers)) is not None:
        return _extract_hxb_meta(rows[:index])[0]
    bank, start, _ = _detect_extra_bank(rows, headers)
    return _extract_metadata_account(rows[: start - 1]) if bank else None


def _parse(upload, manual_account, actor, mapping):
    adapted = None
    try:
        if mapping:
            adapted = _adapt(actor, upload, mapping, None)
            content, rows = b'', []
        else:
            content, rows = read(upload)
            known = [[string(v) for v in row] for row in rows]
            if (
                actor
                and _detect_icbc(known) is None
                and _detect_hxb(known) is None
                and not _detect_extra_bank(rows, known)[0]
            ):
                raise UnknownFormat(UNKNOWN_BANK)
    except UnknownFormat as exc:
        if actor is None:
            raise
        adapted = _adapt(actor, upload, None, exc)
    if adapted:
        upload.seek(0)
        content, rows = upload.read(), []
    problems = {}
    sha = hashlib.sha256(content).hexdigest()
    headers = [[string(v) for v in row] for row in rows]
    cleaned_manual = own_account(manual_account)
    col_map = None
    hxb_summary = None
    hxb_summary_row = 6
    icbc_idx = _detect_icbc(headers)
    hxb_idx = _detect_hxb(headers) if icbc_idx is None else None
    if adapted:
        bank, start, col_map = OTHER, 0, FOREIGN_MAP
        account = _foreign_account(adapted, cleaned_manual)
        numbered, problems = _foreign_rows(adapted)
    elif icbc_idx is not None:
        bank, start = 'ICBC', icbc_idx + 1
        detected_account = _extract_icbc_account(rows[start:])
        account = _resolve_account(detected_account, cleaned_manual, bank)
    elif hxb_idx is not None:
        bank, start = 'HXB', hxb_idx + 1
        detected_account, hxb_summary, hxb_summary_row = _extract_hxb_meta(rows[:hxb_idx])
        account = _resolve_account(detected_account, cleaned_manual, bank)
    else:
        bank, start, col_map = _detect_extra_bank(rows, headers)
        if not bank:
            raise UnknownFormat(UNKNOWN_BANK)
        detected_account = _extract_metadata_account(rows[: start - 1])
        account = _resolve_account(detected_account, cleaned_manual, bank)
    records, errors, fingerprints, matched = [], [], set(), []
    errors.extend({'row': line, 'message': text} for line, text in sorted(problems.items()))
    income = expense = Decimal('0.00')
    income_count = expense_count = 0
    lines = numbered.items() if adapted else enumerate(rows[start:], start + 1)
    for index, row in lines:
        if not any(string(v) for v in row):
            continue
        if col_map is not None:
            first_non_empty = next((string(v) for v in row if string(v)), '')
            if first_non_empty.startswith(FOOTER_PREFIXES):
                continue
        try:
            if bank == 'ICBC':
                incoming, outgoing = amount(row[10]), amount(row[11])
                stamp = string(row[2])
                parsed_date = datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S')
                name = string(row[4])
                original = string(row[0])
                raw_bal = string(row[13])
                cp_acct = string(row[1])
                detail_cols = [6, 7, 8]
            elif bank == 'HXB':
                incoming, outgoing = amount(row[4]), amount(row[3])
                stamp = f'{string(row[1])} {string(row[2])}'
                parsed_date = datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S')
                name = string(row[7])
                original = string(row[9])
                raw_bal = string(row[5])
                cp_acct = string(row[6])
                detail_cols = [10, 11]
            else:
                incoming = amount(row[col_map['incoming']])
                outgoing = amount(row[col_map['outgoing']])
                stamp = _parse_stamp(row[col_map['date']], row[col_map['time']] if col_map['time'] is not None else '')
                parsed_date = datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S')
                name = string(row[col_map['name']]) if col_map['name'] is not None else ''
                original = string(row[col_map['ref']]) if col_map['ref'] is not None else ''
                raw_bal = string(row[col_map['balance']])
                cp_acct = string(row[col_map['cp_acct']]) if col_map['cp_acct'] is not None else ''
                detail_cols = col_map['details']
            if min(incoming, outgoing) < 0 or bool(incoming) == bool(outgoing):
                raise ValidationError('收入和支出必须恰有一项为正数。')
            value = incoming - outgoing
            balance = amount(raw_bal)
            if not raw_bal:
                raise ValidationError('缺少银行余额，无法可靠识别重复流水。')
            source = dict(
                bank=bank,
                file=Path(upload.name).name,
                file_sha256=sha,
                row=index,
                timestamp=stamp,
                original_reference=original,
                counterparty=name,
                counterparty_account=cp_acct,
                balance=str(balance),
                raw=[string(v) for v in row[:15]] if bank in {'ICBC', 'HXB'} else [string(v) for v in row],
            )
            canonical = fingerprint(account, value, source)
            if canonical in fingerprints:
                raise ValidationError('文件内有完全重复的交易，请核实银行原文件后重试。')
            fingerprints.add(canonical)
            if bank == 'ICBC' and string(row[3]) != ('贷' if value > 0 else '借'):
                raise ValidationError('借贷标志与收入/支出金额不一致。')
            detail = '；'.join(string(row[i]) for i in detail_cols if string(row[i]))
            if bank in {'ICBC', 'HXB'}:
                detail = '；'.join(string(row[i]) for i in detail_cols)
            reference = (
                f'IMPORT-{bank}-{canonical[:40]}'
                if bank == 'ICBC' or not original
                else f'{parsed_date.date()}:{original}'
            )
            data = dict(
                account=account,
                amount=str(value),
                date=parsed_date.date().isoformat(),
                reference=reference,
                counterparty=name or UNKNOWN,
                reason=f'银行导入：{source["file"]}第{index}行；{detail}',
            )
            for field, limit in [('account', 100), ('reference', 100), ('counterparty', 150), ('reason', 500)]:
                if len(data[field]) > limit:
                    label = {
                        'account': '银行账号',
                        'reference': '流水号',
                        'counterparty': '对方户名',
                        'reason': '说明',
                    }[field]
                    raise ValidationError(f'{label} 超过 {limit} 字符，请核实，系统不会截断原数据。')
            record = dict(
                row=index,
                data=data,
                source=source,
                fingerprint=canonical,
                needs_review=not name,
                legacy_reference=f'IMPORT-ICBC-{sha[:16]}-{index}' if bank == 'ICBC' else reference,
            )
            prior = existing(record)
            if prior:
                record['status'] = LOCKED_SKIP if kept_locked(prior) else IMPORTED_SKIP
            else:
                record['status'] = '待核实户名' if not name else '可导入'
            records.append(record)
            if prior:
                matched.append((record, prior))
            income += incoming
            expense += outgoing
            income_count += int(incoming > 0)
            expense_count += int(outgoing > 0)
        except (ValidationError, ValueError) as exc:
            detail = (
                message(exc.detail)
                if isinstance(exc, ValidationError)
                else '交易日期或时间格式不正确，请使用银行导出的原始流水。'
            )
            errors.append({'row': index, 'message': detail})
    if not records and not errors:
        errors.append({'row': 0, 'message': '没有交易明细。'})
    summary = dict(
        income=str(income),
        expense=str(expense),
        income_count=income_count,
        expense_count=expense_count,
        check='原文件无独立汇总，仅逐笔汇总；不代表银行余额勾稽已通过。',
    )
    if bank == 'HXB':
        try:
            if not hxb_summary or not {'收入总金额', '支出总金额', '收入总笔数', '支出总笔数'}.issubset(hxb_summary):
                raise ValueError
            if (
                amount(hxb_summary['收入总金额']),
                amount(hxb_summary['支出总金额']),
                _parse_count(hxb_summary['收入总笔数']),
                _parse_count(hxb_summary['支出总笔数']),
            ) != (
                income,
                expense,
                income_count,
                expense_count,
            ):
                raise ValueError
            summary['check'] = '收入、支出总额和笔数与银行表头汇总一致。'
        except (ValidationError, ValueError, TypeError):
            errors.append({'row': hxb_summary_row, 'message': '明细与银行表头汇总不一致，整批禁止导入。'})
    return records, errors, summary, deleted_matches(matched), adapted


def preview(actor, upload, *, manual_account='', mapping=None):
    require_role(actor, FINANCE)
    records, errors, summary, notices, adapted = _parse(upload, manual_account, actor, mapping)
    token = (
        signing.dumps(
            {
                'actor': actor.pk,
                'records': records,
                'nonce': str(uuid4()),
                **({'layout': adapted.layout} if adapted else {}),
            },
            salt='bank-import',
            compress=True,
        )
        if not errors
        else None
    )
    columns = [
        {'key': key, 'label': label}
        for key, label in [
            ('date', '银行日期'),
            ('account', '账户'),
            ('reference', '流水号 / 导入标识'),
            ('counterparty', '对方户名'),
            ('amount', '收入 / 支出'),
            ('reason', '说明'),
        ]
    ]
    return dict(
        rows=records,
        columns=columns,
        row_count=len(records),
        count=len(records),
        errors=errors,
        notices=notices,
        summary=summary,
        can_import=not errors,
        token=token,
        recognized=adapted.info if adapted else None,
    )


def confirm(actor, token):
    require_role(actor, FINANCE)
    if not isinstance(token, str) or len(token) > 10 * 1024 * 1024:
        raise ValidationError('请重新预览文件。')
    try:
        batch = signing.loads(token, salt='bank-import', max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError('预览已过期或被修改，请重新上传。') from exc
    if batch['actor'] != actor.pk:
        raise ValidationError('预览不属于当前用户。')

    def execute(user):
        # Serialize imports across users/files; fingerprints also have a DB unique constraint.
        with transaction.get_connection().cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [731960911])
        bank_identity.lock_accounts({record['data']['account'] for record in batch['records']})
        created = skipped = 0
        from .bank_suggest import Context, tag_project

        inserted = []
        for original in batch['records']:
            # Old, unfinished previews must use today's identity under the same import lock.
            # Keep batch itself unchanged so completed token receipts retain their payload hash.
            record = normalized(original)
            found = existing(record, lock=True)
            if found:
                if not found.import_fingerprint and not kept_locked(found):
                    found.import_fingerprint = record['fingerprint']
                    found.source = record['source']
                    found.needs_review = record['needs_review']
                    save(found, user)
                    audit(user, 'bank.import-evidence', found)
                skipped += 1
                continue
            # One batch receipt covers every row: existing() above is the per-row replay guard (fingerprint
            # and reference), so a nested per-row perform would only repeat the user, role and receipt queries.
            with banking.duplicate_reference():
                bank = banking.insert_record(
                    user,
                    record['data'],
                    import_evidence={
                        'import_fingerprint': record['fingerprint'],
                        'source': record['source'],
                        'needs_review': record['needs_review'],
                    },
                    defer_project=True,
                )
            # Original evidence is stored by the insert; a second save would modify a locked historical record.
            audit(user, 'bank.import-evidence', bank)
            inserted.append(bank)
            created += 1
        # 同一批锁内先查齐历史分摊，再判断项目归属。避免每行额外查询一次原登记。
        ctx = Context()
        ctx.prepare_payments(inserted)
        for bank in inserted:
            tag_project(user, bank, ctx)
        return dict(count=created, skipped=skipped)

    result = perform(
        actor=actor,
        key='bank-import-batch:' + batch['nonce'],
        operation='bank.import',
        payload=batch,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
    layouts.confirm(actor, batch.get('layout'))
    return result
