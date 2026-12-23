"""在项目评论里 @同事：对方在工作台“提到我的”看到，绑定了企业微信的同时收到卡片。"""

import hashlib

from django.contrib.auth import get_user_model
from rest_framework.exceptions import ValidationError

from apps.core.preferences import MAX_BODY, MAX_MENTIONS, add_comment
from apps.core.timeline import can_read_resource


def note(project, people, body):
    """给一个项目的若干同事留一条提醒；没有可提醒的人返回 None。people 须已去掉负责人本人。"""
    ids = sorted({p.pk for p in people if p.is_active})
    if not ids:
        return None
    return {'project': project.pk, 'people': ids[:MAX_MENTIONS], 'body': body[: MAX_BODY - 20]}


def payload(notes):
    notes = [row for row in notes if row]
    return {'notes': notes} if notes else {}


def tell(actor, key, data):
    """看不到这个项目的人不提醒；一个都提醒不到时不算办成。"""
    people = {
        p.pk: p for p in get_user_model().objects.filter(pk__in={pk for row in data['notes'] for pk in row['people']})
    }
    told = {}
    for index, row in enumerate(data['notes']):
        able = [pk for pk in row['people'] if can_read_resource(people[pk], 'project', row['project'])]
        if not able:
            continue
        add_comment(
            actor,
            hashlib.sha256(f'{key}-{index}'.encode()).hexdigest(),
            {'resource': f'project:{row["project"]}', 'body': f'【助手自动提醒】{row["body"]}', 'mentions': able},
        )
        told.update({pk: people[pk].display_name or people[pk].username for pk in able})
    if not told:
        raise ValidationError('相关同事没有查看这个项目的权限，请你通知。')
    return {'detail': f'已在项目评论里提醒 {"、".join(told.values())}。'}
