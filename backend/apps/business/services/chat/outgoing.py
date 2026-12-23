"""把还没发出的卡片发给本人。"""

import logging

from django.db.models import F
from django.utils import timezone

from apps.core.mail import NotSent, Uncertain

from ...models import ChatItem
from .items import INFO, OPEN, SHORT, card

logger = logging.getLogger(__name__)
PER_PERSON = 5  # 一次最多发几张，剩下的下一轮再发，免得刷屏


def flush(bot, user=None):
    rows = ChatItem.objects.filter(status=OPEN, sent_at=None).select_related('user').order_by('user', 'pk')
    rows = rows.filter(user=user) if user else rows.filter(user__is_active=True)
    count = {}
    for item in rows:
        person = item.user.wecom_userid.strip()
        if not person or count.get(person, 0) >= PER_PERSON:
            continue
        count[person] = count.get(person, 0) + 1
        round = item.round
        try:
            if len(item.detail) > SHORT:
                bot.text(person, f'**{item.title}**\n{item.detail}')
            bot.card(person, card(item))
        except NotSent as exc:
            # 本人还没打开过机器人时发不出去；等本人进来会补发。
            logger.info('卡片没有发出：%s', exc)
            count[person] = PER_PERSON
            continue
        except Uncertain:
            pass
        ChatItem.objects.filter(pk=item.pk, round=round).update(sent_at=timezone.now())


def resend(user):
    """本人问“待办”时，把还没处理的卡片重发一遍。"""
    return (
        ChatItem.objects.filter(user=user, status=OPEN)
        .exclude(kind__in=INFO)
        .update(sent_at=None, round=F('round') + 1)
    )
