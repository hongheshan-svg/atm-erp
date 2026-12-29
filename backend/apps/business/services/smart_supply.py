"""BOM 缺口智能分包与高价异常预警服务：按有效协议价、历史成交供应商及准时率评级自动分组待采缺料。

安全边界：
1. 仅限 PURCHASERS 且拥有该项目采购权限，严格遵守标准件/非标件 buy_kinds 隔离；
2. 保留稳定 bom_line 关联，不跨单元合并明细；
3. 执行生成时 100% 委托给 supply.create_purchase（生成采购草稿，仍须走提交与预算审批）和 inquiries.create（生成询价单）。
"""

import hashlib
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.permissions import PURCHASERS, require_project, require_role

from ..models import Partner, Project, PurchaseLine
from . import bom, buy_kinds, inquiries, supply
from .common import ZERO, day, fields, identity, price_text, rounded, text
from .procurement_rules import active_agreements
from .supplier_score import supplier_grades


def _item_kind_of(row):
    cat = str(row.get('product_category') or '')
    if cat.startswith('1'):
        return 'custom'
    if cat.startswith('2'):
        return 'standard'
    return 'custom' if row.get('part_type') == 'custom' else 'standard'


def smart_split(actor, project_id):
    """按协议价 > 历史优质成交供应商自动分组项目未采 BOM 缺口，标出高于历史均价 >10% 或库房有呆滞料的明细。"""
    require_role(actor, PURCHASERS)
    project = get_object_or_404(Project.objects, pk=identity(project_id, 'project'))
    require_project(actor, project, PURCHASERS)

    limited_kind = buy_kinds.limited(actor)
    demand_data = bom.demand(project)
    demand_rows = demand_data.get('lines', ()) if isinstance(demand_data, dict) else demand_data
    shortage_rows = [
        row
        for row in demand_rows
        if Decimal(str(row.get('shortage') or '0')) > ZERO
        and row.get('is_active') is not False
        and (not limited_kind or _item_kind_of(row) == limited_kind)
    ]
    if not shortage_rows:
        return {
            'project': project.pk,
            'project_code': project.code,
            'total_shortage_lines': 0,
            'buckets': [],
            'unassigned': [],
        }

    today = timezone.localdate()
    item_ids = sorted({int(row['item']) for row in shortage_rows})
    agreements = active_agreements(item_ids, on=today)  # {(supplier_id, item_id): PriceAgreement}
    agr_by_item = defaultdict(list)
    for (_, iid), agr in agreements.items():
        if agr.supplier.is_active:
            agr_by_item[iid].append(agr)

    hist_lines = (
        PurchaseLine.objects.filter(
            item_id__in=item_ids,
            purchase__is_deleted=False,
            purchase__status__in=['approved', 'partial', 'received'],
            purchase__supplier__is_active=True,
        )
        .select_related('purchase__supplier')
        .order_by('-purchase__order_date', '-pk')
    )
    hist_by_item = defaultdict(list)
    supplier_ids = {agr.supplier_id for agrs in agr_by_item.values() for agr in agrs}
    for pl in hist_lines:
        if len(hist_by_item[pl.item_id]) < 12:
            hist_by_item[pl.item_id].append(pl)
            supplier_ids.add(pl.purchase.supplier_id)

    grades = supplier_grades(supplier_ids) if supplier_ids else {}
    grade_rank = {'A': 0, 'B': 1, 'C': 2, 'D': 3}

    buckets_map = {}
    unassigned = []
    default_due = (today + timedelta(days=7)).isoformat()

    for row in shortage_rows:
        iid = int(row['item'])
        qty = Decimal(str(row['shortage']))
        req_date = str(row.get('required_date') or '') or default_due
        warnings = []
        if row.get('stale_stock'):
            st = row['stale_stock']
            warnings.append(
                f'库房有呆滞库存 {st.get("quantity")} {row.get("unit") or ""}（闲置 {st.get("idle_days")} 天），建议先确认领用'
            )
        if row.get('cancelled_orders'):
            warnings.append('该物料曾取消过采购，再次下单请核对需求')

        hist = hist_by_item.get(iid, [])
        avg_price = (sum((h.unit_price for h in hist), ZERO) / len(hist)) if hist else None
        min_price = min((h.unit_price for h in hist), default=None)

        chosen_sup = None
        unit_price = None
        source = ''
        if agr_by_item.get(iid):
            best_agr = min(
                agr_by_item[iid],
                key=lambda a: (a.unit_price, grade_rank.get(grades.get(a.supplier_id, {}).get('grade', 'B'), 1), a.pk),
            )
            chosen_sup = best_agr.supplier
            unit_price = best_agr.unit_price
            source = '协议价'
        elif hist:
            # 优先最近成交且评级不低于 C 的供应商；若存在明显更低价供应商则在同物料历史中择优
            best_pl = min(
                hist[:5],
                key=lambda pl: (
                    grade_rank.get(grades.get(pl.purchase.supplier_id, {}).get('grade', 'B'), 1) >= 3,
                    pl.unit_price,
                ),
            )
            chosen_sup = best_pl.purchase.supplier
            unit_price = best_pl.unit_price
            source = '历史优选价'

        if unit_price is not None and avg_price is not None and unit_price > avg_price * Decimal('1.10'):
            warnings.append(f'建议单价 ¥{price_text(unit_price)} 高于历史均价 ¥{avg_price:.2f} 超过 10%')

        line_payload = {
            'bom_line': row['bom_line'],
            'item': iid,
            'item_code': row['item_code'],
            'item_name': row['item_name'],
            'specification': row.get('specification') or '',
            'assembly_unit': row.get('assembly_unit') or '',
            'unit': row.get('unit') or '件',
            'kind': _item_kind_of(row),
            'quantity': f'{qty:.3f}',
            'required_date': req_date,
            'unit_price': price_text(unit_price) if unit_price is not None else '',
            'avg_price': f'{avg_price:.2f}' if avg_price is not None else None,
            'min_price': price_text(min_price) if min_price is not None else None,
            'line_amount': f'{rounded(qty * unit_price):.2f}' if unit_price is not None else '0.00',
            'price_source': source,
            'warnings': warnings,
        }
        if chosen_sup is None:
            unassigned.append(line_payload)
            continue

        b = buckets_map.setdefault(
            chosen_sup.pk,
            {
                'supplier': chosen_sup.pk,
                'supplier_code': chosen_sup.code,
                'supplier_name': chosen_sup.name,
                'grade': grades.get(chosen_sup.pk, {}).get('grade', ''),
                'on_time_rate': grades.get(chosen_sup.pk, {}).get('on_time_rate'),
                'due_date': req_date,
                'lines': [],
                '_total': ZERO,
            },
        )
        b['lines'].append(line_payload)
        if req_date < b['due_date']:
            b['due_date'] = req_date
        if unit_price is not None:
            b['_total'] += rounded(qty * unit_price)

    buckets = []
    for b in sorted(buckets_map.values(), key=lambda x: (-len(x['lines']), x['supplier_name'])):
        tot = b.pop('_total')
        buckets.append(
            {
                **b,
                'line_count': len(b['lines']),
                'estimated_total': f'{tot:.2f}',
                'warning_count': sum(1 for ln in b['lines'] if ln['warnings']),
            }
        )

    return {
        'project': project.pk,
        'project_code': project.code,
        'total_shortage_lines': len(shortage_rows),
        'buckets': buckets,
        'unassigned': unassigned,
    }


def apply_smart_split(actor, key, project_id, data):
    """按采购员确认的分包方案一键批量创建采购单草稿，以及将无历史价物料转为询价单。"""
    require_role(actor, PURCHASERS)
    proj_id = identity(project_id, 'project')
    project = get_object_or_404(Project.objects, pk=proj_id)
    require_project(actor, project, PURCHASERS)
    fields(data, {'buckets', 'inquiry'})
    buckets = data.get('buckets') or []
    inquiry_cfg = data.get('inquiry')
    if not isinstance(buckets, list):
        raise ValidationError({'buckets': '分包列表格式不正确。'})
    if not buckets and not inquiry_cfg:
        raise ValidationError('请至少选择一组供应商生成采购草稿或生成询价单。')

    def execute(user):
        today_str = timezone.localdate().isoformat()
        default_due = (timezone.localdate() + timedelta(days=7)).isoformat()
        created_purchases = []
        created_inquiry = None
        with transaction.atomic():
            for idx, bucket in enumerate(buckets):
                if not isinstance(bucket, dict):
                    raise ValidationError({'buckets': {idx: '格式错误。'}})
                fields(bucket, {'supplier', 'due_date', 'note', 'lines'})
                sup = get_object_or_404(Partner.objects, pk=identity(bucket.get('supplier'), 'supplier'))
                due = str(day(bucket, 'due_date')) if bucket.get('due_date') else default_due
                raw_lines = bucket.get('lines')
                if not isinstance(raw_lines, list) or not raw_lines:
                    raise ValidationError({'buckets': {idx: '至少保留一行采购明细。'}})
                po_lines = []
                for l_idx, ln in enumerate(raw_lines):
                    if not isinstance(ln, dict):
                        raise ValidationError({'buckets': {idx: f'第 {l_idx + 1} 行格式错误。'}})
                    po_lines.append(
                        {
                            'item': identity(ln.get('item'), 'item'),
                            'bom_line': identity(ln.get('bom_line'), 'bom_line'),
                            'quantity': str(ln.get('quantity') or ''),
                            'unit_price': str(ln.get('unit_price') or '0'),
                            **({'due_date': ln['due_date']} if ln.get('due_date') else {}),
                        }
                    )
                sub_key = hashlib.sha256(f'{key}:po:{idx}:{sup.pk}'.encode()).hexdigest()
                res = supply.create_purchase(
                    user,
                    f'smart-split-po:{sub_key}',
                    {
                        'project': proj_id,
                        'supplier': sup.pk,
                        'order_date': today_str,
                        'due_date': due,
                        'from_demand': True,
                        'note': text(bucket, 'note', default='', maximum=300) or 'BOM 缺口智能分包草稿',
                        'lines': po_lines,
                    },
                )
                if res.get('split'):
                    created_purchases.extend(res['split'])
                else:
                    created_purchases.append({'id': res['id'], 'code': res.get('code', '')})

            if inquiry_cfg:
                if not isinstance(inquiry_cfg, dict):
                    raise ValidationError({'inquiry': '询价配置格式错误。'})
                fields(inquiry_cfg, {'title', 'due_date', 'note', 'lines'})
                inq_lines = [
                    {
                        'item': identity(ln.get('item'), 'item'),
                        'bom_line': identity(ln.get('bom_line'), 'bom_line'),
                        'quantity': str(ln.get('quantity') or ''),
                    }
                    for ln in (inquiry_cfg.get('lines') or [])
                    if isinstance(ln, dict)
                ]
                if inq_lines:
                    sub_inq = hashlib.sha256(f'{key}:inq:{proj_id}'.encode()).hexdigest()
                    created_inquiry = inquiries.create(
                        user,
                        f'smart-split-inq:{sub_inq}',
                        {
                            'project': proj_id,
                            'title': text(inquiry_cfg, 'title', default='', maximum=150)
                            or f'{project.code} 待询价缺料',
                            'due_date': inquiry_cfg.get('due_date') or default_due,
                            'note': text(inquiry_cfg, 'note', default='', maximum=300) or '智能分包无历史价物料转询价',
                            'lines': inq_lines,
                        },
                    )
        return {
            'purchases': created_purchases,
            'purchase_count': len(created_purchases),
            'inquiry': created_inquiry,
        }

    return perform(
        actor=actor,
        key=key,
        operation='bom.smart_split',
        payload={'project': proj_id, 'data': data},
        authorize=lambda user: (require_role(user, PURCHASERS), require_project(user, project, PURCHASERS)),
        execute=execute,
    )
