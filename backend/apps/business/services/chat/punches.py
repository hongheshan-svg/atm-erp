"""整改闭环：登记后找负责人，改好了转给能关闭的人确认；全部关闭时提醒可以约验收。"""

from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404

from apps.core.api import Conflict
from apps.core.permissions import PRODUCTION_MANAGERS, project_allowed

from ...models import ChatItem, DeliveryPunchItem, Project
from .. import delivery_ledger
from ..field_notes import OPEN as PROJECT_OPEN
from ..paper_reading import _key
from .actions import _tell, name_of, unreachable
from .items import OPEN, offer, register

LATER = '请回复还差什么、预计哪天能改好，我转告项目经理。'


def _rows():
    return DeliveryPunchItem.objects.filter(
        status='open', delivery__is_deleted=False, delivery__project__status__in=PROJECT_OPEN
    ).select_related('delivery__project__manager', 'owner')


def _facts(row):
    project = row.delivery.project
    facts = [f'项目：{project.code} {project.name}', f'阶段：{row.get_stage_display()}']
    return '\n'.join([*facts, *([f'说明：{row.note}'] if row.note else [])])


def _link(row):
    return f'/projects/{row.delivery.project_id}?tab=deliveries'


def ready(user, now):
    """新派的整改当场告诉负责人，没改好的每周再问一次；还有卡片没点的不重复发。"""
    if now.weekday() > 4 or not 8 <= now.hour < 20:
        return
    year, week, _ = now.date().isocalendar()
    asking = set(
        ChatItem.objects.filter(kind__in=['fix', 'fixed'], status=OPEN).values_list('payload__punch', flat=True)
    )
    for row in _rows().filter(owner=user).order_by('pk')[:30]:
        if row.pk in asking or not project_allowed(user, row.delivery.project):
            continue
        offer(
            user,
            'fix',
            f'fix:{row.pk}:{year}-{week}',
            f'整改：{row.title}',
            _facts(row),
            buttons=[['ok', '改好了', 1], ['later', '还没有', 2]],
            payload={'punch': row.pk},
            link=_link(row),
        )


def said_done(user, wanted, text):
    """“护罩松动改好了”：在本人负责的整改里找；能关闭整改的人也可以替别人说。返回对得上的整改项。"""
    found = []
    for row in _rows().order_by('pk'):
        project, title = row.delivery.project, _key(row.title)
        if wanted and wanted not in _key(project.name) and wanted not in _key(project.code):
            continue
        if len(text) < 2 or not (text in title or title in text):
            continue
        if row.owner_id == user.pk or project_allowed(user, project, PRODUCTION_MANAGERS):
            found.append(row)
    return [row for row in found if row.owner_id == user.pk] or found


def confirm(user, row, again):
    offer(
        user,
        'fix',
        f'said-fix:{row.pk}',
        f'改好了：{row.title}？',
        _facts(row),
        buttons=[['ok', '改好了', 1], ['later', '还没有', 2]],
        payload={'punch': row.pk},
        link=_link(row),
        again=again,
    )
    return '请点卡片确认是不是这一项整改。'


def _still_open(user, item):
    row = _rows().filter(pk=item.payload['punch']).first()
    if not row:
        return False
    project = row.delivery.project
    if item.kind == 'fix':
        if item.key.startswith('said-fix:') and project_allowed(user, project, PRODUCTION_MANAGERS):
            return True
        return row.owner_id == user.pk and project_allowed(user, project)
    return project.manager_id == user.pk and project_allowed(user, project, PRODUCTION_MANAGERS)


def _close(user, key, row):
    # 关闭和重新打开是同一个动作，先锁住项目再看一眼，免得把别人刚关的又打开。
    Project.objects.select_for_update().get(pk=row.delivery.project_id)
    if not _rows().filter(pk=row.pk).exists():
        raise Conflict('这一项已经关闭了。')
    delivery_ledger.toggle_punch(user, key, row.delivery_id, row.pk, {})
    left = _rows().filter(delivery=row.delivery_id).count()
    if left:
        return f'已关闭整改：{row.title}。这批还有 {left} 项没改好。'
    more = '' if row.delivery.accepted_date else '这批整改都关闭了，可以约客户验收。'
    return f'已关闭整改：{row.title}。{more}'


@register('fix', waiting=_still_open, asks={'later': LATER})
def _fix(user, item, button, words, key):
    row = get_object_or_404(_rows(), pk=item.payload['punch'])
    project = row.delivery.project
    if button == 'later':
        if project.manager_id != user.pk:
            offer(
                project.manager,
                'news',
                f'fix-later:{item.pk}:{item.round}',
                f'整改还没好：{row.title}',
                f'{_facts(row)}\n{name_of(user)}说：{words}',
                buttons=[['ok', '知道了', 1]],
                link=_link(row),
            )
            return f'已转告{name_of(project.manager)}。{unreachable(project.manager)}'
        return '好的，下周再问你。'
    if project_allowed(user, project, PRODUCTION_MANAGERS):
        return _close(user, key, row)
    boss = get_user_model().objects.get(pk=project.manager_id)
    offer(
        boss,
        'fixed',
        f'fixed:{row.pk}',
        f'{name_of(user)}说改好了：{row.title}',
        _facts(row),
        buttons=[['ok', '确认关闭', 1], ['no', '还没改好', 2]],
        payload={'punch': row.pk, 'from': user.pk},
        link=_link(row),
        again=True,
    )
    return f'已转给{name_of(boss)}确认。{unreachable(boss)}'


@register('fixed', waiting=_still_open, asks={'no': '请回复一句还差什么，我转告对方。'})
def _fixed(user, item, button, words, key):
    row = get_object_or_404(_rows(), pk=item.payload['punch'])
    if button == 'no':
        _tell(item, f'整改还没算完成：{row.title}', words)
        return '已转告。'
    return _close(user, key, row)
