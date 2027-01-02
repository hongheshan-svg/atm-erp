"""只补原票关联。独立于催票、记账和付款，模型只能向指定财务提建议。"""

import re
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.core import ai
from apps.core.models import AuditLog, Company
from apps.core.periods import mutation_lock
from apps.core.permissions import FINANCE, require_role

from ...models import AutoRecord, AutoRule
from .. import invoice_ai, invoices
from ..ask_data import current_reader
from ..common import audit
from ..invoice_matching import Matcher
from .base import Option, Rule, child_key, note, options_of, reason_of, sweep

LIMIT = 30
LEDGER = '/finance?section=invoices'
SCAN = 'autorule.invoice_scan'


def _check(inv, targets, rest, count, row):
    if not targets:
        return '原票没有明确的采购单号、销售单号或合同号'
    if re.sub(r'采购单|销售单|合同|订单|编号|单号|号|货款|[\s、,，;；:：/＋+。]', '', rest):
        return '备注还有其他内容，请核对原件'
    if any(count[inv.direction, pk] > 1 for pk in targets):
        return '多张待关联发票指向同一单据，请核对是否分开开票'
    parts = {part['purchase']: Decimal(part['amount']) for part in row.get('allocations') or []}
    parts = parts or {row['target']: inv.amount}
    if set(parts) != set(targets):
        return '指定单据没有全部对应'
    for pk, order in targets.items():
        if inv.direction == 'output':
            if not order['project']:
                return '历史销售单尚未关联项目'
            nodes = [n for n in order['nodes'] if n['amount'] == inv.amount]
            if len(nodes) > 1:
                return '有多个同额收款节点'
            if nodes and nodes[0]['id'] == row.get('entry'):
                continue
        if parts[pk] != order['remaining']:
            return '票面或分摊与可开收票余额不相等'
    return ''


def plan(actor, *, since=None, partner=None):
    """试算始终在未扣除本批额度的原账上独立复核，避免依靠另一张尚未保存的发票。"""
    require_role(actor, FINANCE)
    waiting = invoices.waiting_invoices()
    if partner:
        waiting = waiting.filter(partner_id=partner)
    all_rows = list(waiting.select_related('partner', 'created_by').order_by('invoice_date', 'pk'))
    selected = [inv for inv in all_rows if not since or inv.created_at >= since]
    if not selected:
        return []
    report = invoices.match_suggestions(actor, waiting=selected, include_review=False)
    found = {row['invoice']: row for row in report['results']}
    missed = {row['invoice']: row for row in report['unmatched']}
    check = Matcher()
    check.prepare_inputs({inv.partner_id for inv in all_rows if inv.direction == 'input'})
    refs = {inv.pk: check.references(inv) for inv in all_rows}
    count = Counter((inv.direction, pk) for inv in all_rows for pk in refs[inv.pk][0])
    rows = []
    cutoff = Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()
    for inv in selected:
        row = found.get(inv.pk)
        if row:
            reason = _check(inv, *refs[inv.pk], count, row)
        else:
            row = missed[inv.pk]
            reason = row.get('reason') or '单据或余额无法唯一对应'
        locked = bool(cutoff and inv.invoice_date <= cutoff)
        if locked:
            reason = '发票日期已锁账，请财务核对'
        rows.append(
            {
                **row,
                'reason': reason,
                'partner_id': inv.partner_id,
                'ready': not reason,
                'assist': not locked and inv.pk not in found,
            }
        )
    return rows


def preview(user):
    rows = plan(user)
    ready = sum(row['ready'] for row in rows)
    return {
        'count': len(rows),
        'ready': ready,
        'results': [
            {
                key: row.get(key)
                for key in (
                    'invoice_number',
                    'direction_label',
                    'partner_name',
                    'amount',
                    'target_code',
                    'parts',
                    'basis',
                    'reason',
                    'ready',
                )
            }
            for row in sorted(rows, key=lambda row: not row['ready'])[:LIMIT]
        ],
    }


def _active(setting):
    # 在锁内核对规则版本，停用、换人、撤销历史范围或关闭外发后不能沿用上次许可。
    return (
        AutoRule.objects.select_for_update()
        .filter(
            pk=setting.pk,
            name=RULE.name,
            enabled=True,
            actor_id=setting.actor_id,
            since=setting.since,
            updated_at=setting.updated_at,
            options=setting.options,
        )
        .exists()
    )


def _file(setting, row, since):
    key = f'link:{row["invoice"]}'
    title = f'{row["partner_name"]} · {row["direction_label"]} {row["invoice_number"]}'
    with transaction.atomic():
        mutation_lock()
        if not _active(setting):
            return False
        actor = current_reader(setting.actor)
        require_role(actor, FINANCE)
        try:
            with transaction.atomic():
                link = invoices.suggested_link(row)
                locked = invoices.lock_invoice_sources([row['invoice']], [link])
                if not locked or not invoices.waiting_invoices().filter(pk=row['invoice']).exists():
                    return True
                fresh = next(
                    (r for r in plan(actor, since=since, partner=row['partner_id']) if r['invoice'] == row['invoice']),
                    None,
                )
                if not fresh or not fresh['ready'] or fresh['preview'] != row['preview']:
                    return True
                invoices.link_invoices(
                    actor,
                    child_key(RULE.name, row['invoice'], row['preview']),
                    {'links': [link], 'only_unlinked': True},
                )
        except Exception as exc:
            note(setting, key, title, '未关联，请财务核对原票。' + reason_of(exc), done=False, link=LEDGER)
        else:
            dest = '、'.join(row.get('parts') or [row['target_code']])
            note(
                setting,
                key,
                title,
                f'已关联 {dest}，含税 {row["amount"]} 元。{row["basis"]}。未新增收付款或费用。',
                done=True,
                link=LEDGER,
            )
    return True


def card_version(user):
    version = (
        AutoRule.objects.filter(name=RULE.name, actor=user, enabled=True, options__assist=True)
        .values_list('updated_at', flat=True)
        .first()
    )
    return version.isoformat() if version else None


def last_analysis(setting):
    if not setting:
        return None
    record = (
        AuditLog.objects.filter(operation='autorule.invoice_result', resource=f'autorule:{setting.pk}')
        .order_by('-pk')
        .first()
    )
    if not record:
        return None
    return {'time': timezone.localtime(record.created_at).strftime('%Y-%m-%d %H:%M'), **record.detail}


def _assist(setting, scope):
    from ..chat import items, reconcile

    if not scope or not ai.status()['ready']:
        return
    today = timezone.localdate()
    scans = AuditLog.objects.filter(operation=SCAN, resource=f'autorule:{setting.pk}')

    def busy():
        return (
            scans.filter(detail__day=today.isoformat()).exists()
            or items.open_for(setting.actor).filter(kind='invoice_link').exists()
        )

    if busy():
        return
    # 已送过的一周内不重复送，留出后续批次的机会。
    recent = scans.filter(created_at__gte=timezone.now() - timedelta(days=7))
    seen = {pk for detail in recent.values_list('detail', flat=True) for pk in detail.get('invoices', [])}
    if not (eligible := scope - seen):
        return

    requested = []

    def reserve(ids):
        with transaction.atomic():
            if not _active(setting) or busy():
                return False
            actor = current_reader(setting.actor)
            require_role(actor, FINANCE)
            audit(actor, SCAN, setting, day=today.isoformat(), invoices=ids)
            requested.extend(ids)
            return True

    report = invoice_ai.analyze(setting.actor, {'use_ai': True}, scope=eligible, before_send=reserve)
    suggestions = [r for r in report['results'] if r['source'] == 'ai' and r['action'] != 'company_expense']
    if not requested:
        return
    with transaction.atomic():
        if not _active(setting):
            return
        actor = current_reader(setting.actor)
        require_role(actor, FINANCE)
        version = setting.updated_at.isoformat()
        offered = 0
        if suggestions:
            reconcile.offer_invoices(actor, {**report, 'results': suggestions, 'unmatched': []}, scheduled=version)
            card = items.open_for(actor).filter(kind='invoice_link', payload__filing=version).first()
            if card and items.current(card):
                offered = len(card.payload['items'])
        result = report['ai']
        audit(
            actor,
            'autorule.invoice_result',
            setting,
            requested=len(requested),
            received=len(result['completed']),
            offered=offered,
            failed=bool(result['error']),
        )


def run(setting):
    options = options_of(setting, RULE)
    since = None if options['history'] else setting.since
    if not options['history'] and not since:
        return
    try:
        rows = plan(current_reader(setting.actor), since=since)
        ready = [row for row in rows if row['ready']]
        # 先处理本轮已有明确去向的原票。其余发票另轮按最新余额判断。
        if ready:
            previous = set(AutoRecord.objects.filter(rule=RULE.name, done=False).values_list('key', flat=True))
            ready.sort(key=lambda r: f'link:{r["invoice"]}' in previous)
            for row in ready[:LIMIT]:
                if not _file(setting, row, since):
                    return
            if len(ready) > LIMIT:
                return
        with transaction.atomic():
            if not _active(setting):
                return
            current_reader(setting.actor)
            pending = [row for row in rows if not row['ready']]
            keys = [f'link:{row["invoice"]}' for row in ready]
            if pending:
                keys.append('review')
                note(
                    setting,
                    'review',
                    f'{len(pending)} 张发票需核对原单',
                    '\n'.join(f'{row["invoice_number"]} · {row["reason"]}' for row in pending[:10]),
                    done=False,
                    link=LEDGER,
                )
            sweep(setting, keys)
        if options['assist']:
            _assist(setting, {row['invoice'] for row in rows if row['assist']})
    except PermissionDenied:
        return


RULE = Rule(
    name='invoice_filing',
    label='发票自动归单',
    brief='按原票明确单号和余额关联进项、销项发票，不催票，不付款',
    about='只关联未处理的原票。合同、采购单、分摊金额和可开收票额度必须吻合。每轮至多 30 张。启用后接管催票规则的自动关联，催票邮件仍按原设置。可另选历史票和 AI 复核，AI 只建议，须财务确认。',
    actor_label='以谁的名义归单',
    roles=frozenset(FINANCE),
    run=run,
    options={
        'history': Option('包含启用前已登记的未关联发票', 'bool', False),
        'assist': Option('每日用 AI 分析疑难票并生成核对卡', 'bool', False),
    },
)
