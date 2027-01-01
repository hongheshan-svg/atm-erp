import copy
import re
from datetime import date
from decimal import Decimal

from django.db.models import F, Q, Sum, prefetch_related_objects
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core import wecom
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog, CodeRule
from apps.core.periods import check_dates
from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_APPROVERS,
    MANAGERS,
    PURCHASE_APPROVERS,
    PURCHASERS,
    SUPPLIER_CHECKERS,
    WAREHOUSE,
    project_allowed,
    require_project,
    require_role,
)

from ..models import BOMLine, Entry, Partner, Project, PurchaseLine, PurchaseOrder, StockMove, Task
from . import approval_flows, buy_kinds
from .approval import independent_approval
from .bom import ItemSupply, allocation, check_line_limit, demand, issued, shortage
from .boss_approval import BOSS, exceeded, nearby, purchase_line, purchase_reason, stand_in
from .common import (
    ZERO,
    audit,
    day,
    event_date,
    fields,
    identity,
    integer,
    location_value,
    lock_items,
    lock_stocks,
    lookup,
    number,
    price_text,
    project_action,
    purchase_price,
    rounded,
    rows,
    save,
    state,
    text,
)
from .cost_reasons import reason_value, recognise
from .payment_terms import terms
from .procurement_rules import agreement_overruns, check_second_approver, second_approval_line
from .purchase_changes import pending_requests, require_no_request


def total(purchase):
    return sum((rounded(line.quantity * line.unit_price) for line in purchase.lines.all()), ZERO)


def receiving_status(lines):
    """已批准采购的收货状态：全部收完或取消为已收货/已取消；否则有合格收货或隔离中为部分收货，都没有回到已批准。"""
    if all(line.received_quantity + line.cancelled_quantity == line.quantity + line.replace_quantity for line in lines):
        return 'received' if any(line.received_quantity for line in lines) else 'cancelled'
    return 'partial' if any(line.received_quantity or line.pending_quantity for line in lines) else 'approved'


def ensure_stock_pool(actor):
    """获取或延迟初始化公司公共安全库存备库虚拟项目（用于标准件安全库存补库采购，不进入客户项目利润表）。"""
    from django.db import transaction

    existing = Project.objects.filter(is_stock_pool=True).first()
    if existing is not None:
        return existing
    with transaction.atomic():
        existing = Project.objects.select_for_update().filter(is_stock_pool=True).first()
        if existing is not None:
            return existing
        partner = Partner.objects.filter(code='INTERNAL-STOCK').first()
        if partner is None:
            partner = save(
                Partner(
                    code='INTERNAL-STOCK',
                    name='公司公共备库',
                    kind=Partner.Kind.CUSTOMER,
                    is_active=True,
                ),
                actor,
            )
        return save(
            Project(
                code='STOCK-POOL',
                name='公共安全库存备库',
                customer=partner,
                manager=actor,
                status=Project.Status.ACTIVE,
                is_stock_pool=True,
                requirements='标准件与常备耗材安全库存补货专用备库池，到货后自动进入共享库存供各项目领用。',
            ),
            actor,
        )


def quarantine_arrivals(purchase):
    """{明细ID: 最近一次隔离到货日期}，取自收货审计（隔离到货不产生库存流水）。"""
    result = {}
    logs = AuditLog.objects.filter(operation='purchase.receive', resource=f'purchaseorder:{purchase.pk}')
    for detail, created_at in logs.values_list('detail', 'created_at'):
        try:
            arrived = date.fromisoformat(detail['received_date'])
        except (KeyError, TypeError, ValueError):
            arrived = timezone.localdate(created_at)
        for row in detail.get('lines') or []:
            try:
                line_id, pending = int(row['line']), Decimal(str(row.get('pending_quantity', '0')))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            if pending > ZERO and arrived > result.get(line_id, date.min):
                result[line_id] = arrived
    return result


def _amount_changed(detail):
    """草稿编辑是否改了数量或单价（明细增删也算）；无法解析的历史记录按已修改处理。"""
    try:
        before = {str(row['id']): row for row in detail['before']}
        after = {str(row['id']): row for row in detail['after']['lines']}
        return set(before) != set(after) or any(
            Decimal(str(before[pk][field])) != Decimal(str(after[pk][field]))
            for pk in before
            for field in ('quantity', 'unit_price')
        )
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
        return True


def _applicants(creators):
    result = {pk: {creator} if creator else set() for pk, creator in creators.items()}
    resources = {f'purchaseorder:{pk}': pk for pk in creators}
    submitters = {}
    logs = (
        AuditLog.objects.filter(resource__in=resources, operation__in=['purchase.submit', 'purchase.edit'])
        .order_by('id')
        .values_list('resource', 'operation', 'actor_id', 'detail')
    )
    for resource, operation, actor, detail in logs:
        if operation == 'purchase.submit':
            submitters[resources[resource]] = actor
        elif detail.get('supplier_change') or _amount_changed(detail):
            result[resources[resource]].add(actor)
    for pk, actor in submitters.items():
        result[pk].add(actor)
    return result


# 让采购单回到草稿的处理：审批人退回、同意修改申请、反审。
RETURNS = {'purchase.reject': '退回修改', 'purchase.review_change': '同意修改申请', 'purchase.unapprove': '反审'}


def purchase_trail(purchases):
    """{采购ID: {'submitted_by': 最近一次提交人ID, 'returned': 草稿最近一次被退回的经过或 None}}，整页一次查审计。

    列表据此显示谁提交的单子；被退回、反审回到草稿的单子写明谁、何时、为什么退回，采购不必逐张打开处理记录。
    """
    purchases = list(purchases)
    resources = {f'purchaseorder:{purchase.pk}': purchase.pk for purchase in purchases}
    result = {purchase.pk: {'submitted_by': None, 'returned': None} for purchase in purchases}
    logs = (
        AuditLog.objects.filter(resource__in=resources, operation__in=['purchase.submit', *RETURNS])
        .order_by('id')
        .values_list('resource', 'operation', 'actor_id', 'created_at', 'detail')
    )
    for resource, operation, actor, created_at, detail in logs:
        row = result[resources[resource]]
        if operation == 'purchase.submit':
            row['submitted_by'], row['returned'] = actor, None
        elif operation != 'purchase.review_change' or (detail or {}).get('decision') == 'approve':
            row['returned'] = {
                'action': RETURNS[operation],
                'actor': actor,
                'at': created_at,
                'reason': str((detail or {}).get('reason') or ''),
            }
    drafts = {purchase.pk for purchase in purchases if purchase.status == 'draft'}
    for pk, row in result.items():
        if pk not in drafts:
            row['returned'] = None
    return result


def purchase_applicants(purchase):
    """单条采购的申请人ID集合：创建人、最近一次提交人、待审批前改过供应商、数量或单价的人。

    申请人不能审批本单（管理员例外须填原因，见 approval.independent_approval）。
    """
    return applicants_by_purchase([purchase])[purchase.pk]


def submitted_budget_adjusters(purchase):
    """本单首次提交后调整过本项目预算的审计记录 [(操作人ID, detail)]，按时间升序。"""
    resource = f'purchaseorder:{purchase.pk}'
    first = AuditLog.objects.filter(operation='purchase.submit', resource=resource).order_by('id').first()
    if first is None:
        return []
    return list(
        AuditLog.objects.filter(operation='project.budget', resource=f'project:{purchase.project_id}', id__gt=first.pk)
        .order_by('id')
        .values_list('actor_id', 'detail')
    )


def over_budget_adjusters(purchase):
    """超预算审批时需避嫌的预算调整人：最近一次预算调整人，以及本单提交后参与调整过本项目预算的全部人员。"""
    adjusters = {actor for actor, _ in submitted_budget_adjusters(purchase) if actor}
    if purchase.project.budget_changed_by_id:
        adjusters.add(purchase.project.budget_changed_by_id)
    return adjusters


def review_budget_adjusters(purchase, amount):
    """本单首次提交后调整过本项目预算、且按调整前预算本单会超预算的人（普通批准时视同申请人）。

    提交前的预算调整不受影响；待审期间与本单是否超预算无关的调整也不限制调整人。
    """
    from .budgets import CATEGORIES, analysis

    revisions = submitted_budget_adjusters(purchase)
    adjusters = {actor for actor, _ in revisions if actor}
    if not revisions:
        return adjusters
    before = revisions[0][1].get('before')
    if not isinstance(before, dict) or not set(CATEGORIES) <= set(before):
        return adjusters
    baseline = copy.copy(purchase.project)
    for category in CATEGORIES:
        value = before[category]
        setattr(baseline, f'budget_{category}', None if value in (None, 'None') else Decimal(value))
    return adjusters if analysis(baseline, amount)['over_budget'] else set()


def applicants_by_purchase(purchases):
    """{采购ID: 申请人ID集合}，含当前修改申请人；批量回查审计，供列表/工作台使用。"""
    if hasattr(purchases, 'values_list'):
        purchases = purchases.only('id', 'created_by_id', 'status').select_related(None).prefetch_related(None)
    purchases = list(purchases)
    result = _applicants({purchase.pk: purchase.created_by_id for purchase in purchases})
    for pk, pending in pending_requests(purchases).items():
        result[pk].add(pending['requested_by_id'])
    return result


def bom_cover(project, item_id, *, exclude_line=None):
    """本项目 BOM 对该物料的需求、已领、本项目已到货、在途与还可采购量；物料不在本项目 BOM 内返回 None。

    与关联 BOM 行的采购上限同一口径（需求 − 已领 − 在途），并扣除本项目已到货未领的部分，
    已收货待领的物料不会被当成缺口再买一遍；共享库存不预留，不计入。exclude_line 用于修改草稿时扣除本行。
    """
    needed = BOMLine.objects.filter(project=project, item_id=item_id).aggregate(total=Sum('quantity'))['total']
    if needed is None:
        return None
    lines = PurchaseLine.objects.filter(purchase__project=project, purchase__is_deleted=False, item_id=item_id)
    if exclude_line is not None:
        lines = lines.exclude(pk=exclude_line)
    totals = lines.aggregate(
        pending=Sum(
            F('quantity') + F('replace_quantity') - F('received_quantity') - F('cancelled_quantity'),
            filter=~Q(purchase__status='cancelled'),
        ),
        received=Sum(F('received_quantity') - F('returned_quantity')),
    )
    return cover_values(needed, issued(project, item_id), totals['pending'] or ZERO, totals['received'] or ZERO)


def cover_values(needed, used, pending, received):
    return {
        'needed': needed,
        'issued': used,
        'received': received,
        'incoming': pending,
        'shortage': max(ZERO, needed - max(used, received) - pending),
    }


def supply_cover(supply, item_id, extra=()):
    """bom_cover 的同口径版本，读取来自 ItemSupply；extra 为本单应计入的明细（修改草稿时不含被修改的行）。"""
    needed = supply.needed(item_id)
    if needed is None:
        return None
    pending, received = supply.purchased(item_id, extra)
    return cover_values(needed, supply.issued(item_id), pending, received)


def bom_overrun(project, item, qty, *, exclude_line=None, cover=None):
    """未关联 BOM 行的采购明细超出本项目该物料缺口时返回说明；不在 BOM 内或未超出返回 None。"""
    cover = bom_cover(project, item.pk, exclude_line=exclude_line) if cover is None else cover
    if cover is None or qty <= cover['shortage']:
        return None
    return {
        'item': item.pk,
        'label': f'{item.code} {item.name}',
        'quantity': str(qty),
        'excess': str(qty - cover['shortage']),
        **{key: str(value) for key, value in cover.items()},
    }


def overrun_text(row):
    return (
        f'{row["label"]}：BOM 需求 {row["needed"]}、已领 {row["issued"]}、本项目已到货 {row["received"]}、'
        f'在途 {row["incoming"]}，还可采购 {row["shortage"]}，本单 {row["quantity"]}（超出 {row["excess"]}）'
    )


def require_overrun_reason(overruns, reason):
    """手工采购不得悄悄绕过 BOM 缺口：超出时不拒绝（备件、损耗补买），但必须写明原因并留审计。"""
    if overruns and not reason:
        raise ValidationError(
            {
                'over_bom_reason': '以下物料超出本项目 BOM 缺口：'
                + '；'.join(overrun_text(row) for row in overruns)
                + '。按 BOM 补缺请改用「从 BOM 多选下单」；确需超量采购（备件、损耗补买等）请填写超 BOM 采购原因。'
            }
        )


def bom_review(purchase):
    """审批时按最新 BOM 复核本单未关联 BOM 行的明细：超出本项目缺口或不在 BOM 内的逐条列出，附申请时填写的原因。"""
    notes, warnings, over, outside = {}, [], [], []
    if purchase.project.is_trade:
        # 代采购项目没有 BOM，按合同明细采购，不提示「不在本项目 BOM」。
        return {'bom_warnings': [], 'bom_lines': {}, 'over_bom_reason': ''}
    for line in purchase.lines.select_related('item').order_by('pk'):
        open_quantity = line.quantity + line.replace_quantity - line.cancelled_quantity - line.received_quantity
        if line.bom_line_id or open_quantity <= ZERO:
            continue
        cover = bom_cover(purchase.project, line.item_id, exclude_line=line.pk)
        if cover is None:
            outside.append(line.item.name)
            notes[str(line.pk)] = '不在本项目 BOM'
            continue
        row = bom_overrun(purchase.project, line.item, open_quantity, cover=cover)
        if row:
            over.append(f'{line.item.name} +{row["excess"]}')
            notes[str(line.pk)] = f'超出 BOM 缺口 +{row["excess"]}（还可采购 {row["shortage"]}）'
    if over:
        warnings.append(f'本单含 {len(over)} 行超出 BOM 需求：{"、".join(over)}')
    if outside:
        warnings.append(f'本单含 {len(outside)} 行物料不在本项目 BOM：{"、".join(outside)}')
    reason = ''
    if warnings:
        log = (
            AuditLog.objects.filter(
                resource=f'purchaseorder:{purchase.pk}',
                operation__in=['purchase.create', 'purchase.edit'],
                detail__has_key='over_bom_reason',
            )
            .order_by('-id')
            .first()
        )
        reason = log.detail['over_bom_reason'] if log else ''
    return {'bom_warnings': warnings, 'bom_lines': notes, 'over_bom_reason': reason}


def _mark_original(user, order, code, reason):
    if order.source_po == code:
        return
    # 仅补外部编号索引，保留历史单据的业务日期、状态、行及原审计信息。
    order.source_po = code
    order.save(update_fields=['source_po'])
    audit(user, 'purchase.link_po', order, original_po=code, internal_code=order.code, reason=reason)


def _purchase_codes(user, project, supplier, code, imported, kind, split=False):
    if code and (imported or split):
        # 批量导入已在物料锁之前按主键顺序锁定原单，直接新建仍由编号规则排重。
        root = PurchaseOrder.objects.select_for_update().filter(code=code).first()
        if root:
            if not split:
                require_role(user, SUPPLIER_CHECKERS)
            if root.original_po != code or root.status == 'cancelled' or root.supplier_id != supplier.pk:
                raise ValidationError({'code': '该编号是分单、已取消或供应商不一致，请核对原 PO。'})
            if (root.project_id == project.pk and root.kind == kind) or PurchaseOrder.all_objects.filter(
                source_po=code, project=project, kind=kind
            ).exists():
                raise ValidationError({'code': '该项目已使用此采购单号，请核对原单，不能重复导入。'})
            if PurchaseOrder.objects.filter(
                project=project,
                supplier=supplier,
                kind=kind,
                code__regex=rf'^{re.escape(code)}-[1-9][0-9]*$',
                source_po='',
            ).exists():
                raise ValidationError({'code': '本项目存在同号后缀单，请先核对历史采购单，避免重复入库。'})
            _mark_original(user, root, code, '标准件、非标件分单' if split else '跨项目补录')
            return CodeRule.generate_code('purchase'), code
    return CodeRule.generate_code('purchase', custom=code), ''


def po_candidates(user):
    require_role(user, SUPPLIER_CHECKERS)
    parts = list(
        PurchaseOrder.objects.filter(code__regex=r'-[1-9][0-9]*$', source_po='')
        .exclude(status='cancelled')
        .select_related('supplier', 'project')
        .order_by('code')
    )
    roots = (
        PurchaseOrder.objects.exclude(status='cancelled')
        .select_related('project')
        .in_bulk({part.code.rsplit('-', 1)[0] for part in parts}, field_name='code')
    )
    result = []
    for part in parts:
        root = roots.get(part.code.rsplit('-', 1)[0])
        if not root or root.original_po != root.code or root.supplier_id != part.supplier_id:
            continue
        if root.project_id != part.project_id:
            result.append(
                {
                    'id': part.pk,
                    'code': part.code,
                    'original_po': root.code,
                    'supplier': root.supplier_id,
                    'supplier_name': part.supplier.name,
                    'project': part.project.code,
                    'root_project': root.project.code,
                }
            )
    return result


def link_po(actor, key, data):
    fields(data, {'items', 'reason'})
    reason = text(data, 'reason', maximum=500)
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 200:
        raise ValidationError({'items': '请选择 1 至 200 张已核实的历史采购单。'})

    def execute(user):
        ids, codes = set(), set()
        for row in items:
            fields(row, {'id', 'original_po', 'supplier'})
            ids.add(identity(row.get('id'), 'id'))
            codes.add(text(row, 'original_po', maximum=30))
        orders = list(
            PurchaseOrder.objects.select_for_update()
            .filter(Q(pk__in=ids) | Q(code__in=codes))
            .exclude(status='cancelled')
            .order_by('pk')
        )
        by_id, roots = {o.pk: o for o in orders}, {o.code: o for o in orders}
        for row in items:
            part, root = by_id.get(int(row['id'])), roots.get(row['original_po'])
            if (
                not part
                or not root
                or root.pk in ids
                or part.source_po
                or root.code != root.original_po
                or root.supplier_id != part.supplier_id
                or root.supplier_id != identity(row.get('supplier'), 'supplier')
                or not re.fullmatch(rf'{re.escape(root.code)}-[1-9][0-9]*', part.code)
                or part.project_id == root.project_id
                or PurchaseOrder.all_objects.filter(
                    source_po=root.code, project_id=part.project_id, kind=part.kind
                ).exists()
            ):
                raise Conflict('原 PO、供应商或项目不匹配，或已归并过该项目。请刷新候选清单。')
            _mark_original(user, root, root.code, reason)
            _mark_original(user, part, root.code, reason)
        return {'linked': len(items)}

    return perform(
        actor=actor,
        key=key,
        operation='purchase.link_po',
        payload=data,
        authorize=lambda user: require_role(user, SUPPLIER_CHECKERS),
        execute=execute,
    )


def build_purchase(user, project, data, *, replenish=False, imported=False):
    """新建采购单（已在项目锁和动作回执的事务里）：直接新建、合单与询价定标共用。

    一张单只能是标准件或非标件。同时选了两类的自动拆成两张，返回第一张，另附 split 列出全部。
    """
    groups = buy_kinds.split(user, rows(data))
    if len(groups) == 1:
        ((kind, lines),) = groups.items()
        return _build_one(user, project, data, lines, kind, replenish=replenish, imported=imported)
    created = [
        _build_one(user, project, data, lines, kind, replenish=replenish, imported=imported, split=index)
        for index, (kind, lines) in enumerate(groups.items(), 1)
    ]
    orders = {row.pk: row for row in PurchaseOrder.objects.filter(pk__in=[row['id'] for row in created])}
    return {
        **created[0],
        'split': [
            {'id': row['id'], 'code': orders[row['id']].code, 'kind_label': orders[row['id']].get_kind_display()}
            for row in created
        ],
    }


def _build_one(user, project, data, lines, kind, *, replenish, imported, split=0):
    """lines 是 [(原来第几行, 明细)]，报错仍指向提交时的那一行。"""
    fields(
        data,
        {
            'project',
            'is_stock_replenishment',
            'supplier',
            'order_date',
            'due_date',
            'payment_due_date',
            'payment_term',
            'payment_days',
            'note',
            'lines',
            'from_demand',
            'code',
            'warranty_months',
            'over_bom_reason',
            'cost_reason',
        },
    )
    state(project, {'active', 'delivering', 'warranty'})
    over_bom_reason = text(data, 'over_bom_reason', default='')
    order_reason = reason_value(data)
    supplier = lookup(Partner, data.get('supplier'), 'supplier', is_active=True, kind__in=['supplier', 'both'])
    agreed = terms(data, supplier)
    if agreed['payment_term'] != 'manual' and data.get('payment_due_date'):
        raise ValidationError({'payment_due_date': '自动账期按实际收货计算，请清空指定付款日期。'})
    from_demand = data.get('from_demand', False)
    if not isinstance(from_demand, bool):
        raise ValidationError({'from_demand': '必须为布尔值。'})
    if replenish and from_demand:
        raise ValidationError({'from_demand': '安全库存补货采购不关联项目 BOM 缺口。'})
    prepared = {}
    positions = {}
    for index, row in lines:
        fields(row, {'item', 'bom_line', 'quantity', 'unit_price', 'due_date', 'remark', 'cost_reason'})
        item_id = identity(row.get('item'), 'item')
        bom_id = identity(row['bom_line'], 'bom_line') if row.get('bom_line') is not None else None
        row_key = (item_id, bom_id)
        if row_key in prepared:
            raise ValidationError(
                {'lines': {index: {'item': '同一采购单不能重复添加同一 BOM 行或未关联 BOM 的物料。'}}}
            )
        prepared[row_key] = row
        positions[row_key] = index
    items = lock_items({item_id for item_id, _ in prepared})
    gaps = {row['bom_line']: Decimal(row['shortage']) for row in demand(project)} if from_demand else {}
    overruns = []
    code, source_po = _purchase_codes(
        user, project, supplier, text(data, 'code', default='', maximum=30), imported, kind, split=split > 1
    )
    purchase = save(
        PurchaseOrder(
            code=code,
            source_po=source_po,
            project=project,
            supplier=supplier,
            kind=kind,
            order_date=event_date(data, 'order_date') if data.get('order_date') else timezone.localdate(),
            due_date=day(data, 'due_date'),
            payment_due_date=day(data, 'payment_due_date') if data.get('payment_due_date') else None,
            note=text(data, 'note', default=''),
            warranty_months=integer(data, 'warranty_months', 12, minimum=1, maximum=120),
            **agreed,
        ),
        user,
    )
    # BOM 行、已领与在途按物料一次读取；本单前面已保存的明细在内存里计入在途，与逐行查库结果相同。
    supply, written = ItemSupply(project, items), []
    for (item_id, bom_id), row in prepared.items():
        index = positions[item_id, bom_id]
        if not items[item_id].is_active:
            raise ValidationError({'lines': {index: {'item': f'已停用物料 {items[item_id].code} 不能新建采购。'}}})
        try:
            qty = number(row.get('quantity'), 'quantity', 3, positive=True)
            price = purchase_price(row.get('unit_price'))
            line_due = day(row, 'due_date') if row.get('due_date') else purchase.due_date
            line_remark = text(row, 'remark', default='')
            line_reason = reason_value(row) or order_reason
            number(rounded(qty * price), 'line_amount')
        except ValidationError as exc:
            raise ValidationError({'lines': {index: exc.detail}}) from exc
        bom = None
        if row.get('bom_line') is not None:
            bom = supply.line(bom_id, item_id)
            if bom is None:
                # 不在本项目在用 BOM 里：与原来一样按单条查询返回 404。
                bom = lookup(BOMLine, row['bom_line'], 'bom_line', project=project, item_id=item_id)
                _, plan = allocation(bom.project_id, item_id=bom.item_id)
            else:
                plan = supply.plan(item_id, written)
            check_line_limit(bom, qty, plan=plan)
            pending, _ = supply.purchased(item_id, written)
            if qty > max(ZERO, (supply.needed(item_id) or ZERO) - supply.issued(item_id) - pending):
                raise Conflict('采购数量超过当前 BOM 剩余需求，请刷新后重新确认。')
        if from_demand and (not bom or qty > gaps.get(bom.pk, ZERO)):
            raise Conflict('采购数量超过当前缺口，请刷新需求后重试。')
        overrun = None
        if bom is None:
            # 先于本行落库计算，本单前面已保存的同物料明细计入在途。
            cover = supply_cover(supply, item_id, written)
            overrun = None if cover is None else bom_overrun(project, items[item_id], qty, cover=cover)
            if overrun:
                overruns.append(overrun)
        line = save(
            PurchaseLine(
                purchase=purchase,
                item=items[item_id],
                bom_line=bom,
                quantity=qty,
                unit_price=price,
                due_date=line_due,
                remark=line_remark,
                # 没有选归类时按行备注识别。整单说明、超 BOM 原因不一定说的是每一行：只有一行时才直接采用，
                # 多行的留空（按正常采购计），由成本页列为建议逐行确认。
                cost_reason=line_reason
                or recognise(line_remark)
                or (
                    recognise(over_bom_reason if overrun else '', purchase.note)
                    if len(prepared) == 1 and not split
                    else ''
                ),
            ),
            user,
        )
        written.append((purchase.status, line))
    number(total(purchase), 'total_amount')
    require_overrun_reason(overruns, over_bom_reason)
    if overruns:
        return audit(user, 'purchase.create', purchase, over_bom=overruns, over_bom_reason=over_bom_reason)
    if source_po:
        return audit(user, 'purchase.create', purchase, original_po=source_po)
    return audit(user, 'purchase.create', purchase)


def create_purchase(actor, key, data, *, imported=False):
    replenish = data.get('is_stock_replenishment', False) if isinstance(data, dict) else False
    if not isinstance(replenish, bool):
        raise ValidationError({'is_stock_replenishment': '必须为布尔值。'})
    project_id = data.get('project') if isinstance(data, dict) else None
    if replenish:
        require_role(actor, PURCHASERS)
        pool = ensure_stock_pool(actor)
        project_id = pool.pk

    def execute(user, project):
        return build_purchase(user, project, data, replenish=replenish, imported=imported)

    return project_action(actor, key, 'purchase.create', project_id, data, PURCHASERS, execute)


def draft_owner_allowed(user, purchase):
    """未批准采购单（草稿、待审批）的修改、提交和整单作废：建单人本人，或项目内的采购审批岗位（管理员、项目经理、采购经理）。

    其他采购员只能查看，避免替别人改单或替别人提交、作废；没有建单人的历史单据仍按采购岗位处理。
    """
    return purchase.created_by_id in (None, user.pk) or project_allowed(user, purchase.project, PURCHASE_APPROVERS)


def require_draft_owner(user, purchase):
    if not draft_owner_allowed(user, purchase):
        raise PermissionDenied('只能修改、提交或作废本人创建的采购单；需要他人代办请联系采购经理。')


def purchase_action(actor, key, operation, purchase_id, data, roles, execute, *, authorize_action=None):
    purchase = lookup(PurchaseOrder, purchase_id)

    def perform(user, project):
        current = get_object_or_404(PurchaseOrder.objects.select_for_update(), pk=purchase.pk, project=project)
        buy_kinds.require_purchase(user, current)
        return execute(user, current)

    return project_action(
        actor,
        key,
        operation,
        purchase.project_id,
        {'purchase': purchase.pk, 'data': data},
        roles,
        perform,
        authorize_action=authorize_action,
    )


def submit(actor, key, purchase_id, data, *, notify=True):
    """notify=False：紧接着就自动批准，不必再通知审批人。"""

    def execute(user, purchase):
        fields(data, set())
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, {'draft'})
        require_draft_owner(user, purchase)
        if not purchase.lines.exists():
            raise ValidationError('采购单没有明细。')
        purchase.status = 'submitted'
        purchase.first_approved_by, purchase.first_approved_at = None, None
        save(purchase, user)
        amount = total(purchase)
        boss_line = purchase_line(purchase, amount)
        nearby_sum = amount + sum((val for _, val in nearby(purchase)), ZERO)
        applicants = purchase_applicants(purchase)
        inst = approval_flows.start(
            user,
            'purchase',
            f'purchaseorder:{purchase.pk}',
            amount=amount,
            nearby_amount=nearby_sum,
            project=purchase.project,
            exclude_user_ids=applicants,
            force_boss=boss_line is not None,
        )
        if inst is not None:
            approvers = (
                [
                    u.pk
                    for u in approval_flows.current_step_users(
                        inst, project=purchase.project, exclude_user_ids=applicants
                    )
                ]
                if notify
                else []
            )
        else:
            approvers = wecom.users_with_roles(BUSINESS_PURCHASE_APPROVERS, exclude_ids={user.pk}) if notify else []
        wecom.notify_on_commit(
            approvers,
            f'待审批采购单：{purchase.code}',
            f'项目：{purchase.project.name}\n供应商：{purchase.supplier.name}\n含税合计：¥{amount:.2f}\n提交人：{user.display_name or user.username}',
            f'/purchases?focus={purchase.pk}',
            in_chat=True,
        )
        return audit(user, 'purchase.submit', purchase)

    return purchase_action(actor, key, 'purchase.submit', purchase_id, data, PURCHASERS, execute)


def approve(actor, key, purchase_id, data, *, override=False):
    def execute(user, purchase):
        from .budgets import purchase_check, purchase_visibility

        fields(data, {'reason', 'expected_snapshot', 'confirmed'} if override else {'reason'})
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, {'submitted'})
        require_no_request(purchase)
        report = purchase_check(purchase)
        reason = text(data, 'reason', default='')
        # 管理员审批本人申请的例外仍须写明原因：按用户实际填写的内容判断，不用缺省动作名凑数。
        self_approval = independent_approval(user, purchase_applicants(purchase), reason)
        budget_adjuster_approval = False
        if override:
            reason = text(data, 'reason')
            if data.get('confirmed') is not True:
                raise ValidationError({'confirmed': '请明确确认超预算批准。'})
            if not isinstance(data.get('expected_snapshot'), str) or len(data['expected_snapshot']) != 64:
                raise ValidationError({'expected_snapshot': '请先查看最新预算检查结果。'})
            if data['expected_snapshot'] != report['snapshot']:
                raise Conflict('预算或成本已变化，请重新打开采购审批。')
            if not report['over_budget']:
                raise Conflict('当前没有超预算，请使用普通批准。')
            adjusters = over_budget_adjusters(purchase)
            if user.pk in adjusters:
                raise PermissionDenied('预算调整人不能批准本项目超预算采购，请由其他经理审批。')
            budget_adjuster_approval = False
        elif report['over_budget']:
            warnings = purchase_visibility(user, report, purchase.project)['warnings']
            raise Conflict('；'.join(warnings) + '。请重新打开审批，填写超预算批准原因。')
        else:
            budget_adjuster_approval = independent_approval(
                user,
                review_budget_adjusters(purchase, Decimal(report['purchase_amount'])),
                reason,
                denied='你在本单提交后调整过项目预算，按调整前预算本单会超预算，不能由你批准；'
                '请交由其他有权限的人员审批，管理员例外须填写原因。',
                reason_required='管理员调整预算后批准本单，必须填写例外审批原因并保留审计。',
            )
        overruns = agreement_overruns(purchase)
        if overruns and not reason:
            summary = '、'.join(
                f'{row["item"]} ¥{row["unit_price"]}（协议价 ¥{row["agreement_price"]}）' for row in overruns
            )
            raise Conflict(f'以下明细高于供应商协议价：{summary}。请在审批说明里写明原因后再批准。')
        amount = total(purchase)
        tier = second_approval_line(amount)
        second_exception = False
        inst = approval_flows.active_instance(f'purchaseorder:{purchase.pk}')
        if inst is not None and inst.status == 'pending':
            applicants = purchase_applicants(purchase)
            ok, err = approval_flows.can_approve(user, inst, project=purchase.project, exclude_user_ids=applicants)
            if not ok:
                raise PermissionDenied(err)
            all_done, _, nxt, next_user_ids = approval_flows.advance(
                user,
                inst,
                note=reason or '批准采购',
                project=purchase.project,
                exclude_user_ids=applicants,
            )
            if not all_done:
                if purchase.first_approved_by_id is None:
                    purchase.first_approved_by, purchase.first_approved_at = user, timezone.now()
                    save(purchase, user)
                step_label = nxt['label'] if nxt else '下一级审批'
                wecom.notify_on_commit(
                    next_user_ids,
                    f'采购单待「{step_label}」：{purchase.code}',
                    f'项目：{purchase.project.name}\n供应商：{purchase.supplier.name}\n含税合计：¥{amount:.2f}\n前序审批：{user.display_name or user.username}',
                    f'/purchases?focus={purchase.pk}',
                    in_chat=True,
                )
                return audit(
                    user,
                    'purchase.approve_first',
                    purchase,
                    reason=reason or f'审批通过，转交{step_label}',
                    tier=None if tier is None else str(tier),
                    amount=str(amount),
                    boss_approved=stand_in(user, reason) and (purchase_line(purchase, amount) is not None or None),
                    over_budget=override,
                    self_approval=self_approval,
                    price_overruns=overruns,
                    budget_check=report,
                )
        else:
            # 超过总经理审批金额：总经理（或写明原因的管理员）批过才算批准，其他审批人批的只算一级审批。
            boss_line = purchase_line(purchase, amount)
            agreed = boss_line is None or stand_in(user, reason)
            first = purchase.first_approved_by_id is None
            if not first and not agreed:
                raise PermissionDenied(f'{purchase_reason(purchase, amount, boss_line)}，须由总经理批准。')
            if first and (tier is not None or not agreed):
                # 第一位审批人只做一级审批，单据仍待批准，交总经理或经理终审。
                purchase.first_approved_by, purchase.first_approved_at = user, timezone.now()
                save(purchase, user)
                finals = wecom.users_with_roles(BUSINESS_MANAGERS if agreed else BOSS, exclude_ids={user.pk})
                line, label = (tier, '达到二级审批线') if agreed else (boss_line, '超过总经理审批金额')
                wecom.notify_on_commit(
                    finals,
                    f'采购单待终审：{purchase.code}',
                    f'项目：{purchase.project.name}\n供应商：{purchase.supplier.name}\n含税合计：¥{amount:.2f}（{label} ¥{line:.2f}）\n一级审批：{user.display_name or user.username}',
                    f'/purchases?focus={purchase.pk}',
                )
                return audit(
                    user,
                    'purchase.approve_first',
                    purchase,
                    reason=reason or '一级审批',
                    tier=None if tier is None else str(tier),
                    amount=str(amount),
                    boss_approved=agreed and (boss_line is not None or None),
                    over_budget=override,
                    self_approval=self_approval,
                    price_overruns=overruns,
                    budget_check=report,
                )
            if tier is not None:
                second_exception = check_second_approver(user, purchase, reason)
        reason = reason or '批准采购'
        # 反审过的采购单已有一条作废的应付（一单一条）：重新批准时沿用它，按新金额重新起算。
        entry = Entry.objects.select_for_update().filter(purchase=purchase).first()
        if entry is None:
            entry = Entry(project=purchase.project, purchase=purchase, kind='payable', title=f'采购 {purchase.code}')
        elif not entry.cancelled:
            raise Conflict('本单已有应付，请刷新采购单。')
        entry.amount = total(purchase)
        entry.credit_amount, entry.cancelled = ZERO, False
        entry.due_date = purchase.payment_due_date or purchase.due_date
        save(entry, user)
        purchase.status = 'approved'
        save(purchase, user)
        if purchase.created_by_id and purchase.created_by_id != user.pk:
            wecom.notify_on_commit(
                [purchase.created_by_id],
                f'采购单已批准：{purchase.code}',
                f'项目：{purchase.project.name}\n供应商：{purchase.supplier.name}\n审批人：{user.display_name or user.username}\n说明：{reason}',
                f'/purchases?focus={purchase.pk}',
            )
        return audit(
            user,
            'purchase.approve',
            purchase,
            over_budget=override,
            reason=reason,
            amount=str(amount),
            boss_approved=True if exceeded('boss_purchase_amount', amount) is not None else None,
            self_approval=self_approval,
            budget_adjuster_approval=budget_adjuster_approval,
            budget_check=report,
            bom_check=bom_review(purchase),
            price_overruns=overruns,
            second_approval=None
            if tier is None
            else {
                'tier': str(tier),
                'first_approved_by': purchase.first_approved_by_id,
                'admin_exception': second_exception,
            },
        )

    operation = 'purchase.approve_over_budget' if override else 'purchase.approve'
    has_custom = approval_flows.active_instance(f'purchaseorder:{purchase_id}') is not None
    allowed_roles = (BUSINESS_PURCHASE_APPROVERS | BUSINESS_FINANCE) if has_custom else BUSINESS_PURCHASE_APPROVERS
    return purchase_action(actor, key, operation, purchase_id, data, allowed_roles, execute)


def _cancel_requested(data):
    """收货请求里是否有「余量不再到货」的明细；用于在授权阶段追加采购权限校验。"""
    lines = data.get('lines') if isinstance(data, dict) else None
    return isinstance(lines, list) and any(
        isinstance(row, dict) and row.get('cancel_remainder') is True for row in lines
    )


def _require_cancel_permission(user, project):
    """取消未收余量属于采购职责：收货时一并取消也要有采购岗位及本项目范围，与 cancel-remainder 相同。"""
    try:
        require_role(user, PURCHASERS)
        require_project(user, project, PURCHASERS)
    except PermissionDenied as exc:
        raise PermissionDenied(
            '「余量不再到货」会取消未收余量并冲减应付，需要采购权限；请由采购在「取消未收余量」处理。'
        ) from exc


def receive_into(user, purchase, data, *, from_quarantine=False):
    """在已加锁的项目和采购单内收货；仓库收货与供应商直发签收共用。"""
    allowed = {'location', 'new_location', 'lines', 'reason', 'received_date', 'backfill_reason'}
    fields(data, allowed if from_quarantine else allowed | {'cancel_reason'})
    received_date = day(data, 'received_date') if data.get('received_date') else timezone.localdate()
    if received_date > timezone.localdate():
        raise ValidationError({'received_date': '实际收货日期不能晚于今天。'})
    state(purchase.project, {'active', 'delivering', 'warranty'})
    state(purchase, {'approved', 'partial'})
    # Also check quarantine-only arrivals, which do not create a StockMove yet.
    check_dates(received_date)
    backfill_reason = text(data, 'backfill_reason', default='')
    if received_date < purchase.order_date and not backfill_reason:
        raise ValidationError({'backfill_reason': '收货日期早于下单日期，请填写补录原因。'})
    location = location_value(data)
    # 正常到货的说明选填（可写送货单号），缺省记为动作名；补录、退货、取消等纠错动作仍须写明原因。
    reason = text(data, 'reason', default='') or ('隔离品合格入库' if from_quarantine else '采购收货')
    lines = {line.pk: line for line in purchase.lines.select_for_update().order_by('item_id', 'pk')}
    selected, seen, remarks, concessions = {}, set(), {}, {}
    # 「余量不再到货」：本次收货后取消该明细剩余未收数量，{明细ID: 请求中的行号}。
    cancels = {}
    row_fields = {'line', 'quantity', 'pending_quantity', 'remark'}
    allowed_row = (
        row_fields | {'concession_price', 'concession_reason'} if from_quarantine else row_fields | {'cancel_remainder'}
    )
    for index, row in enumerate(rows(data)):
        fields(row, allowed_row)
        try:
            remark = text(row, 'remark', default='')
        except ValidationError as exc:
            raise ValidationError({'lines': {index: exc.detail}}) from exc
        cancel = row.get('cancel_remainder', False)
        if not isinstance(cancel, bool):
            raise ValidationError({'lines': {index: {'cancel_remainder': '必须为布尔值。'}}})
        line_id = identity(row.get('line'), 'line')
        if line_id in seen or line_id not in lines:
            raise ValidationError('收货明细重复或不属于此采购单。')
        seen.add(line_id)
        qty = number(row.get('quantity'), 'quantity', 3)
        pending = number(row.get('pending_quantity', '0'), 'pending_quantity', 3)
        line = lines[line_id]
        if cancel:
            cancels[line_id] = index
        if not from_quarantine and qty == ZERO and pending == ZERO:
            continue
        if line.revision_pending:
            raise Conflict(
                f'{line.item.code} {line.item.name} 是换版改单的新版明细，请采购先向供应商确认新图（或取消余量）后再收货。'
            )
        if from_quarantine:
            if pending or qty <= ZERO or qty > line.pending_quantity:
                raise Conflict('处理数量超过待处理数量。')
            raw_cp = row.get('concession_price')
            if raw_cp not in (None, ''):
                try:
                    c_price = purchase_price(raw_cp, 'concession_price')
                    c_reason = text(row, 'concession_reason')
                except ValidationError as exc:
                    raise ValidationError({'lines': {index: exc.detail}}) from exc
                if c_price >= line.unit_price:
                    raise ValidationError(
                        {'lines': {index: {'concession_price': '让步接收折价单价必须低于原采购单价。'}}}
                    )
                concessions[line_id] = (c_price, c_reason)
            elif row.get('concession_reason'):
                raise ValidationError({'lines': {index: {'concession_price': '填写让步原因时请同时填写折价单价。'}}})
            line.pending_quantity -= qty
        elif (
            qty + pending <= ZERO
            or qty + pending
            > line.quantity
            + line.replace_quantity
            - line.received_quantity
            - line.cancelled_quantity
            - line.pending_quantity
        ):
            raise Conflict('收货数量超过未收余量，请刷新后重试。')
        line.pending_quantity += pending
        save(line, user)
        selected[line_id] = qty
        remarks[line_id] = remark
    if not selected and not cancels:
        raise ValidationError('请至少填写一条到货数量。')
    if cancels:
        cancel_reason = text(data, 'cancel_reason')
    elif 'cancel_reason' in data:
        raise ValidationError({'cancel_reason': '没有勾选「余量不再到货」的明细，无需填写取消原因。'})
    if from_quarantine:
        arrivals = quarantine_arrivals(purchase)
        for line_id in selected:
            arrived = arrivals.get(line_id)
            if arrived and received_date < arrived:
                raise ValidationError(
                    {
                        'received_date': f'合格入库日期不能早于{lines[line_id].item.name}的隔离到货日期 '
                        f'{arrived.isoformat()}，请填写该日期当天或之后的检验合格日期。'
                    }
                )
    from .revisions import receive_rework, rework_items

    arriving = [lines[line_id] for line_id, qty in selected.items() if qty]
    # 在库旧版返修的收货要同时出库旧版：旧版与新版物料按主键一次锁齐，再锁新版收货库位。
    lock_items({line.item_id for line in arriving} | rework_items(arriving))
    stocks = lock_stocks([line.item_id for line in arriving], location, user)
    credit_delta = ZERO
    concession_details = []
    for line_id, qty in selected.items():
        if not qty:
            continue
        line = lines[line_id]
        before_received = line.received_quantity
        full_value = rounded((before_received + qty) * line.unit_price) - rounded(before_received * line.unit_price)
        # 退货换货补发收货：超出原合同有效量（quantity - cancelled_quantity）的部分属于补发，须回冲原退货应付贷项。
        normal_cap = line.quantity - line.cancelled_quantity
        rep_start = max(before_received, normal_cap)
        rep_qty = max(ZERO, (before_received + qty) - rep_start)
        if rep_qty > ZERO:
            rep_restore = rounded((rep_start + rep_qty) * line.unit_price) - rounded(rep_start * line.unit_price)
            credit_delta -= rep_restore
        line_remark = remarks[line_id]
        if line_id in concessions:
            c_price, c_reason = concessions[line_id]
            value = rounded(qty * c_price)
            discount = max(ZERO, full_value - value)
            credit_delta += discount
            tag = f'让步接收（原价 ¥{price_text(line.unit_price)} 折价 ¥{price_text(c_price)}，扣款 ¥{discount:.2f}：{c_reason}）'
            line_remark = f'{line_remark}；{tag}' if line_remark else tag
            concession_details.append(
                {
                    'line': line_id,
                    'item': line.item.name,
                    'quantity': str(qty),
                    'before_price': price_text(line.unit_price),
                    'concession_price': price_text(c_price),
                    'discount': f'{discount:.2f}',
                    'reason': c_reason,
                }
            )
        else:
            value = full_value
        stock = stocks[line.item_id]
        stock.quantity += qty
        stock.value += value
        save(stock, user)
        save(
            StockMove(
                stock=stock,
                project=purchase.project,
                purchase_line=line,
                kind='receipt',
                received_date=received_date,
                quantity=qty,
                value=value,
                reason=reason,
                remark=line_remark[:500],
            ),
            user,
        )
        line.received_quantity += qty
        save(line, user)
        receive_rework(user, purchase.project, line, qty, purchase)
    if credit_delta != ZERO:
        entry = Entry.objects.select_for_update().filter(purchase=purchase).first()
        if entry:
            entry.credit_amount = max(ZERO, min(entry.amount, entry.credit_amount + credit_delta))
            save(entry, user)
    purchase.status = receiving_status(purchase.lines.all())
    save(purchase, user)
    operation = 'purchase.quality_accept' if from_quarantine else 'purchase.receive'
    result = {'id': purchase.pk}
    if selected:
        result = audit(
            user,
            operation,
            purchase,
            lines=data['lines'],
            reason=f'{reason}；补录原因：{backfill_reason}' if backfill_reason else reason,
            received_date=received_date.isoformat(),
            backfill_reason=backfill_reason,
            **(
                {'concessions': concession_details, 'credit': str(max(ZERO, credit_delta))}
                if concession_details
                else {}
            ),
        )
    if cancels:
        # 与「取消未收余量」同一套规则：只取消本次收货后的剩余数量，隔离中的明细先处理，应付按累计舍入差冲减。
        remainder = {}
        for line_id, index in cancels.items():
            line = lines[line_id]
            remainder[line_id] = (
                line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity
            )
            if remainder[line_id] <= ZERO:
                raise ValidationError({'lines': {index: {'cancel_remainder': '本次已收足，没有余量可取消。'}}})
        cancel_lines(user, purchase, list(lines.values()), remainder, cancel_reason)
        result = {**result, 'cancelled': [{'line': pk, 'quantity': str(qty)} for pk, qty in remainder.items()]}
    return result


def receive(actor, key, purchase_id, data, *, from_quarantine=False):
    def execute(user, purchase):
        return receive_into(user, purchase, data, from_quarantine=from_quarantine)

    return purchase_action(
        actor,
        key,
        'purchase.quality_accept' if from_quarantine else 'purchase.receive',
        purchase_id,
        data,
        WAREHOUSE,
        execute,
        authorize_action=None if from_quarantine or not _cancel_requested(data) else _require_cancel_permission,
    )


def cancel_lines(user, purchase, lines, selected, reason):
    """取消所选明细的未收余量，「取消未收余量」与收货时「余量不再到货」共用。

    lines 是本单已加锁的全部明细，selected 是 {明细ID: 取消数量}。所选明细有隔离数量时先处理隔离品；
    应付按累计舍入差冲减，明细全部收完或取消时结束采购，并写入 purchase.cancel_remainder 审计。
    """
    by_id = {line.pk: line for line in lines}
    # Pending goods still belong to the supplier commitment. Only selected lines are checked;
    # quarantined goods on other lines must not prevent cancelling an unrelated shortage.
    if any(by_id[pk].pending_quantity for pk in selected):
        raise Conflict('请先处理所选明细隔离中的不合格到货，再取消未收余量。')
    credit = ZERO
    for pk, qty in selected.items():
        line = by_id[pk]
        # 退货待补发的余量在退货时已冲减应付，取消这部分不再重复冲减。
        total_remaining = line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity
        unreceived_replace = min(line.replace_quantity, total_remaining)
        normal_cancel = max(ZERO, qty - unreceived_replace)
        retained = line.quantity - line.cancelled_quantity
        if normal_cancel > ZERO:
            # Difference of cumulative rounded amounts avoids losing a cent across partial cancellations.
            credit += rounded(retained * line.unit_price) - rounded((retained - normal_cancel) * line.unit_price)
        line.cancelled_quantity += qty
        save(line, user)
    entry = Entry.objects.select_for_update().filter(purchase=purchase).first()
    if entry:
        entry.credit_amount += credit
        save(entry, user)
    # 取消不改变收货和隔离数量，只有全部收完或取消时状态才变化。
    status = receiving_status(lines)
    if status in {'received', 'cancelled'}:
        purchase.status = status
    save(purchase, user)
    return audit(
        user,
        'purchase.cancel_remainder',
        purchase,
        credit=str(credit),
        reason=reason,
        lines=[{'line': pk, 'quantity': str(qty)} for pk, qty in selected.items()],
    )


def cancel_remainder(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'reason', 'lines'})
        reason = text(data, 'reason')
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, {'draft', 'submitted', 'approved', 'partial'})
        if purchase.status in {'draft', 'submitted'}:
            require_draft_owner(user, purchase)
        # 待审批单按草稿规则整单作废（尚无应付）；修改申请待审批人处理时不替对方关闭申请。
        if purchase.status == 'submitted' and pending_requests([purchase]):
            raise Conflict('已有待处理的修改申请，请先由审批人处理后再作废。')
        lines = list(purchase.lines.select_for_update().order_by('item_id', 'pk'))
        by_id = {line.pk: line for line in lines}
        selected = {}
        if 'lines' in data:
            if purchase.status in {'draft', 'submitted'}:
                raise ValidationError({'lines': '未批准采购请整单作废；按明细取消仅适用于已批准采购。'})
            for index, row in enumerate(rows(data)):
                fields(row, {'line', 'quantity'})
                pk = identity(row.get('line'), 'line')
                if pk not in by_id or pk in selected:
                    raise ValidationError({'lines': {index: {'line': '明细重复或不属于本采购单。'}}})
                line = by_id[pk]
                remaining = line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity
                try:
                    qty = number(row['quantity'], 'quantity', 3, positive=True) if 'quantity' in row else remaining
                except ValidationError as exc:
                    raise ValidationError({'lines': {index: exc.detail}}) from exc
                if qty <= ZERO or qty > remaining:
                    raise Conflict('取消数量超过该明细未收余量，请刷新后重试。')
                selected[pk] = qty
        else:
            selected = {
                line.pk: line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity
                for line in lines
                if line.quantity + line.replace_quantity > line.received_quantity + line.cancelled_quantity
            }
        return cancel_lines(user, purchase, lines, selected, reason)

    return purchase_action(actor, key, 'purchase.cancel_remainder', purchase_id, data, PURCHASERS, execute)


def reject(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'reason'})
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, {'submitted'})
        require_no_request(purchase)
        reason = text(data, 'reason')
        applicants = purchase_applicants(purchase)
        self_approval = independent_approval(user, applicants, reason)
        inst = approval_flows.active_instance(f'purchaseorder:{purchase.pk}')
        if inst is not None and inst.status == 'pending':
            ok, err = approval_flows.can_approve(user, inst, project=purchase.project, exclude_user_ids=applicants)
            if not ok:
                raise PermissionDenied(err)
        purchase.status = 'draft'
        save(purchase, user)
        approval_flows.close(user, f'purchaseorder:{purchase.pk}', status='rejected', note=reason)
        if purchase.created_by_id and purchase.created_by_id != user.pk:
            wecom.notify_on_commit(
                [purchase.created_by_id],
                f'采购单被退回修改：{purchase.code}',
                f'项目：{purchase.project.name}\n退回人：{user.display_name or user.username}\n原因：{reason}',
                f'/purchases?focus={purchase.pk}',
            )
        return audit(user, 'purchase.reject', purchase, reason=reason, self_approval=self_approval)

    has_custom = approval_flows.active_instance(f'purchaseorder:{purchase_id}') is not None
    allowed_roles = (BUSINESS_PURCHASE_APPROVERS | BUSINESS_FINANCE) if has_custom else BUSINESS_PURCHASE_APPROVERS
    return purchase_action(actor, key, 'purchase.reject', purchase_id, data, allowed_roles, execute)


def locked_lines(purchase):
    """按主键顺序一次锁住本单全部明细，{明细ID: 明细}；采购单行锁已先持有。"""
    return {line.pk: line for line in purchase.lines.select_for_update().order_by('pk')}


def delivery_plan(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'lines', 'reason', 'expected_updated_at'})
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, {'approved', 'partial'})
        try:
            expected = parse_datetime(data.get('expected_updated_at', ''))
        except (ValueError, TypeError):
            expected = None
        if expected != purchase.updated_at:
            raise Conflict('采购已变化，请刷新到货计划。')
        reason = text(data, 'reason', default='') or '更新到货计划'
        before, after, seen = [], [], set()
        lines = locked_lines(purchase)
        for row in rows(data):
            fields(row, {'id', 'due_date'})
            pk = identity(row.get('id'), 'id')
            if pk in seen:
                raise ValidationError('明细重复。')
            seen.add(pk)
            line = lines.get(pk) or get_object_or_404(purchase.lines.select_for_update(), pk=pk)
            if line.received_quantity + line.cancelled_quantity >= line.quantity + line.replace_quantity:
                raise Conflict('已完成的明细不能更改到货计划。')
            before.append({'id': pk, 'due_date': str(line.due_date)})
            line.due_date = day(row, 'due_date')
            after.append({'id': pk, 'due_date': str(line.due_date)})
            save(line, user)
        save(purchase, user)
        return audit(user, 'purchase.delivery_plan', purchase, before=before, after=after, reason=reason)

    return purchase_action(actor, key, 'purchase.delivery_plan', purchase_id, data, PURCHASERS, execute)


def supplier_editable(purchase):
    # 历史收付款通过采购单关联供应商，反审作废的应付也要保留原归属。
    return (
        not purchase.source_po and purchase.status == 'draft' and not Entry.objects.filter(purchase=purchase).exists()
    )


def edit(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(
            data,
            {
                'expected_updated_at',
                'supplier',
                'reason',
                'due_date',
                'payment_due_date',
                'payment_term',
                'payment_days',
                'note',
                'lines',
                'warranty_months',
                'over_bom_reason',
            },
        )
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, {'draft'})
        require_draft_owner(user, purchase)
        over_bom_reason = text(data, 'over_bom_reason', default='')
        version = data.get('expected_updated_at')
        try:
            expected = parse_datetime(version) if isinstance(version, str) else None
        except ValueError:
            expected = None
        if expected != purchase.updated_at:
            raise Conflict('采购单已更新，请刷新后重试。')
        reason = text(data, 'reason')
        supplier_change = None
        if 'supplier' in data and identity(data['supplier'], 'supplier') != purchase.supplier_id:
            if purchase.source_po:
                raise Conflict('跨项目 PO 不能单独变更供应商。')
            if not supplier_editable(purchase):
                raise Conflict('本单已有应付记录，请保留原供应商。需向其他供应商下单时请另建采购单。')
            supplier = lookup(Partner, data['supplier'], 'supplier', is_active=True, kind__in=['supplier', 'both'])
            supplier_change = {
                'old_id': purchase.supplier_id,
                'old_name': purchase.supplier.name,
                'new_id': supplier.pk,
                'new_name': supplier.name,
            }
            purchase.supplier = supplier
        lines = {line.pk: line for line in purchase.lines.select_for_update()}
        agreed = terms(data, purchase)
        if agreed['payment_term'] != 'manual' and data.get('payment_due_date'):
            raise ValidationError({'payment_due_date': '自动账期按实际收货计算，请清空指定付款日期。'})
        for field, value in agreed.items():
            setattr(purchase, field, value)
        if purchase.payment_term != 'manual':
            purchase.payment_due_date = None
        selected = {}
        added_rows = []
        raw_lines = rows(data)
        if not raw_lines:
            raise ValidationError({'lines': '采购单至少保留一条明细；不再需要的采购请使用作废采购。'})
        seen_keys = set()
        for index, row in enumerate(raw_lines):
            if row.get('id') not in (None, ''):
                fields(row, {'id', 'item', 'bom_line', 'quantity', 'unit_price', 'due_date', 'remark', 'cost_reason'})
                pk = identity(row.get('id'), 'id')
                if pk not in lines or pk in selected:
                    raise ValidationError('采购明细不属于本单或重复。')
                existing_line = lines[pk]
                row_key = (existing_line.item_id, existing_line.bom_line_id)
                if row_key in seen_keys:
                    raise ValidationError('同一采购单不能重复添加同一 BOM 行或未关联 BOM 的物料。')
                seen_keys.add(row_key)
                selected[pk] = (index, row)
            else:
                fields(row, {'id', 'item', 'bom_line', 'quantity', 'unit_price', 'due_date', 'remark', 'cost_reason'})
                try:
                    item_id = identity(row.get('item'), 'item')
                    bom_id = identity(row['bom_line'], 'bom_line') if row.get('bom_line') not in (None, '') else None
                except ValidationError as exc:
                    raise ValidationError({'lines': {index: exc.detail}}) from exc
                row_key = (item_id, bom_id)
                if row_key in seen_keys:
                    raise ValidationError('同一采购单不能重复添加同一 BOM 行或未关联 BOM 的物料。')
                seen_keys.add(row_key)
                added_rows.append((index, item_id, bom_id, row))
        removed_ids = sorted(set(lines) - set(selected))
        for pk in removed_ids:
            rem = lines[pk]
            if rem.received_quantity or rem.cancelled_quantity or rem.pending_quantity or rem.revision_id:
                raise Conflict('已有收货、隔离或换版记录的采购明细不能直接删除。')
        new_items = lock_items({item_id for _, item_id, _, _ in added_rows}) if added_rows else {}
        before = [
            {
                'id': pk,
                'item': line.item_id,
                'quantity': str(line.quantity),
                'unit_price': price_text(line.unit_price),
                'due_date': str(line.due_date),
                'remark': line.remark,
            }
            for pk, line in sorted(lines.items())
        ]
        for pk in removed_ids:
            lines[pk].soft_delete(user)
        purchase.due_date = day(data, 'due_date')
        if 'payment_due_date' in data:
            purchase.payment_due_date = day(data, 'payment_due_date') if data.get('payment_due_date') else None
        purchase.note = text(data, 'note', default='')
        if 'warranty_months' in data:
            purchase.warranty_months = integer(data, 'warranty_months', 12, minimum=1, maximum=120)
        active_lines = {pk: lines[pk] for pk in selected}
        all_item_ids = {line.item_id for line in active_lines.values()} | set(new_items)
        overruns = []
        # 其他单据的在途、本项目 BOM 与已领按物料一次读取；本单各行按内存中的当前值计入（已删除行不计入），
        # 与逐行查库（扣除本行）的结果相同。
        supply = ItemSupply(purchase.project, all_item_ids, exclude_purchase=purchase)
        items_loaded = False
        for pk, (index, row) in selected.items():
            line = active_lines[pk]
            try:
                qty = number(row.get('quantity'), 'quantity', 3, positive=True)
                price = purchase_price(row.get('unit_price'))
                line_due = day(row, 'due_date')
                line_remark = text(row, 'remark', default='') if 'remark' in row else line.remark
                line_reason = reason_value(row) if 'cost_reason' in row else line.cost_reason
            except ValidationError as exc:
                raise ValidationError({'lines': {index: exc.detail}}) from exc
            others = [(purchase.status, other) for other in active_lines.values() if other.pk != pk]
            if line.bom_line_id:
                bom = supply.line(line.bom_line_id, line.item_id)
                if bom is None:
                    # 关联的 BOM 行已不在本项目在用 BOM 里：按原来的逐行查库分摊，结果不变。
                    bom = line.bom_line
                    _, plan = allocation(bom.project_id, item_id=bom.item_id, exclude_line=line.pk)
                else:
                    plan = supply.plan(line.item_id, others)
                check_line_limit(bom, qty, plan=plan)
                pending, _ = supply.purchased(line.item_id, [*others, (purchase.status, line)])
                needed = supply.needed(line.item_id) or ZERO
                if qty > needed - supply.issued(line.item_id) - pending + line.quantity:
                    raise Conflict('修改数量超过 BOM 剩余需求。')
                # 与按缺料下单同一缺口口径（扣除本项目已到货及共享库存）：调增不能占用已在库可领的数量；
                # 只核对调增，库存后来到货不会让只改单价、交期的草稿无法保存。
                if qty > line.quantity and qty > shortage(bom, plan[bom.pk]):
                    raise Conflict('采购数量超过当前缺口，请刷新需求后重试。')
            elif qty > line.quantity:
                cover = supply_cover(supply, line.item_id, others)
                if cover is not None:
                    if not items_loaded:
                        # 超缺口说明要用物料名称：本单明细的物料一次读出。
                        prefetch_related_objects(list(active_lines.values()), 'item')
                        items_loaded = True
                    overrun = bom_overrun(purchase.project, line.item, qty, cover=cover)
                    if overrun:
                        overruns.append(overrun)
            line.quantity = qty
            line.unit_price = price
            line.due_date = line_due
            line.remark = line_remark
            line.cost_reason = line_reason
            number(rounded(qty * line.unit_price), 'line_amount')
            save(line, user)
        added_ids = []
        for index, item_id, bom_id, row in added_rows:
            item_obj = new_items[item_id]
            if buy_kinds.item_kind(item_obj) != purchase.kind:
                raise ValidationError(
                    {
                        'lines': {
                            index: {
                                'item': f'这张是{purchase.get_kind_display()}采购单，{item_obj.code} 不是，请另建采购单。'
                            }
                        }
                    }
                )
            if not item_obj.is_active:
                raise ValidationError('已停用物料不能新增采购明细。')
            try:
                qty = number(row.get('quantity'), 'quantity', 3, positive=True)
                price = purchase_price(row.get('unit_price'))
                line_due = day(row, 'due_date') if row.get('due_date') else purchase.due_date
                line_remark = text(row, 'remark', default='')
                line_reason = reason_value(row) or recognise(line_remark)
            except ValidationError as exc:
                raise ValidationError({'lines': {index: exc.detail}}) from exc
            others = [(purchase.status, other) for other in active_lines.values()]
            bom = None
            if bom_id is not None:
                bom = supply.line(bom_id, item_id)
                if bom is None:
                    bom = lookup(BOMLine, bom_id, 'bom_line', project=purchase.project, item_id=item_id)
                    _, plan = allocation(bom.project_id, item_id=bom.item_id)
                else:
                    plan = supply.plan(item_id, others)
                check_line_limit(bom, qty, plan=plan)
                pending, _ = supply.purchased(item_id, others)
                if qty > max(ZERO, (supply.needed(item_id) or ZERO) - supply.issued(item_id) - pending):
                    raise Conflict('采购数量超过当前 BOM 剩余需求，请刷新后重新确认。')
            else:
                cover = supply_cover(supply, item_id, others)
                if cover is not None:
                    overrun = bom_overrun(purchase.project, item_obj, qty, cover=cover)
                    if overrun:
                        overruns.append(overrun)
            number(rounded(qty * price), 'line_amount')
            created_line = save(
                PurchaseLine(
                    purchase=purchase,
                    item=item_obj,
                    bom_line=bom,
                    quantity=qty,
                    unit_price=price,
                    due_date=line_due,
                    remark=line_remark,
                    cost_reason=line_reason,
                ),
                user,
            )
            active_lines[created_line.pk] = created_line
            added_ids.append(created_line.pk)
        number(total(purchase), 'total_amount')
        require_overrun_reason(overruns, over_bom_reason)
        save(purchase, user)
        extra = {'over_bom': overruns, 'over_bom_reason': over_bom_reason} if overruns else {}
        if supplier_change:
            extra['supplier_change'] = supplier_change
        if added_ids:
            extra['added_lines'] = added_ids
        if removed_ids:
            extra['removed_lines'] = removed_ids
        return audit(user, 'purchase.edit', purchase, before=before, after=data, reason=reason, **extra)

    return purchase_action(actor, key, 'purchase.edit', purchase_id, data, PURCHASERS, execute)


def quality_return(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'lines', 'reason'})
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, {'approved', 'partial'})
        reason = text(data, 'reason')
        seen = set()
        lines = locked_lines(purchase)
        for row in rows(data):
            fields(row, {'line', 'quantity'})
            pk = identity(row.get('line'), 'line')
            if pk in seen:
                raise ValidationError('明细重复。')
            seen.add(pk)
            line = lines.get(pk) or get_object_or_404(purchase.lines.select_for_update(), pk=pk)
            qty = number(row.get('quantity'), 'quantity', 3, positive=True)
            if qty > line.pending_quantity:
                raise Conflict('退回数量超过隔离中的到货。')
            line.pending_quantity -= qty
            save(line, user)
        # 隔离品退回后按合格已收与仍隔离数量重算；全部退回且无合格收货时回到已批准待收货。
        purchase.status = receiving_status(lines.values())
        save(purchase, user)
        return audit(user, 'purchase.quality_return', purchase, lines=data['lines'], reason=reason)

    return purchase_action(actor, key, 'purchase.quality_return', purchase_id, data, WAREHOUSE, execute)


def trace_choices(user, purchase):
    require_role(user, MANAGERS)
    require_project(user, purchase.project, MANAGERS)
    buy_kinds.require_purchase(user, purchase)
    state(purchase, {'approved', 'partial', 'received'})
    lines = purchase.lines.filter(
        bom_line=None, service_task=None, revision_role='', quantity__gt=F('cancelled_quantity')
    ).select_related('item')
    bom = {}
    for row in (
        BOMLine.objects.filter(project=purchase.project, item_id__in=lines.values('item_id'))
        .exclude(pk__in=purchase.lines.exclude(bom_line=None).values('bom_line_id'))
        .order_by('pk')
    ):
        bom.setdefault(row.item_id, []).append(
            {'id': row.pk, 'label': f'{row.assembly_unit or "未分单元"} · 需求 {row.quantity:g} · #{row.pk}'}
        )
    tasks = (
        Task.objects.filter(
            project=purchase.project,
            kind='service',
            delivery__project=purchase.project,
            delivery__accepted_date__isnull=False,
            delivery__is_deleted=False,
        )
        .exclude(status='cancelled')
        .select_related('delivery')
    )
    return {
        'lines': [
            {
                'id': row.pk,
                'label': f'#{row.pk} {row.item.code} {row.item.name} {row.item.drawing_number} '
                f'{row.item.drawing_revision} × {row.quantity:g}',
                'units': bom.get(row.item_id, []),
            }
            for row in lines
        ],
        'services': [{'id': row.pk, 'label': f'{row.delivery.code} · {row.title} #{row.pk}'} for row in tasks],
    }


def link_trace(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'line', 'bom_line', 'service_task', 'reason'})
        reason = text(data, 'reason')
        if bool(data.get('bom_line')) == bool(data.get('service_task')):
            raise ValidationError('请选择一个 BOM 单元或一个售后任务。')
        line = get_object_or_404(purchase.lines.select_for_update(), pk=identity(data.get('line'), 'line'))
        choices = trace_choices(user, purchase)
        source = next((row for row in choices['lines'] if row['id'] == line.pk), None)
        if not source:
            raise Conflict('明细已关联或不可补录，请刷新采购单核实。')
        target = 'bom_line' if data.get('bom_line') else 'service_task'
        target_id = identity(data[target], target)
        candidates = source['units'] if target == 'bom_line' else choices['services']
        if not any(row['id'] == target_id for row in candidates):
            raise Conflict('关联目标不属于本项目、物料不一致或已失效，请刷新后重选。')
        model = BOMLine if target == 'bom_line' else Task
        setattr(
            line, target, get_object_or_404(model.objects.select_for_update(), pk=target_id, project=purchase.project)
        )
        save(line, user)
        return audit(user, 'purchase.trace', purchase, line=line.pk, reason=reason, **{target: target_id})

    return purchase_action(actor, key, 'purchase.trace', purchase_id, data, MANAGERS, execute)
