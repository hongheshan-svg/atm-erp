"""只补原票关联。独立于催票、记账和付款，模型只能向指定财务提建议。"""

import re
from collections import Counter, defaultdict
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
from .. import invoice_ai, invoice_funds, invoices
from ..ask_data import current_reader
from ..common import audit
from ..invoice_matching import Matcher, billing_period, unresolved_pos
from .base import Option, Rule, active_rule, child_key, note, options_of, reason_of, sweep

LIMIT = 30
LEDGER = '/finance?section=invoices'
SCAN = 'autorule.invoice_scan'


def _check(inv, targets, rest, count, row, *, grouped=False):
    if not targets:
        return '原票没有明确的采购单号、销售单号或合同号'
    if re.sub(r'采购单|销售单|合同|订单|编号|单号|号|货款|[\s、,，;；:：/＋+。]', '', rest):
        return '备注还有其他内容，请核对原件'
    if not grouped and any(count[inv.direction, pk] > 1 for pk in targets):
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
            if nodes:
                if nodes[0]['id'] != row.get('entry'):
                    return '多张票指向同一收款节点'
                continue
        if not grouped and parts[pk] != order['remaining']:
            return '票面或分摊与可开收票余额不相等'
    return ''


def _group_reason(group, refs, count, found, cutoff):
    """整组按未消耗的原始余额核对，范围外或同时指向其他单据的票也会占用该单号。"""
    if len(group) > LIMIT:
        return f'同单超过 {LIMIT} 张，请财务复核'
    first = group[0]
    target = next(iter(refs[first.pk][0]))
    if count[first.direction, target] != len(group):
        return '还有历史票或跨单发票指向该单，请一起核对'
    numbers = {re.sub(r'\s+', '', inv.invoice_number).casefold() for inv in group}
    if '' in numbers or len(numbers) != len(group):
        return '同单存在缺失或重复票号'
    if cutoff and any(inv.invoice_date <= cutoff for inv in group):
        return '同单有发票日期已锁账，请财务核对'
    total = sum(inv.amount for inv in group)
    if total != refs[first.pk][0][target]['remaining']:
        return '同单多票的合计与可开收票余额不相等'
    for inv in group:
        row = found.get(inv.pk)
        if not row or row.get('target') != target or row.get('allocations'):
            return '同单有原票无法唯一匹配，请核对单号、项目和额度'
        if reason := _check(inv, *refs[inv.pk], count, row, grouped=True):
            return reason
    return ''


def plan(actor, *, since=None, partner=None, grouped=False, settled=False, monthly=False):
    """试算始终在未扣除本批额度的原账上独立复核，避免依靠另一张尚未保存的发票。"""
    require_role(actor, FINANCE)
    waiting = invoices.waiting_invoices()
    if partner:
        waiting = waiting.filter(partner_id=partner)
    all_rows = list(waiting.select_related('partner', 'created_by').order_by('invoice_date', 'pk'))
    selected = [inv for inv in all_rows if not since or inv.created_at >= since]
    if not selected:
        return []
    report = invoices.match_suggestions(actor, waiting=selected, include_review=False, settled=settled)
    found = {row['invoice']: row for row in report['results']}
    missed = {row['invoice']: row for row in report['unmatched']}
    check = Matcher()
    check.prepare_inputs({inv.partner_id for inv in all_rows if inv.direction == 'input'})
    refs = {inv.pk: check.references(inv) for inv in all_rows}
    count = Counter((inv.direction, pk) for inv in all_rows for pk in refs[inv.pk][0])
    # 票面按月指向的 PO 和有明确单号的待办共用同一份占用检查，包括启用范围外的旧票。
    periods = Counter()
    for inv in all_rows:
        if inv.direction != 'input' or not (period := billing_period(inv.note)):
            continue
        periods[inv.partner_id, period] += 1
        for proof in check.billing.get((inv.partner_id, period), []):
            for pk in proof['net']:
                count['input', pk] += 1
    if settled:
        # 历史范围外的待办也可能占用同一单据，不能靠只挑新票消除冲突。
        evidence = invoice_funds.index(actor, all_rows)
        for inv in all_rows:
            hint = evidence.get(inv.pk, {})
            if hint.get('settled') and not refs[inv.pk][0]:
                count[inv.direction, hint['target']] += 1
    rows = []
    cutoff = Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()
    groups = defaultdict(list)
    if grouped:
        for inv in selected:
            targets, _ = refs[inv.pk]
            if len(targets) == 1:
                groups[inv.direction, next(iter(targets))].append(inv)
    batches = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        reason = _group_reason(group, refs, count, found, cutoff)
        batch = () if reason else tuple((inv.pk, found[inv.pk]['preview']) for inv in group)
        for inv in group:
            batches[inv.pk] = (reason, batch)
    for inv in selected:
        row = found.get(inv.pk)
        locked = bool(cutoff and inv.invoice_date <= cutoff)
        if not row:
            row = missed[inv.pk]
        if inv.pk in batches:
            reason, batch = batches[inv.pk]
            if batch:
                row['batch'] = batch
                row['basis'] = (
                    f'同单 {len(batch)} 张合计 {refs[inv.pk][0][row["target"]]["remaining"]:.2f} 元，整组关联'
                )
        elif period := row.get('billing_month'):
            targets = {part['purchase'] for part in row.get('allocations') or []} or {row['target']}
            if not monthly:
                reason = '票面账期已核准，按月归单未启用，请财务在发票台账确认'
            elif not inv.invoice_number.strip():
                reason = '原票缺少票号，请财务核对'
            elif (
                periods[inv.partner_id, period] != 1
                or periods[inv.partner_id, period[-2:]]
                or periods[inv.partner_id, '?']
                or any(count['input', pk] != 1 for pk in targets)
            ):
                reason = '该账期或采购单还有其他待关联票，请财务一起核对'
            else:
                reason = ''
        elif row.get('settlement_check'):
            reason = '' if count[inv.direction, row['target']] == 1 else '同一单据还有其他待关联票，请财务一起核对'
        elif inv.pk in found:
            reason = _check(inv, *refs[inv.pk], count, row)
        else:
            reason = row.get('reason') or '单据或余额无法唯一对应'
        if locked:
            reason = '发票日期已锁账，请财务核对'
        rows.append(
            {
                **row,
                'reason': reason,
                'partner_id': inv.partner_id,
                'ready': not reason,
                'assist': not locked
                and inv.pk not in found
                and not (inv.direction == 'input' and (unresolved_pos(refs[inv.pk][1]) or billing_period(inv.note))),
            }
        )
    return rows


def preview(user, *, grouped=False, settled=False, monthly=False):
    rows = plan(user, grouped=grouped, settled=settled, monthly=monthly)
    ready = sum(row['ready'] for row in rows)
    return {
        'count': len(rows),
        'ready': ready,
        'grouped': grouped,
        'settled': settled,
        'monthly': monthly,
        'by_month': sum(bool(r.get('period_check')) and r['ready'] for r in rows),
        'verified': sum(bool(r.get('settlement_check')) and r['ready'] for r in rows),
        'batches': sum(bool(r.get('batch')) and r['invoice'] == r['batch'][0][0] for r in rows),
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


def _file(setting, row, since):
    batch = row.get('batch') or ((row['invoice'], row['preview']),)
    ids = [pk for pk, _ in batch]
    with transaction.atomic():
        mutation_lock()
        if not active_rule(setting, RULE):
            return False
        actor = current_reader(setting.actor)
        require_role(actor, FINANCE)
        options = options_of(setting, RULE)
        # 分组时只有一个目标。先锁全组发票和相关项目或合同，重新计算所属范围、完整组员和原票摘要。
        locked = invoices.lock_invoice_sources(ids, [invoices.suggested_link(row)])
        if len(locked) != len(ids):
            return True
        if row.get('settlement_check'):
            invoice_funds.lock_origins([row['funds']])
        current = {
            r['invoice']: r
            for r in plan(
                actor,
                since=since,
                partner=row['partner_id'],
                grouped=options['grouped'],
                settled=options['settled'],
                monthly=options['monthly'],
            )
            if r['ready']
        }
        for pk, preview in batch:
            fresh = current.get(pk)
            if not fresh or fresh['preview'] != preview or fresh.get('batch') != row.get('batch'):
                return True
        links = [invoices.suggested_link(current[pk]) for pk in ids]
        error = ''
        try:
            with transaction.atomic():
                invoices.link_invoices(
                    actor,
                    child_key(RULE.name, *(part for pair in batch for part in pair)),
                    {'links': links, 'only_unlinked': True},
                    settled=options['settled'],
                )
        except Exception as exc:
            error = '未关联，请财务核对原票。' + reason_of(exc)
        for pk in ids:
            fresh = current[pk]
            dest = '、'.join(fresh.get('parts') or [fresh['target_code']])
            title = f'{fresh["partner_name"]} · {fresh["direction_label"]} {fresh["invoice_number"]}'
            note(
                setting,
                f'link:{pk}',
                title,
                error or f'已关联 {dest}，含税 {fresh["amount"]} 元。{fresh["basis"]}。未新增收付款或费用。',
                done=not error,
                link=LEDGER,
                data=(
                    {k: fresh[k] for k in ('billing_month', 'statement', 'period_check')}
                    if fresh.get('period_check')
                    else {k: fresh['funds'][k] for k in ('bank', 'payment', 'settled')}
                    if fresh.get('settlement_check')
                    else {'invoices': ids}
                    if len(ids) > 1
                    else None
                ),
            )
    return True


def card_version(user):
    version = (
        AutoRule.objects.filter(name=RULE.name, actor=user, enabled=True, options__assist=True)
        .values_list('updated_at', flat=True)
        .first()
    )
    return version.isoformat() if version else None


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
            if not active_rule(setting, RULE) or busy():
                return False
            actor = current_reader(setting.actor)
            require_role(actor, FINANCE)
            audit(actor, SCAN, setting, day=today.isoformat(), invoices=ids)
            requested.extend(ids)
            return True

    report = invoice_ai.analyze(setting.actor, {'use_ai': True}, scope=eligible, before_send=reserve)
    suggestions = [
        r for r in report['results'] if r['source'] in ('ai', 'payment') and r['action'] != 'company_expense'
    ]
    if not requested and not suggestions:
        return
    with transaction.atomic():
        if not active_rule(setting, RULE) or (not requested and busy()):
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
        rows = plan(
            current_reader(setting.actor),
            since=since,
            grouped=options['grouped'],
            settled=options['settled'],
            monthly=options['monthly'],
        )
        ready = [row for row in rows if row['ready']]
        # 先处理本轮已有明确去向的原票。其余发票另轮按最新余额判断。
        if ready:
            previous = set(AutoRecord.objects.filter(rule=RULE.name, done=False).values_list('key', flat=True))
            ready.sort(key=lambda r: f'link:{r["invoice"]}' in previous)
            remaining = LIMIT
            for row in ready:
                batch = row.get('batch')
                if batch and row['invoice'] != batch[0][0]:
                    continue
                size = len(batch) if batch else 1
                if size > remaining:
                    continue
                remaining -= size
                if not _file(setting, row, since):
                    return
            if len(ready) > LIMIT:
                return
        with transaction.atomic():
            if not active_rule(setting, RULE):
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
                    '\n'.join(
                        filter(
                            None,
                            [
                                invoice_funds.summary(pending),
                                *(f'{row["invoice_number"]} · {row["reason"]}' for row in pending[:10]),
                            ],
                        )
                    ),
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
    brief='按原票单号或已核销凭证关联进项、销项发票，不催票，不付款',
    about='只关联未处理的原票。合同、采购单、分摊金额和可开收票额度必须吻合。可单独开启同单多票整组关联，或按已核销流水的完整数电票号追溯空备注发票。每轮至多 30 张。启用后接管催票规则的自动关联，催票邮件仍按原设置。可另选历史票和 AI 复核，AI 只建议，须财务确认。',
    actor_label='以谁的名义归单',
    roles=frozenset(FINANCE),
    run=run,
    options={
        'history': Option('包含启用前已登记的未关联发票', 'bool', False),
        'grouped': Option('同一单号分多张开票，合计与余额一致时整组关联', 'bool', False),
        'settled': Option('按已核销收付款及流水中的完整数电票号补关联', 'bool', False),
        'monthly': Option('按完整年月和已复核月度对账单关联进项票', 'bool', False),
        'assist': Option('每日用 AI 分析疑难票并生成核对卡', 'bool', False),
    },
)
