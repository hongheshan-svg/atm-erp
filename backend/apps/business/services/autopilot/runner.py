"""自动办理规则的设置、巡查和查看。"""

import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import ADMIN, ALL_ROLES, has_role, require_role

from ...models import AutoRecord, AutoRule
from ...serializers import ambiguous_people, person_name
from ..common import audit, fields, identity, integer, save
from ..procurement_rules import decimal_value
from . import attendance, claims, hours, invoices, letters, plans, purchases, quotes, statements, stock, weekly
from .base import bool_option, options_of

logger = logging.getLogger(__name__)

RULES = {
    rule.name: rule
    # 先放附件再登记报价：同一轮就能接上。
    for rule in (
        purchases.RULE,
        letters.REPLIES,
        plans.DELAY,
        letters.FILES,
        quotes.RULE,
        invoices.RULE,
        statements.RULE,
        claims.RULE,
        hours.RULE,
        plans.PLAN,
        stock.RULE,
        weekly.RULE,
        attendance.RULE,
    )
}
SHOWN = 30


def problem(setting, rule):
    """已启用的规则为什么不能运行；能运行返回空串。"""
    if not setting.enabled:
        return ''
    if setting.actor is None or not setting.actor.is_active:
        return '指定的人已停用或离职'
    if not has_role(setting.actor, rule.roles):
        return '指定的人已换岗，没有相应权限'
    if rule.needs_ai and not ai.status()['ready']:
        return '还没有启用 AI 识别'
    return ''


def run():
    """后台巡查：每条规则各自运行，一条出错不影响其他。"""
    for name, rule in RULES.items():
        setting = AutoRule.objects.filter(name=name, enabled=True).select_related('actor').first()
        if setting is None or problem(setting, rule):
            continue
        try:
            rule.run(setting)
        except Exception:
            logger.exception('自动办理规则 %s 运行失败', name)


def _record(row):
    rule = RULES.get(row.rule)
    proposal = row.data.get('proposal') or []
    return {
        'id': row.pk,
        'rule': row.rule,
        'rule_label': RULES[row.rule].label if row.rule in RULES else '',
        'done': row.done,
        'title': row.title,
        'detail': row.detail,
        'link': row.link,
        'at': row.updated_at.isoformat(),
        'apply_label': rule.apply_label if rule and rule.apply and proposal and not row.done else '',
        'proposal': [{name: line[name] for name in ('label', 'before', 'after')} for line in proposal],
    }


def _own(rows, user):
    """以本人名义办的，和指明要本人处理的（如项目经理）。"""
    return rows.filter(Q(actor=user) | Q(data__people__contains=[user.pk]))


def apply_record(actor, key, pk):
    """人核对后照建议办；用点的人自己的权限，不是规则指定的人。"""

    def authorize(user):
        require_role(user, ALL_ROLES)

    def execute(user):
        rows = AutoRecord.objects.select_for_update()
        row = (rows if has_role(user, ADMIN) else _own(rows, user)).filter(pk=pk).first()
        if row is None:
            raise Http404
        rule = RULES.get(row.rule)
        if rule is None or rule.apply is None:
            raise Conflict('这一条不能一键办理。')
        if row.done:
            raise Conflict('这一条已经办过。')
        detail = rule.apply(user, row, f'record-{row.pk}-{row.updated_at.isoformat()}')
        row.done, row.detail = True, f'{row.detail}{user.display_name or user.username}确认：{detail}'
        save(row, user)
        audit(user, 'autorule.apply', row, rule=row.rule, title=row.title, detail=detail)
        return {'detail': detail}

    return perform(
        actor=actor,
        key=key,
        operation='autorule.apply',
        payload={'record': pk},
        authorize=authorize,
        execute=execute,
    )


def records(user):
    """工作台：以本人名义办的事和没办成的；管理员看全部。"""
    rows = AutoRecord.objects.order_by('done', '-updated_at')
    if not has_role(user, ADMIN):
        rows = _own(rows, user)
    since = timezone.now() - timedelta(days=7)
    return {'results': [_record(row) for row in rows.filter(updated_at__gte=since)[:SHOWN]]}


def _suggested(rule, users):
    """除管理员外只有一个人符合岗位时推荐他；几个人都行的由管理员定。"""
    people = [user for user in users if has_role(user, rule.roles) and not has_role(user, ADMIN)]
    return people[0].pk if len(people) == 1 else None


def _row(rule, setting, users, ambiguous):
    shown = AutoRecord.objects.filter(rule=rule.name)
    return {
        'name': rule.name,
        'label': rule.label,
        'brief': rule.brief,
        'about': rule.about,
        'actor_label': rule.actor_label,
        'enabled': bool(setting and setting.enabled),
        'actor': setting.actor_id if setting else None,
        'problem': problem(setting, rule) if setting else '',
        'options': [
            {
                'name': name,
                'label': option.label,
                'kind': option.kind,
                'value': (options_of(setting, rule) if setting else {}).get(name, option.default),
            }
            for name, option in rule.options.items()
        ],
        'candidates': [{'id': u.pk, 'name': person_name(u, ambiguous)} for u in users if has_role(u, rule.roles)],
        'suggested': _suggested(rule, users),
        'done': shown.filter(done=True).count(),
        'left': shown.filter(done=False).count(),
    }


def settings_view(user):
    require_role(user, ADMIN)
    settings = {row.name: row for row in AutoRule.objects.select_related('actor')}
    users = list(get_user_model().objects.filter(is_active=True).order_by('pk'))
    ambiguous = ambiguous_people()
    from .readiness import gaps

    return {
        'rules': [_row(rule, settings.get(name), users, ambiguous) for name, rule in RULES.items()],
        'gaps': gaps(),
    }


def _options(rule, data):
    data = data if isinstance(data, dict) else {}
    fields(data, set(rule.options))
    result = {}
    for name, option in rule.options.items():
        value = data.get(name, option.default)
        if option.kind == 'bool':
            result[name] = bool_option(value, name)
            continue
        if option.kind in {'days', 'percent'}:
            raw = {name: value if value not in (None, '') else option.default}
            result[name] = integer(raw, name, option.default, minimum=0, maximum=365 if option.kind == 'days' else 100)
            continue
        amount = decimal_value({name: value}, name, allow_blank=False)
        if amount <= 0:
            raise ValidationError({name: '限额须大于 0。'})
        result[name] = str(amount)
    return result


def save_setting(actor, key, name, data):
    rule = RULES.get(name)
    if rule is None:
        raise Http404
    fields(data, {'enabled', 'actor', 'options'})
    enabled = bool_option(data.get('enabled'), 'enabled')
    options = _options(rule, data.get('options'))

    def execute(user):
        person = None
        if data.get('actor') not in (None, ''):
            person = get_user_model().objects.filter(pk=identity(data['actor'], 'actor')).first()
        if enabled and not (person and person.is_active and has_role(person, rule.roles)):
            raise ValidationError({'actor': f'启用“{rule.label}”前，请选择在职且有相应权限的人。'})
        setting = AutoRule.objects.select_for_update().filter(name=name).first() or AutoRule(name=name)
        before = {'enabled': setting.enabled, 'actor': setting.actor_id, 'options': setting.options}
        # 换人或重新启用后，只办从现在起新来的。
        if enabled and (not setting.enabled or setting.actor_id != person.pk):
            setting.since = timezone.now()
        setting.enabled, setting.actor, setting.options = enabled, person, options
        after = {'enabled': enabled, 'actor': setting.actor_id, 'options': options}
        if after != before or setting.pk is None:
            save(setting, user)
            audit(user, 'autorule.setting', setting, rule=name, before=before, after=after)
        return {'name': name, **after}

    return perform(
        actor=actor,
        key=key,
        operation='autorule.setting',
        payload={'rule': name, **data},
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )
