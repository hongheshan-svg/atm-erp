"""企业微信直接回传业务文件：采购单图纸包 ZIP、项目 BOM 表、供应商月度对账明细、客户对账表。

全部直接复用网页端导出服务与权限校验，把文件原样回传到企业微信聊天窗口，免去登录网页下载转发。
"""

import re
from urllib.parse import unquote

from django.utils import timezone

from apps.core.permissions import (
    ENGINEERS,
    MONEY_READERS,
    PRODUCTION_MANAGERS,
    PURCHASE_MONEY_READERS,
    PURCHASE_READERS,
    SALES,
    has_role,
    partners_for,
    project_allowed,
)

from ...models import BOMLine, Partner, PurchaseOrder
from .. import bom_export, buy_kinds, customer_reconciliation, engineering, field_notes, monthly
from ..autopilot.base import reason_of
from ..paper_reading import _key
from .reports import Attachment

ASKING = re.compile(r'为什么|为啥|怎么|如何|能不能|可以吗|吗[?？]?$|[?？]$')

DRAWING_PACK_RE = re.compile(r'(?:发|导出|下载|要|给我)?.*?(?:图纸包|打包图纸|的图纸|图纸\s*zip)', re.I)
BOM_FILE_RE = re.compile(
    r'(?:发|导出|下载|给我)\s*.+?(?:的)?\s*bom(?:表|清单)?|.+?(?:的)?\s*bom(?:表|清单)\s*(?:发给我|发我|导出|下载)',
    re.I,
)
STATEMENT_FILE_RE = re.compile(
    r'(?:发|导出|下载|给我)\s*(?P<target>.+?)\s*(?:的)?\s*(?P<month>\d{4}-\d{2}|上个月|上月|本月|这个月)?\s*(?:的)?\s*(?:对账单|对账表|对账明细)'
    r'|(?P<target2>.+?)\s*(?P<month2>\d{4}-\d{2}|上个月|上月|本月|这个月)?\s*(?:的)?\s*(?:对账单|对账表|对账明细)\s*(?:发给我|发我|导出|下载)'
)


def _filename_from_response(response, fallback):
    header = response.get('Content-Disposition', '')
    m = re.search(r"filename\*=UTF-8''([^;]+)", header, re.I)
    if m:
        return unquote(m[1])
    m2 = re.search(r'filename="?([^";]+)"?', header, re.I)
    if m2:
        return m2[1]
    return fallback


def _attach(text, response, fallback):
    reply = Attachment(text)
    reply.filename = _filename_from_response(response, fallback)
    reply.content = bytes(response.content)
    return reply


def send_drawing_bundle(user, words):
    text = _key(words)
    if not re.search(r'[A-Za-z0-9]{4,}', text):
        return '请写明要打包图纸的采购单号（例如“PO2026001 图纸包”）。'
    visible = [p.pk for p in field_notes.all_projects(user)]
    orders = buy_kinds.scope(
        user, PurchaseOrder.objects.filter(project__in=visible).select_related('project', 'supplier')
    )
    matched = [
        o
        for o in orders.order_by('-pk')[:2000]
        if (len(_key(o.code)) >= 4 and _key(o.code) in text)
        or (o.original_po and len(_key(o.original_po)) >= 4 and _key(o.original_po) in text)
    ]
    if len(matched) != 1:
        return '没有唯一匹配到该采购单，请核对完整采购单号后再试。'
    po = matched[0]
    try:
        response = engineering.drawing_bundle(user, po)
    except Exception as exc:
        return f'未能生成 {po.original_po or po.code} 的图纸包：{reason_of(exc)}'
    code = po.original_po or po.code
    return _attach(
        f'已打包采购单 **{code}**（{po.supplier.name}）的物料图纸，文件马上发来。', response, f'{code}-drawings.zip'
    )


def send_bom_file(user, words):
    if not has_role(user, PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS):
        return '导出项目 BOM 仅对工程、采购、仓库、生产及管理岗位开放。'
    visible = field_notes.all_projects(user)
    project, _, problem = field_notes._match_project(words, visible)
    if project is None:
        return f'导出 BOM {problem.replace("请选择", "请写明项目名称或编号")}。'
    if not project_allowed(user, project, PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS):
        return f'你没有查看 {project.code} {project.name} BOM 的权限。'
    lines = list(
        BOMLine.objects.filter(project=project)
        .select_related('project', 'item')
        .order_by('assembly_unit', 'item__code', 'pk')
    )
    if not lines:
        return f'{project.code} {project.name} 目前还没有 BOM 明细。'
    response = bom_export.document(lines, 'xlsx', layout='purchase')
    return _attach(
        f'已生成 **{project.code} {project.name}** 的 BOM 表格（共 {len(lines)} 行），文件马上发来。',
        response,
        f'{project.code}-bom.xlsx',
    )


def _resolve_month(word):
    today = timezone.localdate()
    if word and re.fullmatch(r'\d{4}-\d{2}', word):
        return word
    if word in {'上个月', '上月'}:
        prev = today.replace(day=1) - timezone.timedelta(days=1)
        return prev.strftime('%Y-%m')
    return today.strftime('%Y-%m')


def send_statement_file(user, target, month_word=''):
    raw = target.strip(' ：:的')
    stripped = re.sub(r'^(?:供应商|客户|往来单位)\s*', '', raw).strip(' ：:的')
    target = stripped if len(stripped) >= 2 else raw
    if len(target) < 2:
        return '请写明要导出对账单的客户或供应商名称。'
    visible_partners = list(
        partners_for(user, Partner.objects.filter(is_active=True, name__icontains=target)).order_by('name')[:10]
    )
    if not visible_partners:
        return f'在你的权限范围内没有找到匹配“{target}”的客户或供应商。'
    if len(visible_partners) > 1:
        exact = [p for p in visible_partners if p.name == target]
        if len(exact) == 1:
            visible_partners = exact
        else:
            names = '、'.join(p.name for p in visible_partners[:5])
            return f'匹配到多个往来单位，请写更准确的名称：{names}'
    partner = visible_partners[0]
    if partner.kind == 'customer' or (
        partner.kind == 'both' and has_role(user, SALES) and not has_role(user, PURCHASE_MONEY_READERS)
    ):
        if not has_role(user, MONEY_READERS | SALES):
            return '导出客户对账单仅对财务、销售与管理岗位开放。'
        try:
            response = customer_reconciliation.export(user, {'customer': str(partner.pk)}, 'xlsx')
        except Exception as exc:
            return f'未能导出客户「{partner.name}」的对账单：{reason_of(exc)}'
        return _attach(
            f'已生成客户 **{partner.name}** 的对账明细表，文件马上发来。',
            response,
            f'{partner.code}-reconciliation.xlsx',
        )
    if not has_role(user, PURCHASE_MONEY_READERS):
        return '导出供应商月度对账单仅对采购与财务岗位开放。'
    month = _resolve_month(month_word)
    try:
        response = monthly.export(user, partner.pk, month, 'xlsx', detail=True)
    except Exception as exc:
        return f'未能导出供应商「{partner.name}」{month} 对账单：{reason_of(exc)}'
    return _attach(
        f'已生成供应商 **{partner.name}** {month} 月度对账明细表（含收退货物料明细），文件马上发来。',
        response,
        f'{partner.code}-{month}-statement.xlsx',
    )


def spoken(user, words):
    cleaned = words.strip('。.!！~ \t\r\n')
    if not cleaned or len(cleaned) > 120 or ASKING.search(cleaned):
        return ''
    if re.search(r'上传|导入|修改|替换|新增|删除|确认', cleaned):
        return ''
    if DRAWING_PACK_RE.search(cleaned):
        return send_drawing_bundle(user, cleaned)
    if BOM_FILE_RE.search(cleaned):
        return send_bom_file(user, cleaned)
    if m := STATEMENT_FILE_RE.fullmatch(cleaned):
        target = (m.groupdict().get('target') or m.groupdict().get('target2') or '').strip()
        month = (m.groupdict().get('month') or m.groupdict().get('month2') or '').strip()
        return send_statement_file(user, target, month)
    return ''
