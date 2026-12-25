"""BOM 单元材料预算：按装配单元设预算，对照本单元的采购占用和缺料估算（相当于一层 WBS）。

- 已采购：关联本单元 BOM 行的已批准采购，按（数量 − 取消 − 退货）× 单价；草稿和待批准的单独列为「待批」。
- 缺料估算：本单元 BOM 缺料数量 × 参考单价（有效协议价优先，其次最近一次成交价）；没有参考价的缺料单独计数。
- 预计 = 已采购 + 待批 + 缺料估算；超过单元预算时提示。从共享库存直接领用的物料不计入单元。
只作对照提示，不参与采购审批拦截（采购审批仍按项目材料预算检查）。
"""

from decimal import Decimal, InvalidOperation

from django.db.models import F, Sum
from django.db.models.functions import Round
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import MANAGERS, MONEY_READERS, PURCHASERS, require_project, require_role

from ..models import BOMLine, PurchaseLine
from . import buy_kinds
from .bom import demand
from .common import ZERO, audit, fields, project_action, rounded, save, state, text
from .procurement_rules import active_agreements

UNASSIGNED = '未分单元'
READERS = MONEY_READERS | PURCHASERS


def unit_name(value):
    return (value or '').strip() or UNASSIGNED


def reference_prices(item_ids):
    agreements = {}
    for (_, item_id), row in active_agreements(item_ids).items():
        agreements[item_id] = min(agreements.get(item_id, row.unit_price), row.unit_price)
    latest = {}
    for row in (
        PurchaseLine.objects.filter(item_id__in=item_ids, purchase__status__in=['approved', 'partial', 'received'])
        .order_by('item_id', '-purchase__order_date', '-purchase__created_at', '-pk')
        .values('item_id', 'unit_price')
    ):
        latest.setdefault(row['item_id'], row['unit_price'])
    return {item_id: agreements.get(item_id, latest.get(item_id)) for item_id in item_ids}


def report(user, project):
    require_role(user, READERS)
    require_project(user, project, READERS)
    lines = list(BOMLine.objects.filter(project=project).values('pk', 'assembly_unit', 'item_id'))
    units = {}
    for line in lines:
        units.setdefault(unit_name(line['assembly_unit']), set()).add(line['pk'])
    line_unit = {line['pk']: unit_name(line['assembly_unit']) for line in lines}
    totals = {unit: {'purchased': ZERO, 'pending': ZERO, 'estimate': ZERO, 'unpriced': 0} for unit in units}
    net = F('quantity') - F('cancelled_quantity') - F('returned_quantity')
    for row in (
        buy_kinds.scope(user, PurchaseLine.objects.filter(bom_line__in=line_unit), 'purchase__')
        .exclude(purchase__status='cancelled')
        .values('bom_line_id', 'purchase__status')
        .annotate(value=Sum(Round(net * F('unit_price'), 2)))
    ):
        key = 'pending' if row['purchase__status'] in ('draft', 'submitted') else 'purchased'
        totals[line_unit[row['bom_line_id']]][key] += row['value'] or ZERO
    shortages = [row for row in demand(project) if Decimal(row['shortage']) > ZERO]
    own = buy_kinds.Viewer(user).own_items({row['item'] for row in shortages})
    shortages = [row for row in shortages if row['item'] in own]
    prices = reference_prices(own)
    for row in shortages:
        unit = line_unit.get(row['bom_line'])
        if unit is None:
            continue
        price = prices.get(row['item'])
        if price is None:
            totals[unit]['unpriced'] += 1
        else:
            totals[unit]['estimate'] += rounded(Decimal(row['shortage']) * price)
    budgets = project.unit_budgets or {}
    rows, warnings = [], []
    for unit in sorted(units, key=lambda name: (name == UNASSIGNED, name)):
        current = totals[unit]
        projected = current['purchased'] + current['pending'] + current['estimate']
        budget = Decimal(budgets[unit]) if unit in budgets else None
        over = budget is not None and projected > budget
        if over:
            warnings.append(f'{unit}预计 ¥{rounded(projected)} 超出单元预算 ¥{budget}')
        rows.append(
            {
                'unit': unit,
                'lines': len(units[unit]),
                'budget': None if budget is None else str(budget),
                'purchased': str(rounded(current['purchased'])),
                'pending': str(rounded(current['pending'])),
                'estimate': str(rounded(current['estimate'])),
                'unpriced': current['unpriced'],
                'projected': str(rounded(projected)),
                'remaining': None if budget is None else str(rounded(budget - projected)),
                'over': over,
            }
        )
    configured = [Decimal(value) for value in budgets.values()]
    return {
        'rows': rows,
        'warnings': warnings,
        'budget_total': str(rounded(sum(configured, ZERO))) if configured else None,
        'materials_budget': None if project.budget_materials is None else str(project.budget_materials),
        'expected': budgets,
    }


def revise(actor, key, project_id, data):
    """项目经理按单元设预算；留空的单元表示不设。单元预算合计超过项目材料预算时拒绝。"""

    def execute(user, project):
        fields(data, {'budgets', 'reason', 'expected'})
        state(project, {'active', 'delivering', 'warranty'})
        # 并发保护用打开时的单元预算原值，不占用项目预算版本号，也不算作项目预算调整人。
        if data.get('expected') != (project.unit_budgets or {}):
            raise Conflict('单元预算已被他人更新，请刷新后重新编辑。')
        raw = data.get('budgets')
        if not isinstance(raw, dict):
            raise ValidationError({'budgets': '请按单元填写预算。'})
        known = {
            unit_name(value)
            for value in BOMLine.objects.filter(project=project).values_list('assembly_unit', flat=True)
        }
        values = {}
        for unit, amount in raw.items():
            if unit not in known:
                raise ValidationError({'budgets': f'单元「{unit}」不在本项目 BOM 中。'})
            if amount in (None, ''):
                continue
            try:
                value = Decimal(str(amount)).quantize(Decimal('0.01'))
            except (InvalidOperation, ValueError) as exc:
                raise ValidationError({'budgets': f'单元「{unit}」的预算不是有效金额。'}) from exc
            if value < ZERO or value > Decimal('9999999999'):
                raise ValidationError({'budgets': f'单元「{unit}」的预算须在 0 到 99 亿之间。'})
            values[unit] = str(value)
        total = sum((Decimal(value) for value in values.values()), ZERO)
        if project.budget_materials is not None and total > project.budget_materials:
            raise ValidationError(
                {'budgets': f'单元预算合计 ¥{total} 超过项目材料预算 ¥{project.budget_materials}，请先调整项目预算。'}
            )
        before = project.unit_budgets or {}
        if before == values:
            raise ValidationError('单元预算没有变化。')
        reason = text(data, 'reason', default='') or ('首次设置单元预算' if not before else '')
        if not reason:
            raise ValidationError({'reason': '调整单元预算请填写原因。'})
        project.unit_budgets = values
        save(project, user)
        return audit(user, 'project.unit_budget', project, before=before, after=values, reason=reason)

    return project_action(actor, key, 'project.unit_budget', project_id, data, MANAGERS, execute)
