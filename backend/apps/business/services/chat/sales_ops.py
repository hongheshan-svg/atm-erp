"""企业微信销售第二期闭环：新建商机/销售草稿、调整已签合同交期、本人销售单与报价池直查。

严格遵守边界：合同签约（含收款节点确认与合同扫描件归档）留在网页办理，企微负责商机建单、报价跟进与工期调整。
"""

import re
import uuid
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.permissions import MONEY_READERS, SALES, SALES_ADMINS, has_role, partners_for, sales_for

from ...models import Partner, SalesOrder
from .. import field_notes, sales, schedules
from ..autopilot.base import reason_of
from ..common import ZERO
from ..paper_reading import _key
from .actions import name_of
from .items import offer, register

ASKING = re.compile(r'为什么|为啥|怎么|如何|能不能|可以吗|吗[?？]?$|[?？]$')
MY_SALES_RE = re.compile(
    r'^(?:查一下|查询|查看|查|看看)?(?:我的销售单|销售单列表|报价池|查商机|报价中的销售单|在谈商机)$'
)
NEW_SALE_RE = re.compile(r'^(?:新建销售|建销售单|新建商机|建商机|录商机)\s*[:：=]?\s*(?P<body>.+)$')
DELAY_SALE_RE = re.compile(
    r'(?:合同交期|销售交期|交期).{0,8}(?:改到|推迟到|延期到|调整到)|(?:推迟|延期|调整).{0,8}(?:合同交期|交期)'
)

KINDS = ('newsale', 'saledue')


def _once(user, kind, *parts):
    from .talk import _once as make_key

    return make_key(user, kind, *parts)


def _rehearse(fn, *args, **kwargs):
    try:
        with transaction.atomic():
            fn(*args, **kwargs)
            transaction.set_rollback(True)
    except Exception as exc:
        return reason_of(exc)
    return ''


def _parse_quote(words):
    m = re.search(r'(?:报价|估价)\s*(\d+(?:\.\d{1,2})?)\s*(万|万元|元)?', words.replace('，', ',').replace(',', ''))
    if not m:
        return None
    val = Decimal(m[1])
    if m[2] in {'万', '万元'}:
        val *= Decimal('10000')
    return val.quantize(Decimal('0.01')) if val > ZERO else None


# ---- 1. 新建销售单 / 商机草稿 ----


def _pending_newsale(user, item):
    return has_role(user, SALES)


@register('newsale', waiting=_pending_newsale)
def _newsale(user, item, button, words, key):
    if button == 'no':
        return '好的，未新建销售单。'
    result = sales.create(user, key, item.payload['data'])
    sale = SalesOrder.objects.filter(pk=result['id']).first()
    code = sale.code if sale else str(result['id'])
    return f'已新建销售单 {code}（{item.payload["customer_name"]} · {item.payload["data"]["name"]}）。'


def request_new_sale(user, body):
    if not has_role(user, SALES):
        return '新建销售单由销售经理、总经理或管理员办理。'
    customers = list(
        partners_for(user, Partner.objects.filter(is_active=True, kind__in=['customer', 'both'])).order_by('-pk')[:300]
    )
    matched = [
        c
        for c in customers
        if c.name in body or (_key(c.code) and len(_key(c.code)) >= 3 and _key(c.code) in _key(body))
    ]
    if not matched:
        return '没有匹配到已有客户，请先说“登记新客户 客户名，联系人 电话”建档，再新建销售单。'
    matched.sort(key=lambda c: -len(c.name))
    customer = matched[0]
    rest = body.replace(customer.name, '').strip(' ：:，,、')
    qty_match = re.search(r'(\d+)\s*台', rest)
    qty = int(qty_match[1]) if qty_match and int(qty_match[1]) >= 1 else 1
    quote = _parse_quote(rest)
    today = timezone.localdate()
    due = field_notes.relative_day(rest, today, future=True)
    name = re.sub(r'(?:报价|估价)\s*\d+(?:\.\d+)?\s*(?:万|万元|元)?', '', rest)
    name = re.sub(r'\d+\s*台', '', name)
    name = re.sub(r'\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?', '', name).strip(' ：:，,、。')
    if len(name) < 2:
        return (
            f'已识别客户「{customer.name}」，请同时写明设备名称（例如“新建销售 {customer.name} 视觉检测设备 2 台”）。'
        )
    data = {
        'customer': customer.pk,
        'manager': user.pk,
        'name': name[:150],
        'equipment_quantity': qty,
        **({'due_date': due.isoformat()} if due else {}),
        **({'quote_amount': f'{quote:.2f}'} if quote else {}),
    }
    err = _rehearse(sales.create, user, str(uuid.uuid4()), data)
    if err:
        return f'暂不能新建销售单：{err}'
    facts = [
        f'客户：{customer.name}',
        f'设备：{data["name"]} × {qty} 台',
        f'负责人：{name_of(user)}',
        *([f'预计交期：{due}'] if due else []),
        *([f'初始报价：¥{quote:.2f}（建单后自动进入已报价）'] if quote else ['状态：需求中草稿']),
    ]
    offer(
        user,
        'newsale',
        _once(user, 'newsale', customer.pk, data['name'], qty),
        f'新建销售单：{data["name"]}',
        '\n'.join(facts),
        payload={'customer_name': customer.name, 'data': data},
        link='/sales',
        again=True,
    )
    return '销售单信息已整理，请核对卡片并点“确认”建单。'


# ---- 2. 调整已签合同交期 ----


def _pending_saledue(user, item):
    sale = SalesOrder.objects.select_related('project').filter(pk=item.payload['sale'], status='signed').first()
    return bool(sale and sale.project_id and sale.project.status in schedules.OPEN)


@register('saledue', waiting=_pending_saledue, asks={'ok': '请回复调整合同交期的说明原因。'})
def _saledue(user, item, button, words, key):
    if button == 'no':
        return '好的，未调整合同交期。'
    data = {**item.payload['data'], 'reason': (words or item.payload.get('reason') or '企业微信调整合同交期')[:300]}
    schedules.delay(user, key, item.payload['sale'], data)
    return f'已将 {item.payload["sale_code"]} 合同交期调整至 {data["due_date"]}。'


def request_delay_sale(user, words):
    if not has_role(user, SALES_ADMINS | {'sales_manager'}):
        return '调整合同交期由总经理、管理员或本合同销售负责人办理。'
    signed = list(
        sales_for(
            user,
            SalesOrder.objects.filter(status='signed', project__status__in=schedules.OPEN).select_related(
                'project', 'customer'
            ),
        ).order_by('-pk')[:200]
    )
    if not signed:
        return '你名下没有可调整交期的执行中已签合同。'
    sale = next((s for s in signed if _key(s.code) in _key(words)), None)
    if sale is None:
        projects = [s.project for s in signed if s.project_id]
        proj, _, problem = field_notes._match_project(words, projects)
        if proj:
            sale = next((s for s in signed if s.project_id == proj.pk), None)
        else:
            return f'调整合同交期{problem.replace("请选择", "请写明销售单号或项目名称")}。'
    today = timezone.localdate()
    new_due = field_notes.relative_day(words, today, future=True)
    if not new_due:
        return f'没有认出 {sale.code} 新的合同交期，请写明具体日期（例如“{sale.code} 交期改到 2027-01-15”）。'
    cause = 'internal' if re.search(r'我方|内部|公司原因', words) else 'customer'
    data = {
        'due_date': new_due.isoformat(),
        'cause': cause,
        'reason': '核对校验',
        'shift_tasks': False,
        'shift_receivables': False,
    }
    err = _rehearse(schedules.delay, user, str(uuid.uuid4()), sale.pk, data)
    if err:
        return f'{sale.code} 暂不能调整交期：{err}'
    facts = [
        f'销售单：{sale.code}（{sale.customer.name}）',
        f'项目：{sale.project.code} {sale.project.name}',
        f'原交期：{sale.due_date or "未定"} → 新交期：{new_due}',
        f'延误归因：{schedules.CAUSES[cause]}（不自动顺延任务排期）',
    ]
    offer(
        user,
        'saledue',
        _once(user, 'saledue', sale.pk, new_due.isoformat(), cause),
        f'调整合同交期：{sale.code}',
        '\n'.join(facts),
        buttons=[['ok', '确认调整交期', 1], ['no', '暂不调整', 2]],
        payload={'sale': sale.pk, 'sale_code': sale.code, 'data': data},
        link=f'/sales?search={sale.code}',
        again=True,
    )
    return '交期校验通过，请点卡片“确认调整交期”并回复原因。'


# ---- 3. 我的销售单 / 商机报价池直查 ----


def my_sales_summary(user, words=''):
    if not has_role(user, SALES | MONEY_READERS):
        return '销售单列表仅对销售、财务与管理岗位开放。'
    qs = sales_for(user, SalesOrder.objects.exclude(status='cancelled').select_related('customer', 'manager'))
    if '报价' in words:
        qs = qs.filter(status='quoted')
    elif '商机' in words:
        qs = qs.filter(status__in=['draft', 'quoted'])
    rows = list(qs.order_by('-updated_at', '-pk')[:10])
    if not rows:
        return '当前没有符合条件的销售单。'
    show_money = has_role(user, SALES | MONEY_READERS)
    lines = [f'**销售单概览**（共 {qs.count()} 张，展示最近 {len(rows)} 张）']
    for s in rows:
        amt = ''
        if show_money:
            val = s.contract_amount if s.status == 'signed' else s.quote_amount
            if val:
                amt = f'｜¥{val:.2f}'
        lines.append(f'• **{s.code}** {s.name}（{s.customer.name}｜{s.get_status_display()}{amt}）')
    lines.append('可直接发销售单号查详情，或说“新建销售 客户名 设备名 1 台”。[打开销售列表](/sales)')
    return '\n'.join(lines)


def spoken(user, words):
    cleaned = words.strip('。.!！~ \t\r\n')
    if not cleaned or len(cleaned) > 160 or ASKING.search(cleaned):
        return ''
    if re.search(r'撤销|取消|反审|采购|PO\d|请假|出差', cleaned, re.I):
        return ''
    if MY_SALES_RE.fullmatch(cleaned):
        return my_sales_summary(user, cleaned)
    if m := NEW_SALE_RE.fullmatch(cleaned):
        return request_new_sale(user, m['body'].strip())
    if DELAY_SALE_RE.search(cleaned):
        return request_delay_sale(user, cleaned)
    return ''
