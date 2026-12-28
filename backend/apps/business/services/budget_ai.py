"""项目历史对标 AI 预算草案助手：综合签约报价测算、BOM/已发生底线与历史同类项目成本结构生成预算基线建议。

安全边界：
1. 严格校验 MANAGERS | MONEY_READERS 与项目可见范围（require_project）；
2. 只读建议，不自动改写项目预算，提交仍经由 budgets.revise 的乐观锁与原因审计；
3. 发往大模型的对标摘要仅含项目类型、台数、比例与脱敏编号，绝不外发客户名称。
"""

import json
import re
from decimal import ROUND_CEILING, Decimal

from django.shortcuts import get_object_or_404

from apps.accounts.models import User
from apps.core import ai
from apps.core.permissions import MANAGERS, MONEY_READERS, projects_for, require_project

from ..models import BOMLine, Project, TimeEntry
from . import budgets, finance, material_match
from .common import ZERO, rounded

HUNDRED = Decimal('100')
DEFAULT_RATIOS = {
    'materials': Decimal('0.52'),
    'labor': Decimal('0.14'),
    'expenses': Decimal('0.06'),
}

BUDGET_AI_RULES = """你是非标自动化装备企业的项目财务控制顾问，负责对程序算出的项目预算基线给出简明风控诊断。
请结合合同额、报价测算、当前已占用底线、历史同类项目成本占比与零时薪成员提示，输出：
1. rationale：1~2 句话说明推荐预算（材料/人工/费用）的结构合理性（80字内）；
2. risks：2~4 条具体可执行立项/执行控本提醒（每条45字内，不编造输入里没有的数字）。
"""

BUDGET_AI_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['rationale', 'risks'],
    'properties': {
        'rationale': {'type': 'string'},
        'risks': {'type': 'array', 'items': {'type': 'string'}},
    },
}


def _tokens(name):
    cleaned = re.sub(r'[\s\-_/（）()【】\[\]项目设备线体系统工作站]+', ' ', str(name or ''))
    parts = set()
    for seg in cleaned.split():
        if len(seg) >= 2:
            parts.add(seg.lower())
            for idx in range(len(seg) - 1):
                parts.add(seg[idx : idx + 2].lower())
    return parts


def _round_baseline(amount, floor_val):
    target = max(rounded(amount), rounded(floor_val))
    if target <= ZERO:
        return ZERO
    if target >= Decimal('1000'):
        stepped = (target / HUNDRED).to_integral_value(rounding=ROUND_CEILING) * HUNDRED
        return max(rounded(stepped), rounded(floor_val))
    return target


def _bom_estimate(actor, project):
    lines = list(BOMLine.objects.filter(project=project).values('item_id', 'quantity'))
    if not lines:
        return ZERO, 0, 0
    item_ids = sorted({row['item_id'] for row in lines})
    ref_map = material_match.reference_prices(actor, item_ids)
    total = ZERO
    priced_lines = 0
    for row in lines:
        info = ref_map.get(row['item_id']) or {}
        unit_str = info.get('agreement_price') or info.get('latest_price') or info.get('avg_price')
        if unit_str:
            total += rounded(Decimal(str(row['quantity'])) * Decimal(str(unit_str)))
            priced_lines += 1
    return rounded(total), len(lines), priced_lines


def _select_benchmarks(actor, project, contract_amount):
    candidates = list(
        projects_for(
            actor,
            Project.objects.filter(is_stock_pool=False)
            .exclude(pk=project.pk)
            .exclude(status__in=['draft', 'cancelled']),
            MANAGERS | MONEY_READERS,
        )
        .select_related('sale')
        .order_by('-id')[:60]
    )
    if not candidates:
        return []
    cand_ids = [p.pk for p in candidates]
    costs_map = finance.costs(cand_ids)
    comm_map = budgets.commitments(cand_ids)
    target_tokens = _tokens(project.name)

    scored = []
    for cand in candidates:
        act = {k: Decimal(v) for k, v in costs_map[cand.pk].items()}
        comm = comm_map.get(cand.pk, ZERO)
        mat_occ = rounded(budgets.material_actual(act) + comm)
        lab_occ = rounded(act['labor'])
        exp_occ = rounded(act['expenses'])
        occ_total = rounded(act['total'] + comm)
        has_budget = cand.budget_materials is not None
        b_mat = cand.budget_materials or ZERO
        b_lab = cand.budget_labor or ZERO
        b_exp = cand.budget_expenses or ZERO
        b_total = rounded(b_mat + b_lab + b_exp)
        if occ_total <= ZERO and b_total <= ZERO:
            continue

        eff_mat = max(mat_occ, b_mat) if cand.status == 'active' and has_budget else (mat_occ or b_mat)
        eff_lab = max(lab_occ, b_lab) if cand.status == 'active' and has_budget else (lab_occ or b_lab)
        eff_exp = max(exp_occ, b_exp) if cand.status == 'active' and has_budget else (exp_occ or b_exp)
        eff_total = rounded(eff_mat + eff_lab + eff_exp)
        if eff_total <= ZERO:
            continue

        c_sale = getattr(cand, 'sale', None)
        c_contract = (
            c_sale.contract_amount
            if (c_sale and not c_sale.is_deleted and c_sale.status == 'signed' and c_sale.contract_amount > ZERO)
            else ZERO
        )

        score = 0.0
        if cand.project_type == project.project_type:
            score += 40.0
        if cand.status in {'delivering', 'warranty', 'closed'}:
            score += 25.0
        if occ_total > ZERO:
            score += 10.0
        cand_tokens = _tokens(cand.name)
        if target_tokens and cand_tokens:
            overlap = len(target_tokens & cand_tokens) / max(1, min(len(target_tokens), len(cand_tokens)))
            score += overlap * 20.0
        if contract_amount > ZERO and c_contract > ZERO:
            closeness = Decimal('1') - min(
                Decimal('1'), abs(contract_amount - c_contract) / max(contract_amount, c_contract)
            )
            score += float(closeness) * 25.0

        margin_pct = (
            float(rounded((c_contract - eff_total) * HUNDRED / c_contract)) if c_contract > ZERO else None
        )
        scored.append(
            (
                score,
                {
                    'id': cand.pk,
                    'code': cand.code,
                    'name': cand.name,
                    'status': cand.status,
                    'status_label': cand.get_status_display(),
                    'contract_amount': f'{rounded(c_contract):.2f}',
                    'materials': f'{rounded(eff_mat):.2f}',
                    'labor': f'{rounded(eff_lab):.2f}',
                    'expenses': f'{rounded(eff_exp):.2f}',
                    'total_cost': f'{rounded(eff_total):.2f}',
                    'margin_pct': margin_pct,
                    '_contract': c_contract,
                    '_mat': eff_mat,
                    '_lab': eff_lab,
                    '_exp': eff_exp,
                },
            )
        )

    scored.sort(key=lambda item: (-item[0], -item[1]['id']))
    return [row for _, row in scored[:5]]


def suggest_budget(actor, project_id, *, use_ai=False):
    """生成单个项目的历史对标预算基线草案（只读，不落库）。"""
    project = get_object_or_404(Project.objects.select_related('sale', 'customer', 'manager'), pk=project_id)
    require_project(actor, project, MANAGERS | MONEY_READERS)

    sale = getattr(project, 'sale', None)
    has_signed_sale = bool(sale and not sale.is_deleted and sale.status == 'signed')
    contract_amount = sale.contract_amount if has_signed_sale else ZERO
    has_quote_est = bool(has_signed_sale and sale.estimate_materials is not None)

    actuals = {k: Decimal(v) for k, v in finance.cost(project).items()}
    committed = budgets.commitments([project.pk])[project.pk]
    mat_occupied = rounded(budgets.material_actual(actuals) + committed)
    lab_actual = rounded(actuals['labor'])
    exp_actual = rounded(actuals['expenses'])
    bom_est, bom_total_lines, bom_priced_lines = _bom_estimate(actor, project)

    mat_floor = max(mat_occupied, bom_est)
    lab_floor = lab_actual
    exp_floor = exp_actual

    raw_benchmarks = _select_benchmarks(actor, project, contract_amount)
    contract_benches = [b for b in raw_benchmarks if b['_contract'] > ZERO]

    if contract_benches:
        sum_contract = sum((b['_contract'] for b in contract_benches), ZERO)
        ratios = {
            'materials': sum((b['_mat'] for b in contract_benches), ZERO) / sum_contract,
            'labor': sum((b['_lab'] for b in contract_benches), ZERO) / sum_contract,
            'expenses': sum((b['_exp'] for b in contract_benches), ZERO) / sum_contract,
        }
        ratio_source = f'参考 {len(contract_benches)} 个历史同类项目实际/预算均值'
    else:
        ratios = dict(DEFAULT_RATIOS)
        ratio_source = '暂无历史签约对标项目，采用非标设备行业基准结构（材料 52% / 人工 14% / 费用 6%）'

    if contract_amount > ZERO:
        bench_mat = contract_amount * ratios['materials']
        bench_lab = contract_amount * ratios['labor']
        bench_exp = contract_amount * ratios['expenses']
        if has_quote_est:
            raw_mat = (sale.estimate_materials + bench_mat) / Decimal('2')
            raw_lab = ((sale.estimate_labor or ZERO) + bench_lab) / Decimal('2')
            raw_exp = ((sale.estimate_expenses or ZERO) + bench_exp) / Decimal('2')
            basis = f'综合签约报价测算（50%）与{ratio_source}（50%）'
        else:
            raw_mat, raw_lab, raw_exp = bench_mat, bench_lab, bench_exp
            basis = f'按合同额 ¥{contract_amount:,.2f} × {ratio_source}'
    elif raw_benchmarks:
        count_b = Decimal(len(raw_benchmarks))
        raw_mat = sum((b['_mat'] for b in raw_benchmarks), ZERO) / count_b
        raw_lab = sum((b['_lab'] for b in raw_benchmarks), ZERO) / count_b
        raw_exp = sum((b['_exp'] for b in raw_benchmarks), ZERO) / count_b
        basis = f'内部/无合同额项目，参考 {len(raw_benchmarks)} 个同类项目平均投入与当前 BOM 底线'
    else:
        raw_mat = max(mat_floor * Decimal('1.10'), Decimal('10000'))
        raw_lab = max(lab_floor * Decimal('1.10'), rounded(raw_mat * Decimal('0.25')))
        raw_exp = max(exp_floor * Decimal('1.10'), rounded(raw_mat * Decimal('0.10')))
        basis = '按当前 BOM / 已发生占用上浮 10% 测算基线'

    sug_mat = _round_baseline(raw_mat, mat_floor)
    sug_lab = _round_baseline(raw_lab, lab_floor)
    sug_exp = _round_baseline(raw_exp, exp_floor)
    sug_total = rounded(sug_mat + sug_lab + sug_exp)
    proj_margin = (
        float(rounded((contract_amount - sug_total) * HUNDRED / contract_amount))
        if contract_amount > ZERO
        else None
    )

    # 检测项目干系人与已记工时成员是否存在 0 时薪（呼应生产环境 26/26 人时薪为 0 的痛点）
    member_ids = {project.manager_id}
    member_ids.update(project.members.values_list('pk', flat=True))
    member_ids.update(TimeEntry.objects.filter(task__project=project).values_list('user_id', flat=True))
    zero_rate_members = [
        u.display_name or u.username
        for u in User.objects.filter(pk__in=member_ids, is_active=True, hourly_cost__lte=ZERO).order_by('pk')
    ]

    warnings = []
    if zero_rate_members:
        sample_names = '、'.join(zero_rate_members[:4]) + ('等' if len(zero_rate_members) > 4 else '')
        warnings.append(
            f'项目关联成员中有 {len(zero_rate_members)} 人（{sample_names}）尚未配置核算时薪（0 元/小时），'
            '人工实际成本会被低估，建议先在员工档案补齐时薪。'
        )
    if bom_total_lines and bom_priced_lines < bom_total_lines:
        warnings.append(
            f'当前 BOM 共 {bom_total_lines} 行，其中 {bom_total_lines - bom_priced_lines} 行尚无协议价或历史采购单价，'
            '材料预算请预留非标加工件询价浮动空间。'
        )
    if proj_margin is not None and proj_margin < 15.0:
        warnings.append(f'按推荐总预算测算预计毛利率仅 {proj_margin:.1f}%（低于 15% 警戒线），请重点核查材料选型与外包边界。')

    benchmarks_public = [
        {k: v for k, v in row.items() if not k.startswith('_')} for row in raw_benchmarks
    ]

    rationale = f'{basis}；已确保各项不低于当前已发生+在途与 BOM 估算底线。'
    risks = list(warnings)
    ai_used = False
    if use_ai and ai.status()['ready']:
        digest = {
            'project_code': project.code,
            'project_type': project.get_project_type_display(),
            'equipment_quantity': project.equipment_quantity,
            'contract_amount': f'{rounded(contract_amount):.2f}',
            'quote_estimate': {
                'materials': str(sale.estimate_materials),
                'labor': str(sale.estimate_labor),
                'expenses': str(sale.estimate_expenses),
            }
            if has_quote_est
            else None,
            'floors': {
                'materials_occupied': f'{mat_occupied:.2f}',
                'bom_estimate': f'{bom_est:.2f}',
                'labor_actual': f'{lab_actual:.2f}',
                'expenses_actual': f'{exp_actual:.2f}',
            },
            'suggested': {
                'materials': f'{sug_mat:.2f}',
                'labor': f'{sug_lab:.2f}',
                'expenses': f'{sug_exp:.2f}',
                'total': f'{sug_total:.2f}',
                'projected_margin_pct': proj_margin,
            },
            'benchmark_count': len(benchmarks_public),
            'zero_rate_member_count': len(zero_rate_members),
        }
        try:
            parsed, _ = ai.ask(
                BUDGET_AI_RULES,
                [json.dumps(digest, ensure_ascii=False)],
                BUDGET_AI_SCHEMA,
                actor=actor,
                purpose='budget-draft',
            )
            if parsed.get('rationale'):
                rationale = str(parsed['rationale']).strip()[:240]
            ai_risks = [str(r).strip()[:120] for r in (parsed.get('risks') or []) if str(r).strip()]
            for item in ai_risks[:4]:
                if item not in risks:
                    risks.append(item)
            ai_used = True
        except ai.AIError:
            pass

    return {
        'project': project.pk,
        'project_code': project.code,
        'project_name': project.name,
        'configured': project.budget_materials is not None,
        'budget_revision': project.budget_revision,
        'contract_amount': f'{rounded(contract_amount):.2f}',
        'suggested': {
            'materials': f'{sug_mat:.2f}',
            'labor': f'{sug_lab:.2f}',
            'expenses': f'{sug_exp:.2f}',
            'total': f'{sug_total:.2f}',
            'projected_margin_pct': proj_margin,
        },
        'floors': {
            'materials_occupied': f'{mat_occupied:.2f}',
            'bom_estimate': f'{bom_est:.2f}',
            'bom_total_lines': bom_total_lines,
            'bom_priced_lines': bom_priced_lines,
            'labor_actual': f'{lab_actual:.2f}',
            'expenses_actual': f'{exp_actual:.2f}',
        },
        'quote_estimate': {
            'materials': f'{rounded(sale.estimate_materials):.2f}',
            'labor': f'{rounded(sale.estimate_labor or ZERO):.2f}',
            'expenses': f'{rounded(sale.estimate_expenses or ZERO):.2f}',
        }
        if has_quote_est
        else None,
        'benchmarks': benchmarks_public,
        'zero_rate_members': zero_rate_members,
        'basis': basis,
        'rationale': rationale,
        'warnings': risks,
        'ai_used': ai_used,
    }
