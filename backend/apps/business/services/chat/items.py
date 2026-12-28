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

from ...models import ChatItem
from ..autopilot.base import child_key, reason_of
from ..common import save

REASON_WAIT = timedelta(minutes=30)
KEEP = timedelta(days=7)
SHORT = 200  # 卡片里放得下的字数；更长的另发一条正文
OPEN = ChatItem.Status.OPEN
INFO = ('news', 'report', 'slip', 'reminder')  # 只是告诉一声，不算等人办的事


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


def offer(user, kind, key, title, detail='', *, buttons=CONFIRM, payload=None, link='', again=False):
    """给本人一张卡片；同一件事内容没变不重复发，变了就换新的重发。

    again：本人又说了一遍，办过或取消过的也重新出一张，由本人再确认。
    """
    detail, title = str(detail).strip()[:4000], str(title).strip()[:120]
    row = ChatItem.objects.filter(user=user, key=key).first()
    if row and row.status == OPEN and (row.title, row.detail, row.payload) == (title, detail, payload or {}):
        return row
    if row and row.status == ChatItem.Status.DONE and not again:
        return row
    row = row or ChatItem(user=user, key=key)
    row.kind, row.title, row.detail, row.link = kind, title, detail, link
    row.buttons, row.payload = [list(button) for button in buttons], payload or {}
    row.status, row.result, row.sent_at, row.asking, row.reminded = OPEN, '', None, '', 0
    row.round += 1
    row = save(row, user)
    pending = _reply_items.get()
    if pending is not None:
        pending.append((row.pk, row.round))
    return row


# ---- 展示 ----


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
    body = {
        'card_type': 'button_interaction',
        'main_title': {'title': item.title[:60]},
        'sub_title_text': item.detail if len(item.detail) <= SHORT else '内容见上面一条消息。',
        'button_list': [{'text': text[:10], 'style': style, 'key': name} for name, text, style in item.buttons[:6]],
        'task_id': f'erp_{item.pk}_{item.round}_{int(item.created_at.timestamp())}',
    }
    url = link_url(item.link)
    if url:
        body['jump_list'] = [{'type': 1, 'title': '打开系统查看', 'url': url}]
    return body


def finished_card(item, text):
    """点完以后把原卡片换成结果，避免再点。"""
    return {
        'card_type': 'text_notice',
        'main_title': {'title': item.title[:60]},
        'sub_title_text': text[:200],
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


def current(item):
    """发送或展示前重验收件人和业务状态，过期卡片按原轮次收起。"""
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
    if alive:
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
