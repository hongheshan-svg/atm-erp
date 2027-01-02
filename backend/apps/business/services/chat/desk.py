"""企业微信单聊待办。导航仅重绘当前卡片，业务按钮仍由原卡片服务办理。"""

import re
import uuid

from django.utils import timezone

from apps.core import ai
from apps.core.permissions import (
    BUSINESS_FINANCE,
    FINANCE,
    GENERAL_MANAGERS,
    MANAGERS,
    OPERATION_ROLES,
    PURCHASERS,
    SALES,
    WAREHOUSE,
    has_role,
    reports_allowed,
    role,
    roles,
)

from ...models import ChatItem, Delivery, PurchaseLine
from ...task_milestones import AUTOMATIC
from .. import ask_data, boss_approval
from ..autopilot.base import child_key
from ..common import ZERO
from . import actions, briefing, finance_ops, hr_self, items, ops, reconcile, reports, sales_ops, talk, watch

# 企业微信模板卡片固定宽度：3/5/6 个按钮会按每行 3 个排版，4 字按钮会被截成“我的...”。
# 导航卡片统一控制为 2 或 4 个按钮（每行 2 个），确保每个按钮文字完整可见。
PAGE = 2
HELP_PAGE = 3


def button(text, key, style=2):
    return {'text': text, 'key': key, 'style': style}


def _card(user, task, title, detail, buttons, link='/workbench', *, source=None, fields=None, desc=''):
    main_title = {'title': title[:60]}
    if desc:
        main_title['desc'] = desc[:30]
    body = {
        'task_id': task or f'desk_{user.pk}_{uuid.uuid4().hex}',
        'card_type': 'button_interaction',
        'source': source or {'desc': 'ERP 助手', 'desc_color': 3},
        'main_title': main_title,
        'sub_title_text': detail[: items.SHORT],
        'button_list': buttons[:6],
    }
    if fields:
        body['horizontal_content_list'] = fields[:6]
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


def _role_fields(user):
    primary = role(user)
    other = [label for value, label in user.Role.choices if value in roles(user) - {primary}]
    rows = [{'keyname': '主岗位', 'value': user.Role(primary).label}]
    if other:
        rows.append({'keyname': '兼任岗位', 'value': '、'.join(other)[:30]})
    return rows


def identity(user):
    primary = role(user)
    other = [label for value, label in user.Role.choices if value in roles(user) - {primary}]
    return '当前岗位为' + user.Role(primary).label + ('，兼任' + '、'.join(other) if other else '') + '。'


def permission_summary(user):
    text = identity(user)
    if has_role(user, GENERAL_MANAGERS):
        text += '可管理全部项目和销售合同。'
    if reports_allowed(user):
        text += '可查看经营报表。'
    labels = [source.label for source, _, _ in ask_data._available(user).values()]
    if not labels:
        return text + '当前没有可用的问数类别。'
    text += f'\n可查 {len(labels)} 类数据，明细和操作另按权限核验。'
    examples = labels.copy()
    while examples:
        result = text + '\n' + '、'.join(examples) + ('等。' if len(examples) < len(labels) else '。')
        if len(result) <= items.SHORT:
            return result
        examples.pop()
    return text


def profile(user, task=''):
    return _card(
        user,
        task,
        '我的 ERP 角色',
        permission_summary(user),
        [button('我的待办', 'refresh', 1), button('岗位帮助', 'help_0')],
        source={'desc': '角色与权限', 'desc_color': 3},
        fields=_role_fields(user),
    )


QUESTIONS = {
    'projects': ('项目进度', '有多少执行中的项目？请统计项目数、任务总数和已完成任务数。'),
    'purchases': ('待收货采购', '有多少待收货和部分收货的采购单？请按状态统计采购单数量。'),
    'stocks': ('库存分布', '按库位统计现有库存中数量大于零的记录数，只列前五个库位。'),
    'sales': ('本月签约', '本月签约的销售单一共多少张？'),
}


def home(user, task='', *, hint=''):
    # 固定 4 个按钮（2×2 排版）；当前角色和待办数以结构化字段高亮呈现。
    third = button('AI 查数据', 'ask', 1) if ai.status()['ready'] else button('我的角色', 'role')
    buttons = [button('我的待办', 'refresh', 1), button('岗位常用', 'quick', 1), third, button('岗位帮助', 'help_0')]
    waiting = items.open_for(user).exclude(kind__in=items.INFO).count()
    fields = [
        *_role_fields(user)[:1],
        {'keyname': '待办事项', 'value': f'{waiting} 件待处理' if waiting else '暂无待办'},
    ]
    return _card(
        user,
        task,
        'ERP 助手',
        hint or identity(user) + '\n点下方按钮直达业务，也可直接发单号/项目名、语音、照片或表格。',
        buttons,
        source={'desc': 'ERP 工作台助手', 'desc_color': 2 if waiting else 3},
        fields=fields,
    )


def quick(user, task=''):
    """按当前岗位定制的 2×2 高频快捷菜单，免打字直达核心业务。"""
    buttons = []
    if boss_approval.is_boss(user):
        buttons = [
            button('审批进度', 'progress', 1),
            button('今日日报', 'daily_report', 1),
            button('假期工资条', 'my_hr'),
            button('返回首页', 'home'),
        ]
    elif has_role(user, PURCHASERS):
        buttons = [
            button('待催货清单', 'expedite', 1),
            button('缺料查单', 'shortage', 1),
            button('审批进度', 'progress'),
            button('返回首页', 'home'),
        ]
    elif has_role(user, WAREHOUSE):
        buttons = [
            button('隔离待检品', 'quarantine_list', 1),
            button('我的任务', 'tasks_0', 1),
            button('假期工资条', 'my_hr'),
            button('返回首页', 'home'),
        ]
    elif has_role(user, BUSINESS_FINANCE):
        buttons = [
            button('未核销流水', 'unmatched_bank', 1),
            button('客户欠款', 'ar_unpaid', 1),
            button('自动对账', 'auto_reconcile'),
            button('返回首页', 'home'),
        ]
    elif has_role(user, SALES) and not has_role(user, MANAGERS):
        buttons = [
            button('我的销售单', 'my_sales', 1),
            button('客户欠款', 'ar_unpaid', 1),
            button('审批进度', 'progress'),
            button('返回首页', 'home'),
        ]
    elif has_role(user, MANAGERS):
        buttons = [
            button('我的任务', 'tasks_0', 1),
            button('待验收项目', 'pending_accept', 1),
            button('审批进度', 'progress'),
            button('返回首页', 'home'),
        ]
    else:
        buttons = [
            button('我的任务', 'tasks_0', 1),
            button('审批进度', 'progress', 1),
            button('假期工资条', 'my_hr'),
            button('返回首页', 'home'),
        ]
    if has_role(user, MANAGERS | FINANCE):
        buttons[-1] = button('风险检查', 'risks')
    return _card(
        user,
        task,
        '岗位常用操作',
        identity(user) + '\n点下方按钮直接办理或查询；也可直接发采购单号、项目号或“查库存 物料名”。',
        buttons,
        source={'desc': '岗位快捷入口', 'desc_color': 3},
        fields=_role_fields(user),
    )


def _text_card(user, task, title, text, link='/workbench', *, back='quick'):
    plain = items.card_text(text.replace('**', ''))
    if len(plain) > items.SHORT:
        summary = plain[:170].rpartition('\n')[0] or plain[:169] + '…'
        plain = summary + '\n更多详情请直接发送文字或点下方链接查看。'
    return _card(user, task, title, plain, [button('岗位常用', back), button('返回首页', 'home')], link)


def _quarantine_summary(user, task):
    if not has_role(user, WAREHOUSE):
        return quick(user, task)
    lines = list(
        PurchaseLine.objects.filter(purchase__status__in=['approved', 'partial'], pending_quantity__gt=ZERO)
        .select_related('purchase__supplier', 'item')
        .order_by('-updated_at')[:5]
    )
    if not lines:
        return _text_card(
            user, task, '隔离待检品', '当前没有待判定的隔离到货。', '/inventory?section=receipts&project=all'
        )
    text = '\n'.join(
        f'• {l.purchase.original_po or l.purchase.code} {l.item.name} × {l.pending_quantity.normalize():f} {l.item.unit}'
        for l in lines
    )
    return _card(
        user,
        task,
        f'隔离待检品 · {len(lines)} 项',
        text + '\n点“我的待办”可直接判定合格入库或退回供应商。',
        [button('去待办判定', 'refresh', 1), button('返回首页', 'home')],
        '/inventory?section=receipts&project=all',
    )


def _pending_accept_summary(user, task):
    if not has_role(user, MANAGERS):
        return quick(user, task)
    rows = list(
        Delivery.objects.filter(accepted_date=None, project__status='delivering', project__manager=user)
        .select_related('project')
        .order_by('shipped_date')[:5]
    )
    if not rows:
        return _text_card(user, task, '待验收项目', '当前名下没有待客户验收的交付批次。', '/projects?section=projects')
    text = '\n'.join(f'• {d.project.code} {d.project.name}（{d.code}，发于 {d.shipped_date}）' for d in rows)
    return _text_card(
        user,
        task,
        f'待验收批次 · {len(rows)} 批',
        text + '\n回复“项目名 验收通过”即可在企微直接登记终验收。',
        '/projects?section=projects',
    )


def questions(user, task):
    buttons = []
    if ai.status()['ready']:
        allowed = ask_data._available(user)
        buttons = [button(label, 'query_' + key, 1) for key, (label, _) in QUESTIONS.items() if key in allowed]
    if not buttons:
        layout = [button('我的待办', 'refresh'), button('返回首页', 'home')]
    elif len(buttons) == 1:
        layout = [*buttons, button('返回首页', 'home')]
    elif len(buttons) == 2:
        layout = [*buttons, button('我的待办', 'refresh'), button('返回首页', 'home')]
    elif len(buttons) == 3:
        layout = [*buttons, button('返回首页', 'home')]
    else:
        layout = buttons[:4]
    text = (
        '按本人权限查询。可直接问“综合分析项目进度、到货和库存”，再追问“哪些最急”。回复“首页”返回。'
        if buttons
        else '当前没有可用的 AI 快捷查询。'
    )
    return _card(user, task, 'AI 查数据', text, layout)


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
    buttons.extend(_pages('tasks_', page, last))
    if len(buttons) in {0, 2}:
        buttons.append(button('我的待办', 'refresh'))
    if len(buttons) < 4:
        buttons.append(button('返回首页', 'home'))
    return _card(
        user,
        task,
        f'我的任务 · {count} 项 · {page + 1}/{last + 1}',
        '\n'.join(lines) or '没有待执行任务。',
        buttons,
        source={'desc': '任务与工时', 'desc_color': 3 if count else 0},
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
            facts + '\n其他时长可直接发语音或文字，发“我的任务”返回。',
            buttons,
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
    last = max(0, (len(lines) - 1) // HELP_PAGE)
    page = min(page, last)
    detail_text = '\n'.join('• ' + line for line in lines[page * HELP_PAGE : (page + 1) * HELP_PAGE])
    pages = _pages('help_', page, last)
    buttons = [button('我的待办', 'refresh', 1), button('我的角色', 'role')]
    if len(pages) == 2:
        buttons.extend(pages)
    elif len(pages) == 1:
        buttons.extend([button('常用操作', 'home'), *pages])
    else:
        buttons.extend([button('常用操作', 'home'), button('我的任务', 'tasks_0')])
    return _card(
        user,
        task,
        f'ERP 助手 · 岗位帮助 {page + 1}/{last + 1}',
        detail_text,
        buttons,
        source={'desc': '使用帮助', 'desc_color': 3},
    )


def inbox(user, task='', page=0, *, refresh=False, notice=''):
    items.tidy(user)
    if refresh:
        watch.run_for(user)
    rows = items.open_for(user).exclude(kind__in=items.INFO).order_by('-updated_at', '-pk')
    count = rows.count()
    last = max(0, (count - 1) // PAGE)
    page = min(page, last)
    lines, buttons = [], []
    for i, row in enumerate(rows[page * PAGE : (page + 1) * PAGE], 1):
        flag = '⚠️ ' if items.has_alert(row.title, row.detail) else ''
        lines.append(f'{i}. {flag}{row.title[:38]}' + ('…' if len(row.title) > 38 else ''))
        buttons.append(button(f'查看第{i}项', f'view_{row.pk}_{row.round}_0_{page}', 1))
    buttons.extend(_pages('page_', page, last))
    if len(buttons) < 4:
        buttons.append(button('刷新待办', 'refresh'))
    if len(buttons) == 1 or len(buttons) == 3:
        buttons.append(button('岗位帮助', 'help_0'))
    elif len(buttons) == 2 and count:
        buttons.extend([button('常用操作', 'home'), button('岗位帮助', 'help_0')])
    heading = f'我的待办 · {count} 件 · {page + 1}/{last + 1}'
    detail_text = '\n'.join(lines) or '现在没有等你处理的事。'
    return _card(
        user,
        task,
        heading,
        (notice[:50] + '\n' if notice else '') + detail_text,
        buttons,
        source={'desc': f'待处理 · {count} 件' if count else '待办已清空', 'desc_color': 2 if count else 0},
    )


def _detail_pages(text):
    # 先按完整单据分段，超长单据再按字段换页。避免在 PO 号、日期或金额中间翻页。
    body = items.card_text(text).strip()
    pages = []
    while len(body) > items.SHORT:
        window = body[: items.SHORT + 1]
        boundary = window.rfind('\n\n')
        if boundary <= 0:
            boundary = window.rfind('\n')
        if boundary <= 0:
            boundary = max(window.rfind(' '), window.rfind('　'), body.rfind('，', 0, items.SHORT) + 1)
        if boundary <= 0:
            boundary = items.SHORT
        pages.append(body[:boundary].rstrip())
        body = body[boundary:].lstrip()
    return [*pages, body] if body or not pages else pages


def detail(user, task, pk, version, page, source):
    row = (
        ChatItem.objects.filter(user=user, status=items.OPEN, pk=pk, round=version).exclude(kind__in=items.INFO).first()
    )
    if not row or not items.current(row):
        return inbox(user, task, source, notice='这项待办已更新或不再由你处理。')
    body = row.title[50:] + ('\n' if len(row.title) > 50 else '') + row.detail
    pages = _detail_pages(body)
    last = len(pages) - 1
    page = max(0, min(page, last))
    buttons = []
    if page == last:
        buttons = [button(text[:10], f'act_{pk}_{version}_{name}', style) for name, text, style in row.buttons[:6]]
    if len(buttons) < 6:
        buttons.append(button('返回待办', f'page_{source}'))
    if page < last and len(buttons) < 6:
        buttons.append(button('继续查看', f'view_{pk}_{version}_{page + 1}_{source}', 1))
    if page and len(buttons) < 6:
        buttons.append(button('上一页', f'view_{pk}_{version}_{page - 1}_{source}'))
    if len(buttons) == 3:
        buttons.append(button('返回首页', 'home'))
    title = row.title[:50] + (f' {page + 1}/{last + 1}' if last else '')
    fields = items.extract_fields(pages[page])[1] if not last else None
    return _card(
        user,
        task,
        title,
        pages[page] or '请核对后操作。',
        buttons,
        row.link,
        source=items.card_source(row.kind, row.title, row.detail),
        fields=fields,
    )


def _risks(user, task, kind, page):
    payment = kind == 'payment'
    if not has_role(user, FINANCE if payment else MANAGERS):
        return home(user, task, hint=briefing.DENIED)
    rows = briefing.payment_rows(user) if payment else briefing.project_rows(user, timezone.localdate())
    title, link = ('付款风险', '/finance?section=bank') if payment else ('项目风险', '/projects')
    if not rows:
        detail = '未查到同额支出。合并付款和承兑仍需另核。' if payment else '当前可见项目未发现需提示的风险。'
        return _card(user, task, title, detail, [button('风险检查', 'risks'), button('返回首页', 'home')], link)
    last = len(rows) - 1
    page = min(page, last)
    if payment:
        entry, banks = rows[page]
        label = f'{entry.purchase.code} · {entry.purchase.supplier.name}'
        detail = '疑似已付，勿重复付款。' + briefing.payment_detail(entry, banks)
    else:
        pk, label, detail = rows[page]
        link = f'/projects/{pk}'
    buttons = _pages(f'{kind}_risks_', page, last)
    if len(buttons) == 1:
        buttons.append(button('刷新', f'{kind}_risks_{page}'))
    return _card(
        user,
        task,
        f'{title} · {page + 1}/{len(rows)}',
        label + '\n' + detail,
        [*buttons, button('风险检查', 'risks'), button('返回首页', 'home')],
        link,
    )


def navigate(user, task, key):
    if key == 'risks':
        choices = []
        if has_role(user, MANAGERS):
            choices.append(button('项目风险', 'project_risks', 1))
        if has_role(user, FINANCE):
            choices.append(button('付款风险', 'payment_risks', 1))
        if not choices:
            return home(user, task, hint=briefing.DENIED)
        if len(choices) == 1:
            choices.append(button('我的待办', 'refresh'))
        return _card(
            user,
            task,
            '风险检查',
            '按当前岗位查询。查看不会核销、付款或更改单据。',
            [*choices, button('岗位常用', 'quick'), button('返回首页', 'home')],
        )
    if match := re.fullmatch(r'(project|payment)_risks(?:_([0-9]{1,6}))?', key):
        return _risks(user, task, match[1], int(match[2] or 0))
    if key == 'home':
        return home(user, task)
    if key == 'quick':
        return quick(user, task)
    if key == 'progress':
        return _text_card(user, task, '我的审批进度', hr_self.my_progress_summary(user), '/workbench')
    if key == 'my_hr':
        return _text_card(user, task, '我的假期与工资条', hr_self.my_hr_summary(user), '/hr?section=my')
    if key == 'expedite':
        return _text_card(user, task, '供应商催货清单', ops.expedite_summary(user), '/purchases?section=expedite')
    if key == 'shortage':
        return _text_card(
            user, task, '待采购缺料', ops.request_shortage_buy(user, '缺料下单'), '/purchases?section=demand'
        )
    if key == 'quarantine_list':
        return _quarantine_summary(user, task)
    if key == 'pending_accept':
        return _pending_accept_summary(user, task)
    if key == 'auto_reconcile':
        return _text_card(
            user, task, '自动匹配流水/票据', reconcile.request(user, '自动匹配银行流水'), '/finance?section=bank'
        )
    if key == 'unmatched_bank':
        return _text_card(
            user, task, '未核销银行流水', finance_ops.unmatched_bank_summary(user), '/finance?section=bank'
        )
    if key == 'ar_unpaid':
        return _text_card(
            user, task, '客户应收与欠款', finance_ops.ar_summary(user), '/finance?section=customer-reconciliation'
        )
    if key == 'my_sales':
        return _text_card(user, task, '我的销售单', sales_ops.my_sales_summary(user), '/sales')
    if key == 'daily_report':
        return _text_card(
            user,
            task,
            '今日日报',
            str(
                reports.give(user, 'daily', timezone.localdate(), key=f'asked:daily:{timezone.localdate()}', again=True)
            ),
            '/reports',
        )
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
