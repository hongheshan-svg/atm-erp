"""标准装配单元 BOM 积木库与售前报价 BOM 成本卷算服务。"""

from decimal import Decimal

from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    BOM_WRITERS,
    MANAGERS,
    MONEY_READERS,
    OPERATION_ROLES,
    SALES,
    SALES_READERS,
    projects_for,
    require_role,
    require_sale,
    sales_for,
)

from ..models import BOMLine, Item, Project, PurchaseLine, SalesOrder, Stock, UnitTemplate, UnitTemplateLine
from .bom import BOM_STATES, revision
from .common import (
    ZERO,
    audit,
    average_price,
    fields,
    identity,
    number,
    price_text,
    project_action,
    purchase_price,
    rounded,
    save,
    state,
    text,
)
from .procurement_rules import active_agreements

TEMPLATE_READERS = OPERATION_ROLES | {'sales_manager'}
ROLLUP_READERS = SALES_READERS | MONEY_READERS | MANAGERS
HUNDRED = Decimal('100')
PRICE_SOURCE_LABELS = {
    'agreement': '协议价',
    'last_purchase': '最近采购价',
    'stock_avg': '库存均价',
    'manual': '手工核价',
    'unpriced': '待询价',
}


def _next_template_code():
    prefix = 'UT-'
    existing = UnitTemplate.all_objects.filter(code__startswith=prefix).values_list('code', flat=True)
    peak = 0
    for code in existing:
        tail = code[len(prefix) :]
        if tail.isdigit():
            peak = max(peak, int(tail))
    return f'{prefix}{peak + 1:04d}'


def serialize_template(tpl, *, include_lines=False):
    lines = list(tpl.lines.select_related('item').order_by('pk'))
    payload = {
        'id': tpl.pk,
        'code': tpl.code,
        'name': tpl.name,
        'category': tpl.category,
        'description': tpl.description,
        'source_project': tpl.source_project_id,
        'source_project_code': tpl.source_project.code if tpl.source_project_id else '',
        'source_unit': tpl.source_unit,
        'is_active': tpl.is_active,
        'line_count': len(lines),
        'updated_at': tpl.updated_at.isoformat() if tpl.updated_at else None,
    }
    if include_lines:
        payload['lines'] = [
            {
                'id': line.pk,
                'item': line.item_id,
                'item_code': line.item.code,
                'item_name': line.item.name,
                'specification': line.item.specification,
                'brand': line.item.brand,
                'part_type': line.item.part_type,
                'unit': line.item.unit,
                'is_active': line.item.is_active,
                'quantity': str(line.quantity),
                'note': line.note,
            }
            for line in lines
        ]
    return payload


def list_templates(user, params):
    require_role(user, TEMPLATE_READERS)
    qs = (
        UnitTemplate.objects.select_related('source_project')
        .prefetch_related('lines__item')
        .order_by('-is_active', 'code')
    )
    if str(params.get('active_only') or '').lower() in {'true', '1', 'yes'}:
        qs = qs.filter(is_active=True)
    category = str(params.get('category') or '').strip()
    if category:
        qs = qs.filter(category=category)
    search = str(params.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(code__icontains=search)
            | Q(name__icontains=search)
            | Q(category__icontains=search)
            | Q(description__icontains=search)
        )
    include_lines = str(params.get('include_lines') or '').lower() in {'true', '1', 'yes'}
    rows = list(qs)
    categories = sorted({row.category for row in rows if row.category})
    return {
        'count': len(rows),
        'categories': categories,
        'results': [serialize_template(row, include_lines=include_lines) for row in rows],
    }


def detail_template(user, pk):
    require_role(user, TEMPLATE_READERS)
    tpl = get_object_or_404(UnitTemplate.objects.select_related('source_project'), pk=pk)
    return serialize_template(tpl, include_lines=True)


def _validate_template_lines(raw_lines):
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ValidationError({'lines': '请至少添加一条模板物料明细。'})
    if len(raw_lines) > 300:
        raise ValidationError({'lines': '单个标准单元模板最多包含 300 条明细。'})
    prepared = []
    seen = set()
    for idx, row in enumerate(raw_lines):
        if not isinstance(row, dict):
            raise ValidationError({'lines': {idx: '明细格式不正确。'}})
        fields(row, {'item', 'quantity', 'note'})
        item_id = identity(row.get('item'), 'item')
        if item_id in seen:
            raise ValidationError({'lines': {idx: '同一标准单元模板内物料不能重复。'}})
        seen.add(item_id)
        qty = number(row.get('quantity'), 'quantity', 3, positive=True)
        note = text(row, 'note', default='', maximum=300)
        prepared.append((item_id, qty, note))
    items = {item.pk: item for item in Item.objects.filter(pk__in=list(seen))}
    if len(items) != len(seen):
        raise ValidationError({'lines': '部分物料不存在，请刷新后重试。'})
    return [(items[item_id], qty, note) for item_id, qty, note in prepared]


def create_template(actor, key, data):
    if not isinstance(data, dict):
        raise ValidationError('请求体必须为 JSON 对象。')

    def authorize(user):
        require_role(user, BOM_WRITERS)

    def execute(user):
        fields(data, {'code', 'name', 'category', 'description', 'lines'})
        name = text(data, 'name', maximum=120)
        code = text(data, 'code', default='', maximum=40) or _next_template_code()
        if UnitTemplate.all_objects.filter(code=code).exists():
            raise Conflict(f'标准单元编号 {code} 已存在，请更换编号。')
        category = text(data, 'category', default='', maximum=60)
        description = text(data, 'description', default='', maximum=500)
        parsed = _validate_template_lines(data.get('lines'))
        tpl = save(UnitTemplate(code=code, name=name, category=category, description=description), user)
        for item, qty, note in parsed:
            save(UnitTemplateLine(template=tpl, item=item, quantity=qty, note=note), user)
        audit(user, 'unit_template.create', tpl, lines=len(parsed))
        return serialize_template(tpl, include_lines=True)

    return perform(
        actor=actor,
        key=key,
        operation='unit_template.create',
        payload=data,
        authorize=authorize,
        execute=execute,
    )


def update_template(actor, key, pk, data):
    if not isinstance(data, dict):
        raise ValidationError('请求体必须为 JSON 对象。')

    def authorize(user):
        require_role(user, BOM_WRITERS)

    def execute(user):
        fields(data, {'name', 'category', 'description', 'is_active', 'lines'})
        tpl = get_object_or_404(UnitTemplate.objects.select_for_update(), pk=pk)
        if 'name' in data:
            tpl.name = text(data, 'name', maximum=120)
        if 'category' in data:
            tpl.category = text(data, 'category', default='', maximum=60)
        if 'description' in data:
            tpl.description = text(data, 'description', default='', maximum=500)
        if 'is_active' in data:
            if not isinstance(data['is_active'], bool):
                raise ValidationError({'is_active': '必须为布尔值。'})
            tpl.is_active = data['is_active']
        save(tpl, user)
        if 'lines' in data:
            parsed = _validate_template_lines(data.get('lines'))
            for old in UnitTemplateLine.objects.filter(template=tpl):
                old.soft_delete(user)
            for item, qty, note in parsed:
                save(UnitTemplateLine(template=tpl, item=item, quantity=qty, note=note), user)
        audit(user, 'unit_template.update', tpl)
        return serialize_template(tpl, include_lines=True)

    return perform(
        actor=actor,
        key=key,
        operation='unit_template.update',
        payload={'pk': pk, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def save_from_project(actor, key, project_id, data):
    """将已有项目 BOM 中的某个装配单元一键沉淀为标准单元模板。"""

    def execute(user, project):
        fields(data, {'assembly_unit', 'name', 'code', 'category', 'description', 'skip_inactive'})
        unit_name = text(data, 'assembly_unit', default='', maximum=100)
        skip_inactive = data.get('skip_inactive', True)
        if not isinstance(skip_inactive, bool):
            raise ValidationError({'skip_inactive': '必须为布尔值。'})
        bom_lines = list(
            BOMLine.objects.filter(project=project, assembly_unit=unit_name).select_related('item').order_by('pk')
        )
        if not bom_lines:
            raise Conflict('该项目下所选装配单元没有 BOM 明细。')
        kept = [line for line in bom_lines if not (skip_inactive and not line.item.is_active)]
        if not kept:
            raise Conflict('所选单元下全部物料均已停用，无法保存为标准单元模板。')
        name = text(data, 'name', default='', maximum=120) or (unit_name or f'{project.name}标准单元')
        code = text(data, 'code', default='', maximum=40) or _next_template_code()
        if UnitTemplate.all_objects.filter(code=code).exists():
            raise Conflict(f'标准单元编号 {code} 已存在，请更换编号。')
        category = text(data, 'category', default='', maximum=60)
        description = text(data, 'description', default='', maximum=500)
        tpl = save(
            UnitTemplate(
                code=code,
                name=name,
                category=category,
                description=description,
                source_project=project,
                source_unit=unit_name,
            ),
            user,
        )
        for line in kept:
            save(
                UnitTemplateLine(template=tpl, item=line.item, quantity=line.quantity, note=line.change_note[:300]),
                user,
            )
        audit(user, 'unit_template.from_project', tpl, project=project.pk, assembly_unit=unit_name, lines=len(kept))
        return serialize_template(tpl, include_lines=True)

    return project_action(actor, key, 'unit_template.from_project', project_id, data, BOM_WRITERS, execute)


def _merge_lines_into_project(user, project, incoming_rows, *, reason, skip_inactive=True):
    """通用 BOM 合并落库：同物料同单元累加，其余新增，逐行留存修订审计。"""
    existing = {(line.item_id, line.assembly_unit): line for line in BOMLine.objects.filter(project=project)}
    created = merged = skipped = 0
    for item, unit_name, qty in incoming_rows:
        if skip_inactive and not item.is_active:
            skipped += 1
            continue
        qty_q = qty.quantize(Decimal('0.001'))
        if qty_q <= ZERO:
            continue
        unit_clean = (unit_name or '')[:100]
        key_pair = (item.pk, unit_clean)
        current = existing.get(key_pair)
        if current is None:
            new_line = save(
                BOMLine(project=project, item=item, quantity=qty_q, assembly_unit=unit_clean, change_note=reason[:500]),
                user,
            )
            existing[key_pair] = new_line
            created += 1
        else:
            current.quantity += qty_q
            current.change_note = reason[:500]
            save(current, user)
            merged += 1
    if created == 0 and merged == 0:
        raise Conflict('所有物料均已停用或数量为零，未写入任何 BOM 明细。')
    return created, merged, skipped


def import_to_project(actor, key, project_id, data):
    """向项目 BOM 按套数导入一个标准单元模板（同物料同单元合并累加）。"""

    def execute(user, project):
        fields(data, {'template', 'sets', 'assembly_unit', 'skip_inactive', 'reason', 'expected_revision'})
        state(project, BOM_STATES)
        if project.is_stock_pool:
            raise Conflict('公共备库项目不维护 BOM。')
        expected = data.get('expected_revision')
        if expected is not None and expected != revision(project):
            raise Conflict('BOM 已改变，请刷新后重新导入标准单元。')
        tpl_id = identity(data.get('template'), 'template')
        tpl = get_object_or_404(UnitTemplate.objects, pk=tpl_id, is_active=True)
        sets = number(data.get('sets', '1'), 'sets', 3, positive=True)
        if sets > Decimal('1000'):
            raise ValidationError({'sets': '套数不能超过 1000。'})
        target_unit = text(data, 'assembly_unit', default='', maximum=100) or tpl.name[:100]
        skip_inactive = data.get('skip_inactive', True)
        if not isinstance(skip_inactive, bool):
            raise ValidationError({'skip_inactive': '必须为布尔值。'})
        reason = text(data, 'reason', default='') or f'导入标准单元 {tpl.code} {tpl.name} ×{sets}'
        tpl_lines = list(tpl.lines.select_related('item').order_by('pk'))
        if not tpl_lines:
            raise Conflict('该标准单元模板下暂无物料明细。')
        rows_in = [(line.item, target_unit, line.quantity * sets) for line in tpl_lines]
        created, merged, skipped = _merge_lines_into_project(
            user, project, rows_in, reason=reason, skip_inactive=skip_inactive
        )
        audit(
            user,
            'bom.import_unit_template',
            project,
            template=tpl.pk,
            template_code=tpl.code,
            sets=str(sets),
            assembly_unit=target_unit,
            created=created,
            merged=merged,
            skipped=skipped,
            reason=reason,
        )
        return {
            'project': project.pk,
            'template': tpl.pk,
            'created': created,
            'merged': merged,
            'skipped': skipped,
            'revision': revision(project),
        }

    return project_action(actor, key, 'bom.import_unit_template', project_id, data, BOM_WRITERS, execute)


def item_cost_lookup(item_ids):
    """按 协议价 → 最近采购价 → 库存均价 批量解析物料参考成本（3 次以内 O(1) 查询）。"""
    ids = list(set(item_ids))
    if not ids:
        return {}
    resolved = {}

    # 1. 有效协议价（同物料多家取最低有效协议价，便于保守成本卷算）
    agreements = active_agreements(ids)
    for (_sup_id, item_id), agr in agreements.items():
        current = resolved.get(item_id)
        if current is None or agr.unit_price < current['unit_price']:
            resolved[item_id] = {'unit_price': agr.unit_price, 'price_source': 'agreement'}

    remaining = [i for i in ids if i not in resolved]
    if remaining:
        # 2. 最近一次已批/部分收货/已收货采购单价
        for item_id, unit_price in (
            PurchaseLine.objects.filter(
                item_id__in=remaining,
                purchase__is_deleted=False,
                purchase__status__in=['approved', 'partial', 'received'],
            )
            .order_by('-purchase__order_date', '-purchase__created_at', '-pk')
            .values_list('item_id', 'unit_price')
        ):
            if item_id not in resolved:
                resolved[item_id] = {'unit_price': unit_price, 'price_source': 'last_purchase'}

    remaining = [i for i in ids if i not in resolved]
    if remaining:
        # 3. 当前在库加权平均成本
        for row in (
            Stock.objects.filter(item_id__in=remaining, quantity__gt=ZERO)
            .values('item_id')
            .annotate(qty=Sum('quantity'), val=Sum('value'))
        ):
            if row['qty'] and row['qty'] > ZERO:
                resolved[row['item_id']] = {
                    'unit_price': average_price(row['val'] / row['qty']),
                    'price_source': 'stock_avg',
                }

    return resolved


def rollup_cost(user, data):
    """售前报价 BOM 成本卷算：组合标准单元模板与历史参考项目 BOM，按协议价/最近价/库存均价估算材料成本。"""
    require_role(user, ROLLUP_READERS)
    if not isinstance(data, dict):
        raise ValidationError('请求体必须为 JSON 对象。')
    fields(
        data, {'unit_templates', 'source_projects', 'custom_lines', 'labor_cost', 'expense_cost', 'target_margin_pct'}
    )

    unit_templates_in = data.get('unit_templates') or []
    source_projects_in = data.get('source_projects') or []
    custom_lines_in = data.get('custom_lines') or []
    if (
        not isinstance(unit_templates_in, list)
        or not isinstance(source_projects_in, list)
        or not isinstance(custom_lines_in, list)
    ):
        raise ValidationError('模板、参考项目和自定义明细必须为数组。')

    # 汇总明细按 (item_id, assembly_unit) 合并数量；若 custom_lines 指定了 manual unit_price 则保留覆盖价。
    merged = {}
    manual_prices = {}

    # 1. 标准单元模板
    if unit_templates_in:
        tpl_ids = [identity(row.get('template'), 'template') for row in unit_templates_in]
        tpls = {
            t.pk: t for t in UnitTemplate.objects.filter(pk__in=tpl_ids, is_active=True).prefetch_related('lines__item')
        }
        for row in unit_templates_in:
            tid = identity(row.get('template'), 'template')
            tpl = tpls.get(tid)
            if tpl is None:
                raise ValidationError({'unit_templates': '所选标准单元模板不存在或已停用。'})
            sets = number(row.get('sets', '1'), 'sets', 3, positive=True)
            unit_name = text(row, 'unit_name', default='', maximum=100) or tpl.name[:100]
            for line in tpl.lines.all():
                if not line.item.is_active:
                    continue
                k = (line.item_id, unit_name)
                merged[k] = merged.get(k, ZERO) + (line.quantity * sets).quantize(Decimal('0.001'))

    # 2. 历史参考项目 BOM（只允许从本人可见的项目读取）
    if source_projects_in:
        readable = set(projects_for(user, Project.objects.all(), ROLLUP_READERS).values_list('pk', flat=True))
        # 销售经理也可复用自己经手签约项目
        readable |= set(
            sales_for(user, SalesOrder.objects.filter(project__isnull=False)).values_list('project_id', flat=True)
        )
        for row in source_projects_in:
            pid = identity(row.get('project'), 'project')
            if pid not in readable:
                raise ValidationError({'source_projects': '无权引用所选历史项目的 BOM。'})
            mult = number(row.get('multiplier', '1'), 'multiplier', 3, positive=True)
            prefix = text(row, 'unit_prefix', default='', maximum=40)
            for line in BOMLine.objects.filter(project_id=pid).select_related('item'):
                if not line.item.is_active:
                    continue
                unit_name = (f'{prefix}{line.assembly_unit}' if prefix else line.assembly_unit)[:100]
                k = (line.item_id, unit_name)
                merged[k] = merged.get(k, ZERO) + (line.quantity * mult).quantize(Decimal('0.001'))

    # 3. 手工补充/覆盖单价行
    for row in custom_lines_in:
        if not isinstance(row, dict):
            continue
        item_id = identity(row.get('item'), 'item')
        unit_name = text(row, 'assembly_unit', default='', maximum=100)
        qty = number(row.get('quantity', '1'), 'quantity', 3, positive=True)
        k = (item_id, unit_name)
        merged[k] = merged.get(k, ZERO) + qty
        if row.get('unit_price') not in (None, ''):
            manual_prices[k] = purchase_price(row.get('unit_price'))

    if not merged:
        raise ValidationError('请至少选择一个标准单元、参考项目或物料明细进行成本卷算。')

    item_ids = {item_id for item_id, _ in merged}
    items_map = {item.pk: item for item in Item.objects.filter(pk__in=list(item_ids))}
    prices = item_cost_lookup(item_ids)

    lines_out = []
    materials_total = ZERO
    unpriced_count = 0
    for (item_id, unit_name), qty in sorted(merged.items(), key=lambda x: (x[0][1], x[0][0])):
        item = items_map.get(item_id)
        if item is None:
            continue
        if (item_id, unit_name) in manual_prices:
            unit_price = manual_prices[(item_id, unit_name)]
            src = 'manual'
        elif item_id in prices:
            unit_price = prices[item_id]['unit_price']
            src = prices[item_id]['price_source']
        else:
            unit_price = None
            src = 'unpriced'
            unpriced_count += 1
        line_cost = rounded(qty * unit_price) if unit_price is not None else ZERO
        materials_total += line_cost
        lines_out.append(
            {
                'item': item.pk,
                'item_code': item.code,
                'item_name': item.name,
                'specification': item.specification,
                'brand': item.brand,
                'unit': item.unit,
                'assembly_unit': unit_name,
                'quantity': str(qty),
                'unit_price': price_text(unit_price) if unit_price is not None else None,
                'line_cost': f'{line_cost:.2f}',
                'price_source': src,
                'price_source_label': PRICE_SOURCE_LABELS[src],
            }
        )

    labor_cost = number(data.get('labor_cost', '0') or '0', 'labor_cost')
    expense_cost = number(data.get('expense_cost', '0') or '0', 'expense_cost')
    target_margin = number(data.get('target_margin_pct', '30') or '30', 'target_margin_pct', 1)
    if target_margin >= Decimal('95'):
        raise ValidationError({'target_margin_pct': '目标毛利率须小于 95%。'})
    total_cost = materials_total + labor_cost + expense_cost
    suggested_quote = rounded(total_cost / (Decimal('1') - target_margin / HUNDRED)) if total_cost > ZERO else ZERO

    return {
        'line_count': len(lines_out),
        'priced_count': len(lines_out) - unpriced_count,
        'unpriced_count': unpriced_count,
        'materials_total': f'{materials_total:.2f}',
        'labor_cost': f'{labor_cost:.2f}',
        'expense_cost': f'{expense_cost:.2f}',
        'total_cost': f'{total_cost:.2f}',
        'target_margin_pct': f'{target_margin:.1f}',
        'suggested_quote': f'{suggested_quote:.2f}',
        'lines': lines_out,
    }


def save_estimate_bom(actor, key, sale_id, data):
    """将卷算后的 BOM 估算明细写入未签约销售单，同步更新报价材料测算金额。"""
    if not isinstance(data, dict):
        raise ValidationError('请求体必须为 JSON 对象。')

    def authorize(user):
        require_role(user, SALES)

    def execute(user):
        fields(data, {'lines', 'estimate_labor', 'estimate_expenses'})
        sale = get_object_or_404(sales_for(user, SalesOrder.objects.select_for_update()), pk=sale_id)
        require_sale(user, sale)
        if sale.status not in {'draft', 'quoted'}:
            raise Conflict('仅需求中或已报价的销售单可保存报价估算 BOM。')
        raw_lines = data.get('lines')
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ValidationError({'lines': '请至少提供一条估算 BOM 明细。'})
        if len(raw_lines) > 500:
            raise ValidationError({'lines': '报价估算 BOM 最多保存 500 条明细。'})

        cleaned = []
        materials_total = ZERO
        item_ids = set()
        for idx, row in enumerate(raw_lines):
            if not isinstance(row, dict):
                raise ValidationError({'lines': {idx: '明细格式不正确。'}})
            item_id = identity(row.get('item'), 'item')
            qty = number(row.get('quantity'), 'quantity', 3, positive=True)
            unit_name = text(row, 'assembly_unit', default='', maximum=100)
            raw_price = row.get('unit_price')
            unit_price = purchase_price(raw_price) if raw_price not in (None, '') else None
            src = str(row.get('price_source') or ('manual' if unit_price is not None else 'unpriced'))
            if src not in PRICE_SOURCE_LABELS:
                src = 'manual'
            item_ids.add(item_id)
            cleaned.append((item_id, unit_name, qty, unit_price, src))

        items_map = {item.pk: item for item in Item.objects.filter(pk__in=list(item_ids))}
        if len(items_map) != len(item_ids):
            raise ValidationError({'lines': '部分物料不存在，请刷新后重试。'})

        snapshot = []
        for item_id, unit_name, qty, unit_price, src in cleaned:
            item = items_map[item_id]
            line_cost = rounded(qty * unit_price) if unit_price is not None else ZERO
            materials_total += line_cost
            snapshot.append(
                {
                    'item': item.pk,
                    'item_code': item.code,
                    'item_name': item.name,
                    'specification': item.specification,
                    'unit': item.unit,
                    'assembly_unit': unit_name,
                    'quantity': str(qty),
                    'unit_price': price_text(unit_price) if unit_price is not None else None,
                    'line_cost': f'{line_cost:.2f}',
                    'price_source': src,
                }
            )

        sale.estimate_bom = snapshot
        sale.estimate_materials = materials_total
        if data.get('estimate_labor') not in (None, ''):
            sale.estimate_labor = number(data.get('estimate_labor'), 'estimate_labor')
        elif sale.estimate_labor is None:
            sale.estimate_labor = ZERO
        if data.get('estimate_expenses') not in (None, ''):
            sale.estimate_expenses = number(data.get('estimate_expenses'), 'estimate_expenses')
        elif sale.estimate_expenses is None:
            sale.estimate_expenses = ZERO
        sale.estimated_by = user
        save(sale, user)
        audit(user, 'sale.save_estimate_bom', sale, lines=len(snapshot), estimate_materials=str(materials_total))
        return {
            'id': sale.pk,
            'line_count': len(snapshot),
            'estimate_materials': f'{sale.estimate_materials:.2f}',
            'estimate_labor': f'{sale.estimate_labor:.2f}',
            'estimate_expenses': f'{sale.estimate_expenses:.2f}',
        }

    return perform(
        actor=actor,
        key=key,
        operation='sale.save_estimate_bom',
        payload={'sale': sale_id, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def import_quote_bom(actor, key, project_id, data):
    """将关联销售单上保存的报价估算 BOM 一键转为项目正式 BOM（忽略价格字段，只导物料与数量）。"""

    def execute(user, project):
        fields(data, {'expected_revision', 'skip_inactive', 'reason'})
        state(project, BOM_STATES)
        if project.is_stock_pool:
            raise Conflict('公共备库项目不维护 BOM。')
        expected = data.get('expected_revision')
        if expected is not None and expected != revision(project):
            raise Conflict('BOM 已改变，请刷新后重试。')
        sale = getattr(project, 'sale', None)
        if sale is None or sale.is_deleted or not sale.estimate_bom:
            raise Conflict('该项目关联的销售单没有保存报价估算 BOM。')
        skip_inactive = data.get('skip_inactive', True)
        if not isinstance(skip_inactive, bool):
            raise ValidationError({'skip_inactive': '必须为布尔值。'})
        reason = text(data, 'reason', default='') or f'从销售报价 {sale.code} 导入估算 BOM'
        item_ids = {int(row['item']) for row in sale.estimate_bom if row.get('item')}
        items_map = {item.pk: item for item in Item.objects.filter(pk__in=list(item_ids))}
        rows_in = []
        for row in sale.estimate_bom:
            item = items_map.get(int(row['item']))
            if item is None:
                continue
            rows_in.append((item, str(row.get('assembly_unit') or ''), Decimal(str(row.get('quantity') or '0'))))
        created, merged, skipped = _merge_lines_into_project(
            user, project, rows_in, reason=reason, skip_inactive=skip_inactive
        )
        audit(
            user,
            'bom.import_quote_bom',
            project,
            sale=sale.pk,
            created=created,
            merged=merged,
            skipped=skipped,
            reason=reason,
        )
        return {
            'project': project.pk,
            'sale': sale.pk,
            'created': created,
            'merged': merged,
            'skipped': skipped,
            'revision': revision(project),
        }

    return project_action(actor, key, 'bom.import_quote_bom', project_id, data, BOM_WRITERS, execute)
