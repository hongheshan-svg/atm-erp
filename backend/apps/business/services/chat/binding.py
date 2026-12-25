"""绑定账号：员工给机器人发一句姓名，管理员对上人点一下，不用去后台查 UserId。"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import ADMIN, require_role

from ...models import ChatMessage
from ..common import fields, identity
from .items import offer

WAITING = 'wecom-bot:strangers'
KEEP = 7 * 24 * 3600
MOST = 200
ASK = '你还没有绑定 ERP 账号。请直接回复你的姓名，管理员核对后就能用了。'


def knock(account, text):
    """记下本公司没绑定的账号和对方自己写的姓名；姓名没有核实过，由管理员判断。"""
    waiting = cache.get(WAITING) or {}
    if account not in waiting and len(waiting) >= MOST:
        return ASK
    said = ' '.join(str(text).split())[:30]
    before = waiting.get(account) or {}
    waiting[account] = {'said': said or before.get('said', ''), 'at': timezone.now().isoformat()}
    cache.set(WAITING, waiting, KEEP)
    return f'收到，已转给管理员核对“{said}”。绑定好会通知你。' if said and before else ASK


def listing(user):
    require_role(user, ADMIN)
    people = get_user_model().objects.filter(is_active=True, wecom_userid='').order_by('pk')
    names = [(person.pk, person.display_name or person.username) for person in people]
    rows = []
    for account, row in (cache.get(WAITING) or {}).items():
        same = [pk for pk, name in names if name == row['said']]
        # 只有一个同名的人才预选；绑不绑由管理员定。
        rows.append({'account': account, **row, 'suggested': same[0] if len(same) == 1 else None})
    return {'waiting': rows, 'people': [{'id': pk, 'name': name} for pk, name in names]}


def bind(actor, key, data):
    fields(data, {'account', 'user'})
    account = str(data.get('account') or '')

    def execute(user):
        waiting = cache.get(WAITING) or {}
        if account not in waiting:
            raise ValidationError('这个账号不在等待绑定的名单里，请让对方再给机器人发一句话。')
        users = get_user_model().objects
        person = get_object_or_404(users.select_for_update(), pk=identity(data.get('user'), 'user'), is_active=True)
        if person.wecom_userid:
            raise Conflict('这个人已经绑定了别的企业微信账号，要更换请到“用户管理”。')
        if users.filter(wecom_userid__iexact=account).exists():
            raise Conflict('这个企业微信账号已经绑定给别人。')
        person.wecom_userid = account
        person.save(update_fields=['wecom_userid'])
        AuditLog.objects.create(
            actor=user, operation='chat.bind', resource=f'user:{person.pk}', detail={'wecom_userid': account}
        )
        # 对方已经和机器人说过话，可以主动发卡片了。
        ChatMessage.objects.get_or_create(
            msgid=f'bind:{account}:{person.pk}', defaults={'user': person, 'created_by': user, 'updated_by': user}
        )
        from .talk import help_for

        offer(person, 'news', 'bound', '账号绑定好了', help_for(person), buttons=[['ok', '知道了', 1]], again=True)
        waiting.pop(account)
        cache.set(WAITING, waiting, KEEP)
        return {'user': person.pk}

    return perform(
        actor=actor,
        key=key,
        operation='chat.bind',
        payload=dict(data),
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )
