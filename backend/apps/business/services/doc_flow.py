"""关联单据（单据流）：在一张销售单或采购单上，一次列出它的上游和下游单据，类似 ERP 的「上查 / 下查」。

关联关系本来就在业务表里（采购明细挂 BOM 行、收货挂采购明细、应付挂采购单、发票和对账挂款项），
这里只读取、不另存。每个分组给出单据编号、状态、日期，能打开的附带页面链接；
金额只对有相应金额权限的岗位返回，财务类分组（款项、收付款、发票、对账）只对能看金额的岗位列出。
"""

from decimal import Decimal

from django.db.models import Sum

from apps.core.permissions import MONEY_READERS, PURCHASE_MONEY_READERS, has_role

from ..models import (
    Delivery,
    Entry,
    Invoice,
    InvoiceAllocation,
    IssueSlip,
    Payment,
    PurchaseOrder,
    Reconciliation,
    StockMove,
)
from .stock_summary import with_issued_on

PURCHASE_STATUS = dict(PurchaseOrder.Status.choices)
MOVE_KINDS = dict(StockMove.Kind.choices)


def money(value, visible):
    return str(Decimal(value or 0).quantize(Decimal('0.01'))) if visible else None


def node(label, *, code='', status='', date=None, amount=None, note='', link=''):
    return {
        'label': label,
        'code': code,
        'status': status,
        'date': date.isoformat() if date else None,
        'amount': amount,
        'note': note,
        'link': link,
    }


def project_node(project):
    return node(
        f'{project.code} · {project.name}',
        code=project.code,
        status=project.get_status_display(),
        link=f'/projects/{project.pk}',
    )


def entry_groups(entries, visible):
    """款项及其收付款、发票、对账：采购应付与销售应收共用。"""
    entries = list(entries)
    ids = [entry.pk for entry in entries]
    paid = {
        row['entry']: row['total'] or 0
        for row in Payment.objects.filter(entry__in=ids).values('entry').annotate(total=Sum('amount'))
    }
    groups = [
        {
            'key': 'entries',
            'title': '款项',
            'nodes': [
                node(
                    entry.title,
                    status='已作废' if entry.cancelled else entry.get_kind_display(),
                    date=entry.due_date,
                    amount=money(entry.amount - entry.credit_amount, visible),
                    note=f'已收付 {money(paid.get(entry.pk), True)}，余额 {money(entry.amount - entry.credit_amount - paid.get(entry.pk, 0), True)}'
                    if visible
                    else '',
                    link=f'/finance?resource=entries&focus={entry.pk}',
                )
                for entry in entries
            ],
        },
        {
            'key': 'payments',
            'title': '收付款',
            'nodes': [
                node(
                    payment.reason,
                    status='冲销'
                    if payment.reversal_of_id
                    else ('收款' if payment.entry.kind == 'receivable' else '付款'),
                    date=payment.date,
                    amount=money(payment.amount, visible),
                    note=payment.reference,
                    link=f'/finance?resource=entries&focus={payment.entry_id}',
                )
                for payment in Payment.objects.filter(entry__in=ids).select_related('entry').order_by('date', 'pk')
            ],
        },
        {
            'key': 'invoices',
            'title': '发票',
            'nodes': [
                node(
                    invoice.invoice_number,
                    code=invoice.invoice_number,
                    status='已作废' if invoice.voided_at else invoice.get_direction_display(),
                    date=invoice.invoice_date,
                    amount=money(invoice.amount, visible),
                    note=invoice.partner.name,
                )
                for invoice in Invoice.objects.filter(entry__in=ids)
                .select_related('partner')
                .order_by('invoice_date', 'pk')
            ]
            + [
                node(
                    part.invoice.invoice_number,
                    code=part.invoice.invoice_number,
                    status='已作废' if part.invoice.voided_at else '合并收票',
                    date=part.invoice.invoice_date,
                    amount=money(part.amount, visible),
                    note=part.invoice.partner.name,
                )
                for part in InvoiceAllocation.objects.filter(entry__in=ids).select_related('invoice__partner')
            ],
        },
        {
            'key': 'reconciliations',
            'title': '对账单',
            'nodes': [
                node(
                    row.code,
                    code=row.code,
                    status=row.get_status_display(),
                    date=row.created_at,
                    amount=money(row.approved_amount, visible),
                    link=f'/finance?resource=reconciliations&focus={row.pk}',
                )
                for row in Reconciliation.objects.filter(entry__in=ids).order_by('pk')
            ],
        },
    ]
    return groups


def purchase_flow(user, purchase):
    visible = has_role(user, PURCHASE_MONEY_READERS)
    finance = has_role(user, PURCHASE_MONEY_READERS)
    lines = list(purchase.lines.select_related('item', 'bom_line'))
    upstream = [{'key': 'project', 'title': '项目', 'nodes': [project_node(purchase.project)]}]
    sale = getattr(purchase.project, 'sale', None)
    if sale is not None and has_role(user, MONEY_READERS):
        upstream.append(
            {
                'key': 'sale',
                'title': '销售合同',
                'nodes': [
                    node(
                        f'{sale.code} · {sale.name}',
                        code=sale.code,
                        status=sale.get_status_display(),
                        date=sale.contract_date,
                        link=f'/sales?resource=sales&focus={sale.pk}',
                    )
                ],
            }
        )
    bom = [line for line in lines if line.bom_line_id]
    upstream.append(
        {
            'key': 'bom',
            'title': 'BOM 需求',
            'nodes': [
                node(
                    f'{line.item.code} · {line.item.name}',
                    status=f'单元：{line.bom_line.assembly_unit or "未分单元"}',
                    date=line.bom_line.required_date,
                    note=f'BOM 数量 {line.bom_line.quantity.normalize():f}，本单采购 {line.quantity.normalize():f}',
                    link=f'/projects/{purchase.project_id}?tab=bom',
                )
                for line in bom
            ],
        }
    )
    moves = StockMove.objects.filter(purchase_line__purchase=purchase).select_related('stock__item').order_by('pk')
    downstream = [
        {
            'key': 'receipts',
            'title': '收货与退货',
            'nodes': [
                node(
                    f'{move.stock.item.code} · {move.stock.item.name}',
                    status=MOVE_KINDS.get(move.kind, move.kind),
                    date=move.received_date or move.created_at,
                    note=f'数量 {move.quantity.normalize():f}，库位 {move.stock.location}',
                    amount=money(move.value, visible),
                )
                for move in moves
            ],
        },
        {
            'key': 'contracts',
            'title': '采购合同归档',
            'nodes': [
                node(
                    f'第 {row.version} 版',
                    status='已归档',
                    date=row.created_at,
                    note=row.reason,
                    link=f'/purchases/{purchase.pk}/contract',
                )
                for row in purchase.contract_versions.order_by('version')
            ],
        },
    ]
    if finance:
        downstream += entry_groups(Entry.objects.filter(purchase=purchase), visible)
    return {
        'title': f'采购单 {purchase.code}',
        'current': node(
            purchase.code,
            code=purchase.code,
            status=PURCHASE_STATUS.get(purchase.status, purchase.status),
            date=purchase.created_at,
            note=purchase.supplier.name,
            link=f'/purchases?resource=purchases&focus={purchase.pk}',
        ),
        'upstream': [group for group in upstream if group['nodes']],
        'downstream': [group for group in downstream if group['nodes']],
    }


def sale_flow(user, sale, *, amounts_visible):
    visible = amounts_visible and has_role(user, MONEY_READERS)
    downstream = []
    project = sale.project
    if project is not None:
        downstream.append({'key': 'project', 'title': '执行项目', 'nodes': [project_node(project)]})
        downstream.append(
            {
                'key': 'amendments',
                'title': '补充协议',
                'nodes': [
                    node(row.reason, status='补充协议', date=row.date, amount=money(row.after.get('amount'), visible))
                    for row in sale.amendments.order_by('pk')
                ],
            }
        )
        downstream.append(
            {
                'key': 'deliveries',
                'title': '交付批次',
                'nodes': [
                    node(
                        row.code,
                        code=row.code,
                        status='已验收' if row.accepted_date else '已发货',
                        date=row.shipped_date,
                        note=f'{row.quantity} 台' + (f'，{row.accepted_date} 验收' if row.accepted_date else ''),
                        link=f'/projects/{project.pk}?tab=deliveries',
                    )
                    for row in Delivery.objects.filter(project=project).order_by('shipped_date', 'pk')
                ],
            }
        )
        if has_role(user, MONEY_READERS):
            downstream += entry_groups(Entry.objects.filter(project=project, kind='receivable').order_by('pk'), visible)
            downstream.append(
                {
                    'key': 'purchases',
                    'title': '项目采购',
                    'nodes': [
                        node(
                            row.code,
                            code=row.code,
                            status=PURCHASE_STATUS.get(row.status, row.status),
                            date=row.created_at,
                            note=row.supplier.name,
                            link=f'/purchases?resource=purchases&focus={row.pk}',
                        )
                        for row in project.purchases.select_related('supplier').order_by('pk')
                    ],
                }
            )
            downstream.append(
                {
                    'key': 'issue_slips',
                    'title': '领料单',
                    'nodes': [
                        node(
                            row.code,
                            code=row.code,
                            status=f'已{row.reversal.get_mode_display()}' if hasattr(row, 'reversal') else '领料',
                            date=row.issued_on,
                            note=row.recipient or row.reason,
                            link=f'/inventory/issue-slips/{row.pk}',
                        )
                        for row in with_issued_on(IssueSlip.objects.filter(project=project))
                        .select_related('reversal')
                        .order_by('pk')
                    ],
                }
            )
    return {
        'title': f'销售单 {sale.code}',
        'current': node(
            f'{sale.code} · {sale.name}',
            code=sale.code,
            status=sale.get_status_display(),
            date=sale.contract_date,
            amount=money(sale.contract_amount, visible),
            note=sale.customer.name,
        ),
        'upstream': [],
        'downstream': [group for group in downstream if group['nodes']],
    }
