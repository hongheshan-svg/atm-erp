from django.db.models import Sum
from django.db.models.functions import Collate
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import ADMIN, WAREHOUSE, require_role

from ..models import BOMLine, Entry, IssueSlip, Project, PurchaseLine, PurchaseOrder, Stock, StockMove, Task
from .bom import claimed_by_others, claimed_by_others_by_item, issued, issued_by_item
from .common import (
    ZERO,
    audit,
    fields,
    identity,
    location_value,
    lock_items,
    lock_stocks,
    lookup,
    number,
    project_action,
    rounded,
    rows,
    save,
    state,
    text,
)


def take_value(stock, qty):
    if qty > stock.quantity:
        raise Conflict('可用库存不足，请刷新后重试。')
    return stock.value if qty == stock.quantity else rounded(stock.value * qty / stock.quantity)


def opening(actor, key, data):
    def execute(user):
        fields(data, {'item', 'location', 'quantity', 'unit_cost', 'reason'})
        from ..models import Item

        item = lookup(Item, data.get('item'), 'item', is_active=True)
        # 期初由管理员在上线时建立库位，不要求逐个确认新库位。
        location = location_value(data, allow_new=True)
        stock = lock_stocks([item.pk], location, user)[item.pk]
        if stock.quantity or stock.value or stock.moves.exists():
            raise Conflict('此物料库位已有库存历史，请使用盘点。')
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        unit_cost = number(data.get('unit_cost'), 'unit_cost')
        value = number(rounded(qty * unit_cost), 'value')
        reason = text(data, 'reason', default='') or '期初库存'
        stock.quantity, stock.value = qty, value
        save(stock, user)
        move = save(StockMove(stock=stock, kind='opening', quantity=qty, value=value, reason=reason), user)
        return audit(user, 'stock.opening', move)

    return perform(
        actor=actor,
        key=key,
        operation='stock.opening',
        payload=data,
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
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
            value = rounded(qty * number(data.get('unit_cost'), 'unit_cost'))
        else:
            if 'unit_cost' in data:
                raise ValidationError({'unit_cost': '只有零库存盘盈可由管理员指定成本。'})
            value = rounded(stock.value * qty / stock.quantity) if stock.quantity else ZERO
        delta_qty, delta_value = qty - stock.quantity, value - stock.value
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
        authorize=lambda user: require_role(user, WAREHOUSE),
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


def issue_task(project, data):
    """领料关联的任务：须为本项目未完成任务；已验收项目只能凭售后任务领料（售后领料不占 BOM 剩余）。"""
    task = lookup(Task, data['task'], 'task', project=project, status='open') if data.get('task') is not None else None
    if project.status == 'warranty' and (task is None or task.kind != 'service'):
        raise ValidationError({'task': '已验收项目领料必须关联未完成的售后任务。'})
    return task


def open_slip(user, project, task, reason, recipient=''):
    """开一张领料单（项目→单据→物料的加锁顺序：在锁物料、扣库存之前取号）；事务回滚时单据和号码一起撤销。"""
    return save(
        IssueSlip(
            code=CodeRule.generate_code('issue_slip'), project=project, task=task, reason=reason, recipient=recipient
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
):
    """在已加锁的项目内按领料单出库一条：校验 BOM 剩余（售后任务或已说明原因的超 BOM 领料除外）、库存与共享到货，写库存流水和审计。

    batch 为多行领料共用的 IssueBatch；缺省（单行领料）时逐项查库。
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
    if not service and qty > remaining:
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
    if batch is None:
        shared = shared_arrival(project, source.item_id, qty, confirm_shared, action)
    else:
        shared = batch.shared(source.item_id, qty, confirm_shared, action)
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
            },
        )
        confirm_shared = confirmation(data)
        allow_over_bom, over_bom_reason = over_bom_options(data)
        state(project, {'active', 'delivering', 'warranty'})
        source = lookup(Stock, data.get('stock'), 'stock')
        task = issue_task(project, data)
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        # 正常领料的说明选填，缺省记为动作名；退料、采购退货等纠错动作仍须写明原因。
        reason = text(data, 'reason', default='') or ('售后领料' if task and task.kind == 'service' else '项目领料')
        remark = text(data, 'remark', default='')
        recipient = recipient_of(data)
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
            },
        )
        confirm_shared = confirmation(data)
        allow_over_bom, over_bom_reason = over_bom_options(data)
        if data.get('task') is None and project.status == 'warranty':
            # 按 BOM 领料没有任务栏，保持原来的 409；提示改用库存页勾选领料并选售后任务。
            raise Conflict(
                '已验收项目领料必须关联未完成的售后任务：请在「现有库存」勾选物料批量领料，并选择该项目的售后任务。'
            )
        state(project, {'active', 'delivering', 'warranty'})
        task = issue_task(project, data)
        reason = text(data, 'reason', default='') or ('售后领料' if task and task.kind == 'service' else '项目领料')
        recipient = recipient_of(data)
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
        slip = open_slip(user, project, task, reason, recipient)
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
            )
            for source, qty, remark in ordered
        ]
        return slip_result(slip, moves)

    return project_action(actor, key, 'stock.issue_batch', data.get('project'), data, WAREHOUSE, execute)


def return_material(actor, key, source_id, data):
    source = lookup(StockMove, source_id, kind='issue')

    def execute(user, project):
        fields(data, {'quantity', 'reason'})
        state(project, {'active', 'delivering', 'warranty'})
        original = get_object_or_404(StockMove.objects, pk=source.pk, project=project, kind='issue')
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        returned = original.returns.filter(kind='return').aggregate(total=Sum('quantity'))['total'] or ZERO
        if qty + returned > -original.quantity:
            raise Conflict('退料数量超过原领料可退余量。')
        if original.task_id is None or original.task.kind != 'service':
            from .execution import delivered_materials, shipped_quantity

            if shipped_quantity(project):
                required_total = (
                    BOMLine.objects.filter(project=project, item_id=original.stock.item_id).aggregate(
                        total=Sum('quantity')
                    )['total']
                    or ZERO
                )
                if required_total:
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
            ),
            user,
        )
        return audit(user, 'stock.return_material', move)

    return project_action(
        actor, key, 'stock.return_material', source.project_id, {'source': source.pk, 'data': data}, WAREHOUSE, execute
    )


def return_purchase(actor, key, source_id, data):
    source = lookup(StockMove, source_id, kind='receipt')

    def execute(user, project):
        fields(data, {'quantity', 'reason', 'confirm_shared'})
        confirm_shared = confirmation(data)
        state(project, {'active', 'delivering', 'warranty'})
        original = get_object_or_404(StockMove.objects, pk=source.pk, project=project, kind='receipt')
        purchase = PurchaseOrder.objects.select_for_update().get(pk=original.purchase_line.purchase_id, project=project)
        if original.returns.filter(kind='receipt_reversal').exists():
            raise Conflict('这次收货已在采购反审时冲回，不能再退货；请按采购单重新收货后的批次办理。')
        line = PurchaseLine.objects.select_for_update().get(pk=original.purchase_line_id, purchase=purchase)
        entry = Entry.objects.select_for_update().get(purchase=purchase)
        qty = number(data.get('quantity'), 'quantity', 3, positive=True)
        returned = -(original.returns.filter(kind='purchase_return').aggregate(total=Sum('quantity'))['total'] or ZERO)
        if qty + returned > original.quantity:
            raise Conflict('采购退货数量超过原收货可退余量。')
        stock = lock_stocks([original.stock.item_id], original.stock.location, user)[original.stock.item_id]
        value = take_value(stock, qty)
        shared = shared_arrival(project, original.stock.item_id, qty, confirm_shared, '采购退货')
        credit = rounded(original.value * (returned + qty) / original.quantity) - rounded(
            original.value * returned / original.quantity
        )
        stock.quantity -= qty
        stock.value -= value
        save(stock, user)
        line.returned_quantity += qty
        save(line, user)
        entry.credit_amount += credit
        save(entry, user)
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
            ),
            user,
        )
        return audit(user, 'stock.return_purchase', move, shared_from=shared)

    return project_action(
        actor, key, 'stock.return_purchase', source.project_id, {'source': source.pk, 'data': data}, WAREHOUSE, execute
    )
