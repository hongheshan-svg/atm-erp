"""项目进度与成本表现（挣值法的简化版）：用里程碑任务完成情况估算完成百分比，和预算、实际成本对照。

- 完成百分比：六个阶段各自按「已完成任务 / 未取消任务」计算，再按阶段权重加权；没有任务的阶段不参与，
  权重按其余阶段重新分摊。权重按非标设备的一般成本与工作量分布设定，见 WEIGHTS。
- 挣值 EV = 预算合计 × 完成百分比；实际成本 AC 与成本分析同口径；成本绩效 CPI = EV / AC（< 1 表示花钱快于进度）。
- 按当前效率推算完工成本 = AC / 完成百分比；项目经理填写的完工估算（forecast_total）仍单独显示，两者可对照。
- 预计毛利 = 合同额 − 完工成本（优先用项目经理的完工估算，没有时用效率推算）。
只读计算，不保存；未设预算或尚无任务时相应指标为空。
"""

from decimal import Decimal

from ..task_milestones import PHASES
from .common import rounded

ZERO = Decimal('0')
WEIGHTS = {'design': 15, 'purchase': 30, 'assembly': 25, 'test': 15, 'shipping': 5, 'site': 10}
STAGE_KINDS = {kind: (kind, 'install', 'acceptance') if kind == 'site' else (kind,) for kind, _ in PHASES}
CPI_WARNING = Decimal('0.9')


def completion(project):
    """{'percent': Decimal 0–1 或 None, 'stages': [...]}：按阶段权重加权的任务完成比例。"""
    tasks = list(
        project.tasks.filter(kind__in={kind for kinds in STAGE_KINDS.values() for kind in kinds})
        .exclude(status='cancelled')
        .values_list('kind', 'status')
    )
    stages, weighted, weights = [], ZERO, 0
    for kind, label in PHASES:
        rows = [status for task_kind, status in tasks if task_kind in STAGE_KINDS[kind]]
        done = sum(status == 'done' for status in rows)
        ratio = Decimal(done) / Decimal(len(rows)) if rows else None
        stages.append(
            {
                'key': kind,
                'label': label,
                'weight': WEIGHTS[kind],
                'done': done,
                'total': len(rows),
                'percent': None if ratio is None else str((ratio * 100).quantize(Decimal('0.1'))),
            }
        )
        if ratio is not None:
            weighted += ratio * WEIGHTS[kind]
            weights += WEIGHTS[kind]
    percent = weighted / weights if weights else None
    return {'percent': percent, 'stages': stages}


def performance(project, report):
    """在成本分析结果上追加进度与成本表现；report 为 budgets.analysis 的返回值。"""
    progress = completion(project)
    percent = progress['percent']
    actual = Decimal(report['actual_total'])
    budget = Decimal(report['budget_total']) if report.get('budget_total') is not None else None
    contract = project.contract_amount or ZERO
    earned = rounded(budget * percent) if budget is not None and percent is not None else None
    cpi = (earned / actual).quantize(Decimal('0.01')) if earned is not None and actual > ZERO else None
    eac = rounded(actual / percent) if percent and actual > ZERO else None
    manual = Decimal(report['forecast_total']) if report.get('forecast_total') else None
    basis = manual if manual is not None else eac
    margin = rounded(contract - basis) if basis is not None and contract > ZERO else None
    warnings = []
    if cpi is not None and cpi < CPI_WARNING:
        warnings.append(f'成本绩效 {cpi}：实际花费快于进度，按当前效率完工成本约 ¥{eac}')
    if budget is not None and eac is not None and eac > budget:
        warnings.append(f'按当前效率推算完工成本超预算 ¥{rounded(eac - budget)}')
    if margin is not None and margin < ZERO:
        warnings.append(f'预计亏损 ¥{-margin}（合同额 ¥{rounded(contract)}）')
    return {
        'completion': None if percent is None else str((percent * 100).quantize(Decimal('0.1'))),
        'stages': progress['stages'],
        'earned_value': None if earned is None else str(earned),
        'actual_cost': str(rounded(actual)),
        'cpi': None if cpi is None else str(cpi),
        'eac_by_efficiency': None if eac is None else str(eac),
        'eac_manual': None if manual is None else str(manual),
        'contract_amount': str(rounded(contract)),
        'projected_margin': None if margin is None else str(margin),
        'margin_basis': 'manual' if manual is not None else ('efficiency' if eac is not None else ''),
        'warnings': warnings,
    }
