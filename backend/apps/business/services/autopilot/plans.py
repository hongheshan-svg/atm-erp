"""项目计划：签约后按交期倒推生成里程碑；供应商交期推迟时算出受影响的任务，由人确认后一次改完。"""

from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import MANAGERS, project_allowed

from ...models import Project, PurchaseLine, Task
from ...task_milestones import AUTOMATIC, NODES
from .. import execution, milestones
from ..agents import notify
from ..common import ZERO
from .base import Rule, child_key, note, reason_of, recorded, sweep

# 每个节点应在“今天到交期”的几成时完成；现场节点按交期之后的天数。
SHARE = {
    'design_3d': 0.15, 'design_review': 0.18, 'design_long_lead': 0.2, 'design_standard_bom': 0.25,
    'design_electrical_bom': 0.25, 'design_documents': 0.3, 'purchase_long_lead': 0.55, 'purchase_electrical': 0.5,
    'purchase_other': 0.5, 'assembly_install': 0.68, 'assembly_wiring': 0.75, 'test_io': 0.8, 'test_manual': 0.86,
    'test_auto': 0.92, 'shipping_preacceptance': 0.95, 'shipping_rectification': 0.98, 'shipping_dispatch': 1,
}  # fmt: skip
AFTER = {'site_install': 7, 'site_test': 14, 'site_acceptance': 21}
SHORTEST = 14  # 离交期不到这些天，按比例排出来没有意义
SHIFTED = ('assembly', 'test', 'shipping')


def _weekday(day, *, later=False):
    while day.weekday() > 4:
        day += timedelta(days=1 if later else -1)
    return day


def schedule(today, due):
    """{节点: 计划完成日期}；发货定在交期当天，其余避开周末。"""
    span = (due - today).days
    result = {code: _weekday(today + timedelta(days=round(span * share))) for code, share in SHARE.items()}
    result['shipping_dispatch'] = due
    result |= {code: _weekday(due + timedelta(days=days), later=True) for code, days in AFTER.items()}
    return {code: max(day, today) for code, day in result.items()}


def _reference(project):
    """参照谁：同一客户最近的项目优先，其次同一项目经理的。"""
    known = (
        Project.objects.filter(is_stock_pool=False, tasks__milestone__gt='')
        .exclude(pk=project.pk)
        .distinct()
        .order_by('-pk')
    )
    return known.filter(customer=project.customer_id).first() or known.filter(manager=project.manager_id).first()


def _people(project):
    """返回 ({节点: 负责人}, 参照的项目, 不在本项目里的人)。"""
    other = _reference(project)
    found, absent = {}, set()
    if other:
        for task in other.tasks.exclude(milestone='').exclude(status='cancelled').select_related('assignee'):
            person = task.assignee
            if person.is_active and project_allowed(person, project):
                found[task.milestone] = person.pk
            elif person.is_active:
                absent.add(person.display_name or person.username)
    return found, other, sorted(absent)


def _plan(setting, project):
    """返回 (办成的说明, 没办的原因)。"""
    today = timezone.localdate()
    if not project_allowed(setting.actor, project, MANAGERS):
        return '', f'{setting.actor.display_name or setting.actor.username} 不负责这个项目'
    if project.due_date is None:
        return '', '合同没有填交期'
    if (project.due_date - today).days < SHORTEST:
        return '', f'离交期 {project.due_date} 不到 {SHORTEST} 天，请手工安排'
    if not project.manager.is_active:
        return '', '项目经理已停用'
    people, other, absent = _people(project)
    dates = schedule(today, project.due_date)
    phases = milestones.project_phases(project)
    lines = [
        {
            'kind': kind,
            'milestone': code,
            'assignee': people.get(code, project.manager_id),
            'due_date': dates[code].isoformat(),
        }
        for code, kind, *_ in NODES
        if kind in phases
    ]
    result = milestones.apply_template(
        setting.actor, child_key('plan', project.pk), {'project': project.pk, 'lines': lines}
    )
    detail = f'已生成 {result["count"]} 个里程碑，按 {project.due_date} 发货倒推日期。'
    detail += f'负责人参照 {other.code} {other.name}。' if other else '没有可参照的项目，负责人先填项目经理。'
    if absent:
        detail += f'{"、".join(absent)} 不是本项目成员，对应任务先由项目经理负责，加入成员后再改派。'
    return detail + '请项目经理核对日期和负责人。', ''


def plans(setting):
    signed = AuditLog.objects.filter(operation='sale.sign', created_at__gte=setting.since)
    ids = {pk for pk in signed.values_list('detail__project', flat=True) if pk}
    projects = Project.objects.filter(pk__in=ids, status='active', is_stock_pool=False).select_related('manager')
    keys = []
    for project in projects.order_by('pk'):
        key, done = f'plan:{project.pk}', recorded(setting.name, f'plan:{project.pk}')
        if (done and done.done) or project.tasks.exclude(milestone='').exists():
            continue
        keys.append(key)
        try:
            detail, why = _plan(setting, project)
        except Exception as exc:
            detail, why = '', reason_of(exc).rstrip('。')
        if detail:
            _tell(setting, key, project, f'项目计划已自动生成。{detail}')
        note(
            setting,
            key,
            f'{project.code} {project.name} 的计划',
            detail or f'没有自动生成：{why}。',
            done=bool(detail),
            link=f'/projects/{project.pk}?tab=tasks',
            data={'people': [project.manager_id]},
        )
    sweep(setting, keys)


def _tell(setting, key, project, body, others=()):
    """在项目评论里提醒；提醒不到不影响已经办成的事。"""
    ids = {project.manager_id, *others} - {setting.actor_id}
    people = get_user_model().objects.filter(pk__in=ids, is_active=True)
    message = notify.note(project, people, body)
    if message:
        try:
            with transaction.atomic():
                notify.tell(setting.actor, child_key('tell', key, body), {'notes': [message]})
        except Exception as exc:
            reason_of(exc)


def _late_lines(since):
    """启用以后改过交期、现在晚于需求日期的未到明细 {项目: [(明细, 需求日期)]}。"""
    changed = set()
    for detail in AuditLog.objects.filter(
        operation__in=['purchase.expedite', 'purchase.delivery_plan'], created_at__gte=since
    ).values_list('detail', flat=True):
        changed |= {row['id'] for row in detail.get('lines') or [] if isinstance(row, dict) and row.get('id')}
    lines = PurchaseLine.objects.filter(
        pk__in=changed,
        purchase__status__in=['approved', 'partial'],
        purchase__is_deleted=False,
        purchase__project__status__in=['active', 'delivering'],
        purchase__project__is_stock_pool=False,
    ).select_related('purchase__project__manager', 'purchase__supplier', 'item', 'bom_line')
    result = {}
    for line in lines.order_by('pk'):
        waiting = line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity
        project = line.purchase.project
        need = line.bom_line.required_date if line.bom_line_id else None
        if need is None:
            need = (
                project.tasks.filter(status='open', milestone='assembly_install')
                .values_list('due_date', flat=True)
                .first()
            )
        if waiting > ZERO and line.due_date and need and line.due_date > need:
            result.setdefault(project, []).append((line, need))
    return result


def proposal(project, late, covered=0):
    """[{task, title, before, after}]：需求日期以后的装配、调试、发货任务，顺延最晚那条明细拖的天数。

    covered 是以前已经顺延过的天数，再次推迟时只补差额。
    """
    late_days = max((line.due_date - need).days for line, need in late)
    days = late_days - covered
    need = min(need for _, need in late)
    tasks = project.tasks.filter(status='open', kind__in=SHIFTED, due_date__gte=need).order_by('due_date', 'pk')
    if days <= 0:
        return late_days, []
    return late_days, [
        {
            'task': task.pk,
            'title': task.title,
            'before': task.due_date.isoformat(),
            'after': _weekday(task.due_date + timedelta(days=days), later=True).isoformat(),
        }
        for task in tasks
    ]


def _moved(rows):
    """建议里的任务有没有被人改过日期或办完。"""
    dates = dict(Task.objects.filter(pk__in=[row['id'] for row in rows], status='open').values_list('pk', 'due_date'))
    return any(row['id'] not in dates or dates[row['id']] != date.fromisoformat(row['before']) for row in rows)


def _replan(setting, project, late):
    key, link = f'replan:{project.pk}', f'/projects/{project.pk}?tab=tasks'
    facts = sorted([line.pk, line.due_date.isoformat()] for line, _ in late)
    before = recorded(setting.name, key)
    if before and before.data.get('facts') == facts:
        if not before.done and _moved(before.data['proposal']):
            note(
                setting,
                key,
                before.title,
                f'{before.detail}任务日期已由人调整。',
                done=True,
                link=link,
                data=before.data,
            )
        return key
    covered = 0
    if before:
        covered = before.data['days'] if before.done else before.data['covered']
    days, tasks = proposal(project, late, covered)
    if covered and days <= covered:
        return key  # 已经顺延过的天数够用
    items = '、'.join(f'{line.item.name}（{line.purchase.supplier.name}，{line.due_date}）' for line, _ in late[:5])
    detail = f'{items}{f" 等 {len(late)} 项" if len(late) > 5 else ""}晚于需求日期，最多晚 {days} 天。'
    if tasks:
        detail += f'以前已顺延 {covered} 天，这次只补差额。' if covered else ''
        detail += f'{len(tasks)} 项任务可能要顺延，已拟好新日期，核对后点“按建议改期”。'
        last = max(row['after'] for row in tasks)
        if project.due_date and last > project.due_date.isoformat():
            detail += f'顺延后最晚到 {last}，超过合同交期 {project.due_date}，请决定是否通知客户。'
    else:
        detail += '没有排了日期的装配、调试或发货任务，请核对计划。'
    people = get_user_model().objects.filter(
        pk__in=Task.objects.filter(pk__in=[row['task'] for row in tasks]).values('assignee')
    )
    _tell(setting, key, project, detail, [person.pk for person in people])
    note(
        setting,
        key,
        f'{project.code} {project.name} 来料推迟',
        detail,
        done=False,
        link=link,
        data={
            'facts': facts,
            'days': days,
            'covered': covered,
            'people': [project.manager_id],
            'project': project.pk,
            'proposal': [
                {'id': r['task'], 'label': r['title'], 'before': r['before'], 'after': r['after']} for r in tasks
            ],
        },
    )
    return key


def delays(setting):
    keys = []
    for project, late in _late_lines(setting.since).items():
        # 已按建议改过期、交期又没再变的不重复提。
        try:
            keys.append(_replan(setting, project, late))
        except Exception as exc:
            reason_of(exc)
    sweep(setting, keys)


def apply(user, record, key):
    """按建议改期：逐项用本人的权限改，任何一项变过就整次不改。"""
    rows = record.data.get('proposal') or []
    for row in rows:
        task = Task.objects.filter(pk=row['id'], status='open').first()
        if task is None or task.due_date != date.fromisoformat(row['before']):
            raise Conflict(f'任务“{row["label"]}”已经改过，请到项目里手工调整。')
        if row['before'] == row['after']:
            continue
        execution.reschedule_task(
            user, child_key(key, row['id']), row['id'], {'due_date': row['after'], 'reason': '来料推迟，按建议顺延'}
        )
    if not rows:
        raise ValidationError('没有要改期的任务。')
    return f'已把 {len(rows)} 项任务顺延。'


PLAN = Rule(
    name='plan',
    label='签约后自动排计划',
    brief='新签约的项目，按合同交期自动排好里程碑和日期',
    about='新签约、还没有里程碑的项目，按合同交期当天发货倒推，生成全部里程碑和计划日期；负责人参照同一客户最近的项目，没有就参照同一项目经理的，都没有先填项目经理。生成后通知项目经理核对。没填交期或离交期不到 14 天的留给人。',
    actor_label='以谁的名义生成',
    roles=frozenset(MANAGERS),
    run=plans,
)
DELAY = Rule(
    name='delay',
    label='来料推迟自动预警',
    brief='到货晚了，通知受影响的人，并拟好顺延日期等项目经理确认',
    about='供应商交期改到需求日期以后，算出受影响的装配、调试、发货任务，在项目评论里通知负责人，并拟好顺延后的日期。项目经理在工作台核对后点一下全部改好；合同交期和通知客户由人决定。',
    actor_label='以谁的名义通知',
    roles=frozenset(MANAGERS),
    run=delays,
    apply=apply,
    apply_label='按建议改期',
)
assert set(SHARE) | set(AFTER) == {code for code, *_ in NODES} and AUTOMATIC <= set(SHARE) | set(AFTER)
