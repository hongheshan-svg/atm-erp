"""把还没发出的卡片发给本人。"""

import logging
import threading

from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from apps.core.mail import NotSent, Uncertain

from ...models import ChatItem
from .items import INFO, OPEN, SHORT, card, current, format_wecom_markdown, linked

logger = logging.getLogger(__name__)
PER_PERSON = 5  # 一次最多发几张，剩下的下一轮再发，免得刷屏

SENDING = threading.Lock()  # 只有连着企业微信的这个进程在发；同一张卡片不让两个线程各发一次
BREATH = 60  # 发满一批歇一分钟，不超过企业微信的频率限制
PAUSE = 600  # 发不出去以后隔十分钟再试；本人一说话就马上补发


def reply_with_item(bot, user, number, stream, text, offered):
    """用被动回复携带本人确认卡。回执不明时不重发，明确拒绝时仍由原队列补送。"""
    if not offered:
        return False
    with SENDING:
        for pk, version in offered:
            rows = ChatItem.objects.filter(pk=pk, user=user, status=OPEN, round=version, sent_at=None)
            item = rows.first()
            if not item or not current(item):
                continue
            content = format_wecom_markdown(text)
            if len(item.detail) > SHORT:
                content += '\n\n' + format_wecom_markdown(linked(item.detail), title=item.title)
            if len(content.encode()) > 20000:
                return False
            try:
                bot.stream(number, stream, content, finish=True, card=card(item))
            except NotSent:
                return False
            except Uncertain:
                logger.warning('企业微信未确认组合卡片送达，不重复发送')
                rows.update(delivery_status='uncertain')
                return True
            rows.update(sent_at=timezone.now(), delivery_status='accepted')
            return True
    return False


def flush(bot, user=None):
    with SENDING:
        _flush(bot, user)


def _flush(bot, user):
    from . import desk

    rows = (
        ChatItem.objects.filter(status=OPEN, sent_at=None)
        .exclude(delivery_status='uncertain')
        .select_related('user')
        .order_by('user', 'pk')
    )
    rows = rows.filter(user=user) if user else rows.filter(user__is_active=True)
    count = {}
    # 大量月结只推一张本人可翻页的待办卡。只回写本轮实际覆盖的版本。
    batches = {}
    for item in rows:
        if item.kind in {'pm_monthly', 'monthly'}:
            batches.setdefault(item.user_id, []).append(item)
    grouped = set()
    for item in rows:
        person = item.user.wecom_userid.strip()
        if not person or count.get(person, 0) >= PER_PERSON:
            continue
        if not user and cache.get(f'wecom-bot:pause:{item.user_id}'):
            continue
        if item.pk in grouped or not current(item):
            continue
        batch = batches.get(item.user_id, []) if item.kind in {'pm_monthly', 'monthly'} else []
        if len(batch) > PER_PERSON:
            grouped.update(r.pk for r in batch)
            payload = desk.inbox(item.user, notice='多笔月结已合并提醒，请逐项核对。')
            candidates = {}
            for r in batch:
                candidates.setdefault(r.round, []).append(r.pk)
            try:
                bot.card(person, payload)
                status = 'digest'
            except NotSent:
                status = 'retry'
                count[person] = PER_PERSON
                cache.set(f'wecom-bot:pause:{item.user_id}', True, PAUSE)
            except Uncertain:
                status = 'uncertain'
            for version, ids in candidates.items():
                ChatItem.objects.filter(pk__in=ids, round=version, status=OPEN, sent_at=None).update(
                    delivery_status=status,
                    sent_at=timezone.now() if status == 'digest' else None,
                )
            count[person] = count.get(person, 0) + 1
            continue
        count[person] = count.get(person, 0) + 1
        round = item.round
        try:
            told = f'wecom-bot:told:{item.pk}:{round}'
            if len(item.detail) > SHORT and not cache.get(told):
                # 正文发出、卡片没发出时，下次只补卡片。
                cache.set(told, True, 24 * 3600)
                try:
                    bot.text(person, format_wecom_markdown(linked(item.detail), title=item.title))
                except NotSent:
                    cache.delete(told)
                    raise
                except Uncertain:
                    pass
            bot.card(person, card(item))
        except NotSent as exc:
            # 本人还没打开过机器人时发不出去；等本人进来会补发。
            logger.info('卡片没有发出：%s', exc)
            ChatItem.objects.filter(pk=item.pk, round=round).update(delivery_status='retry')
            count[person] = PER_PERSON
            cache.set(f'wecom-bot:pause:{item.user_id}', True, PAUSE)
            continue
        except Uncertain:
            ChatItem.objects.filter(pk=item.pk, round=round).update(delivery_status='uncertain')
            continue
        ChatItem.objects.filter(pk=item.pk, round=round).update(sent_at=timezone.now(), delivery_status='accepted')
        if count[person] >= PER_PERSON:
            cache.set(f'wecom-bot:pause:{item.user_id}', True, BREATH)


def resend(user):
    """本人问“待办”时，把还没处理的卡片重发一遍。"""
    return (
        ChatItem.objects.filter(user=user, status=OPEN)
        .exclude(kind__in=INFO)
        .update(sent_at=None, delivery_status='', round=F('round') + 1)
    )
