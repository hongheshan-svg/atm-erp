"""周报：每周五下班前用企业微信发给能看的人；每人只收到自己权限内的内容。"""

from datetime import time

from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.core import mail, wecom, wecom_bot
from apps.core.permissions import GENERAL_MANAGERS, has_role, reports_allowed, roles

from .. import weekly_report
from .base import Rule, note, reason_of, sweep
from .post import send_once

SEND_AT = time(16, 30)
LIMIT = 480  # 企业微信卡片正文最多 512 字节


def digest(report):
    """每区取第一行，按字节截断；全文在页面里看。"""
    lines = [f'{section["title"]}：{section["lines"][0]}' for section in report['sections'] if section['lines']]
    text = ''
    for line in lines:
        if len((text + line).encode()) > LIMIT:
            break
        text += f'{line}\n'
    return text.strip() or lines[0].encode()[:LIMIT].decode(errors='ignore')


def _recipients():
    for person in get_user_model().objects.filter(is_active=True).order_by('pk'):
        if reports_allowed(person):
            yield person, 'business', '/reports'
        # 总经理、管理员看经营周报就够；项目周报发给具体负责项目的人。
        if 'manager' in roles(person) and not has_role(person, GENERAL_MANAGERS):
            yield person, 'project', '/projects'


def run(setting):
    now = timezone.localtime()
    if now.weekday() != 4 or now.time() < SEND_AT:
        return
    year, week, _ = now.date().isocalendar()
    if not wecom.settings_snapshot()['enabled']:
        note(setting, 'wecom', '周报没有发出', '还没有启用企业微信。', done=False, link='/settings?section=company')
        return
    sweep(setting, [])
    # 聊天助手会把周报全文直接发给和它说过话的人，这里不再发。
    people = [person for person, *_ in _recipients()]
    outside = {person.pk for person in (wecom_bot.outside_chat(people) if wecom_bot.reports_on() else people)}
    for person, scope, link in _recipients():
        if person.pk not in outside:
            continue
        if not person.wecom_userid:
            continue
        title = f'{weekly_report.SCOPES[scope]} {year} 年第 {week} 周：{person.display_name or person.username}'

        def send(person=person, scope=scope, link=link):
            report = weekly_report.report(person, {'scope': scope})
            period = f'{report["period"]["start"]} 至 {report["period"]["end"]}'
            result = wecom.send_card([person], f'{report["title"]}（{period}）', digest(report), link)
            if not result['sent']:
                raise mail.NotSent('企业微信发送失败')
            return '已用企业微信发出。', {}

        try:
            send_once(setting, f'{year}-{week:02d}:{scope}:{person.pk}', title, link, {}, send)
        except Exception as exc:
            note(
                setting,
                f'{year}-{week:02d}:{scope}:{person.pk}',
                title,
                f'没有自动发出：{reason_of(exc)}',
                done=False,
                link=link,
            )


RULE = Rule(
    name='weekly',
    label='周报自动发送',
    brief='每周五下午，用企业微信把周报发给该看的人',
    about='每周五 16:30 以后，用企业微信把经营周报发给能看经营报表的人，把项目周报发给各项目经理。每人只收到自己权限内的内容，卡片里是要点和金额，点开看全文。没绑定企业微信的收不到。数字由程序计算，不经过 AI。',
    actor_label='由谁负责',
    roles=frozenset(GENERAL_MANAGERS),
    run=run,
)
