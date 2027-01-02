"""后台只发送类别统计，模型只能挑选当前账号已获授权的风险组。"""

import hashlib
import json
import logging

from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.core import ai
from apps.core.models import AuditLog

from ...models import AgentRun, AgentSuggestion
from ..ask_data import current_reader
from .desk import eligible, staff
from .registry import AGENTS

logger = logging.getLogger(__name__)
PROMPT = (
    '分析当天岗位风险的依赖关系，按紧急性、重复付款风险、受阻影响范围排序。'
    '优先检查历史付款与对账冲突，再核对到期款项。仅选择给出的类别序号，最多三项，不得执行操作。'
)
SCHEMA = {
    'type': 'object',
    'properties': {'order': {'type': 'array', 'items': {'type': 'integer'}}},
    'required': ['order'],
    'additionalProperties': False,
}
GUIDES = {
    'payable_due': '先核对回单、历史付款和对账状态，避免重复付款',
    'invoice_link': '逐张核对发票和分摊后关联原单，不重复收付',
    'invoice_review': '查原单与已转费用记录，只关联已核实的发票',
    'missing_invoice': '核对已收发票和退货后再催票',
    'reconciliation_diff': '检查收退货、发票和付款差异，再重新对账',
    'unclaimed_bank': '先查已登记收付款，再核对流水归属',
    'bank_history': '核对账号、余额和历史认领，勿重复登记',
    'bill_history': '核对票号和原核销记录',
    'joint_history': '核对流水和承兑对应的每笔款项后整组确认',
    'overdue_tasks': '确认卡住的任务和负责人，更新后续排期',
    'order_shortage': '先核库存、在途采购和需求日期，避免重复下单',
    'chase': '先核对到货登记、供应商回复和最新交期',
    'assembly_shortage': '对照缺料和装配计划，先核在途物料',
    'milestone_risk': '检查前置任务和负责人，再调整排期',
    'cash_gap': '按到期日复核可用资金与收支计划',
    'overdue_receivable': '先核实未认领的回款，再联系客户',
    'pending_acceptance': '核对发货记录和待验收事项',
}


SIGNALS = {
    ('payable_due', 'payment_evidence'): ('同额支出未核销', '有同额支出未核销，请先查银行回单和历史付款，勿重复付款'),
    ('missing_invoice', 'pending_invoice'): ('缺票供应商已有未关联票', '先确认同一供应商的未关联进项票，暂缓催票'),
}


def _groups(rows):
    groups = {}
    for row in rows:
        agent = AGENTS[row.agent]
        if row.kind not in agent.kinds:
            continue
        label = f'{agent.label} · {agent.kinds[row.kind]}'
        group = groups.setdefault(
            label,
            {
                'label': label,
                'groups': 0,
                'documents': 0,
                'urgent': 0,
                'blocked': 0,
                'signal': '',
                'reason': GUIDES.get(row.kind, '打开原单核对当前进度和责任人'),
                'link': row.link,
            },
        )
        group['groups'] += 1
        group['documents'] += len(set(row.members or [])) or 1
        group['urgent'] += int(row.urgent)
        if signal := SIGNALS.get((row.kind, (row.payload or {}).get('risk'))):
            group['signal'], group['reason'] = signal
            group['link'] = row.link
        if row.result.get('blocked'):
            group['blocked'] += 1
            group['reason'] = '查看受阻原因，核对是否已办成再处理'
            group['link'] = row.link
    return sorted(
        groups.values(), key=lambda g: (not g['signal'], -g['urgent'], -g['blocked'], -g['documents'], g['label'])
    )


def _input(groups):
    return json.dumps(
        [
            {'index': i, **{k: row[k] for k in ('label', 'groups', 'documents', 'urgent', 'blocked', 'signal')}}
            for i, row in enumerate(groups, 1)
        ],
        ensure_ascii=False,
    )


def _key(user, text):
    return f'agent:priority:{timezone.localdate()}:{user.pk}:{hashlib.sha256(text.encode()).hexdigest()}'


def summary(user, rows):
    groups = _groups(rows)
    order = cache.get(_key(user, _input(groups))) if groups and ai.priority_enabled() else None
    # 模型不可压下重复付款与重复催票信号，即使返回的是有效序号。
    protected = [i for i, group in enumerate(groups, 1) if group['signal']]
    indexes = dict.fromkeys([*protected, *(order or []), *range(1, len(groups) + 1)])
    return {'ai': bool(order), 'rows': [groups[i - 1] for i in list(indexes)[:3]]}


def current(user):
    from .runner import _visible, scoped_rows

    user = current_reader(user)
    users = staff()
    settings, visible = _visible(user, users)
    rows = visible.filter(status='open', agent__in=[s.name for s in settings]).order_by('-urgent', 'agent', 'id')
    result = scoped_rows(user, list(rows), settings, users)
    current_reader(user)
    return result


def _analyze(user, rows):
    groups = _groups(rows)
    if not groups or not ai.priority_enabled() or _input(_groups(current(user))) != _input(groups):
        return
    text = _input(groups)
    result = ai.ask(PROMPT, [text], SCHEMA, actor=current_reader(user), purpose='agent-priority', timeout=12)[0]
    order = result.get('order') if isinstance(result, dict) else None
    if not (
        isinstance(order, list)
        and 1 <= len(order) <= 3
        and all(type(i) is int and 1 <= i <= len(groups) for i in order)
        and len(set(order)) == len(order)
    ):
        return
    if ai.priority_enabled() and _input(_groups(current(user))) == text:
        cache.set(_key(user, text), order, 86400)


def daily(now):
    """每轮最多两人，不阻塞自动办理事务。跨进程用缓存抢占，重启后查当天调用审计。"""
    if not ai.priority_enabled() or not ai.status()['ready']:
        return
    day = now.date()
    checked = set(AgentRun.objects.filter(day=day, error='').values_list('agent', flat=True))
    active = set(AgentSuggestion.objects.filter(agent__in=checked, status='open').values_list('agent', flat=True))
    if not active:
        return
    called = set(
        AuditLog.objects.filter(operation='ai.ask', resource='ai:agent-priority', created_at__date=day).values_list(
            'actor_id', flat=True
        )
    )
    remaining = 2
    for user in staff():
        if user.pk in called or not any(eligible(user, AGENTS[k]) for k in active if k in AGENTS):
            continue
        key = f'agent:priority-run:{day}:{user.pk}'
        if not cache.add(key, 1, 86400):
            continue
        try:
            rows = current(user)
            if not rows:
                cache.set(key, 1, 1800)
                continue
            remaining -= 1
            _analyze(user, rows)
        except (ai.AIError, PermissionDenied):
            logger.warning('岗位研判不可用，保留本地风险提示')
        except Exception:
            logger.exception('岗位风险研判失败')
        if not remaining:
            break
