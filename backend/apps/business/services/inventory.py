from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import Collate
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import (
    ADMIN,
    ENGINEERS,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    WAREHOUSE,
    can_read_stock_value,
    require_role,
)

from ..models import (
    BOMLine,
    Entry,
    IssueSlip,
    Item,
    Project,
    PurchaseLine,
    PurchaseOrder,
    PurchaseWarranty,
    Stock,
    StockMove,
    Task,
)
from . import buy_kinds
from .bom import (
    BOM_STATES,
    claimed_by_others,
    claimed_by_others_by_item,
    competing_demand,
    issued,
    issued_by_item,
    line_shortage,
)
from .common import (
    ZERO,
    audit,
    average_price,
    fields,
    identity,
    location_value,
    lock_items,
    lock_stocks,
    lookup,
    move_date,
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
from .open_items import material_issued, waiting_items
from .procurement_rules import require_stock_review, reserved_release, rules, stock_roles


def take_value(stock, qty):
    if qty > stock.quantity:
        raise Conflict('可用库存不足，请刷新后重试。')
    return stock.value if qty == stock.quantity else rounded(stock.value * qty / stock.quantity)


def opening(actor, key, data):
    def execute(user):
        fields(data, {'item', 'location', 'quantity', 'unit_cost', 'reason', 'date'})
        from ..models import Item

        item = lookup(Item, data.get('item'), 'item', is_active=True)
        # 期初由管理员在上线时建立库位，不要求逐个确认新库位。
        location = location_value(data, allow_new=True)
        stock = lock_stocks([item.pk], location, user)[item.pk]
        if stock.quantity or stock.value or stock.moves.exists():
            raise Conflict('此物料库位已有库存历史，请使用盘点。')
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        unit_cost = purchase_price(data.get('unit_cost'), 'unit_cost')
        value = number(rounded(qty * unit_cost), 'value')
        reason = text(data, 'reason', default='') or '期初库存'
        stock.quantity, stock.value = qty, value
        save(stock, user)
        move = save(
            StockMove(
                stock=stock, kind='opening', quantity=qty, value=value, reason=reason, received_date=move_date(data)
            ),
            user,
        )
        return audit(user, 'stock.opening', move)

    return perform(
        actor=actor,
        key=key,
        operation='stock.opening',
        payload=data,
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


def register(actor, key, data):
    """从 BOM 行登记库房已有、但系统里没有的实物：进入共享库存，缺料随之扣减，之后照常领料。

    库位没有历史时记期初，已有历史时记盘点增加；不归属项目，也不算项目采购到货。
    """
    bom_line = lookup(BOMLine, data.get('bom_line') if isinstance(data, dict) else None, 'bom_line')

    def execute(user, project):
        fields(data, {'bom_line', 'location', 'new_location', 'quantity', 'unit_cost', 'reason', 'date'})
        state(project, BOM_STATES | {'warranty'})
        line = lookup(BOMLine, bom_line.pk, 'bom_line', project=project)
        if not line.item.is_active:
            raise Conflict('物料已停用，请先在 BOM 里替换为在用物料。')
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        value = number(rounded(qty * purchase_price(data.get('unit_cost'), 'unit_cost')), 'value')
        reason = text(data, 'reason')
        require_stock_review(user, value, '登记实物')
        location = location_value(data)
        stock = lock_stocks([line.item_id], location, user)[line.item_id]
        kind = 'count' if stock.moves.exists() else 'opening'
        stock.quantity += qty
        stock.value += value
        save(stock, user)
        move = save(
            StockMove(stock=stock, kind=kind, quantity=qty, value=value, reason=reason, received_date=move_date(data)),
            user,
        )
        result = audit(
            user,
            'stock.register',
            move,
            project=project.pk,
            bom_line=line.pk,
            item=line.item_id,
            location=location,
            quantity=str(qty),
            reason=reason,
        )
        # 共享库存不为本项目预留：同时返回还有几个项目待领同一物料，提醒尽早领料。
        others = competing_demand(project, [line.item_id]).get(line.item_id, {}).get('projects', 0)
        return {**result, 'shortage': str(line_shortage(line)), 'other_projects': others}

    return project_action(
        actor, key, 'stock.register', bom_line.project_id, data, stock_roles(WAREHOUSE | {'purchase_manager'}), execute
    )


def count(actor, key, stock_id, data):
    def execute(user):
        fields(data, {'quantity', 'expected_quantity', 'expected_updated_at', 'unit_cost', 'reason'})
        source = lookup(Stock, stock_id)
        stock = lock_stocks([source.item_id], source.location, user)[source.item_id]
        expected = number(data.get('expected_quantity'), 'expected_quantity', 3)
        try:
            timestamp = parse_datetime(text(data, 'expected_updated_at', maximum=50))
        except ValueError:
            timestamp = None
        if stock.quantity != expected or timestamp != stock.updated_at:
            raise Conflict('盘点期间库存发生变化，请重新读取后盘点。')
        qty = number(data.get('quantity'), 'quantity', 3)
        reason = text(data, 'reason')
        if stock.quantity == 0 and qty > 0:
            try:
                require_role(user, ADMIN)
            except PermissionDenied as exc:
                raise PermissionDenied('零库存盘盈需管理员填写单位成本，请联系管理员在库存页面完成盘点。') from exc
            value = rounded(qty * purchase_price(data.get('unit_cost'), 'unit_cost'))
        else:
            if 'unit_cost' in data:
                raise ValidationError({'unit_cost': '只有零库存盘盈可由管理员指定成本。'})
            value = rounded(stock.value * qty / stock.quantity) if stock.quantity else ZERO
        delta_qty, delta_value = qty - stock.quantity, value - stock.value
        require_stock_review(user, delta_value, '本次盘点')
        if delta_qty:
            stock.quantity, stock.value = qty, value
            save(stock, user)
            save(StockMove(stock=stock, kind='count', quantity=delta_qty, value=delta_value, reason=reason), user)
        return audit(user, 'stock.count', stock, quantity=str(qty), delta=str(delta_qty), reason=reason)

    return perform(
        actor=actor,
        key=key,
        operation='stock.count',
        payload={'stock': stock_id, 'data': data},
        authorize=lambda user: require_role(user, stock_roles(WAREHOUSE)),
        execute=execute,
    )


def shared_arrival(project, item_id, qty, confirm_shared, action):
    """库存不按项目预留：领料、采购退货扣减后若不足以覆盖其他项目已到货未领用量，须确认并留痕。"""
    claims = claimed_by_others(project, item_id)
    on_hand = Stock.objects.filter(item_id=item_id).aggregate(total=Sum('quantity'))['total'] or ZERO
    return shared_from(
        claims,
        on_hand,
        qty,
        confirm_shared,
        action,
        lambda: Project.objects.filter(pk__in=claims).order_by('code').values_list('pk', 'code'),
    )


def claim_details(claims, codes):
    return [{'project': code, 'quantity': str(claims[pk])} for pk, code in codes if pk in claims]


def shared_from(claims, on_hand, qty, confirm_shared, action, codes):
    """shared_arrival 的判断部分：claims 为 {项目: 占用量}，codes() 返回按编号排序的 (项目, 编号)，可多于 claims。"""
    claimed = sum(claims.values(), ZERO)
    if on_hand - qty >= claimed:
        return []
    shared = claim_details(claims, codes())
    if not confirm_shared:
        summary = '、'.join(f'{row["project"]} {row["quantity"]}' for row in shared)
        raise Conflict(
            f'本次{action}会占用其他项目已到货、尚未领用的物料（{summary}）。'
            '确认挪用请勾选「允许领用其他项目的到货」后重新提交，并通知相关项目补采。'
        )
    return shared


def bom_remaining(project, item_id):
    """本项目该物料按 BOM 还能领多少：各单元需求合计减已领（售后领料不计）。领料与按 BOM 批量领料共用。"""
    required = (
        BOMLine.objects.filter(project=project, item_id=item_id).aggregate(total=Sum('quantity'))['total'] or ZERO
    )
    return required - issued(project, item_id)


class IssueBatch:
    """一张领料单多行出库时的共用读取：在锁住全部物料后，一次读出各物料 BOM 剩余、全库位在库与其他项目到货占用，
    并按逐行出库的顺序（物料、库位、主键）一次锁住所选库存行；每出库一行在内存里扣减，校验与报错和逐行查询相同。

    物料行锁在整单期间不放，其他请求改不了这些物料的库存，也就改不了在库合计；本项目已领由项目锁保护。
    """

    def __init__(self, project, sources, *, service):
        item_ids = sorted({source.item_id for source in sources})
        # 库位按码位排序（COLLATE "C"），与 Python 排好的出库顺序一致，加锁顺序不变。
        self.stocks = {
            stock.pk: stock
            for stock in Stock.objects.select_for_update()
            .filter(pk__in=[source.pk for source in sources])
            .order_by('item_id', Collate('location', 'C'), 'pk')
        }
        self.remaining = {} if service else bom_remaining_by_item(project, item_ids)
        self.on_hand = dict.fromkeys(item_ids, ZERO)
        for row in Stock.objects.filter(item_id__in=item_ids).values('item_id').annotate(total=Sum('quantity')):
            self.on_hand[row['item_id']] = row['total'] or ZERO
        self.claims = claimed_by_others_by_item(project, item_ids)
        self._codes = None
        self._item_ids = item_ids
        self._reserve = None

    def reserved_release(self, user, item_id, shared, project=None, quantity=None):
        """长周期件预留检查：首次有挪用时一次读出规则与本单全部物料的采购周期。"""
        if not shared:
            return
        if self._reserve is None:
            self._reserve = (
                int(rules()['reserve_lead_days'] or 0),
                dict(Item.objects.filter(pk__in=self._item_ids).values_list('pk', 'lead_days')),
            )
        days, lead_days = self._reserve
        reserved_release(user, item_id, shared, lead_days=lead_days, days=days, project=project, quantity=quantity)

    def stock(self, source, user):
        stock = self.stocks.get(source.pk)
        return stock if stock is not None else lock_stocks([source.item_id], source.location, user)[source.item_id]

    def codes(self):
        if self._codes is None:
            claimed = {pk for claims in self.claims.values() for pk in claims}
            self._codes = list(Project.objects.filter(pk__in=claimed).order_by('code').values_list('pk', 'code'))
        return self._codes

    def shared(self, item_id, qty, confirm_shared, action):
        return shared_from(self.claims[item_id], self.on_hand[item_id], qty, confirm_shared, action, self.codes)

    def check_shared_lines(self, ordered):
        """按实际出库顺序分配可自由领用量，返回库位标识供界面匹配原始行号。"""
        free = {
            item: max(ZERO, self.on_hand[item] - sum(claims.values(), ZERO))
            for item, claims in self.claims.items()
            if claims
        }
        conflicts = []
        for source, qty, _ in ordered:
            item = source.item_id
            if item not in free:
                continue
            # 实际库存不足的部分不能算作占用其他项目到货。
            stock = self.stocks.get(source.pk)
            available = min(qty, stock.quantity) if stock else ZERO
            covered = min(available, free[item])
            free[item] -= covered
            if covered < available:
                projects = claim_details(self.claims[item], self.codes())
                conflicts.append(
                    {
                        'stock': source.pk,
                        'requested': str(qty),
                        'overlap': str(available - covered),
                        'projects': projects,
                    }
                )
        if conflicts:
            raise Conflict(
                {
                    'detail': f'本次有 {len(conflicts)} 行会占用其他项目已到货、尚未领用的物料，整单尚未出库。请核对标红明细。',
                    'shared_conflicts': conflicts,
                }
            )

    def took(self, item_id, qty, service):
        self.on_hand[item_id] -= qty
        if not service:
            self.remaining[item_id] -= qty


def bom_remaining_by_item(project, item_ids):
    """{物料: bom_remaining(project, 物料)}。"""
    required = dict.fromkeys(item_ids, ZERO)
    for row in (
        BOMLine.objects.filter(project=project, item_id__in=list(required))
        .values('item_id')
        .annotate(total=Sum('quantity'))
    ):
        required[row['item_id']] = row['total'] or ZERO
    used = issued_by_item(project, required)
    return {item_id: total - used[item_id] for item_id, total in required.items()}


def issue_task(project, data, item_ids=()):
    """领料关联的任务：须为本项目未完成任务；已验收或已结项项目只能凭售后任务领料（售后领料不占 BOM 剩余）。

    带遗留发货时缺的料例外：验收后仍可照常领，不必为补发另开售后任务。"""
    task = lookup(Task, data['task'], 'task', project=project, status='open') if data.get('task') is not None else None
    if project.status == 'warranty' and task is None and item_ids and waiting_items(project, item_ids):
        return None
    if project.status in {'warranty', 'closed'} and (task is None or task.kind != 'service'):
        label = '已结项' if project.status == 'closed' else '已验收'
        raise ValidationError({'task': f'{label}项目领料必须关联未完成的售后任务。'})
    return task


def open_slip(user, project, task, reason, recipient='', replaces=None):
    """开一张领料单（项目→单据→物料的加锁顺序：在锁物料、扣库存之前取号）；事务回滚时单据和号码一起撤销。"""
    return save(
        IssueSlip(
            code=CodeRule.generate_code('issue_slip'),
            project=project,
            task=task,
            reason=reason,
            recipient=recipient,
            replaces=replaces,
        ),
        user,
    )


def recipient_of(data):
    """领料人：实际来领料的人，选填，最多 80 字。"""
    value = text(data, 'recipient', default='')
    if len(value) > 80:
        raise ValidationError({'recipient': '领料人最多80字。'})
    return value


def take_issue(
    user,
    project,
    source,
    qty,
    *,
    slip,
    remark,
    confirm_shared,
    allow_over_bom=False,
    over_bom_reason='',
    batch=None,
    date=None,
    direct=False,
):
    """在已加锁的项目内按领料单出库一条：校验 BOM 剩余（售后任务或已说明原因的超 BOM 领料除外）、库存与共享到货，写库存流水和审计。

    batch 为多行领料共用的 IssueBatch；缺省（单行领料）时逐项查库。
    direct 为供应商直发：货刚收进来就发走，不占用库房里的货，不做共享到货判断。代采购项目没有 BOM，不设领用上限。
    """
    task = slip.task
    service = task is not None and task.kind == 'service'
    name = source.item.name
    remaining = (
        ZERO
        if service
        else (bom_remaining(project, source.item_id) if batch is None else batch.remaining[source.item_id])
    )
    over_bom_excess = ZERO
    if not service and not project.is_trade and qty > remaining:
        if not allow_over_bom:
            raise Conflict(
                f'{name}：领料超过 BOM 剩余需求，请先修订 BOM；如确属装配损耗补领、调试消耗或随设备备件，请勾选「允许超 BOM 领料」并填写原因。'
            )
        if not over_bom_reason:
            raise ValidationError(
                {'over_bom_reason': '允许超 BOM 领料时请填写超 BOM 领料原因（如装配损坏补领、调试消耗或备件）。'}
            )
        over_bom_excess = qty - max(ZERO, remaining)
    if batch is None:
        stock = lock_stocks([source.item_id], source.location, user)[source.item_id]
    else:
        stock = batch.stock(source, user)
    if qty > stock.quantity:
        raise Conflict(f'{name}（{stock.location}）：可用库存不足，当前可用 {stock.quantity}，请刷新后重试。')
    value = take_value(stock, qty)
    action = f'领料（{name}）'
    if direct:
        shared = []
    elif batch is None:
        shared = shared_arrival(project, source.item_id, qty, confirm_shared, action)
    else:
        shared = batch.shared(source.item_id, qty, confirm_shared, action)
    if direct:
        pass
    elif batch is None:
        reserved_release(user, source.item_id, shared, project=project, quantity=qty)
    else:
        batch.reserved_release(user, source.item_id, shared, project, qty)
    stock.quantity -= qty
    stock.value -= value
    save(stock, user)
    move_remark = remark
    if over_bom_excess > ZERO:
        tag = f'超BOM领料：{over_bom_reason}'
        move_remark = f'{remark}；{tag}' if remark else tag
    move = save(
        StockMove(
            stock=stock,
            project=project,
            task=task,
            slip=slip,
            kind='issue',
            quantity=-qty,
            value=-value,
            reason=slip.reason,
            remark=move_remark[:500],
            received_date=date,
        ),
        user,
    )
    audit(
        user,
        'stock.issue',
        move,
        shared_from=shared,
        slip=slip.code,
        recipient=slip.recipient,
        **({'date': str(date)} if date else {}),
        **(
            {}
            if over_bom_excess <= ZERO
            else {
                'over_bom': True,
                'over_bom_excess': str(over_bom_excess),
                'over_bom_reason': over_bom_reason,
            }
        ),
    )
    if batch is not None:
        batch.took(source.item_id, qty, service)
    if not service:
        material_issued(user, project, source.item_id)
    return move


def slip_result(slip, moves):
    return {'slip': slip.pk, 'slip_code': slip.code, 'moves': [move.pk for move in moves], 'count': len(moves)}


def confirmation(data):
    confirm_shared = data.get('confirm_shared', False)
    if not isinstance(confirm_shared, bool):
        raise ValidationError({'confirm_shared': '必须为布尔值。'})
    return confirm_shared


def over_bom_options(data):
    allow_over_bom = data.get('allow_over_bom', False)
    if not isinstance(allow_over_bom, bool):
        raise ValidationError({'allow_over_bom': '必须为布尔值。'})
    over_bom_reason = text(data, 'over_bom_reason', default='', maximum=300)
    if not allow_over_bom and over_bom_reason:
        raise ValidationError({'over_bom_reason': '请先勾选允许超 BOM 领料再填写原因。'})
    return allow_over_bom, over_bom_reason


def issue(actor, key, data):
    def execute(user, project):
        fields(
            data,
            {
                'project',
                'stock',
                'task',
                'quantity',
                'reason',
                'confirm_shared',
                'allow_over_bom',
                'over_bom_reason',
                'remark',
                'recipient',
                'date',
            },
        )
        confirm_shared = confirmation(data)
        allow_over_bom, over_bom_reason = over_bom_options(data)
        if data.get('task') is None and project.status == 'closed':
            raise Conflict('项目已结项，请先重新打开；过保收费售后领料请关联未完成的售后任务。')
        state(project, {'active', 'delivering', 'warranty', 'closed'})
        source = lookup(Stock, data.get('stock'), 'stock')
        task = issue_task(project, data, [source.item_id])
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        # 正常领料的说明选填，缺省记为动作名；退料、采购退货等纠错动作仍须写明原因。
        reason = text(data, 'reason', default='') or ('售后领料' if task and task.kind == 'service' else '项目领料')
        remark = text(data, 'remark', default='')
        recipient = recipient_of(data)
        issued_on = move_date(data)
        # 单行领料也开一张单行领料单，领料记录不再零散。
        slip = open_slip(user, project, task, reason, recipient)
        move = take_issue(
            user,
            project,
            source,
            qty,
            slip=slip,
            remark=remark,
            confirm_shared=confirm_shared,
            allow_over_bom=allow_over_bom,
            over_bom_reason=over_bom_reason,
            date=issued_on,
        )
        return {'id': move.pk, **slip_result(slip, [move])}

    return project_action(actor, key, 'stock.issue', data.get('project'), data, WAREHOUSE, execute)


def bom_issue_lines(project):
    """按 BOM 批量领料的候选：本项目还有未领 BOM 需求、且有库存的物料，按库位逐行列出并预填本次领用量。

    BOM 领料按物料合计校验（多单元同物料不拆分），同一物料多个库位时按库位顺序依次填满还可领数量。
    """
    totals = {}
    units = {}
    for line in BOMLine.objects.filter(project=project).order_by('item_id', 'pk'):
        totals[line.item_id] = totals.get(line.item_id, ZERO) + line.quantity
        if line.assembly_unit and line.assembly_unit not in units.setdefault(line.item_id, []):
            units[line.item_id].append(line.assembly_unit)
    used = {
        row['stock__item_id']: -row['total']
        for row in StockMove.objects.filter(
            project=project, stock__item_id__in=list(totals), kind__in=['issue', 'return']
        )
        .exclude(task__kind='service')
        .values('stock__item_id')
        .annotate(total=Sum('quantity'))
    }
    remaining = {pk: total - used.get(pk, ZERO) for pk, total in totals.items()}
    stocks = (
        Stock.objects.filter(item_id__in=[pk for pk, value in remaining.items() if value > ZERO], quantity__gt=0)
        .select_related('item')
        .order_by('item__code', 'item_id', 'location', 'pk')
    )
    result, left, missing = [], dict(remaining), {pk for pk, value in remaining.items() if value > ZERO}
    for stock in stocks:
        missing.discard(stock.item_id)
        take = min(stock.quantity, max(ZERO, left[stock.item_id]))
        left[stock.item_id] -= take
        item = stock.item
        result.append(
            {
                'stock': stock.pk,
                'item': item.pk,
                'item_code': item.code,
                'item_name': item.name,
                'specification': item.specification,
                'drawing_number': item.drawing_number,
                'drawing_revision': item.drawing_revision,
                'brand': item.brand,
                'product_category': item.product_category,
                'part_type': item.part_type,
                'unit': item.unit,
                'location': stock.location,
                'assembly_units': '、'.join(units.get(item.pk, [])),
                'required_quantity': str(totals[item.pk]),
                'issued_quantity': str(used.get(item.pk, ZERO)),
                'bom_remaining': str(remaining[item.pk]),
                'available': str(stock.quantity),
                'quantity': str(take),
            }
        )
    return {
        'project': project.pk,
        'project_code': project.code,
        'project_name': project.name,
        'lines': result,
        'pending_items': len([pk for pk, value in remaining.items() if value > ZERO]),
        'missing_items': len(missing),
    }


def issue_batch(actor, key, data):
    """一次领多行、开一张领料单（按 BOM 领料、库存页勾选批量领料共用）：同一事务内逐行沿用单行领料的全部校验，
    任一行不通过整单不出库、不留单号。可选 task 与单行领料规则相同：已验收项目须关联本项目未完成的售后任务，
    售后领料不占 BOM 剩余。"""

    def execute(user, project):
        fields(
            data,
            {
                'project',
                'lines',
                'task',
                'reason',
                'confirm_shared',
                'allow_over_bom',
                'over_bom_reason',
                'recipient',
                'replaces',
                'date',
            },
        )
        confirm_shared = confirmation(data)
        allow_over_bom, over_bom_reason = over_bom_options(data)
        chosen = Stock.objects.filter(
            pk__in=[row['stock'] for row in rows(data) if str(row.get('stock', '')).isdecimal()]
        )
        items = list(chosen.values_list('item_id', flat=True)) if project.status == 'warranty' else []
        if data.get('task') is None and project.status == 'warranty' and not (items and waiting_items(project, items)):
            # 按 BOM 领料没有任务栏，保持原来的 409；提示改用库存页勾选领料并选售后任务。
            raise Conflict(
                '已验收项目领料必须关联未完成的售后任务：请在「现有库存」勾选物料批量领料，并选择该项目的售后任务。'
            )
        if data.get('task') is None and project.status == 'closed':
            raise Conflict('项目已结项，请先重新打开；过保收费售后领料请关联未完成的售后任务。')
        state(project, {'active', 'delivering', 'warranty', 'closed'})
        task = issue_task(project, data, items)
        reason = text(data, 'reason', default='') or ('售后领料' if task and task.kind == 'service' else '项目领料')
        recipient = recipient_of(data)
        issued_on = move_date(data)
        prepared, seen = [], set()
        # 所选库存行连同物料一次读出；不存在的行仍在原来的位置按单条查询返回 404。
        candidates = set()
        for row in rows(data):
            try:
                candidates.add(identity(row.get('stock'), 'stock'))
            except ValidationError:
                continue
        sources = Stock.objects.select_related('item').in_bulk(candidates)
        for index, row in enumerate(rows(data)):
            try:
                fields(row, {'stock', 'quantity', 'remark'})
                stock_id = identity(row.get('stock'), 'stock')
                qty = number(row.get('quantity'), 'quantity', 3, positive=True)
                remark = text(row, 'remark', default='')
            except ValidationError as exc:
                raise ValidationError({'lines': {index: exc.detail}}) from exc
            if stock_id in seen:
                raise ValidationError({'lines': {index: {'stock': '同一库存行不能重复领料。'}}})
            seen.add(stock_id)
            prepared.append((sources.get(stock_id) or lookup(Stock, stock_id, 'stock'), qty, remark))
        # 项目→单据→物料：先取领料单号，再按物料顺序统一加锁、逐库位扣减，与单行领料、收货的加锁顺序一致。
        # replaces：原单反审或红冲后改正重领，新单指回原单（可换项目、物料和数量）。
        replaces = None
        if data.get('replaces') is not None:
            from .document_reversal import replaced_slip

            replaces = replaced_slip(user, data['replaces'])
        slip = open_slip(user, project, task, reason, recipient, replaces)
        lock_items({source.item_id for source, _, _ in prepared})
        ordered = sorted(prepared, key=lambda row: (row[0].item_id, row[0].location, row[0].pk))
        # 领料单号的全局锁要持有到事务结束：锁内的读取按物料一次完成，不再逐行查库。
        batch = IssueBatch(
            project, [source for source, _, _ in ordered], service=task is not None and task.kind == 'service'
        )
        if not confirm_shared:
            batch.check_shared_lines(ordered)
        moves = [
            take_issue(
                user,
                project,
                source,
                qty,
                slip=slip,
                remark=remark,
                confirm_shared=confirm_shared,
                allow_over_bom=allow_over_bom,
                over_bom_reason=over_bom_reason,
                batch=batch,
                date=issued_on,
            )
            for source, qty, remark in ordered
        ]
        return slip_result(slip, moves)

    return project_action(actor, key, 'stock.issue_batch', data.get('project'), data, WAREHOUSE, execute)


def return_material(actor, key, source_id, data):
    source = lookup(StockMove, source_id, kind='issue')

    def execute(user, project):
        fields(data, {'quantity', 'reason', 'date'})
        original = get_object_or_404(StockMove.objects, pk=source.pk, project=project, kind='issue')
        allowed_states = {'active', 'delivering', 'warranty'} | (
            {'closed'} if original.task_id and original.task.kind == 'service' else set()
        )
        state(project, allowed_states)
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        returned_on = move_date(data, original)
        returned = original.returns.filter(kind='return').aggregate(total=Sum('quantity'))['total'] or ZERO
        if qty + returned > -original.quantity:
            raise Conflict('退料数量超过原领料可退余量。')
        if original.task_id is None or original.task.kind != 'service':
            from .execution import delivered_materials

            if project.deliveries.exists():
                required_total = (
                    BOMLine.objects.filter(project=project, item_id=original.stock.item_id).aggregate(
                        total=Sum('quantity')
                    )['total']
                    or ZERO
                )
                if required_total or project.is_trade:
                    required = delivered_materials(project).get(original.stock.item_id, ZERO)
                    if issued(project, original.stock.item_id) - qty < required:
                        raise Conflict('已交付设备对应的领料不能退回，请只退回未使用余料。')
        stock = lock_stocks([original.stock.item_id], original.stock.location, user)[original.stock.item_id]
        value = rounded((-original.value) * (returned + qty) / (-original.quantity)) - rounded(
            (-original.value) * returned / (-original.quantity)
        )
        stock.quantity += qty
        stock.value += value
        save(stock, user)
        move = save(
            StockMove(
                stock=stock,
                project=project,
                task=original.task,
                source=original,
                kind='return',
                quantity=qty,
                value=value,
                reason=text(data, 'reason'),
                received_date=returned_on,
            ),
            user,
        )
        return audit(user, 'stock.return_material', move)

    return project_action(
        actor, key, 'stock.return_material', source.project_id, {'source': source.pk, 'data': data}, WAREHOUSE, execute
    )


def return_batch(actor, key, data):
    """一次事务批量退回同一项目的多条领料余料，可选退回目标库位（默认退回原库位）。"""

    def execute(user, project):
        fields(data, {'project', 'reason', 'lines', 'date'})
        state(project, {'active', 'delivering', 'warranty'})
        reason = text(data, 'reason')
        prepared, seen = [], set()
        raw_lines = rows(data)
        candidates = set()
        for row in raw_lines:
            try:
                candidates.add(identity(row.get('move'), 'move'))
            except ValidationError:
                continue
        originals_map = StockMove.objects.select_related('stock__item', 'task').in_bulk(candidates)
        for index, row in enumerate(raw_lines):
            try:
                fields(row, {'move', 'quantity', 'location'})
                move_id = identity(row.get('move'), 'move')
                qty = number(row.get('quantity'), 'quantity', 3, positive=True)
                target_loc = (
                    location_value({'location': row['location']}, allow_new=True)
                    if row.get('location') not in (None, '')
                    else None
                )
            except ValidationError as exc:
                raise ValidationError({'lines': {index: exc.detail}}) from exc
            if move_id in seen:
                raise ValidationError({'lines': {index: {'move': '同一领料流水不能重复退料。'}}})
            seen.add(move_id)
            original = originals_map.get(move_id)
            if original is None or original.project_id != project.pk or original.kind != 'issue':
                raise ValidationError({'lines': {index: {'move': '请选择本项目的有效领料流水。'}}})
            returned_on = move_date(data, original)
            prepared.append((original, qty, target_loc or original.stock.location))

        # 逐条核对原领料可退余量，并按物料累计校验已交付设备必留领料。
        non_service_by_item = {}
        returned_map = {}
        for original, qty, _ in prepared:
            returned = original.returns.filter(kind='return').aggregate(total=Sum('quantity'))['total'] or ZERO
            if qty + returned > -original.quantity:
                raise Conflict(f'{original.stock.item.name}：退料数量超过原领料可退余量。')
            returned_map[original.pk] = returned
            if original.task_id is None or original.task.kind != 'service':
                non_service_by_item[original.stock.item_id] = (
                    non_service_by_item.get(original.stock.item_id, ZERO) + qty
                )

        if non_service_by_item:
            from .execution import delivered_materials

            if project.deliveries.exists():
                required_map = delivered_materials(project)
                bom_items = set(
                    BOMLine.objects.filter(project=project, item_id__in=list(non_service_by_item))
                    .values_list('item_id', flat=True)
                    .distinct()
                )
                if project.is_trade:
                    bom_items = set(non_service_by_item)
                used_map = issued_by_item(project, list(bom_items))
                for item_id in bom_items:
                    required = required_map.get(item_id, ZERO)
                    if used_map.get(item_id, ZERO) - non_service_by_item[item_id] < required:
                        raise Conflict('已交付设备对应的领料不能退回，请只退回未使用余料。')

        # 按固定锁序锁定全部涉及物料，再按 (item_id, location) 排序逐行加锁写库存。
        ordered = sorted(prepared, key=lambda pair: (pair[0].stock.item_id, pair[2], pair[0].pk))
        lock_items({orig.stock.item_id for orig, _, _ in ordered})
        created_moves = []
        for original, qty, loc in ordered:
            returned = returned_map[original.pk]
            stock = lock_stocks([original.stock.item_id], loc, user)[original.stock.item_id]
            value = rounded((-original.value) * (returned + qty) / (-original.quantity)) - rounded(
                (-original.value) * returned / (-original.quantity)
            )
            stock.quantity += qty
            stock.value += value
            save(stock, user)
            move = save(
                StockMove(
                    stock=stock,
                    project=project,
                    task=original.task,
                    source=original,
                    kind='return',
                    quantity=qty,
                    value=value,
                    reason=reason,
                    received_date=returned_on,
                ),
                user,
            )
            created_moves.append(move)
        audit(
            user,
            'stock.return_batch',
            project,
            count=len(created_moves),
            moves=[m.pk for m in created_moves],
            reason=reason,
        )
        return {'project': project.pk, 'count': len(created_moves), 'moves': [m.pk for m in created_moves]}

    return project_action(actor, key, 'stock.return_batch', data.get('project'), data, WAREHOUSE, execute)


def stale_stocks(user, params):
    """呆滞料复用池：向工程、生产、采购、仓管与财务开放只读查询（成本金额仅对库存金额可读岗位可见）。"""
    require_role(user, PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS)
    raw_days = str(params.get('days') or '90').strip()
    try:
        days = int(raw_days)
    except (TypeError, ValueError):
        raise ValidationError({'days': '呆滞天数须为正整数。'})
    if not 1 <= days <= 3650:
        raise ValidationError({'days': '呆滞天数须在 1 到 3650 天之间。'})
    part_type = str(params.get('part_type') or '').strip()
    if part_type and part_type not in dict(Item.PartType.choices):
        raise ValidationError({'part_type': '请选择标准件或非标件。'})
    search = str(params.get('search') or '').strip()
    unused_only = str(params.get('unused_only') or '').lower() in {'true', '1', 'yes'}

    now = timezone.now()
    cutoff = now - timedelta(days=days)
    qs = Stock.objects.filter(quantity__gt=0).select_related('item').annotate(last_move_at=Max('moves__created_at'))
    if part_type:
        qs = qs.filter(item__part_type=part_type)
    if search:
        qs = qs.filter(
            Q(item__code__icontains=search)
            | Q(item__name__icontains=search)
            | Q(item__specification__icontains=search)
            | Q(item__drawing_number__icontains=search)
            | Q(item__brand__icontains=search)
            | Q(location__icontains=search)
        )

    candidates = []
    for stock in qs.order_by('last_move_at', 'updated_at', 'pk'):
        last_at = stock.last_move_at or stock.updated_at
        if last_at and last_at <= cutoff:
            candidates.append((stock, last_at))

    item_ids = {stock.item_id for stock, _ in candidates}
    active_bom_counts = (
        dict(
            BOMLine.objects.filter(item_id__in=item_ids, project__status__in=['active', 'delivering'])
            .values('item_id')
            .annotate(cnt=Count('project_id', distinct=True))
            .values_list('item_id', 'cnt')
        )
        if item_ids
        else {}
    )
    show_value, viewer = can_read_stock_value(user), buy_kinds.Viewer(user)
    rows_out = []
    total_qty = ZERO
    total_value = ZERO
    for stock, last_at in candidates:
        active_projects = active_bom_counts.get(stock.item_id, 0)
        if unused_only and active_projects > 0:
            continue
        idle_days = max(0, (now - last_at).days)
        total_qty += stock.quantity
        item = stock.item
        priced = show_value and viewer.sees_item(item)
        total_value += stock.value if priced else ZERO
        entry = {
            'id': stock.pk,
            'item': item.pk,
            'item_code': item.code,
            'item_name': item.name,
            'specification': item.specification,
            'drawing_number': item.drawing_number,
            'drawing_revision': item.drawing_revision,
            'brand': item.brand,
            'part_type': item.part_type,
            'unit': item.unit,
            'location': stock.location,
            'quantity': str(stock.quantity),
            'idle_days': idle_days,
            'last_move_date': timezone.localdate(last_at).isoformat(),
            'active_bom_projects': active_projects,
        }
        if priced:
            unit_cost = average_price(stock.value / stock.quantity) if stock.quantity > ZERO else Decimal('0.00')
            entry['value'] = f'{stock.value:.2f}'
            entry['unit_cost'] = price_text(unit_cost)
        rows_out.append(entry)

    rows_out.sort(key=lambda r: (-r['idle_days'], r['item_code'], r['location']))
    try:
        page = max(1, int(params.get('page', 1)))
        page_size = max(1, min(200, int(params.get('page_size', 50))))
    except (TypeError, ValueError):
        raise ValidationError('页码与每页条数须为正整数。')
    start = (page - 1) * page_size
    payload = {
        'days': days,
        'count': len(rows_out),
        'page': page,
        'page_size': page_size,
        'total_quantity': str(total_qty),
        'results': rows_out[start : start + page_size],
    }
    if show_value:
        payload['total_value'] = f'{rounded(total_value):.2f}'
    return payload


def low_stocks(user, params=None, *, kind=None):
    """安全库存低库存预警池：筛选已设安全库存下限且（全仓在库 + 公共备库在途）低于安全库存的在用物料。"""
    from django.db.models import F

    params = params or {}
    require_role(user, PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS)
    include_ok = str(params.get('all') or '').lower() in {'true', '1', 'yes'}
    search = str(params.get('search') or '').strip()
    part_type = str(params.get('part_type') or '').strip()
    qs = Item.objects.filter(is_active=True, safety_stock__gt=0).order_by('code')
    if part_type:
        qs = qs.filter(part_type=part_type)
    if search:
        qs = qs.filter(
            Q(code__icontains=search)
            | Q(name__icontains=search)
            | Q(specification__icontains=search)
            | Q(brand__icontains=search)
        )
    # 只管一类的采购员只看自己要补的。
    kind = kind or buy_kinds.limited(user)
    items = [item for item in qs if not kind or buy_kinds.item_kind(item) == kind]
    item_ids = [item.pk for item in items]
    on_hand_map = (
        dict(
            Stock.objects.filter(item_id__in=item_ids)
            .values('item_id')
            .annotate(total=Sum('quantity'))
            .values_list('item_id', 'total')
        )
        if item_ids
        else {}
    )
    incoming_map = (
        dict(
            PurchaseLine.objects.filter(
                item_id__in=item_ids,
                purchase__is_deleted=False,
                purchase__project__is_stock_pool=True,
                purchase__status__in=['draft', 'submitted', 'approved', 'partial'],
            )
            .values('item_id')
            .annotate(
                total=Sum(F('quantity') + F('replace_quantity') - F('received_quantity') - F('cancelled_quantity'))
            )
            .values_list('item_id', 'total')
        )
        if item_ids
        else {}
    )
    rows_out = []
    for item in items:
        on_hand = on_hand_map.get(item.pk) or ZERO
        incoming = max(ZERO, incoming_map.get(item.pk) or ZERO)
        deficit = max(ZERO, item.safety_stock - on_hand - incoming)
        if not include_ok and deficit <= ZERO:
            continue
        rows_out.append(
            {
                'item': item.pk,
                'item_code': item.code,
                'item_name': item.name,
                'specification': item.specification,
                'brand': item.brand,
                'part_type': item.part_type,
                'unit': item.unit,
                'safety_stock': str(item.safety_stock),
                'on_hand': str(on_hand),
                'incoming': str(incoming),
                'deficit': str(deficit),
            }
        )
    rows_out.sort(key=lambda r: (-Decimal(r['deficit']), r['item_code']))
    return {'count': len(rows_out), 'results': rows_out}


def return_purchase(actor, key, source_id, data):
    source = lookup(StockMove, source_id, kind='receipt')

    def execute(user, project):
        from .supply import receiving_status

        fields(data, {'quantity', 'reason', 'confirm_shared', 'replace_expected', 'date'})
        confirm_shared = confirmation(data)
        replace_expected = data.get('replace_expected', False)
        if not isinstance(replace_expected, bool):
            raise ValidationError({'replace_expected': '必须为布尔值。'})
        state(project, {'active', 'delivering', 'warranty'})
        original = get_object_or_404(StockMove.objects, pk=source.pk, project=project, kind='receipt')
        purchase = PurchaseOrder.objects.select_for_update().get(pk=original.purchase_line.purchase_id, project=project)
        buy_kinds.require_purchase(user, purchase)
        if original.returns.filter(kind='receipt_reversal').exists():
            raise Conflict('这次收货已在采购反审时冲回，不能再退货；请按采购单重新收货后的批次办理。')
        line = PurchaseLine.objects.select_for_update().get(pk=original.purchase_line_id, purchase=purchase)
        entry = Entry.objects.select_for_update().get(purchase=purchase)
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        returned_on = move_date(data, original)
        returned = -(original.returns.filter(kind='purchase_return').aggregate(total=Sum('quantity'))['total'] or ZERO)
        if qty + returned > original.quantity:
            raise Conflict('采购退货数量超过原收货可退余量。')
        stock = lock_stocks([original.stock.item_id], original.stock.location, user)[original.stock.item_id]
        value = take_value(stock, qty)
        shared = shared_arrival(project, original.stock.item_id, qty, confirm_shared, '采购退货')
        reserved_release(user, original.stock.item_id, shared, project=project, quantity=qty)
        credit = rounded(original.value * (returned + qty) / original.quantity) - rounded(
            original.value * returned / original.quantity
        )
        stock.quantity -= qty
        stock.value -= value
        save(stock, user)
        line.returned_quantity += qty
        if replace_expected:
            line.replace_quantity += qty
        save(line, user)
        entry.credit_amount += credit
        save(entry, user)
        if replace_expected:
            purchase.status = receiving_status(purchase.lines.all())
            save(purchase, user)
        move = save(
            StockMove(
                stock=stock,
                project=project,
                purchase_line=line,
                source=original,
                kind='purchase_return',
                quantity=-qty,
                value=-value,
                supplier_credit=credit,
                reason=text(data, 'reason'),
                remark='退货待供应商补发' if replace_expected else '',
                received_date=returned_on,
            ),
            user,
        )
        return audit(user, 'stock.return_purchase', move, shared_from=shared, replace_expected=replace_expected)

    return project_action(
        actor, key, 'stock.return_purchase', source.project_id, {'source': source.pk, 'data': data}, WAREHOUSE, execute
    )


def undo_return_purchase(actor, key, move_id, data):
    """采购退货登记错了：按原退货的数量、金额和供应商冲减原样加回，不改原流水。"""
    source = lookup(StockMove, move_id, kind='purchase_return')

    def execute(user, project):
        from .supply import receiving_status

        fields(data, {'reason'})
        reason = text(data, 'reason', maximum=400)
        state(project, {'active', 'delivering', 'warranty'})
        move = get_object_or_404(StockMove.objects.select_related('source', 'stock'), pk=source.pk, project=project)
        purchase = PurchaseOrder.objects.select_for_update().get(pk=move.purchase_line.purchase_id, project=project)
        buy_kinds.require_purchase(user, purchase)
        if move.undoes_id or StockMove.objects.filter(undoes=move).exists():
            raise Conflict('这次退货已经撤销过了。')
        if move.source.returns.filter(kind='receipt_reversal').exists():
            raise Conflict('这批货的收货已经冲回，不能再撤销退货。')
        if PurchaseWarranty.objects.filter(returned=move).exists():
            raise Conflict('这次退货是按采购质保办理的，请在采购质保里处理。')
        line = PurchaseLine.objects.select_for_update().get(pk=move.purchase_line_id, purchase=purchase)
        entry = Entry.objects.select_for_update().get(purchase=purchase)
        statement = (
            entry.reconciliations.filter(kind='settlement', created_at__gt=move.created_at)
            .exclude(status='void')
            .first()
        )
        if statement:
            raise Conflict(f'退货以后已有对账单 {statement.code}，请财务先作废对账单，再撤销退货。')
        qty = -move.quantity
        replaced = bool(move.remark)
        if replaced:
            waiting = line.quantity + line.replace_quantity - line.received_quantity - line.cancelled_quantity
            if waiting - line.pending_quantity < qty or line.replace_quantity < qty:
                raise Conflict('供应商补发的货已经收了，请先冲回那次收货，再撤销退货。')
        stock = lock_stocks([move.stock.item_id], move.stock.location, user)[move.stock.item_id]
        stock.quantity += qty
        stock.value -= move.value
        save(stock, user)
        line.returned_quantity -= qty
        if replaced:
            line.replace_quantity -= qty
        save(line, user)
        entry.credit_amount -= move.supplier_credit
        save(entry, user)
        if replaced:
            purchase.status = receiving_status(purchase.lines.all())
            save(purchase, user)
        undone = save(
            StockMove(
                stock=stock,
                project=project,
                purchase_line=line,
                source=move.source,
                undoes=move,
                kind='purchase_return',
                quantity=qty,
                value=-move.value,
                supplier_credit=-move.supplier_credit,
                reason=f'撤销采购退货：{reason}',
            ),
            user,
        )
        return audit(user, 'stock.undo_return_purchase', undone, original=move.pk, reason=reason)

    return project_action(
        actor,
        key,
        'stock.undo_return_purchase',
        source.project_id,
        {'source': source.pk, 'data': data},
        WAREHOUSE,
        execute,
    )
