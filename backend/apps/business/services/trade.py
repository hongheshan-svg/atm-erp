"""代采购项目的发货签收：按实际货物发，可分批；从仓库发，或由供应商直接送到客户处。

- 从仓库发：只能发仓库已为本项目办理领料出库、还没发走的货。
- 供应商直发：登记客户签收时，同一事务内完成采购收货和出库，成本归本项目，应付照常起算。
  仓库没有经手核对，所以批准过该采购单的人登记时必须附客户签收单，不能一个人既批采购又凭空确认到货。
"""

from collections import defaultdict
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.db.models import F
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.models import CodeRule

from ..models import Delivery, Document, Item, PurchaseLine, PurchaseOrder, Stock, StockMove, Task
from .bom import issued_by_item
from .common import ZERO, audit, day, event_date, fields, identity, lookup, number, rows, save, state, text
from .rules import check

DIRECT_LOCATION = '供应商直发'
NEW_LOCATION = {'location': DIRECT_LOCATION, 'new_location': True}


def waiting_goods(project):
    """已领料出库、还没发给客户的货：{物料: 数量}。"""
    from .execution import delivered_materials

    items = StockMove.objects.filter(project=project, kind='issue').values_list('stock__item_id', flat=True)
    issued, sent = issued_by_item(project, sorted(set(items))), delivered_materials(project)
    left = {pk: quantity - sent.get(pk, ZERO) for pk, quantity in issued.items()}
    return {pk: quantity for pk, quantity in left.items() if quantity > ZERO}


def open_lines(project):
    """已批准、还没收齐的采购明细；隔离待检的先由仓库处理。"""
    return (
        PurchaseLine.objects.filter(purchase__project=project, purchase__status__in=['approved', 'partial'])
        .filter(purchase__is_deleted=False)
        .annotate(
            left=F('quantity')
            + F('replace_quantity')
            - F('received_quantity')
            - F('cancelled_quantity')
            - F('pending_quantity')
        )
        .filter(left__gt=0)
        .select_related('purchase__supplier', 'item')
        .order_by('purchase_id', 'pk')
    )


def goods(user, project):
    """发货表单的可选货物。"""
    from .procurement_rules import purchase_approvers

    waiting = waiting_goods(project)
    items = Item.all_objects.in_bulk(list(waiting))
    approved_by_me = {}
    direct = []
    for line in open_lines(project):
        order = line.purchase
        if order.pk not in approved_by_me:
            approved_by_me[order.pk] = user.pk in purchase_approvers(order)
        direct.append(
            {
                'line': line.pk,
                'purchase_code': order.code,
                'supplier_name': order.supplier.name,
                'item_name': f'{line.item.code} {line.item.name}',
                'quantity': str(line.left),
                'document_required': approved_by_me[order.pk],
            }
        )
    return {
        'warehouse': [
            {'item': pk, 'item_name': f'{items[pk].code} {items[pk].name}', 'quantity': str(quantity)}
            for pk, quantity in sorted(waiting.items())
        ],
        'direct': direct,
        # 前面几批已发走、没有货可发了，但还没登记过「全部发完」。
        'can_finish': can_finish(project),
    }


def can_finish(project):
    return project.deliveries.exists() and not waiting_goods(project) and not open_lines(project).exists()


def _finish(user, project, left):
    """最后一批发货时没有勾选「全部发完」，补登记：记到最近一批上，不另建发货单。"""
    from .execution import finish_acceptance, receivable_note
    from .milestones import sync_milestones

    if not can_finish(project):
        raise Conflict('还有没发的货或没到货的采购，请先发完，或取消未收余量。')
    delivery = project.deliveries.select_for_update().order_by('-pk').first()
    delivery.quantity += left
    save(delivery, user)
    result = audit(user, 'delivery.finish', delivery)
    finish_acceptance(user, project)
    sync_milestones(user, project)
    return receivable_note(user, project, result)


def ship_checks(project):
    from .execution import shipped_quantity

    done = shipped_quantity(project) >= project.equipment_quantity
    waiting, pending = len(waiting_goods(project)), open_lines(project).count()
    return [
        check(
            'quantity',
            not done,
            '合同货物',
            '合同货物已全部发完' if done else '还没有发完',
            target={'tab': 'deliveries'},
            message='合同货物已登记全部发完。',
        ),
        check(
            'goods',
            bool(waiting or pending) or can_finish(project),
            '可发货物',
            f'已出库待发 {waiting} 种，供应商未到货 {pending} 行'
            if waiting or pending
            else '货已发完，还没有登记“全部发完”'
            if can_finish(project)
            else '没有已出库的货，也没有已批准未到货的采购',
            target={'tab': 'purchases'},
            message='没有可以发的货：请先采购并由仓库领料出库，或在采购批准后登记供应商直发。',
        ),
    ]


def _warehouse(project, data):
    waiting = waiting_goods(project)
    if not data.get('lines'):
        if not waiting:
            raise Conflict('没有已出库待发的货物，请仓库先为本项目办理领料出库。')
        return waiting
    chosen = {}
    for index, row in enumerate(rows(data)):
        fields(row, {'item', 'quantity'})
        item = identity(row.get('item'), 'item')
        quantity = number(row.get('quantity'), 'quantity', 3, positive=True)
        if item in chosen:
            raise ValidationError({'lines': {index: {'item': '同一物料不能重复填写。'}}})
        if quantity > waiting.get(item, ZERO):
            raise Conflict('发货数量超过已出库待发数量，请仓库先办理领料出库，再刷新后重试。')
        chosen[item] = quantity
    return chosen


def _signed_document(project, data):
    if data.get('document') in (None, ''):
        return None
    document = lookup(Document, data['document'], 'document', project=project)
    if document.category != Document.Category.DELIVERY:
        raise ValidationError({'document': '请选择分类为「交付验收」的客户签收单。'})
    if Delivery.all_objects.filter(sign_document=document).exists():
        raise ValidationError({'document': '这份签收单已用于其他批次，请上传本次的签收单。'})
    return document


def _direct(user, project, data, date, signed_by, document):
    """采购收货与出库一起完成；返回 ({物料: 数量}, 来源单据)。"""
    from .common import lock_items
    from .inventory import open_slip, take_issue
    from .procurement_rules import purchase_approvers
    from .supply import receive_into

    if not data.get('purchase_lines'):
        raise ValidationError({'purchase_lines': '请选择供应商直接送到客户的采购明细和数量。'})
    wanted = {}
    for index, row in enumerate(rows(data, 'purchase_lines')):
        fields(row, {'line', 'quantity'})
        line = identity(row.get('line'), 'line')
        if line in wanted:
            raise ValidationError({'purchase_lines': {index: {'line': '同一采购明细不能重复填写。'}}})
        wanted[line] = number(row.get('quantity'), 'quantity', 3, positive=True)
    lines = PurchaseLine.objects.filter(pk__in=wanted, purchase__project=project).select_related('item')
    grouped, totals = defaultdict(list), defaultdict(Decimal)
    for line in lines:
        grouped[line.purchase_id].append({'line': line.pk, 'quantity': str(wanted[line.pk])})
        totals[line.item_id] += wanted[line.pk]
    if sum(len(group) for group in grouped.values()) != len(wanted):
        raise ValidationError({'purchase_lines': '包含不属于本项目的采购明细，请刷新后重新选择。'})
    orders = PurchaseOrder.objects.select_for_update().filter(pk__in=grouped).order_by('pk')
    orders = list(orders)
    mine = [order.code for order in orders if user.pk in purchase_approvers(order)]
    if mine and document is None:
        raise ValidationError(
            {
                'document': f'您批准过采购单 {"、".join(mine)}，直发又没有仓库核对到货，'
                '请先上传客户签收单，或由没有批准过该单的其他项目经理登记。'
            }
        )
    lock_items(totals)
    arrived = StockMove.objects.filter(kind='receipt', purchase_line__in=wanted)
    earlier = set(arrived.values_list('pk', flat=True))
    for order in orders:
        receive_into(
            user,
            order,
            {
                **NEW_LOCATION,
                'lines': grouped[order.pk],
                'received_date': date.isoformat(),
                'reason': f'供应商直发客户，签收人 {signed_by}',
                'backfill_reason': text(data, 'backfill_reason', default=''),
            },
        )
    slip = open_slip(user, project, None, '供应商直发客户', signed_by)
    stocks = {
        stock.item_id: stock
        for stock in Stock.objects.select_related('item').filter(item_id__in=totals, location=DIRECT_LOCATION)
    }
    for item, quantity in sorted(totals.items()):
        take_issue(
            user, project, stocks[item], quantity, slip=slip, remark='', confirm_shared=False, date=date, direct=True
        )
    receipts = sorted(set(arrived.values_list('pk', flat=True)) - earlier)
    return dict(totals), {'slip': slip.pk, 'receipts': receipts}


def ship(user, project, data):
    from .boss_approval import require_release
    from .delivery_ledger import serial_text
    from .execution import assignee, finish_acceptance, receivable_note, shipped_quantity
    from .finance import sync_triggers
    from .milestones import sync_milestones
    from .task_supervision import default_discipline, notify_task

    if {'quantity', 'installer', 'materials', 'open_items'} & data.keys():
        raise ValidationError('代采购项目按货物发货，不填台数、安装人和配套清单，请在项目页点「发货」登记。')
    fields(
        data,
        {
            'mode',
            'date',
            'final',
            'lines',
            'purchase_lines',
            'signed_by',
            'document',
            'backfill_reason',
            'acceptor',
            'acceptance_due_date',
            'code',
            'serial_numbers',
            'logistics_info',
            'note',
        },
    )
    state(project, {'active', 'delivering'})
    mode, final = data.get('mode', 'warehouse'), data.get('final', False)
    if mode == 'finish':
        fields(data, {'mode'})
        left = project.equipment_quantity - shipped_quantity(project)
        if left <= 0:
            raise Conflict('合同货物已登记全部发完。')
        return _finish(user, project, left)
    if mode not in {'warehouse', 'direct'}:
        raise ValidationError({'mode': '请选择从仓库发或供应商直发。'})
    if not isinstance(final, bool):
        raise ValidationError({'final': '必须为布尔值。'})
    direct = mode == 'direct'
    left = project.equipment_quantity - shipped_quantity(project)
    if left <= 0:
        raise Conflict('合同货物已登记全部发完。')
    date = event_date(data)
    if project.contract_date and date < project.contract_date:
        raise ValidationError({'date': '交付日期不能早于签约日期。'})
    if direct and data.get('lines') or not direct and (data.get('purchase_lines') or data.get('document')):
        raise ValidationError({'mode': '发货方式和所选货物不一致，请重新选择。'})
    due = day(data, 'acceptance_due_date', optional=True)
    if due and due < date:
        raise ValidationError({'acceptance_due_date': f'签收期限不能早于发货日期 {date.isoformat()}。'})
    signed_by = text(data, 'signed_by', maximum=80, default=None if direct else '')
    document = _signed_document(project, data) if direct else None
    acceptor = None
    if not direct:
        acceptor = assignee(
            project, data.get('acceptor') or project.manager_id, 'acceptor', '所选签收跟进人已停用，请另选。'
        )
    require_release(user, project)
    if direct:
        sent, source = _direct(user, project, data, date, signed_by, document)
    else:
        sent, source = _warehouse(project, data), None
    if final:
        pending = open_lines(project).count()
        if pending:
            raise Conflict(f'还有 {pending} 行采购没有到货，不能登记为全部发完；请分批发货，或先取消未收余量。')
    delivery = save(
        Delivery(
            code=CodeRule.generate_code('delivery', custom=text(data, 'code', default='', maximum=30)),
            project=project,
            quantity=left if final else 0,
            direct=direct,
            signed_by=signed_by,
            sign_document=document,
            direct_source=source,
            shipped_date=date,
            material_requirements=[{'item': pk, 'quantity': str(amount)} for pk, amount in sorted(sent.items())],
            serial_numbers=serial_text(data) if 'serial_numbers' in data else '',
            logistics_info=text(data, 'logistics_info', default='', maximum=500),
            note=text(data, 'note', default=''),
        ),
        user,
    )
    project.status = 'delivering'
    save(project, user)
    result = audit(user, 'delivery.ship', delivery, mode=mode, final=final, signed_by=signed_by)
    if direct:
        # 客户已在签收单上签字，发货和签收是同一件事。
        delivery.accepted_date = date
        delivery.warranty_until = date + relativedelta(months=project.warranty_months)
        save(delivery, user)
        audit(user, 'delivery.accept', delivery, date=date.isoformat(), reason=f'供应商直发，签收人 {signed_by}')
        finish_acceptance(user, project)
    else:
        task = save(
            Task(
                project=project,
                delivery=delivery,
                kind='acceptance',
                discipline=default_discipline('acceptance'),
                title=f'{delivery.code} 客户签收',
                assignee=acceptor,
                due_date=due,
            ),
            user,
        )
        notify_task(user, task, '交付任务已分配')
    sync_milestones(user, project)
    sync_triggers(user, project)
    return receivable_note(user, project, result)
