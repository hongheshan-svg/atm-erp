"""采购助手：缺料到下单日、催货、低库存、搁置的采购草稿。

取数沿用选料下单、催货看板和安全库存的现有口径。唯一可确认执行的是按缺料生成采购草稿（不提交审批）；
供应商和单价只取有效协议价或上次已批采购，没有依据或有几家可选时只提醒，不替人选。
"""

import hashlib
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from apps.core.permissions import PURCHASERS, projects_for

from ...models import Partner, Project, PurchaseLine, PurchaseOrder
from .. import bom
from ..common import price_text
from ..inventory import low_stocks
from ..procurement_rules import active_agreements
from ..purchase_expedite import MAX_BATCH_LINES, batch_create, expedite_board
from ..supply import draft_owner_allowed, purchase_trail
from ..workbench import shortage_projects
from .base import Agent, Suggestion

FOLLOWED_DAYS = 3  # 这几天内跟进过的订单不再催
STALE_DRAFT_DAYS = 3


def _qty(value):
    return f'{Decimal(value).normalize():f}'


def _line_set(rows):
    """这张单子缺的是哪几行：多了新的缺料行算新的事，单纯天数变化不算。"""
    ids = ','.join(str(pk) for pk in sorted(row['bom_line'] for row in rows))
    return hashlib.sha256(ids.encode()).hexdigest()[:16]


def _price_basis(item_ids):
    """{物料ID: (供应商, 单价, 依据) 或 只有原因的字符串}。"""
    agreements = {}
    for (_, item_id), row in active_agreements(item_ids).items():
        if row.supplier.is_active and row.supplier.kind in ('supplier', 'both'):
            agreements.setdefault(item_id, []).append(row)
    last = {}
    for line in (
        PurchaseLine.objects.filter(
            item_id__in=item_ids,
            unit_price__gt=0,
            purchase__is_deleted=False,
            purchase__status__in=['approved', 'partial', 'received'],
        )
        .select_related('purchase__supplier')
        .order_by('item_id', '-purchase__order_date', '-purchase_id', '-pk')
        .distinct('item_id')
    ):
        last[line.item_id] = line
    result = {}
    for item_id in item_ids:
        rows = agreements.get(item_id, [])
        line = last.get(item_id)
        if len(rows) == 1:
            result[item_id] = (rows[0].supplier, price_text(rows[0].unit_price), '有效协议价')
        elif rows:
            result[item_id] = f'有 {len(rows)} 家供应商的协议价，需要你选一家'
        elif line and line.purchase.supplier.is_active and line.purchase.supplier.kind in ('supplier', 'both'):
            result[item_id] = (
                line.purchase.supplier,
                price_text(line.unit_price),
                f'上次采购单 {line.purchase.original_po}',
            )
        else:
            result[item_id] = '没有协议价，也没有可参照的历史采购'
    return result


def _shortages(user, today):
    due = []
    for entry in shortage_projects(user):
        project = Project.objects.get(pk=entry['id'])
        for row in bom.demand(project):
            if Decimal(row['shortage']) > 0 and row['is_active'] and row['order_by']:
                if row['order_by'] <= today.isoformat():
                    due.append((project, row))
    basis = _price_basis({row['item'] for _, row in due})
    orders, manual = {}, {}
    for project, row in due:
        found = basis[row['item']]
        if isinstance(found, str):
            manual.setdefault(project, []).append((row, found))
        else:
            orders.setdefault((project, found[0]), []).append((row, found[1], found[2]))

    def late(rows):
        return any(r['order_by'] < today.isoformat() or r['required_date'] <= today.isoformat() for r in rows)

    def label(row):
        place = f'（{row["assembly_unit"]}）' if row['assembly_unit'] else ''
        return f'{row["item_code"]} {row["item_name"]}{place}'

    def need(row):
        return f'缺 {_qty(row["shortage"])} {row["unit"]}，需求日期 {row["required_date"]}'

    def since(rows):
        return f'最晚下单日最早是 {min(r["order_by"] for r in rows)}（需求日期减采购周期），现在还缺料。'

    for (project, supplier), lines in orders.items():
        lines = sorted(lines, key=lambda x: (x[0]['required_date'], x[0]['bom_line']))[:MAX_BATCH_LINES]
        rows = [row for row, _, _ in lines]
        yield Suggestion(
            kind='order_shortage',
            key=f'order:{project.pk}:{supplier.pk}:{_line_set(rows)}',
            title=f'{project.code} 有 {len(lines)} 项缺料该下单了：{supplier.name}',
            reason=since(rows) + '确认后只生成采购草稿，不提交审批。',
            facts=(
                ('项目', f'{project.code} {project.name}'),
                ('供应商', supplier.name),
                *((label(row), f'{need(row)}，单价 {price}（{source}）') for row, price, source in lines),
            ),
            link=f'/bom?project={project.pk}&view=purchase',
            payload={
                'supplier': supplier.pk,
                'lines': [
                    {
                        'project': project.pk,
                        'item': row['item'],
                        'bom_line': row['bom_line'],
                        'quantity': row['shortage'],
                        'unit_price': price,
                        'lead_days': row['lead_days'],
                    }
                    for row, price, _ in lines
                ],
            },
            urgent=late(rows),
        )
    for project, lines in manual.items():
        rows = [row for row, _ in lines]
        yield Suggestion(
            kind='shortage_manual',
            key=f'shortage:{project.pk}:{_line_set(rows)}',
            title=f'{project.code} 有 {len(lines)} 项缺料该下单了，需要你定供应商和单价',
            reason=since(rows) + '系统没有足够依据，不代选供应商。',
            facts=tuple((label(row), f'{need(row)}；{why}') for row, why in lines),
            link=f'/bom?project={project.pk}&view=purchase',
            urgent=late(rows),
        )


def _chase_message(supplier, lines):
    greeting = f'{supplier["contact"] or supplier["supplier_name"]}您好，以下订单请帮忙确认发货进度：'
    rows = []
    for index, (line, waiting) in enumerate(lines, 1):
        spec = ' / '.join(
            part
            for part in (line['specification'], line['drawing_number'] and f'图号 {line["drawing_number"]}')
            if part
        )
        late = f'（已逾期 {line["overdue_days"]} 天）' if line['overdue'] else ''
        rows.append(
            f'{index}. 采购单 {line["purchase_code"]}｜{line["item_name"]}{f"（{spec}）" if spec else ""}'
            f'｜未到 {_qty(waiting)} {line["unit"]}｜交期 {line["due_date"]}{late}'
        )
    return '\n'.join([greeting, *rows, '请回复预计发出日期或快递单号，谢谢！'])


def _chase(user, today):
    # 按采购单一条：跟进记录是记在单上的，别的订单逾期不会被这张单的“不用处理”盖住。
    recent = (today - timedelta(days=FOLLOWED_DAYS)).isoformat()
    for supplier in expedite_board(user, {'scope': '3d'})['suppliers']:
        orders = {}
        for line in supplier['lines']:
            note = line['latest_note']
            # 已到货待检的部分不用再催。
            waiting = Decimal(line['open_quantity']) - Decimal(line['pending_quantity'])
            if waiting > 0 and not (note and note['date'][:10] > recent):
                orders.setdefault(line['purchase'], []).append((line, waiting))
        for purchase, lines in orders.items():
            late = sum(line['overdue'] for line, _ in lines)
            code = lines[0][0]['purchase_code']
            yield Suggestion(
                kind='chase',
                key=f'chase:{purchase}',
                title=f'催货：{supplier["supplier_name"]} {code}（{len(lines)} 行）',
                reason=f'已逾期 {late} 行，3 天内到期 {len(lines) - late} 行，最近 {FOLLOWED_DAYS} 天没有跟进记录。',
                facts=tuple(
                    (line['item_name'], f'未到 {_qty(waiting)} {line["unit"]}，交期 {line["due_date"]}')
                    for line, waiting in lines
                ),
                link='/purchases?section=expedite',
                message=_chase_message(supplier, lines),
                urgent=late > 0,
            )


def _low_stock(user):
    for row in low_stocks(user)['results']:
        unit = row['unit']
        yield Suggestion(
            kind='low_stock',
            key=f'stock:{row["item"]}',
            title=f'补货：{row["item_code"]} {row["item_name"]}',
            reason='在库加备库在途低于安全库存。',
            facts=(
                ('安全库存', f'{_qty(row["safety_stock"])} {unit}'),
                ('在库', f'{_qty(row["on_hand"])} {unit}'),
                ('备库在途', f'{_qty(row["incoming"])} {unit}'),
                ('缺口', f'{_qty(row["deficit"])} {unit}'),
            ),
            link='/inventory?section=low-stock',
            urgent=Decimal(row['on_hand']) <= 0,
        )


def _drafts(user, today):
    purchases = list(
        PurchaseOrder.objects.filter(
            status='draft',
            project__in=projects_for(user, Project.objects.all(), PURCHASERS),
            project__status__in=['active', 'delivering', 'warranty'],
        )
        .select_related('project', 'supplier')
        .prefetch_related('project__members')
        .order_by('pk')
    )
    trail = purchase_trail(purchases)
    stale_before = today - timedelta(days=STALE_DRAFT_DAYS)
    for purchase in purchases:
        if not draft_owner_allowed(user, purchase):
            continue
        returned = trail[purchase.pk]['returned']
        changed = timezone.localdate(purchase.updated_at)
        if not returned and changed > stale_before:
            continue
        facts = (
            ('供应商', purchase.supplier.name),
            ('项目', f'{purchase.project.code} {purchase.project.name}'),
            ('最后修改', changed.isoformat()),
        )
        if returned:
            facts += ((f'{returned["action"]}原因', returned['reason'] or '未写明'),)
        yield Suggestion(
            kind='returned_purchase' if returned else 'stale_draft',
            key=f'draft:{purchase.pk}',
            title=f'{purchase.code} {"退回待修改" if returned else "还是草稿"}：{purchase.supplier.name}',
            reason=f'{returned["action"]}后还没有重新提交。'
            if returned
            else f'已经 {(today - changed).days} 天没有动过，也没提交审批。',
            facts=facts,
            link=f'/projects/{purchase.project_id}?tab=purchases&resource=purchases&focus={purchase.pk}',
            urgent=bool(returned),
        )


def collect(user, today):
    return [*_shortages(user, today), *_chase(user, today), *_low_stock(user), *_drafts(user, today)]


def order_shortage(actor, key, payload):
    """按确认时的日期填交期（今天加采购周期），走批量下单服务生成草稿；缺口、协议和权限在那里重新校验。"""
    today = timezone.localdate()
    lines, latest = [], today
    for row in payload['lines']:
        due: date = today + timedelta(days=row['lead_days'])
        latest = max(latest, due)
        lines.append({**{k: v for k, v in row.items() if k != 'lead_days'}, 'due_date': due.isoformat()})
    supplier = Partner.objects.get(pk=payload['supplier'])
    result = batch_create(
        actor,
        key,
        {'supplier': supplier.pk, 'due_date': latest.isoformat(), 'note': '按采购助手建议生成', 'lines': lines},
    )
    codes = '、'.join(order['code'] for order in result['orders'])
    return {
        'detail': f'已生成采购草稿 {codes}，请核对交期和账期后提交审批。',
        'orders': [{'id': o['id'], 'code': o['code'], 'project': o['project']} for o in result['orders']],
    }


AGENT = Agent(
    name='purchasing',
    label='采购助手',
    about='缺料到下单日、逾期和快到期的订单、低于安全库存、搁置的采购草稿。缺料可确认生成采购草稿，催货消息供复制。',
    roles=frozenset({'purchaser', 'purchase_manager'}),
    kinds={
        'order_shortage': '缺料下单',
        'shortage_manual': '缺料待定供应商',
        'chase': '催货',
        'low_stock': '安全库存',
        'returned_purchase': '退回修改',
        'stale_draft': '草稿搁置',
    },
    collect=collect,
    apply={'order_shortage': order_shortage},
)
