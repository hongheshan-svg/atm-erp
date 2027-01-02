"""自动办理规则的设置、巡查和查看。"""

import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import CharField, Count, Q, Value
from django.db.models.functions import Cast, Concat
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import ADMIN, ALL_ROLES, MANAGERS, has_role, projects_for, require_role

from ...models import AutoRecord, AutoRule, Project
from ...serializers import ambiguous_people, person_name
from .. import inbox
from ..common import audit, fields, identity, integer, save
from ..procurement_rules import decimal_value
from . import (
    attendance,
    claims,
    filing,
    fund_review,
    hours,
    invoices,
    letters,
    plans,
    purchases,
    quotes,
    statements,
    stock,
    weekly,
)
from .base import bool_option, last_analysis, options_of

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
        filing.RULE,
        fund_review.RULE,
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
            cache.set(f'autorule:scan:{name}', timezone.localtime().strftime('%m-%d %H:%M'), 86400)
            cache.delete(f'autorule:failed:{name}')
        except Exception:
            cache.set(f'autorule:failed:{name}', timezone.localtime().strftime('%m-%d %H:%M'), 86400)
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
    if not user.is_active:
        return rows.none()
    allowed = [rule.name for rule in RULES.values() if has_role(user, rule.roles)]
    own = rows.filter(rule__in=allowed).filter(Q(actor=user) | Q(data__people__contains=[user.pk]))
    if 'statement' in allowed:
        # 岗位仍可采购，但目录授权或采购类别可能已收窄。无法回查原文件的旧提示只留管理员审计。
        visible_files = inbox._visible(user).filter(folder__is_active=True, folder__flow='statement').order_by()
        readable = ~Q(rule='statement')
        for prefix in ('batch:', 'diff:'):
            readable |= Q(
                key__in=visible_files.annotate(record_key=Concat(Value(prefix), Cast('pk', CharField()))).values(
                    'record_key'
                )
            )
        own = own.filter(readable)
    if has_role(user, MANAGERS):
        # 兼容旧排程记录，按当时和现在都保留的稳定业务键复核项目范围。
        visible = projects_for(user, Project.objects.all(), MANAGERS).order_by()
        for rule, prefix in (('plan', 'plan:'), ('delay', 'replan:')):
            keys = visible.annotate(record_key=Concat(Value(prefix), Cast('pk', CharField()))).values('record_key')
            own = own.filter(~Q(rule=rule) | Q(key__in=keys))
    return own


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
    if rule.name in (filing.RULE.name, fund_review.RULE.name):
        return None  # 历史范围和外发模型须单独设置，不能随“一次启用”打开。
    people = [user for user in users if has_role(user, rule.roles) and not has_role(user, ADMIN)]
    return people[0].pk if len(people) == 1 else None


def _warning(setting, rule):
    from apps.core import mail, wecom

    if not setting or not setting.enabled:
        return ''
    problems = []
    if failed := cache.get(f'autorule:failed:{rule.name}'):
        problems.append(f'{failed} 上次运行异常，请管理员核查运行日志')
    if rule.name == filing.RULE.name and setting.options.get('assist') and not ai.status()['ready']:
        problems.append('AI 未就绪，仍按原单号和余额核对，疑难票暂不送模型')
    if rule.name in ('invoice', 'statement') and not mail.ready():
        problems.append('公司发件邮箱未配置，邮件无法发出，其他步骤仍可运行')
    if rule.name in ('mail_file', 'reply', 'quote') and not mail.settings_snapshot().get('receive'):
        problems.append('公司收信未开启，请在公司资料检查收件设置')
    if rule.name in ('weekly', 'attendance') and not wecom.settings_snapshot()['enabled']:
        problems.append('企业微信自建应用未启用，聊天机器人不能替代此通道')
    return '。'.join(problems)


def filing_preview(user, *, grouped=False, settled=False, monthly=False):
    require_role(user, ADMIN)
    return filing.preview(user, grouped=grouped, settled=settled, monthly=monthly)


def chase_preview(user):
    require_role(user, ADMIN)
    setting = AutoRule.objects.select_related('actor').filter(name='invoice', enabled=True).first()
    if not setting or problem(setting, invoices.RULE):
        raise ValidationError('请先检查催票规则及执行人权限。')
    return {'results': invoices.preview(setting)}


def _row(rule, setting, users, ambiguous):
    shown = AutoRecord.objects.filter(rule=rule.name)
    return {
        'name': rule.name,
        'label': rule.label,
        'brief': rule.brief,
        **(
            {'last_analysis': last_analysis(setting, 'autorule.invoice_result')}
            if rule.name == filing.RULE.name
            else {}
        ),
        **({'last_analysis': last_analysis(setting, fund_review.RESULT)} if rule.name == fund_review.RULE.name else {}),
        'about': rule.about,
        'actor_label': rule.actor_label,
        'enabled': bool(setting and setting.enabled),
        'actor': setting.actor_id if setting else None,
        'problem': problem(setting, rule) if setting else '',
        'warning': _warning(setting, rule),
        'last_scan': cache.get(f'autorule:scan:{rule.name}'),
        'sent': shown.filter(done=True, data__has_key='message_id').count(),
        'uncertain': shown.filter(done=False, data__has_key='sending').count(),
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


def _activity(user):
    from apps.core.models import ActionReceipt, AuditLog

    from ...models import AgentRun, AgentSuggestion, InboxEntry
    from ..inbox import _visible, pending_files

    since = timezone.now() - timedelta(days=30)
    purposes = (
        'columns',
        'inbox-sort',
        'table',
        'invoice',
        'supplier-statement',
        'sales-contract',
        'expense-ticket',
        'delivery-note',
        'invoice-match',
        'reconcile-match',
        'bank-triage',
        'business-tools',
        'agent-priority',
    )
    calls = {
        r['resource']: r
        for r in AuditLog.objects.filter(operation='ai.ask', created_at__gte=since)
        .values('resource')
        .annotate(count=Count('pk'), failed=Count('pk', filter=Q(detail__has_key='error')))
        .order_by()
    }
    receipts = ActionReceipt.objects.filter(created_at__gte=since, result__isnull=False)
    files = _visible(user).filter(created_at__gte=since)
    runs = AgentRun.objects.filter(started_at__gte=since)
    open_rows = AgentSuggestion.objects.filter(status='open')
    rules = AutoRecord.objects.filter(done=False)
    blocked = Q(result__has_key='blocked')
    uncertain = Q(data__has_key='sending')
    return {
        'progress': {
            'scans': runs.filter(error='').count(),
            'failures': runs.exclude(error='').count(),
            'recognized': files.filter(
                Q(pk__in=InboxEntry.objects.values('file'))
                | Q(summary__rows__gt=0)
                | Q(summary__recognized__isnull=False) & ~Q(summary__recognized=None)
            ).count(),
            'rejected': files.filter(status='rejected').count(),
            'handled': AgentSuggestion.objects.filter(status='auto', handled_at__gte=since).count(),
            'rules_done': AutoRecord.objects.filter(done=True, updated_at__gte=since).count(),
            'blocked': open_rows.filter(blocked).count(),
            'waiting': open_rows.exclude(blocked).count(),
            'uncertain': rules.filter(uncertain).count(),
            'rules_waiting': rules.exclude(uncertain).count(),
        },
        'analyses': AuditLog.objects.filter(operation='ai.analysis', created_at__gte=since).aggregate(
            **{key: Count('pk', filter=Q(detail__outcome=key)) for key in ('complete', 'partial', 'failed', 'bounded')},
            invalid=Count('pk', filter=Q(detail__reason='invalid_tool')),
        ),
        'files': files.count(),
        'pending': pending_files(user).filter(created_at__gte=since).count(),
        'reconciled': receipts.filter(operation='ai.reconcile.confirm').count(),
        'expense': AuditLog.objects.filter(operation='invoice.to_company_expense', created_at__gte=since).count(),
        'calls': [
            {
                'label': ai.PURPOSES[name],
                'count': calls.get('ai:' + name, {}).get('count', 0),
                'failed': calls.get('ai:' + name, {}).get('failed', 0),
            }
            for name in purposes
        ],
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
        'activity': _activity(user),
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
