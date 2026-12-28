from collections import defaultdict

from dateutil.relativedelta import relativedelta
from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import MONEY_READERS, PURCHASERS, WAREHOUSE, require_project

from ..models import Entry, PurchaseWarranty, StockMove
from .common import ZERO, audit, day, fields, identity, live_receipts, lookup, number, save, text
from .supply import purchase_action


def warranty_end(receipt, months):
    start = receipt.received_date or timezone.localdate(receipt.created_at)
    return start + relativedelta(months=months)


def listing(purchase):
    # 反审冲回的收货已不算到货，不再列为可报修批次。
    receipts = live_receipts(StockMove.objects.filter(purchase_line__purchase=purchase)).select_related('stock__item')
    cases = list(
        PurchaseWarranty.objects.filter(receipt__purchase_line__purchase=purchase).select_related(
            'receipt__stock__item'
        )
    )
    # 一次取回全部质保处理记录再按单据分组；逐条回查审计表会随质保单数量线性放大。
    history = defaultdict(list)
    for row in AuditLog.objects.filter(
        resource__in=[f'purchasewarranty:{case.pk}' for case in cases], operation='purchase.warranty'
    ).values('resource', 'created_at', 'actor_id', 'operation', 'detail'):
        history[row.pop('resource')].append(row)
    return {
        'warranty_months': purchase.warranty_months,
        'receipts': [
            {
                'id': r.pk,
                'item': r.stock.item.name,
                'quantity': str(r.quantity),
                'warranty_end': warranty_end(r, purchase.warranty_months),
            }
            for r in receipts
        ],
        'cases': [
            {
                'id': c.pk,
                'receipt': c.receipt_id,
                'item': c.receipt.stock.item.name,
                'date': c.date,
                'quantity': str(c.quantity),
                'description': c.description,
                'status': c.get_status_display(),
                'response': c.response,
                'replacement': c.replacement_id,
                'returned': c.returned_id,
                'expense': c.expense_id,
                'updated_at': c.updated_at,
                'warranty_end': warranty_end(c.receipt, purchase.warranty_months),
                'within_warranty': c.date <= warranty_end(c.receipt, purchase.warranty_months),
                'history': history[f'purchasewarranty:{c.pk}'],
            }
            for c in cases
        ],
    }


def record(actor, key, purchase_id, data):
    def execute(user, purchase):
        if 'case' not in data:
            fields(data, {'receipt', 'date', 'quantity', 'description'})
            receipt = get_object_or_404(
                live_receipts(StockMove.objects.filter(purchase_line__purchase=purchase)),
                pk=identity(data.get('receipt'), 'receipt'),
            )
            date = day(data, 'date')
            if not (receipt.received_date or timezone.localdate(receipt.created_at)) <= date <= timezone.localdate():
                raise ValidationError({'date': '报修日期应在实际收货日至今天之间。'})
            qty = number(data.get('quantity'), 'quantity', 3, positive=True)
            occupied = (
                PurchaseWarranty.objects.filter(receipt=receipt, status__in=['open', 'repairing']).aggregate(
                    total=Sum('quantity')
                )['total']
                or ZERO
            )
            returned = -(
                StockMove.objects.filter(source=receipt, kind='purchase_return').aggregate(total=Sum('quantity'))[
                    'total'
                ]
                or ZERO
            )
            if qty > receipt.quantity - returned - occupied:
                raise Conflict('报修数量超过本批次可报修数量（原收货数量扣除已退货和待处理报修），请先处理已有质保单。')
            case = save(
                PurchaseWarranty(receipt=receipt, date=date, quantity=qty, description=text(data, 'description')), user
            )
        else:
            fields(data, {'case', 'expected_updated_at', 'status', 'response', 'replacement', 'returned', 'expense'})
            case = lookup(PurchaseWarranty, data.get('case'), 'case', receipt__purchase_line__purchase=purchase)
            if str(case.updated_at.isoformat()).replace('+00:00', 'Z') != data.get('expected_updated_at'):
                raise Conflict('质保记录已变化，请刷新后重试。')
            if case.status in {'closed', 'replaced'}:
                raise Conflict('此质保事项已完成；再次故障请登记新的报修记录。')
            status = data.get('status')
            if not isinstance(status, str) or status not in {'repairing', 'replaced', 'closed'}:
                raise ValidationError({'status': '请选择维修中、已更换或已关闭。'})
            case.status, case.response = status, text(data, 'response')
            if data.get('replacement'):
                case.replacement = lookup(
                    StockMove,
                    data['replacement'],
                    'replacement',
                    kind='receipt',
                    project=purchase.project,
                    stock__item=case.receipt.stock.item,
                    purchase_line__purchase__supplier=purchase.supplier,
                )
                if case.replacement.returns.filter(kind='receipt_reversal').exists():
                    raise ValidationError({'replacement': '这次收货已在采购反审时冲回，不能作为补换货收货。'})
                replacement_date = case.replacement.received_date or timezone.localdate(case.replacement.created_at)
                allocated = (
                    PurchaseWarranty.objects.filter(replacement=case.replacement)
                    .exclude(pk=case.pk)
                    .aggregate(total=Sum('quantity'))['total']
                    or ZERO
                )
                if (
                    case.replacement.pk == case.receipt_id
                    or case.replacement.quantity - allocated < case.quantity
                    or replacement_date < case.date
                ):
                    raise ValidationError({'replacement': '请选择数量足够的实际补换货收货记录。'})
            if status == 'replaced' and not case.replacement_id:
                raise ValidationError({'replacement': '更换完成必须关联实际补换货收货流水。'})
            if data.get('returned'):
                case.returned = lookup(
                    StockMove,
                    data['returned'],
                    'returned',
                    kind='purchase_return',
                    source=case.receipt,
                    undoes__isnull=True,
                )
                if StockMove.objects.filter(undoes=case.returned).exists():
                    raise ValidationError({'returned': '该采购退货已撤销，不能关联质保单。'})
                if -case.returned.quantity > case.quantity:
                    raise ValidationError(
                        {'returned': '关联的退货数量不能超过本质保单的报修数量，请选择对应本单的退货记录。'}
                    )
                if PurchaseWarranty.objects.filter(returned=case.returned).exclude(pk=case.pk).exists():
                    raise Conflict('该退货流水已关联其他质保单，不能重复关联。')
            if data.get('expense'):
                require_project(user, purchase.project, MONEY_READERS)
                case.expense = lookup(
                    Entry, data['expense'], 'expense', kind='expense', project=purchase.project, cancelled=False
                )
                if PurchaseWarranty.objects.filter(expense=case.expense).exclude(pk=case.pk).exists():
                    raise Conflict('该费用已关联其他质保单，不能重复关联。')
            save(case, user)
        return audit(user, 'purchase.warranty', case, data=data)

    return purchase_action(actor, key, 'purchase.warranty', purchase_id, data, PURCHASERS | WAREHOUSE, execute)
