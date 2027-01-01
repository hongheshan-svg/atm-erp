import hashlib
import re
import unicodedata
from datetime import timedelta
from decimal import Decimal
from functools import cached_property

from django.db.models import F, Max, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import BOM_WRITERS, PURCHASERS, WAREHOUSE, require_project

from ..models import BOMLine, Item, PurchaseLine, PurchaseOrder, Stock, StockMove
from . import buy_kinds
from .common import (
    ZERO,
    audit,
    day,
    fields,
    identity,
    live_receipts,
    lock_items,
    lookup,
    number,
    project_action,
    rows,
    save,
    state,
    text,
)

UNAPPROVED = ('draft', 'submitted')
PURCHASE_STATUS = dict(PurchaseOrder.Status.choices)
# 可维护 BOM（修订、导入、移除、替换）的项目状态。
# 项目到货口径：收货、采购退货、反审冲回，以及换版后旧版的报废和送修出库（已不在库，不再算项目的到货未领）。
ARRIVAL_KINDS = ['receipt', 'purchase_return', 'receipt_reversal', 'scrap', 'rework']
BOM_STATES = {'draft', 'quoted', 'active', 'delivering'}
STALE_STOCK_DAYS = 90
ALMOST_READY_LIMIT = 3


def _aggregate_stale_rows(rows_qs, days=STALE_STOCK_DAYS):
    """从 Stock 行聚合在库总量与 90 天呆滞余料（不含成本金额），供 allocation 与 stale_stock_by_item 共用。"""
    now = timezone.now()
    cutoff = now - timedelta(days=days)
    stock_totals = {}
    summary = {}
    for item_id, qty, location, last_move_at, updated_at in rows_qs:
        stock_totals[item_id] = stock_totals.get(item_id, ZERO) + qty
        last_at = last_move_at or updated_at
        if not last_at or last_at > cutoff:
            continue
        idle_days = max(0, (now - last_at).days)
        entry = summary.setdefault(
            item_id,
            {'quantity': ZERO, 'idle_days': 0, 'locations': []},
        )
        entry['quantity'] += qty
        if idle_days > entry['idle_days']:
            entry['idle_days'] = idle_days
        loc = (location or '').strip()
        if loc and loc not in entry['locations'] and len(entry['locations']) < 3:
            entry['locations'].append(loc)
    stale_map = {
        item_id: {
            'quantity': str(info['quantity']),
            'idle_days': info['idle_days'],
            'locations': info['locations'],
        }
        for item_id, info in summary.items()
    }
    return stock_totals, stale_map


def stale_stock_by_item(item_ids, days=STALE_STOCK_DAYS):
    """按物料汇总超过 days 天无异动的在库余料（不含成本金额），供 BOM 与采购主动提醒复用。"""
    if not item_ids:
        return {}
    rows_qs = (
        Stock.objects.filter(item_id__in=list(item_ids), quantity__gt=ZERO)
        .annotate(last_move_at=Max('moves__created_at'))
        .values_list('item_id', 'quantity', 'location', 'last_move_at', 'updated_at')
    )
    _, stale_map = _aggregate_stale_rows(rows_qs, days=days)
    return stale_map


def incoming(project, item_id):
    return (
        PurchaseLine.objects.filter(
            service_task=None, purchase__project=project, purchase__is_deleted=False, item_id=item_id
        )
        .exclude(purchase__status='cancelled')
        .aggregate(total=Sum(F('quantity') + F('replace_quantity') - F('received_quantity') - F('cancelled_quantity')))[
            'total'
        ]
        or ZERO
    )


def linked_incoming(bom_line, *, exclude_line=None):
    """挂在这条 BOM 行上、尚未收货或取消的采购数量。"""
    queryset = PurchaseLine.objects.filter(bom_line=bom_line, purchase__is_deleted=False).exclude(
        purchase__status='cancelled'
    )
    if exclude_line is not None:
        queryset = queryset.exclude(pk=exclude_line)
    return (
        queryset.aggregate(
            total=Sum(F('quantity') + F('replace_quantity') - F('received_quantity') - F('cancelled_quantity'))
        )['total']
        or ZERO
    )


def open_purchases(queryset):
    """未收完的采购单号和状态，拼进拦截提示：工程师要知道是哪张单、该找采购处理什么。"""
    found = (
        queryset.filter(
            service_task=None, purchase__is_deleted=False, quantity__gt=F('received_quantity') + F('cancelled_quantity')
        )
        .exclude(purchase__status='cancelled')
        .values_list('purchase__code', 'purchase__status')
        .distinct()
        .order_by('purchase__code')
    )
    return '、'.join(f'{code} {PURCHASE_STATUS.get(status, status)}' for code, status in found)


def open_purchases_by(queryset, field):
    """open_purchases 按 field（如 item_id、bom_line_id）分组的版本：{分组值: 同样拼好的单号与状态}，一次查询。"""
    found = {}
    for key, code, status in (
        queryset.filter(
            service_task=None, purchase__is_deleted=False, quantity__gt=F('received_quantity') + F('cancelled_quantity')
        )
        .exclude(purchase__status='cancelled')
        .values_list(field, 'purchase__code', 'purchase__status')
        .distinct()
        .order_by('purchase__code')
    ):
        found.setdefault(key, []).append(f'{code} {PURCHASE_STATUS.get(status, status)}')
    return {key: '、'.join(values) for key, values in found.items()}


# 以下按物料或 BOM 行分组的读取与对应的单项函数同一口径（含「合计为 0 记作 0」），批量校验时每类只查一次。
def issued_by_item(project, item_ids):
    """{物料: issued(project, 物料)}。"""
    totals = dict.fromkeys(item_ids, ZERO)
    if totals:
        for row in (
            StockMove.objects.filter(project=project, stock__item_id__in=list(totals), kind__in=['issue', 'return'])
            .exclude(task__kind='service')
            .values('stock__item_id')
            .annotate(total=Sum('quantity'))
        ):
            totals[row['stock__item_id']] = -(row['total'] or ZERO)
    return totals


def incoming_by_item(project, item_ids):
    """{物料: incoming(project, 物料)}。"""
    totals = dict.fromkeys(item_ids, ZERO)
    if totals:
        for row in (
            PurchaseLine.objects.filter(
                service_task=None, purchase__project=project, purchase__is_deleted=False, item_id__in=list(totals)
            )
            .exclude(purchase__status='cancelled')
            .values('item_id')
            .annotate(
                total=Sum(F('quantity') + F('replace_quantity') - F('received_quantity') - F('cancelled_quantity'))
            )
        ):
            totals[row['item_id']] = row['total'] or ZERO
    return totals


def linked_incoming_by_line(line_ids):
    """{BOM 行: linked_incoming(该行)}。"""
    totals = dict.fromkeys(line_ids, ZERO)
    if totals:
        for row in (
            PurchaseLine.objects.filter(bom_line_id__in=list(totals), purchase__is_deleted=False)
            .exclude(purchase__status='cancelled')
            .values('bom_line_id')
            .annotate(
                total=Sum(F('quantity') + F('replace_quantity') - F('received_quantity') - F('cancelled_quantity'))
            )
        ):
            totals[row['bom_line_id']] = row['total'] or ZERO
    return totals


def received_unissued_by_item(project, item_ids):
    """{物料: received_unissued(project, 物料)}。"""
    received = dict.fromkeys(item_ids, ZERO)
    if not received:
        return {}
    for row in (
        StockMove.objects.filter(project=project, stock__item_id__in=list(received), kind__in=ARRIVAL_KINDS)
        .values('stock__item_id')
        .annotate(total=Sum('quantity'))
    ):
        received[row['stock__item_id']] = row['total'] or ZERO
    used = issued_by_item(project, received)
    return {item_id: max(ZERO, total - used[item_id]) for item_id, total in received.items()}


def by_item(lines):
    """{物料: 该物料的 BOM 行}，保持原顺序；逐行按物料查找时不再反复扫描整张 BOM。"""
    result = {}
    for line in lines:
        result.setdefault(line.item_id, []).append(line)
    return result


def unit_key(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value or '')).casefold()


def unit_conflict(unit, known):
    """单元名只差空格、全半角或大小写时是同一单元的两种写法；按新单元静默新增一行会让需求虚增。"""
    if not unit or unit in known:
        return None
    match = next((value for value in sorted(known) if value and unit_key(value) == unit_key(unit)), None)
    if match is None:
        return None
    return (
        f'单元「{unit}」与现有单元「{match}」只差空格、全半角或大小写，请统一使用现有写法；'
        '确需新单元请换一个能区分的名称。'
    )


def blank_unit_message(matching):
    units = sorted({line.assembly_unit or '未分单元' for line in matching})
    names = '、'.join(units[:5]) + (' 等' if len(units) > 5 else '')
    item = matching[0].item
    return (
        f'物料 {item.code} {item.name} 已在 {len(units)} 个单元有用料（{names}），单元不能留空：'
        '填写现有单元名即修改该行，填写新单元名才会新增一行。'
    )


def target_unit(row, matching):
    """修订行的目标单元：写明的按原文；按行号修改的沿用该行；物料只有一行时沿用；多单元物料必须写明。

    以前多单元物料留空单元会按「未分单元」静默新增一行，总需求虚增后采购会多买。预览和保存共用这条规则。
    """
    if 'assembly_unit' in row:
        return text(row, 'assembly_unit', default='', maximum=100)
    if row.get('id') is not None:
        row_id = identity(row['id'], 'id')
        by_id = next((line for line in matching if line.pk == row_id), None)
        if by_id is not None:
            return by_id.assembly_unit
    if len(matching) == 1:
        return matching[0].assembly_unit
    if matching and all(line.assembly_unit for line in matching):
        raise ValidationError({'assembly_unit': blank_unit_message(matching)})
    return ''


def check_line_limit(bom_line, quantity, *, exclude_line=None, plan=None):
    """多单元同物料时，采购必须落到实际需要它的那一行，不能借用其他单元的用量。

    该行已占用 = 关联未收在途 + 关联已收（扣除已退货、仍计入本项目已领或库存的部分），与缺料表同一口径。
    plan 为调用方已按同一口径算好的该物料分摊（见 ItemSupply.plan），缺省时逐行查库。
    """
    if plan is None:
        _, plan = allocation(bom_line.project_id, item_id=bom_line.item_id, exclude_line=exclude_line)
    entry = plan.get(bom_line.pk, {'linked': ZERO, 'received': ZERO})
    pending, received = entry['linked'], entry['received']
    remaining = bom_line.quantity - pending - received
    if quantity > remaining:
        raise Conflict(
            f'采购数量超过该 BOM 行（{bom_line.assembly_unit or "未分单元"}）的剩余需求：用量 {bom_line.quantity}，'
            f'已收 {received}、在途 {pending}，最多还可采购 {max(ZERO, remaining)}；'
            '其他单元的用量请分别挂到对应 BOM 行。'
        )


def issued(project, item_id):
    return -(
        StockMove.objects.filter(project=project, stock__item_id=item_id, kind__in=['issue', 'return'])
        .exclude(task__kind='service')
        .aggregate(total=Sum('quantity'))['total']
        or ZERO
    )


def total_shortfalls(project, existing, updates):
    """本次实际改动数量的物料，各单元合计不得低于已领用与在途；BOM 修订、修订预览和导入预览共用。

    existing 为当前 BOM 行，updates 为 [(原 BOM 行或 None, 物料, 新数量)]。只核对数量有变化或新增的物料，
    其他物料即使历史上已超量也不连带拒绝；返回 [{'item', 'message'}]。
    """
    totals = {}
    for line in existing:
        totals[line.item_id] = totals.get(line.item_id, ZERO) + line.quantity
    changed = set()
    for current, item_id, qty in updates:
        totals[item_id] = totals.get(item_id, ZERO) + qty - (current.quantity if current else ZERO)
        if current is None or qty != current.quantity:
            changed.add(item_id)
    shortfalls = []
    changed = sorted(changed)
    used_by, pending_by = issued_by_item(project, changed), incoming_by_item(project, changed)
    for item_id in changed:
        used, pending = used_by[item_id] + ZERO, pending_by[item_id] + ZERO
        if totals[item_id] < used + pending:
            shortfalls.append((item_id, used, pending))
    names = Item.objects.in_bulk([item_id for item_id, _, _ in shortfalls]) if shortfalls else {}
    orders_by = (
        open_purchases_by(
            PurchaseLine.objects.filter(
                purchase__project=project, item_id__in=[item_id for item_id, _, _ in shortfalls]
            ),
            'item_id',
        )
        if shortfalls
        else {}
    )
    result = []
    for item_id, used, pending in shortfalls:
        orders = orders_by.get(item_id, '')
        result.append(
            {
                'item': item_id,
                'minimum': used + pending,
                'message': f'物料 {names[item_id].code} {names[item_id].name} 的各单元需求数量合计 {totals[item_id]} '
                f'小于已领用 {used} 与在途采购 {pending}{f"（{orders}）" if orders else ""} 之和，'
                f'最低可改为 {used + pending}；请联系采购员取消未收余量、联系仓管退回未用材料后再减少。',
            }
        )
    return result


def revision(project):
    content = '|'.join(
        f'{line.pk}:{line.item_id}:{line.quantity}:{line.updated_at.isoformat()}'
        for line in BOMLine.objects.filter(project=project).order_by('pk')
    )
    return hashlib.sha256(content.encode()).hexdigest()


def competing_demand(project, item_ids):
    """其他在执行项目对同一物料还没领走的需求量。

    库存是共享的、不预留的，两个项目各自看到同一批库存都会算成「可用」，于是两边都不下单。
    把冲突显式摆到缺料行上，采购员才有机会判断这批库存到底该归谁。
    """
    outstanding = {}
    for row in (
        BOMLine.objects.filter(item_id__in=item_ids, project__status__in=['active', 'delivering'])
        .exclude(project=project)
        .values('item_id', 'project_id')
        .annotate(total=Sum('quantity'))
    ):
        outstanding[(row['project_id'], row['item_id'])] = row['total']
    for row in (
        StockMove.objects.filter(stock__item_id__in=item_ids, kind__in=['issue', 'return'])
        .exclude(task__kind='service')
        .exclude(project=project)
        .values('project_id', 'stock__item_id')
        .annotate(total=Sum('quantity'))
    ):
        key = (row['project_id'], row['stock__item_id'])
        if key in outstanding:
            outstanding[key] += row['total']
    result = {}
    for (_, item_id), quantity in outstanding.items():
        if quantity > ZERO:
            current = result.setdefault(item_id, {'quantity': ZERO, 'projects': 0})
            current['quantity'] += quantity
            current['projects'] += 1
    return result


def claimed_by_others(project, item_id):
    """其他在执行项目为自己采购到货、还没领走且仍在其 BOM 需求内的数量，按项目列出。

    库存不预留；这里只把「别人的到货」显式算出来，领料挪用时让仓管确认并留痕。
    """
    return claimed_by_others_by_item(project, [item_id])[item_id]


def purchase_groups(queryset, *keys):
    """allocation 用的采购分组合计：按 (物料, BOM 行) 的在途、其中未批准部分、已收扣除退货、待检隔离与未到货承诺交期。"""
    remaining = F('quantity') + F('replace_quantity') - F('received_quantity') - F('cancelled_quantity')
    # 售后备件的在途不能抵扣生产用料。实际库存和售后领退仍按原流水核算。
    return (
        queryset.filter(service_task=None)
        .values(*keys, 'item_id', 'bom_line_id')
        .annotate(
            pending=Sum(remaining, filter=~Q(purchase__status='cancelled')),
            unapproved=Sum(remaining, filter=Q(purchase__status__in=UNAPPROVED)),
            received=Sum(F('received_quantity') - F('returned_quantity')),
            quarantine=Sum('pending_quantity', filter=~Q(purchase__status='cancelled')),
            promised_due=Max(
                Coalesce('due_date', 'purchase__due_date'),
                filter=~Q(purchase__status='cancelled')
                & Q(
                    quantity__gt=F('received_quantity')
                    + F('cancelled_quantity')
                    + F('pending_quantity')
                    - F('replace_quantity')
                ),
            ),
        )
    )


def claimed_by_others_by_item(project, item_ids):
    """按物料汇总各项目已到货待领数量。传入项目时排除本项目，传 None 时包含所有项目。"""
    result = {item_id: {} for item_id in item_ids}
    received = {}
    for row in (
        StockMove.objects.filter(
            stock__item_id__in=list(result),
            kind__in=ARRIVAL_KINDS,
            project__status__in=['active', 'delivering'],
        )
        .exclude(project=project)
        .values('stock__item_id', 'project_id')
        .annotate(total=Sum('quantity'))
    ):
        received.setdefault(row['stock__item_id'], {})[row['project_id']] = row['total']
    if not received:
        return result
    projects = list({project_id for totals in received.values() for project_id in totals})
    used = {
        (row['stock__item_id'], row['project_id']): -row['total']
        for row in StockMove.objects.filter(
            stock__item_id__in=list(received), kind__in=['issue', 'return'], project_id__in=projects
        )
        .exclude(task__kind='service')
        .values('stock__item_id', 'project_id')
        .annotate(total=Sum('quantity'))
    }
    needed = {
        (row['item_id'], row['project_id']): row['total']
        for row in BOMLine.objects.filter(item_id__in=list(received), project_id__in=projects)
        .values('item_id', 'project_id')
        .annotate(total=Sum('quantity'))
    }
    for item_id, totals in received.items():
        for project_id, quantity in totals.items():
            taken = used.get((item_id, project_id), ZERO)
            claim = min(quantity - taken, needed.get((item_id, project_id), ZERO) - taken)
            if claim > ZERO:
                result[item_id][project_id] = claim
    return result


def allocation(project, *, item_id=None, exclude_line=None, include_groups=False):
    """把本项目已领、在途和共享库存分摊到 BOM 行，只用于展示缺口和单行采购上限，不是第二本账。

    每种物料先按原规则算出已领、共享在途和库存可计入的总量，再分到各行：关联本行的未收采购计入本行在途
    （超出行用量的转为共享），关联本行的已收采购（扣除已退货）先归属本行，其余按行顺序分摊。
    """
    lines = BOMLine.objects.filter(project=project).select_related('item').order_by('item_id', 'pk')
    if item_id is not None:
        lines = lines.filter(item_id=item_id)
    lines = list(lines)
    item_ids = {line.item_id for line in lines}
    used = {
        row['stock__item_id']: row['total']
        for row in StockMove.objects.filter(project=project, stock__item_id__in=item_ids, kind__in=['issue', 'return'])
        .exclude(task__kind='service')
        .values('stock__item_id')
        .annotate(total=Sum('quantity'))
    }
    if include_groups:
        stock_rows = (
            Stock.objects.filter(item_id__in=item_ids, quantity__gt=ZERO)
            .annotate(last_move_at=Max('moves__created_at'))
            .values_list('item_id', 'quantity', 'location', 'last_move_at', 'updated_at')
            if item_ids
            else ()
        )
        stock, stale_map = _aggregate_stale_rows(stock_rows)
    else:
        stock = {
            row['item_id']: row['total']
            for row in Stock.objects.filter(item_id__in=item_ids).values('item_id').annotate(total=Sum('quantity'))
        }
        stale_map = {}
    purchases = PurchaseLine.objects.filter(purchase__project=project, purchase__is_deleted=False, item_id__in=item_ids)
    if exclude_line is not None:
        purchases = purchases.exclude(pk=exclude_line)
    stock = available_to_project(stock, claimed_by_others_by_item(project, stock))
    groups = list(purchase_groups(purchases))
    plan = allocate(lines, used, stock, groups)
    if include_groups:
        return lines, plan, groups, stale_map
    return lines, plan


def allocations(project_ids):
    """{项目: (BOM 行, 分摊)}：多个项目各类合计一次分组读取，结果与逐个调用 allocation(project) 相同。"""
    lines_by = {}
    for line in (
        BOMLine.objects.filter(project_id__in=project_ids)
        .select_related('item')
        .order_by('project_id', 'item_id', 'pk')
    ):
        lines_by.setdefault(line.project_id, []).append(line)
    item_ids = {line.item_id for lines in lines_by.values() for line in lines}
    used = {}
    for row in (
        StockMove.objects.filter(
            project_id__in=list(lines_by), stock__item_id__in=item_ids, kind__in=['issue', 'return']
        )
        .exclude(task__kind='service')
        .values('project_id', 'stock__item_id')
        .annotate(total=Sum('quantity'))
    ):
        used.setdefault(row['project_id'], {})[row['stock__item_id']] = row['total']
    stock = {
        row['item_id']: row['total']
        for row in Stock.objects.filter(item_id__in=item_ids).values('item_id').annotate(total=Sum('quantity'))
    }
    purchases = {}
    for row in purchase_groups(
        PurchaseLine.objects.filter(
            purchase__project_id__in=list(lines_by), purchase__is_deleted=False, item_id__in=item_ids
        ),
        'purchase__project_id',
    ):
        purchases.setdefault(row['purchase__project_id'], []).append(row)
    claims = claimed_by_others_by_item(None, stock)
    result = {}
    for project_id, lines in lines_by.items():
        items = {line.item_id for line in lines}
        relevant = {item: stock[item] for item in items if item in stock}
        available = available_to_project(relevant, claims, project_id)
        result[project_id] = lines, allocate(lines, used.get(project_id, {}), available, purchases.get(project_id, []))
    return result


def available_to_project(stock, claims, project_id=None):
    """本项目计算缺料时，只计入无需占用其他项目到货即可领出的库存。"""
    return {
        item: max(ZERO, total - sum((qty for pk, qty in claims[item].items() if pk != project_id), ZERO))
        for item, total in stock.items()
    }


def allocate(lines, issues, stock, purchases):
    """allocation 的分摊计算，不查库。

    lines 为同一项目的 BOM 行（按物料、主键排序）；issues 为 {物料: 领料与退料流水原始合计（负数为已领）}，stock 为
    {物料: 各库位在库合计}；purchases 为 purchase_groups 的分组行。只计入 lines 涉及的物料。
    """
    item_ids = {line.item_id for line in lines}
    line_ids = {line.pk for line in lines}
    used_pool = {pk: ZERO for pk in item_ids}
    stock_pool = {pk: ZERO for pk in item_ids}
    shared_pool = {pk: ZERO for pk in item_ids}
    line_incoming, line_received = {}, {}
    for pk in item_ids:
        if pk in issues:
            used_pool[pk] = -issues[pk]
        if pk in stock:
            stock_pool[pk] = stock[pk]
    shared_unapproved = {pk: ZERO for pk in item_ids}
    line_unapproved = {}
    for row in purchases:
        if row['item_id'] not in item_ids:
            continue
        pending, unapproved = row['pending'] or ZERO, row['unapproved'] or ZERO
        if row['bom_line_id'] in line_ids:
            line_incoming[row['bom_line_id']] = pending
            line_unapproved[row['bom_line_id']] = unapproved
            line_received[row['bom_line_id']] = row['received'] or ZERO
        else:
            shared_pool[row['item_id']] += pending
            shared_unapproved[row['item_id']] += unapproved
    plan, rooms = {}, {pk: ZERO for pk in item_ids}
    for line in lines:
        # 按行校验之前的历史采购可能在某一行上挂超；多出的在途仍是同一物料，交给其他单元共享。
        linked = line_incoming.get(line.pk, ZERO)
        assigned = min(line.quantity, linked)
        # 草稿和待批采购同样占用缺口（防止重复下单），只是单独拆出来给人看；已批准的先计入本行。
        linked_unapproved = line_unapproved.get(line.pk, ZERO)
        assigned_unapproved = max(ZERO, assigned - (linked - linked_unapproved))
        shared_pool[line.item_id] += max(ZERO, linked - assigned)
        shared_unapproved[line.item_id] += linked_unapproved - assigned_unapproved
        rooms[line.item_id] += line.quantity - assigned
        plan[line.pk] = {
            'linked': linked,
            'assigned': assigned,
            'assigned_unapproved': assigned_unapproved,
            'used': ZERO,
            'shared': ZERO,
            'shared_unapproved': ZERO,
            'available': ZERO,
            'received': ZERO,
        }
    budgets = {}
    for pk in item_ids:
        used = min(max(ZERO, used_pool[pk]), rooms[pk])
        shared = min(max(ZERO, shared_pool[pk]), rooms[pk] - used)
        approved = min(shared, max(ZERO, shared_pool[pk] - shared_unapproved[pk]))
        budgets[pk] = {
            'used': used,
            'shared': approved,
            'shared_unapproved': shared - approved,
            'available': min(stock_pool[pk], rooms[pk] - used - shared),
        }

    def take(line, keys, want):
        entry, budget = plan[line.pk], budgets[line.item_id]
        taken = ZERO
        for key in keys:
            amount = min(want - taken, budget[key])
            budget[key] -= amount
            entry[key] += amount
            taken += amount
        return taken

    for line in lines:
        # 关联本行的到货先归属本行：已领走的计入已领，仍在库的计入库存；到货被挪用后不再计入。
        want = min(line.quantity - plan[line.pk]['assigned'], max(ZERO, line_received.get(line.pk, ZERO)))
        plan[line.pk]['received'] = take(line, ('used', 'available'), want)
    for line in lines:
        entry = plan[line.pk]
        left = line.quantity - entry['assigned'] - entry['used'] - entry['available']
        take(line, ('used', 'shared', 'shared_unapproved', 'available'), left)
    return plan


def line_supply(entry):
    """BOM 行分摊到的 (已领, 在途（含草稿与待批）, 其中草稿与待批)，缺料表、缺料量与变更影响同一口径。"""
    ordered = entry['assigned'] + entry['shared'] + entry['shared_unapproved']
    return entry['used'], ordered, entry['assigned_unapproved'] + entry['shared_unapproved']


def shortage(line, entry):
    """BOM 行缺料量：用量扣除已领、在途（含草稿与待批）和可计入的共享库存，缺料表与按缺料采购同一口径。"""
    used, ordered, _ = line_supply(entry)
    return max(ZERO, max(ZERO, line.quantity - used) - ordered - entry['available'])


def line_shortage(bom_line, *, exclude_line=None):
    """单个 BOM 行的当前缺料量；修改采购草稿时 exclude_line 扣除本行原数量，只核对改后的数量。"""
    _, plan = allocation(bom_line.project_id, item_id=bom_line.item_id, exclude_line=exclude_line)
    return shortage(bom_line, plan[bom_line.pk])


class ItemSupply:
    """一张采购单逐行校验所需的本项目 BOM 行、已领、库存与采购分组：每类在首次用到时读取一次。

    结果与逐行调用 allocation、issued、incoming 和 supply.bom_cover 相同：本单已写入或正在修改的明细不回查，
    由调用方以 extra=[(采购状态, 采购明细), …] 传入，按库里分组合计的同一规则并入。调用方持有项目锁，
    本项目的 BOM、领料与采购在整单期间不会被其他请求改动。exclude_purchase 用于修改草稿：库里扣除本单全部明细，
    再按内存中的当前值加回。
    """

    def __init__(self, project, item_ids, *, exclude_purchase=None):
        self.project, self.exclude_purchase = project, exclude_purchase
        self.item_ids = sorted(set(item_ids))

    @cached_property
    def lines(self):
        result = {}
        for line in (
            BOMLine.objects.filter(project=self.project, item_id__in=self.item_ids)
            .select_related('item')
            .order_by('item_id', 'pk')
        ):
            result.setdefault(line.item_id, []).append(line)
        return result

    @cached_property
    def issues(self):
        return {
            row['stock__item_id']: row['total']
            for row in StockMove.objects.filter(
                project=self.project, stock__item_id__in=self.item_ids, kind__in=['issue', 'return']
            )
            .exclude(task__kind='service')
            .values('stock__item_id')
            .annotate(total=Sum('quantity'))
        }

    @cached_property
    def stock(self):
        stock = {
            row['item_id']: row['total']
            for row in Stock.objects.filter(item_id__in=self.item_ids).values('item_id').annotate(total=Sum('quantity'))
        }
        return available_to_project(stock, claimed_by_others_by_item(self.project, stock))

    @cached_property
    def purchases(self):
        queryset = PurchaseLine.objects.filter(
            purchase__project=self.project, purchase__is_deleted=False, item_id__in=self.item_ids
        )
        if self.exclude_purchase is not None:
            queryset = queryset.exclude(purchase=self.exclude_purchase)
        result = {}
        for row in purchase_groups(queryset):
            result.setdefault(row['item_id'], {})[row['bom_line_id']] = row
        return result

    def line(self, pk, item_id):
        """本项目在用、物料一致的 BOM 行；不在其中返回 None（调用方按原来的逐行查询处理）。"""
        return next((line for line in self.lines.get(item_id, ()) if line.pk == pk), None)

    def groups(self, item_id, extra=()):
        merged = {key: dict(row) for key, row in self.purchases.get(item_id, {}).items()}
        for status, line in extra:
            if line.item_id != item_id:
                continue
            remaining = line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity
            row = merged.setdefault(
                line.bom_line_id,
                {
                    'item_id': item_id,
                    'bom_line_id': line.bom_line_id,
                    'pending': None,
                    'unapproved': None,
                    'received': None,
                },
            )
            # 与 purchase_groups 的 SUM(... FILTER ...) 相同：不满足条件的明细不计入，全无则为空。
            for key, value in (
                ('pending', None if status == 'cancelled' else remaining),
                ('unapproved', remaining if status in UNAPPROVED else None),
                ('received', line.received_quantity - line.returned_quantity),
            ):
                if value is not None:
                    row[key] = value if row[key] is None else row[key] + value
        return list(merged.values())

    def plan(self, item_id, extra=()):
        """等同 allocation(project, item_id=item_id) 的分摊；修改草稿时 extra 不含被修改的那一行。"""
        return allocate(self.lines.get(item_id, []), self.issues, self.stock, self.groups(item_id, extra))

    def needed(self, item_id):
        """本项目 BOM 对该物料的需求合计；不在 BOM 内返回 None。"""
        lines = self.lines.get(item_id)
        return sum((line.quantity for line in lines), ZERO) if lines else None

    def issued(self, item_id):
        return -(self.issues.get(item_id) or ZERO)

    def purchased(self, item_id, extra=()):
        """(在途, 已收扣除退货)：在途同 incoming()，两者同 bom_cover 的采购合计。"""
        pending = received = None
        for row in self.groups(item_id, extra):
            if row['pending'] is not None:
                pending = row['pending'] if pending is None else pending + row['pending']
            if row['received'] is not None:
                received = row['received'] if received is None else received + row['received']
        return pending or ZERO, received or ZERO


def _schedule_from_groups(groups):
    """复用 purchase_groups 聚合结果提取待检隔离量与未到货承诺交期（不增加额外 SQL 查询）。"""
    pending_by_line, pending_by_item = {}, {}
    promised_by_line, promised_by_item = {}, {}
    for row in groups:
        bom_line_id = row['bom_line_id']
        item_id = row['item_id']
        pending = row.get('quarantine') or ZERO
        if pending > ZERO:
            if bom_line_id:
                pending_by_line[bom_line_id] = pending_by_line.get(bom_line_id, ZERO) + pending
            else:
                pending_by_item[item_id] = pending_by_item.get(item_id, ZERO) + pending
        due = row.get('promised_due')
        if due is not None:
            if bom_line_id:
                prev = promised_by_line.get(bom_line_id)
                if prev is None or due > prev:
                    promised_by_line[bom_line_id] = due
            else:
                prev = promised_by_item.get(item_id)
                if prev is None or due > prev:
                    promised_by_item[item_id] = due
    return pending_by_line, pending_by_item, promised_by_line, promised_by_item


ORDER_SOON_DAYS = 7


def order_plan(line, short_qty, today):
    """按需求日期倒推采购：最晚下单日 = 需求日期 − 物料采购周期；只对还缺料的行给出紧急程度。

    overdue：最晚下单日已过（或需求日期已过）仍缺料；soon：7 天内必须下单；ok：时间还宽裕；
    空字符串：不缺料或没填需求日期。采购周期未设置（0）时最晚下单日就是需求日期。
    """
    lead = line.item.lead_days or 0
    order_by = line.required_date - timedelta(days=lead) if line.required_date else None
    urgency = ''
    if short_qty > ZERO and order_by is not None:
        days = (order_by - today).days
        urgency = 'overdue' if days < 0 else 'soon' if days <= ORDER_SOON_DAYS else 'ok'
    return {
        'lead_days': lead,
        'order_by': order_by.isoformat() if order_by else None,
        'order_urgency': urgency,
    }


def demand(project):
    today = timezone.localdate()
    result = []
    from .revision_chain import newer

    lines, plan, groups, stale_map = allocation(project, include_groups=True)
    item_ids = {line.item_id for line in lines}
    competing = competing_demand(project, item_ids)
    # 同图号在别的项目已换成新版：本项目仍用旧版的行标出来，由工程师决定是否跟着升版。
    latest = newer([line.item_id for line in lines])
    received_on = last_received(project, item_ids)
    cancelled = cancelled_orders(project, {line.item_id for line in lines if shortage(line, plan[line.pk]) > ZERO})
    pending_by_line, pending_by_item, promised_by_line, promised_by_item = _schedule_from_groups(groups)
    for line in lines:
        entry = plan[line.pk]
        used, ordered, unapproved = line_supply(entry)
        available = entry['available']
        short_qty = shortage(line, entry)
        # 真实物理齐套量：仅计入本项目已领出 + 仓库合格在库可用量（不含采购在途、待批草稿与待检隔离品）。
        physical_ready_qty = min(line.quantity, used + available)
        physical_ready = physical_ready_qty >= line.quantity
        # 待检隔离量：优先归属关联到本 BOM 行的待检，其次分摊同物料未关联 BOM 行的待检池。
        pending_qty = pending_by_line.get(line.pk, ZERO)
        if pending_qty <= ZERO and not physical_ready:
            pool = pending_by_item.get(line.item_id, ZERO)
            if pool > ZERO:
                take = min(pool, max(ZERO, line.quantity - physical_ready_qty))
                pending_qty = take
                pending_by_item[line.item_id] = pool - take
        promised = promised_by_line.get(line.pk) or promised_by_item.get(line.item_id)
        date_mismatch = bool(not physical_ready and line.required_date and promised and promised > line.required_date)
        if used >= line.quantity:
            kitting_status = 'issued'
        elif physical_ready:
            kitting_status = 'ready'
        elif pending_qty > ZERO and physical_ready_qty + pending_qty >= line.quantity:
            kitting_status = 'quarantine'
        elif short_qty > ZERO:
            kitting_status = 'shortage'
        else:
            kitting_status = 'in_transit'
        result.append(
            {
                'bom_line': line.pk,
                'item': line.item_id,
                'item_code': line.item.code,
                'item_name': line.item.name,
                'specification': line.item.specification,
                'drawing_number': line.item.drawing_number,
                'drawing_revision': line.item.drawing_revision,
                'product_category': line.item.product_category,
                'required_date': line.required_date.isoformat() if line.required_date else None,
                'application_date': line.application_date.isoformat() if line.application_date else None,
                'applicant': line.applicant,
                'brand': line.item.brand,
                'part_type': line.item.part_type,
                'assembly_unit': line.assembly_unit,
                'unit': line.item.unit,
                'purchase_url': line.item.purchase_url,
                'is_active': line.item.is_active,
                'quantity': str(line.quantity),
                'change_note': line.change_note,
                'remark': line.remark,
                'cancelled_order': cancelled.get(line.item_id) if short_qty > ZERO else None,
                'issued': str(used),
                'incoming': str(ordered),
                # 在途里仍是草稿或待批准的部分：缺料照常扣除，界面单独标出，免得草稿被遗忘后没人再提醒。
                'unapproved': str(unapproved),
                'available': str(available),
                'pending_quantity': str(pending_qty),
                'promised_due_date': promised.isoformat() if promised else None,
                'date_mismatch': date_mismatch,
                'physical_ready_qty': str(physical_ready_qty),
                'physical_ready': physical_ready,
                'kitting_status': kitting_status,
                'other_demand': str(competing.get(line.item_id, {}).get('quantity', ZERO)),
                'other_projects': competing.get(line.item_id, {}).get('projects', 0),
                'shortage': str(short_qty),
                'newer_revision': latest.get(line.item_id),
                'last_received_date': received_on.get(line.item_id),
                'stale_stock': stale_map.get(line.item_id),
                **order_plan(line, short_qty, today),
            }
        )
    return result


def _bottleneck_rank(row):
    if row['kitting_status'] == 'shortage':
        severity = 0
    elif row['date_mismatch']:
        severity = 1
    elif row['kitting_status'] == 'quarantine':
        severity = 2
    else:
        severity = 3
    return (
        severity,
        row.get('required_date') or '9999-12-31',
        -Decimal(row.get('shortage') or ZERO),
        row.get('item_code') or '',
    )


def _bottleneck_payload(row, unit):
    stale = row.get('stale_stock')
    return {
        'bom_line': row['bom_line'],
        'assembly_unit': unit,
        'item_code': row['item_code'],
        'item_name': row['item_name'],
        'specification': row.get('specification') or '',
        'kitting_status': row['kitting_status'],
        'shortage': row['shortage'],
        'pending_quantity': row['pending_quantity'],
        'required_date': row['required_date'],
        'promised_due_date': row['promised_due_date'],
        'date_mismatch': row['date_mismatch'],
        'stale_quantity': stale['quantity'] if stale else None,
    }


def unit_kitting(lines):
    """基于 demand() 结果按整机与装配单元统计真实物理齐套率、卡脖子差料与可复用呆滞料。"""
    total = len(lines)
    ready = issued_cnt = shortage_cnt = quarantine_cnt = mismatch_cnt = stale_reusable = 0
    by_unit = {}
    all_bottlenecks = []
    for row in lines:
        unit = row['assembly_unit'] or '未分单元'
        bucket = by_unit.setdefault(
            unit,
            {
                'assembly_unit': unit,
                'total_lines': 0,
                'ready_lines': 0,
                'issued_lines': 0,
                'shortage_lines': 0,
                'quarantine_lines': 0,
                'mismatch_lines': 0,
                'stale_reusable_lines': 0,
                '_unready': [],
            },
        )
        bucket['total_lines'] += 1
        if row['physical_ready']:
            ready += 1
            bucket['ready_lines'] += 1
        else:
            bucket['_unready'].append(row)
            all_bottlenecks.append((unit, row))
        if row['kitting_status'] == 'issued':
            issued_cnt += 1
            bucket['issued_lines'] += 1
        if Decimal(row['shortage']) > ZERO:
            shortage_cnt += 1
            bucket['shortage_lines'] += 1
        if Decimal(row['pending_quantity']) > ZERO:
            quarantine_cnt += 1
            bucket['quarantine_lines'] += 1
        if row['date_mismatch']:
            mismatch_cnt += 1
            bucket['mismatch_lines'] += 1
        if row.get('stale_stock') and row['kitting_status'] != 'issued':
            stale_reusable += 1
            bucket['stale_reusable_lines'] += 1
    units = []
    ready_units = almost_ready_units = 0
    for bucket in by_unit.values():
        unready = sorted(bucket.pop('_unready'), key=_bottleneck_rank)
        missing = bucket['total_lines'] - bucket['ready_lines']
        can_assemble = bucket['total_lines'] > 0 and missing == 0
        almost_ready = 0 < missing <= ALMOST_READY_LIMIT
        if can_assemble:
            ready_units += 1
        elif almost_ready:
            almost_ready_units += 1
        pct = round(bucket['ready_lines'] / bucket['total_lines'] * 100, 1) if bucket['total_lines'] else 0.0
        units.append(
            {
                **bucket,
                'missing_lines': missing,
                'can_assemble': can_assemble,
                'almost_ready': almost_ready,
                'kitting_pct': pct,
                'bottlenecks': [_bottleneck_payload(row, bucket['assembly_unit']) for row in unready[:5]],
            }
        )
    units.sort(key=lambda u: (u['kitting_pct'], u['assembly_unit']))
    all_bottlenecks.sort(key=lambda item: _bottleneck_rank(item[1]))
    return {
        'total_lines': total,
        'ready_lines': ready,
        'issued_lines': issued_cnt,
        'shortage_lines': shortage_cnt,
        'quarantine_lines': quarantine_cnt,
        'mismatch_lines': mismatch_cnt,
        'stale_reusable_lines': stale_reusable,
        'ready_units': ready_units,
        'almost_ready_units': almost_ready_units,
        'kitting_pct': round(ready / total * 100, 1) if total else 0.0,
        'units': units,
        'bottleneck_lines': [_bottleneck_payload(row, unit) for unit, row in all_bottlenecks[:8]],
    }


def cancelled_orders(project, item_ids):
    """{物料: 本项目最近一次取消采购的说明}，只用于又回到缺料的行。

    取消采购会把缺料放回来，看上去和从没下过单一样；不写明原因，采购会把设计已不要的料重新买一遍。
    取消之后又有有效采购的不再提示；BOM 的读者不都能看采购单，这里不带单号。
    """
    from apps.core.models import AuditLog

    rows = list(
        PurchaseLine.objects.filter(
            purchase__project=project, purchase__is_deleted=False, item_id__in=list(item_ids)
        ).order_by('pk')
    )
    stopped = [line for line in rows if line.cancelled_quantity > ZERO]
    if not stopped:
        return {}
    records = {}
    for log in (
        AuditLog.objects.filter(
            operation='purchase.cancel_remainder',
            resource__in={f'purchaseorder:{line.purchase_id}' for line in stopped},
        )
        .select_related('actor')
        .order_by('pk')
    ):
        for row in log.detail.get('lines') or []:
            records[row.get('line')] = log

    def when(line):
        return records[line.pk].created_at if line.pk in records else line.updated_at

    lines = {}
    for line in stopped:
        if line.item_id not in lines or when(line) >= when(lines[line.item_id]):
            lines[line.item_id] = line
    # 只有取消之后新下的单才算重新采购；同一张单里没取消的其他单元不算。
    for line in rows:
        last = lines.get(line.item_id)
        if last and line.cancelled_quantity <= ZERO and line.created_at > when(last):
            del lines[line.item_id]
    result = {}
    for item_id, line in lines.items():
        log = records.get(line.pk)
        reason = str(log.detail.get('reason') or '') if log else ''
        day = timezone.localtime(log.created_at).date().isoformat() if log else ''
        person = (log.actor.display_name or log.actor.username) if log else ''
        quantity = f'{line.cancelled_quantity.normalize():f}'
        source = '，'.join(value for value in (day, person) if value)
        result[item_id] = {
            'quantity': str(line.cancelled_quantity),
            'reason': reason,
            'text': f'已取消采购 {quantity}' + (f'（{source}）' if source else '') + (f'：{reason}' if reason else ''),
        }
    return result


def last_received(project, item_ids):
    """{物料: 本项目采购最近一次合格入库日期}；反审冲回的收货不算，历史流水没填实际收货日按登记当天。"""
    from django.db.models import Max
    from django.db.models.functions import Coalesce, TruncDate

    rows = (
        live_receipts(StockMove.objects.filter(project=project, stock__item_id__in=list(item_ids)))
        .annotate(day=Coalesce('received_date', TruncDate('created_at')))
        .values('stock__item_id')
        .annotate(last=Max('day'))
        .values_list('stock__item_id', 'last')
    )
    return {item_id: day.isoformat() for item_id, day in rows}


def received_unissued(project, item_id):
    """本项目采购已到货（扣除退货）但还没领走的数量，即减量后可能多出来、留在共享库存的料。"""
    received = (
        StockMove.objects.filter(project=project, stock__item_id=item_id, kind__in=ARRIVAL_KINDS).aggregate(
            total=Sum('quantity')
        )['total']
        or ZERO
    )
    return max(ZERO, received - issued(project, item_id))


def preview_revision(actor, project, data):
    import uuid

    from django.db import transaction
    from rest_framework.exceptions import APIException

    require_project(actor, project, BOM_WRITERS)
    fields(data, {'expected_revision', 'lines'})
    before = impact(project)
    existing = by_item(project.bom_lines.select_related('item'))
    totals = {row['item']: Decimal(row['quantity']) for row in before['items']}
    submitted = []
    for index, row in enumerate(rows(data)):
        item = identity(row.get('item'), 'item')
        try:
            qty = number(row.get('quantity'), 'quantity', 3, positive=True)
        except ValidationError as exc:
            raise ValidationError({'lines': {index: exc.detail}}) from exc
        matching = existing.get(item, [])
        try:
            unit = target_unit(row, matching)
        except ValidationError:
            continue  # 单元没写明时不臆测目标行，保存校验会在下方说明原因。
        current = None
        if row.get('id') is not None:
            current = next((line for line in matching if line.pk == identity(row['id'], 'id')), None)
        if current is None:
            current = next((line for line in matching if line.assembly_unit == unit), None)
        totals[item] = totals.get(item, ZERO) + qty - (current.quantity if current else ZERO)
        submitted.append((item, unit, qty, current, matching))
    blockers = []
    try:
        # 能否保存交给 revise_bom 在回滚的保存点里实际走一遍（加项目锁和物料锁、写审计后撤销），校验与保存不会两套口径。
        # 代价是预览期间短暂持有这些锁；revise_bom 的读取已按物料分组，耗时不随行数线性增长。
        with transaction.atomic():
            revise_bom(actor, str(uuid.uuid4()), project.pk, data)
            transaction.set_rollback(True)
    except APIException as exc:

        def explain(value):
            if isinstance(value, dict):
                return '；'.join(explain(item) for item in value.values())
            if isinstance(value, list):
                return '；'.join(explain(item) for item in value)
            return str(value)

        blockers.append(explain(exc.detail))
    items = {row['item']: row for row in before['items']}
    added = Item.objects.in_bulk([item for item in totals if item not in items])
    used_by, pending_by = issued_by_item(project, added), incoming_by_item(project, added)
    for item_id, item in added.items():
        used, pending = used_by[item_id], pending_by[item_id]
        items[item_id] = {
            'item': item_id,
            'item_code': item.code,
            'item_name': item.name,
            'quantity': str(ZERO.quantize(Decimal('0.001'))),
            'issued': str(used),
            'incoming': str(pending),
            'minimum': str(used + pending),
        }
    # 只列本次真正改动数量或仍有未处理占用的物料，改动的那一行不会被几百行「差异 0」淹没。
    changed = []
    for row in items.values():
        target = totals.get(row['item'], ZERO)
        difference = target - Decimal(row['quantity'])
        unresolved = max(ZERO, Decimal(row['minimum']) - target)
        if difference or unresolved:
            changed.append((row, target, difference, unresolved))
    stocked_by = received_unissued_by_item(project, [row['item'] for row, *_ in changed])
    shown, warnings = [], []
    for row, target, difference, unresolved in changed:
        stocked = stocked_by[row['item']]
        used, pending = Decimal(row['issued']), Decimal(row['incoming'])
        surplus = max(ZERO, stocked + pending - max(ZERO, target - used))
        shown.append(
            {
                **row,
                'after': str(target),
                'difference': str(difference),
                'unresolved_quantity': str(unresolved),
                'received_in_stock': str(stocked),
                'surplus': str(surplus),
            }
        )
        if difference < 0 and surplus > 0 and not unresolved:
            warnings.append(
                f'{row["item_code"]} {row["item_name"]} 已到货未领 {stocked}、在途 {pending}，变更后多出 {surplus}，'
                '多出的料会留在共享库存；在途部分可联系采购取消余量。'
            )
    shown.sort(key=lambda row: -abs(Decimal(row['difference'])))
    changes = []
    for item_id, unit, qty, current, matching in submitted:
        if item_id not in items:
            continue  # 物料不存在：保存校验已给出原因。
        code, name = items[item_id]['item_code'], items[item_id]['item_name']
        changes.append(
            {
                'item': item_id,
                'item_code': code,
                'item_name': name,
                'assembly_unit': unit,
                'action': 'update' if current else 'create',
                'line': current.pk if current else None,
                'before_unit': current.assembly_unit if current else None,
                'before': str(current.quantity) if current else None,
                'after': str(qty),
            }
        )
        if current is None and matching:
            warnings.insert(
                0,
                f'{code} {name} 已在 {len(matching)} 个单元有用料，本行将新增到「{unit or "未分单元"}」，'
                f'总需求 {sum((line.quantity for line in matching), ZERO)} → {totals[item_id]}。'
                '要修改现有行请在列表行尾用「修改此行」，或在单元里填写现有单元名。',
            )
    involved = [row['item'] for row in shown] or [change['item'] for change in changes]
    purchases = list(
        project.purchases.exclude(status__in=['received', 'cancelled'])
        .filter(lines__item_id__in=involved)
        .values('id', 'code', 'status')
        .distinct()
        .order_by('code')
    )
    return {
        **before,
        'items': shown,
        'unchanged_items': len({row['item'] for row in before['items']} - {row['item'] for row in shown}),
        'changes': changes,
        'warnings': warnings,
        'purchases': purchases,
        'project': project.pk,
        'can_apply': not blockers,
        'blockers': blockers,
    }


def impact(project, user=None):
    """Read-only source links for resolving an engineering change, never a second ledger."""
    items = {}
    lines, plan = allocation(project)
    zero = Decimal('0.000')  # 数量按三位小数输出
    for line in lines:
        used, ordered, unapproved = line_supply(plan[line.pk])
        item = items.setdefault(
            line.item_id,
            {
                'item': line.item_id,
                'item_code': line.item.code,
                'item_name': line.item.name,
                'quantity': zero,
                'issued': zero,
                'incoming': zero,
                'unapproved': zero,
            },
        )
        item['quantity'] += line.quantity
        item['issued'] += used
        item['incoming'] += ordered
        item['unapproved'] += unapproved
    return {
        'revision': revision(project),
        'items': [
            {
                **row,
                'quantity': str(row['quantity']),
                'issued': str(row['issued']),
                'incoming': str(row['incoming']),
                'unapproved': str(row['unapproved']),
                'minimum': str(row['issued'] + row['incoming']),
            }
            for row in items.values()
        ],
        'purchases': list(
            (buy_kinds.scope(user, project.purchases.all()) if user else project.purchases)
            .exclude(status__in=['received', 'cancelled'])
            .values('id', 'code', 'status')
        ),
        'note': '减少总量前先取消采购余量、处理隔离到货和退回未用材料；替换型号请新增物料行。已交付所需材料不能退回。单元的已领、在途和库存优先计入关联该行的采购（已收扣除退货），其余按行顺序分摊显示，不代表单元专属库存。',
    }


def revise_bom(actor, key, project_id, data):
    def execute(user, project):
        fields(data, {'lines', 'expected_revision'})
        state(project, BOM_STATES)
        expected = data.get('expected_revision')
        if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise ValidationError({'expected_revision': '请提供读取 BOM 时的版本，刷新后重试。'})
        if expected != revision(project):
            raise Conflict('BOM 已改变，请重新预览。')
        planned = {}
        existing = list(BOMLine.objects.filter(project=project).select_related('item'))
        grouped = by_item(existing)
        known = {line.assembly_unit for line in existing}
        for index, row in enumerate(rows(data)):
            fields(
                row,
                {
                    'item',
                    'quantity',
                    'change_note',
                    'assembly_unit',
                    'id',
                    'required_date',
                    'application_date',
                    'applicant',
                },
            )
            item_id = identity(row.get('item'), 'item')
            matching = grouped.get(item_id, [])
            try:
                unit = target_unit(row, matching)
                problem = unit_conflict(unit, known)
                if problem:
                    raise ValidationError({'assembly_unit': problem})
            except ValidationError as exc:
                raise ValidationError({'lines': {index: exc.detail}}) from exc
            known.add(unit)
            line_key = (item_id, unit)
            if line_key in planned:
                raise ValidationError('同一物料在同一单元只能出现一次。')
            planned[line_key] = row
        items = lock_items({item_id for item_id, unit in planned})
        prepared = []
        seen_ids = set()
        linked = None  # 关联在途按 BOM 行一次读取，首次用到时查询。
        for index, ((item_id, unit), row) in enumerate(planned.items()):
            if not items[item_id].is_active:
                stopped = items[item_id]
                raise ValidationError(
                    f'物料 {stopped.code} {stopped.name} 已停用，BOM 不能新增或修改该物料；'
                    '请在行尾「操作」用「替换物料」换成在用物料，或移除该行。'
                )
            try:
                qty = number(row.get('quantity'), 'quantity', 3, positive=True)
            except ValidationError as exc:
                raise ValidationError({'lines': {index: exc.detail}}) from exc
            matching = grouped.get(item_id, [])
            if row.get('id') is not None:
                line_id = identity(row['id'], 'id')
                current = next((line for line in matching if line.pk == line_id), None)
                if current is None or line_id in seen_ids:
                    raise ValidationError('BOM 行不存在、重复或物料已改变。替换物料请新增行并处理原行。')
                if any(line.pk != line_id and line.assembly_unit == unit for line in matching):
                    raise ValidationError('目标单元已存在此物料。')
            else:
                current = next((line for line in matching if line.assembly_unit == unit), None)
            if current:
                if current.pk in seen_ids:
                    raise ValidationError('同一 BOM 行不能在一次修订中重复修改。')
                seen_ids.add(current.pk)
            note = text(row, 'change_note', default='' if current is None else None)
            if current:
                if linked is None:
                    linked = linked_incoming_by_line(
                        [line.pk for item in {item for item, _ in planned} for line in grouped.get(item, ())]
                    )
                pending = linked[current.pk]
                if qty < pending:
                    orders = open_purchases(PurchaseLine.objects.filter(bom_line=current))
                    raise Conflict(
                        f'{items[item_id].code} {items[item_id].name}（{unit or "未分单元"}）关联在途采购 {pending}'
                        f'{f"（{orders}）" if orders else ""}，最低可改为 {pending}；'
                        '请联系采购员取消未收余量后再减少。'
                    )
            prepared.append((item_id, unit, qty, note, current))
        problems = total_shortfalls(
            project, existing, [(current, item_id, qty) for item_id, _, qty, _, current in prepared]
        )
        if problems:
            raise Conflict('；'.join(problem['message'] for problem in problems))
        for item_id, unit, qty, note, current in prepared:
            before = str(current.quantity) if current else None
            line = current or BOMLine(project=project, item=items[item_id])
            line.quantity, line.change_note = qty, note
            before_unit = line.assembly_unit
            line.assembly_unit = unit
            row = planned[(item_id, unit)]
            before_request = {
                field: str(getattr(line, field) or '') for field in ('required_date', 'application_date', 'applicant')
            }
            for field in ('required_date', 'application_date'):
                if field in row:
                    setattr(line, field, day(row, field, optional=True))
            if 'applicant' in row:
                line.applicant = text(row, 'applicant', default='', maximum=80)
            save(line, user)
            audit(
                user,
                'bom.revise',
                line,
                before=before,
                after=str(qty),
                reason=note,
                before_unit=before_unit,
                after_unit=line.assembly_unit,
                before_request=before_request,
                after_request={field: str(getattr(line, field) or '') for field in before_request},
            )
        return {'id': project.pk, 'revision': revision(project)}

    return project_action(actor, key, 'bom.revise', project_id, data, BOM_WRITERS, execute)


def set_remark(actor, key, line_id, data):
    """改写 BOM 行备注。只更新这一列：不动更新时间，别人正在编辑的 BOM 修订不会因一条备注失效。"""
    line = lookup(BOMLine, line_id)

    def execute(user, project):
        fields(data, {'remark'})
        state(project, BOM_STATES | {'warranty'})
        current = lookup(BOMLine, line.pk, project=project)
        value = text(data, 'remark', default='')
        BOMLine.objects.filter(pk=current.pk).update(remark=value)
        return audit(user, 'bom.remark', current, before=current.remark, after=value)

    return project_action(
        actor,
        key,
        'bom.remark',
        line.project_id,
        {'line': line.pk, 'data': data},
        BOM_WRITERS | PURCHASERS | WAREHOUSE,
        execute,
    )


CHANGE_OPERATIONS = ('bom.revise', 'bom.remove')
REQUEST_LABELS = {'required_date': '需求日期', 'application_date': '申请日期', 'applicant': '申请人'}


def change_log(project, params):
    """本项目 BOM 的新增、修改、替换与移除记录（含已移除行），取自修订时写下的审计，只读、不另记一本账。"""
    from apps.core.models import AuditLog

    lines = BOMLine.all_objects.filter(project=project).select_related('item')
    search = str(params.get('search') or '').strip()[:100]
    if search:
        lines = lines.filter(
            Q(item__code__icontains=search) | Q(item__name__icontains=search) | Q(assembly_unit__icontains=search)
        )
    found = {f'bomline:{line.pk}': line for line in lines}
    logs = (
        AuditLog.objects.filter(resource__in=list(found), operation__in=CHANGE_OPERATIONS)
        .select_related('actor')
        .order_by('-id')
    )
    for key, condition in (('start', 'created_at__date__gte'), ('end', 'created_at__date__lte')):
        if params.get(key):
            logs = logs.filter(**{condition: day(params, key)})
    return logs, found


def change_row(log, line):
    detail = log.detail if isinstance(log.detail, dict) else {}
    removed = log.operation == 'bom.remove'
    before = detail.get('quantity', str(line.quantity)) if removed else detail.get('before')
    notes = [
        f'{label} {detail["before_request"].get(field) or "空"} → {detail["after_request"].get(field) or "空"}'
        for field, label in REQUEST_LABELS.items()
        if isinstance(detail.get('before_request'), dict)
        and isinstance(detail.get('after_request'), dict)
        and detail['before_request'].get(field) != detail['after_request'].get(field)
    ]
    if not removed and before is not None and detail.get('before_unit') != detail.get('after_unit'):
        notes.insert(0, f'单元 {detail.get("before_unit") or "未分单元"} → {detail.get("after_unit") or "未分单元"}')
    if detail.get('replaced_item'):
        notes.insert(0, f'替换物料 {detail["replaced_item"]} → {detail.get("replacement_item", "")}')
    return {
        'id': log.pk,
        'created_at': log.created_at,
        'actor': log.actor.display_name or log.actor.username,
        'action': 'remove' if removed else 'create' if before is None else 'update',
        'item_code': line.item.code,
        'item_name': line.item.name,
        'assembly_unit': detail.get('assembly_unit', line.assembly_unit) if removed else detail.get('after_unit', ''),
        'before': before,
        'after': None if removed else detail.get('after'),
        'reason': detail.get('reason') or '',
        'details': notes,
    }
