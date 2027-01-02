"""按指定财务权限每天核对一批未匹配资金。模型只提建议，确认仍走原对账服务。"""

from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.models import AuditLog
from apps.core.permissions import FINANCE, require_role

from ...models import AutoRule, CompanyExpense, Entry, Reconciliation
from .. import banking, bills, smart_reconcile
from ..ask_data import current_reader
from ..common import audit
from .base import Option, Rule, active_rule, options_of

SCAN = 'autorule.fund_scan'
RESULT = 'autorule.fund_result'


def card_version(user):
    stamp = (
        AutoRule.objects.filter(name=RULE.name, actor=user, enabled=True).values_list('updated_at', flat=True).first()
    )
    return stamp.isoformat() if stamp else None


def still_pending(rows, created):
    if created < timezone.now() - timedelta(days=7):
        return False
    # 除了原服务的实时余额与审批校验，目标单据改过也须重新分析。
    for row in rows:
        if row.get('action') == 'company_expense':
            if not CompanyExpense.objects.filter(pk=row['target'], updated_at__lte=created).exists():
                return False
        elif row.get('action') in ('allocate', 'batch'):
            model, field = (Entry, 'entry') if row['action'] == 'allocate' else (Reconciliation, 'reconciliation')
            ids = {part[field] for part in row['items']}
            if model.objects.filter(pk__in=ids, updated_at__lte=created).count() != len(ids):
                return False
    return True


def run(setting):
    from ..chat import items, reconcile

    include_history = options_of(setting, RULE)['history']
    since = None if include_history else setting.since
    if (not since and not include_history) or not ai.status()['ready']:
        return
    actor = current_reader(setting.actor)
    require_role(actor, FINANCE)
    day = timezone.localdate().isoformat()
    scans = AuditLog.objects.filter(operation=SCAN, resource=f'autorule:{setting.pk}')

    def busy():
        return scans.filter(detail__day=day).exists() or items.open_for(actor).filter(kind='ai_reconcile').exists()

    # 即使本人没有打开网页、也未接通企微，过期续查卡也不能永久挡住后续批次。
    if scans.filter(detail__day=day).exists():
        return
    for card in items.open_for(actor).filter(kind='ai_reconcile').select_related('user'):
        if items.current(card):
            return
    if busy():
        return
    skipped = {'bank': set(), 'bill': set()}
    for detail in scans.filter(created_at__gte=timezone.now() - timedelta(days=90)).values_list('detail', flat=True):
        for kind in skipped:
            skipped[kind].update(detail[kind])

    started = timezone.now()
    requested = []

    def reserve(rows):
        # 同一天多个巡查进程只允许一个外发。网络调用不持有数据库锁。
        with transaction.atomic():
            if not active_rule(setting, RULE) or busy() or timezone.localdate().isoformat() != day:
                return False
            fresh = current_reader(actor)
            # 读出到发送之间已有人工处理时，下一轮从头核对。
            for row in rows:
                source = row['obj']
                if not type(source).objects.filter(pk=source.pk, updated_at=source.updated_at).exists():
                    return False
                remaining = banking.remaining if row['kind'] == 'bank' else bills.remaining
                if remaining(source) != row['remaining'] or smart_reconcile._registered_or_held(source, row['kind']):
                    return False
            keys = {k: [r['id'] for r in rows if r['kind'] == k] for k in skipped}
            audit(fresh, SCAN, setting, day=day, **keys)
            requested.extend(rows)
            return True

    version = setting.updated_at.isoformat()
    # 大量已登记收付款可能占满一页。无可发送项时下轮从游标继续。
    position = f'autorule:fund-page:{setting.pk}:{version}'
    cursor = cache.get(position)
    try:
        result = smart_reconcile.ai_analyze(
            actor,
            {'scope': 'both', 'limit': reconcile.AI_CARD_LIMIT, 'cursor': cursor},
            since=since,
            skipped=skipped,
            before_send=reserve,
        )
    except ValidationError:
        cache.delete(position)
        if requested:
            audit(actor, RESULT, setting, requested=len(requested), received=0, offered=0, failed=True)
        return
    if not result:
        return
    if not requested:
        if result.get('next_cursor'):
            cache.set(position, result['next_cursor'], 1800)
        else:
            cache.delete(position)
        return
    cache.delete(position)
    with transaction.atomic():
        if not active_rule(setting, RULE):
            return
        fresh = current_reader(actor)
        offered = 0
        if not items.open_for(fresh).filter(kind='ai_reconcile').exists() and result['suggestions']:
            reconcile.offer_analysis(fresh, 'both', result, scheduled=version, analyzed_at=started.isoformat())
            card = items.open_for(fresh).filter(kind='ai_reconcile', payload__fund_review=version).first()
            if card and items.current(card):
                offered = len(card.payload['items'] or card.payload.get('review', []))
        audit(
            fresh,
            RESULT,
            setting,
            requested=len(requested),
            received=len(result['suggestions']),
            offered=offered,
            failed=False,
        )


RULE = Rule(
    name='fund_review',
    label='每日 AI 资金对账',
    brief='每天分析至多 15 笔未匹配流水和承兑，向指定财务发送核对卡',
    about='新导入的流水和承兑按原规则优先核对。仅将剩余疑难记录与候选单据送给模型。默认不含历史，已有对账卡时暂停。只建议，未经本人确认不会入账。',
    actor_label='由谁核对',
    roles=frozenset(FINANCE),
    needs_ai=True,
    options={'history': Option('包含启用前已登记的未匹配银行流水和承兑汇票', 'bool', False)},
    run=run,
)
