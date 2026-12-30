"""每种卡片点了以后怎么办。都是调用页面在用的服务，以点的人本人身份执行。"""

from datetime import date

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import (
    BUSINESS_PURCHASE_APPROVERS,
    OPERATION_ROLES,
    PURCHASERS,
    has_role,
    project_allowed,
    projects_for,
    task_management_roles,
)

from ...models import (
    AutoRecord,
    ChatMessage,
    ExpenseClaim,
    HRRequest,
    Project,
    PurchaseOrder,
    Task,
    TimeDraft,
)
from .. import delivery_ledger, execution, expenses, hr, supply, time_drafts
from ..autopilot.base import child_key
from ..field_notes import relative_day
from ..task_supervision import can_confirm_task, supervisor_id
from .items import offer, register

SKIPPED = '好的，没有办理。'
WHY = '请回复一句原因。'


def name_of(person):
    return person.display_name or person.username


def reachable():
    """看得到卡片的在职人员：和企业微信机器人说过话的，或用过网页助手的。"""
    said = ChatMessage.objects.order_by()
    on_web = said.filter(msgid__startswith=ChatMessage.WEB).values('user')
    on_wecom = said.exclude(msgid__startswith=ChatMessage.WEB).values('user')
    return get_user_model().objects.filter(
        Q(pk__in=on_web) | (Q(pk__in=on_wecom) & ~Q(wecom_userid='')), is_active=True
    )


def unreachable(person):
    """对方收不到卡片时补一句，免得以为已经通知到了。"""
    if reachable().filter(pk=person.pk).exists():
        return ''
    return f'{name_of(person)}还没有启用聊天助手，收不到卡片，请当面说一声，由对方到系统里办。'


def stamp(row):
    return row.updated_at.isoformat()


def unchanged(row, item):
    """卡片上写的内容和现在一致才能点；改过的单据要重新看。"""
    if stamp(row) != item.payload['at']:
        raise Conflict('单据在发出卡片以后改过，请看新发的卡片，或到系统里核对。')
    return row


# ---- 说话登记的：任务、整改项、工时、请假 ----


@register('task')
def _task(user, item, button, words, key):
    if button == 'no':
        return SKIPPED
    execution.create_task(user, key, item.payload)
    return f'已安排任务：{item.payload["title"]}'


@register('punch')
def _punch(user, item, button, words, key):
    if button == 'no':
        return SKIPPED
    data = {name: value for name, value in item.payload.items() if name != 'delivery'}
    delivery_ledger.add_punch(user, key, item.payload['delivery'], data)
    return f'已登记整改项：{item.payload["title"]}'


def _time_visible(user, item):
    task = Task.objects.select_related('project').filter(pk=item.payload.get('task')).first()
    return bool(task and project_allowed(user, task.project))


@register('time', visible=_time_visible)
def _time(user, item, button, words, key):
    if button == 'no':
        return SKIPPED
    time_drafts.submit_draft(user, key, item.payload)
    return f'已填报 {item.payload["date"]} 工时 {item.payload["hours"]} 小时，等主管确认。'


@register('leave')
def _leave(user, item, button, words, key):
    if button == 'no':
        return SKIPPED
    data = {**item.payload, 'submit': True}
    if button.startswith('to:'):
        data['approver'] = int(button[3:])
    hr.create_request(user, key, data)
    boss = get_user_model().objects.get(pk=data['approver'])
    return f'已提交，等 {name_of(boss)} 审批。{unreachable(boss)}'


# ---- 完工和改期：执行人说，专业主管或项目经理确认 ----


def report_done(user, task, day, key):
    """能确认的本人直接办；不能的转给确认人。返回告诉本人的话。"""
    if can_confirm_task(user, task):
        execution.complete_task(user, key, task.pk, {'completed_date': day.isoformat()})
        return f'已完成：{task.title}（{day}）。'
    boss = get_user_model().objects.filter(pk=supervisor_id(task), is_active=True).first()
    if boss is None or not can_confirm_task(boss, task):
        boss = task.project.manager
    offer(
        boss,
        'done',
        f'done:{task.pk}:{day}',
        f'{name_of(user)}说做完了：{task.title}',
        f'项目：{task.project.code} {task.project.name}\n完成日期：{day}\n计划日期：{task.due_date or "未定"}',
        buttons=[['ok', '确认完成', 1], ['no', '还没完成', 2]],
        payload={'task': task.pk, 'day': day.isoformat(), 'from': user.pk},
        link=f'/projects/{task.project_id}?tab=tasks',
        again=True,
    )
    return f'已转给{name_of(boss)}确认：{task.title}。{unreachable(boss)}'


def _open_task(user, item):
    if item.kind == 'mytask':
        return my_tasks(user).filter(pk=item.payload['task']).exists()
    task = Task.objects.select_related('project').filter(pk=item.payload['task'], status='open').first()
    if not task or not can_confirm_task(user, task):
        return False
    if item.kind == 'postpone':
        return task.project.manager_id == user.pk
    return user.pk in (supervisor_id(task), task.project.manager_id)


def _tell(item, title, detail):
    """把结果告诉当初说话的人。"""
    person = get_user_model().objects.filter(pk=item.payload.get('from'), is_active=True).first()
    if person:
        offer(person, 'news', f'news:{item.pk}:{item.round}', title, detail, buttons=[['ok', '知道了', 1]])


@register('news')
def _news(user, item, button, words, key):
    return '好的。'


@register('done', waiting=_open_task, asks={'no': '请回复一句还差什么，我转告对方。'})
def _done(user, item, button, words, key):
    task = get_object_or_404(Task, pk=item.payload['task'])
    if button == 'no':
        _tell(item, f'还没算完成：{task.title}', words)
        return '已转告。'
    execution.complete_task(user, key, task.pk, {'completed_date': item.payload['day']})
    return f'已确认完成：{task.title}。'


@register(
    'mytask', waiting=_open_task, asks={'later': '预计哪天能完成？回复日期，可以带上原因，例如“下周三，等气缸到货”。'}
)
def _mytask(user, item, button, words, key):
    task = get_object_or_404(Task.objects.select_related('project__manager'), pk=item.payload['task'])
    if button == 'ok':
        said = item.payload.get('day')
        return report_done(user, task, date.fromisoformat(said) if said else timezone.localdate(), key)
    day = relative_day(words, timezone.localdate(), future=True)
    if day is None or day <= timezone.localdate():
        raise ValidationError('没有认出日期，请再点一次“还没有”，回复例如“12月30日，等气缸到货”。')
    return ask_reschedule(user, task, day, words, key)


def ask_reschedule(user, task, day, words, key):
    if project_allowed(user, task.project, task_management_roles(task.kind)):
        execution.reschedule_task(user, key, task.pk, {'due_date': day.isoformat(), 'reason': words[:300]})
        return f'已把“{task.title}”改到 {day}。'
    boss = task.project.manager
    offer(
        boss,
        'postpone',
        f'postpone:{task.pk}:{day}',
        f'{name_of(user)}申请改期：{task.title}',
        f'项目：{task.project.code} {task.project.name}\n{task.due_date or "未定"} → {day}\n说明：{words}',
        buttons=[['ok', '同意改期', 1], ['no', '不同意', 2]],
        payload={'task': task.pk, 'day': day.isoformat(), 'reason': words[:300], 'from': user.pk},
        link=f'/projects/{task.project_id}?tab=tasks',
        again=True,
    )
    return f'已向{name_of(boss)}申请改到 {day}。{unreachable(boss)}'


@register('postpone', waiting=_open_task, asks={'no': WHY})
def _postpone(user, item, button, words, key):
    task = get_object_or_404(Task, pk=item.payload['task'])
    if button == 'no':
        _tell(item, f'没有同意改期：{task.title}', words)
        return '已转告。'
    execution.reschedule_task(
        user, key, task.pk, {'due_date': item.payload['day'], 'reason': item.payload['reason'] or '执行人申请改期'}
    )
    _tell(item, f'已同意改期：{task.title}', f'新的计划日期：{item.payload["day"]}')
    return f'已改到 {item.payload["day"]}。'


# ---- 填工时、确认工时 ----


@register(
    'fill',
    waiting=lambda user, item: item.payload['date'] == timezone.localdate().isoformat(),
)
def _fill(user, item, button, words, key):
    day = item.payload['date']
    if button == 'none':
        return '好的，今天不填。'
    if button == 'more':
        return '请说一句今天干了什么、各几个小时，例如“A 项目接线 5 小时，B 项目调试 3 小时”。'
    time_drafts.submit_draft(user, key, {'task': int(button[2:]), 'date': day, 'hours': item.payload['hours']})
    return f'已填报今天工时 {item.payload["hours"]} 小时，等主管确认。'


def _pending_hours(user, item):
    rows = (
        TimeDraft.objects.filter(pk__in=item.payload['ids'], status='pending')
        .exclude(user=user)
        .select_related('task__project')
    )
    return (
        bool(rows) and len(rows) == len(item.payload['ids']) and all(supervisor_id(row.task) == user.pk for row in rows)
    )


@register(
    'hours',
    waiting=_pending_hours,
    asks={'no': WHY},
)
def _hours(user, item, button, words, key):
    data = {'ids': item.payload['ids'], 'action': 'confirm' if button == 'ok' else 'reject'}
    if words:
        data['note'] = words[:300]
    result = time_drafts.confirm_batch(user, key, data)
    return f'{"已确认" if button == "ok" else "已退回"} {result["count"]} 条工时。'


def _pending_purchase(user, item):
    from apps.core.permissions import BUSINESS_FINANCE

    from .. import approval_flows, buy_kinds, workbench

    rows = buy_kinds.scope(user, PurchaseOrder.objects.filter(pk=item.payload['id'], updated_at=item.payload['at']))
    if item.kind == 'draft':
        return has_role(user, PURCHASERS) and rows.filter(status='draft', created_by=user).exists()
    allowed = (
        (BUSINESS_PURCHASE_APPROVERS | BUSINESS_FINANCE)
        if approval_flows.is_configured('purchase')
        else BUSINESS_PURCHASE_APPROVERS
    )
    if not has_role(user, allowed):
        return False
    approvals, mine = workbench.approvable_purchases(user, rows)
    return approvals.exclude(pk__in=mine).exists()


def _pending_claim(user, item):
    from .. import approval_flows

    custom = approval_flows.is_configured('expense_claim_project') or approval_flows.is_configured(
        'expense_claim_company'
    )
    allowed = (
        (expenses.CLAIM_APPROVERS | {'purchase_manager', 'production_manager'}) if custom else expenses.CLAIM_APPROVERS
    )
    if not has_role(user, allowed):
        return False
    rows = (
        ExpenseClaim.objects.select_related('project')
        .filter(pk=item.payload['id'], updated_at=item.payload['at'], status='submitted')
        .exclude(applicant=user)
    )
    row = expenses.visible_claims(user, rows).first()
    if not (row and expenses.can_approve_claim(user, row)):
        return False
    if approval_flows.active_instance(f'expenseclaim:{row.pk}') is not None:
        return True
    return not row.project_id or row.project.manager_id == user.pk


def _pending_hr(user, item):
    rows = HRRequest.objects.filter(pk=item.payload['id'], updated_at=item.payload['at'], approver=user)
    return hr.pending_approvals_for(user, rows).exists()


@register(
    'purchase',
    waiting=_pending_purchase,
    asks={'no': WHY},
)
def _purchase(user, item, button, words, key):
    row = unchanged(get_object_or_404(PurchaseOrder, pk=item.payload['id']), item)
    if button == 'no':
        supply.reject(user, key, row.pk, {'reason': words[:300]})
        return f'已退回采购单 {row.original_po}。'
    supply.approve(user, key, row.pk, {'reason': '企业微信批准'})
    row.refresh_from_db()
    return f'已批准采购单 {row.original_po}。' if row.status != 'submitted' else '你这一级已通过，等总经理或经理终审。'


@register('draft', waiting=_pending_purchase)
def _draft(user, item, button, words, key):
    if button == 'no':
        return '好的，草稿留着，要改请到系统里改。'
    row = unchanged(get_object_or_404(PurchaseOrder, pk=item.payload['id']), item)
    supply.submit(user, key, row.pk, {})
    return f'已提交采购单 {row.original_po}，等审批。'


@register(
    'hr',
    waiting=_pending_hr,
    asks={'no': WHY},
)
def _hr(user, item, button, words, key):
    row = unchanged(get_object_or_404(HRRequest, pk=item.payload['id']), item)
    hr.decide_request(user, key, row.pk, {'reason': words[:300]} if words else {}, approve=button == 'ok')
    return f'已{"批准" if button == "ok" else "驳回"}{name_of(row.applicant)}的{row.get_category_display()}申请。'


@register(
    'claimed',
    waiting=_pending_claim,
    asks={'no': WHY},
)
def _claimed(user, item, button, words, key):
    row = unchanged(get_object_or_404(ExpenseClaim, pk=item.payload['id']), item)
    if button == 'no':
        expenses.reject_claim(user, key, row.pk, {'reason': words[:300]})
        return f'已驳回报销单 {row.code}。'
    expenses.approve_claim(user, key, row.pk, {})
    return f'已通过报销单 {row.code}，付款由财务办理。'


def _open_record(user, item):
    from ..autopilot import runner

    rows = AutoRecord.objects.filter(pk=item.payload['record'], done=False, updated_at=item.payload['at'])
    return bool(runner._own(rows, user))


@register('auto', waiting=_open_record)
def _auto(user, item, button, words, key):
    from ..autopilot import runner

    if button == 'no':
        return '好的，先不改；可以到系统里手工处理。'
    unchanged(get_object_or_404(AutoRecord, pk=item.payload['record']), item)
    return runner.apply_record(user, key, item.payload['record'])['detail']


# ---- 照片和文件 ----


@register('claim', asks={'say': '请回复项目编号或名称。'})
def _claim(user, item, button, words, key):
    from .papers import attach, change_project

    if button == 'no':
        return SKIPPED
    if button == 'say':
        return change_project(user, item, words)
    project = {'project': int(button[2:])} if button.startswith('p:') else {}
    claim = expenses.create_claim(user, key, {**item.payload['claim'], **project, 'submit': True})
    note = attach(user, child_key(key, 'file'), item.payload['message'], claim['id'])
    return f'已提交报销单 {claim["code"]}，{claim["amount"]} 元，等审批。{note}'


def _read_paper(user, item, button):
    from .papers import handle

    return handle(user, item.payload['message'], item.payload.get('named') or button) if button != 'no' else ''


@register('paper', after=_read_paper, asks={'say': '请回复是什么文件，例如“供应商名单”“送货单”。'})
def _paper(user, item, button, words, key):
    if button == 'say':
        from .papers import named

        item.payload['named'] = named(user, item.payload['message'], words)
    return SKIPPED if button == 'no' else '收到，正在识别。'


def my_tasks(user):
    if not has_role(user, OPERATION_ROLES):
        return Task.objects.none()
    projects = projects_for(user, Project.objects.filter(status__in=['active', 'delivering', 'warranty']))
    return (
        Task.objects.filter(Q(assignee=user) | Q(co_assignees=user), status='open')
        .filter(project__in=projects)
        .exclude(kind='acceptance')
        .select_related('project__manager')
        .distinct()
        .order_by('due_date', 'pk')
    )
