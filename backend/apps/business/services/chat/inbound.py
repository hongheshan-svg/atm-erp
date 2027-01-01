"""收到一帧以后做什么：认人、去重、分给说话、文件或按钮，再把结果回给本人。"""

import hashlib
import logging
import re
import uuid
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.core import wecom_bot
from apps.core.mail import NotSent, Uncertain
from apps.core.permissions import roles

from ...models import ChatItem, ChatMessage
from ..ask_data import current_reader
from ..autopilot.base import reason_of
from . import (
    actions,
    approvals,
    binding,
    desk,
    dues,
    files_ops,
    finance_ops,
    hours_fast,
    hr_self,
    items,
    longtail,
    materials,
    ops,
    outgoing,
    papers,
    reconcile,
    reports,
    returns,
    sales_ops,
    slots,
    talk,
    watch,
)

assert (
    actions
    and approvals
    and dues
    and files_ops
    and finance_ops
    and hours_fast
    and hr_self
    and longtail
    and materials
    and ops
    and reconcile
    and returns
    and sales_ops
    and slots
)  # 导入时登记各种卡片
logger = logging.getLogger(__name__)
FOLLOW = timedelta(minutes=10)
OUTSIDE = '这里只给本公司的员工用。'
PRIVATE = '这里只在单聊里办事，请点我的头像单独发给我，免得别人看到业务数据。'
YES = {'同意', '确认', '批准', '通过'}
NO = {'不同意', '取消', '驳回', '退回', '拒绝'}
TODO = {
    '待办',
    '我的待办',
    '有什么事',
    '待处理',
    '我的待办事项',
    '待办事项',
    '待办列表',
    '待办事项列表',
    '查看待办',
    '查询待办',
    '查看我的待办',
    '我有哪些待办',
    '我有什么待办',
    '今天有什么待办',
    '今天有我需要处理的事情吗',
    '我的待审批',
    '待审批',
}
REPORTS = {
    **{word: ('daily', 0) for word in ('日报', '今日日报', '今天的日报', '出日报')},
    '昨天的日报': ('daily', 1),
    **{word: ('weekly', 0) for word in ('周报', '本周周报', '出周报')},
    **{word: ('monthly', 0) for word in ('月报', '本月月报', '出月报')},
    **{word: ('monthly', 1) for word in ('上月月报', '上个月月报', '上个月的月报')},
}
SHORTCUTS = {'首页', '菜单', '常用操作', '岗位常用', '你好', '我的任务', 'ai查数据', 'ai 查数据'}
MY_ROLES = {
    '我是什么角色',
    '我是什么岗位',
    '我的角色',
    '我的岗位',
    '我有哪些角色',
    '我是什么权限',
    '我的权限',
    '我是谁',
    '查看我的角色',
}
HELPS = {'帮助', '怎么用', '你能干什么', '功能', 'help', '?', '？'}
SUFFIX = {b'\xff\xd8\xff': '.jpg', b'\x89PNG': '.png', b'%PDF': '.pdf', b'\xd0\xcf\x11\xe0': '.xls'}


def shortcut(words):
    short = words.lower().strip('。.!！~？? \t\r\n') or words
    if re.fullmatch(
        r'(?:请问[，,]?|请帮我|帮我|请)?(?:查看|查询|查一下|看一下|看看)?'
        r'我(?:现在|目前|当前)?(?:有(?:什么|哪些)权限|的权限(?:是什么|有哪些)?|能(?:查|查看)(?:什么|哪些数据))',
        re.sub(r'\s+', '', short),
    ):
        return '我的权限'
    return short


def person(body):
    """企业微信账号对应的唯一在职用户；外部企业的人一律不认。"""
    sender = body.get('from') or {}
    account = str(sender.get('userid') or '').strip()
    if not account or sender.get('corpid'):
        return None
    found = list(get_user_model().objects.filter(wecom_userid__iexact=account, is_active=True)[:2])
    return found[0] if len(found) == 1 else None


def _stranger(body):
    sender = body.get('from') or {}
    account = str(sender.get('userid') or '').strip()
    if not account or sender.get('corpid'):
        return OUTSIDE
    if get_user_model().objects.filter(wecom_userid__iexact=account).exists():
        return '你的 ERP 账号已停用，请联系管理员。'
    text = (body.get(body.get('msgtype')) or {}).get('content', '') if body.get('msgtype') in {'text', 'voice'} else ''
    return binding.knock(account[:100], text)


def receive(bot, frame):
    body, number = frame.get('body') or {}, str(frame['headers']['req_id'])
    event = body.get('event') or {}
    user = person(body)
    if event:
        _event(bot, number, user, body, event)
        return
    stream = uuid.uuid4().hex
    if body.get('chattype') != 'single' or user is None:
        _say(bot, number, stream, _stranger(body) if body.get('chattype') == 'single' else PRIVATE)
        return
    message = _keep(user, body)
    if message is None:
        return
    short = shortcut(message.text)
    if body.get('msgtype') in {'text', 'voice'} and short in HELPS | TODO | MY_ROLES | SHORTCUTS:
        try:
            if short in SHORTCUTS:
                if short == '我的任务':
                    card = desk.navigate(user, '', 'tasks_0')
                elif short == '岗位常用':
                    card = desk.quick(user)
                elif short.startswith('ai'):
                    card = desk.questions(user, '')
                else:
                    card = desk.home(user)
            elif short in MY_ROLES:
                card = desk.profile(user)
            elif short in HELPS:
                card = desk.menu(user)
            else:
                card = desk.inbox(user, refresh=True)
            summary = card['sub_title_text'] if short in MY_ROLES else card['main_title']['title']
            ChatMessage.objects.filter(pk=message.pk).update(reply=summary)
            bot.reply_card(number, card)
        except Uncertain:
            logger.warning('企业微信未确认收到回复卡片')
        except NotSent:
            _say(
                bot,
                number,
                stream,
                talk.help_for(user)
                if short in HELPS
                else summary
                if short in MY_ROLES
                else summary + '，请到 ERP 工作台查看。',
                user,
            )
        except Exception as exc:
            logger.exception('待办卡片生成失败')
            _say(bot, number, stream, reason_of(exc), user)
        return
    try:
        bot.stream(number, stream, '收到，正在处理…', finish=False)
    except (NotSent, Uncertain):
        logger.info('没有回上“收到”')
    with items.capture() as offered:
        try:
            reply = _answer(bot, user, message, body)
        except Exception as exc:
            reply = str(exc) if isinstance(exc, NotSent) else reason_of(exc)
    try:
        user = current_reader(user)
    except PermissionDenied:
        _say(bot, number, stream, '账号或权限已变更，请重新查询。')
        return
    incomplete = bool(getattr(reply, 'incomplete', False))
    stored = '分析明细仅当次展示，请重新查询。' if getattr(reply, 'private', False) else str(reply)[:5000]
    ChatMessage.objects.filter(pk=message.pk).update(reply=stored, incomplete=incomplete)
    if not outgoing.reply_with_item(bot, user, number, stream, items.linked(str(reply)), offered):
        hint = '请按上方提示补充信息，也可以点下面的按钮查看其他事项。' if incomplete else ''
        _say(bot, number, stream, str(reply), user, card=desk.home(user, hint=hint))
    if getattr(reply, 'content', b''):
        _send_file(bot, user, reply)
    outgoing.flush(bot, user)


def _say(bot, number, stream, text, user=None, *, card=None):
    text = items.format_wecom_markdown(items.linked(text))
    try:
        if card:
            try:
                bot.stream(number, stream, text, finish=True, card=card)
                return
            except NotSent:
                pass
        bot.stream(number, stream, text, finish=True)
    except Uncertain:
        logger.warning('未收到企业微信最终回复回执，不重复发送')
    except NotSent:
        # 处理得久了原来的会话回不上，改为主动发一条。
        if user:
            try:
                target = wecom_bot.reply_connection(bot)
                current = person({'from': {'userid': user.wecom_userid}})
                if (
                    not current
                    or current.pk != user.pk
                    or roles(current) != roles(user)
                    or current.management_reports != user.management_reports
                ):
                    return
                target.text(user.wecom_userid, text)
            except (NotSent, Uncertain) as exc:
                logger.warning('没有回上消息：%s', exc)


def _keep(user, body):
    """同一条消息企业微信可能重发，只收一次。"""
    kind = body.get('msgtype')
    if kind == 'mixed':
        parts = (body.get('mixed') or {}).get('msg_item') or []
        text = '\n'.join((part.get('text') or {}).get('content', '') for part in parts if part.get('msgtype') == 'text')
    else:
        text = (body.get(kind) or {}).get('content', '') if kind in {'text', 'voice'} else ''
    msgid = str(body.get('msgid') or '')[:200]
    if not msgid:
        return None
    try:
        with transaction.atomic():
            return ChatMessage.objects.create(
                msgid=msgid, user=user, text=str(text).strip()[:5000], created_by=user, updated_by=user
            )
    except IntegrityError:
        return None


def _files(body):
    kind = body.get('msgtype')
    if kind in {'image', 'file'}:
        return [body.get(kind) or {}]
    if kind == 'mixed':
        parts = (body.get('mixed') or {}).get('msg_item') or []
        return [part['image'] for part in parts if part.get('msgtype') == 'image' and part.get('image')]
    return []


def _save(user, message, part, index):
    """一条消息带几张图时，每张各记一份。"""
    content, name = wecom_bot.download(part.get('url'), part.get('aeskey') or '')
    if not Path(name).suffix:
        name = (name or '照片') + next((suffix for head, suffix in SUFFIX.items() if content.startswith(head)), '')
    if index:
        message = ChatMessage(
            msgid=f'{message.msgid[:190]}#{index}', user=user, text=message.text, created_by=user, updated_by=user
        )
    message.filename = name[:250]
    message.file.save(f'{hashlib.sha256(content).hexdigest()[:16]}{Path(name).suffix[:10]}', ContentFile(content))
    return message


def _answer(bot, user, message, body):
    files = _files(body)
    if files:
        replies = []
        for index, part in enumerate(files[:5]):
            try:
                replies.append(papers.arrive(user, _save(user, message, part, index)))
            except NotSent as exc:
                replies.append(str(exc))
            except Exception as exc:
                replies.append(reason_of(exc))
        reply = _join(replies)
        incomplete = any(getattr(row, 'incomplete', False) for row in replies)
        return talk.ask_again(reply) if incomplete else reply
    return respond(user, message)


def respond(user, message):
    """对一句文字的回话；企业微信和网页共用。"""
    words = message.text
    if not words:
        return '我能看文字、语音、照片和文件，这一条看不了。'
    short = shortcut(words)
    if short in MY_ROLES:
        return desk.permission_summary(user)
    waiting = items.expecting(user)
    if waiting:
        if short in {'取消', '算了'}:
            waiting.asking = ''
            if waiting.kind == 'slot':
                waiting.status = ChatItem.Status.CLOSED
                waiting.result = '已取消。'
                waiting.save(update_fields=['asking', 'status', 'result', 'updated_at'])
            else:
                waiting.save(update_fields=['asking', 'updated_at'])
            return '好的，先不办。'
        button = waiting.asking
        item, text, _ = items.press(user, waiting.pk, button, words=words)
        more = _after(user, item, button)
        return _join([text, more]) if more else text
    if short.lower() in HELPS:
        return talk.help_for(user)
    if short in TODO:
        watch.run_for(user)
        count = outgoing.resend(user)
        return f'有 {count} 件事等你处理，卡片马上发来。' if count else '现在没有等你处理的事。'
    if short in REPORTS:
        return _report(user, *REPORTS[short])
    if short in YES | NO:
        return _short(user, short)
    fast_hours = hours_fast.try_handle(user, short, words)
    if fast_hours is not None:
        return fast_hours
    history = ChatMessage.objects.filter(user=user, created_at__gte=timezone.now() - FOLLOW, pk__lt=message.pk)
    web = message.msgid.startswith(ChatMessage.WEB)
    channel = history.filter if web else history.exclude
    recent = list(channel(msgid__startswith=ChatMessage.WEB).exclude(text='').order_by('-pk')[:4])
    last = recent[0] if recent else None
    if last and last.incomplete:
        recent = recent[1:]
        words = f'{last.text}，{words}'
        ChatMessage.objects.filter(pk=message.pk).update(text=words[:5000])
    return talk.listen(
        user,
        words,
        [row.text[:300] for row in reversed(recent[:3])],
        turn=(message.pk, last.pk if last else None),
    )


def _join(replies):
    """几段回话合成一段；其中带的文件不能丢。"""
    text = '\n\n'.join(replies)
    file = next((row for row in replies if getattr(row, 'content', b'')), None)
    if file is None:
        return text
    joined = reports.Attachment(text)
    joined.filename, joined.content = file.filename, file.content
    return joined


def _report(user, name, back):
    today = timezone.localdate()
    when = today
    if back:
        when = today - timedelta(days=1) if name == 'daily' else today.replace(day=1) - timedelta(days=1)
    return reports.give(user, name, when, key=f'asked:{name}:{when}', again=True)


def _short(user, word):
    """只回“同意”时，手上正好有一张卡片才办，免得批错。"""
    waiting = ChatItem.objects.filter(user=user, status=items.OPEN, sent_at__isnull=False)
    rows = list(waiting.exclude(kind__in=items.INFO)[:2])
    if len(rows) != 1:
        return '有几件事等你处理，请直接点卡片上的按钮。' if rows else '现在没有等你处理的事。'
    names = [name for name, *_ in rows[0].buttons]
    wanted = 'ok' if word in YES else 'no'
    if wanted not in names:
        return '请直接点卡片上的按钮。'
    item, text, _ = items.press(user, rows[0].pk, wanted)
    return _after(user, item, wanted) or text


def _after(user, item, button):
    kind = items.KINDS.get(item.kind) if item else None
    return kind.after(user, item, button) if kind and kind.after and item.status == ChatItem.Status.DONE else ''


def _redraw(bot, number, user, card):
    try:
        bot.update_card(number, card)
    except NotSent:
        # 客户端更新窗口已过时只补一张新卡，不重复执行业务动作。
        try:
            bot.card(user.wecom_userid, {**card, 'task_id': f'desk_{user.pk}_{uuid.uuid4().hex}'})
        except (NotSent, Uncertain):
            logger.info('待办卡片没有补发成功')
    except Uncertain:
        pass


def _event(bot, number, user, body, event):
    kind = event.get('eventtype')
    if body.get('chattype') not in (None, 'single'):
        return
    if kind == 'enter_chat':
        try:
            if user:
                bot.reply_card(number, desk.home(user), welcome=True)
            else:
                bot.welcome(number, binding.ASK)
        except (NotSent, Uncertain):
            pass
        return
    if kind != 'template_card_event' or user is None:
        return
    detail = event.get('template_card_event') or event
    task = str(detail.get('task_id') or '')
    button = str(detail.get('event_key') or '')
    if re.fullmatch(rf'desk_{user.pk}_[a-f0-9]{{32}}', task):
        # 首次点击也代表本人已使用机器人。只留一次联系记录，不把按钮文字混入对话。
        if not ChatMessage.objects.filter(user=user).exclude(msgid__startswith=ChatMessage.WEB).exists():
            _keep(user, {'msgid': task})
        if button.startswith('query_'):
            # 同一回调可能重投。尚未结束时再次点击同一问题也不重复请求模型。
            token = f'bot-query:{task}:{button}'
            if not cache.add(token, True, 120):
                return
            try:
                card = desk.navigate(user, task, button)
            except Exception as exc:
                card = desk.home(user, task, hint=reason_of(exc))
            finally:
                cache.delete(token)
        else:
            card = desk.navigate(user, task, button)
        if card:
            try:
                user = current_reader(user)
            except PermissionDenied:
                return
            _redraw(bot, number, user, card)
            return
        action = re.fullmatch(r'act_(\d{1,18})_(\d{1,9})_(.{1,96})', button)
        if not action:
            return
        item_id, round, button = int(action[1]), int(action[2]), action[3]
        row = (
            ChatItem.objects.filter(user=user, pk=item_id, round=round, status=items.OPEN)
            .exclude(kind__in=items.INFO)
            .first()
        )
        if not row or not items.current(row):
            _redraw(bot, number, user, desk.inbox(user, task, notice='待办已更新，请重新选择。'))
            return
    else:
        item_id, round = items.parse(task)
        if item_id is None:
            return
    item, text, finished = items.press(user, item_id, button, round=round)
    if task.startswith('desk_') and finished:
        _redraw(bot, number, user, desk.inbox(user, task, notice=text))
    elif item is not None and finished and item.status != items.OPEN:
        try:
            # 五秒内把卡片换成结果，超时就只发文字。
            bot.update_card(number, items.finished_card(item, text))
        except (NotSent, Uncertain):
            _tell(bot, user, text)
    else:
        _tell(bot, user, text)
    try:
        more = _after(user, item, button) if finished else ''
    except Exception as exc:
        more = reason_of(exc)
    if more:
        _tell(bot, user, more)
    outgoing.flush(bot)


def _send_file(bot, user, reply):
    """返回发没发出去；没发出去时告诉本人到系统里取。"""
    try:
        bot.file(user.wecom_userid, reply.filename, reply.content)
        return True
    except NotSent:
        _tell(bot, user, f'文件“{reply.filename}”没有发出去，请稍后再要一次，或到系统里办。')
    except Uncertain as exc:
        logger.warning('不确定文件有没有发出：%s', exc)
        return True
    return False


def _tell(bot, user, text):
    try:
        if getattr(text, 'content', b'') and not _send_file(bot, user, text):
            return
        bot.text(user.wecom_userid, items.format_wecom_markdown(items.linked(str(text))))
    except (NotSent, Uncertain) as exc:
        logger.warning('没有回上消息：%s', exc)
