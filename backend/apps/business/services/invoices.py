"""进项/销项发票台账服务：关联销售/应收与采购/应付，补齐货—票—款闭环，支持作废与 VAT 差额估算。"""

from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    FINANCE,
    GLOBAL_PROJECT_ROLES,
    MONEY_READERS,
    PURCHASERS,
    SALES_READERS,
    has_role,
    projects_for,
    require_role,
    sales_for,
)

from ..models import Document, Entry, Invoice, Partner, Project, PurchaseOrder, SalesOrder
from . import tabular
from .common import ZERO, audit, day, fields, identity, lookup, number, rounded, save, text

INVOICE_READERS = MONEY_READERS | PURCHASERS | SALES_READERS
DIRECTION_LABELS = dict(Invoice.Direction.choices)
TYPE_LABELS = dict(Invoice.InvoiceType.choices)
HUNDRED = Decimal('100')


def _compute_tax(amount, tax_rate):
    if tax_rate <= ZERO:
        return Decimal('0.00')
    net = amount / (Decimal('1') + tax_rate / HUNDRED)
    return (amount - net).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def visible_invoices(user, queryset=None):
    require_role(user, INVOICE_READERS)
    qs = Invoice.objects.all() if queryset is None else queryset
    if has_role(user, GLOBAL_PROJECT_ROLES & MONEY_READERS):
        return qs
    cond = Q(pk__in=[])
    if has_role(user, PURCHASERS):
        cond |= Q(direction=Invoice.Direction.INPUT)
    if has_role(user, MONEY_READERS):
        allowed_projects = projects_for(user, Project.objects.all(), MONEY_READERS)
        cond |= Q(project__in=allowed_projects)
    if has_role(user, SALES_READERS):
        allowed_sales = sales_for(user, SalesOrder.objects.all())
        cond |= Q(direction=Invoice.Direction.OUTPUT, sale__in=allowed_sales)
    return qs.filter(cond).distinct()


def serialize_invoice(inv):
    net_excl = rounded(inv.amount - inv.tax_amount)
    return {
        'id': inv.pk,
        'direction': inv.direction,
        'direction_label': DIRECTION_LABELS.get(inv.direction, inv.direction),
        'invoice_type': inv.invoice_type,
        'invoice_type_label': TYPE_LABELS.get(inv.invoice_type, inv.invoice_type),
        'invoice_number': inv.invoice_number,
        'invoice_date': str(inv.invoice_date),
        'tax_rate': f'{inv.tax_rate:.2f}',
        'amount': f'{inv.amount:.2f}',
        'tax_amount': f'{inv.tax_amount:.2f}',
        'amount_excl_tax': f'{net_excl:.2f}',
        'partner': inv.partner_id,
        'partner_name': inv.partner.name,
        'partner_tax_id': inv.partner.tax_id,
        'project': inv.project_id,
        'project_code': inv.project.code if inv.project_id else '',
        'project_name': inv.project.name if inv.project_id else '',
        'sale': inv.sale_id,
        'sale_code': inv.sale.code if inv.sale_id else '',
        'purchase': inv.purchase_id,
        'purchase_code': inv.purchase.code if inv.purchase_id else '',
        'entry': inv.entry_id,
        'entry_title': inv.entry.title if inv.entry_id else '',
        'document': inv.document_id,
        'document_name': inv.document.original_name if inv.document_id else '',
        'note': inv.note,
        'voided': bool(inv.void_reason),
        'void_reason': inv.void_reason,
        'voided_at': inv.voided_at.isoformat() if inv.voided_at else None,
        'created_by_name': (inv.created_by.display_name or inv.created_by.username) if inv.created_by_id else '',
        'created_at': inv.created_at.isoformat() if inv.created_at else None,
    }


def list_invoices(user, params, *, export=False):
    qs = visible_invoices(
        user,
        Invoice.objects.select_related(
            'partner', 'project', 'sale', 'purchase', 'entry', 'document', 'created_by'
        ).order_by('-invoice_date', '-id'),
    )
    direction = str(params.get('direction') or '').strip()
    if direction:
        if direction not in Invoice.Direction.values:
            raise ValidationError({'direction': '请选择销项开票或进项收票。'})
        qs = qs.filter(direction=direction)
    inv_type = str(params.get('invoice_type') or '').strip()
    if inv_type:
        if inv_type not in Invoice.InvoiceType.values:
            raise ValidationError({'invoice_type': '请选择有效的发票类型。'})
        qs = qs.filter(invoice_type=inv_type)
    if str(params.get('include_void') or '').lower() not in {'true', '1', 'yes'}:
        qs = qs.filter(void_reason='')
    for key_name, field_name in (
        ('project', 'project_id'),
        ('partner', 'partner_id'),
        ('sale', 'sale_id'),
        ('purchase', 'purchase_id'),
        ('entry', 'entry_id'),
    ):
        raw = str(params.get(key_name) or '').strip()
        if raw and raw != 'all':
            qs = qs.filter(**{field_name: identity(raw, key_name)})
    month = str(params.get('month') or '').strip()
    if month:
        if len(month) != 7 or month[4] != '-' or not month[:4].isdigit() or not month[5:].isdigit():
            raise ValidationError({'month': '月份格式应为 YYYY-MM。'})
        qs = qs.filter(invoice_date__year=int(month[:4]), invoice_date__month=int(month[5:]))
    search = str(params.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(invoice_number__icontains=search)
            | Q(partner__name__icontains=search)
            | Q(project__code__icontains=search)
            | Q(project__name__icontains=search)
            | Q(sale__code__icontains=search)
            | Q(purchase__code__icontains=search)
            | Q(note__icontains=search)
        )

    all_rows = list(qs)
    output_amount = output_tax = input_amount = input_tax = ZERO
    active_count = 0
    for inv in all_rows:
        if inv.void_reason:
            continue
        active_count += 1
        if inv.direction == Invoice.Direction.OUTPUT:
            output_amount += inv.amount
            output_tax += inv.tax_amount
        else:
            input_amount += inv.amount
            input_tax += inv.tax_amount

    summary = {
        'active_count': active_count,
        'output_amount': f'{rounded(output_amount):.2f}',
        'output_tax': f'{rounded(output_tax):.2f}',
        'input_amount': f'{rounded(input_amount):.2f}',
        'input_tax': f'{rounded(input_tax):.2f}',
        'vat_net_estimate': f'{rounded(output_tax - input_tax):.2f}',
    }

    if export:
        tabular.check_export_size(len(all_rows))
        headers = [
            '方向',
            '发票类型',
            '发票号码',
            '开票日期',
            '往来单位',
            '税号',
            '项目编号',
            '项目名称',
            '关联单据',
            '含税金额',
            '税率(%)',
            '税额',
            '不含税金额',
            '状态',
            '备注',
        ]
        body = []
        for inv in all_rows:
            row = serialize_invoice(inv)
            ref = row['sale_code'] or row['purchase_code'] or row['entry_title'] or ''
            body.append(
                [
                    row['direction_label'],
                    row['invoice_type_label'],
                    row['invoice_number'],
                    row['invoice_date'],
                    row['partner_name'],
                    row['partner_tax_id'],
                    row['project_code'],
                    row['project_name'],
                    ref,
                    row['amount'],
                    row['tax_rate'],
                    row['tax_amount'],
                    row['amount_excl_tax'],
                    f'已作废（{row["void_reason"]}）' if row['voided'] else '有效',
                    row['note'],
                ]
            )
        return tabular.document(
            'invoices', headers, body, str(params.get('file_format') or 'xlsx'), numeric={9, 10, 11, 12}
        )

    try:
        page = max(1, int(params.get('page', 1)))
        page_size = max(1, min(200, int(params.get('page_size', 20))))
    except (TypeError, ValueError):
        raise ValidationError('页码与每页条数须为正整数。')
    start = (page - 1) * page_size
    return {
        'count': len(all_rows),
        'page': page,
        'page_size': page_size,
        'summary': summary,
        'results': [serialize_invoice(inv) for inv in all_rows[start : start + page_size]],
    }


def create_invoice(actor, key, data):
    """登记销项开票或进项收票（仅财务/管理员）。"""
    fields(
        data,
        {
            'direction',
            'invoice_type',
            'invoice_number',
            'invoice_date',
            'tax_rate',
            'amount',
            'tax_amount',
            'partner',
            'project',
            'sale',
            'purchase',
            'entry',
            'document',
            'note',
        },
    )
    direction = text(data, 'direction', maximum=10)
    if direction not in Invoice.Direction.values:
        raise ValidationError({'direction': '请选择销项开票（output）或进项收票（input）。'})
    invoice_type = text(data, 'invoice_type', default=Invoice.InvoiceType.VAT_SPECIAL, maximum=20)
    if invoice_type not in Invoice.InvoiceType.values:
        raise ValidationError({'invoice_type': '请选择增值税专票、增值税普票或其他票据。'})
    invoice_number = text(data, 'invoice_number', maximum=64)
    invoice_date = day(data, 'invoice_date')
    amount = number(data.get('amount'), 'amount', places=2, positive=True)
    raw_rate = data.get('tax_rate', '13.00' if invoice_type == Invoice.InvoiceType.VAT_SPECIAL else '0.00')
    tax_rate = number(raw_rate, 'tax_rate', places=2)
    if tax_rate > HUNDRED:
        raise ValidationError({'tax_rate': '税率不能超过 100%。'})
    if data.get('tax_amount') not in (None, ''):
        tax_amount = number(data.get('tax_amount'), 'tax_amount', places=2)
    else:
        tax_amount = _compute_tax(amount, tax_rate)
    if tax_amount > amount:
        raise ValidationError({'tax_amount': '税额不能超过含税金额。'})
    note = text(data, 'note', default='', maximum=500)

    def execute(user):
        sale = lookup(SalesOrder, data['sale'], 'sale') if data.get('sale') not in (None, '') else None
        purchase = (
            lookup(PurchaseOrder, data['purchase'], 'purchase') if data.get('purchase') not in (None, '') else None
        )
        entry = lookup(Entry, data['entry'], 'entry') if data.get('entry') not in (None, '') else None
        project = lookup(Project, data['project'], 'project') if data.get('project') not in (None, '') else None
        partner = lookup(Partner, data['partner'], 'partner') if data.get('partner') not in (None, '') else None

        if direction == Invoice.Direction.OUTPUT:
            if purchase is not None:
                raise ValidationError({'purchase': '销项开票不能关联采购单。'})
            if entry is not None:
                if entry.kind != 'receivable':
                    raise ValidationError({'entry': '销项开票只能关联客户应收款项。'})
                project = project or entry.project
                if getattr(entry.project, 'sale', None) and not entry.project.sale.is_deleted:
                    sale = sale or entry.project.sale
            if sale is not None:
                if sale.status != 'signed':
                    raise Conflict('仅已签约销售单可登记销项开票。')
                partner = partner or sale.customer
                if sale.project_id:
                    project = project or sale.project
            elif project is not None:
                partner = partner or project.customer
            if partner is None:
                raise ValidationError({'partner': '请选择客户或关联销售单/应收款项。'})
            if partner.kind == Partner.Kind.SUPPLIER:
                raise ValidationError({'partner': '销项开票往来单位须为客户。'})
        else:
            if sale is not None:
                raise ValidationError({'sale': '进项收票不能关联销售单。'})
            if entry is not None:
                if entry.kind != 'payable':
                    raise ValidationError({'entry': '进项收票只能关联采购应付款项。'})
                project = project or entry.project
                if entry.purchase_id:
                    purchase = purchase or entry.purchase
            if purchase is not None:
                if purchase.status in {'draft', 'submitted', 'cancelled'}:
                    raise Conflict('仅已批准的采购单可登记进项收票。')
                partner = partner or purchase.supplier
                project = project or purchase.project
                if entry is None and hasattr(purchase, 'entry'):
                    entry = purchase.entry
            if partner is None:
                raise ValidationError({'partner': '请选择供应商或关联采购单/应付款项。'})
            if partner.kind == Partner.Kind.CUSTOMER:
                raise ValidationError({'partner': '进项收票往来单位须为供应商。'})

        document = None
        if data.get('document') not in (None, ''):
            document = lookup(Document, data['document'], 'document')

        if Invoice.objects.filter(
            direction=direction, partner=partner, invoice_number=invoice_number, void_reason=''
        ).exists():
            raise Conflict(f'该往来单位已存在有效发票号「{invoice_number}」，请核对避免重复登记。')

        inv = save(
            Invoice(
                direction=direction,
                invoice_type=invoice_type,
                invoice_number=invoice_number,
                invoice_date=invoice_date,
                tax_rate=tax_rate,
                amount=amount,
                tax_amount=tax_amount,
                partner=partner,
                project=project,
                sale=sale,
                purchase=purchase,
                entry=entry,
                document=document,
                note=note,
            ),
            user,
        )
        audit(
            user,
            'invoice.create',
            inv,
            direction=direction,
            invoice_number=invoice_number,
            amount=str(amount),
            tax_amount=str(tax_amount),
            partner=partner.name,
        )
        return serialize_invoice(inv)

    return perform(
        actor=actor,
        key=key,
        operation='invoice.create',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def void_invoice(actor, key, invoice_id, data):
    """作废发票（保留不可变历史与审计）。"""
    fields(data, {'reason'})
    reason = text(data, 'reason', maximum=500)
    inv_id = identity(invoice_id, 'invoice')

    def execute(user):
        inv = get_object_or_404(Invoice.objects.select_for_update(), pk=inv_id)
        if inv.void_reason:
            raise Conflict('该发票已作废，不能重复操作。')
        inv.void_reason = reason
        inv.voided_at = timezone.now()
        inv.voided_by = user
        save(inv, user)
        audit(user, 'invoice.void', inv, invoice_number=inv.invoice_number, reason=reason)
        return serialize_invoice(inv)

    return perform(
        actor=actor,
        key=key,
        operation='invoice.void',
        payload={'invoice': inv_id, 'reason': reason},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
