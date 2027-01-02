"""智能自动对账服务：银行流水 + 承兑汇票联合结算匹配（规则层）与 AI 辅助对账（AI 层 + 安全校验层）。

三层防线：
1. 规则确定层：bank_suggest / bill_suggest 单据规则 + 本模块「流水+承兑汇票联合结算」唯一精确匹配；
2. AI 辅助层：仅针对规则层未命中的待认领流水和待核销票据，识别简称/代付/背书主体、摘要语义消歧、部分收付款拆分及待对账指引；
3. 安全执行层：AI 结论全部经程序核对余额、方向、项目范围、账号一致性与已确认对账单约束，默认以建议清单供财务勾选批量确认，
   确认时 100% 走 banking / bills 原有事务加锁与校验写入，支持随时撤销；确认后的代付户名会被规则层自动学习。
"""

import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from itertools import combinations

from django.core import signing
from django.db import transaction
from django.db.models import Case, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Abs, Coalesce
from rest_framework.exceptions import APIException, ValidationError

from apps.core import ai
from apps.core.actions import perform
from apps.core.permissions import FINANCE, require_role

from ..models import (
    AcceptanceBill,
    BankMatch,
    BankRecord,
    CompanyExpense,
    Entry,
    Partner,
    Reconciliation,
)
from . import bank_suggest, banking, bill_suggest, bills, reconciliation
from .bank_suggest import AUTO_LIMIT, OPEN_PROJECTS, Context, _label, _memo, _order, _used, message, normalize
from .common import ZERO, identity, text
from .purchase_contract import fingerprint

COMBO_MAX_INSTRUMENTS = 6
COMBO_MAX_TARGETS = 8
COMBO_MAX_DAYS = 30
AI_DEFAULT_LIMIT = 15
AI_MAX_LIMIT = 30
AI_MAX_CANDIDATES = 60
AI_APPLY_MAX = 50
INCOMING_NON_OP = {
    BankMatch.NonOperatingKind.INTEREST,
    BankMatch.NonOperatingKind.LOAN,
    BankMatch.NonOperatingKind.PETTY_CASH,
    BankMatch.NonOperatingKind.STAFF_ADVANCE,
    BankMatch.NonOperatingKind.OTHER_MISC,
}
OUTGOING_NON_OP = {
    BankMatch.NonOperatingKind.BANK_FEE,
    BankMatch.NonOperatingKind.LOAN,
    BankMatch.NonOperatingKind.PETTY_CASH,
    BankMatch.NonOperatingKind.STAFF_ADVANCE,
    BankMatch.NonOperatingKind.OTHER_MISC,
}
NON_OP_LABELS = dict(BankMatch.NonOperatingKind.choices)

AI_RULES = """你是中国非标自动化制造企业的资深财务对账助手，负责为「规则引擎未能自动匹配」的银行流水和承兑汇票寻找最合理的应收/应付核销建议。

严格规则：
1. 只能从给定的候选清单里选择 target_id（应收款项 ID、已确认付款对账单 ID、未对账采购应付 ID 或公司费用 ID），绝对禁止编造不存在的 ID。
2. 收款（银行收入 / 承兑收票）只能选：
   - allocate（认领到销售应收 Entry，可 1 笔或多笔，支持全额或部分收款拆分）；
   - non_operating（仅限银行流水且未指定项目，如结息/备用金/借款归还）；
   - none（证据不足时必须选 none，绝不瞎猜）。
3. 付款（银行支出 / 承兑付票）只能选：
   - batch（核销已确认的付款对账单 Reconciliation，可 1 张或多张，支持部分核销）；
   - pending_reconciliation（金额/户名/摘要明显对应某未对账采购应付 Entry，但系统尚无已确认付款对账单，只作指引，不直接核销）；
   - company_expense（仅限银行支出且未指定项目，核销公司费用）；
   - non_operating（仅限银行支出且未指定项目，如手续费/贷款本息/备用金/员工往来）；
   - none（证据不足时必须选 none）。
4. 重点识别这些实务场景：
   - 户名简称、曾用名、母子公司/集团/法人或个人代付（结合对方户名、摘要、用途、附言、承兑出票人/收款人/备注判断真实客户或供应商）；
   - 摘要语义消歧（如“预付款/发货款/验收款/质保金/尾款”、项目简称、设备名、月份、合同号片段）；
   - 跨项目合并收付款，或部分收款/分批付款（按摘要指定款项或到期日由早到晚分配，总额不得超过流水/票据待匹配余额，单笔不得超过目标待结余额）。
5. 置信度标准：
   - high：主体关系明确（含代付/简称/出票人线索清晰）且金额精确匹配或摘要明确指明对应款项；
   - medium：有合理业务线索（如简称相似、按账期部分冲抵或存在小额尾差），需要财务复核；
   - low：线索较弱，仅供参考。
6. reason 必须简洁写明实际依据（引用原户名/摘要/出票人及对应单据号或项目名），warnings 写明风险点（如代付户名不同、部分核销留有余额、存在尾差等）。
"""

AI_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['results'],
    'properties': {
        'results': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': [
                    'item_key',
                    'kind',
                    'partner_id',
                    'allocations',
                    'non_operating_kind',
                    'confidence',
                    'match_type',
                    'reason',
                    'warnings',
                ],
                'properties': {
                    'item_key': {'type': 'string'},
                    'kind': {
                        'type': 'string',
                        'enum': [
                            'allocate',
                            'batch',
                            'company_expense',
                            'non_operating',
                            'pending_reconciliation',
                            'none',
                        ],
                    },
                    'partner_id': {'type': ['integer', 'null']},
                    'allocations': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'additionalProperties': False,
                            'required': ['target_id', 'amount'],
                            'properties': {
                                'target_id': {'type': 'integer'},
                                'amount': {'type': 'string'},
                            },
                        },
                    },
                    'non_operating_kind': {'type': 'string'},
                    'confidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
                    'match_type': {'type': 'string'},
                    'reason': {'type': 'string'},
                    'warnings': {'type': 'array', 'items': {'type': 'string'}},
                },
            },
        }
    },
}


def _dec(value):
    raw = str(value if value is not None else '').strip().replace(',', '')
    if not raw:
        return None
    try:
        parsed = Decimal(raw)
        if not parsed.is_finite() or parsed <= ZERO or parsed != parsed.quantize(Decimal('.01')):
            return None
        return parsed.quantize(Decimal('.01'))
    except (InvalidOperation, ValueError):
        return None


def _account_mismatch_doubt(bank, supplier):
    if not supplier:
        return ''
    paid, filed = (
        re.sub(r'[\s-]', '', str(value or ''))
        for value in ((bank.source or {}).get('counterparty_account'), supplier.bank_account)
    )
    if paid.isdigit() and filed.isdigit() and paid != filed:
        return f'实际付到尾号 {paid[-4:]} 的账号，「{supplier.name}」档案里是尾号 {filed[-4:]}，请核实是否付错'
    return ''


def _open_receivables(partner, project_id=None, ctx=None):
    entries = ctx.entries(partner, True) if ctx else list(bank_suggest._entries(partner, True))
    if project_id:
        entries = [entry for entry in entries if entry.project_id == project_id]
    rows = [(entry, entry.amount - entry.credit_amount - entry.net_paid) for entry in entries]
    return [(entry, bal) for entry, bal in rows if bal > ZERO]


def _open_reconciliations(partner, project_id=None, ctx=None):
    entries = ctx.entries(partner, False) if ctx else list(bank_suggest._entries(partner, False))
    if project_id:
        entries = [entry for entry in entries if entry.project_id == project_id]
    if not entries:
        return []
    rows = []
    for statement in (
        Reconciliation.objects.filter(
            status='confirmed',
            kind__in=['settlement', 'prepayment'],
            entry_id__in=[entry.pk for entry in entries],
        )
        .select_related('entry__project__sale', 'entry__purchase')
        .prefetch_related('payments')
        .order_by('pk')
    ):
        avail = statement.approved_amount - _used(statement)
        if avail > ZERO:
            rows.append((statement, avail))
    issues = reconciliation.settlement_issues(st for st, _ in rows)
    return [(st, avail) for st, avail in rows if st.pk not in issues]


def _unique_target_match(rows, total, incoming):
    """在一组未结应收或已确认付款对账单里查找总额精确等于 total 的唯一匹配集合。"""
    # 单笔恰好等于合计时，其他较小款项仍可能组成同额；项目、月份、原 PO 也不能优先掩盖另一组解。
    singles = [row for row in rows if row[1] == total]
    if len(singles) > 1:
        return None, '同额款项不唯一'
    sub = [row for row in rows if row[1] < total]
    available = sum((amount for _, amount in sub), ZERO)
    chosen = singles or None
    if available >= total:
        if available == total:
            if singles:
                return None, '单笔和多笔合计均可匹配'
            chosen = sub
        elif len(sub) > COMBO_MAX_TARGETS:
            return None, '候选数超过逐一核对范围'
        else:
            for size in range(2, len(sub) + 1):
                for subset in combinations(sub, size):
                    if sum((amount for _, amount in subset), ZERO) != total:
                        continue
                    if chosen:
                        return None, '存在多种等额组合'
                    chosen = list(subset)
    if not chosen:
        return None, ''
    if singles:
        return singles, '单笔款项'

    groups = {}
    if incoming:
        by_project = defaultdict(list)
        for row in rows:
            by_project[row[0].project_id].append(row)
        for proj_rows in by_project.values():
            if len(proj_rows) >= 2 and sum((amt for _, amt in proj_rows), ZERO) == total:
                groups.setdefault(frozenset(r[0].pk for r in proj_rows), ('同一项目全部未结应收合计', proj_rows))
        if len(rows) >= 2 and sum((amt for _, amt in rows), ZERO) == total:
            groups.setdefault(frozenset(r[0].pk for r in rows), ('全部未结应收合计', rows))
    else:
        months, by_po = defaultdict(list), defaultdict(list)
        for row in rows:
            if row[0].settlement_month:
                months[row[0].settlement_month].append(row)
            po = getattr(row[0].entry.purchase, 'original_po', '') if row[0].entry.purchase_id else ''
            if po:
                by_po[po].append(row)
        for po, po_rows in by_po.items():
            if len(po_rows) >= 2 and sum((amt for _, amt in po_rows), ZERO) == total:
                groups.setdefault(frozenset(r[0].pk for r in po_rows), (f'原 PO {po} 合计', po_rows))
        for month, m_rows in months.items():
            if len(m_rows) >= 2 and sum((amt for _, amt in m_rows), ZERO) == total:
                groups.setdefault(frozenset(r[0].pk for r in m_rows), (f'{month} 月结合计', m_rows))
        if len(rows) >= 2 and sum((amt for _, amt in rows), ZERO) == total:
            groups.setdefault(frozenset(r[0].pk for r in rows), ('全部未付对账单合计', rows))

    description = groups.get(frozenset(row[0].pk for row in chosen))
    return chosen, description[0] if description else '唯一组合合计'


def _allocate_sources_to_targets(sources, targets):
    """把多笔资金工具（银行流水/承兑汇票）分配到多笔目标（应收/对账单），先配精确相等项再顺序拆分。"""
    src_left = [[src, src['amount']] for src in sources]
    tgt_left = [[tgt, tgt['amount']] for tgt in targets]
    plan = []

    # 1. 先配对金额正好相等的一对一（减少不必要的拆笔）
    for s in src_left:
        if s[1] <= ZERO:
            continue
        for t in tgt_left:
            if t[1] == s[1] and t[1] > ZERO:
                plan.append((s[0], t[0], s[1]))
                s[1] = ZERO
                t[1] = ZERO
                break

    # 2. 剩余金额按顺序填满
    ti = 0
    for s in src_left:
        while s[1] > ZERO and ti < len(tgt_left):
            t = tgt_left[ti]
            if t[1] <= ZERO:
                ti += 1
                continue
            take = min(s[1], t[1])
            plan.append((s[0], t[0], take))
            s[1] -= take
            t[1] -= take
            if t[1] <= ZERO:
                ti += 1
    return plan


def _combo_key(bundle, matched_targets, incoming):
    # 同额改户、改项目或换单后让旧卡片和旧预览失效。原始账号、票号不返回客户端。
    sources = sorted(
        (
            item['kind'],
            item['id'],
            item['amount'],
            item['date'],
            item['project_id'],
            item['counterparty'],
            item['obj'].updated_at,
        )
        for item in bundle
    )
    targets = sorted((obj.pk, amount, obj.updated_at) for obj, amount in matched_targets)
    return 'combo:' + fingerprint([incoming, sources, targets])[:24]


def combo_candidates(project_id=None, limit=AUTO_LIMIT):
    """计算银行流水 + 承兑汇票联合结算匹配（同往来单位、30 天内、各至少 1 笔，总额唯一相等）。"""
    ctx = Context()
    bank_base = (
        banking.with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False))
        .filter(net_remaining__gt=0)
        .exclude(bank_suggest.by_hand())
    )
    bill_base = (
        bills.with_remaining(AcceptanceBill.objects.filter(void_reason=''))
        .filter(net_remaining__gt=0)
        .exclude(bill_suggest.by_hand())
    )
    if project_id:
        bank_base = bank_base.filter(project_id=project_id)
        bill_base = bill_base.filter(project_id=project_id)

    grouped = defaultdict(lambda: {'banks': [], 'bills': [], 'partner': None})

    bank_rows = list(bank_base.order_by('date', 'pk')[: limit + 1])
    bill_rows = list(bill_base.order_by('trade_date', 'pk')[: limit + 1]) if bank_rows else []
    if not bill_rows:
        return {'ready_count': 0, 'doubt_count': 0, 'ready': [], 'doubt': []}
    incomplete = len(bank_rows) > limit or len(bill_rows) > limit
    ctx.prepare_payments(bank_rows)
    registered_bills = bill_suggest.prepare_payments(bill_rows)
    for bank in bank_rows[:limit]:
        # 流水号或票号对应已登记款项，即使金额不符，也不得改走组合核销再次记账。
        if ctx.registered(bank):
            continue
        single = bank_suggest.suggest(bank, ctx)
        if single and single.get('action') and single.get('sure'):
            continue
        partner, basis = ctx.partner(bank)
        if partner is None:
            continue
        key = (partner.pk, bank.amount > ZERO)
        grouped[key]['partner'] = partner
        grouped[key]['banks'].append((bank, bank.net_remaining, basis))

    for bill in bill_rows[:limit]:
        if registered_bills[bill.pk]:
            continue
        single = bill_suggest.suggest(bill, ctx, prepared=registered_bills)
        if single and single.get('action') and single.get('sure'):
            continue
        incoming = bill.direction == AcceptanceBill.Direction.IN
        partner, basis = ctx.partner_for(bill.counterparty, incoming)
        if partner is None:
            continue
        key = (partner.pk, incoming)
        grouped[key]['partner'] = partner
        grouped[key]['bills'].append((bill, bill.net_remaining, basis))

    ready, doubt = [], []
    for (_, incoming), bucket in grouped.items():
        if not bucket['banks'] or not bucket['bills']:
            continue
        partner = bucket['partner']
        instruments = [
            {
                'kind': 'bank',
                'id': b.pk,
                'obj': b,
                'date': b.date,
                'amount': rem,
                'project_id': b.project_id,
                'counterparty': b.counterparty,
                'basis': basis,
                'label': f'银行流水 {b.date} ¥{rem:.2f}',
            }
            for b, rem, basis in bucket['banks']
        ] + [
            {
                'kind': 'bill',
                'id': bl.pk,
                'obj': bl,
                'date': bl.trade_date,
                'amount': rem,
                'project_id': bl.project_id,
                'counterparty': bl.counterparty,
                'basis': basis,
                'label': f'{bl.get_bill_type_display()} {bl.trade_date} ¥{rem:.2f}',
            }
            for bl, rem, basis in bucket['bills']
        ]
        truncated = incomplete or len(instruments) > COMBO_MAX_INSTRUMENTS
        if len(instruments) > 12:
            instruments = instruments[:12]

        all_targets = (
            _open_receivables(partner, project_id=project_id, ctx=ctx)
            if incoming
            else _open_reconciliations(partner, project_id=project_id, ctx=ctx)
        )
        if not all_targets:
            continue

        matches, unclear = [], set()
        max_size = min(COMBO_MAX_INSTRUMENTS, len(instruments))
        for size in range(2, max_size + 1):
            for bundle in combinations(instruments, size):
                kinds = {item['kind'] for item in bundle}
                if kinds != {'bank', 'bill'}:
                    continue
                dates = [item['date'] for item in bundle]
                if (max(dates) - min(dates)).days > COMBO_MAX_DAYS:
                    continue
                fixed_projects = {item['project_id'] for item in bundle if item['project_id']}
                if len(fixed_projects) > 1:
                    continue
                scoped_project = next(iter(fixed_projects), project_id)
                scoped_targets = (
                    [row for row in all_targets if row[0].project_id == scoped_project]
                    if incoming and scoped_project
                    else [row for row in all_targets if row[0].entry.project_id == scoped_project]
                    if (not incoming and scoped_project)
                    else all_targets
                )
                if not scoped_targets:
                    continue
                total = sum((item['amount'] for item in bundle), ZERO)
                matched_targets, match_desc = _unique_target_match(scoped_targets, total, incoming)
                if not matched_targets and match_desc:
                    unclear.update((item['kind'], item['id']) for item in bundle)
                if (
                    matched_targets
                    and not incoming
                    and len({st.entry_id for st, _ in matched_targets}) < len(matched_targets)
                ):
                    continue
                if matched_targets:
                    matches.append((bundle, matched_targets, match_desc, total))

        if not matches:
            continue

        # 检查工具和目标是否存在重叠冲突：有冲突的组合不作为确定组合自动执行
        inst_freq = defaultdict(int)
        tgt_freq = defaultdict(int)
        for bundle, matched_targets, _, _ in matches:
            for item in bundle:
                inst_freq[(item['kind'], item['id'])] += 1
            for obj, _ in matched_targets:
                tgt_freq[obj.pk] += 1

        for bundle, matched_targets, match_desc, total in matches:
            overlapping = any(inst_freq[(item['kind'], item['id'])] > 1 for item in bundle) or any(
                tgt_freq[obj.pk] > 1 for obj, _ in matched_targets
            )
            doubts = []
            if truncated:
                doubts.append('流水或票据超过联合核对范围，无法排除其他组合')
            if overlapping or any((item['kind'], item['id']) in unclear for item in bundle):
                doubts.append('存在多种流水与票据组合方式，请人工核对')
            if not incoming:
                early = bank_suggest.early_payment(
                    [st for st, _ in matched_targets], min(item['date'] for item in bundle)
                )
                if early:
                    doubts.append(early)
                for item in bundle:
                    if item['kind'] == 'bank':
                        acc_doubt = _account_mismatch_doubt(item['obj'], partner)
                        if acc_doubt:
                            doubts.append(acc_doubt)

            sources_payload = [
                {
                    'kind': item['kind'],
                    'id': item['id'],
                    'date': item['date'].isoformat(),
                    'counterparty': item['counterparty'],
                    'amount': f'{item["amount"]:.2f}',
                    'label': item['label'],
                }
                for item in bundle
            ]
            targets_payload = (
                [
                    {
                        'kind': 'entry',
                        'id': obj.pk,
                        'amount': f'{amt:.2f}',
                        'label': f'{_label(obj.project)}{_order(obj)} · {obj.title}',
                    }
                    for obj, amt in matched_targets
                ]
                if incoming
                else [
                    {
                        'kind': 'reconciliation',
                        'id': obj.pk,
                        'amount': f'{amt:.2f}',
                        'label': f'{_label(obj.entry.project)}{_order(obj.entry)} · 对账单 {obj.code}',
                    }
                    for obj, amt in matched_targets
                ]
            )
            ckey = _combo_key(bundle, matched_targets, incoming)
            src_summary = ' + '.join(item['label'] for item in bundle)
            tgt_summary = '、'.join(t['label'] for t in targets_payload[:3]) + (
                f' 等 {len(targets_payload)} 笔' if len(targets_payload) > 3 else ''
            )
            record = {
                'key': ckey,
                'direction': 'in' if incoming else 'out',
                'partner_id': partner.pk,
                'partner_name': partner.name,
                'total': f'{total:.2f}',
                'sources': sources_payload,
                'targets': targets_payload,
                'label': f'联合结算（{src_summary}）→ {tgt_summary}',
                'basis': f'同一{"客户" if incoming else "供应商"}「{partner.name}」的银行流水与承兑汇票合计 ¥{total:.2f}，与{match_desc}精确相等',
                'sure': not doubts,
                'doubt': '；'.join(doubts),
            }
            if record['sure']:
                ready.append(record)
            else:
                doubt.append(record)

    return {
        'ready_count': len(ready),
        'doubt_count': len(doubt),
        'ready': ready[:30],
        'doubt': doubt[:20],
    }


def _execute_combo(actor, key, combo, reason):
    """在单一数据库事务内把一组银行流水 + 承兑汇票原子核销到对应应收或已确认应付对账单。"""
    incoming = combo['direction'] == 'in'
    sources = [{**s, 'amount': Decimal(s['amount'])} for s in combo['sources']]
    targets = [{**t, 'amount': Decimal(t['amount'])} for t in combo['targets']]
    allocations = _allocate_sources_to_targets(sources, targets)
    created_bank_matches, created_bill_matches = [], []

    with transaction.atomic():
        if incoming:
            for idx, (src, tgt, slice_amt) in enumerate(allocations):
                sub_key = hashlib.sha256(f'{key}:combo:{combo["key"]}:{idx}'.encode()).hexdigest()
                body = {'entry': tgt['id'], 'amount': f'{slice_amt:.2f}', 'reason': reason}
                if src['kind'] == 'bank':
                    res = banking.match(actor, f'combo-bank:{sub_key}', src['id'], body, allocate=True)
                    created_bank_matches.append(res['id'])
                else:
                    res = bills.match(actor, f'combo-bill:{sub_key}', src['id'], body, allocate=True)
                    created_bill_matches.append(res['id'])
        else:
            by_source = defaultdict(list)
            for src, tgt, slice_amt in allocations:
                by_source[(src['kind'], src['id'])].append({'reconciliation': tgt['id'], 'amount': f'{slice_amt:.2f}'})
            for idx, ((skind, sid), items) in enumerate(by_source.items()):
                sub_key = hashlib.sha256(f'{key}:combo:{combo["key"]}:{idx}'.encode()).hexdigest()
                if skind == 'bank':
                    res = banking.batch_match(actor, f'combo-bank:{sub_key}', sid, {'items': items, 'reason': reason})
                    created_bank_matches.extend(res['matches'])
                else:
                    res = bills.batch_match(actor, f'combo-bill:{sub_key}', sid, {'items': items, 'reason': reason})
                    created_bill_matches.extend(res['matches'])
    return {'bank_matches': created_bank_matches, 'bill_matches': created_bill_matches}


def apply_combos(actor, key, data):
    """执行确定的「银行流水 + 承兑汇票」联合结算核销（每次按最新数据重算核对）。"""
    require_role(actor, FINANCE)
    payload = data or {}
    if not isinstance(payload, dict) or set(payload) - {'keys', 'project', 'reason'}:
        raise ValidationError('请提交有效的联合结算核销参数。')
    project_id = identity(payload['project'], 'project') if payload.get('project') else None
    reason = text(payload, 'reason', default='') or '银行流水与承兑汇票联合结算核销'
    requested = payload.get('keys')
    if requested is not None:
        if not isinstance(requested, list) or not 1 <= len(requested) <= 30:
            raise ValidationError({'keys': '请选择 1 至 30 组联合结算。'})
        requested = list(dict.fromkeys(str(k) for k in requested))

    live = combo_candidates(project_id=project_id)
    ready_map = {row['key']: row for row in live['ready']}
    target_keys = requested if requested is not None else list(ready_map.keys())
    done, failed = [], []
    for ckey in target_keys:
        combo = ready_map.get(ckey)
        if not combo:
            failed.append({'key': ckey, 'reason': '该联合结算组合状态已变化或不再唯一，请刷新后核对。'})
            continue
        try:
            result = _execute_combo(actor, key, combo, f'{reason}：{combo["basis"]}'[:500])
            done.append({'key': ckey, 'label': combo['label'], **result})
        except APIException as exc:
            failed.append({'key': ckey, 'reason': message(exc.detail)})
    return {'count': len(done), 'done': done, 'failed': failed}


def overview(project_id=None):
    """统一返回三层对账总览：规则确定项、疑点项、待对账指引、联合结算与待 AI 分析数量。"""
    bank_preview = bank_suggest.auto_preview(project_id=project_id, include_extras=False)
    bill_preview = bill_suggest.auto_preview(project_id=project_id, include_extras=False)
    combos = combo_candidates(project_id=project_id)
    combo_bank_ids = {s['id'] for c in combos['ready'] for s in c['sources'] if s['kind'] == 'bank'}
    combo_bill_ids = {s['id'] for c in combos['ready'] for s in c['sources'] if s['kind'] == 'bill'}
    bank_unmatched = max(0, bank_preview['unmatched_count'] - len(combo_bank_ids))
    bill_unmatched = max(0, bill_preview['unmatched_count'] - len(combo_bill_ids))
    return {
        'ai': ai.status(),
        'bank': bank_preview,
        'bills': bill_preview,
        'combos': combos,
        'unmatched_counts': {'bank': bank_unmatched, 'bills': bill_unmatched, 'total': bank_unmatched + bill_unmatched},
    }


def _build_ai_candidates(items, project_id=None):
    """按待分析流水/票据的方向收集候选业务单据，严格限制数量以保证 AI 精度与低成本。"""
    need_in = any(item['incoming'] for item in items)
    need_out = any(not item['incoming'] for item in items)
    need_expense = any((not item['incoming']) and item['kind'] == 'bank' and not item['project_id'] for item in items)

    receivables = {}
    reconciliations = {}
    open_payables = {}
    expenses = {}
    partner_ids = set()

    def priority(incoming, party_field, project_field, amount_field):
        sources = [item for item in items if item['incoming'] == incoming]
        names = {item['counterparty'] for item in sources if item.get('counterparty')}
        projects = {item['project_id'] for item in sources if item.get('project_id')}
        amounts = {item['remaining'] for item in sources if item.get('remaining') is not None}
        direct = Q(**{party_field + '__in': names})
        project = Q(**{project_field + '__in': projects})
        amount = Q(**{amount_field + '__in': amounts})
        return Case(
            When((direct | project) & amount, then=0),
            When(project, then=1),
            When(direct, then=2),
            When(amount, then=3),
            default=4,
        )

    if need_in:
        qs = (
            Entry.objects.filter(kind='receivable', cancelled=False, project__status__in=OPEN_PROJECTS)
            .annotate(
                net_paid=Coalesce(
                    Sum('payments__amount'), Value(0), output_field=DecimalField(max_digits=18, decimal_places=2)
                )
            )
            .exclude(amount=F('credit_amount') + F('net_paid'))
            .select_related('project__customer', 'project__sale')
            .order_by('due_date', 'pk')
        )
        if project_id:
            qs = qs.filter(project_id=project_id)
        qs = (
            qs.annotate(available=F('amount') - F('credit_amount') - F('net_paid'))
            .filter(available__gt=0)
            .order_by(priority(True, 'project__customer__name', 'project_id', 'available'), 'due_date', 'pk')
        )
        for entry in qs[:AI_MAX_CANDIDATES]:
            bal = entry.amount - entry.credit_amount - entry.net_paid
            if bal <= ZERO:
                continue
            receivables[entry.pk] = (entry, bal)
            if entry.project.customer_id:
                partner_ids.add(entry.project.customer_id)

    if need_out:
        rec_qs = (
            Reconciliation.objects.filter(
                status='confirmed',
                kind__in=['settlement', 'prepayment'],
                entry__cancelled=False,
                entry__project__status__in=OPEN_PROJECTS,
            )
            .select_related('entry__project', 'entry__purchase__supplier')
            .prefetch_related('payments')
            .order_by('pk')
        )
        if project_id:
            rec_qs = rec_qs.filter(entry__project_id=project_id)
        # 先排除已经核完的账单。冲销不能恢复旧的付款授权，沿用 used 的原始付款口径。
        rec_qs = (
            rec_qs.annotate(
                available=F('approved_amount')
                - Coalesce(Sum(Abs('payments__amount'), filter=Q(payments__reversal_of__isnull=True)), ZERO)
            )
            .filter(available__gt=0)
            .order_by(priority(False, 'entry__purchase__supplier__name', 'entry__project_id', 'available'), 'pk')
        )
        open_rows = [(st, st.approved_amount - _used(st)) for st in rec_qs[:AI_MAX_CANDIDATES]]
        issues = reconciliation.settlement_issues(st for st, avail in open_rows if avail > ZERO)
        for st, avail in open_rows:
            if avail <= ZERO or st.pk in issues:
                continue
            reconciliations[st.pk] = (st, avail)
            if st.entry.purchase_id and st.entry.purchase.supplier_id:
                partner_ids.add(st.entry.purchase.supplier_id)

        pay_qs = (
            Entry.objects.filter(
                kind='payable', cancelled=False, purchase__isnull=False, project__status__in=OPEN_PROJECTS
            )
            .annotate(
                net_paid=Coalesce(
                    Sum('payments__amount'), Value(0), output_field=DecimalField(max_digits=18, decimal_places=2)
                )
            )
            .exclude(amount=F('credit_amount') + F('net_paid'))
            .select_related('project', 'purchase__supplier')
            .order_by('due_date', 'pk')
        )
        if project_id:
            pay_qs = pay_qs.filter(project_id=project_id)
        reconciled_entry_ids = {st.entry_id for st, _ in reconciliations.values()}
        pay_qs = (
            pay_qs.exclude(pk__in=reconciled_entry_ids)
            .annotate(available=F('amount') - F('credit_amount') - F('net_paid'))
            .filter(available__gt=0)
            .order_by(priority(False, 'purchase__supplier__name', 'project_id', 'available'), 'due_date', 'pk')
        )
        for entry in pay_qs[:AI_MAX_CANDIDATES]:
            bal = entry.amount - entry.credit_amount - entry.net_paid
            if bal <= ZERO or entry.pk in reconciled_entry_ids:
                continue
            open_payables[entry.pk] = (entry, bal)
            if entry.purchase_id and entry.purchase.supplier_id:
                partner_ids.add(entry.purchase.supplier_id)

    if need_expense:
        exp_qs = (
            CompanyExpense.objects.filter(cancelled=False)
            .annotate(
                matched=Coalesce(
                    Sum('bank_matches__amount'), Value(0), output_field=DecimalField(max_digits=18, decimal_places=2)
                )
            )
            .order_by('-date', '-pk')
        )
        exp_qs = exp_qs.filter(amount__gt=F('matched')).order_by(
            Case(When(payee__in={it['counterparty'] for it in items if not it['incoming']}, then=0), default=1),
            '-date',
            '-pk',
        )
        for exp in exp_qs[:40]:
            unmatched = exp.amount - exp.matched
            if unmatched > ZERO:
                expenses[exp.pk] = (exp, unmatched)

    partners = {
        p.pk: p
        for p in Partner.objects.filter(pk__in=partner_ids, is_active=True).only('pk', 'name', 'kind', 'bank_account')
    }
    return {
        'receivables': receivables,
        'reconciliations': reconciliations,
        'open_payables': open_payables,
        'expenses': expenses,
        'partners': partners,
    }


def _validate_ai_row(row, source_map, candidates):
    """第三层安全硬校验：过滤幻觉 ID、校验方向/金额/余额/项目/账号，禁止超额或越权建议。"""
    src = source_map.get(row.get('item_key', ''))
    if not src:
        return None
    kind = row.get('kind') or 'none'
    if kind == 'none':
        return None
    allocations = row.get('allocations', [])
    if not isinstance(allocations, list) or any(
        not isinstance(item, dict) or type(item.get('target_id')) is not int or item['target_id'] <= 0
        for item in allocations
    ):
        return None

    incoming = src['incoming']
    remaining = src['remaining']
    is_bank = src['kind'] == 'bank'
    confidence = row.get('confidence') if row.get('confidence') in {'high', 'medium', 'low'} else 'low'
    match_type = (row.get('match_type') or '').strip()[:30] or 'AI 语义匹配'
    reason_text = (row.get('reason') or '').strip()[:300] or 'AI 根据户名、摘要与未结款项特征综合匹配'
    warnings = [str(w).strip()[:160] for w in (row.get('warnings') or []) if str(w).strip()][:5]

    base = {
        'key': f'ai:{src["key"]}',
        'source_kind': src['kind'],
        'source_id': src['id'],
        'date': src['date'],
        'counterparty': src['counterparty'],
        'amount': f'{src["signed_amount"]:.2f}',
        'remaining': f'{remaining:.2f}',
        'direction': 'in' if incoming else 'out',
        'confidence': confidence,
        'match_type': match_type,
        'reason': reason_text,
        'warnings': warnings,
        'source': 'ai',
        'sure': False,
        'is_partial': False,
        'executable': True,
        'guidance_link': '',
    }

    if kind == 'non_operating':
        if not is_bank or src['project_id']:
            return None
        non_op = row.get('non_operating_kind') or ''
        allowed = INCOMING_NON_OP if incoming else OUTGOING_NON_OP
        if non_op not in allowed:
            return None
        return {
            **base,
            'action': 'non_operating',
            'amount_to_apply': f'{remaining:.2f}',
            'kind': non_op,
            'target': None,
            'items': [],
            'label': f'非经营往来核销：{NON_OP_LABELS[non_op]} · ¥{remaining:.2f}',
            'default_checked': confidence == 'high' and not warnings,
        }

    if kind == 'company_expense':
        if not is_bank or incoming or src['project_id']:
            return None
        allocs = row.get('allocations') or []
        if len(allocs) != 1:
            return None
        exp_pair = candidates['expenses'].get(allocs[0].get('target_id'))
        amt = _dec(allocs[0].get('amount'))
        if not exp_pair or amt is None or amt > remaining or amt > exp_pair[1]:
            return None
        exp, _ = exp_pair
        if warning := bank_suggest.expense_warning(src['obj'], exp, amt, bank_suggest.Context()):
            warnings.append(warning)
        if amt < remaining:
            base['is_partial'] = True
            warnings.append(f'部分核销 ¥{amt:.2f}，该流水仍余 ¥{remaining - amt:.2f} 待处理')
        return {
            **base,
            'action': 'company_expense',
            'target': exp.pk,
            'amount_to_apply': f'{amt:.2f}',
            'items': [],
            'label': f'核销公司费用：{exp.title} · ¥{amt:.2f}',
            'warnings': warnings,
            'default_checked': confidence == 'high' and not warnings,
        }

    if kind == 'pending_reconciliation':
        if incoming:
            return None
        allocs = row.get('allocations') or []
        matched = []
        for a in allocs:
            pair = candidates['open_payables'].get(a.get('target_id'))
            if pair and (not src['project_id'] or pair[0].project_id == src['project_id']):
                matched.append(pair[0])
        if not matched:
            return None
        codes = '、'.join(e.purchase.code for e in matched[:4])
        any_monthly = any(getattr(e.purchase, 'monthly_settled', False) for e in matched)
        guidance_link = '/purchases?section=monthly' if any_monthly else '/finance?section=entries'
        step = '请先在供应商月度对账确认后再核销' if any_monthly else '请先生成并确认付款对账单后再核销'
        return {
            **base,
            'action': 'pending_reconciliation',
            'executable': False,
            'guidance_link': guidance_link,
            'target': None,
            'items': [],
            'label': f'疑似对应未对账应付 {codes}（{step}）',
            'warnings': warnings,
            'default_checked': False,
        }

    if kind == 'allocate':
        if not incoming:
            return None
        allocs = row.get('allocations') or []
        if not allocs or len(allocs) > 20:
            return None
        validated_items, total_alloc, seen_ids, customers = [], ZERO, set(), set()
        for a in allocs:
            tid = a.get('target_id')
            amt = _dec(a.get('amount'))
            pair = candidates['receivables'].get(tid)
            if not pair or tid in seen_ids or amt is None:
                return None
            entry, avail = pair
            if src['project_id'] and entry.project_id != src['project_id']:
                return None
            if amt > avail:
                return None
            seen_ids.add(tid)
            total_alloc += amt
            if entry.project.customer_id:
                customers.add(entry.project.customer_name)
            validated_items.append(
                {
                    'entry': entry.pk,
                    'amount': f'{amt:.2f}',
                    'label': f'{_label(entry.project)}{_order(entry)} · {entry.title}',
                }
            )
        if total_alloc <= ZERO or total_alloc > remaining:
            return None
        if total_alloc < remaining:
            base['is_partial'] = True
            warnings.append(f'本次认领 ¥{total_alloc:.2f}，流水/票据仍余 ¥{remaining - total_alloc:.2f} 待后续处理')
        if customers and normalize(src['counterparty']) not in {normalize(c) for c in customers}:
            warnings.append(f'对方户名与客户名称「{"、".join(sorted(customers))}」不同，请确认代付或简称关系')
        summary = '、'.join(it['label'] for it in validated_items[:3]) + (
            f' 等 {len(validated_items)} 笔' if len(validated_items) > 3 else ''
        )
        return {
            **base,
            'action': 'allocate',
            'target': validated_items[0]['entry'] if len(validated_items) == 1 else None,
            'items': validated_items,
            'label': f'认领到应收 ¥{total_alloc:.2f}：{summary}',
            'warnings': warnings,
            'default_checked': confidence == 'high' and not warnings,
        }

    if kind == 'batch':
        if incoming:
            return None
        allocs = row.get('allocations') or []
        if not allocs or len(allocs) > 20:
            return None
        validated_items, total_alloc, seen_ids, suppliers = [], ZERO, set(), {}
        payable_targets = {}
        for a in allocs:
            tid = a.get('target_id')
            amt = _dec(a.get('amount'))
            pair = candidates['reconciliations'].get(tid)
            if not pair or tid in seen_ids or amt is None:
                return None
            st, avail = pair
            if st.entry_id in payable_targets:
                return None
            payable_targets[st.entry_id] = st
            if src['project_id'] and st.entry.project_id != src['project_id']:
                return None
            if amt > avail:
                return None
            seen_ids.add(tid)
            total_alloc += amt
            if st.entry.purchase_id and st.entry.purchase.supplier_id:
                suppliers[st.entry.purchase.supplier_id] = st.entry.purchase.supplier
            validated_items.append(
                {
                    'reconciliation': st.pk,
                    'amount': f'{amt:.2f}',
                    'label': f'{_label(st.entry.project)}{_order(st.entry)} · 对账单 {st.code}',
                }
            )
        if total_alloc <= ZERO or total_alloc > remaining:
            return None
        if total_alloc < remaining:
            base['is_partial'] = True
            warnings.append(f'本次核销 ¥{total_alloc:.2f}，流水/票据仍余 ¥{remaining - total_alloc:.2f} 待后续处理')
        paid_on = src['obj'].date if is_bank else src['obj'].trade_date
        if early := bank_suggest.early_payment(payable_targets.values(), paid_on):
            warnings.append(early)
            if confidence == 'high':
                confidence = 'medium'
        if is_bank:
            for supplier in suppliers.values():
                acc_doubt = _account_mismatch_doubt(src['obj'], supplier)
                if acc_doubt:
                    warnings.append(acc_doubt)
                    if confidence == 'high':
                        confidence = 'medium'
        if suppliers and normalize(src['counterparty']) not in {normalize(s.name) for s in suppliers.values()}:
            warnings.append(
                f'对方户名与供应商名称「{"、".join(sorted(s.name for s in suppliers.values()))}」不同，请确认收款主体'
            )
        summary = '、'.join(it['label'] for it in validated_items[:3]) + (
            f' 等 {len(validated_items)} 张' if len(validated_items) > 3 else ''
        )
        return {
            **base,
            'confidence': confidence,
            'action': 'batch',
            'target': validated_items[0]['reconciliation'] if len(validated_items) == 1 else None,
            'items': validated_items,
            'label': f'核销已确认对账单 ¥{total_alloc:.2f}：{summary}',
            'warnings': warnings,
            'default_checked': confidence == 'high' and not warnings,
        }

    return None


def _claims(row):
    """同一额度的稳定键。确认请求的金额与余额仍由原交易服务在锁内校验。"""
    action = row.get('action')
    if action == 'company_expense':
        yield ('expenses', identity(row.get('target'), 'target')), row.get('amount_to_apply')
    elif action in ('allocate', 'batch'):
        group, field = ('receivables', 'entry') if action == 'allocate' else ('reconciliations', 'reconciliation')
        if not isinstance(row.get('items'), list):
            raise ValidationError('核销明细格式无效。')
        for part in row['items']:
            if not isinstance(part, dict):
                raise ValidationError('核销明细格式无效。')
            yield (group, identity(part.get(field), field)), part.get('amount')


def _check_shared_balances(rows, candidates):
    totals = defaultdict(Decimal)
    for row in rows:
        for target, amount in _claims(row):
            totals[target] += Decimal(amount)
    for row in rows:
        for target, _ in _claims(row):
            group, pk = target
            available = candidates[group][pk][1]
            if totals[target] <= available:
                continue
            row.update(executable=False, default_checked=False, confidence='low')
            row['label'] = '本批共用额度不足，请核对原单。' + row['label']
            row['warnings'].append(f'多笔资金合计使用 ¥{totals[target]:.2f}，同一目标仅余 ¥{available:.2f}。')
            break


def _pending_page(actor, scope, project_id, limit, token, *, since=None, skipped=None):
    """两类来源分别按主键向前推进。续查只记录位置，每页仍从本人可办的有效记录重算。"""
    identity_scope = [actor.pk, scope, project_id]
    positions = {kind: None for kind in ('bank', 'bill') if scope == 'both' or scope.startswith(kind)}
    turn = 'bank'
    salt = 'erp.reconcile.page.v1'
    if token:
        try:
            if not isinstance(token, str) or len(token) > 1024:
                raise signing.BadSignature()
            owner, positions, turn = signing.loads(token, salt=salt, max_age=3600)
            if owner != identity_scope:
                raise signing.BadSignature()
        except signing.BadSignature as exc:
            raise ValidationError('续查范围已变化或已过期，请重新开始智能对账。') from exc

    ctx = Context()
    combos = combo_candidates(project_id=project_id)
    excluded = {(src['kind'], src['id']) for combo in combos['ready'] for src in combo['sources']}
    pages = {}
    for kind, before in positions.items():
        if kind == 'bank':
            query = banking.with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False)).exclude(
                bank_suggest.by_hand()
            )
        else:
            query = bills.with_remaining(AcceptanceBill.objects.filter(void_reason='')).exclude(bill_suggest.by_hand())
        if since:
            query = query.filter(created_at__gte=since)
        if skipped:
            query = query.exclude(pk__in=skipped.get(kind, ()))
        if before:
            query = query.filter(pk__lt=before)
        if project_id:
            query = query.filter(project_id=project_id)
        pages[kind] = list(query.filter(net_remaining__gt=0).order_by('-pk')[: AUTO_LIMIT + 1])
    ctx.prepare_payments(pages.get('bank', []))
    prepared = bill_suggest.prepare_payments(pages.get('bill', []))
    items, held = [], 0
    counts = {kind: 0 for kind in pages}
    while pages and len(items) < limit:
        kind = turn if turn in pages else next(iter(pages))
        turn = 'bill' if kind == 'bank' else 'bank'
        rows, index = pages[kind], counts[kind]
        if index == len(rows) or index == AUTO_LIMIT:
            del pages[kind]
            if index == len(rows):
                del positions[kind]
            continue
        source = rows[index]
        counts[kind] += 1
        positions[kind] = source.pk
        if index + 1 == len(rows):
            del positions[kind]
            del pages[kind]
        if (kind, source.pk) in excluded:
            continue
        bank = kind == 'bank'
        found = bank_suggest.suggest(source, ctx) if bank else bill_suggest.suggest(source, ctx, prepared=prepared)
        if found and found.get('action') and found.get('sure'):
            continue
        registered = ctx.registered(source) if bank else prepared[source.pk]
        if registered:
            held += 1
            continue
        incoming = source.amount > ZERO if bank else source.direction == AcceptanceBill.Direction.IN
        items.append(
            {
                'key': f'{kind}:{source.pk}',
                'kind': kind,
                'id': source.pk,
                'obj': source,
                'incoming': incoming,
                'date': (source.date if bank else source.trade_date).isoformat(),
                'signed_amount': abs(source.amount) if incoming else -abs(source.amount),
                'remaining': source.net_remaining,
                'counterparty': source.counterparty,
                'project_id': source.project_id,
                'memo': _memo(source) if bank else f'{source.business_type} {source.note}'.strip(),
                'extra': {'对方账号': (source.source or {}).get('counterparty_account', '')}
                if bank
                else {
                    '票据种类': source.get_bill_type_display(),
                    '出票人': source.drawer,
                    '承兑人': source.acceptor,
                    '收款人': source.payee,
                },
            }
        )
    token = signing.dumps([identity_scope, positions, turn], salt=salt) if positions else ''
    return items, token, held


def ai_analyze(actor, data=None, *, since=None, skipped=None, before_send=None):
    """对规则层未命中的银行流水和承兑汇票调用 AI 进行辅助对账，并对输出做全量安全校验。"""
    from .ask_data import current_reader

    actor = current_reader(actor)
    require_role(actor, FINANCE)
    payload = data or {}
    if not isinstance(payload, dict) or set(payload) - {'project', 'scope', 'limit', 'cursor'}:
        raise ValidationError('请提交有效的 AI 对账分析参数。')
    scope = payload.get('scope') or 'both'
    if not isinstance(scope, str) or scope not in {'both', 'bank', 'bills'}:
        raise ValidationError({'scope': 'scope 仅支持 both、bank 或 bills。'})
    project_id = identity(payload['project'], 'project') if payload.get('project') else None
    raw_limit = payload.get('limit', AI_DEFAULT_LIMIT)
    if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or not 1 <= raw_limit <= AI_MAX_LIMIT:
        raise ValidationError({'limit': f'单次 AI 分析条数须为 1 至 {AI_MAX_LIMIT} 的整数。'})

    status = ai.status()
    if not status['ready']:
        return {
            'ai_ready': False,
            'provider_name': '',
            'message': '尚未启用 AI 识别，请管理员在「设置 → AI 识别」配置服务商和模型后再使用 AI 智能对账。',
            'analyzed_count': 0,
            'suggestions': [],
            'unmatched_after_ai': 0,
        }

    items, next_cursor, held = _pending_page(
        actor, scope, project_id, raw_limit, payload.get('cursor'), since=since, skipped=skipped
    )
    progress = {'next_cursor': next_cursor, 'registered_review': held}
    if not items:
        return {
            'ai_ready': True,
            'provider_name': status['name'],
            **progress,
            'message': '本批没有可送模型的记录。'
            if next_cursor or held
            else '当前没有需要 AI 辅助分析的未匹配流水或承兑汇票。',
            'analyzed_count': 0,
            'suggestions': [],
            'unmatched_after_ai': 0,
        }

    candidates = _build_ai_candidates(items, project_id=project_id)
    prompt_payload = {
        '待对账资金记录': [
            {
                'item_key': it['key'],
                '类型': '银行流水' if it['kind'] == 'bank' else '承兑汇票',
                '方向': '收款' if it['incoming'] else '付款',
                '日期': it['date'],
                '待匹配金额': f'{it["remaining"]:.2f}',
                '对方户名': it['counterparty'],
                '摘要备注': it['memo'][:200],
                '已指定项目ID': it['project_id'],
                **{k: v for k, v in it['extra'].items() if v and not (before_send and k == '对方账号')},
            }
            for it in items
        ],
    }
    if candidates['partners']:
        prompt_payload['候选客户与供应商'] = [
            {'partner_id': p.pk, '名称': p.name, '类型': p.kind} for p in candidates['partners'].values()
        ]
    if candidates['receivables']:
        prompt_payload['候选未结销售应收_Entry'] = [
            {
                'target_id': entry.pk,
                '客户ID': entry.project.customer_id,
                '客户': entry.project.customer_name,
                '项目ID': entry.project_id,
                '项目': f'{entry.project.code} {entry.project.name}',
                '合同号': getattr(getattr(entry.project, 'sale', None), 'contract_number', '') or '',
                '款项': entry.title,
                '到期日': entry.due_date.isoformat(),
                '待收余额': f'{bal:.2f}',
            }
            for entry, bal in candidates['receivables'].values()
        ]
    if candidates['reconciliations']:
        prompt_payload['候选已确认付款对账单_Reconciliation'] = [
            {
                'target_id': st.pk,
                '对账单号': st.code,
                '供应商ID': st.entry.purchase.supplier_id if st.entry.purchase_id else None,
                '供应商': st.entry.purchase.supplier.name if st.entry.purchase_id else '',
                '项目ID': st.entry.project_id,
                '项目': f'{st.entry.project.code} {st.entry.project.name}',
                '采购单号': st.entry.purchase.code if st.entry.purchase_id else '',
                '原PO': getattr(st.entry.purchase, 'original_po', '') if st.entry.purchase_id else '',
                '月结月份': st.settlement_month,
                '款项': st.entry.title,
                '可核销余额': f'{avail:.2f}',
            }
            for st, avail in candidates['reconciliations'].values()
        ]
    if candidates['open_payables']:
        prompt_payload['候选未对账采购应付_Entry'] = [
            {
                'target_id': entry.pk,
                '供应商ID': entry.purchase.supplier_id,
                '供应商': entry.purchase.supplier.name,
                '项目': f'{entry.project.code} {entry.project.name}',
                '采购单号': entry.purchase.code,
                '月结': bool(entry.purchase.monthly_settled),
                '款项': entry.title,
                '待付余额': f'{bal:.2f}',
            }
            for entry, bal in candidates['open_payables'].values()
        ]
    if candidates['expenses']:
        prompt_payload['候选公司费用_CompanyExpense'] = [
            {
                'target_id': exp.pk,
                '标题': exp.title,
                '收款方': exp.payee,
                '日期': exp.date.isoformat(),
                '待核销余额': f'{unmatched:.2f}',
            }
            for exp, unmatched in candidates['expenses'].values()
        ]

    content = json.dumps(prompt_payload, ensure_ascii=False)
    try:
        actor = current_reader(actor)
        if before_send and not before_send(items):
            return None
        answers = ai.ask(AI_RULES, [content], AI_SCHEMA, actor=actor, purpose='reconcile-match')
        current_reader(actor)
        if not answers or not isinstance(answers[0], dict) or not isinstance(answers[0].get('results'), list):
            raise ValidationError('模型没有返回对账结果，可重试本批。')
        answer = answers[0]
    except ai.AIError as exc:
        raise ValidationError(exc.message) from exc

    source_map = {it['key']: it for it in items}
    proposed = defaultdict(list)
    for row in answer['results']:
        if isinstance(row, dict) and isinstance(row.get('item_key'), str) and row['item_key'] in source_map:
            proposed[row['item_key']].append(row)
    suggestions = []
    for rows in proposed.values():
        if len(rows) != 1:
            continue
        try:
            validated = _validate_ai_row(rows[0], source_map, candidates)
        except (AttributeError, TypeError, ValueError, ArithmeticError):
            continue
        if validated:
            suggestions.append(validated)

    _check_shared_balances(suggestions, candidates)
    order = {'high': 0, 'medium': 1, 'low': 2}
    suggestions.sort(key=lambda s: (0 if s['executable'] else 1, order.get(s['confidence'], 9), s['date']))
    return {
        'ai_ready': True,
        'provider_name': status['name'],
        **progress,
        'message': f'AI 已分析 {len(items)} 条未匹配记录，生成 {len(suggestions)} 条校验通过的对账建议。'
        if suggestions
        else f'AI 已分析 {len(items)} 条未匹配记录，暂未发现把握足够高的对账建议，建议人工核对。',
        'analyzed_count': len(items),
        'suggestions': suggestions,
        'unmatched_after_ai': max(0, len(items) - len(suggestions)),
    }


def _registered_or_held(source, kind):
    if kind == 'bank':
        return (
            bool(Context().registered(source))
            or BankRecord.objects.filter(pk=source.pk).filter(bank_suggest.by_hand()).exists()
        )
    return (
        bool(bill_suggest.prepare_payments([source])[source.pk])
        or AcceptanceBill.objects.filter(pk=source.pk).filter(bill_suggest.by_hand()).exists()
    )


def _apply_source(actor, item, source_kind, source_id, sub_hash, base_reason):
    expected = _dec(item.get('remaining'))
    action = item.get('action')
    source = (BankRecord if source_kind == 'bank' else AcceptanceBill).objects.filter(pk=source_id).first()
    remaining = banking.remaining if source_kind == 'bank' else bills.remaining
    if not expected or not source or remaining(source) != expected:
        raise ValidationError('待核销余额已变化或缺少分析快照，请重新分析。')
    if _registered_or_held(source, source_kind):
        raise ValidationError('已有同号收付款或已转人工，请先核对原记录，不能再次入账。')
    if action in ('allocate', 'batch'):
        parts = item.get('items')
        if not isinstance(parts, list) or not parts or not all(isinstance(r, dict) for r in parts):
            raise ValidationError('核销明细格式无效。')
        amounts = [_dec(r.get('amount')) for r in parts]
        if None in amounts:
            raise ValidationError('核销金额无效。')
        applied = sum(amounts, ZERO)
    else:
        applied = _dec(item.get('amount_to_apply'))
    if action == 'non_operating':
        allowed = INCOMING_NON_OP if source_kind == 'bank' and source.amount > ZERO else OUTGOING_NON_OP
        if source_kind != 'bank' or applied != expected or item.get('kind') not in allowed:
            raise ValidationError('非经营往来方向或核销金额与分析不一致，请重新分析。')
    if not applied or applied > expected:
        raise ValidationError('核销金额无效或超出剩余额度。')
    result = _book_source(actor, item, source_kind, source_id, sub_hash, base_reason)
    # 复用各业务服务的项目、账户、流水锁顺序，锁释放前复核余额变化。
    source.refresh_from_db()
    if remaining(source) != expected - applied or _registered_or_held(source, source_kind):
        raise ValidationError('核销期间余额已变化，本笔已回滚，请重新分析。')
    return result


def _book_source(actor, item, source_kind, source_id, sub_hash, base_reason):
    action = item.get('action')
    basis = str(item.get('reason') or '').strip()[:260]
    full_reason = f'{base_reason}：{basis}'[:500] if basis else base_reason
    if source_kind == 'bank':
        bank = BankRecord.objects.filter(pk=source_id).first()
        if bank is None or bank.void_reason or bank.needs_review or banking.remaining(bank) <= ZERO:
            raise ValidationError('银行流水不存在、已作废或已无待匹配余额。')
        if action == 'allocate':
            alloc_rows = item.get('items') or []
            if not isinstance(alloc_rows, list) or not alloc_rows:
                raise ValidationError('缺少应收认领明细。')
            created = []
            with transaction.atomic():
                for j, alloc in enumerate(alloc_rows):
                    eid = identity(alloc.get('entry'), 'entry')
                    amt = _dec(alloc.get('amount'))
                    if amt is None:
                        raise ValidationError('认领金额无效。')
                    res = banking.match(
                        actor,
                        f'ai-bank:{sub_hash}:{j}',
                        bank.pk,
                        {'entry': eid, 'amount': f'{amt:.2f}', 'reason': full_reason},
                        allocate=True,
                    )
                    created.append(res['id'])
            return {'source_kind': 'bank', 'source_id': bank.pk, 'matches': created}
        elif action == 'batch':
            batch_rows = item.get('items') or []
            if not isinstance(batch_rows, list) or not batch_rows:
                raise ValidationError('缺少对账单核销明细。')
            clean_items = []
            for alloc in batch_rows:
                rid = identity(alloc.get('reconciliation'), 'reconciliation')
                amt = _dec(alloc.get('amount'))
                if amt is None:
                    raise ValidationError('核销金额无效。')
                clean_items.append({'reconciliation': rid, 'amount': f'{amt:.2f}'})
            res = banking.batch_match(
                actor, f'ai-bank:{sub_hash}', bank.pk, {'items': clean_items, 'reason': full_reason}
            )
            return {'source_kind': 'bank', 'source_id': bank.pk, 'matches': res['matches']}
        elif action == 'company_expense':
            exp_id = identity(item.get('target'), 'target')
            amt = _dec(item.get('amount_to_apply')) or banking.remaining(bank)
            res = banking.match_company_expense(
                actor,
                f'ai-bank:{sub_hash}',
                bank.pk,
                {'company_expense': exp_id, 'amount': f'{amt:.2f}', 'reason': full_reason},
            )
            return {'source_kind': 'bank', 'source_id': bank.pk, 'matches': [res['id']]}
        elif action == 'non_operating':
            non_op_kind = str(item.get('kind') or '')
            amt = _dec(item.get('amount_to_apply')) or banking.remaining(bank)
            res = banking.match_non_operating(
                actor,
                f'ai-bank:{sub_hash}',
                bank.pk,
                {'kind': non_op_kind, 'amount': f'{amt:.2f}', 'reason': full_reason},
            )
            return {'source_kind': 'bank', 'source_id': bank.pk, 'matches': [res['id']]}
        else:
            raise ValidationError('该建议不支持直接入账，请按提示先完成前置业务。')
    else:
        bill = AcceptanceBill.objects.filter(pk=source_id).first()
        if bill is None or bill.void_reason or bills.remaining(bill) <= ZERO:
            raise ValidationError('承兑汇票不存在、已作废或已无待核销余额。')
        if action == 'allocate':
            alloc_rows = item.get('items') or []
            if not isinstance(alloc_rows, list) or not alloc_rows:
                raise ValidationError('缺少应收认领明细。')
            created = []
            with transaction.atomic():
                for j, alloc in enumerate(alloc_rows):
                    eid = identity(alloc.get('entry'), 'entry')
                    amt = _dec(alloc.get('amount'))
                    if amt is None:
                        raise ValidationError('认领金额无效。')
                    res = bills.match(
                        actor,
                        f'ai-bill:{sub_hash}:{j}',
                        bill.pk,
                        {'entry': eid, 'amount': f'{amt:.2f}', 'reason': full_reason},
                        allocate=True,
                    )
                    created.append(res['id'])
            return {'source_kind': 'bill', 'source_id': bill.pk, 'matches': created}
        elif action == 'batch':
            batch_rows = item.get('items') or []
            if not isinstance(batch_rows, list) or not batch_rows:
                raise ValidationError('缺少对账单核销明细。')
            clean_items = []
            for alloc in batch_rows:
                rid = identity(alloc.get('reconciliation'), 'reconciliation')
                amt = _dec(alloc.get('amount'))
                if amt is None:
                    raise ValidationError('核销金额无效。')
                clean_items.append({'reconciliation': rid, 'amount': f'{amt:.2f}'})
            res = bills.batch_match(
                actor, f'ai-bill:{sub_hash}', bill.pk, {'items': clean_items, 'reason': full_reason}
            )
            return {'source_kind': 'bill', 'source_id': bill.pk, 'matches': res['matches']}
        else:
            raise ValidationError('该建议不支持直接核销，请按提示先完成前置业务。')


def _confirm_one(actor, key, base_reason, source, item):
    kind, pk = source
    digest = hashlib.sha256(f'{key}:{kind}:{pk}'.encode()).hexdigest()
    return perform(
        actor=actor,
        key=f'ai-confirm:{digest}',
        operation='ai.reconcile.confirm',
        payload={'item': item, 'reason': base_reason},
        authorize=lambda user: require_role(user, FINANCE),
        execute=lambda user: _apply_source(user, item, kind, pk, digest, base_reason),
    )


def apply_ai(actor, key, data):
    """财务勾选确认 AI 对账建议：共用同一目标的资金成组提交，独立目标互不影响。"""
    require_role(actor, FINANCE)
    if not isinstance(data, dict) or set(data) - {'items', 'reason'}:
        raise ValidationError('请提交要确认的 AI 对账建议。')
    raw_items = data.get('items')
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= AI_APPLY_MAX:
        raise ValidationError({'items': f'请选择 1 至 {AI_APPLY_MAX} 条 AI 建议。'})
    base_reason = text(data, 'reason', default='') or 'AI 智能对账确认'

    rows, failed, groups = {}, [], []
    for idx, item in enumerate(raw_items):
        try:
            if not isinstance(item, dict):
                raise ValidationError('建议格式不正确。')
            kind = item.get('source_kind')
            if kind not in ('bank', 'bill'):
                raise ValidationError('未知的资金记录类型。')
            source = (kind, identity(item.get('source_id'), 'source_id'))
            targets = {target for target, _ in _claims(item)}
        except ValidationError as exc:
            failed.append({'index': idx, 'reason': message(exc.detail)})
            continue
        if source in rows:
            failed.append({'source_kind': kind, 'source_id': source[1], 'reason': '重复提交同一条记录。'})
            continue
        rows[source] = item
        # 一笔可能分摊到多张单，连接起来的所有资金必须一起成功或回滚。
        sources = {source}
        for old_targets, old_sources in groups.copy():
            if targets & old_targets:
                targets.update(old_targets)
                sources.update(old_sources)
                groups.remove((old_targets, old_sources))
        groups.append((targets, sources))

    done = {}
    for _, sources in groups:
        try:
            with transaction.atomic():
                booked = {src: _confirm_one(actor, key, base_reason, src, rows[src]) for src in sorted(sources)}
        except APIException as exc:
            prefix = '共用同一额度，本组未新增核销。' if len(sources) > 1 else ''
            for kind, pk in sorted(sources):
                failed.append({'source_kind': kind, 'source_id': pk, 'reason': prefix + message(exc.detail)})
        else:
            done.update(booked)
    return {'count': len(done), 'done': [done[src] for src in rows if src in done], 'failed': failed}
