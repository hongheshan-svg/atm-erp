"""按一句话找东西：等本人办的卡片，或要打开/查询的项目、页面。只负责找出来，办不办由本人点。"""

import re

from django.db.models import Count, F, Q
from django.utils import timezone

from apps.core.permissions import MONEY_READERS, project_allowed

from ...models import ChatItem, Task
from .. import field_notes
from ..ai_documents import _plain
from ..paper_reading import _key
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
GENERIC_TARGET = re.compile(r'^(?:的)?(?:项目|编号|项目编号|项目号|名称|项目名称|信息|详情|情况|资料|概况|基本信息|进度|全部|所有)+$')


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
    meta = [f'类型：{project.get_project_type_display()}']
    if project.customer_id:
        meta.append(f'客户：{project.customer_name}')
    lines.append('｜'.join(meta))
    who = [f'负责人：{name_of(project.manager)}']
    if project.requires_delivery or project.equipment_quantity > 1:
        who.append(f'设备：{project.equipment_quantity} 台')
    lines.append('｜'.join(who))
    dates = []
    if project.kickoff_date:
        dates.append(f'启动：{project.kickoff_date}')
    dates.append(f'计划交期：{project.due_date or "未设置"}')
    lines.append('｜'.join(dates))
    if counts['total']:
        overdue = f'（逾期 {counts["overdue"]} 项）' if counts['overdue'] else ''
        lines.append(f'任务进度：已完成 {counts["done"]}/{counts["total"]}{overdue}')
    sale = getattr(project, 'sale', None)
    if (
        sale
        and not sale.is_deleted
        and sale.contract_amount is not None
        and project_allowed(user, project, MONEY_READERS)
    ):
        lines.append(f'合同金额：¥ {sale.contract_amount:.2f}')
    lines.append(f'[打开项目](/projects/{project.pk})')
    return '\n'.join(lines)


def _lookup_projects(target, visible):
    """只把整段话本身就是项目编号或项目名称（完整或局部）时匹配到项目，避免误截带其他意图的整句。"""
    key = _key(target)
    if len(key) < 2:
        return []
    exact = [
        p
        for p in visible
        if key in {_key(p.code), _key(p.name), _key(f'{p.code}{p.name}'), _key(f'{p.name}{p.code}')}
    ]
    if exact:
        return exact
    return [
        p
        for p in visible
        if key in _key(p.code) or key in _key(p.name) or key in _key(f'{p.code}{p.name}')
    ]


def spoken(user, words):
    """按项目编号或项目名称直接查项目基本信息；不经 AI，未启用 AI 时也能用。"""
    cleaned = words.strip('。.!！?？~ \t\r\n')
    if not cleaned or len(cleaned) > 60 or re.search(r'[，,;；\n]', cleaned) or NOT_PROJECT_INFO.search(cleaned):
        return ''
    match = PROJECT_QUERY.match(cleaned)
    if not match:
        return ''
    explicit = bool(match['tag'] or match['tail'])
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
