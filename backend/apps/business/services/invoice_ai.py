"""进销项发票 AI 智能归属、跨单分摊与转公司费用服务。

三层架构：
1. 规则与闭环记忆层：先走 invoice_matching.Matcher 精确匹配 + ai_memory 已学习的费用供应商 + 水电物业审验关键词；
2. AI 语义层：对有在办候选销售单/采购单或待辨识供应商的未关联发票，结合备注、金额、开票日期与收货日期邻近度推荐单单关联、
   多单拆单分摊（InvoiceAllocation）或转为公司运营费用（CompanyExpense）；
3. 程序硬校验与原子执行层：逐单校验往来单位一致性、单据状态与未收/未开票余额上限；关联单据走 invoices.link_invoices，
   转公司费用走 expenses.create_company_expense 并在发票备注留痕。
"""

import hashlib
import re
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import FINANCE, require_role

from ..models import CompanyExpense, Invoice, PurchaseOrder, SalesOrder
from . import ai_memory, expenses, invoice_funds, invoices
from .common import ZERO, audit, fields, identity, rounded, save, text
from .invoice_matching import Matcher
from .monthly import invoiced_totals

MAX_AI_INVOICES = 5
EXP_LABELS = dict(CompanyExpense.Category.choices)

INVOICE_AI_RULES = """你是中国非标自动化企业的财务税务专家，负责为「规则未能唯一匹配」的进销项发票推荐关联目标。
严格遵守：
1. 只能从每张发票自带的 candidates 候选单据里挑选 id，绝不编造不存在的 ID！
2. 销项发票（output）：
   - 只能选 action="link_sale"，target_id 填一个候选销售单 id（可选填 entry_id 收款节点）；如果候选都不合适或余额不足，选 action="none"。
3. 进项发票（input）：
   - 若对应 1 张候选采购单且该单未收票余额 >= 发票金额，选 action="link_purchase"，target_id 填该采购单 id；
   - 若发票由同一供应商多张候选采购单合并开具，选 action="allocate_purchases"，allocations 填 [{"purchase": 采购单id, "amount": "分摊金额"}]，各分摊金额之和必须严格等于发票含税金额，且每张不超过其未收票余额；
   - 若该供应商无候选采购单，且从供应商名称/备注明显属于公司日常运营费用（水电网费 utilities、厂房物业房租 rent、税费社保 tax_social、日常办公 office、审计认证检测服务 other），选 action="company_expense"，expense_category 填对应类别；
   - 其余情况（如建账前老项目采购票但系统无对应采购单）必须选 action="none"，并在 reason 说明疑似历史票据。
4. 返回简洁中文 reason 说明匹配依据。
"""

INVOICE_AI_SCHEMA = {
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
                    'invoice_id',
                    'action',
                    'target_id',
                    'entry_id',
                    'allocations',
                    'expense_category',
                    'confidence',
                    'reason',
                ],
                'properties': {
                    'invoice_id': {'type': 'integer'},
                    'action': {
                        'type': 'string',
                        'enum': ['link_sale', 'link_purchase', 'allocate_purchases', 'company_expense', 'none'],
                    },
                    'target_id': {'type': ['integer', 'null']},
                    'entry_id': {'type': ['integer', 'null']},
                    'allocations': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'additionalProperties': False,
                            'required': ['purchase', 'amount'],
                            'properties': {
                                'purchase': {'type': 'integer'},
                                'amount': {'type': 'string'},
                            },
                        },
                    },
                    'expense_category': {'type': 'string'},
                    'confidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
                    'reason': {'type': 'string'},
                },
            },
        }
    },
}


def _expense_rule_for_partner(partner_name, note):
    joined = f'{partner_name} {note}'
    if re.search(r'供电|电力|水务|自来水|燃气|电信|移动通信|联通|铁塔', joined):
        return ('utilities', '供应商为水电网通讯公用事业单位')
    if re.search(r'物业|房屋租赁|置业|园区管理|工业园|科技园', joined):
        return ('rent', '供应商为物业或园区租赁单位')
    if re.search(r'会计师事务所|审计|认证|检测技术|校准|计量院|律师事务所|知识产权', joined):
        return ('other', '供应商为审计、认证检测或专业咨询机构')
    if re.search(r'办公用品|文具|图文|印刷|饮用水|餐饮|酒店|航空|铁路', joined):
        return ('office', '供应商为行政办公或差旅会务服务商')
    return None


def _partner_candidates(unlinked_invoices):
    """批量预载相关往来单位的在办已签约销售单与已批准采购单未开/收票余额。"""
    out_partners = {inv.partner_id for inv in unlinked_invoices if inv.direction == Invoice.Direction.OUTPUT}
    in_partners = {inv.partner_id for inv in unlinked_invoices if inv.direction == Invoice.Direction.INPUT}

    sales_by_partner = {}
    if out_partners:
        sales = list(SalesOrder.objects.filter(customer_id__in=out_partners, status='signed').select_related('project'))
        invoiced_map = dict(
            Invoice.objects.filter(direction='output', void_reason='', sale__in=sales)
            .values('sale_id')
            .annotate(t=Sum('amount'))
            .values_list('sale_id', 't')
        )
        for s in sales:
            rem = s.contract_amount - (invoiced_map.get(s.pk) or ZERO)
            if rem > ZERO:
                sales_by_partner.setdefault(s.customer_id, []).append(
                    {
                        'id': s.pk,
                        'code': s.code,
                        'project_code': s.project.code if s.project_id else '',
                        'name': s.name,
                        'contract_date': str(s.contract_date or ''),
                        'remaining': rem,
                    }
                )

    pos_by_partner = {}
    if in_partners:
        pos = list(
            PurchaseOrder.objects.filter(supplier_id__in=in_partners, entry__isnull=False, entry__cancelled=False)
            .exclude(status__in=['draft', 'submitted', 'cancelled'])
            .select_related('entry', 'project')
            .order_by('order_date', 'pk')
        )
        inv_totals = invoiced_totals(po.pk for po in pos)
        for po in pos:
            net = po.entry.amount - po.entry.credit_amount
            rem = net - inv_totals.get(po.pk, ZERO)
            if rem > ZERO:
                pos_by_partner.setdefault(po.supplier_id, []).append(
                    {
                        'id': po.pk,
                        'code': po.code,
                        'original_po': po.original_po,
                        'project_code': po.project.code,
                        'project_name': po.project.name,
                        'order_date': str(po.order_date),
                        'status': po.status,
                        'remaining': rem,
                    }
                )
    return sales_by_partner, pos_by_partner


def confirm_item(row):
    return {
        'invoice': row['invoice'],
        **({'rule_check': row['rule_check']} if row.get('rule_check') else {}),
        'action': row['action'],
        'target': row.get('target'),
        'entry': row.get('entry'),
        'allocations': row.get('allocations') or [],
        'expense_category': row.get('expense_category') or '',
    }


def preview_id(actor, inv, row, *, candidates=None, evidence_map=None):
    action = confirm_item(row)
    hint = (evidence_map if evidence_map is not None else invoice_funds.index(actor, [inv])).get(inv.pk)
    evidence = [actor.pk, action]
    if hint:
        evidence.append(hint)
    # 规则自带完整方案摘要。模型建议也要绑定当时展示的原单、项目和余额，
    # 即使金额仍能容纳，也不能拿旧卡片确认后来改过的合同。
    if not action.get('rule_check') and action['action'] in ('link_sale', 'link_purchase', 'allocate_purchases'):
        sales, purchases = candidates if candidates is not None else _partner_candidates([inv])
        available = (sales if inv.direction == 'output' else purchases).get(inv.partner_id, [])
        targets = {part['purchase'] for part in action['allocations']} or {action['target']}
        evidence.append(sorted([c for c in available if c['id'] in targets], key=lambda c: c['id']))
    return invoices.invoice_evidence(inv, evidence)


def _rank_candidates(inv, cands):
    # 截断前先按这张票的单号、项目、可用余额排序，不能固定只看最早十五张。
    from .invoice_matching import mentions

    def priority(c):
        named = any(
            code and len(code) >= 4 and mentions(inv.note or '', code)
            for code in [c['code'], c.get('original_po'), c.get('project_code')]
        )
        return (not named, c['remaining'] != inv.amount, abs(c['remaining'] - inv.amount), c['id'])

    return sorted(cands, key=priority)[:15]


def analyze(actor, data=None, *, scope=None, before_send=None):
    """分析未关联有效发票，返回规则 + 闭环记忆 + AI 辅助推荐清单。"""
    from .ask_data import current_reader

    actor = current_reader(actor)
    require_role(actor, FINANCE)
    if data is None:
        data = {}
    if not isinstance(data, dict) or set(data) - {'use_ai', 'completed'} or type(data.get('use_ai', True)) is not bool:
        raise ValidationError('请核对发票分析参数。')
    use_ai = data.get('use_ai', True)

    completed = data.get('completed', [])
    if not isinstance(completed, list) or not all(type(pk) is int for pk in completed):
        raise ValidationError('已分析的发票清单无效。')
    completed = set(completed)
    waiting = invoices.waiting_invoices()
    if scope is not None:
        waiting = waiting.filter(pk__in=scope)
    rows = list(
        waiting.select_related('partner', 'project', 'created_by')
        .order_by('invoice_date', 'pk')
        .exclude(pk__in=completed)
    )
    matcher = Matcher()
    matcher.prepare_inputs({inv.partner_id for inv in rows if inv.direction == 'input'})
    evidence_map = invoice_funds.index(actor, rows)
    learned_exp = ai_memory.recall_invoice_expense_partners()
    sales_by_partner, pos_by_partner = _partner_candidates(rows)

    cutoff = invoices.locked_through()
    suggestions = []
    ai_queue = []
    unmatched = []

    for inv in rows:
        base = {
            'invoice': inv.pk,
            'direction': inv.direction,
            'direction_label': invoices.DIRECTION_LABELS[inv.direction],
            'invoice_number': inv.invoice_number,
            'invoice_date': str(inv.invoice_date),
            'partner': inv.partner_id,
            'partner_name': inv.partner.name,
            'amount': f'{inv.amount:.2f}',
            'note': inv.note,
        }
        if cutoff and inv.invoice_date <= cutoff:
            unmatched.append({**base, 'state': 'review', 'reason': '发票日期已锁账，请核对所属期间。'})
            continue
        hint = evidence_map.get(inv.pk, {})
        if hold := invoice_funds.hold_reason(hint, None):
            unmatched.append({**base, 'reason': hold, 'state': 'review'})
            continue
        # 1. 现有确定性规则优先
        rule_hit = matcher.from_ledger(inv, invoices._kind(inv), hint)
        if hold := invoice_funds.hold_reason(hint, rule_hit):
            unmatched.append({**base, 'reason': hold, 'state': 'review'})
            continue
        if rule_hit:
            allocs = rule_hit.get('allocations')
            suggestions.append(
                {
                    **base,
                    'action': 'allocate_purchases'
                    if allocs
                    else ('link_sale' if inv.direction == 'output' else 'link_purchase'),
                    'target': rule_hit.get('target'),
                    'rule_check': invoices.invoice_evidence(inv, rule_hit),
                    'entry_title': rule_hit.get('entry_title', ''),
                    'target_code': rule_hit['target_code'],
                    'target_name': rule_hit['target_name'],
                    'entry': rule_hit.get('entry'),
                    'allocations': allocs or [],
                    'expense_category': '',
                    'confidence': 'high',
                    'source': 'payment' if rule_hit.get('settlement_check') else 'rule',
                    'basis': rule_hit['basis'],
                    'default_checked': not rule_hit.get('settlement_check'),
                }
            )
            continue

        if matcher.blocked:
            unmatched.append({**base, 'reason': matcher.blocked, 'state': 'review'})
            continue

        # 2. 无在办采购单的进项票：检查已学习费用供应商或水电物业关键词
        cands = (
            sales_by_partner.get(inv.partner_id, [])
            if inv.direction == 'output'
            else pos_by_partner.get(inv.partner_id, [])
        )
        has_orders = bool(cands)
        limits = matcher.balances(inv.direction, inv.partner, inv.project_id, invoices._kind(inv))
        cands = [{**c, 'remaining': min(limits[c['id']], c['remaining'])} for c in cands if c['id'] in limits]
        if not cands and (has_orders or inv.project_id):
            unmatched.append({**base, 'reason': '项目、采购类别或对账额度不符，请核对原单。', 'state': 'review'})
            continue
        if hint.get('payment'):
            target = hint['target']
            named, _ = matcher.references(inv)
            order = next((c for c in cands if c['id'] == target and c['remaining'] >= inv.amount), None)
            if not order or (named and set(named) != {target}) or hint.get('status') in ('项目不符', '余额异常'):
                unmatched.append(
                    {**base, 'reason': '原收付款与候选单据、项目或可用额度不符，请核对。', 'state': 'review'}
                )
                continue
            # 只提请财务核实，不能把收付款当成另一笔自动收支。
            suggestions.append(
                {
                    **base,
                    'action': 'link_sale' if inv.direction == 'output' else 'link_purchase',
                    'target': target,
                    'target_code': order['code'],
                    'target_name': order.get('name') or order.get('project_name', ''),
                    'entry': None,
                    'allocations': [],
                    'expense_category': '',
                    'confidence': 'high',
                    'source': 'payment',
                    'basis': f'收付款 #{hint["payment"]}（{hint["payment_date"]}）单位、金额及完整票号一致，请核对原件',
                    'default_checked': False,
                }
            )
            matcher.reserve(inv.direction, inv.partner, {target: inv.amount})
            continue
        if inv.direction == 'input' and not cands:
            if inv.partner_id in learned_exp:
                cat = learned_exp[inv.partner_id]
                suggestions.append(
                    {
                        **base,
                        'action': 'company_expense',
                        'target': None,
                        'target_code': f'公司费用 · {EXP_LABELS[cat]}',
                        'target_name': inv.partner.name,
                        'entry': None,
                        'allocations': [],
                        'expense_category': cat,
                        'confidence': 'high',
                        'source': 'learned',
                        'basis': '同一供应商曾转费用，请核对本次凭证',
                        'default_checked': False,
                    }
                )
                continue
            exp_rule = _expense_rule_for_partner(inv.partner.name, inv.note)
            if exp_rule:
                cat, rsn = exp_rule
                suggestions.append(
                    {
                        **base,
                        'action': 'company_expense',
                        'target': None,
                        'target_code': f'公司费用 · {EXP_LABELS[cat]}',
                        'target_name': inv.partner.name,
                        'entry': None,
                        'allocations': [],
                        'expense_category': cat,
                        'confidence': 'high',
                        'source': 'rule',
                        'basis': rsn,
                        'default_checked': False,
                    }
                )
                continue

        # 销项只能归一份合同，几份不足的合同不能拼成足额候选。
        if inv.direction == 'output' and cands:
            cands = [c for c in cands if c['remaining'] >= inv.amount]
            if not cands:
                unmatched.append(
                    {**base, 'reason': '没有单份销售合同的可开票余额足够，请核对合同及历史开票。', 'state': 'review'}
                )
                continue
        total_cand_rem = sum((c['remaining'] for c in cands), ZERO)
        if cands and total_cand_rem >= inv.amount:
            shortlist = _rank_candidates(inv, cands)
            if sum(c['remaining'] for c in shortlist) < inv.amount:
                unmatched.append(
                    {**base, 'reason': '优先核对的 15 张采购单额度不足，请财务核对完整清单。', 'state': 'review'}
                )
                continue
            ai_queue.append((inv, base, shortlist))
        elif inv.direction == 'input' and not cands and scope is None:
            ai_queue.append((inv, base, []))
        else:
            reason = (
                f'该单位在办未开/收票余额合计 ¥{total_cand_rem:.2f}，不足本票 ¥{inv.amount:.2f}（疑似建账前老项目历史发票）'
                if cands
                else '系统无该单位在办签约合同或已批采购单（疑似建账前历史票据）'
            )
            unmatched.append({**base, 'reason': reason})

    ai_status = ai.status()
    ai_used = False
    ai_error = ''
    submitted, finished = [], []
    if use_ai and ai_queue and ai_status['ready']:
        batch = ai_queue[:MAX_AI_INVOICES]
        submitted = [inv.pk for inv, _, _ in batch]
        payload = [
            {
                'invoice_id': inv.pk,
                'direction': inv.direction,
                'partner_name': inv.partner.name,
                'invoice_date': str(inv.invoice_date),
                'amount': f'{inv.amount:.2f}',
                'note': inv.note,
                'candidates': [
                    {k: (f'{v:.2f}' if isinstance(v, Decimal) else v) for k, v in c.items()} for c in cands[:15]
                ],
            }
            for inv, _, cands in batch
        ]
        try:
            actor = current_reader(actor)
            if before_send and not before_send(submitted):
                raise ai.AIError('本轮已安排分析或设置已改变。')
            answers = ai.ask(
                INVOICE_AI_RULES,
                [f'待关联发票与候选单据：\n{payload}'],
                INVOICE_AI_SCHEMA,
                actor=actor,
                purpose='invoice-match',
            )
            current_reader(actor)
            if (
                not isinstance(answers, list)
                or len(answers) != 1
                or not isinstance(answers[0], dict)
                or not isinstance(answers[0].get('results'), list)
            ):
                raise ai.AIError('未收到有效发票分析结果，请重试本批。')
            ai_used = True
            ai_map, duplicates = {}, set()
            for r in answers[0]['results']:
                if not isinstance(r, dict):
                    continue
                pk = r.get('invoice_id')
                if type(pk) is not int or pk not in submitted:
                    continue
                if pk in ai_map:
                    duplicates.add(pk)
                ai_map[pk] = r
            for pk in duplicates:
                ai_map.pop(pk)
        except ai.AIError as exc:
            ai_error = exc.message
            ai_map = {}

        for inv, base, cands in ai_queue:
            if inv.pk not in submitted:
                unmatched.append({**base, 'state': 'pending', 'reason': '等待下一批，尚未送模型'})
                continue
            hit = ai_map.get(inv.pk)
            if not hit:
                unmatched.append({**base, 'state': 'retry', 'reason': '模型未返回唯一结果，可重试'})
                continue
            finished.append(inv.pk)
            # 模型返回时先扣除本批后续规则匹配已占用的额度。
            limits = matcher.balances(inv.direction, inv.partner, inv.project_id, invoices._kind(inv))
            available = [{**c, 'remaining': min(limits.get(c['id'], ZERO), c['remaining'])} for c in cands]
            validated = _validate_ai_hit(inv, base, available, hit)
            if validated:
                if validated['action'] != 'company_expense':
                    parts = validated['allocations'] or [{'purchase': validated['target'], 'amount': inv.amount}]
                    matcher.reserve(
                        inv.direction, inv.partner, {part['purchase']: Decimal(part['amount']) for part in parts}
                    )
                suggestions.append(validated)
            else:
                rsn = (
                    hit.get('reason')
                    if hit.get('action') == 'none' and isinstance(hit.get('reason'), str)
                    else '模型建议未通过单据或金额校验'
                )
                unmatched.append({**base, 'state': 'review', 'reason': rsn or '请人工复核原始凭证'})
    else:
        for _, base, _ in ai_queue:
            unmatched.append({**base, 'state': 'disabled', 'reason': '未调用模型，请检查 AI 设置或人工复核'})

    current_reader(actor)
    invoice_funds.annotate(suggestions, evidence_map)
    invoice_funds.annotate(unmatched, evidence_map)
    invoice_map = {inv.pk: inv for inv in rows}
    for row in suggestions:
        row['preview'] = preview_id(
            actor,
            invoice_map[row['invoice']],
            row,
            candidates=(sales_by_partner, pos_by_partner),
            evidence_map=evidence_map,
        )
    invoices.allocation_labels(suggestions)
    if scope is None:
        invoices.diagnose_unmatched(rows, unmatched, cutoff)
    return {
        'total_unlinked': len(rows),
        'ai': {
            'ready': ai_status['ready'],
            'name': ai_status['name'],
            'used': ai_used,
            'error': ai_error,
            'submitted': submitted,
            'completed': finished,
            'pending': max(len(ai_queue) - len(submitted), 0),
            'retry': len(submitted) - len(finished),
        },
        'results': suggestions,
        'unmatched': unmatched,
    }


def _validate_ai_hit(inv, base, cands, hit):
    """程序硬校验 AI 推荐，拦截幻觉 ID、方向错误或超未开票余额项。"""
    act = hit.get('action')
    if hit.get('confidence') not in ('low', 'medium', 'high') or not isinstance(hit.get('reason'), str):
        return None
    if act in ('link_sale', 'link_purchase'):
        if type(hit.get('target_id')) is not int or hit.get('allocations'):
            return None
    elif hit.get('target_id') is not None:
        return None
    if act == 'company_expense' and hit.get('allocations'):
        return None
    cand_map = {c['id']: c for c in cands}
    if act == 'link_sale' and inv.direction == 'output':
        c = cand_map.get(hit.get('target_id'))
        if not c or c['remaining'] < inv.amount:
            return None
        return {
            **base,
            'action': 'link_sale',
            'target': c['id'],
            'target_code': c['code'],
            'target_name': f'{c["project_code"]} {c["name"]}'.strip(),
            'entry': None,
            'allocations': [],
            'expense_category': '',
            'confidence': hit['confidence'],
            'source': 'ai',
            'basis': hit['reason'] or 'AI 语义匹配销售合同',
            'default_checked': False,
        }
    if act == 'link_purchase' and inv.direction == 'input':
        c = cand_map.get(hit.get('target_id'))
        if not c or c['remaining'] < inv.amount:
            return None
        return {
            **base,
            'action': 'link_purchase',
            'target': c['id'],
            'target_code': c['original_po'] or c['code'],
            'target_name': f'{c["project_code"]} {c["project_name"]}',
            'entry': None,
            'allocations': [],
            'expense_category': '',
            'confidence': hit['confidence'],
            'source': 'ai',
            'basis': hit['reason'] or 'AI 语义匹配采购单',
            'default_checked': False,
        }
    if act == 'allocate_purchases' and inv.direction == 'input':
        raw_allocs = hit.get('allocations') or []
        if not isinstance(raw_allocs, list) or not 2 <= len(raw_allocs) <= 15:
            return None
        clean_allocs = []
        seen = set()
        total = ZERO
        codes = []
        for part in raw_allocs:
            if not isinstance(part, dict) or type(part.get('purchase')) is not int:
                return None
            pid = part.get('purchase')
            c = cand_map.get(pid)
            if not c or pid in seen:
                return None
            seen.add(pid)
            try:
                amt = Decimal(str(part.get('amount') or '0'))
                if not amt.is_finite() or amt != rounded(amt):
                    return None
            except InvalidOperation:
                return None
            if not amt.is_finite() or amt <= ZERO or amt > c['remaining']:
                return None
            total += amt
            codes.append(c['original_po'] or c['code'])
            clean_allocs.append({'purchase': pid, 'amount': f'{amt:.2f}'})
        if total != inv.amount:
            return None
        return {
            **base,
            'action': 'allocate_purchases',
            'target': None,
            'target_code': '、'.join(codes[:3]) + (f' 等 {len(codes)} 张' if len(codes) > 3 else ''),
            'target_name': f'AI 拆单分摊 {len(codes)} 张采购单',
            'entry': None,
            'allocations': clean_allocs,
            'expense_category': '',
            'confidence': hit['confidence'],
            'source': 'ai',
            'basis': hit['reason'] or 'AI 合并收票自动拆单分摊',
            'default_checked': False,
        }
    if act == 'company_expense' and inv.direction == 'input' and not cands:
        cat = hit.get('expense_category')
        if not isinstance(cat, str) or cat not in EXP_LABELS:
            return None
        return {
            **base,
            'action': 'company_expense',
            'target': None,
            'target_code': f'公司费用 · {EXP_LABELS[cat]}',
            'target_name': inv.partner.name,
            'entry': None,
            'allocations': [],
            'expense_category': cat,
            'confidence': hit['confidence'],
            'source': 'ai',
            'basis': hit['reason'] or 'AI 识别为日常运营费用发票',
            'default_checked': False,
        }
    return None


def apply(actor, key, data):
    """批量确认关联单据或将无采购单运营发票登记为公司运营费用。"""
    require_role(actor, FINANCE)
    fields(data, {'items'})
    raw_items = data.get('items')
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 200:
        raise ValidationError({'items': '请选择 1 至 200 张要处理的发票。'})

    link_rows = []
    expense_rows = []
    selected = {}
    for idx, row in enumerate(raw_items):
        if not isinstance(row, dict):
            raise ValidationError({'items': {idx: '格式错误。'}})
        fields(
            row, {'invoice', 'action', 'target', 'entry', 'allocations', 'expense_category', 'preview', 'rule_check'}
        )
        inv_id = identity(row.get('invoice'), 'invoice')
        if inv_id in selected:
            raise ValidationError('同一发票只能处理一次。')
        selected[inv_id] = row
        act = text(row, 'action', maximum=30)
        if act == 'link_sale':
            link_rows.append(
                {
                    'invoice': inv_id,
                    'sale': identity(row.get('target'), 'sale'),
                    **({'entry': identity(row['entry'], 'entry')} if row.get('entry') else {}),
                }
            )
        elif act == 'link_purchase':
            link_rows.append({'invoice': inv_id, 'purchase': identity(row.get('target'), 'purchase')})
        elif act == 'allocate_purchases':
            parts = row.get('allocations')
            if (
                not isinstance(parts, list)
                or not 2 <= len(parts) <= 200
                or not all(isinstance(part, dict) and type(part.get('purchase')) is int for part in parts)
            ):
                raise ValidationError('请提交完整的分摊明细。')
            clean_allocs = [
                {'purchase': a.get('purchase'), 'amount': a.get('amount')}
                for a in (row.get('allocations') or [])
                if isinstance(a, dict)
            ]
            link_rows.append({'invoice': inv_id, 'allocations': clean_allocs})
        elif act == 'company_expense':
            cat = text(row, 'expense_category', maximum=30)
            if cat not in EXP_LABELS:
                raise ValidationError({'items': {idx: '无效的公司费用类别。'}})
            expense_rows.append((inv_id, cat))
        else:
            raise ValidationError({'items': {idx: '不支持的发票处理动作。'}})

    def execute(user):
        linked_cnt = 0
        expense_cnt = 0
        with transaction.atomic():
            by_id = invoices.lock_invoice_sources(selected, link_rows)
            locked = by_id.values()
            if len(locked) != len(selected) or invoices.waiting_invoices().filter(pk__in=selected).count() != len(
                selected
            ):
                raise Conflict('有发票已入账、已关联或已作废，请刷新复核。')
            # AI 分析和点确认之间，备注、订单或对账状态都可能发生变化。
            matcher = Matcher()
            matcher.prepare_inputs({inv.partner_id for inv in locked if inv.direction == 'input'})
            live_candidates = (
                _partner_candidates(locked)
                if any('preview' in r and not r.get('rule_check') for r in selected.values())
                else None
            )
            evidence_map = invoice_funds.index(user, locked)
            if invoice_funds.lock_origins(evidence_map.values()):
                evidence_map = invoice_funds.index(user, locked)
            chosen = {row['invoice']: row for row in link_rows}
            for pk, request in selected.items():
                inv = by_id[pk]
                if 'preview' in request and request['preview'] != preview_id(
                    user, inv, request, candidates=live_candidates, evidence_map=evidence_map
                ):
                    raise Conflict('发票信息或处理方案已经变化，请重新分析。')
                hint = evidence_map.get(pk, {})
                if hint.get('claim'):
                    raise Conflict('相同票号已有报销记录，请核对原件，避免重复记账。')
                if (
                    hint.get('has_expense')
                    or hint.get('distributions')
                    or (
                        hint.get('payment')
                        and (request.get('target') != hint['target'] or request['action'] == 'company_expense')
                    )
                ):
                    raise Conflict('已有收付款或费用记录，请核实原凭证，避免重复入账。')
                hit = matcher.from_ledger(inv, invoices._kind(inv), hint)
                if matcher.blocked:
                    raise Conflict(matcher.blocked)
                if 'rule_check' in request and (
                    not hit or request['rule_check'] != invoices.invoice_evidence(inv, hit)
                ):
                    raise Conflict('原关联依据已变化，请重新核对。')
                if hit:
                    plan = chosen.get(inv.pk, {})
                    if inv.direction == 'output':
                        if plan.get('sale') != hit['target'] or plan.get('entry') != hit.get('entry'):
                            raise Conflict('发票对应的销售合同或节点已变化，请重新分析。')
                    elif hit.get('allocations'):
                        expected = {part['purchase']: Decimal(part['amount']) for part in hit['allocations']}
                        try:
                            submitted = {
                                part['purchase']: Decimal(str(part['amount'])) for part in plan.get('allocations', [])
                            }
                        except (ArithmeticError, TypeError, ValueError):
                            raise ValidationError('分摊金额或目标无效。') from None
                        if submitted != expected:
                            raise Conflict('发票分摊依据已变化，请重新分析。')
                    elif plan.get('purchase') != hit['target']:
                        raise Conflict('发票关联依据已变化，请重新分析。')
            if link_rows:
                sub_key = hashlib.sha256(f'{key}:links'.encode()).hexdigest()
                res = invoices.link_invoices(
                    user, f'inv-ai-link:{sub_key}', {'links': link_rows, 'only_unlinked': True}
                )
                linked_cnt = res['count']
            for inv_id, cat in expense_rows:
                inv = (
                    Invoice.objects.select_for_update(of=('self',))
                    .select_related('partner')
                    .filter(pk=inv_id, void_reason='', direction='input')
                    .first()
                )
                if not inv or inv.project_id or Matcher().open_orders('input', inv.partner):
                    raise Conflict('仅无在办采购余额且未指定项目的进项票可转公司费用。')
                if (
                    CompanyExpense.objects.filter(cancelled=False, amount=inv.amount, payee=inv.partner.name[:150])
                    .filter(Q(date=inv.invoice_date) | Q(note__contains=f'源自进项发票 {inv.invoice_number}（'))
                    .exists()
                ):
                    raise Conflict(f'发票 {inv.invoice_number} 存在疑似重复费用，请核对原凭证。')
                marker = f'[已转公司费用:{EXP_LABELS[cat]}]'
                sub_exp = str(inv.pk)
                created = expenses.create_company_expense(
                    user,
                    f'inv-ai-exp:{sub_exp}',
                    {
                        'category': cat,
                        'title': f'{inv.partner.name} 发票 {inv.invoice_number}'[:150],
                        'amount': f'{inv.amount:.2f}',
                        'date': inv.invoice_date.isoformat(),
                        'payee': inv.partner.name[:150],
                        'note': f'源自进项发票 {inv.invoice_number}（税额 ¥{inv.tax_amount:.2f}）',
                    },
                )
                if len(inv.note) + len(marker) + 1 <= 500:
                    inv.note = f'{inv.note} {marker}'.strip()
                save(inv, user)
                audit(user, 'invoice.to_company_expense', inv, company_expense=created['id'], category=cat)
                ai_memory.remember_invoice_expense_partner(inv.partner_id, cat)
                expense_cnt += 1
        return {'linked_count': linked_cnt, 'expense_count': expense_cnt, 'count': linked_cnt + expense_cnt}

    return perform(
        actor=actor,
        key=key,
        operation='invoice.ai_apply',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
