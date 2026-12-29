"""企微与网页助手 10 秒快捷报工与多项目分段批量报工（0 Token 规则直达）。

- 发送「报工 / 今日报工 / 快捷报工 / 一键报工」：立即拉出本人名下在办任务，支持单任务一键记满或按在办任务平摊当日剩余工时；
- 发送「报工 A2610 装配 4h，A2618 调试 4h」等多段明确工时句：0 Token 程序硬校验解析，出一张合并确认卡原子提交；
- 主管/负责人本人可确认的任务直记正式 TimeEntry，普通成员走 TimeDraft 待主管确认，并温和提示 0 时薪档案缺口。
"""

import re
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import OPERATION_ROLES, has_role, project_allowed, projects_for

from ...models import Project, Task, TimeDraft, TimeEntry
from ...task_milestones import AUTOMATIC
from .. import execution, field_notes, time_drafts
from ..autopilot.base import child_key
from ..common import ZERO, rounded
from ..paper_reading import _key
from ..task_supervision import can_confirm_task
from .actions import SKIPPED, my_tasks
from .items import CONFIRM, offer, register

QUICK_WORDS = {'报工', '今日报工', '快捷报工', '一键报工'}
QUESTION_RE = re.compile(r'[?？]|多少|怎么|如何|查询|查一下|统计|哪些|有没有|为什么')
AMEND_RE = re.compile(r'撤销|冲销|改成|改为|修改|更正|不对|错了')
SEG_SPLIT_RE = re.compile(r'[，,；;、\n]+')
HOURS_TOKEN_RE = re.compile(r'(?P<hours>\d+(?:\.\d{1,2})?)\s*(?:个?小时|hrs?|h)\b', re.IGNORECASE)
KIND_WORDS = {
    '设计': 'design',
    '机械': 'design',
    '电气': 'design',
    '画图': 'design',
    '出图': 'design',
    '装配': 'assembly',
    '组装': 'assembly',
    '接线': 'assembly',
    '安装': 'install',
    '调试': 'test',
    '联调': 'test',
    '测试': 'test',
    '售后': 'service',
    '维修': 'service',
    '采购': 'purchase',
    '发货': 'shipping',
}


def _fmt_hours(value):
    dec = Decimal(str(value)).normalize()
    return '0' if dec == 0 else format(dec, 'f')


def _today_logged(user, work_date):
    confirmed = TimeEntry.objects.filter(user=user, date=work_date).aggregate(total=Sum('hours'))['total'] or ZERO
    pending = (
        TimeDraft.objects.filter(user=user, date=work_date, status='pending').aggregate(total=Sum('hours'))['total']
        or ZERO
    )
    return rounded(confirmed), rounded(pending)


def _zero_rate_hint(user):
    if getattr(user, 'hourly_cost', ZERO) <= ZERO:
        return '\n提示：你的员工档案核算时薪当前为 0 元/小时，项目人工成本暂按 0 计入（可提醒人事补齐）。'
    return ''


def _save_task_hours(user, key, task, day_str, hours_str, reason):
    if can_confirm_task(user, task) and project_allowed(user, task.project):
        execution.log_time(
            user,
            key,
            task.pk,
            {'date': day_str, 'hours': hours_str, 'reason': reason or '快捷报工'},
        )
        return 'confirmed'
    time_drafts.submit_draft(
        user,
        key,
        {'task': task.pk, 'date': day_str, 'hours': hours_str, 'reason': reason or '快捷报工'},
    )
    return 'draft'


def _quick_card(user):
    if not has_role(user, OPERATION_ROLES):
        return '当前岗位无需填报项目任务工时。'
    today = timezone.localdate()
    tasks = [t for t in my_tasks(user)[:6] if t.milestone not in AUTOMATIC]
    if not tasks:
        return '你名下当前没有在办项目执行任务；也可直接说“今天 A项目 装配 4小时，B项目 调试 4小时”。'
    confirmed, pending = _today_logged(user, today)
    already = confirmed + pending
    remaining = max(ZERO, Decimal('8.00') - already)
    default_hours = remaining if remaining >= Decimal('0.50') else Decimal('4.00')
    if already + default_hours > Decimal('24.00'):
        return f'你今天已登记/待确认 {already} 小时，无法继续快捷填报。'

    lines = [f'日期：{today.isoformat()}（今日已填 {_fmt_hours(already)}h，本次快捷填报 {_fmt_hours(default_hours)}h）']
    buttons = []
    shown = tasks[:3]
    for idx, task in enumerate(shown, 1):
        lines.append(f'{idx}. {task.project.code} {task.project.name} · {task.title}')
        buttons.append([f't:{task.pk}', f'{task.project.code[:6]}记{_fmt_hours(default_hours)}h', 1 if idx == 1 else 2])
    if len(shown) >= 2 and default_hours >= Decimal('1.00'):
        buttons.append(['split', f'前{len(shown)}项平摊', 2])
    buttons.append(['no', '取消', 2])
    if _zero_rate_hint(user):
        lines.append('注意：档案时薪未配置（0 元/小时）')

    payload = {
        'date': today.isoformat(),
        'hours': f'{default_hours:.2f}',
        'tasks': [t.pk for t in shown],
    }
    key = f'quick_hours:{user.pk}:{today.isoformat()}:{",".join(str(t.pk) for t in shown)}:{default_hours:.2f}'
    offer(
        user,
        'quick_hours',
        key,
        f'今日快捷报工（{_fmt_hours(default_hours)} 小时）',
        '\n'.join(lines),
        buttons=buttons[:6],
        payload=payload,
        link='/workbench',
        again=True,
    )
    return '请点下面卡片一键报工，也可以直接发送“A项目 4h，B项目 4h”按多项目拆分。'


def _candidate_tasks_for_user(user):
    projects = list(
        projects_for(
            user,
            Project.objects.filter(is_stock_pool=False, status__in=['active', 'delivering', 'warranty']),
            OPERATION_ROLES,
        )
        .filter(Q(manager=user) | Q(members=user))
        .distinct()
    )
    if not projects:
        return []
    return [
        t
        for t in Task.objects.filter(project__in=projects, status__in=['open', 'done'])
        .select_related('project')
        .order_by('status', 'due_date', 'pk')
        if t.milestone not in AUTOMATIC
    ]


def _match_segment_task(seg_text, mine_list, all_list):
    cleaned = HOURS_TOKEN_RE.sub(' ', seg_text)
    prefix_re = (
        r'^(报工|记工时|填工时|今天|今日|昨天|前天|上午|下午|晚上'
        r'|\d{4}-\d{2}-\d{2}|\d{1,2}月\d{1,2}[日号]?)\s*'
    )
    cleaned = re.sub(prefix_re, '', cleaned).strip()
    key_full = _key(cleaned)
    if not key_full:
        return None, ''

    wanted_kind = next((kind for word, kind in KIND_WORDS.items() if word in cleaned), '')

    def pick_from(pool):
        proj_hits = [
            t
            for t in pool
            if (_key(t.project.code) and _key(t.project.code) in key_full)
            or (len(_key(t.project.name)) >= 2 and _key(t.project.name) in key_full)
        ]
        if not proj_hits:
            tokens = [tok for tok in re.split(r'\s+', cleaned) if len(_key(tok)) >= 2]
            for tok in tokens:
                tk = _key(tok)
                hits = [t for t in pool if tk in _key(t.project.code) or tk in _key(t.project.name)]
                if hits:
                    proj_hits = hits
                    break
        if not proj_hits:
            return None
        by_project = {t.project_id for t in proj_hits}
        if len(by_project) > 1:
            exact_code = [t for t in proj_hits if _key(t.project.code) and _key(t.project.code) in key_full]
            if len({t.project_id for t in exact_code}) == 1:
                proj_hits = exact_code
            else:
                return None

        title_hits = [
            t
            for t in proj_hits
            if len(_key(t.title)) >= 2
            and (_key(t.title) in key_full or any(w in t.title for w in KIND_WORDS if w in cleaned))
        ]
        if len(title_hits) == 1:
            return title_hits[0]
        if wanted_kind:
            kind_hits = [t for t in proj_hits if t.kind == wanted_kind]
            if len(kind_hits) == 1:
                return kind_hits[0]
            if kind_hits:
                proj_hits = kind_hits
        open_hits = [t for t in proj_hits if t.status == 'open']
        if len(open_hits) == 1:
            return open_hits[0]
        if len(proj_hits) == 1:
            return proj_hits[0]
        return open_hits[0] if open_hits else proj_hits[0]

    chosen = pick_from(mine_list) or pick_from(all_list)
    return chosen, cleaned[:120]


def _try_multi_segment(user, words):
    if not has_role(user, OPERATION_ROLES):
        return None
    if QUESTION_RE.search(words) or AMEND_RE.search(words):
        return None
    has_prefix = bool(re.match(r'^\s*(报工|记工时|填工时)\b', words))
    raw_parts = [p.strip() for p in SEG_SPLIT_RE.split(words) if p.strip()]
    hour_parts = [p for p in raw_parts if HOURS_TOKEN_RE.search(p)]
    if len(hour_parts) < 2 and not (has_prefix and len(hour_parts) == 1):
        return None
    if len(hour_parts) != len(raw_parts) or len(hour_parts) > 6:
        return None

    today = timezone.localdate()
    work_date = field_notes.relative_day(words[:20], today, future=False) or today
    if work_date > today:
        return '报工日期不能晚于今天。'

    mine_list = [t for t in my_tasks(user) if t.milestone not in AUTOMATIC]
    all_list = _candidate_tasks_for_user(user)
    if not mine_list and not all_list:
        return None

    parsed_rows = []
    total_hours = ZERO
    for seg in hour_parts:
        matches = list(HOURS_TOKEN_RE.finditer(seg))
        if len(matches) != 1:
            return None
        try:
            hrs = rounded(Decimal(matches[0].group('hours')))
        except InvalidOperation:
            return None
        if hrs <= ZERO or hrs > Decimal('24'):
            return '单段报工时长须在 0.01 至 24 小时之间。'
        task, cleaned_reason = _match_segment_task(seg, mine_list, all_list)
        if task is None:
            return None
        total_hours += hrs
        parsed_rows.append(
            {
                'task': task.pk,
                'project_code': task.project.code,
                'project_name': task.project.name,
                'task_title': task.title,
                'hours': f'{hrs:.2f}',
                'reason': cleaned_reason or '分段快捷报工',
            }
        )

    confirmed, pending = _today_logged(user, work_date)
    if confirmed + pending + total_hours > Decimal('24'):
        return (
            f'{work_date.isoformat()} 已有工时 {_fmt_hours(confirmed + pending)} 小时，'
            f'加上本次 {_fmt_hours(total_hours)} 小时超过每日 24 小时上限。'
        )

    lines = [f'日期：{work_date.isoformat()}（共 {len(parsed_rows)} 项，合计 {_fmt_hours(total_hours)} 小时）']
    for idx, row in enumerate(parsed_rows, 1):
        lines.append(
            f'{idx}. {row["project_code"]} {row["project_name"]} · {row["task_title"]}：{_fmt_hours(row["hours"])}h'
        )
    if _zero_rate_hint(user):
        lines.append('注意：档案时薪未配置（0 元/小时）')

    sig = ','.join(f'{r["task"]}:{r["hours"]}' for r in parsed_rows)
    offer(
        user,
        'hours_batch',
        f'hours_batch:{user.pk}:{work_date.isoformat()}:{sig}',
        f'批量报工确认（共 {_fmt_hours(total_hours)} 小时）',
        '\n'.join(lines),
        buttons=CONFIRM,
        payload={'date': work_date.isoformat(), 'items': parsed_rows},
        link='/workbench',
        again=True,
    )
    return '请核对下面的分段工时卡片，点“确认”一次提交。'


def try_handle(user, short, words):
    """在进入 AI 意图分类前尝试 0 Token 快捷报工或分段报工；未命中返回 None 交回原流程。"""
    if short in QUICK_WORDS:
        return _quick_card(user)
    return _try_multi_segment(user, words)


def _quick_waiting(user, item):
    return has_role(user, OPERATION_ROLES) and bool(item.payload.get('tasks'))


@register('quick_hours', waiting=_quick_waiting)
def _run_quick_hours(user, item, button, words, key):
    if button == 'no':
        return SKIPPED
    day_str = item.payload['date']
    total = Decimal(str(item.payload['hours']))
    if button.startswith('t:'):
        task = get_object_or_404(Task.objects.select_related('project'), pk=int(button[2:]))
        mode = _save_task_hours(user, key, task, day_str, f'{total:.2f}', '快捷报工')
        suffix = '已直接入账。' if mode == 'confirmed' else '等主管确认。'
        return (
            f'已填报 {day_str} {task.project.code}「{task.title}」{_fmt_hours(total)} 小时，'
            f'{suffix}{_zero_rate_hint(user)}'
        )
    if button == 'split':
        task_ids = [int(pk) for pk in item.payload['tasks']]
        tasks = [get_object_or_404(Task.objects.select_related('project'), pk=pk) for pk in task_ids]
        count = len(tasks)
        cents = int((total * 100).to_integral_value())
        shares = [Decimal(cents // count + (1 if idx < cents % count else 0)) / 100 for idx in range(count)]
        modes = []
        with transaction.atomic():
            for idx, (task, share) in enumerate(zip(tasks, shares, strict=True)):
                if share <= ZERO:
                    continue
                modes.append(_save_task_hours(user, child_key(key, idx), task, day_str, f'{share:.2f}', '快捷平摊报工'))
        draft_cnt = sum(1 for m in modes if m == 'draft')
        note = f'（其中 {draft_cnt} 条待主管确认）' if draft_cnt else '（已全部入账）'
        return f'已平摊填报 {day_str} 共 {len(modes)} 项、合计 {_fmt_hours(total)} 小时{note}。{_zero_rate_hint(user)}'
    raise ValidationError('未知的报工按钮操作。')


@register('hours_batch', waiting=lambda user, item: has_role(user, OPERATION_ROLES))
def _run_hours_batch(user, item, button, words, key):
    if button == 'no':
        return SKIPPED
    day_str = item.payload['date']
    rows = item.payload.get('items') or []
    if not rows:
        raise Conflict('报工明细为空，请重新发送。')
    modes = []
    total = ZERO
    with transaction.atomic():
        for idx, row in enumerate(rows):
            task = get_object_or_404(Task.objects.select_related('project'), pk=int(row['task']))
            hrs = Decimal(str(row['hours']))
            total += hrs
            modes.append(
                _save_task_hours(
                    user,
                    child_key(key, idx),
                    task,
                    day_str,
                    f'{hrs:.2f}',
                    str(row.get('reason') or '分段快捷报工')[:200],
                )
            )
    draft_cnt = sum(1 for m in modes if m == 'draft')
    note = f'（{draft_cnt} 条待主管确认）' if draft_cnt else '（已直接入账）'
    return f'已批量填报 {day_str} 共 {len(modes)} 项、合计 {_fmt_hours(total)} 小时{note}。{_zero_rate_hint(user)}'
