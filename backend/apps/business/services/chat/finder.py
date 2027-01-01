"""按一句话找东西：等本人办的卡片，或要打开/查询的项目、页面。只负责找出来，办不办由本人点。"""

import re

from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from apps.core.permissions import (
    CUSTOMER_READERS,
    ENGINEERS,
    MONEY_READERS,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    SALES,
    SUPPLIER_READERS,
    has_role,
    partners_for,
    project_allowed,
    sales_for,
)

from ...models import ChatItem, ExpenseClaim, Item, Partner, PurchaseOrder, SalesOrder, Stock, Task
from .. import approval_progress, buy_kinds, expenses, field_notes, supply
from ..ai_documents import _plain
from ..common import ZERO
from ..paper_reading import _key, _remaining
from . import guide, skills
from .actions import name_of
from .catalog import SKILLS
from .items import INFO, OPEN, tidy

# 包含其他业务动作、子单据或问法时，不按“查项目基本信息”截走，交给对应技能或 AI 问数据。
NOT_PROJECT_INFO = re.compile(
    r'^(?:打开|进入|跳转|去|让|把|给|帮我|请)|'
    r'为什么|为啥|怎么|如何|卡在|还差|还缺|缺什么|缺哪些|哪些|走到哪|有哪些|多少|几个|统计|汇总|列表|排名|'
    r'任务|工时|小时|缺料|bom|物料|采购|领料|退料|发货|验收|签收|送货单|'
    r'发票|开票|收票|应收|应付|收款|付款|欠款|回款|报销|成本|毛利|预算|对账|流水|汇票|承兑|'
    r'请假|出差|外出|加班|盘点|报价|签约|合同|提醒|修改|改成|改为|换成|新建|创建|删除|作废|撤销|结项|取消|'
    r'批准|驳回|同意|不同意|做完|完工|改好|整改|日报|周报|月报|待办|帮助|角色|岗位|'
    r'规则|规范|流程|操作|说明|意思|含义|是谁|找谁|权限',
    re.I,
)
PROJECT_QUERY = re.compile(
    r'^(?P<lead>查一下|查询|查看|查|看看|看下)?\s*'
    r'(?P<tag>项目编号|项目号|项目名称|项目名|项目信息|项目详情|项目情况|项目资料|项目概况|项目)?'
    r'\s*[:：=]?\s*(?P<target>.+?)\s*'
    r'(?P<tail>(?:是什么|是哪个|的)?(?:项目)?(?:信息|详情|情况|资料|概况|基本信息|进度)|(?:是什么|是哪个)?项目)?$'
)
GENERIC_TARGET = re.compile(
    r'^(?:的)?(?:项目|编号|项目编号|项目号|名称|项目名称|信息|详情|情况|资料|概况|基本信息|进度|全部|所有)+$'
)


def _pairs(text):
    text = _plain(text)
    return {text[i : i + 2] for i in range(len(text) - 1)} or {text}


def _hit(term, text):
    """单号、姓名要整个对上；“请假申请”和“请假：小陈”这类说法对上一半就算。"""
    if _plain(term) in _plain(text):
        return 2
    pairs = _pairs(term)
    return 1 if len(pairs & _pairs(text)) >= max(1, len(pairs) / 2) and not any(c.isdigit() for c in term) else 0


def _project_summary(user, project):
    """项目基本信息：与项目列表同一权限范围，仅对有金额权限的岗位展示合同金额。"""
    today = timezone.localdate()
    counted = Q(is_deleted=False) & ~Q(status='cancelled')
    counts = Task.objects.filter(project=project).aggregate(
        total=Count('pk', filter=counted),
        done=Count('pk', filter=counted & Q(status='done')),
        overdue=Count('pk', filter=counted & Q(status='open', due_date__lt=today)),
    )
    lines = [f'**{project.code} {project.name}**（{project.get_status_display()}）']
    summary_bits = [f'交期 {project.due_date or "未设置"}']
    if counts['total']:
        overdue = f'，逾期 {counts["overdue"]} 项' if counts['overdue'] else ''
        summary_bits.append(f'任务 {counts["done"]}/{counts["total"]}{overdue}')
    sale = getattr(project, 'sale', None)
    show_contract = (
        sale
        and not sale.is_deleted
        and sale.contract_amount is not None
        and project_allowed(user, project, MONEY_READERS)
    )
    if show_contract:
        summary_bits.append(f'合同 ¥{sale.contract_amount:.2f}')
    lines.append(f'> {" ｜ ".join(summary_bits)}')
    lines.append(f'类型：{project.get_project_type_display()}')
    if project.customer_id:
        lines.append(f'客户：{project.customer_name}')
    lines.append(f'负责人：{name_of(project.manager)}')
    if project.requires_delivery or project.equipment_quantity > 1:
        lines.append(f'设备数量：{project.equipment_quantity} 台')
    if project.kickoff_date:
        lines.append(f'启动日期：{project.kickoff_date}')
    lines.append(f'计划交期：{project.due_date or "未设置"}')
    if counts['total']:
        overdue = f'（逾期 {counts["overdue"]} 项）' if counts['overdue'] else ''
        lines.append(f'任务进度：已完成 {counts["done"]}/{counts["total"]}{overdue}')
    if show_contract:
        lines.append(f'合同金额：¥ {sale.contract_amount:.2f}')
    lines.append(f'[打开项目](/projects/{project.pk})')
    return '\n'.join(lines)


def _lookup_projects(target, visible):
    """只把整段话本身就是项目编号或项目名称（完整或局部）时匹配到项目，避免误截带其他意图的整句。"""
    key = _key(target)
    if len(key) < 2:
        return []
    exact = [
        p for p in visible if key in {_key(p.code), _key(p.name), _key(f'{p.code}{p.name}'), _key(f'{p.name}{p.code}')}
    ]
    if exact:
        return exact
    return [p for p in visible if key in _key(p.code) or key in _key(p.name) or key in _key(f'{p.code}{p.name}')]


STOCK_LOOKUP = re.compile(
    r'^(?:查一下|查询|查看|查|看看|看下)\s*(?:库存|物料库存|物料|现有库存)\s*[:：=]?\s*(?P<target>.+)$'
    r'|^库存查询\s*[:：=]?\s*(?P<target2>.+)$'
)
PARTNER_LOOKUP = re.compile(
    r'^(?:查一下|查询|查看|查|看看|看下)\s*(?P<kind>客户|供应商|往来单位)\s*[:：=]?\s*(?P<target>.+)$'
)
DOC_LOOKUP = re.compile(
    r'^(?:查一下|查询|查看|查|看看|看下)?\s*(?:采购单|销售单|报销单|单据)?\s*[:：=]?\s*(?P<code>[A-Za-z]{2,5}[-_]?\d[A-Za-z0-9-]{2,24})$'
)


def _purchase_summary(user, order):
    code = order.original_po or order.code
    lines = [f'**采购单 {code}**（{order.get_status_display()}）']
    if order.status == 'submitted':
        steps = approval_progress.purchase_steps(order, approval_progress._People())
        now = [f'{s["label"]}（{s.get("who_detail") or s["who"]}）' for s in steps if s['state'] == 'now']
        if now:
            lines.append(f'当前审批：{"、".join(now)}')
    if project_allowed(user, order.project, MONEY_READERS):
        lines.append(f'采购总额：¥ {supply.total(order):.2f}')
    lines.append(f'项目：{order.project.code} {order.project.name}')
    lines.append(f'供应商：{order.supplier.name}')
    lines.append(f'申请人：{name_of(order.created_by)}')
    lines.append(f'交期：{order.due_date or "未定"}')
    po_lines = list(order.lines.select_related('item').order_by('pk'))
    if po_lines:
        lines.append(f'**采购明细（{len(po_lines)} 行）**')
    for row in po_lines[:6]:
        rem = _remaining(row)
        held = f'（隔离 {row.pending_quantity.normalize():f}）' if row.pending_quantity > ZERO else ''
        lines.append(
            f'• {row.item.name} × {row.quantity.normalize():f} {row.item.unit}｜已收 {row.received_quantity.normalize():f}｜待收 {rem.normalize():f}{held}'
        )
    if len(po_lines) > 6:
        lines.append(f'另有 {len(po_lines) - 6} 行明细。')
    lines.append(f'[打开采购单](/purchases?resource=purchases&project=all&focus={order.pk})')
    return '\n'.join(lines)


def _sale_summary(user, sale):
    lines = [f'**销售单 {sale.code}**（{sale.get_status_display()}）']
    if sale.contract_amount and has_role(user, SALES | MONEY_READERS):
        lines.append(f'合同金额：¥ {sale.contract_amount:.2f}')
    elif sale.quote_amount and has_role(user, SALES | MONEY_READERS):
        lines.append(f'报价金额：¥ {sale.quote_amount:.2f}')
    lines.append(f'客户：{sale.customer.name}')
    lines.append(f'设备：{sale.name} × {sale.equipment_quantity} 台')
    lines.append(f'负责人：{name_of(sale.manager)}')
    lines.append(f'交期：{sale.due_date or "未定"}')
    if getattr(sale, 'project', None) and not sale.project.is_deleted:
        lines.append(f'关联项目：{sale.project.code} {sale.project.name}（{sale.project.get_status_display()}）')
    lines.append(f'[打开销售单](/sales?search={sale.code})')
    return '\n'.join(lines)


def _claim_summary(user, claim):
    lines = [f'**报销单 {claim.code}**（{claim.get_status_display()}）']
    if claim.status == 'submitted':
        for row in approval_progress._claims(user, approval_progress._People()):
            if row['key'] == f'claim:{claim.pk}':
                now = [
                    f'{s["label"]}（{s.get("who_detail") or s["who"]}）' for s in row['steps'] if s['state'] == 'now'
                ]
                if now:
                    lines.append(f'当前审批：{"、".join(now)}')
                break
    lines.append(f'金额：¥ {claim.amount:.2f}')
    lines.append(f'报销人：{name_of(claim.applicant)}')
    lines.append(f'类别：{claim.get_category_display()}')
    if claim.project_id:
        lines.append(f'归属项目：{claim.project.code} {claim.project.name}')
    lines.append(f'事由：{claim.title}')
    lines.append('[打开报销单](/hr?section=claims)')
    return '\n'.join(lines)


def _lookup_document(user, code_text):
    key = _key(code_text)
    if len(key) < 4:
        return ''
    visible_projects = [p.pk for p in field_notes.all_projects(user)]
    orders = buy_kinds.scope(
        user,
        PurchaseOrder.objects.filter(project__in=visible_projects).select_related('project', 'supplier', 'created_by'),
    )
    matched_po = [
        o
        for o in orders.order_by('-pk')[:2000]
        if _key(o.code) == key or (o.original_po and _key(o.original_po) == key)
    ]
    if len(matched_po) == 1:
        return _purchase_summary(user, matched_po[0])
    sales = sales_for(user, SalesOrder.objects.select_related('customer', 'manager', 'project'))
    matched_sale = [s for s in sales.order_by('-pk')[:1000] if _key(s.code) == key]
    if len(matched_sale) == 1:
        return _sale_summary(user, matched_sale[0])
    claims = expenses.visible_claims(user, ExpenseClaim.objects.select_related('applicant', 'project'))
    matched_claim = [c for c in claims.order_by('-pk')[:500] if _key(c.code) == key]
    if len(matched_claim) == 1:
        return _claim_summary(user, matched_claim[0])
    return ''


def _lookup_stock(user, target):
    if not has_role(user, PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS):
        return '库存与物料信息仅对仓库、采购、工程、生产及管理岗位开放。'
    target = target.strip(' ：:的')
    if len(target) < 2:
        return ''
    items = list(
        Item.objects.filter(
            Q(code__icontains=target)
            | Q(name__icontains=target)
            | Q(specification__icontains=target)
            | Q(brand__icontains=target)
        ).order_by('code')[:8]
    )
    if not items:
        return f'没有找到匹配“{target}”的物料。'
    stocks = Stock.objects.filter(item__in=items, quantity__gt=ZERO).order_by('location')
    by_item = {}
    for s in stocks:
        by_item.setdefault(s.item_id, []).append(f'{s.location}: {s.quantity.normalize():f}')
    totals = dict(
        Stock.objects.filter(item__in=items)
        .values('item_id')
        .annotate(total=Sum('quantity'))
        .values_list('item_id', 'total')
    )
    lines = [f'**物料与实时库存**（匹配“{target}”，共 {len(items)} 项）']
    for item in items:
        total = totals.get(item.pk) or ZERO
        locs = '｜'.join(by_item.get(item.pk, [])) or '暂无库存'
        safe = (
            f'（安全库存 {item.safety_stock.normalize():f}）'
            if getattr(item, 'safety_stock', ZERO) and item.safety_stock > ZERO
            else ''
        )
        lines.append(
            f'• **{item.code}** {item.name} {item.specification}'.strip()
            + f'\n  可用 {total.normalize():f} {item.unit}{safe}｜{locs}'
        )
    lines.append('[打开库存列表](/inventory?section=stocks)')
    return '\n'.join(lines)


def _lookup_partner(user, kind_word, target):
    if not has_role(user, CUSTOMER_READERS | SUPPLIER_READERS):
        return '你当前岗位没有往来单位档案查询权限。'
    target = target.strip(' ：:的')
    if len(target) < 2:
        return ''
    qs = partners_for(user, Partner.objects.filter(is_active=True))
    if kind_word == '客户':
        qs = qs.filter(kind__in=['customer', 'both'])
    elif kind_word == '供应商':
        qs = qs.filter(kind__in=['supplier', 'both'])
    rows = list(qs.filter(Q(name__icontains=target) | Q(code__icontains=target)).order_by('name')[:6])
    if not rows:
        return f'在你的权限范围内没有找到匹配“{target}”的{kind_word}。'
    lines = [f'**{kind_word}档案**（匹配“{target}”）']
    for p in rows:
        contact = f'{p.contact or "未填"} {p.phone or ""}'.strip()
        extra = f'｜账期：{p.get_payment_term_display()}' if p.kind in {'supplier', 'both'} else ''
        lines.append(f'• **{p.name}**（{p.code}｜{p.get_kind_display()}）\n  联系人：{contact}{extra}')
    lines.append('[打开往来单位](/masterdata?section=partners)')
    return '\n'.join(lines)


def spoken(user, words):
    """按编号/名称直接查采购单、销售单、报销单、物料库存、往来单位与项目；不经 AI，未启用 AI 时也能用。"""
    cleaned = words.strip('。.!！?？~ \t\r\n')
    if not cleaned or len(cleaned) > 60 or re.search(r'[，,;；\n]', cleaned):
        return ''
    if m := STOCK_LOOKUP.fullmatch(cleaned):
        stock_target = (m.groupdict().get('target') or m.groupdict().get('target2') or '').strip()
        if stock_target and not re.search(r'怎么|如何|为什么|多少|统计|领|退|调拨|盘点', stock_target):
            res = _lookup_stock(user, stock_target)
            if res:
                return res
    if m := PARTNER_LOOKUP.fullmatch(cleaned):
        if not re.search(r'怎么|如何|为什么|登记|新增|新建|改|编辑|催|报价|签约|对账', cleaned):
            res = _lookup_partner(user, m['kind'], m['target'])
            if res:
                return res
    if m := DOC_LOOKUP.fullmatch(cleaned):
        doc = _lookup_document(user, m['code'])
        if doc:
            return doc
    if NOT_PROJECT_INFO.search(cleaned):
        return ''
    match = PROJECT_QUERY.match(cleaned)
    if not match:
        return ''
    # 单有“情况、进度”等结尾不能断定这是项目名，找不到时交给语义分析。
    explicit = bool(match['tag'] or '项目' in (match['tail'] or ''))
    target = match['target'].strip(' ：:的')
    if not target or GENERIC_TARGET.fullmatch(target):
        return ''
    visible = field_notes.all_projects(user)
    rows = _lookup_projects(target, visible)
    if len(rows) == 1:
        return _project_summary(user, rows[0])
    if rows:
        shown = rows[:10]
        lines = [f'找到 {len(rows)} 个匹配“{target}”的项目：']
        for p in shown:
            due = f'｜交期 {p.due_date}' if p.due_date else ''
            lines.append(
                f'• **{p.code}** {p.name}（{p.get_status_display()}｜负责人 {name_of(p.manager)}{due}）'
                f' [打开](/projects/{p.pk})'
            )
        return '\n'.join(lines)
    if explicit and (match['lead'] or match['tag'] in {'项目编号', '项目号', '项目名称', '项目名'} or match['tail']):
        return f'没有找到编号或名称匹配“{target}”的项目，或不在你的权限范围内。'
    return ''


def cards(user, row):
    """“批准小陈的请假”：找到那张卡片放到最前，由本人核对后点；不替人点，免得听错了批错。"""
    tidy(user)
    waiting = list(ChatItem.objects.filter(user=user, status=OPEN).exclude(kind__in=INFO))
    if not waiting:
        return '现在没有等你处理的事。'
    terms = [row[name] for name in ('task', 'place', 'project', 'item') if row[name]]
    scored = [(sum(_hit(term, f'{item.title} {item.detail}') for term in terms), item) for item in waiting]
    best = max(score for score, _ in scored)
    # 说了是谁的、哪张单，就都要对得上；没说清的把等他办的都列出来。
    found = [
        item
        for score, item in scored
        if score == best and all(_hit(term, f'{item.title} {item.detail}') for term in terms)
    ]
    if not found:
        return f'没有找到对得上“{"、".join(terms)}”的卡片。还有 {len(waiting)} 件事等你处理，说“待办”可以全部看到。'
    ChatItem.objects.filter(pk__in=[item.pk for item in found]).update(
        sent_at=None, round=F('round') + 1, updated_at=timezone.now()
    )
    if len(found) == 1:
        reason = f'不同意的话，点按钮后把原因“{row["reason"]}”发给我。' if row['reason'] else ''
        return f'找到了：**{found[0].title}**。核对后点卡片上的按钮。{reason}'
    lines = '\n'.join(f'• {item.title}' for item in found[:10])
    return f'对得上 {len(found)} 件，核对后逐张点按钮：\n{lines}'


def places(user, row, words):
    """“打开 A 项目”“去发票台账”：给出链接，只列本岗位进得去的。"""
    if row['project']:
        visible = field_notes.all_projects(user)
        project, choices, _ = field_notes._match_project(row['project'], visible)
        rows = [project] if project else [p for p in visible if p.pk in choices][:5]
        if rows:
            return '\n'.join(f'[打开 {p.code} {p.name}](/projects/{p.pk})' for p in rows)
    wanted = guide.words_of(row['task'] or words)
    scored = []
    for skill in SKILLS:
        if skill.link and skills.usable(user, skill):
            score, matched = guide.rate(wanted, guide._grams(skill.when), guide._grams(skill.title))
            if matched >= 0.4:
                scored.append((score, skill))
    links = {}
    for _, skill in sorted(scored, key=lambda pair: -pair[0]):
        links.setdefault(skill.link, skill.title)
    if not links:
        return '没有找到这个项目或页面，或者不在你的岗位范围内。'
    return '\n'.join(f'[{title}]({link})' for link, title in list(links.items())[:3])
