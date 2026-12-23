"""读取外来文件：不要求是系统模板，能读出单元格就行。

按内容而不是扩展名判断格式（网银导出的 .xls 常常其实是网页或文本）。表格统一读成 {工作表名: 行}，合并单元格
按左上角的值补齐；公式取文件里保存的计算结果。PDF 和图片只识别种类，由 ai_documents 交给 AI 抄录。
Word 里有明细表格的按表格读，没有的和 OFD 一样只取文字，交给 AI 时发文字、不发图片。
"""

import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

import xlrd
from openpyxl import load_workbook
from rest_framework.exceptions import ValidationError

from . import office_text
from .bom_import import MAX_MERGED, check_xlsx

MAX_BYTES = 5 * 1024 * 1024
MAX_DOCUMENT = 10 * 1024 * 1024
MAX_ROWS = 3000
MAX_COLUMNS = 60
TABLE, PDF, IMAGE, TEXT = 'table', 'pdf', 'image', 'text'
SUFFIXES = ('.xlsx', '.xls', '.csv', '.txt', '.pdf', '.jpg', '.jpeg', '.png', '.docx', '.ofd')
UNREADABLE = '文件打不开，可能已损坏或设了密码。请重新导出，或另存为 XLSX 后再上传。'


@dataclass
class Source:
    name: str
    content: bytes
    kind: str
    mime: str = ''
    sheets: dict = field(default_factory=dict)
    # {工作表名: {(行, 列)}}，从 0 起：竖着合并的单元格里，由第一行补给下面各行的格子。金额、数量不能这样重复计。
    copies: dict = field(default_factory=dict)

    # Word、OFD 每页的文字；带表格的 Word 两样都有。
    pages: list = field(default_factory=list)

    @property
    def sha(self):
        return hashlib.sha256(self.content).hexdigest()


def _error(text):
    return ValidationError({'file': text})


def _trim(rows):
    """去掉末尾的空行空列；行号保持与原文件一致。"""
    rows = [list(row) for row in rows]
    while rows and all(value in (None, '') for value in rows[-1]):
        rows.pop()
    width = max((index + 1 for row in rows for index, value in enumerate(row) if value not in (None, '')), default=0)
    if len(rows) > MAX_ROWS or width > MAX_COLUMNS:
        raise _error(f'表格最多 {MAX_ROWS} 行、{MAX_COLUMNS} 列，请拆分后再上传。')
    return [(row + [None] * width)[:width] for row in rows]


def _spread(rows, areas, copies):
    """合并单元格只有左上角有值，补给区域里的每一格，竖着补的记进 copies。areas 为 (首行, 末行, 首列, 末列)，从 0 起、含末尾。"""
    areas = list(areas)
    if sum((min(b, MAX_ROWS) - t + 1) * (min(r, MAX_COLUMNS) - x + 1) for t, b, x, r in areas) > MAX_MERGED:
        raise _error('表格里的合并单元格范围过大，请取消整行整列的合并后再上传。')
    for top, bottom, left, right in areas:
        if top >= len(rows) or left >= len(rows[top]):
            continue
        value = rows[top][left]
        for number, row in enumerate(rows[top : bottom + 1], top):
            for index in range(left, min(right + 1, len(row))):
                row[index] = value
                if number > top and value not in (None, ''):
                    copies.add((number, index))
    return rows


def _xlsx(content, copies):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = set(archive.namelist())
    if 'xl/workbook.xml' not in names:
        raise _error('这是压缩包，请解压后上传里面的文件。')
    check_xlsx(content, MAX_COLUMNS, MAX_ROWS, saved_values=True)
    workbook = load_workbook(io.BytesIO(content), data_only=True, keep_links=False)
    try:
        return {
            sheet.title: _spread(
                [
                    list(row)
                    for row in sheet.iter_rows(
                        max_row=min(sheet.max_row, MAX_ROWS),
                        max_col=min(sheet.max_column, MAX_COLUMNS),
                        values_only=True,
                    )
                ],
                [
                    (area.min_row - 1, area.max_row - 1, area.min_col - 1, area.max_col - 1)
                    for area in sheet.merged_cells.ranges
                ],
                copies.setdefault(sheet.title, set()),
            )
            for sheet in workbook.worksheets
            # 隐藏的工作表，上传的人看不见，不导入。
            if sheet.sheet_state == 'visible'
        }
    finally:
        workbook.close()


def _xls(content, copies):
    try:
        book = xlrd.open_workbook(file_contents=content, formatting_info=True)
    except Exception:  # noqa: BLE001 - 样式记录不规范的文件，不读样式仍能取到数据，只是没有合并单元格信息
        book = xlrd.open_workbook(file_contents=content)
    result = {}
    for sheet in book.sheets():
        if sheet.visibility:
            continue
        if sheet.nrows > MAX_ROWS or sheet.ncols > MAX_COLUMNS:
            raise _error(f'表格最多 {MAX_ROWS} 行、{MAX_COLUMNS} 列，请拆分后再上传。')
        rows = []
        for row in range(sheet.nrows):
            values = []
            for cell in sheet.row(row):
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        value = xlrd.xldate_as_datetime(value, book.datemode)
                    except (ValueError, OverflowError):
                        pass
                elif cell.ctype == xlrd.XL_CELL_ERROR:
                    value = None
                values.append(value)
            rows.append(values)
        areas = [(top, bottom - 1, left, right - 1) for top, bottom, left, right in sheet.merged_cells]
        result[sheet.name] = _spread(rows, areas, copies.setdefault(sheet.name, set()))
    return result


class _Tables(HTMLParser):
    """把网页里的表格读成行；嵌套表格按出现顺序当作普通行处理。"""

    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell, self.spans, self.copies = [], None, None, {}, set()

    def _carry(self):
        """接上从上面几行竖着合并下来的格子。"""
        while (place := (len(self.rows), len(self.row))) in self.spans:
            self.row.append(self.spans.pop(place))
            if self.row[-1]:
                self.copies.add(place)

    def _close_cell(self):
        if self.cell is None:
            return
        text, columns, rows = ' '.join(''.join(self.cell[0]).split()), self.cell[1], self.cell[2]
        self._carry()
        for _ in range(columns):
            if len(self.row) > 5 * MAX_COLUMNS or len(self.spans) > MAX_ROWS * MAX_COLUMNS:
                raise _error('网页表格太宽，或合并单元格范围过大，请另存为 XLSX 后再上传。')
            for below in range(1, rows):
                self.spans[(len(self.rows) + below, len(self.row))] = text
            self.row.append(text)
        self.cell = None

    def _close_row(self):
        self._close_cell()
        if self.row is not None:
            self._carry()
            self.rows.append(self.row)
        self.row = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self._close_row()
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            self._close_cell()
            spans = [str(dict(attrs).get(name) or '1') for name in ('colspan', 'rowspan')]
            columns, rows = (
                min(int(value), limit) if value.isdigit() else 1 for value, limit in zip(spans, (60, 500), strict=True)
            )
            self.cell = ([], max(columns, 1), max(rows, 1))
        elif tag == 'br' and self.cell:
            self.cell[0].append(' ')

    def handle_endtag(self, tag):
        if tag in ('td', 'th'):
            self._close_cell()
        elif tag in ('tr', 'table'):
            self._close_row()

    def handle_data(self, data):
        if self.cell:
            self.cell[0].append(data)


def _decode(content):
    if content[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return content.decode('utf-16')
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise _error(UNREADABLE)


def _text(content, copies):
    text = _decode(content)
    if '\x00' in text:
        raise _error(UNREADABLE)
    if text.lstrip()[:1] == '<':
        parser = _Tables()
        parser.feed(text)
        parser._close_row()
        if not parser.rows:
            raise _error('文件里没有找到表格。')
        copies['网页表格'] = parser.copies
        return {'网页表格': parser.rows}
    head = text[:20000]
    delimiter = max(',\t;|', key=head.count)
    rows = [
        # 网银和表格软件为了保住前导零，会写成 ="0123" 或在前面加制表符。
        [re.sub(r'^="(.*)"$', r'\1', value.strip()) for value in row]
        for row in csv.reader(io.StringIO(text), delimiter=delimiter)
    ]
    return {'文本': rows}


def is_text(upload):
    """是不是只能当文字读的 OFD。"""
    upload.seek(0)
    try:
        with zipfile.ZipFile(upload) as archive:
            return 'OFD.xml' in archive.namelist()
    except (zipfile.BadZipFile, OSError):
        return False
    finally:
        upload.seek(0)


def _office(name, content):
    """Word 和 OFD；不是这两种返回 None。"""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = set(archive.namelist())
    if 'OFD.xml' in names:
        return Source(name, content, TEXT, pages=office_text.ofd(content))
    if 'word/document.xml' in names:
        text, tables, copies = office_text.docx(content)
        tables = {title: _trim(rows) for title, rows in tables.items()}
        return Source(name, content, TABLE if tables else TEXT, sheets=tables, copies=copies, pages=[text])
    return None


def read(upload):
    if upload is None or not hasattr(upload, 'read'):
        raise _error('请选择要上传的文件。')
    upload.seek(0)
    content = upload.read(MAX_DOCUMENT + 1)
    upload.seek(0)
    name = Path(getattr(upload, 'name', '') or '').name
    head = content[:16]
    if not content:
        raise _error('文件是空的。')
    if head.startswith(b'%PDF-'):
        kind, mime = PDF, 'application/pdf'
    elif head.startswith(b'\xff\xd8\xff'):
        kind, mime = IMAGE, 'image/jpeg'
    elif head.startswith(b'\x89PNG\r\n\x1a\n'):
        kind, mime = IMAGE, 'image/png'
    elif head[4:8] == b'ftyp' or head.startswith((b'GIF8', b'BM', b'II*\x00', b'MM\x00*', b'RIFF')):
        raise _error('暂不支持这种图片格式，请转成 JPG 或 PNG 后上传。')
    else:
        kind, mime = TABLE, ''
    limit = MAX_DOCUMENT if kind == PDF else MAX_BYTES
    if len(content) > limit:
        raise _error(f'文件不能超过 {limit // 1024 // 1024} MB。')
    if kind != TABLE:
        return Source(name, content, kind, mime)
    copies = {}
    try:
        if head.startswith(b'PK'):
            if found := _office(name, content):
                return found
            sheets = _xlsx(content, copies)
        elif head.startswith(b'\xd0\xcf\x11\xe0'):
            if name.lower().endswith('.doc'):
                raise _error('不支持旧版 Word（.doc），请用 Word 打开后另存为 .docx。')
            sheets = _xls(content, copies)
        else:
            sheets = _text(content, copies)
    except ValidationError:
        raise
    except Exception as exc:
        # 损坏、加密的文件在不同解析步骤会抛出很多种底层异常，对使用者是同一件事。
        raise _error(UNREADABLE) from exc
    sheets = {title: _trim(rows) for title, rows in sheets.items()}
    sheets = {title: rows for title, rows in sheets.items() if rows}
    if not sheets:
        raise _error('文件里没有内容。')
    return Source(name, content, kind, mime, sheets, copies)
