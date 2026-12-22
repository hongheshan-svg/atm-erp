"""直接读出 Word（.docx）和 OFD 里的文字，不转图片，也不运行文档里的任何内容。

Word 的表格保留行列，正文按顺序排成文字；OFD 按文字在版面上的位置排成行。两者都是压缩包里的 XML：
先限制解压后的大小，再用禁止外部实体的解析器读取。
"""

import io
import posixpath
import zipfile

from defusedxml import ElementTree
from rest_framework.exceptions import ValidationError

MAX_EXPANDED = 40 * 1024 * 1024
MAX_MEMBERS = 2000
MAX_TEXT = 60_000
MAX_PAGES = 10
MAX_CELLS = 60_000
WORD = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
PICTURE = '〔此处有图片，没有读取〕'


def _error(text):
    return ValidationError({'file': text})


class _Archive:
    def __init__(self, content):
        self.zip = zipfile.ZipFile(io.BytesIO(content))
        self.names = set(self.zip.namelist())
        self.left = MAX_EXPANDED
        if len(self.names) > MAX_MEMBERS:
            raise _error('文件里的部件太多，请另存为 PDF 后上传。')

    def xml(self, name):
        with self.zip.open(name) as member:
            data = member.read(self.left + 1)
        self.left -= len(data)
        if self.left < 0:
            raise _error('文件解压后太大，请另存为 PDF 后上传。')
        return ElementTree.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)


# ---- Word ----


def _blocks(element):
    for child in element:
        if child.tag in (WORD + 'p', WORD + 'tbl'):
            yield child
        elif child.tag in (WORD + 'sdt', WORD + 'sdtContent', WORD + 'customXml'):
            yield from _blocks(child)


def _paragraph(element):
    parts = []
    for node in element.iter():
        if node.tag == WORD + 't':
            parts.append(node.text or '')
        elif node.tag == WORD + 'tab':
            parts.append('\t')
        elif node.tag in (WORD + 'br', WORD + 'cr'):
            parts.append('\n')
        elif node.tag in (WORD + 'drawing', WORD + 'pict'):
            parts.append(PICTURE)
    return ''.join(parts).strip()


def _number(element, path, default=1):
    found = element.find(path)
    value = found.get(WORD + 'val', '') if found is not None else ''
    return min(int(value), 60) if value.isdigit() and int(value) else default


def _table(element):
    """返回 (行, 由上一行竖着合并下来的格子)。"""
    rows, copies, above = [], set(), {}
    for source in element.iter(WORD + 'tr'):
        row = [None] * _number(source, f'{WORD}trPr/{WORD}gridBefore', 0)
        for cell in source.findall(f'{WORD}tc') + source.findall(f'{WORD}sdt/{WORD}sdtContent/{WORD}tc'):
            text = '\n'.join(filter(None, (_paragraph(p) for p in cell.iter(WORD + 'p'))))
            merge = cell.find(f'{WORD}tcPr/{WORD}vMerge')
            continued = merge is not None and merge.get(WORD + 'val', 'continue') == 'continue'
            for _ in range(_number(cell, f'{WORD}tcPr/{WORD}gridSpan')):
                if continued:
                    text = above.get(len(row), '')
                    if text:
                        copies.add((len(rows), len(row)))
                above[len(row)] = text
                row.append(text)
        rows.append(row)
        if sum(map(len, rows)) > MAX_CELLS:
            raise _error('Word 里的表格太大，请另存为 XLSX 后上传。')
    return rows, copies


def docx(content):
    """返回 (全文, {表名: 行}, {表名: 竖着合并的格子})。"""
    body = _Archive(content).xml('word/document.xml').find(WORD + 'body')
    lines, outside, tables, copies = [], [], {}, {}
    for block in _blocks(body if body is not None else ()):
        if block.tag == WORD + 'p':
            lines.append(_paragraph(block))
            outside.append(lines[-1])
            continue
        rows, merged = _table(block)
        lines.extend(
            ' | '.join(dict.fromkeys((value or '').replace('\n', ' ') for value in row if value)) for row in rows
        )
        if len(rows) > 1 and max(map(len, rows)) > 2:
            title = f'表{len(tables) + 1}'
            tables[title], copies[title] = rows, merged
    text = '\n'.join(line for line in lines if line)
    if not text.replace(PICTURE, '').strip():
        raise _error('这份 Word 里只有图片，没有文字，请另存为 PDF 后上传。')
    if len(text) > MAX_TEXT:
        raise _error(f'Word 文字超过 {MAX_TEXT} 字，请拆分后上传。')
    if tables:
        # 表格以外的抬头、付款条件等另放一页，认供应商、税率时要用。
        tables['正文'] = [[line] for line in outside if line][:200]
    return text, tables, copies


# ---- OFD ----


def _local(element):
    return element.tag.rsplit('}', 1)[-1]


def _all(element, name):
    return (node for node in element.iter() if _local(node) == name)


def _join(base, path):
    path = (path or '').strip().replace('\\', '/')
    return posixpath.normpath(path.lstrip('/') if path.startswith('/') else posixpath.join(base, path))


def _floats(text):
    try:
        return [float(value) for value in (text or '').split()]
    except ValueError:
        return []


def _words(root):
    """一页里的每段文字：(纵坐标, 横坐标, 文字)。"""
    for item in _all(root, 'TextObject'):
        left, top = (_floats(item.get('Boundary')) + [0, 0])[:2]
        for code in _all(item, 'TextCode'):
            text = (code.text or '').strip()
            if text:
                x, y = (_floats(code.get('X')) or [0])[0], (_floats(code.get('Y')) or [0])[0]
                yield top + y, left + x, text


def _lines(words):
    result, line, base = [], [], None
    for y, x, text in sorted(words):
        if base is None or y - base > 1.5:  # 毫米；同一行的字基线略有高低
            result.append(line)
            line, base = [], y
        line.append((x, text))
    result.append(line)
    return '\n'.join('  '.join(text for _, text in sorted(row)) for row in result if row)


def ofd(content):
    """返回每一页的文字。"""
    archive = _Archive(content)
    pages = []
    for body in _all(archive.xml('OFD.xml'), 'DocRoot'):
        path = _join('', body.text)
        root, base = archive.xml(path), posixpath.dirname(path)
        templates = {node.get('ID'): _join(base, node.get('BaseLoc')) for node in _all(root, 'TemplatePage')}
        for page in _all(root, 'Page'):
            if not page.get('BaseLoc'):
                continue
            if len(pages) >= MAX_PAGES:
                raise _error(f'OFD 一次最多 {MAX_PAGES} 页，请拆分后上传。')
            sheet = archive.xml(_join(base, page.get('BaseLoc')))
            words = list(_words(sheet))
            # 票面上固定的栏目名称常放在模板页里。
            for used in _all(sheet, 'Template'):
                if used.get('TemplateID') in templates:
                    words.extend(_words(archive.xml(templates[used.get('TemplateID')])))
            pages.append(_lines(words))
    if not any(page.strip() for page in pages):
        raise _error('这份 OFD 里没有文字（可能是扫描件），请转成 PDF 后上传。')
    if sum(map(len, pages)) > MAX_TEXT:
        raise _error(f'OFD 文字超过 {MAX_TEXT} 字，请拆分后上传。')
    return [page for page in pages if page.strip()]
