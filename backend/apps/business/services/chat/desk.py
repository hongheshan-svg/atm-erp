"""企业微信单聊待办。导航仅重绘当前卡片，业务按钮仍由原卡片服务办理。"""

import re
import uuid

from django.utils import timezone

from apps.core import ai
from apps.core.permissions import OPERATION_ROLES, has_role, role, roles

from ...models import ChatItem
from ...task_milestones import AUTOMATIC
from .. import ask_data
from ..autopilot.base import child_key
from . import actions, items, talk, watch

PAGE = 3


def button(text, key, style=2):
    return {'text': text, 'key': key, 'style': style}


def _card(user, task, title, detail, buttons, link='/workbench'):
    body = {
        'task_id': task or f'desk_{user.pk}_{uuid.uuid4().hex}',
        'card_type': 'button_interaction',
        'main_title': {'title': title[:60]},
        'sub_title_text': detail[: items.SHORT],
        'button_list': buttons[:6],
    }
    url = items.link_url(link)
    if url:
        body['jump_list'] = [{'type': 1, 'title': '打开 ERP', 'url': url}]
    return body


def _pages(prefix, page, last):
    buttons = []
    if page:
        buttons.append(button('上一页', f'{prefix}{page - 1}'))
    if page < last:
        buttons.append(button('下一页', f'{prefix}{page + 1}'))
    return buttons


def identity(user):
    primary = role(user)
    other = [label for value, label in user.Role.choices if value in roles(user) - {primary}]
    return '当前岗位为' + user.Role(primary).label + ('，兼任' + '、'.join(other) if other else '') + '。'


def profile(user, task=''):
    return _card(
        user, task, '我的 ERP 角色', identity(user), [button('我的待办', 'refresh', 1), button('岗位帮助', 'help_0')]
    )


QUESTIONS = {
    'projects': ('项目进度', '有多少执行中的项目？请统计项目数、任务总数和已完成任务数。'),
    'purchases': ('待收货采购', '有多少待收货和部分收货的采购单？请按状态统计采购单数量。'),
    'stocks': ('库存分布', '按库位统计现有库存中数量大于零的记录数，只列前五个库位。'),
    'sales': ('本月签约', '本月签约的销售单一共多少张？'),
}


def home(user, task='', *, hint=''):
    buttons = [button('我的待办', 'refresh', 1), button('我的任务', 'tasks_0'), button('我的角色', 'role')]
    if ai.status()['ready']:
        buttons.append(button('AI 查数据', 'ask', 1))
    buttons.append(button('岗位帮助', 'help_0'))
    return _card(
        user, task, 'ERP 助手', hint or identity(user) + '\n点卡片选择操作，也可以发文字、语音、照片或表格。', buttons
    )


def questions(user, task):
    buttons = []
    if ai.status()['ready']:
        allowed = ask_data._available(user)
        buttons = [button(label, 'query_' + key, 1) for key, (label, _) in QUESTIONS.items() if key in allowed]
    text = '按你的 ERP 数据范围查询，也可直接说出项目号、日期和问题。' if buttons else '当前没有可用的 AI 快捷查询。'
    return _card(user, task, 'AI 查数据', text, [*buttons, button('返回首页', 'home')])


def query(user, task, key):
    if key not in QUESTIONS or not ai.status()['ready'] or key not in ask_data._available(user):
        return questions(user, task)
    title, question = QUESTIONS[key]
    result = talk._query(user, {'excerpt': question}, question, dataset=key).replace('**', '')
    if len(result) > items.SHORT:
        result = result[:165].rpartition('\n')[0] + '\n完整结果请在工作台「问数据」中查看。'
    return _card(user, task, title, result, [button('继续查询', 'ask'), button('返回首页', 'home')])


def _tasks(user, task, page):
    rows = actions.my_tasks(user).exclude(milestone__in=AUTOMATIC)
    count = rows.count()
    last = max(0, (count - 1) // PAGE)
    page = min(page, last)
    lines, buttons = [], []
    for index, row in enumerate(rows[page * PAGE : (page + 1) * PAGE], 1):
        lines.append(f'{index}. {row.project.code} · {row.title[:26]} · {row.due_date or "未定"}')
        if has_role(user, OPERATION_ROLES):
            buttons.append(button(f'第{index}项报工时', f'hours_{row.pk}_{page}', 1))
    return _card(
        user,
        task,
        f'我的任务 · {count} 项 · {page + 1}/{last + 1}',
        '\n'.join(lines) or '没有待执行任务。',
        [*buttons, *_pages('tasks_', page, last), button('返回首页', 'home')],
    )


def _hours(user, task, pk, source, hours=None):
    row = actions.my_tasks(user).exclude(milestone__in=AUTOMATIC).filter(pk=pk).first()
    if not row or not has_role(user, OPERATION_ROLES):
        return _tasks(user, task, source)
    today = timezone.localdate().isoformat()
    facts = f'{row.project.code} · {row.title}\n日期 {today}'
    if not hours:
        buttons = [button(f'{h} 小时', f'hours_{pk}_{source}_{h}', 1) for h in (1, 2, 4, 8)]
        return _card(
            user,
            task,
            '今天用了几小时？',
            facts + '\n其他时长可发语音或文字。',
            [*buttons, button('返回任务', f'tasks_{source}')],
            f'/projects/{row.project_id}',
        )
    key = child_key('desk-time', task, pk, today)
    item = items.offer(
        user,
        'time',
        key,
        f'填工时：{hours} 小时',
        facts,
        payload={'task': pk, 'date': today, 'hours': str(hours), 'reason': row.title[:200]},
    )
    if item.status != items.OPEN:
        return home(user, task, hint='本次工时已处理。要再次填报，请从新卡片进入。')
    # 这张确认卡由点选回调就地展示，仍可从待办重开。
    ChatItem.objects.filter(pk=item.pk, round=item.round, sent_at=None).update(sent_at=timezone.now())
    return detail(user, task, item.pk, item.round, 0, 0)


def menu(user, task='', page=0):
    lines = [text.replace('**', '') for roles, text in talk.HELP if has_role(user, roles)]
    last = max(0, (len(lines) - 1) // PAGE)
    page = min(page, last)
    detail = '\n'.join('• ' + line for line in lines[page * PAGE : (page + 1) * PAGE])
    return _card(
        user,
        task,
        f'ERP 助手 · 岗位帮助 {page + 1}/{last + 1}',
        detail,
        [
            button('我的待办', 'refresh', 1),
            button('我的角色', 'role'),
            button('常用操作', 'home'),
            *_pages('help_', page, last),
        ],
    )


def inbox(user, task='', page=0, *, refresh=False, notice=''):
    items.tidy(user)
    if refresh:
        watch.run_for(user)
    rows = (
        ChatItem.objects.filter(user=user, status=items.OPEN)
        .exclude(kind__in=items.INFO)
        .order_by('-updated_at', '-pk')
    )
    count = rows.count()
    last = max(0, (count - 1) // PAGE)
    page = min(page, last)
    lines, buttons = [], []
    for i, row in enumerate(rows[page * PAGE : (page + 1) * PAGE], 1):
        lines.append(f'{i}. {row.title[:40]}' + ('…' if len(row.title) > 40 else ''))
        buttons.append(button(f'查看第{i}项', f'view_{row.pk}_{row.round}_0_{page}', 1))
    buttons.extend(_pages('page_', page, last))
    buttons.append(button('刷新待办', 'refresh'))
    if len(buttons) < 6:
        buttons.append(button('岗位帮助', 'help_0'))
    heading = f'我的待办 · {count} 件 · {page + 1}/{last + 1}'
    detail = '\n'.join(lines) or '现在没有等你处理的事。'
    return _card(user, task, heading, (notice[:50] + '\n' if notice else '') + detail, buttons)


def detail(user, task, pk, version, page, source):
    row = (
        ChatItem.objects.filter(user=user, status=items.OPEN, pk=pk, round=version).exclude(kind__in=items.INFO).first()
    )
    if not row or not items.current(row):
        return inbox(user, task, source, notice='这项待办已更新或不再由你处理。')
    body = row.title[50:] + ('\n' if len(row.title) > 50 else '') + row.detail
    last = max(0, (len(body) - 1) // items.SHORT)
    page = min(page, last)
    buttons = []
    if page == last:
        buttons = [button(text[:10], f'act_{pk}_{version}_{name}', style) for name, text, style in row.buttons[:6]]
    if len(buttons) < 6:
        buttons.append(button('返回待办', f'page_{source}'))
    if page < last:
        buttons.append(button('继续查看', f'view_{pk}_{version}_{page + 1}_{source}', 1))
    if page and len(buttons) < 6:
        buttons.append(button('上一页', f'view_{pk}_{version}_{page - 1}_{source}'))
    title = row.title[:50] + (f' {page + 1}/{last + 1}' if last else '')
    return _card(
        user, task, title, body[page * items.SHORT : (page + 1) * items.SHORT] or '请核对后操作。', buttons, row.link
    )


def navigate(user, task, key):
    if key == 'home':
        return home(user, task)
    if key == 'ask':
        return questions(user, task)
    if key.startswith('query_'):
        return query(user, task, key[6:])
    if match := re.fullmatch(r'tasks_(\d{1,6})', key):
        return _tasks(user, task, int(match[1]))
    if match := re.fullmatch(r'hours_(\d{1,18})_(\d{1,6})(?:_([1248]))?', key):
        return _hours(user, task, int(match[1]), int(match[2]), int(match[3]) if match[3] else None)
    if key == 'role':
        return profile(user, task)
    if key == 'refresh':
        return inbox(user, task, refresh=True)
    if match := re.fullmatch(r'(help|page)_(\d{1,6})', key):
        return (menu if match[1] == 'help' else inbox)(user, task, int(match[2]))
    if match := re.fullmatch(r'view_(\d{1,18})_(\d{1,9})_(\d{1,4})_(\d{1,6})', key):
        return detail(user, task, *map(int, match.groups()))
    return None
