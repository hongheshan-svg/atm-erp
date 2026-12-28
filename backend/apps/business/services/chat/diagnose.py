"""“为什么发不了货”“PO123 卡在哪”：查这张单现在真实的状态，说清还差什么、找谁、去哪办。

检查项就是页面和办理时用的同一组函数，不经过 AI；只说本人看得到的项目和单据，不带金额。
"""

import re

from django.db.models import Q
from django.utils import timezone

from apps.core.permissions import (
    BUSINESS_PURCHASE_APPROVERS,
    FINANCE,
    MANAGERS,
    OPERATION_ROLES,
    has_role,
    project_allowed,
)

from ...models import ExpenseClaim, PurchaseOrder
from .. import approval_progress, buy_kinds, execution, field_notes, unapprove
from ..autopilot.base import reason_of
from ..paper_reading import _key, _remaining
from .actions import name_of

# 只认明确的问法；“气缸卡住了”“还差两个气缸”是现场记录，照常往下理解。
WHERE = r'卡在(?:哪|谁|什么)|(?:还|都)差(?:什么|哪些|哪几)|(?:走|办|批)?到哪一?步|走到哪'
ASKING = re.compile(rf'为什么|为啥|怎么(?:还|就|一直)?(?:不能|没|发不|验不|结不|批不|收不|办不)|{WHERE}')
GOALS = (('ship', '发货', r'发货|发出|出货|发不'), ('accept', '验收', r'验收|签收|验不'), ('close', '结项', r'结项|关闭项目|结不'),
         ('cancel', '取消项目', r'取消'))  # fmt: skip
SHOWN = 12


def spoken(user, words):
    """听得出是在问哪张单、哪个项目为什么办不了，就直接查；听不出返回空，照常往下理解。"""
    if not ASKING.search(words):
        return ''
    stage = re.search(WHERE, words) or any(re.search(goal[2], words) for goal in GOALS)
    return explain(user, words, only_document=not stage)


def explain(user, words, project='', *, only_document=False):
    order = _order(user, words)
    if order:
        return _purchase(user, order, words)
    claim = _claim(user, words)
    if claim:
        return claim
    if only_document:
        return ''
    found, _, _ = field_notes._match_project(project or words, field_notes.seen_projects(user))
    return _project(user, found, words) if found else ''


def _said(code, text):
    code = _key(code)
    return len(code) >= 4 and re.search(rf'(?<![a-z0-9]){re.escape(code)}(?![a-z0-9])', text)


def _list(rows):
    lines = [f'{number}. {row}' for number, row in enumerate(rows[:SHOWN], 1)]
    return '\n'.join(lines + ([f'另有 {len(rows) - SHOWN} 项，请到页面上看。'] if len(rows) > SHOWN else []))


# ---- 项目 ----


def _project(user, project, words):
    head = f'**{project.code} {project.name}**（{project.get_status_display()}）'
    link = f'[打开项目](/projects/{project.pk})'
    if not project_allowed(user, project, MANAGERS):
        who = name_of(project.manager)
        if not project_allowed(user, project, OPERATION_ROLES):
            return f'{head}\n发货、验收和结项由项目经理{who}办理，请问他还差什么。'
        left = execution.attention(user, project)
        rows = [f'{left["tasks"]} 项任务没做完'] if left['tasks'] else []
        rows += [f'{left["shortage"]} 种物料还缺'] if left['shortage'] else []
        rows += [f'{left["receipts"] + left["partial"]} 张采购单没到齐'] if left.get('receipts') or left.get('partial') else []  # fmt: skip
        return f'{head}\n{"、".join(rows) or "没有未完成的任务和缺料"}。发货、验收和结项由项目经理{who}办理。\n{link}'
    checks = execution.readiness(user, project)
    asked = [goal for goal in GOALS if re.search(goal[2], words)]
    goals = [goal for goal in asked or GOALS[:3] if checks[goal[0]]][:1]
    if not goals:
        label = asked[0][1] if asked else '下一步'
        return f'{head}\n按现在的状态还轮不到“{label}”，或已经办过了。\n{link}'
    name, label, _ = goals[0]
    missing = [row for row in checks[name] if row['blocking'] and not row['ok']]
    notes = [row for row in checks[name] if not row['blocking'] and not row['ok']]
    lines = [head]
    if missing:
        lines.append(f'还不能{label}，差 {len(missing)} 项：')
        lines.append(_list([_fix(project, row) for row in missing]))
    elif name == 'ship' and checks.get('release') in {'needed', 'pending'}:
        lines.append('前面的条件都齐了，但客户有逾期款，' + ('正在等总经理放行。' if checks['release'] == 'pending' else '要先请总经理放行：说一句“某某项目今天发货”，我替你申请。'))  # fmt: skip
    else:
        lines.append(f'{label}的条件都齐了，可以办。')
    if notes:
        lines.append('另外请留意：' + '；'.join(f'{row["label"]}（{row["detail"]}）' for row in notes[:3]))
    if name == 'ship' and missing and checks.get('open_items'):
        lines.append(
            f'剩下的 {len(checks["open_items"])} 项可以留到现场做：说一句“{project.name}今天带遗留发货”，我把清单列给你确认。'
        )
    return '\n'.join([*lines, link])


def _fix(project, row):
    tab = (row.get('target') or {}).get('tab')
    go = f' [去处理](/projects/{project.pk}?tab={tab})' if tab else ''
    return f'{row["label"]}：{row["detail"]}{go}'


# ---- 采购单 ----


def _order(user, words):
    text = _key(words)
    if not re.search(r'[a-z0-9-]{4,}', text):
        return None
    projects = [project.pk for project in field_notes.seen_projects(user)]
    orders = buy_kinds.scope(user, PurchaseOrder.objects.filter(project__in=projects)).select_related(
        'project', 'supplier', 'created_by', 'first_approved_by'
    )
    found = [
        order for order in orders.order_by('-pk')[:3000] if _said(order.code, text) or _said(order.original_po, text)
    ]
    return found[0] if len(found) == 1 else None


def _purchase(user, order, words):
    head = f'**采购单 {order.original_po or order.code}** {order.supplier.name}（{order.get_status_display()}）'
    link = f'[打开采购单](/purchases?resource=purchases&project=all&focus={order.pk})'
    if re.search(r'反审|改|填错|撤', words) and order.status in unapprove.STATUSES:
        if not project_allowed(user, order.project, BUSINESS_PURCHASE_APPROVERS):
            return f'{head}\n批准后的采购单由采购经理或项目经理反审；你可以在单子上点“申请修改”，写明要改什么。\n{link}'
        found = unapprove.check(user, order)
        if found['can_unapprove']:
            return f'{head}\n可以反审：在单子上点“更正与撤销 → 反审”，写明原因，改好后重新提交。\n{link}'
        return f'{head}\n现在还不能反审，请先处理：\n{_list(found["problems"])}\n{link}'
    if order.status == 'draft':
        text = f'还没有提交审批。{name_of(order.created_by)}核对后点“提交采购”。'
    elif order.status == 'submitted':
        steps = approval_progress.purchase_steps(order, approval_progress._People())
        now = [
            f'{step["label"]}（{step.get("who_detail") or step["who"]}）' for step in steps if step['state'] == 'now'
        ]
        text = f'正在等{"、".join(now) or "审批"}。批准以后才能下单和收货。'
    elif order.status in {'approved', 'partial'}:
        text = _arrival(order)
    elif order.status == 'received':
        text = '货已经收齐，仓库这边办完了。' + (
            '付款按采购对账和付款条件由财务办。' if has_role(user, FINANCE | BUSINESS_PURCHASE_APPROVERS) else ''
        )
    else:
        text = '这张单已经不用办了。'
    return f'{head}\n{text}\n{link}'


def _arrival(order):
    today, rows, held = timezone.localdate(), [], 0
    for line in order.lines.select_related('item').order_by('pk'):
        held += bool(line.pending_quantity)
        left = _remaining(line)
        if left <= 0:
            continue
        due = line.due_date or order.due_date
        late = f'，已晚 {(today - due).days} 天' if due and due < today else ''
        rows.append(f'{line.item.name} 还差 {left.normalize():f} {line.item.unit}，交期 {due or "没有填"}{late}')
    text = f'已经批准，在等到货：\n{_list(rows)}' if rows else '已经批准。'
    if held:
        text += f'\n有 {held} 行到货在隔离待检，请仓库先判定合格入库或退回。'
    if any('已晚' in row for row in rows):
        text += '\n供应商说了新日期的，采购直接告诉我“这张单改到几号到”。'
    return text


# ---- 报销 ----


def _claim(user, words):
    text = _key(words)
    claims = ExpenseClaim.objects.filter(Q(applicant=user) | Q(approver=user)).order_by('-pk')
    found = [claim for claim in claims[:300] if _said(claim.code, text)]
    if len(found) != 1:
        return ''
    claim, rows = found[0], []
    for progress in approval_progress._claims(user, approval_progress._People()):
        if progress['key'] == f'claim:{claim.pk}':
            rows = progress['steps']
    now = [f'{step["label"]}（{step.get("who_detail") or step["who"]}）' for step in rows if step['state'] == 'now']
    refused = next((step for step in rows if step['state'] == 'no'), None)
    text = (
        f'没有通过：{refused["note"] or "没有写原因"}。改好后在报销单上点“重新提交”。'
        if refused
        else f'正在等{"、".join(now)}。'
        if now
        else '已经付款入账。填错了请财务点“撤销核付”。'
        if claim.status == 'paid'
        else '还没有提交，请在报销单上点“提交”。'
        if claim.status == 'draft'
        else '这张单已经办完。'
    )
    return (
        f'**报销单 {claim.code}** {claim.title}（{claim.get_status_display()}）\n{text}\n[打开报销](/hr?section=claims)'
    )


def safe(user, words, project=''):
    """查的时候出了问题也说清楚，不让整句话没有回音。"""
    try:
        return explain(user, words, project)
    except Exception as exc:
        return f'没有查到这张单的状态：{reason_of(exc)}'
