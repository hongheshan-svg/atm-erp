"""自动办理规则的共用约定。

规则没有自己的权限：以管理员指定的人的账号调用原业务服务，权限、职责分离、预算、状态和锁账都照常校验。
申请人不能是批准人，管理员也不例外；付款、改收款账号、签约、选供应商、收发货和验收不得做成规则。
"""

import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from rest_framework.exceptions import APIException, ValidationError

from ...models import AutoRecord
from ..common import audit, save

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Option:
    label: str
    kind: str  # amount、days、percent 或 bool
    default: object


@dataclass(frozen=True)
class Rule:
    name: str
    label: str
    brief: str  # 列表上的一句话
    about: str  # 完整条件，点“说明”才展开
    actor_label: str
    roles: frozenset[str]
    run: Callable  # (setting) -> None
    options: Mapping[str, Option] = field(default_factory=dict)
    needs_ai: bool = False
    apply: Callable | None = None  # (user, record, key) -> 说明；人核对后一键照办
    apply_label: str = ''


def child_key(*parts):
    return hashlib.sha256('-'.join(['autopilot', *map(str, parts)]).encode()).hexdigest()


def options_of(setting, rule):
    return {name: setting.options.get(name, option.default) for name, option in rule.options.items()}


def reason_of(exc):
    """给人看的原因；意料之外的错误只写日志，这一件留给人，不挡住后面的。"""
    if not isinstance(exc, APIException):
        logger.error('自动办理出错', exc_info=exc)
        return '处理出错，请人工办理'
    detail = exc.detail
    while isinstance(detail, dict | list) and detail:
        detail = next(iter(detail.values())) if isinstance(detail, dict) else detail[0]
    return str(detail)[:300]


def recorded(rule, key):
    return AutoRecord.objects.filter(rule=rule, key=key).first()


def note(setting, key, title, detail, *, done, link='', data=None):
    """记下办了或没办；同样的结果不重复写。"""
    row = recorded(setting.name, key) or AutoRecord(rule=setting.name, key=key)
    values = {
        'actor_id': setting.actor_id,
        'done': done,
        'title': title[:300],
        'detail': detail,
        'link': link[:300],
        'data': data or {},
    }
    if row.pk and all(getattr(row, name) == value for name, value in values.items()):
        return row
    for name, value in values.items():
        setattr(row, name, value)
    save(row, setting.actor)
    if done:
        audit(setting.actor, 'autorule.done', row, rule=setting.name, title=row.title, detail=detail)
    return row


def sweep(setting, keys):
    """已经由人办完或不再等着的，去掉“留给人”的提示。"""
    for row in AutoRecord.objects.filter(rule=setting.name, done=False).exclude(key__in=keys):
        # 发送结果不确定的要留着，删掉就会重发。
        if 'sending' in row.data:
            continue
        row.soft_delete(setting.actor)


def bool_option(value, name):
    if not isinstance(value, bool):
        raise ValidationError({name: '必须为布尔值。'})
    return value


def active_rule(setting, rule):
    from ...models import AutoRule

    # 在锁内核对规则版本，停用、换人、撤销历史范围或关闭外发后不能沿用上次许可。
    return (
        AutoRule.objects.select_for_update()
        .filter(
            pk=setting.pk,
            name=rule.name,
            enabled=True,
            actor_id=setting.actor_id,
            since=setting.since,
            updated_at=setting.updated_at,
            options=setting.options,
        )
        .exists()
    )


def last_analysis(setting, operation):
    from django.utils import timezone

    from apps.core.models import AuditLog

    if not setting:
        return None
    record = AuditLog.objects.filter(operation=operation, resource=f'autorule:{setting.pk}').order_by('-pk').first()
    if not record:
        return None
    return {'time': timezone.localtime(record.created_at).strftime('%Y-%m-%d %H:%M'), **record.detail}
