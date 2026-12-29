"""银行流水 AI 聚类批量清淤工作台：按对手方与摘要聚类大批量待认领流水，一键完成公户互转对冲、公司费用入账与非经营往来核销。

安全边界：
1. 仅限 FINANCE / ADMIN 角色；已关联项目或缺失户名待核实的流水不混入非经营/公司费用批量清淤；
2. 已有在办项目未结应收/应付的已建档客户与供应商流水单独标为经营往来指引，绝不误归入非经营或公司费用；
3. 全部写入 100% 委托给 banking.internal_transfer / match_non_operating / match_company_expense 事务与锁，
   入账后可随时按单条撤销；确认后的对手方归类沉淀进 ai_memory，下次 0 Token 直接命中。
"""

import hashlib
import re
from collections import defaultdict

from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.actions import perform
from apps.core.models import Company
from apps.core.permissions import FINANCE, require_role

from ..models import BankAccount, BankMatch, BankRecord, CompanyExpense, Entry, Partner
from . import ai_memory, banking, expenses
from .common import ZERO, fields, identity, rounded, text

MAX_CLUSTERS = 80
MAX_AI_CLUSTERS = 25
MAX_APPLY_ROWS = 300

NON_OP_LABELS = dict(BankMatch.NonOperatingKind.choices)
EXP_LABELS = dict(CompanyExpense.Category.choices)
INCOMING_NON_OP = {'interest', 'loan', 'petty_cash', 'staff_advance', 'other_misc'}
OUTGOING_NON_OP = {'bank_fee', 'loan', 'petty_cash', 'staff_advance', 'other_misc'}

TRIAGE_AI_RULES = """你是中国非标制造企业的资深财务主管，负责将大批量「非项目货款」的银行未认领流水聚类归类。
只能对每个 cluster_key 选择以下 action 之一：
1. non_operating：非项目、非运营成本的资金往来。category 只能选：
   - bank_fee（仅支出：银行手续费、工本费、账户管理费、网银年费、短信服务费）
   - interest（仅收入：银行账户结息、活期利息）
   - loan（银行贷款放款、容易贷/普惠贷、还本付息、融资划转）
   - petty_cash（备用金提现、备用金交回）
   - staff_advance（员工个人备用金借支/归还、法人/股东个人往来垫款）
   - other_misc（押金保证金收退、政府补贴、其他非经营杂项）
2. company_expense（仅支出）：公司日常固定运营费用（不属于具体生产项目材料款）。category 只能选：
   - tax_social（税局扣税、待报解共享收入、社保、公积金统扣）
   - utilities（供电局电费、水费、燃气费、宽带通讯费）
   - rent（厂房办公室房租、物业管理费、园区管理费）
   - office（日常行政办公、餐饮保洁、快递杂费）
   - other（审计费、ISO认证年审、法律咨询、其他公司级费用）
3. skip：疑似客户货款或供应商材料设备采购款、工资代发过渡户，或信息不足无法确定时必须选 skip，绝不瞎猜！

返回简洁中文 reason 说明判断依据。
"""

TRIAGE_AI_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['clusters'],
    'properties': {
        'clusters': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': ['cluster_key', 'action', 'category', 'confidence', 'reason'],
                'properties': {
                    'cluster_key': {'type': 'string'},
                    'action': {'type': 'string', 'enum': ['non_operating', 'company_expense', 'skip']},
                    'category': {'type': 'string'},
                    'confidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
                    'reason': {'type': 'string'},
                },
            },
        }
    },
}


def _deterministic_rule(direction, counterparty, sample_memo):
    joined = f'{counterparty} {sample_memo}'
    if direction == 'out':
        if re.search(r'手续费|工本费|账户管理费|短信服务|回单箱|网银年费|结算费|询证函费', joined):
            return ('non_operating', 'bank_fee', 'high', '摘要/户名含银行手续费或账户服务费特征')
        if re.search(r'待报解|税务|国家金库|税款|增值税|企业所得税|印花税|社保|社会保险|住房公积金', joined):
            return ('company_expense', 'tax_social', 'high', '户名/摘要为税务扣款或社保公积金缴纳')
        if re.search(r'供电|电力|电费|水务|自来水|水费|燃气|电信|移动通信|联通', joined):
            return ('company_expense', 'utilities', 'high', '公用事业水电网通讯单位支出')
        if re.search(r'物业|房租|房屋租赁|园区管理|业主委员会', joined):
            return ('company_expense', 'rent', 'high', '房租或园区物业管理支出')
        if re.search(r'会计师事务所|审计报告|认证中心|ISO年审|知识产权代理', joined):
            return ('company_expense', 'other', 'medium', '审计、体系认证或专业服务费用')
    else:
        if re.search(r'结息|存款利息|活期利息', joined):
            return ('non_operating', 'interest', 'high', '银行账户结息收入')

    if re.search(r'容易贷|放款|贷款本|贷款利|融资|授信放款|银团|小微贷|还本|归还借款', joined):
        return ('non_operating', 'loan', 'high', '银行信贷放款或贷款本息划转')
    if re.search(r'备用金', joined):
        return ('non_operating', 'petty_cash', 'high', '备用金存取款项')
    return None


def _pair_internal_transfers(unmatched_rows, company_name, own_bank_names):
    """配对本公司不同银行账户之间同额、相邻日期（≤1天）的一出一入内部互转。"""
    own_norm = ai_memory.norm_text(company_name)
    inflows = [b for b in unmatched_rows if b.amount > ZERO and not b.project_id and b.net_remaining == abs(b.amount)]
    outflows = [b for b in unmatched_rows if b.amount < ZERO and not b.project_id and b.net_remaining == abs(b.amount)]
    used_in, used_out, pairs = set(), set(), []

    def is_own_cp(cp):
        n = ai_memory.norm_text(cp)
        if not n:
            return False
        if own_norm and (n == own_norm or (len(own_norm) >= 6 and own_norm in n)):
            return True
        return any(bname and bname in n for bname in own_bank_names)

    out_by_amt = defaultdict(list)
    for out_b in outflows:
        out_by_amt[out_b.net_remaining].append(out_b)

    for in_b in inflows:
        candidates = [
            o
            for o in out_by_amt.get(in_b.net_remaining, ())
            if o.pk not in used_out
            and o.account != in_b.account
            and abs((in_b.date - o.date).days) <= 1
            and (is_own_cp(in_b.counterparty) or is_own_cp(o.counterparty) or '互转' in f'{in_b.reason}{o.reason}')
        ]
        if len(candidates) == 1:
            out_b = candidates[0]
            used_in.add(in_b.pk)
            used_out.add(out_b.pk)
            pairs.append((in_b, out_b, in_b.net_remaining))
    return pairs, used_in | used_out


def analyze(actor, data=None):
    """聚类分析全量待认领无项目银行流水，返回可按组一键执行的清淤建议。"""
    require_role(actor, FINANCE)
    data = data if isinstance(data, dict) else {}
    use_ai = bool(data.get('use_ai'))

    company = Company.objects.filter(pk=1).first()
    company_name = company.name if company else ''
    own_accounts = list(BankAccount.objects.filter(is_active=True))
    own_bank_names = {ai_memory.norm_text(a.alias) for a in own_accounts if len(a.alias.strip()) >= 3}

    qs = (
        banking.with_remaining(BankRecord.objects.filter(void_reason='', project__isnull=True))
        .filter(net_remaining__gt=ZERO)
        .order_by('-date', '-pk')
    )
    all_rows = list(qs)
    needs_review_count = sum(1 for b in all_rows if not b.counterparty.strip())
    usable_rows = [b for b in all_rows if b.counterparty.strip()]

    # 1. 自动识别本方公户内部资金互转对冲
    pairs, paired_ids = _pair_internal_transfers(usable_rows, company_name, own_bank_names)
    clusters = []
    if pairs:
        pair_total = sum((amt for _, _, amt in pairs), ZERO)
        clusters.append(
            {
                'key': 'internal_offset:own',
                'direction': 'pair',
                'direction_label': '一出一入配对',
                'counterparty': company_name or '本公司公户互转',
                'count': len(pairs) * 2,
                'pair_count': len(pairs),
                'total_amount': f'{rounded(pair_total):.2f}',
                'sample_memo': f'{pairs[0][1].account[-4:]} → {pairs[0][0].account[-4:]}（{pairs[0][0].date}）',
                'action': 'internal_offset',
                'category': 'transfer',
                'action_label': '内部账户互转对冲',
                'confidence': 'high',
                'source': 'rule',
                'reason': '本公司不同银行账户同额、相邻日期一出一入自动配对抵消，不虚增收支',
                'executable': True,
                'default_checked': True,
                'bank_ids': [pk for in_b, out_b, _ in pairs for pk in (in_b.pk, out_b.pk)],
                'pairs': [
                    {'inflow': in_b.pk, 'outflow': out_b.pk, 'amount': f'{rounded(amt):.2f}'}
                    for in_b, out_b, amt in pairs
                ],
            }
        )

    # 识别有在办未结账款的已建档客户/供应商（这些应走项目收付款对账，不误归非经营）
    active_partner_norms = set()
    for name in Partner.objects.filter(is_active=True).values_list('name', flat=True):
        active_partner_norms.add(ai_memory.norm_text(name))
    open_entry_partners = set()
    for c_name, s_name in (
        Entry.objects.filter(cancelled=False)
        .exclude(project__status='cancelled')
        .values_list('project__customer__name', 'purchase__supplier__name')
    ):
        if c_name:
            open_entry_partners.add(ai_memory.norm_text(c_name))
        if s_name:
            open_entry_partners.add(ai_memory.norm_text(s_name))

    learned = ai_memory.recall_bank_dispositions()
    grouped = defaultdict(list)
    for b in usable_rows:
        if b.pk in paired_ids:
            continue
        direction = 'in' if b.amount > ZERO else 'out'
        cp_norm = ai_memory.norm_text(b.counterparty)
        grouped[(direction, cp_norm)].append(b)

    sorted_groups = sorted(
        grouped.items(),
        key=lambda item: (-sum((r.net_remaining for r in item[1]), ZERO), -len(item[1])),
    )[:MAX_CLUSTERS]

    pending_ai = []
    temp_clusters = []
    for (direction, cp_norm), rows in sorted_groups:
        cp_display = rows[0].counterparty
        total_amt = sum((r.net_remaining for r in rows), ZERO)
        memos = list(dict.fromkeys(r.reason for r in rows if r.reason and r.reason != '登记银行流水'))
        sample_memo = ' / '.join(memos[:2])[:120]
        ckey = f'{direction}:{hashlib.sha1(cp_norm.encode()).hexdigest()[:12]}'
        only_full = [r for r in rows if r.net_remaining == abs(r.amount)]

        # 代发工资过渡户：提示去工资表核销
        if re.search(r'代发过渡户|代发工资', f'{cp_display} {sample_memo}'):
            temp_clusters.append(
                {
                    'key': ckey,
                    'direction': direction,
                    'direction_label': '收入' if direction == 'in' else '支出',
                    'counterparty': cp_display,
                    'count': len(rows),
                    'total_amount': f'{rounded(total_amt):.2f}',
                    'sample_memo': sample_memo,
                    'action': 'payroll_hint',
                    'category': '',
                    'action_label': '建议补录工资表后核销',
                    'confidence': 'high',
                    'source': 'rule',
                    'reason': '代发工资过渡户支出，建议在「人事 → 工资核算」补齐对应月份工资表后直接核销',
                    'executable': False,
                    'default_checked': False,
                    'bank_ids': [r.pk for r in only_full],
                    'pairs': [],
                }
            )
            continue

        # 有在办项目账款的往来单位：提示走收付款/智能对账，绝不归为非经营
        if cp_norm in open_entry_partners:
            temp_clusters.append(
                {
                    'key': ckey,
                    'direction': direction,
                    'direction_label': '收入' if direction == 'in' else '支出',
                    'counterparty': cp_display,
                    'count': len(rows),
                    'total_amount': f'{rounded(total_amt):.2f}',
                    'sample_memo': sample_memo,
                    'action': 'operating_hint',
                    'category': '',
                    'action_label': '在办往来单位（走项目对账）',
                    'confidence': 'high',
                    'source': 'rule',
                    'reason': '该户名对应在办项目客户或供应商，请用「自动匹配 / AI 辅助对账」或先确认供应商对账单后核销',
                    'executable': False,
                    'default_checked': False,
                    'bank_ids': [r.pk for r in only_full],
                    'pairs': [],
                }
            )
            continue

        mem = learned.get(cp_norm)
        det = _deterministic_rule(direction, cp_display, sample_memo)
        chosen = None
        if mem:
            dtype, cat = mem['type'], mem['category']
            valid_dir = (dtype == 'company_expense' and direction == 'out') or (
                dtype == 'non_operating' and cat in (INCOMING_NON_OP if direction == 'in' else OUTGOING_NON_OP)
            )
            if valid_dir:
                src_label = '已学习规则' if mem.get('source') == 'learned' else '历史核销习惯'
                chosen = (dtype, cat, 'high', mem.get('source', 'learned'), f'按{src_label}自动归类')
        if not chosen and det:
            dtype, cat, conf, rsn = det
            chosen = (dtype, cat, conf, 'rule', rsn)

        entry_dict = {
            'key': ckey,
            'direction': direction,
            'direction_label': '收入' if direction == 'in' else '支出',
            'counterparty': cp_display,
            'count': len(only_full),
            'total_amount': f'{rounded(sum((r.net_remaining for r in only_full), ZERO)):.2f}',
            'sample_memo': sample_memo,
            'bank_ids': [r.pk for r in only_full],
            'pairs': [],
            '_known_partner': cp_norm in active_partner_norms,
        }
        if not only_full:
            continue
        if chosen:
            dtype, cat, conf, src, rsn = chosen
            label = (
                f'转公司费用 · {EXP_LABELS.get(cat, cat)}'
                if dtype == 'company_expense'
                else f'非经营往来 · {NON_OP_LABELS.get(cat, cat)}'
            )
            temp_clusters.append(
                {
                    **entry_dict,
                    'action': dtype,
                    'category': cat,
                    'action_label': label,
                    'confidence': conf,
                    'source': src,
                    'reason': rsn,
                    'executable': True,
                    'default_checked': conf == 'high' and not entry_dict['_known_partner'],
                }
            )
        else:
            pending_ai.append(entry_dict)

    ai_status = ai.status()
    ai_used = False
    ai_error = ''
    if use_ai and pending_ai and ai_status['ready']:
        batch = [c for c in pending_ai if not c['_known_partner']][:MAX_AI_CLUSTERS]
        if batch:
            prompt_rows = [
                {
                    'cluster_key': c['key'],
                    'direction': '收入' if c['direction'] == 'in' else '支出',
                    'counterparty': c['counterparty'],
                    'count': c['count'],
                    'total_amount': c['total_amount'],
                    'sample_memo': c['sample_memo'],
                }
                for c in batch
            ]
            try:
                ans = ai.ask(
                    TRIAGE_AI_RULES,
                    [f'待归类银行流水组：\n{prompt_rows}'],
                    TRIAGE_AI_SCHEMA,
                    actor=actor,
                    purpose='bank-triage',
                )[0]
                ai_used = True
                ai_map = {item['cluster_key']: item for item in ans.get('clusters', ())}
            except ai.AIError as exc:
                ai_error = exc.message
                ai_map = {}
            for c in pending_ai:
                hit = ai_map.get(c['key'])
                if hit and hit['action'] in {'non_operating', 'company_expense'}:
                    act, cat = hit['action'], hit['category']
                    valid = (act == 'company_expense' and c['direction'] == 'out' and cat in EXP_LABELS) or (
                        act == 'non_operating'
                        and cat in (INCOMING_NON_OP if c['direction'] == 'in' else OUTGOING_NON_OP)
                    )
                    if valid:
                        label = (
                            f'转公司费用 · {EXP_LABELS[cat]}'
                            if act == 'company_expense'
                            else f'非经营往来 · {NON_OP_LABELS[cat]}'
                        )
                        temp_clusters.append(
                            {
                                **c,
                                'action': act,
                                'category': cat,
                                'action_label': label,
                                'confidence': hit['confidence'],
                                'source': 'ai',
                                'reason': hit['reason'] or 'AI 辅助语义归类',
                                'executable': True,
                                'default_checked': False,
                            }
                        )
                        continue
                temp_clusters.append(
                    {
                        **c,
                        'action': 'manual',
                        'category': '',
                        'action_label': '历史往来 / 需人工确认',
                        'confidence': 'low',
                        'source': 'none',
                        'reason': '已建档往来单位但无在办账款（可能为建账前历史款项）'
                        if c['_known_partner']
                        else '未命中确定规则，可启用 AI 研判或手工选择归类',
                        'executable': False,
                        'default_checked': False,
                    }
                )
    else:
        for c in pending_ai:
            temp_clusters.append(
                {
                    **c,
                    'action': 'manual',
                    'category': '',
                    'action_label': '已建档历史往来' if c['_known_partner'] else '待 AI 研判或人工选类',
                    'confidence': 'low',
                    'source': 'none',
                    'reason': '往来单位无在办未结单据（疑似建账前历史收付）'
                    if c['_known_partner']
                    else '点击「AI 研判未知分组」获取分类建议，或直接在右侧下拉指定类别后批量执行',
                    'executable': not c['_known_partner'],
                    'default_checked': False,
                }
            )

    for c in temp_clusters:
        c.pop('_known_partner', None)
    clusters.extend(temp_clusters)

    exec_clusters = [c for c in clusters if c['executable'] and c['action'] != 'manual']
    return {
        'total_unmatched_count': len(all_rows),
        'needs_review_count': needs_review_count,
        'cluster_count': len(clusters),
        'ready_cluster_count': len(exec_clusters),
        'ready_row_count': sum(c['count'] for c in exec_clusters),
        'ai': {'ready': ai_status['ready'], 'name': ai_status['name'], 'used': ai_used, 'error': ai_error},
        'non_operating_options': [{'value': k, 'label': v} for k, v in NON_OP_LABELS.items()],
        'company_expense_options': [{'value': k, 'label': v} for k, v in EXP_LABELS.items()],
        'clusters': clusters,
    }


def apply(actor, key, data):
    """按财务勾选与确认的分组批量执行清淤，并把确认的对手方归类写入闭环记忆库。"""
    fields(data, {'items'})
    raw_items = data.get('items')
    if not isinstance(raw_items, list) or not raw_items:
        raise ValidationError({'items': '请至少勾选一组要批量处理的银行流水。'})

    parsed = []
    total_rows = 0
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValidationError({'items': {idx: '格式错误。'}})
        fields(item, {'action', 'category', 'bank_ids', 'pairs', 'counterparty', 'reason'})
        action = text(item, 'action', maximum=30)
        category = text(item, 'category', default='', maximum=30)
        cp = text(item, 'counterparty', default='', maximum=150)
        rsn = text(item, 'reason', default='', maximum=200)
        if action == 'internal_offset':
            pairs = item.get('pairs')
            if not isinstance(pairs, list) or not pairs:
                raise ValidationError({'items': {idx: '内部互转缺少配对明细。'}})
            clean_pairs = [
                (identity(p.get('inflow'), 'inflow'), identity(p.get('outflow'), 'outflow'), p.get('amount'))
                for p in pairs
                if isinstance(p, dict)
            ]
            total_rows += len(clean_pairs) * 2
            parsed.append((action, category, cp, rsn, [], clean_pairs))
        elif action in {'non_operating', 'company_expense'}:
            if action == 'non_operating' and category not in NON_OP_LABELS:
                raise ValidationError({'items': {idx: '请选择有效的非经营往来分类。'}})
            if action == 'company_expense' and category not in EXP_LABELS:
                raise ValidationError({'items': {idx: '请选择有效的公司运营费用分类。'}})
            bids = item.get('bank_ids')
            if not isinstance(bids, list) or not bids:
                raise ValidationError({'items': {idx: '缺少银行流水 ID 列表。'}})
            clean_ids = [identity(bid, 'bank') for bid in bids]
            total_rows += len(clean_ids)
            parsed.append((action, category, cp, rsn, clean_ids, []))
        else:
            raise ValidationError({'items': {idx: '不支持的批量清淤动作。'}})

    if total_rows > MAX_APPLY_ROWS:
        raise ValidationError({'items': f'单次批量清淤最多处理 {MAX_APPLY_ROWS} 笔流水，请分批确认。'})

    def execute(user):
        applied_rows = 0
        learned_count = 0
        with transaction.atomic():
            for g_idx, (action, category, cp, rsn, bank_ids, pairs) in enumerate(parsed):
                if action == 'internal_offset':
                    for p_idx, (in_id, out_id, amt) in enumerate(pairs):
                        sub_key = hashlib.sha256(f'{key}:off:{g_idx}:{p_idx}:{in_id}:{out_id}'.encode()).hexdigest()
                        banking.internal_transfer(
                            user,
                            f'triage-off:{sub_key}',
                            out_id,
                            {'counterpart': in_id, 'amount': str(amt), 'reason': rsn or '公户内部资金互转批量对冲'},
                        )
                        applied_rows += 2
                elif action == 'non_operating':
                    banks = {
                        b.pk: b
                        for b in banking.with_remaining(BankRecord.objects.filter(pk__in=bank_ids, void_reason=''))
                    }
                    for b_id in bank_ids:
                        b = banks.get(b_id)
                        if not b or b.net_remaining <= ZERO:
                            continue
                        sub_key = hashlib.sha256(f'{key}:nonop:{g_idx}:{b_id}'.encode()).hexdigest()
                        banking.match_non_operating(
                            user,
                            f'triage-nonop:{sub_key}',
                            b_id,
                            {
                                'kind': category,
                                'amount': f'{b.net_remaining:.2f}',
                                'reason': rsn or f'批量清淤：{NON_OP_LABELS[category]}',
                            },
                        )
                        applied_rows += 1
                    if cp:
                        ai_memory.remember_bank_disposition(cp, 'non_operating', category)
                        learned_count += 1
                elif action == 'company_expense':
                    banks = {
                        b.pk: b
                        for b in banking.with_remaining(BankRecord.objects.filter(pk__in=bank_ids, void_reason=''))
                    }
                    for b_id in bank_ids:
                        b = banks.get(b_id)
                        if not b or b.net_remaining <= ZERO or b.amount >= ZERO:
                            continue
                        sub_exp = hashlib.sha256(f'{key}:cexp:{g_idx}:{b_id}'.encode()).hexdigest()
                        title = (b.reason if b.reason and b.reason != '登记银行流水' else '') or (
                            f'{b.counterparty} {EXP_LABELS[category]}'
                        )
                        created_exp = expenses.create_company_expense(
                            user,
                            f'triage-exp:{sub_exp}',
                            {
                                'category': category,
                                'title': title[:150],
                                'amount': f'{b.net_remaining:.2f}',
                                'date': b.date.isoformat(),
                                'payee': b.counterparty[:150],
                                'note': f'由银行流水 #{b.pk}（{b.reference}）批量清淤登记',
                            },
                        )
                        sub_match = hashlib.sha256(f'{key}:cmatch:{g_idx}:{b_id}'.encode()).hexdigest()
                        banking.match_company_expense(
                            user,
                            f'triage-cmatch:{sub_match}',
                            b_id,
                            {
                                'company_expense': created_exp['id'],
                                'amount': f'{b.net_remaining:.2f}',
                                'reason': rsn or f'批量清淤核销公司费用：{title[:60]}',
                            },
                        )
                        applied_rows += 1
                    if cp:
                        ai_memory.remember_bank_disposition(cp, 'company_expense', category)
                        learned_count += 1
        return {
            'applied_rows': applied_rows,
            'learned_counterparties': learned_count,
            'applied_count': applied_rows,
            'learned_count': learned_count,
        }

    return perform(
        actor=actor,
        key=key,
        operation='bank.triage_apply',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
