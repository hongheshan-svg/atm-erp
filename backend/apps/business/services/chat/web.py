"""网页右下角的助手：和企业微信里是同一个，听懂的话、出的卡片、办理的规则都一样，不用绑定企业微信。

卡片两边都看得到，谁先点算谁的；在网页上说出来的卡片不再往企业微信发一遍。
"""

import base64
import hashlib
import re
from pathlib import Path

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Case, IntegerField, When
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.permissions import PURCHASER_ROLES, has_role

from ...models import AgentSetting, ChatItem, ChatMessage
from .. import sheets
from ..agents.registry import AGENTS
from ..autopilot.base import reason_of
from . import inbound, items, papers, talk, watch

HISTORY = 30
LINK = re.compile(r'这件事要核对表单再提交：.*?我把表单填好。', re.S)
LOOK_EVERY = 60  # 反复开关窗口时，一分钟只找一次有没有新的事
COUNT_EVERY = 10 * 60  # 没打开窗口时，十分钟找一次，角标才会自己变
WHO = {'你是谁', '你好', '您好', '在吗', '你能帮我做什么', '你能做什么', '岗位助手是什么', '岗位助手怎么用'}
BUYERS = PURCHASER_ROLES | {'purchase_manager'}
IDEAS = (
    ({'manager', 'general_manager', 'admin'}, '项目风险'),
    ({'finance', 'admin'}, '付款风险'),
    ({'general_manager', 'finance', 'admin'}, '综合分析未来30天资金、回款和项目风险'),
    (BUYERS, '催货清单'),
    (BUYERS, '怎么从 BOM 多选下单'),
    (BUYERS, '还没到货的采购明细，按交期排'),
    ({'warehouse'}, '怎么拍送货单收货'),
    ({'warehouse'}, '收货填错了怎么改'),
    ({'finance'}, '怎么导入银行流水'),
    ({'finance'}, '把确定的银行流水自动匹配了'),
    ({'finance'}, '用 AI 智能对账'),
    ({'finance'}, '用 AI 匹配发票'),
    ({'finance'}, '逾期没收的款有哪些'),
    ({'sales_manager'}, '怎么报价和签约'),
    ({'manager', 'general_manager'}, '我的审批进度'),
    ({'manager', 'general_manager'}, '发货日期填错了怎么改'),
    ({'manager', 'general_manager'}, '周报'),
    ({'hr_admin'}, '怎么取企业微信考勤'),
    ({'admin'}, '岗位助手怎么启用'),
    ({'mechanical_engineer', 'electrical_engineer'}, '非标件改图怎么换版'),
)


def _cards(user):
    return (
        ChatItem.objects.filter(user=user, status=items.OPEN)
        .annotate(_is_info=Case(When(kind__in=items.INFO, then=1), default=0, output_field=IntegerField()))
        .order_by('_is_info', '-updated_at', '-pk')
    )


def waiting(user):
    """吉祥物上的数字：有几件事等本人点。"""
    return {'waiting': _cards(user).exclude(kind__in=items.INFO).count()}


def _card(item):
    return {
        'id': item.pk,
        'round': item.round,
        'title': item.title,
        'detail': item.detail,
        'link': item.link,
        'buttons': [{'key': key, 'text': text, 'main': style == 1} for key, text, style in item.buttons],
        'info': item.kind in items.INFO,
    }


def _intro(user):
    enabled = set(AgentSetting.objects.filter(enabled=True).values_list('name', flat=True))
    mine = [agent for agent in AGENTS.values() if has_role(user, set(agent.roles))]
    lines = ['我是岗位助手小岗。直接跟我说要办的事，或者问我系统怎么操作。']
    for agent in mine:
        state = '' if agent.name in enabled else '（还没启用，管理员可到“设置 → 岗位助手”打开）'
        lines.append(f'• **{agent.label}**：{agent.about}{state}')
    if not ai.status()['ready']:
        lines.append('还没有启用 AI：现在能按使用手册回答操作问题、处理下面的卡片；听懂整句话和看照片要先启用。')
    return '\n'.join(lines)


def _state(user):
    said = ChatMessage.objects.filter(user=user, msgid__startswith=ChatMessage.WEB).order_by('-pk')[:HISTORY]
    ideas = [text for roles, text in IDEAS if has_role(user, roles)]
    return {
        **waiting(user),
        'cards': [_card(item) for item in _cards(user)[:20]],
        'messages': [
            {'id': row.pk, 'text': row.text, 'file': row.filename, 'reply': row.reply, 'at': row.created_at.isoformat()}
            for row in reversed(said)
        ],
        'intro': _intro(user),
        'ideas': ['待办', *ideas[:4], '你能帮我做什么'],
    }


def look(user, every):
    if cache.add(f'assistant:look:{user.pk}:{every}', 1, every):
        items.tidy(user)
        watch.run_for(user)


def count(user):
    look(user, COUNT_EVERY)
    return waiting(user)


def open_panel(user):
    """打开窗口时顺便看看有没有新的事等本人办。"""
    look(user, LOOK_EVERY)
    return _state(user)


def _answer(user, message):
    if message.file:
        return papers.arrive(user, message)
    short = inbound.shortcut(message.text)
    if not items.expecting(user):
        if short in WHO:
            return f'{_intro(user)}\n\n{talk.help_for(user)}'
        if short in inbound.TODO:
            items.tidy(user)
            watch.run_for(user)
            count = waiting(user)['waiting']
            return f'有 {count} 件事等你处理，卡片在下面。' if count else '现在没有等你处理的事。'
    return inbound.respond(user, message)


def _keep(user, key, text, upload):
    """同一次发送重试只收一次；返回 (消息, 是不是新的)。"""
    if not key:
        raise ValidationError('缺少操作标识，请刷新页面后重试。')
    msgid = f'{ChatMessage.WEB}{user.pk}-{key}'[:200]
    found = ChatMessage.objects.filter(msgid=msgid).first()
    if found:
        return found, False
    message = ChatMessage(msgid=msgid, user=user, text=text, created_by=user, updated_by=user)
    if upload is not None:
        source = sheets.read(upload)  # 类型和大小不对的不留存
        upload.seek(0)
        content = upload.read()
        message.filename = source.name[-250:]
        digest = hashlib.sha256(content).hexdigest()[:16]
        message.file.save(f'{digest}{Path(source.name).suffix[:10]}', ContentFile(content), save=False)
    try:
        with transaction.atomic():
            message.save()
    except IntegrityError:
        return ChatMessage.objects.get(msgid=msgid), False
    return message, True


def say(user, key, data, upload=None):
    text = data.get('text') or ''
    if not isinstance(text, str) or len(text) > 5000:
        raise ValidationError({'text': '一次最多 5000 字。'})
    text = text.strip()
    if not text and upload is None:
        raise ValidationError({'text': '请输入要说的话，或选择一个文件。'})
    started = timezone.now()
    message, new = _keep(user, key, text, upload)
    file, form = None, ''
    if new:
        try:
            reply = _answer(user, message)
        except Exception as exc:
            reply = reason_of(exc)
        file, form = _file(reply), getattr(reply, 'form', '')
        if form:
            # 就在网页上，不用再给链接。
            reply = LINK.sub('我来打开对应的表单。', str(reply))
        message.reply = str(reply)[:5000]
        # 只改这两列：听懂时会把补充的话和上一句连起来存。
        ChatMessage.objects.filter(pk=message.pk).update(
            reply='风险明细仅当次展示，请重新查询。' if getattr(reply, 'private', False) else message.reply,
            incomplete=bool(getattr(reply, 'incomplete', False)),
        )
        _seen(user, started)
    return {**_state(user), 'reply': message.reply or '上一次发送还在处理，请稍等。', 'file': file, 'form': form}


def press(user, data):
    """点卡片上的按钮；办理和企业微信里点是同一个函数。"""
    number, round, button = data.get('item'), data.get('round'), data.get('button')
    if type(number) is not int or type(round) is not int or not isinstance(button, str):
        raise ValidationError('卡片参数不正确，请刷新后重试。')
    started = timezone.now()
    before = ChatItem.objects.filter(pk=number, user=user).values_list('status', flat=True).first()
    item, text, finished = items.press(user, number, button, round=round)
    more = ''
    if finished and before == items.OPEN:
        try:
            more = inbound._after(user, item, button)
        except Exception as exc:
            more = reason_of(exc)
        _seen(user, started)
    reply = '\n\n'.join(filter(None, [str(text), str(more)]))
    return {**_state(user), 'reply': reply, 'file': _file(more) or _file(text), 'finished': finished}


def _seen(user, started):
    """本人正在网页上看着的卡片，不再往企业微信发。"""
    ChatItem.objects.filter(user=user, status=items.OPEN, sent_at=None, updated_at__gte=started).update(
        sent_at=timezone.now()
    )


def _file(reply):
    content = getattr(reply, 'content', b'')
    return {'name': reply.filename, 'data': base64.b64encode(content).decode()} if content else None
