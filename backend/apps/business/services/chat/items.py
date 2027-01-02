"""卡片：建立、展示、点按钮以后办理。

每种卡片登记一个办理函数，函数只调用页面也在用的业务服务，以点按钮的本人身份执行；
权限、状态和重复检查都由那些服务负责，这里不另开口子。付款登记、改收款账号和工资不做成卡片；总经理可以在卡片上批付款，付还是由财务去付。
"""

import re
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.core.models import AuditLog, Company
from apps.core.permissions import FINANCE, has_role

from ...models import ChatItem
from ..autopilot.base import child_key, reason_of
from ..common import save

REASON_WAIT = timedelta(minutes=30)
KEEP = timedelta(days=7)
DETAIL_LIMIT = 4000
SHORT = 200  # 卡片里放得下的字数；更长的另发一条正文
OPEN = ChatItem.Status.OPEN
INFO = (
    'news',
    'report',
    'slip',
    'reminder',
    'project_risk',
    'cash_risk',
    'agent_priority',
)  # 只是告诉一声，不算等人办的事


@dataclass(frozen=True)
class Kind:
    run: Callable  # (user, item, button, words, key) -> 办成后告诉本人的话
    asks: dict = field(default_factory=dict)  # {按钮: 要本人补一句什么}
    after: Callable | None = None  # (user, item, button) -> 要花时间的事，点完以后在事务外办，返回要说的话
    visible: Callable | None = None  # (user, item) -> 当前岗位和数据范围是否仍能读取这张卡片
    waiting: Callable | None = None  # (user, item) -> 还要不要本人办；别处办过的卡片自动收掉


KINDS = {}


def register(name, **options):
    def wrap(run):
        KINDS[name] = Kind(run=run, **options)
        return run

    return wrap


CONFIRM = [['ok', '确认', 1], ['no', '取消', 2]]


_reply_items = ContextVar('wecom_reply_items', default=None)


@contextmanager
def capture():
    """只合并当前消息生成的卡片，排除并发推送和其他会话。"""
    rows = []
    token = _reply_items.set(rows)
    try:
        yield rows
    finally:
        _reply_items.reset(token)


def open_for(user):
    # 网页会在巡检缓存期内重复返回待办。撤销财务岗后立即隐藏对账和发票卡片。
    rows = ChatItem.objects.filter(user=user, status=OPEN)
    if not has_role(user, FINANCE):
        rows = rows.exclude(kind__in=('reconcile', 'ai_reconcile', 'invoice_link', 'bill_import'))
    elif rows.filter(kind='bill_import').exists():
        from .. import inbox

        allowed = inbox.pending_bill_files(user).values('summary__review_id')
        rows = rows.exclude(kind='bill_import') | rows.filter(kind='bill_import', payload__review_id__in=allowed)
    if rows.filter(kind='invoice_link', payload__has_key='filing').exists():
        from ..autopilot.filing import card_version

        scheduled = rows.filter(kind='invoice_link', payload__has_key='filing')
        version = card_version(user)
        if version:
            scheduled = scheduled.exclude(payload__filing=version)
        rows = rows.exclude(pk__in=scheduled.values('pk'))
    if rows.filter(kind='ai_reconcile', payload__has_key='fund_review').exists():
        from ..autopilot.fund_review import card_version as review_version

        scheduled = rows.filter(kind='ai_reconcile', payload__has_key='fund_review')
        if version := review_version(user):
            scheduled = scheduled.exclude(payload__fund_review=version)
        rows = rows.exclude(pk__in=scheduled.values('pk'))
    return rows


def offer(user, kind, key, title, detail='', *, buttons=CONFIRM, payload=None, link='', again=False):
    """给本人一张卡片；同一件事内容没变不重复发，变了就换新的重发。

    again：本人又说了一遍，办过或取消过的也重新出一张，由本人再确认。
    """
    detail, title = str(detail).strip()[:DETAIL_LIMIT], str(title).strip()[:120]
    row = ChatItem.objects.filter(user=user, key=key).first()
    if row and row.status == OPEN and (row.title, row.detail, row.payload) == (title, detail, payload or {}):
        return row
    if row and row.status == ChatItem.Status.DONE and not again:
        return row
    row = row or ChatItem(user=user, key=key)
    row.kind, row.title, row.detail, row.link = kind, title, detail, link
    row.buttons, row.payload = [list(button) for button in buttons], payload or {}
    row.status, row.result, row.sent_at, row.asking, row.reminded = OPEN, '', None, '', 0
    row.delivery_status = ''
    row.round += 1
    row = save(row, user)
    pending = _reply_items.get()
    if pending is not None:
        pending.append((row.pk, row.round))
    return row


# ---- 展示 ----

# 企微卡片顶部来源徽标颜色：0=灰 1=黑 2=红（告警/高风险） 3=蓝（业务待办）
KIND_SOURCE = {
    'project_risk': ('项目风险', 2),
    'cash_risk': ('资金风险', 2),
    'purchase': ('采购审批', 3),
    'pochange': ('采购改单审批', 3),
    'poreversal': ('反审审批', 2),
    'payment': ('总经理审批', 3),
    'hr': ('人事审批', 3),
    'claimed': ('报销审批', 3),
    'pm_monthly': ('采购经理复核', 3),
    'pm_reconcile': ('采购经理复核', 3),
    'pm_logistics': ('采购经理复核', 3),
    'monthly': ('月度对账确认', 3),
    'bankverify': ('账号安全核实', 2),
    'bomrev': ('BOM 换版确认', 2),
    'quarantine': ('隔离品判定', 2),
    'draft': ('采购草稿提醒', 3),
    'hours': ('工时确认', 3),
    'time': ('工时填报', 3),
    'fill': ('每日工时', 3),
    'mytask': ('任务提醒', 3),
    'done': ('任务完工', 3),
    'postpone': ('排期调整', 3),
    'starttask': ('任务开工', 3),
    'textrecv': ('收货入库', 3),
    'transfer': ('库位调拨', 3),
    'issue': ('领料出库', 3),
    'return': ('退料入库', 3),
    'stocktake': ('库存盘点', 3),
    'recvpay': ('收款登记', 3),
    'projexp': ('项目费用', 3),
    'bankclaim': ('到账认领', 3),
    'reconcile': ('自动对账', 3),
    'ai_reconcile': ('智能对账', 3),
    'invoice_link': ('发票归属', 3),
    'bill_import': ('承兑汇票', 3),
    'costs': ('费用审批', 3),
    'posting': ('账务确认', 3),
    'accept': ('交付验收', 3),
    'close': ('项目结项', 3),
    'service': ('售后报修', 3),
    'newsale': ('新建销售', 3),
    'saledue': ('交期调整', 3),
    'award': ('定价确认', 3),
    'buyshort': ('缺料下单', 3),
    'cancelrem': ('取消余量', 3),
    'expnote': ('催货跟进', 3),
    'report': ('经营简报', 3),
    'news': ('工作提醒', 0),
    'reminder': ('到期提醒', 3),
    'slip': ('工资条', 0),
}

FIELD_ALIASES = {
    '本次核定金额': '核定金额',
    '采购经理复核': '经理复核',
    '流水待认领': '待认领额',
    '当前审批': '当前节点',
    '审批节点': '当前节点',
    '采购单号': '采购单',
    '归属项目': '归属项目',
    '未收余量': '未收余量',
    '隔离数量': '隔离数量',
    '默认库位': '默认库位',
    '入库库位': '入库库位',
    '调拨路径': '调拨路径',
    '调拨数量': '调拨数量',
    '本次收款': '本次收款',
    '收款节点': '收款节点',
    '费用名目': '费用名目',
    '银行到账': '银行到账',
    '本次认领': '本次认领',
    '目标项目': '目标项目',
    '对应节点': '对应节点',
    '延误归因': '延误归因',
    '初始报价': '初始报价',
    '预计交期': '预计交期',
    '计划交期': '计划交期',
    '计划日期': '计划日期',
    '到货日期': '到货日期',
    '验收日期': '验收日期',
    '开始日期': '开始日期',
    '申请类型': '申请类型',
    '申请原因': '申请原因',
    '新版物料': '新版物料',
    '预计金额': '预计金额',
    '期末应付': '期末应付',
    '采购总额': '采购总额',
    '合同金额': '合同金额',
    '报价金额': '报价金额',
}

_ALERT_RE = re.compile(
    r'⚠️|注意：|风险提醒：|已过期|超预算|超过总经理审批金额|现在是补批|未通过：|'
    r'(?:逾期|已晚|高风险)\s*[1-9]|超过交期\s*[1-9]'
)
_ALERT_LINE_PREFIX = ('⚠️', '注意：', '风险提醒：', '警告：', '这张单超过总经理审批金额')
_INFO_KV_KEYS = (
    '当前节点',
    '当前审批',
    '当前待办',
    '期末应付',
    '核定金额',
    '采购总额',
    '合同金额',
    '报价金额',
    '本次收款',
    '本次认领',
    '预计金额',
)
_HINT_PREFIXES = (
    '另有 ',
    '请到系统',
    '请到网页',
    '如需',
    '发“',
    '可直接',
    '收款认领可直接说',
    '可说“',
    '点下方按钮',
    '完整结果请',
    '更多详情请',
    '说明：',
    '确认后将',
    '还有 ',
)
_PROSE_KV_KEYS = {'事由', '原因', '申请原因', '依据', '说明', '问题', '备注', '详情'}
_KV_LINE_RE = re.compile(r'^([^\s：:•\-\*\[\]>]{1,8})：(.+)$')
_TIME_PAIR_RE = re.compile(r'^\d{2}-\d{2}\s+\d{2}:\d{2}$')


def _clip(text, limit):
    text = str(text or '').strip()
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + '…'


def has_alert(title='', detail=''):
    return bool(_ALERT_RE.search(f'{title}\n{detail}'))


def card_source(kind, title='', detail=''):
    label, color = KIND_SOURCE.get(kind, ('ERP 待办', 3))
    if has_alert(title, detail):
        color = 2
        if len(label) <= 6 and '关注' not in label and '核实' not in label:
            label = f'{label} · 关注'
    return {'desc': label, 'desc_color': color}


def _is_alert_line(line):
    return line.startswith(_ALERT_LINE_PREFIX) or '现在是补批' in line


def extract_fields(detail, *, max_fields=6):
    """拆出告警提示、结构化键值对（供 horizontal_content_list 对齐展示）与正文行。"""
    alerts, fields, body = [], [], []
    for raw in str(detail or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        if _is_alert_line(line):
            text = line if line.startswith('⚠️') else f'⚠️ {line}'
            alerts.append(text)
            continue
        if line.startswith(('•', '-', '*', '#', '>')) or re.match(r'^\d+[.、]\s*', line):
            body.append(line)
            continue
        # 支持全角空格分隔的同行双字段（如“申请人：张三　交期：2026-12-30”）
        parts = [part.strip() for part in line.split('\u3000') if part.strip()] if '\u3000' in line else [line]
        parsed = []
        ok = True
        for part in parts:
            match = _KV_LINE_RE.match(part)
            if match:
                raw_key, val = match[1].strip(), match[2].strip()
                key = FIELD_ALIASES.get(raw_key, raw_key)
                max_val = 26 if key in _PROSE_KV_KEYS else 30
                if 1 <= len(key) <= 5 and 1 <= len(val) <= max_val:
                    parsed.append((key, val))
                    continue
            elif len(parts) == 2 and parsed and _TIME_PAIR_RE.match(part):
                parsed.append(('提交时间', part))
                continue
            ok = False
            break
        if ok and parsed and len(fields) + len(parsed) <= max_fields:
            for key, val in parsed:
                fields.append({'keyname': key, 'value': _clip(val, 30)})
        else:
            body.append(line)
    return alerts, fields, body


def _card_subtitle(detail, alerts, fields, body):
    if not detail:
        return ''
    if len(detail) <= SHORT:
        lines = [*alerts, *body]
        if lines:
            return _clip('\n'.join(lines), SHORT)
        return '请核对下方关键信息后操作。' if fields else _clip(detail, SHORT)
    # 长正文卡片：在卡片内直接给出一眼可见的摘要（告警优先 + 明细条数/首条），完整内容在上方 Markdown 消息。
    digest = [_clip(alert, 72) for alert in alerts[:2]]
    bullets = [line for line in body if line.startswith(('•', '-'))]
    if bullets:
        first = _clip(bullets[0], 54)
        digest.append(f'{first}（共 {len(bullets)} 项）' if len(bullets) > 1 else first)
    else:
        for line in body[:2]:
            if not line.startswith('**'):
                digest.append(_clip(line, 68))
    digest.append('完整明细见上方消息。')
    return _clip('\n'.join(digest), SHORT)


_PROTECTED = re.compile(r'\[[^\]\n]*\]\([^\s]+\)|https?://[^\s，。；]+|`[^`\n]+`|\*\*[^*\n]+\*\*')
_FIELD_BREAK = re.compile(
    r'(?<=[。；！？])\s*(?=\S)|(?<=\S)[ \u3000]+(?=(?:\d+[.、]\s+|[•▪]|[\u4e00-\u9fff]{2,8}：))'
    r'|(?<=[，、｜])\s*(?=(?:金额|项目|供应商|交期|状态|原因|风险|建议|下一步|待办|负责人|当前审批|当前节点)：)'
)


def _paragraphs(raw):
    """按业务字段和句末断行。URL、链接、金额小数、日期与单号保持完整。"""
    for line in raw.splitlines():
        if len(line) < 28 or line.lstrip().startswith(('#', '>', '~~~', '<font', '|')):
            yield line
            continue
        parts = []
        start = 0
        for match in _PROTECTED.finditer(line):
            parts.extend((_FIELD_BREAK.sub('\n', line[start : match.start()]), match.group()))
            start = match.end()
        parts.append(_FIELD_BREAK.sub('\n', line[start:]))
        for part in ''.join(parts).splitlines():
            if len(part) > 46 and '、' in part and re.match(r'^(可见记录|[^：]{1,8}助手)：', part):
                label, value = part.split('：', 1)
                yield f'**{label}**'
                yield from ('• ' + item for item in value.split('、') if item)
            else:
                yield part


def card_text(text):
    return '\n'.join(_paragraphs(text))


def needs_body(item):
    return len(item.detail) > SHORT or len(card_text(item.detail)) > SHORT


def format_wecom_markdown(text, *, title=''):
    """将业务文本转为企业微信原生 Markdown（仅支持 #/**/>/link/<font color>），不污染网页端。"""
    raw = str(text or '').strip()
    lines = list(_paragraphs(raw))
    if not title and len(lines) <= 1 and len(raw) < 28:
        return raw
    out = []
    alerts = []
    body = []
    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped:
            body.append('')
            continue
        if title and _is_alert_line(stripped):
            alerts.append(stripped if stripped.startswith('⚠️') else f'⚠️ {stripped}')
            continue
        body.append((idx, raw_line, stripped))
    if title:
        out.append(f'### {title}')
        for alert in alerts:
            out.append(f'> <font color="warning">{alert}</font>')
    for entry in body:
        if entry == '':
            if out and out[-1] != '':
                out.append('')
            continue
        idx, raw_line, stripped = entry
        if (
            out
            and out[-1]
            and (
                out[-1].startswith('### ')
                or _is_alert_line(stripped)
                or re.match(r'^(?:\d+[.、]\s*|建议|下一步|处理办法|风险|请先核对)', stripped)
            )
        ):
            out.append('')
        if not title and idx == 0 and stripped.startswith('**'):
            out.append(f'### {stripped}')
            continue
        if stripped.startswith('**') and stripped.endswith('**') and len(stripped) <= 36:
            if out and out[-1] != '':
                out.append('')
            out.append(stripped)
            continue
        if stripped.startswith('> '):
            out.append(stripped)
            continue
        if _is_alert_line(stripped):
            label = stripped if stripped.startswith('⚠️') else f'⚠️ {stripped}'
            out.append(f'> <font color="warning">{label}</font>')
            continue
        if stripped.startswith(('•', '-')) and _ALERT_RE.search(stripped):
            out.append(f'<font color="warning">{stripped}</font>')
            continue
        if stripped.startswith(_HINT_PREFIXES):
            out.append(f'<font color="comment">{stripped}</font>')
            continue
        kv = _KV_LINE_RE.match(stripped)
        if kv and '\u3000' not in stripped and '｜' not in stripped:
            key, val = kv[1], kv[2]
            if key in _INFO_KV_KEYS:
                out.append(f'**{key}**：<font color="info">{val}</font>')
            elif _ALERT_RE.search(val):
                out.append(f'**{key}**：<font color="warning">{val}</font>')
            else:
                out.append(f'**{key}**：{val}')
            continue
        if '当前审批：' in stripped or '当前待办：' in stripped:
            indent = raw_line[: len(raw_line) - len(raw_line.lstrip())]
            out.append(f'{indent}<font color="info">{stripped}</font>')
            continue
        if '未通过：' in stripped:
            indent = raw_line[: len(raw_line) - len(raw_line.lstrip())]
            out.append(f'{indent}<font color="warning">{stripped}</font>')
            continue
        out.append(raw_line)
    # Markdown 软换行在部分客户端会合并为一行，字段间用硬换行，段落间留空行。
    return '\n'.join(
        line + '  ' if line and i + 1 < len(out) and out[i + 1] and not line.startswith('### ') else line
        for i, line in enumerate(out)
    )


def linked(text):
    """回话里的 [名称](/页面) 换成完整地址；没填系统地址的只留名称。网页上由前端直接跳转。"""

    def full(found):
        url = link_url(found[2])
        return f'[{found[1]}]({url})' if url else found[1]

    return re.sub(r'\[([^\]\n]+)\]\((/[^)\s]*)\)', full, text)


def link_url(path):
    base = (Company.objects.filter(pk=1).values_list('wecom_base_url', flat=True).first() or '').rstrip('/')
    return f'{base}{path}' if base and path else ''


def card(item):
    detail = card_text(item.detail)
    alerts, fields, body_lines = extract_fields(detail)
    body = {
        'card_type': 'button_interaction',
        'source': card_source(item.kind, item.title, item.detail),
        'main_title': {'title': item.title[:60]},
        'sub_title_text': _card_subtitle(detail, alerts, fields, body_lines),
        'button_list': [{'text': text[:10], 'style': style, 'key': name} for name, text, style in item.buttons[:6]],
        'task_id': f'erp_{item.pk}_{item.round}_{int(item.created_at.timestamp())}',
    }
    if fields:
        body['horizontal_content_list'] = fields
    url = link_url(item.link)
    if url:
        body['jump_list'] = [{'type': 1, 'title': '打开系统查看', 'url': url}]
    return body


def finished_card(item, text):
    """点完以后把原卡片换成结果，避免再点。"""
    failed = str(text or '').startswith('没有办成')
    rejected = str(text or '').startswith(('已驳回', '已退回', '已回复不批准'))
    badge = '未办成' if failed else '已退回' if rejected else '已处理'
    prefix = '❌ ' if (failed or rejected) else '✅ '
    return {
        'card_type': 'text_notice',
        'source': {'desc': badge, 'desc_color': 2 if (failed or rejected) else 0},
        'main_title': {'title': item.title[:60]},
        'sub_title_text': _clip(prefix + '\n'.join(_paragraphs(str(text or ''))), SHORT),
        'card_action': {'type': 1, 'url': link_url(item.link) or 'https://work.weixin.qq.com/'},
        'task_id': f'erp_{item.pk}_{item.round}_{int(item.created_at.timestamp())}',
    }


def parse(task_id):
    found = re.fullmatch(r'erp_(\d+)_(\d+)_\d+', str(task_id or ''))
    return (int(found[1]), int(found[2])) if found else (None, None)


# ---- 办理 ----


def press(user, item_id, button, *, words='', round=None):
    """返回 (卡片, 告诉本人的话, 有没有结束)。办不成时说明原因，卡片保留。"""
    with transaction.atomic():
        item = ChatItem.objects.select_for_update().filter(pk=item_id, user=user).first()
        if item is None:
            return None, '这张卡片不是发给你的，或已经不在了。', True
        if item.status != OPEN:
            return None, '这件事已经处理过或失效了。', True
        if round is not None and round != item.round:
            return item, '内容已经更新，请看最新的一张卡片。', True
        kind = KINDS.get(item.kind)
        if not kind or (kind.visible and not kind.visible(user, item)):
            return None, '这张卡片已不在你的权限范围内。', True
        if item.kind in {
            'monthly',
            'bill_import',
            'project_risk',
            'cash_risk',
            'agent_priority',
            'pm_monthly',
            'purchase',
            'draft',
            'hr',
            'claimed',
            'payment',
            'hours',
            'mytask',
            'done',
            'postpone',
            'auto',
            'fix',
            'fixed',
            'report',
            'award',
            'costs',
            'posting',
        } and not current(item):
            return None, '没有办成，这项待办改过，或不再由你办理，请刷新待办。', True
        if button not in {name for name, *_ in item.buttons}:
            return item, '这个按钮已经失效，请看最新的卡片。', False
        if button in kind.asks and not words:
            item.asking, item.asked_at = button, timezone.now()
            save(item, user)
            return item, f'{item.title}\n{kind.asks[button]}', False
        try:
            with transaction.atomic():
                key = child_key('chat', item.pk, item.round, button)
                result = kind.run(user, item, button, words, key)
        except Http404:
            result, failed = '这条记录已经不在了，或你没有权限。', True
        except Exception as exc:
            result, failed = reason_of(exc), True
        else:
            failed = False
        item.asking = ''
        if not failed:
            item.status, item.result = ChatItem.Status.DONE, result[:500]
            AuditLog.objects.create(
                actor=user,
                operation='chat.press',
                resource=f'chatitem:{item.pk}',
                detail={'kind': item.kind, 'title': item.title, 'button': button, 'result': result[:300]},
            )
        save(item, user)
        return item, f'没有办成：{result}' if failed else result, not failed


def expecting(user):
    """正在等本人补一句话的卡片。"""
    return (
        ChatItem.objects.filter(user=user, status=OPEN, asked_at__gte=timezone.now() - REASON_WAIT)
        .exclude(asking='')
        .order_by('-asked_at')
        .first()
    )


def live(item):
    """只读核验，分析待办时不关闭卡片。"""
    if item.kind not in KINDS:
        # 定时推送可能早于进程收到的第一条消息，先完成业务卡片注册。
        from . import batch, boms, customers, fixes, inbound, quotes, receiving, signed, tables, which

        assert (
            batch and boms and customers and fixes and inbound and quotes and receiving and signed and tables and which
        )
    kind = KINDS.get(item.kind)
    try:
        alive = (
            kind
            and item.user.is_active
            and (not kind.visible or kind.visible(item.user, item))
            and (kind.waiting(item.user, item) if kind.waiting else item.created_at > timezone.now() - KEEP)
        )
    except (Http404, KeyError, PermissionDenied):
        alive = False
    return bool(alive)


def current(item):
    """发送或展示前重验收件人和业务状态，过期卡片按原轮次收起。"""
    if live(item):
        return True
    ChatItem.objects.filter(pk=item.pk, status=OPEN, round=item.round).update(
        status=ChatItem.Status.CLOSED, result='已在别处处理、已过期或不再由你办理。', updated_at=timezone.now()
    )
    return False


def tidy(user=None):
    """别处已经办过的、放了一周没人理的卡片收掉；给了 user 只看他的。"""
    rows = ChatItem.objects.filter(status=OPEN).select_related('user')
    for item in rows.filter(user=user) if user else rows:
        current(item)
