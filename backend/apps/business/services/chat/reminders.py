"""“提醒我周五上午10点给客户回电话”：到时间给本人发一张卡片。只提醒自己，不碰业务数据。"""

import re
from datetime import datetime, time, timedelta

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from ...models import ChatReminder
from ..common import save
from ..field_notes import NUMERAL, _numeral, relative_day
from .items import offer, register

MOST = 50
AFTER = re.compile(rf'(?P<half>半)\s*个?小时(?:以)?后|(?P<number>{NUMERAL})\s*个?(?P<unit>分钟|小时|钟头)(?:以)?后')
CLOCK = re.compile(
    rf'(?P<part>凌晨|早上|上午|中午|下午|傍晚|晚上|今晚|明晚)?\s*(?P<hour>{NUMERAL})\s*(?:点|时(?!候)|[:：])\s*(?P<minute>半|[0-5]?\d)?'
)
PARTS = {'凌晨': 6, '早上': 9, '上午': 9, '中午': 12, '下午': 14, '傍晚': 17, '晚上': 19, '今晚': 19, '明晚': 19}
LATE = ('下午', '傍晚', '晚上', '今晚', '明晚')


def moment(phrase, now):
    """提醒的时间；没说清或已经过去返回 None。只说哪天的按上午 9 点。"""
    found = AFTER.search(phrase)
    if found:
        amount = 0.5 if found['half'] else _numeral(found['number'])
        if not amount:
            return None
        return now + timedelta(minutes=float(amount) * (1 if found['unit'] == '分钟' else 60))
    day = relative_day(phrase.replace('今晚', '今天晚上').replace('明晚', '明天晚上'), now.date(), future=True)
    clock = CLOCK.search(phrase)
    part = next((name for name in PARTS if name in phrase), '')
    if day is None and not clock and not part:
        return None
    hour, minute = PARTS.get(part, 9), 0
    if clock:
        number = _numeral(clock['hour'])
        if number is None or number != int(number) or number > 24:
            return None
        hour = int(number) % 24
        if hour < 12 and (clock['part'] or part) in LATE or hour < 6 and (clock['part'] or part) == '中午':
            hour += 12
        minute = 30 if clock['minute'] == '半' else int(clock['minute'] or 0)
    at = datetime.combine(day or now.date(), time(hour, minute), tzinfo=now.tzinfo)
    return at if at > now else None


def request(user, row):
    from .talk import ask_again

    what = re.sub(r'^(请|帮我|到时候?|记得|要|去)+', '', row['task'] or row['excerpt']).strip('，。, ')[:200]
    now = timezone.localtime()
    at = moment(row['start'], now)
    if at is None:
        return ask_again(f'什么时候提醒你“{what}”？说个将来的时间，例如“明天上午 10 点”“两小时后”。')
    if at > now + timedelta(days=366):
        raise ValidationError('最多提醒一年以内的事。')
    if ChatReminder.objects.filter(user=user, done=False).count() >= MOST:
        raise ValidationError(f'还没到时间的提醒最多 {MOST} 条。')
    known = ChatReminder.objects.filter(user=user, done=False, text=what, due_at=at.replace(microsecond=0)).first()
    row = known or save(ChatReminder(user=user, text=what, due_at=at.replace(microsecond=0)), user)
    when = f'{at:%m-%d %H:%M}'
    offer(user, 'reminder', f'reminder:{row.pk}', f'{when} 提醒你', what, buttons=[['no', '取消这个提醒', 2]],
          payload={'reminder': row.pk})  # fmt: skip
    return f'好，{when} 提醒你：{what}。'


@register('reminder')
def _cancel(user, item, button, words, key):
    ChatReminder.objects.filter(pk=item.payload['reminder'], user=user, done=False).update(done=True)
    return '这个提醒取消了。'


@register('remind')
def _remind(user, item, button, words, key):
    if button == 'later':
        old = ChatReminder.objects.get(pk=item.payload['reminder'], user=user)
        save(ChatReminder(user=user, text=old.text, due_at=timezone.now() + timedelta(hours=1)), user)
        return '好，一小时后再提醒你。'
    return '好的。'


def ready(user, now):
    from ...models import ChatItem

    for row in ChatReminder.objects.filter(user=user, done=False, due_at__lte=now)[:20]:
        offer(user, 'remind', f'remind:{row.pk}', f'到时间了：{row.text}', f'你让我在 {timezone.localtime(row.due_at):%m-%d %H:%M} 提醒。',
              buttons=[['ok', '知道了', 1], ['later', '一小时后再提醒', 2]], payload={'reminder': row.pk})  # fmt: skip
        ChatItem.objects.filter(user=user, key=f'reminder:{row.pk}', status='open').update(
            status='closed', result='已经提醒过了。', updated_at=timezone.now()
        )
        row.done = True
        save(row, user)
