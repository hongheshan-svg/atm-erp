"""采购助手：缺料到下单日、催货、低库存、搁置的采购草稿。

取数沿用选料下单、催货看板和安全库存的现有口径。直接办的有：缺料和补货生成采购草稿、没有价格依据的
建询价单、发催货邮件。供应商和单价只取有效协议价或上次已批采购；选供应商、定价、提交和审批都由人做。
"""

import hashlib
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from apps.core.api import Conflict
from apps.core.permissions import PURCHASERS, projects_for

from ...models import InquiryLine, Item, Project, PurchaseLine, PurchaseOrder
from .. import bom, buy_kinds, inquiries
from ..autopilot.purchases import approved_since
from ..common import price_text
from ..inventory import low_stocks
from ..procurement_rules import active_agreements
from ..purchase_expedite import MAX_BATCH_LINES, expedite_board, record_expedite
from ..supply import create_purchase, draft_owner_allowed, purchase_trail
from ..workbench import shortage_projects
from .base import Agent, Suggestion
from .desk import Desk

FOLLOWED_DAYS = 3  # 这几天内跟进过的订单不再催
STALE_DRAFT_DAYS = 3
STALE_DEMAND_DAYS = 30  # 需求日期早于这么多天的多为历史补录或常备耗材，不自动按上次供应商生成下单建议
LETTER_DAYS = 6  # 自动批准后几天内还没发出订单的继续发
NO_BASIS = '没有协议价，也没有可参照的历史采购'


def _qty(value):
    return f'{Decimal(value).normalize():f}'


def _line_set(rows):
    """这张单子缺的是哪几行：多了新的缺料行算新的事，单纯天数变化不算。"""
    ids = ','.join(str(pk) for pk in sorted(row['bom_line'] for row in rows))
    return hashlib.sha256(ids.encode()).hexdigest()[:16]


def _price_basis(item_ids):
    """{物料ID: (供应商, 单价, 依据) 或 只有原因的字符串}。

    同型号存在多家有效协议价或多家历史成交供应商时，一律返回说明文字交由人工选择，不自动归为其中一家。
    """
    agreements = {}
    for (_, item_id), row in active_agreements(item_ids).items():
        if row.supplier.is_active and row.supplier.kind in ('supplier', 'both'):
            agreements.setdefault(item_id, []).append(row)
    history = {}
    for line in (
        PurchaseLine.objects.filter(
            item_id__in=item_ids,
            unit_price__gt=0,
            purchase__is_deleted=False,
            purchase__status__in=['approved', 'partial', 'received'],
            purchase__supplier__is_active=True,
            purchase__supplier__kind__in=['supplier', 'both'],
        )
        .select_related('purchase__supplier')
        .order_by('item_id', '-purchase__order_date', '-purchase_id', '-pk')
    ):
        bucket = history.setdefault(line.item_id, {})
        if line.purchase.supplier_id not in bucket:
            bucket[line.purchase.supplier_id] = line
    result = {}
    for item_id in item_ids:
        rows = agreements.get(item_id, [])
        hist_lines = list(history.get(item_id, {}).values())
        if len(rows) == 1:
            result[item_id] = (rows[0].supplier, price_text(rows[0].unit_price), '有效协议价')
        elif rows:
            result[item_id] = f'有 {len(rows)} 家供应商的协议价，需要你选一家'
        elif len(hist_lines) > 1:
            names = '、'.join(ln.purchase.supplier.name for ln in hist_lines[:3])
            if len(hist_lines) > 3:
                names += ' 等'
            result[item_id] = (
                f'历史向 {len(hist_lines)} 家供应商采购过（{names}），同型号不同供应商不能自动合单，需要你选定供应商和单价'
            )
        elif len(hist_lines) == 1:
            line = hist_lines[0]
            result[item_id] = (
                line.purchase.supplier,
                price_text(line.unit_price),
                f'上次采购单 {line.purchase.original_po}',
            )
        else:
            result[item_id] = NO_BASIS
    return result


def _buyers(desk, projects, item_ids):
    """缺料归谁：先看谁最近给这个项目下过单，再看谁最近买过这些物料。"""
    team = [person.pk for person in desk.team]
    placed = PurchaseOrder.objects.filter(created_by__in=team).exclude(status='cancelled')
    by_project = {
        (project, kind): person
        for project, kind, person in placed.filter(project__in=projects)
        .order_by('project_id', 'kind', '-order_date', '-pk')
        .distinct('project_id', 'kind')
        .values_list('project_id', 'kind', 'created_by_id')
    }
    by_item = dict(
        PurchaseLine.objects.filter(item_id__in=item_ids, purchase__in=placed)
        .order_by('item_id', '-purchase__order_date', '-purchase_id', '-pk')
        .distinct('item_id')
        .values_list('item_id', 'purchase__created_by_id')
    )
    people = {person.pk: person for person in desk.team}

    def buyer(project, items, kind):
        found = [by_project.get((project, kind)), *(by_item.get(item) for item in items)]
        return next((pk for pk in found if pk and buy_kinds.allowed(people[pk], kind)), None)

    return buyer


def _open_requests(user, projects, items):
    lines = InquiryLine.objects.filter(
        inquiry__project_id__in=projects, inquiry__status='open', inquiry__is_deleted=False, item_id__in=items
    )
    return {
        (line.inquiry.project_id, line.item_id, line.bom_line_id): inquiries.code(line.inquiry)
        for line in buy_kinds.scope(user, lines, 'inquiry__').select_related('inquiry')
    }


def _asked(requests, project, row):
    # 旧询价没有单元归属，按项目和物料保守拦截，交给采购核对。
    key = project.pk, row['item']
    return requests.get((*key, row['bom_line'])) or requests.get((*key, None))


def _check_request(user, project, lines):
    """项目锁内复核。排队期间可能已领退料、调价、换版或另有人先询价。"""
    today = timezone.localdate()
    items = {item.pk for item, _, _ in lines}
    pending = _open_requests(user, [project.pk], items)
    basis = _price_basis(items)
    demand = {row['bom_line']: row for row in bom.demand(project)}
    for item, line, quantity in lines:
        row = demand.get(line.pk) if line else None
        if (
            project.status not in {'active', 'delivering'}
            or not row
            or row['item'] != item.pk
            or not row['is_active']
            or not row['order_by']
            or row['order_by'] > today.isoformat()
            or not row['required_date']
            or row['required_date'] < (today - timedelta(days=STALE_DEMAND_DAYS)).isoformat()
            or Decimal(row['shortage']) != quantity
            or basis[item.pk] != NO_BASIS
            or _asked(pending, project, row)
        ):
            raise Conflict('缺料、价格依据或在询情况已变化，请重新检查后再询价。')


def _shortages(user, today, desk):
    due = []
    for entry in shortage_projects(user):
        project = Project.objects.get(pk=entry['id'])
        for row in bom.demand(project):
            if Decimal(row['shortage']) > 0 and row['is_active'] and row['order_by']:
                if row['order_by'] <= today.isoformat():
                    due.append((project, row))
    kinds = {
        pk: buy_kinds.item_kind(item) for pk, item in Item.objects.in_bulk({row['item'] for _, row in due}).items()
    }
    due = [(project, row) for project, row in due if buy_kinds.allowed(user, kinds[row['item']])]
    basis = _price_basis(set(kinds))
    asked = _open_requests(user, {project.pk for project, _ in due}, {row['item'] for _, row in due})
    buyer = _buyers(desk, {project.pk for project, _ in due}, set(basis))
    stale_cutoff = (today - timedelta(days=STALE_DEMAND_DAYS)).isoformat()
    orders, manual, unpriced = {}, {}, {}
    for project, row in due:
        found, kind = basis[row['item']], kinds[row['item']]
        if row.get('required_date') and row['required_date'] < stale_cutoff:
            why = f'需求日期早于 {STALE_DEMAND_DAYS} 天前（历史或常备耗材缺口），请人工核对后再下单'
            manual.setdefault((project, kind), []).append((row, why))
        elif code := _asked(asked, project, row):
            manual.setdefault((project, kind), []).append((row, f'已在询价单 {code} 里，等报价后定标'))
        elif found == NO_BASIS:
            unpriced.setdefault((project, kind), []).append(row)
        elif isinstance(found, str):
            manual.setdefault((project, kind), []).append((row, found))
        else:
            orders.setdefault((project, found[0], kind), []).append((row, found[1], found[2]))

    def late(rows):
        return any(r['order_by'] < today.isoformat() or r['required_date'] <= today.isoformat() for r in rows)

    def label(row):
        place = f'（{row["assembly_unit"]}）' if row['assembly_unit'] else ''
        return f'{row["item_code"]} {row["item_name"]}{place}'

    def need(row):
        return f'缺 {_qty(row["shortage"])} {row["unit"]}，需求日期 {row["required_date"]}'

    def since(rows):
        return f'最晚下单日最早是 {min(r["order_by"] for r in rows)}（需求日期减采购周期），现在还缺料。'

    for (project, supplier, kind), lines in orders.items():
        lines = sorted(lines, key=lambda x: (x[0]['required_date'], x[0]['bom_line']))[:MAX_BATCH_LINES]
        rows = [row for row, _, _ in lines]
        yield Suggestion(
            kind='order_shortage',
            key=f'order:{project.pk}:{supplier.pk}:{_line_set(rows)}',
            title=f'{project.code} 有 {len(lines)} 项缺料该下单了：{supplier.name}',
            reason=since(rows) + '只生成采购草稿，不提交审批。',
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
            holder=buyer(project.pk, [row['item'] for row in rows], kind),
            buy=kind,
        )
    for (project, kind), rows in unpriced.items():
        rows = sorted(rows, key=lambda row: (row['required_date'], row['bom_line']))[:200]
        yield Suggestion(
            kind='inquiry',
            key=f'inquiry:{project.pk}:{_line_set(rows)}',
            title=f'{project.code} 有 {len(rows)} 项缺料没有价格依据，需要询价',
            reason=since(rows) + NO_BASIS + '。',
            facts=tuple((label(row), need(row)) for row in rows),
            link='/purchases?section=inquiries',
            payload={
                'project': project.pk,
                'title': f'{project.code} 缺料询价',
                'lines': [
                    {'item': row['item'], 'bom_line': row['bom_line'], 'quantity': row['shortage']} for row in rows
                ],
            },
            urgent=late(rows),
            holder=buyer(project.pk, [row['item'] for row in rows], kind),
            buy=kind,
        )
    for (project, kind), lines in manual.items():
        rows = [row for row, _ in lines]
        yield Suggestion(
            kind='shortage_manual',
            key=f'shortage:{project.pk}:{_line_set(rows)}',
            title=f'{project.code} 有 {len(lines)} 项缺料该下单了，需要你定供应商和单价',
            reason=since(rows) + '系统没有足够依据，不代选供应商。',
            facts=tuple((label(row), f'{need(row)}；{why}') for row, why in lines),
            link=f'/bom?project={project.pk}&view=purchase',
            urgent=late(rows),
            holder=buyer(project.pk, [row['item'] for row in rows], kind),
            buy=kind,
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


def _chase(user, today, desk):
    # 按采购单一条：跟进记录是记在单上的，别的订单逾期不会被这张单的“不用处理”盖住。
    recent = (today - timedelta(days=FOLLOWED_DAYS)).isoformat()
    suppliers = expedite_board(user, {'scope': '3d'})['suppliers']
    codes = {line['purchase'] for supplier in suppliers for line in supplier['lines']}
    placed_by = PurchaseOrder.objects.only('created_by', 'kind').in_bulk(codes)
    for supplier in suppliers:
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
                payload={
                    'to': 'partner',
                    'partner': supplier['supplier'],
                    'purchase': purchase,
                    'subject': '请确认订单发货进度',
                    'merge': True,
                },
                urgent=late > 0,
                holder=desk.holder(placed_by[purchase].created_by_id),
                buy=placed_by[purchase].kind,
            )


def _low_stock(user):
    rows = low_stocks(user)['results']
    basis = _price_basis({row['item'] for row in rows})
    items = Item.objects.in_bulk(basis)
    groups = {}
    for row in rows:
        unit = row['unit']
        found, kind = basis[row['item']], buy_kinds.item_kind(items[row['item']])
        facts = (
            ('安全库存', f'{_qty(row["safety_stock"])} {unit}'),
            ('在库', f'{_qty(row["on_hand"])} {unit}'),
            ('备库在途', f'{_qty(row["incoming"])} {unit}'),
            ('缺口', f'{_qty(row["deficit"])} {unit}'),
        )
        if not isinstance(found, str):
            groups.setdefault((found[0], kind), []).append((row, found[1], found[2]))
            continue
        yield Suggestion(
            kind='low_stock',
            key=f'stock:{row["item"]}',
            title=f'补货：{row["item_code"]} {row["item_name"]}',
            reason=f'在库加备库在途低于安全库存。{found}。',
            facts=facts,
            link='/inventory?section=low-stock',
            urgent=Decimal(row['on_hand']) <= 0,
            buy=kind,
        )
    for (supplier, kind), lines in groups.items():
        lines = sorted(lines, key=lambda line: line[0]['item'])[:MAX_BATCH_LINES]
        ids = ','.join(str(row['item']) for row, _, _ in lines)
        yield Suggestion(
            kind='restock',
            key=f'restock:{supplier.pk}:{hashlib.sha256(ids.encode()).hexdigest()[:16]}',
            title=f'{len(lines)} 种物料低于安全库存，该补货了：{supplier.name}',
            reason='在库加备库在途低于安全库存。只生成备库采购草稿，不提交审批。',
            facts=tuple(
                (
                    f'{row["item_code"]} {row["item_name"]}',
                    f'缺口 {_qty(row["deficit"])} {row["unit"]}，单价 {price}（{source}）',
                )
                for row, price, source in lines
            ),
            link='/inventory?section=low-stock',
            payload={
                'supplier': supplier.pk,
                'lines': [
                    {
                        'item': row['item'],
                        'quantity': row['deficit'],
                        'unit_price': price,
                        'lead_days': items[row['item']].lead_days,
                    }
                    for row, price, _ in lines
                ],
            },
            urgent=any(Decimal(row['on_hand']) <= 0 for row, _, _ in lines),
            buy=kind,
        )


def _drafts(user, today, desk):
    purchases = list(
        buy_kinds.scope(user, PurchaseOrder.objects.all())
        .filter(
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
        # 别人的草稿只有采购经理能改；没有能改的人就不提醒。
        holder = desk.holder(purchase.created_by_id) or next(
            (person.pk for person in desk.team if draft_owner_allowed(person, purchase)), None
        )
        if holder is None:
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
            holder=holder,
            buy=purchase.kind,
        )


def _letters(user, desk):
    """自动批准的采购单把订单发给供应商；人批准的仍由人发。"""
    orders = (
        buy_kinds.scope(user, PurchaseOrder.objects.all())
        .filter(
            pk__in=list(approved_since(LETTER_DAYS)),
            status='approved',
            project__in=projects_for(user, Project.objects.all(), PURCHASERS),
        )
        .select_related('supplier')
        .prefetch_related('lines__item')
        .order_by('pk')
    )
    for order in orders:
        lines = [
            f'{n}. {line.item.name}'
            f'{f"（{line.item.specification}）" if line.item.specification else ""}'
            f'｜{_qty(line.quantity)} {line.item.unit}｜含税单价 {price_text(line.unit_price)} 元'
            f'｜交期 {line.due_date or order.due_date}'
            for n, line in enumerate(order.lines.all(), 1)
        ]
        yield Suggestion(
            kind='order_letter',
            key=f'letter:{order.pk}',
            title=f'发订单：{order.supplier.name} {order.code}',
            reason='小额采购已自动批准，把订单发给供应商。',
            facts=(('供应商', order.supplier.name), ('明细', f'{len(lines)} 行')),
            link=f'/purchases?focus={order.pk}',
            message='\n'.join(
                [
                    f'{order.supplier.contact or order.supplier.name}您好，请按以下订单备货，采购单号 {order.code}：',
                    *lines,
                    '请回复确认能否按期交货，谢谢！',
                ]
            ),
            payload={
                'to': 'partner',
                'partner': order.supplier_id,
                'purchase': order.pk,
                'subject': f'采购订单 {order.code}',
                'notice': True,
                'times': 1,
            },
            holder=desk.holder(order.created_by_id),
            buy=order.kind,
        )


def collect(user, today, desk=None):
    desk = desk or Desk((user,))
    return [
        *_shortages(user, today, desk),
        *_chase(user, today, desk),
        *_low_stock(user),
        *_drafts(user, today, desk),
        *_letters(user, desk),
    ]


def _dated(payload):
    """交期按办理当天算：今天加采购周期。"""
    today = timezone.localdate()
    lines, latest = [], today
    for row in payload['lines']:
        due: date = today + timedelta(days=row['lead_days'])
        latest = max(latest, due)
        lines.append({**{k: v for k, v in row.items() if k != 'lead_days'}, 'due_date': due.isoformat()})
    return lines, latest.isoformat()


def order_shortage(actor, key, payload):
    """人工确认后按单个项目直接生成普通采购草稿，不走跨项目合单、不打 [合单] 标记。"""
    lines, latest = _dated(payload)
    project_ids = sorted({row['project'] for row in lines})
    created_orders = []
    for project_id in project_ids:
        po_lines = [{k: v for k, v in row.items() if k != 'project'} for row in lines if row['project'] == project_id]
        sub_key = key if len(project_ids) == 1 else hashlib.sha256(f'{key}:proj:{project_id}'.encode()).hexdigest()
        result = create_purchase(
            actor,
            sub_key,
            {
                'project': project_id,
                'supplier': payload['supplier'],
                'due_date': latest,
                'from_demand': True,
                'note': '采购助手按缺料生成',
                'lines': po_lines,
            },
        )
        ids = [row['id'] for row in result.get('split', [result])]
        created_orders.extend(PurchaseOrder.objects.filter(pk__in=ids).order_by('pk'))
    codes = '、'.join(order.code for order in created_orders)
    return {
        'detail': f'已生成采购草稿 {codes}，请核对交期和账期后提交审批。',
        'orders': [{'id': o.pk, 'code': o.code, 'project': o.project_id} for o in created_orders],
    }


def restock(actor, key, payload):
    lines, latest = _dated(payload)
    result = create_purchase(
        actor,
        key,
        {
            'is_stock_replenishment': True,
            'supplier': payload['supplier'],
            'due_date': latest,
            'note': '采购助手按安全库存生成',
            'lines': lines,
        },
    )
    order = PurchaseOrder.objects.get(pk=result['id'])
    return {
        'detail': f'已生成备库采购草稿 {order.code}，请核对交期和账期后提交审批。',
        'orders': [{'id': order.pk, 'code': order.code, 'project': order.project_id}],
    }


def start_inquiry(actor, key, payload):
    result = inquiries.create(actor, key, {**payload, 'note': '采购助手按缺料生成'}, check=_check_request)
    return {'detail': f'已建询价单 {result["code"]}，请选供应商询价，收到报价单后上传识别。'}


def chased(actor, key, payload, detail):
    record_expedite(actor, key, payload['purchase'], {'note': f'采购助手{detail}'})


AGENT = Agent(
    name='purchasing',
    label='采购助手',
    about='直接办：没有价格依据的建询价单、给供应商发催货邮件；开了“小额采购自动批准”的，员工提交并批准后把订单发给供应商。留给人：缺料与低库存由人核对供应商和单价后确认生成草稿（不自动建单、不同供应商不自动合单），并提交和审批其余采购单。',
    roles=('purchaser', 'standard_purchaser', 'custom_purchaser', 'purchase_manager'),
    by_purchase=True,
    kinds={
        'order_shortage': '缺料下单',
        'inquiry': '缺料询价',
        'shortage_manual': '缺料待定供应商',
        'chase': '催货',
        'order_letter': '发订单',
        'restock': '安全库存补货',
        'low_stock': '安全库存',
        'returned_purchase': '退回修改',
        'stale_draft': '草稿搁置',
    },
    collect=collect,
    apply={'order_shortage': order_shortage, 'restock': restock, 'inquiry': start_inquiry},
    manual_apply=frozenset({'order_shortage', 'restock'}),
    send={'chase': chased, 'order_letter': chased},
)
