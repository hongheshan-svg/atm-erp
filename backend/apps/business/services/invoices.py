"""进项/销项发票台账服务：关联销售/应收与采购/应付，补齐货—票—款闭环，支持作废与 VAT 差额估算。"""

import hashlib
import json
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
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

from ..models import (
    Document,
    Entry,
    Invoice,
    InvoiceAllocation,
    Partner,
    Project,
    PurchaseOrder,
    Reconciliation,
    SalesOrder,
)
from . import buy_kinds, invoice_claims, invoice_funds, tabular, tax_invoices
from .common import ZERO, audit, day, fields, identity, lookup, number, rounded, save, text
from .invoice_matching import Matcher

INVOICE_READERS = MONEY_READERS | PURCHASERS | SALES_READERS
DIRECTION_LABELS = dict(Invoice.Direction.choices)
TYPE_LABELS = dict(Invoice.InvoiceType.choices)
HUNDRED = Decimal('100')


def _check_document(document, project):
    """发票附件只能取本发票所属项目下已上传的附件，不能借发票挂上其他项目或单据的文件。"""
    if project is None:
        raise ValidationError({'document': '未关联项目的发票不能挂附件，请先关联销售单、采购单或项目。'})
    if document.project_id != project.pk:
        raise ValidationError({'document': '附件须是本发票所属项目下上传的文件。'})


def _compute_tax(amount, tax_rate):
    if tax_rate <= ZERO:
        return Decimal('0.00')
    net = amount / (Decimal('1') + tax_rate / HUNDRED)
    return (amount - net).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _own_kind(user):
    """标准采购员、非标采购员只看自己那一类的进项发票；还没关联采购单的，看得出是自己这类才显示。"""
    kind = buy_kinds.limited(user)
    if not kind:
        return Q()
    others = PurchaseOrder.objects.exclude(kind=kind)
    linked = Q(purchase__isnull=False) | Q(entry__isnull=False) | Q(allocations__isnull=False)
    clear = Q(created_by=user) | (
        Q(partner__in=PurchaseOrder.objects.filter(kind=kind).values('supplier'))
        & ~Q(partner__in=others.values('supplier'))
    )
    foreign = InvoiceAllocation.objects.filter(entry__purchase__in=others).values('invoice_id')
    return (
        (linked | clear)
        & (Q(purchase__isnull=True) | Q(purchase__kind=kind))
        & (Q(entry__purchase__isnull=True) | Q(entry__purchase__kind=kind))
        & ~Q(pk__in=foreign)
    )


def visible_invoices(user, queryset=None):
    require_role(user, INVOICE_READERS)
    qs = Invoice.objects.all() if queryset is None else queryset
    if has_role(user, GLOBAL_PROJECT_ROLES & MONEY_READERS):
        return qs
    cond = Q(pk__in=[])
    if has_role(user, GLOBAL_PROJECT_ROLES & PURCHASERS):
        cond |= Q(direction=Invoice.Direction.INPUT) & _own_kind(user)
    if has_role(user, MONEY_READERS):
        allowed_projects = projects_for(user, Project.objects.all(), MONEY_READERS)
        # 整张票包含所有分摊项目及金额。只参与部分项目时，按项目从四流和关联单据查看本份。
        outside = InvoiceAllocation.objects.exclude(entry__project__in=allowed_projects).values('invoice_id')
        cond |= Q(project__in=allowed_projects) | (Q(allocations__isnull=False) & ~Q(pk__in=outside))
    if has_role(user, SALES_READERS):
        allowed_sales = sales_for(user, SalesOrder.objects.all())
        cond |= Q(direction=Invoice.Direction.OUTPUT, sale__in=allowed_sales)
    return qs.filter(cond).distinct()


def serialize_invoice(inv):
    net_excl = rounded(inv.amount - inv.tax_amount)
    allocations = [
        {
            'entry': part.entry_id,
            'project_code': part.entry.project.code,
            'code': part.entry.purchase.code,
            'original_po': part.entry.purchase.original_po,
            'amount': str(part.amount),
        }
        for part in sorted(inv.allocations.all(), key=lambda part: part.pk)
    ]
    orders = list(dict.fromkeys(part['original_po'] for part in allocations))
    shared = '、'.join(orders) if len(orders) <= 3 else f'{orders[0]} 等 {len(orders)} 张'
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
        'purchase_code': inv.purchase.code if inv.purchase_id else shared,
        'allocations': allocations,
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
        Invoice.objects.select_related('partner', 'project', 'sale', 'purchase', 'entry', 'document', 'created_by')
        .prefetch_related('allocations__entry__project', 'allocations__entry__purchase')
        .order_by('-invoice_date', '-id'),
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
            pk = identity(raw, key_name)
            match = Q(**{field_name: pk})
            if key_name in ('project', 'purchase', 'entry'):
                allocation_field = 'entry_id' if key_name == 'entry' else f'entry__{field_name}'
                match |= Q(**{f'allocations__{allocation_field}': pk})
            qs = qs.filter(match).distinct()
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
            | Q(purchase__source_po__icontains=search)
            | Q(allocations__entry__purchase__source_po__icontains=search)
            | Q(allocations__entry__purchase__code__icontains=search)
            | Q(allocations__entry__project__code__icontains=search)
            | Q(allocations__entry__project__name__icontains=search)
            | Q(note__icontains=search)
        ).distinct()

    all_rows = list(qs)
    output_amount = output_tax = input_amount = input_tax = input_special_tax = ZERO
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
            if inv.invoice_type == Invoice.InvoiceType.VAT_SPECIAL:
                input_special_tax += inv.tax_amount

    summary = {
        'active_count': active_count,
        'output_amount': f'{rounded(output_amount):.2f}',
        'output_tax': f'{rounded(output_tax):.2f}',
        'input_amount': f'{rounded(input_amount):.2f}',
        'input_tax': f'{rounded(input_tax):.2f}',
        # 进项只有专票税额按可抵扣估算；普票和其他票据的税额计入成本，不从销项里减。
        'input_special_tax': f'{rounded(input_special_tax):.2f}',
        'input_other_tax': f'{rounded(input_tax - input_special_tax):.2f}',
        'vat_net_estimate': f'{rounded(output_tax - input_special_tax):.2f}',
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
        serialized = [serialize_invoice(inv) for inv in all_rows]
        for row in serialized:
            ref = row['sale_code'] or row['purchase_code'] or row['entry_title'] or ''
            if row['allocations']:
                ref += ' · ' + '、'.join(f'{a["project_code"]} {a["code"]} {a["amount"]}' for a in row['allocations'])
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
        # 附页会让总行数翻倍；超出导出上限时只导出台账页，不因附页缩小原有的可导出范围。
        tax_sheet = [tax_invoices.export_sheet(serialized)] if len(serialized) * 2 <= tabular.MAX_EXPORT else []
        return tabular.document(
            'invoices',
            headers,
            body,
            str(params.get('file_format') or 'xlsx'),
            numeric={9, 10, 11, 12},
            sheet_name='发票台账',
            extra_sheets=tax_sheet,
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


def _resolve_links(direction, data):
    """校验并补全发票的销售单 / 采购单 / 款项 / 项目 / 往来单位，登记和事后关联共用。"""
    sale = lookup(SalesOrder, data['sale'], 'sale') if data.get('sale') not in (None, '') else None
    purchase = lookup(PurchaseOrder, data['purchase'], 'purchase') if data.get('purchase') not in (None, '') else None
    entry = lookup(Entry, data['entry'], 'entry') if data.get('entry') not in (None, '') else None
    project = lookup(Project, data['project'], 'project') if data.get('project') not in (None, '') else None
    partner = lookup(Partner, data['partner'], 'partner') if data.get('partner') not in (None, '') else None

    if direction == Invoice.Direction.OUTPUT:
        if purchase is not None:
            raise ValidationError({'purchase': '销项开票不能关联采购单。'})
        if entry is not None:
            if entry.kind != 'receivable':
                raise ValidationError({'entry': '销项开票只能关联客户应收款项。'})
            if project is not None and project.pk != entry.project_id:
                raise ValidationError({'entry': '收款节点不属于所选项目。'})
            entry_sale = getattr(entry.project, 'sale', None)
            if sale is not None and (entry_sale is None or entry_sale.pk != sale.pk):
                raise ValidationError({'entry': '收款节点不属于所选销售单。'})
            project = project or entry.project
            if getattr(entry.project, 'sale', None) and not entry.project.sale.is_deleted:
                sale = sale or entry.project.sale
        if sale is not None:
            if sale.status != 'signed':
                raise Conflict('仅已签约销售单可登记销项开票。')
            partner = partner or sale.customer
            if sale.project_id:
                if project is not None and project.pk != sale.project_id:
                    raise ValidationError({'project': '所选项目与销售单的项目不一致。'})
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
            if purchase is not None and entry.purchase_id != purchase.pk:
                raise ValidationError({'entry': '应付款项不属于所选采购单。'})
            if project is not None and project.pk != entry.project_id:
                raise ValidationError({'entry': '应付款项不属于所选项目。'})
            project = project or entry.project
            if entry.purchase_id:
                purchase = purchase or entry.purchase
        if purchase is not None:
            if purchase.status in {'draft', 'submitted', 'cancelled'}:
                raise Conflict('仅已批准的采购单可登记进项收票。')
            partner = partner or purchase.supplier
            if project is not None and project.pk != purchase.project_id:
                raise ValidationError({'project': '所选项目与采购单的项目不一致。'})
            project = project or purchase.project
            if entry is None and hasattr(purchase, 'entry'):
                entry = purchase.entry
        if partner is None:
            raise ValidationError({'partner': '请选择供应商或关联采购单/应付款项。'})
        if partner.kind == Partner.Kind.CUSTOMER:
            raise ValidationError({'partner': '进项收票往来单位须为供应商。'})
    return sale, purchase, entry, project, partner


def _check_single_input(purchase, entry, amount, *, previous=None):
    """整张票不能误挂在跨项目 PO 的第一项。既有单项目票仍计入分单余额。"""
    if not entry:
        return
    current = Entry.objects.select_for_update(of=('self',)).select_related('purchase').get(pk=entry.pk)
    if not current.purchase.source_po:
        return
    if current.cancelled or current.purchase_id != purchase.pk:
        raise Conflict('原应付已变化，请重新核对。')
    from .reconciliation import snapshot

    facts = snapshot(Reconciliation(entry=current))
    remaining = Decimal(facts['received_net']) - Decimal(facts['invoice_match']['invoiced'])
    if previous and previous.entry_id == entry.pk:
        remaining += previous.amount
    if amount > remaining:
        raise Conflict('金额超过本项目已到货未收票余额。跨项目发票请到供应商月度对账按原 PO 合并收票。')


def _allocation_plan(data, amount, partner):
    from .reconciliation import snapshot

    parts = data['allocations']
    if not isinstance(parts, list) or not 2 <= len(parts) <= 200 or data['direction'] != 'input':
        raise ValidationError({'allocations': '合并收票须分配至 2 至 200 个项目应付。'})
    if any(data.get(field) for field in ('sale', 'purchase', 'entry', 'project', 'document')):
        raise ValidationError({'allocations': '合并收票不能同时关联单个项目、单据或附件。'})
    original = text(data, 'original_po', maximum=30)
    values = {}
    for row in parts:
        fields(row, {'entry', 'amount'})
        pk = identity(row.get('entry'), 'entry')
        if pk in values:
            raise ValidationError({'allocations': '同一笔应付不能重复分配。'})
        values[pk] = number(row.get('amount'), 'amount', positive=True, places=2)
    if sum(values.values(), ZERO) != amount:
        raise ValidationError({'allocations': '项目分配金额合计必须等于票面含税金额。'})
    query = Entry.objects.filter(
        pk__in=values,
        purchase__source_po=original,
        purchase__supplier=partner,
        kind='payable',
        cancelled=False,
        purchase__is_deleted=False,
    )
    list(Project.objects.select_for_update().filter(pk__in=query.values('project_id')).order_by('pk'))
    entries = list(query.select_for_update(of=('self',)).select_related('purchase', 'project').order_by('pk'))
    if len(entries) != len(values):
        raise Conflict('请核对原 PO、供应商与项目应付，不能跨供应商或跨 PO 合并收票。')
    for entry in entries:
        if entry.purchase.status in {'draft', 'submitted', 'cancelled'}:
            raise Conflict('仅已批准的采购单可登记进项收票。')
        facts = snapshot(Reconciliation(entry=entry))
        remaining = Decimal(facts['received_net']) - Decimal(facts['invoice_match']['invoiced'])
        if values[entry.pk] > remaining:
            raise Conflict(f'{entry.purchase.code} 分配超过已到货未收票金额，请刷新对账明细。')
    return values


def _purchase_shares(inv, parts):
    """供应商把几张采购单合开一张票：同一供应商的几张采购单各分多少，合计等于票面。返回 {应付: 金额}。"""
    label = f'发票 {inv.invoice_number}'
    if inv.direction != Invoice.Direction.INPUT:
        raise ValidationError({'allocations': '只有进项收票可以关联几张采购单。'})
    if not isinstance(parts, list) or not 2 <= len(parts) <= 200 or not all(isinstance(row, dict) for row in parts):
        raise ValidationError({'allocations': '请选择 2 至 200 张采购单；只有一张时直接关联。'})
    values = {}
    for row in parts:
        fields(row, {'purchase', 'amount'})
        pk = identity(row.get('purchase'), 'purchase')
        if pk in values:
            raise ValidationError({'allocations': '同一张采购单不能重复选择。'})
        values[pk] = number(row.get('amount'), 'amount', positive=True, places=2)
    total = sum(values.values(), ZERO)
    if total != inv.amount:
        raise ValidationError({'allocations': f'{label} 票面 {inv.amount:.2f}，各采购单合计 {total:.2f}，两边要相等。'})
    query = Entry.objects.filter(
        purchase_id__in=values,
        purchase__supplier_id=inv.partner_id,
        purchase__is_deleted=False,
        kind='payable',
        cancelled=False,
    )
    list(Project.objects.select_for_update().filter(pk__in=query.values('project_id')).order_by('pk'))
    entries = list(query.select_for_update(of=('self',)).select_related('purchase', 'project').order_by('pk'))
    if len(entries) != len(values):
        raise Conflict(f'{label} 的供应商是「{inv.partner.name}」，有采购单不是这家的，或应付已取消，请重新选择。')
    for entry in entries:
        if entry.purchase.status in {'draft', 'submitted', 'cancelled'}:
            raise Conflict(f'{entry.purchase.code} 还没有批准，不能关联发票。')
        _check_single_input(entry.purchase, entry, values[entry.purchase_id], previous=inv)
    projects = {entry.project_id for entry in entries}
    had_link = inv.purchase_id or inv.entry_id
    if inv.project_id and not had_link and inv.project_id not in projects:
        raise ValidationError({'allocations': f'{label} 登记时选的项目不在这几张采购单里，请核对。'})
    if inv.document_id and inv.document.project_id not in projects:
        raise ValidationError({'document': '发票附件所在的项目不在这几张采购单里，请核对。'})
    return {entry.pk: values[entry.purchase_id] for entry in entries}


def purchase_options(user, invoice_id):
    """这张进项票可以关联的采购单：同一供应商、已批准的，没收完票的排前面。"""
    require_role(user, FINANCE)
    inv = get_object_or_404(Invoice.objects.select_related('partner'), pk=invoice_id, direction='input')
    from .monthly import invoiced_totals

    orders = list(
        PurchaseOrder.objects.filter(supplier=inv.partner_id, entry__isnull=False, entry__cancelled=False)
        .exclude(status__in=['draft', 'submitted', 'cancelled'])
        .select_related('entry', 'project')
        .order_by('-order_date', '-pk')
    )
    invoiced = invoiced_totals(order.pk for order in orders)
    rows = []
    for order in orders:
        amount = order.entry.amount - order.entry.credit_amount
        own = inv.amount if order.pk == inv.purchase_id and not inv.void_reason else ZERO
        rows.append(
            {
                'id': order.pk,
                'code': order.code,
                'original_po': order.original_po,
                'project_code': order.project.code,
                'project_name': order.project.name,
                'order_date': order.order_date.isoformat(),
                'amount': f'{amount:.2f}',
                'uninvoiced': f'{max(ZERO, amount - invoiced.get(order.pk, ZERO) + own):.2f}',
                'linked': order.pk == inv.purchase_id,
            }
        )
    rows.sort(key=lambda row: (not row['linked'], row['uninvoiced'] == '0.00'))
    return {'results': rows}


def create_invoice(actor, key, data, *, imported=False):
    """登记销项开票或进项收票（仅财务/管理员）。"""
    fields(
        data,
        {
            'direction',
            'invoice_type',
            'invoice_number',
            'original_po',
            'allocations',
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
        sale, purchase, entry, project, partner = _resolve_links(direction, data)
        if ('allocations' in data) != ('original_po' in data):
            raise ValidationError({'allocations': '合并收票请同时填写原 PO 与分配明细。'})
        plan = _allocation_plan(data, amount, partner) if 'allocations' in data else {}
        if purchase:
            if partner.pk != purchase.supplier_id:
                raise Conflict('收票供应商与采购单不一致。')
            _check_single_input(purchase, entry, amount)

        # 没有指定采购单的进项发票，登记后按已对账金额自动关联；先锁项目再写发票，与对账的加锁顺序一致。
        waiting = direction == Invoice.Direction.INPUT and not (purchase or entry or plan)
        if waiting:
            from .monthly import lock_projects

            lock_projects(partner.pk)

        document = None
        if data.get('document') not in (None, ''):
            document = lookup(Document, data['document'], 'document')
            _check_document(document, project)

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
        if direction == 'input' and invoice_claims.full(invoice_number):
            invoice_claims.lock([invoice_number])
            if not waiting and invoice_claims.holds([inv]):
                raise Conflict('此票号已有报销记录，请先核对原件，避免重复归单。')
        if imported and (purchase or sale):
            # 税务文件可能在预览时已按金额填入单号。正式导入时仍须检查原始凭证。
            hint = invoice_funds.index(user, [inv]).get(inv.pk, {})
            if hold := invoice_funds.hold_reason(hint, {'target': (purchase or sale).pk}):
                raise Conflict(hold)
        for entry_id, allocated in plan.items():
            save(InvoiceAllocation(invoice=inv, entry_id=entry_id, amount=allocated), user)
        audit(
            user,
            'invoice.create',
            inv,
            direction=direction,
            invoice_number=invoice_number,
            amount=str(amount),
            tax_amount=str(tax_amount),
            partner=partner.name,
            allocations={str(pk): str(value) for pk, value in plan.items()},
        )
        if not waiting:
            return serialize_invoice(inv)
        if invoice_claims.holds([inv]):
            return {
                **serialize_invoice(inv),
                'auto_linked': '',
                'link_hint': '票号已有报销记录，已保留原票，暂不关联采购。',
            }
        matcher = Matcher()
        basis = _auto_link(user, inv, matcher)
        hint = '' if basis else matcher.why_not(partner, amount)
        return {**serialize_invoice(inv), 'auto_linked': basis, 'link_hint': hint}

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


def attach_document(actor, key, invoice_id, data):
    """为已登记的发票补挂或更换附件（发票扫描件 / PDF）；原附件仍保留在项目附件中，审计记录前后附件。"""
    fields(data, {'document'})
    inv_id = identity(invoice_id, 'invoice')
    document_id = identity(data.get('document'), 'document')

    def execute(user):
        inv = get_object_or_404(Invoice.objects.select_for_update(of=('self',)).select_related('project'), pk=inv_id)
        if inv.void_reason:
            raise Conflict('已作废的发票不能再挂附件。')
        document = lookup(Document, document_id, 'document')
        _check_document(document, inv.project)
        if inv.document_id == document.pk:
            return serialize_invoice(inv)
        previous = inv.document_id
        inv.document = document
        save(inv, user)
        audit(
            user,
            'invoice.attach',
            inv,
            invoice_number=inv.invoice_number,
            document=document.pk,
            previous_document=previous,
            filename=document.original_name,
        )
        return serialize_invoice(inv)

    return perform(
        actor=actor,
        key=key,
        operation='invoice.attach',
        payload={'invoice': inv_id, 'document': document_id},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def _kind(inv):
    """标准采购员、非标采购员登记的票只能是他那一类的。"""
    return buy_kinds.limited(inv.created_by) if inv.created_by_id else None


def expense_sources():
    # 旧版长备注可能截断标记，保留不可编辑的历史审计作为第二条依据。
    return {
        int(resource[8:]): detail.get('company_expense')
        for resource, detail in AuditLog.objects.filter(
            operation='invoice.to_company_expense', resource__startswith='invoice:'
        ).values_list('resource', 'detail')
        if resource[8:].isdigit()
    }


def waiting_invoices(*, sources=None, paid=None):
    sources = expense_sources() if sources is None else sources
    paid = invoice_claims.paid_review(sources) if paid is None else paid
    return Invoice.objects.filter(
        void_reason='', sale=None, purchase=None, entry=None, allocations__isnull=True
    ).exclude(Q(note__contains='[已转公司费用') | Q(pk__in=sources) | Q(pk__in=paid))


def waiting_rows(**kwargs):
    return list(waiting_invoices(**kwargs).select_related('partner', 'created_by').order_by('invoice_date', 'pk'))


def invoice_evidence(inv, plan):
    # 票号/原件/来源/归属变动后，原预览失效。此摘要不代替原业务权限和额度校验。
    evidence = [
        inv.pk,
        inv.direction,
        inv.invoice_number,
        inv.invoice_date,
        inv.amount,
        inv.tax_amount,
        inv.partner_id,
        inv.partner.name,
        inv.project_id,
        inv.document_id,
        inv.note,
        inv.updated_at,
        _kind(inv),
        plan,
    ]
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()


def suggested_link(row):
    link = {'invoice': row['invoice'], 'preview': row['preview']}
    if row.get('allocations'):
        link['allocations'] = row['allocations']
    else:
        link['sale' if row['direction'] == 'output' else 'purchase'] = row['target']
        if row.get('entry'):
            link['entry'] = row['entry']
    return link


def allocation_labels(facts):
    ids = {part['purchase'] for row in facts for part in row.get('allocations') or []}
    codes = {
        order.pk: f'{order.code} · {order.project.code}'
        for order in PurchaseOrder.objects.filter(pk__in=ids).select_related('project')
    }
    for row in facts:
        if row.get('allocations'):
            row['parts'] = [
                f'{codes.get(part["purchase"], "待核对")} · ¥{part["amount"]}' for part in row['allocations']
            ]


def locked_through():
    from apps.core.models import Company

    return Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()


def diagnose_unmatched(rows, unmatched, cutoff):
    if not unmatched:
        return
    by_id = {r['invoice']: r for r in unmatched}
    pending = [inv for inv in rows if inv.pk in by_id]
    matcher = Matcher()
    matcher.prepare_inputs({inv.partner_id for inv in pending if inv.direction == 'input'})
    for inv in pending:
        row = by_id[inv.pk]
        row.update(matcher.diagnose(inv, _kind(inv), cutoff))
        if cutoff and inv.invoice_date <= cutoff:
            continue
        hint = row.get('funds', {})
        if hint.get('claim'):
            row.update(category='报销票号待核', action_hint='核对报销状态和原始票据，勿重复归单。')
        elif hint.get('has_expense'):
            row.update(category='已有费用待核', action_hint='请先核对原费用和银行分配，不要再次转费用。')
        elif hint.get('distributions'):
            row.update(
                category='流水分配待核', action_hint='请对照流水分配、原单和已有发票。确认实际归属后再手工关联原票。'
            )

    gaps = [row for row in unmatched if row.get('missing_pos')]
    if gaps:
        _purchase_status(gaps)


def _purchase_status(rows):
    # 仅在同供应商下核对原号，不泄露其他单位单据，也不把近似单号当成补录依据。
    states = {}
    wanted = {(r['partner'], code) for r in rows for code in r['missing_pos']}
    labels = {'draft': '草稿', 'submitted': '待批准', 'cancelled': '已取消'}
    orders = PurchaseOrder.objects.filter(supplier_id__in={pk for pk, _ in wanted})
    for partner, code, source, status in orders.values_list('supplier_id', 'code', 'source_po', 'status'):
        for ref in (code, source):
            key = partner, (ref or '').upper()
            if key in wanted:
                states.setdefault(key, set()).add(labels.get(status, '请核对应付和原号'))
    for row in rows:
        row['po_status'] = {
            code: '、'.join(sorted(states.get((row['partner'], code), {'未找到同供应商原单'})))
            for code in row['missing_pos']
        }


def purchase_gaps(rows):
    groups = {}
    for row in rows:
        for code, status in row.get('po_status', {}).items():
            group = groups.setdefault(
                (row['partner'], code), {'supplier': row['partner_name'], 'code': code, 'status': status, 'numbers': []}
            )
            group['numbers'].append(row['invoice_number'])
    return sorted(groups.values(), key=lambda g: (-len(g['numbers']), g['supplier'], g['code']))


def _review_sheets(rows):
    sheets = []
    if any(row.get('funds', {}).get('distributions') for row in rows):
        sheets = [
            (
                '流水分配待核',
                [
                    '方向',
                    '往来单位',
                    '发票号码',
                    '银行流水编号',
                    '收付款编号',
                    '收付日期',
                    '原单号',
                    '项目编号',
                    '本笔核销金额',
                    '原款项已有发票',
                ],
                [
                    [
                        r['direction_label'],
                        r['partner_name'],
                        r['invoice_number'],
                        r['funds']['bank'],
                        part['payment'],
                        part['date'],
                        part['order'],
                        part['project'],
                        part['amount'],
                        '是' if part['has_invoice'] else '未见',
                    ]
                    for r in rows
                    for part in r.get('funds', {}).get('distributions', [])
                ],
                {8},
            )
        ]
    if gaps := purchase_gaps(rows):
        sheets.append(
            (
                '采购单号待查',
                ['供应商', '票面采购单号', '待核发票号码', '涉及票数', '原单状态', '核对提示'],
                [
                    [
                        g['supplier'],
                        g['code'],
                        '、'.join(g['numbers'][:400]) + ('…完整票号见主表' if len(g['numbers']) > 400 else ''),
                        len(g['numbers']),
                        g['status'],
                        '按原件核对，跨单发票可能列入多组，请勿重复建单、开票或付款。',
                    ]
                    for g in gaps
                ],
                {3},
            )
        )
    return sheets


def review_sheet(user, file_format):
    """重新计算，不采用浏览器传入的票号、金额或模型回复。"""
    rows = match_suggestions(user)['unmatched']
    return tabular.document(
        'invoice-review',
        [
            '方向',
            '开票日期',
            '发票号码',
            '往来单位',
            '含税金额',
            '待核原因',
            '候选单据数',
            '单票可用上限',
            '差额',
            '处理建议',
            '匹配说明',
            '流水核对（同户名同方向同额，仅供参考）',
            '流水编号',
            '流水日期',
            '相差天数',
            '流水剩余金额',
            '票号对应的收付款编号',
            '流水已分配至收付款金额',
            '流水分配笔数',
            '待查采购单号',
            '票面采购账期',
            '相关月度对账单编号',
        ],
        [
            [
                r[k]
                for k in (
                    'direction_label',
                    'invoice_date',
                    'invoice_number',
                    'partner_name',
                    'amount',
                    'category',
                    'orders',
                    'available',
                    'gap',
                    'action_hint',
                    'reason',
                )
            ]
            + [
                r.get('funds', {}).get(key, '')
                for key in ('label', 'bank', 'bank_date', 'days', 'remaining', 'payment', 'applied')
            ]
            + [
                len(r.get('funds', {}).get('distributions', [])) or '',
                '、'.join(r.get('missing_pos', [])),
                r.get('billing_month', ''),
                r.get('statement') or '',
            ]
            for r in rows
        ],
        file_format,
        numeric={4, 6, 7, 8, 14, 15, 17, 18},
        extra_sheets=_review_sheets(rows) if file_format == 'xlsx' else [],
        text_columns=('C',),
        sheet_name='发票待核清单',
    )


def match_suggestions(user, *, waiting=None, checked=None, billing=None, include_review=True, settled=False):
    """未关联单据的有效发票及自动匹配结果；只读，由财务核对后提交关联。"""
    require_role(user, FINANCE)
    matcher, results, unmatched = Matcher(), [], []
    sources = expense_sources() if include_review else None
    issues = []
    paid = invoice_claims.paid_review(sources, issues=issues) if include_review else None
    rows = waiting if waiting is not None else waiting_rows(sources=sources, paid=paid)
    evidence = invoice_funds.index(user, rows)
    cutoff = locked_through()
    matcher.prepare_inputs({row.partner_id for row in rows if row.direction == 'input'}, checked, billing)
    for inv in rows:
        row = {
            'invoice': inv.pk,
            'direction': inv.direction,
            'direction_label': DIRECTION_LABELS[inv.direction],
            'invoice_number': inv.invoice_number,
            'invoice_date': str(inv.invoice_date),
            'partner_name': inv.partner.name,
            'amount': f'{inv.amount:.2f}',
        }
        if cutoff and inv.invoice_date <= cutoff:
            unmatched.append({**row, 'reason': '发票日期已锁账，请核对所属期间。'})
            continue
        hint = evidence.get(inv.pk, {})
        if hold := invoice_funds.hold_reason(hint, None):
            unmatched.append({**row, 'reason': hold})
            continue
        found = matcher.from_ledger(inv, _kind(inv), hint if settled else {})
        if hold := invoice_funds.hold_reason(hint, found):
            unmatched.append({**row, 'reason': hold})
        elif found:
            results.append({**row, **found, 'preview': invoice_evidence(inv, found)})
        else:
            incoming = inv.direction == Invoice.Direction.INPUT
            unmatched.append(
                {**row, 'reason': matcher.why_not(inv.partner, inv.amount) if incoming else matcher.blocked}
            )
    invoice_funds.annotate(results, evidence)
    invoice_funds.annotate(unmatched, evidence)
    allocation_labels(results)
    if not include_review:
        return {'results': results, 'unmatched': unmatched}
    diagnose_unmatched(rows, unmatched, cutoff)
    converted = Invoice.objects.filter(Q(pk__in=sources) | Q(note__contains='[已转公司费用')).select_related('partner')
    converted = converted.prefetch_related('allocations')
    review = [
        {
            'invoice': inv.pk,
            'invoice_number': inv.invoice_number,
            'partner_name': inv.partner.name,
            'invoice_date': str(inv.invoice_date),
            'amount': str(inv.amount),
            'expense': sources.get(inv.pk),
            'void': bool(inv.void_reason),
            'also_linked': bool(inv.entry_id or inv.purchase_id or inv.sale_id or inv.allocations.exists()),
        }
        for inv in converted.order_by('-invoice_date', '-pk')
    ]
    return {
        'results': results,
        'unmatched': unmatched,
        'expense_review': review,
        'claim_review': list(paid.values()),
        'claim_issues': issues,
    }


def _link(user, inv, row, **detail):
    """把一张发票挂到销售单 / 采购单，或分到几张采购单；调用方负责加锁和事务。"""
    label = f'发票 {inv.invoice_number}'
    if (
        '[已转公司费用' in inv.note
        or AuditLog.objects.filter(operation='invoice.to_company_expense', resource=f'invoice:{inv.pk}').exists()
    ):
        raise Conflict(f'{label} 已转公司费用，请先核实原凭证，不能再次关联。')
    if inv.void_reason:
        raise Conflict(f'{label} 已作废，不能关联单据。')
    if inv.allocations.exists():
        raise Conflict(f'{label} 已分到几张采购单，不能直接更换；分错了请作废后重新登记。')
    before = {
        'sale': inv.sale_id,
        'purchase': inv.purchase_id,
        'entry': inv.entry_id,
        'project': inv.project_id,
    }
    if 'allocations' in row:
        shares = _purchase_shares(inv, row['allocations'])
        inv.purchase = inv.entry = inv.project = None
        save(inv, user)
        for entry_id, amount in shares.items():
            save(InvoiceAllocation(invoice=inv, entry_id=entry_id, amount=amount), user)
        audit(
            user,
            'invoice.link',
            inv,
            invoice_number=inv.invoice_number,
            before=before,
            allocations={str(pk): str(value) for pk, value in shares.items()},
            **detail,
        )
        return
    target = 'sale' if inv.direction == Invoice.Direction.OUTPUT else 'purchase'
    if row.get(target) in (None, ''):
        raise ValidationError({target: f'{label} 请选择要关联的{"销售单" if target == "sale" else "采购单"}。'})
    had_link = inv.sale_id or inv.purchase_id or inv.entry_id
    # 首次关联时保留登记时选的项目作校验；更换单据时项目随新单据走。
    keep = {'project': inv.project_id} if inv.project_id and not had_link else {}
    sale, purchase, entry, project, _ = _resolve_links(
        inv.direction,
        {
            **{name: value for name, value in row.items() if name != 'invoice'},
            'partner': inv.partner_id,
            **keep,
        },
    )
    owner = sale.customer_id if target == 'sale' else purchase.supplier_id
    if owner != inv.partner_id:
        raise ValidationError({target: f'{label} 的往来单位是「{inv.partner.name}」，与所选单据不一致。'})
    if purchase:
        _check_single_input(purchase, entry, inv.amount, previous=inv)
    if inv.document_id:
        _check_document(inv.document, project)
    inv.sale, inv.purchase, inv.entry, inv.project = sale, purchase, entry, project
    save(inv, user)
    audit(
        user,
        'invoice.link',
        inv,
        invoice_number=inv.invoice_number,
        before=before,
        sale=inv.sale_id,
        purchase=inv.purchase_id,
        entry=inv.entry_id,
        project=inv.project_id,
        **detail,
    )


def _unlinked_input():
    return waiting_invoices().filter(direction=Invoice.Direction.INPUT).select_related('partner', 'project', 'document')


def _auto_link(user, inv, matcher, *, limits=None, guards=None):
    """对得上就关联采购单，返回依据；对不上或不合规则的留给人，不影响登记和对账本身。"""
    found = matcher.suggest(inv.direction, inv.partner, inv.note, inv.amount, inv.project_id, _kind(inv))
    if not found:
        return ''
    if guards is None:
        guards = invoice_funds.link_guards([inv])
    if invoice_funds.hold_reason(guards.get(inv.pk, {}), found):
        matcher.cache.clear()
        matcher.blocked = '原票已有其他关联依据，请财务核对原件。'
        return ''
    parts = found.get('allocations')
    row = {'allocations': parts} if parts else {'purchase': found['target']}
    amounts = {part['purchase']: Decimal(part['amount']) for part in parts} if parts else {found['target']: inv.amount}
    if limits is not None and any(value > limits.get(pk, ZERO) for pk, value in amounts.items()):
        # 建议已占用本轮候选余额。超出本批复核范围时整票跳过，不拆成另一张建议。
        matcher.cache.clear()
        return ''
    before = inv.purchase, inv.entry, inv.project
    try:
        with transaction.atomic():
            _link(user, inv, {'invoice': inv.pk, **row}, automatic=found['basis'])
    except (Conflict, ValidationError):
        inv.purchase, inv.entry, inv.project = before
        matcher.cache.clear()
        return ''
    if limits is not None:
        for pk, value in amounts.items():
            limits[pk] -= value
    return f'{found["target_code"]}（{found["basis"]}）'


def link_waiting(user, supplier, month, purchases):
    """采购完成对账后，把这家供应商先到的、还没关联的发票挂到采购单；返回关联的张数。调用前须已锁定相关项目。"""
    from .monthly import confirmed_uninvoiced

    # exists() 会改写投影，导致 PostgreSQL 把锁扩到可空的分摊关联。直接按序锁定发票并复用结果。
    rows = list(
        _unlinked_input().filter(partner_id=supplier).select_for_update(of=('self',)).order_by('invoice_date', 'pk')
    )
    if not rows:
        return 0
    approved = confirmed_uninvoiced(supplier)
    limits = {
        pk: value for period, shares in approved if period == month for pk, value in shares.items() if pk in purchases
    }
    if not limits:
        return 0
    matcher = Matcher()
    matcher.prepare_inputs({supplier}, {supplier: approved})
    guards = invoice_funds.link_guards(rows)
    return sum(bool(_auto_link(user, inv, matcher, limits=limits, guards=guards)) for inv in rows)


def lock_invoice_sources(ids, links):
    # 工作台、台账与聊天共用锁序，交错选择多张票时也按主键排序。
    # 一次可能核对多个供应商，而不同供应商可能共用项目，须按全批项目主键统一加锁。
    suppliers = Invoice.objects.filter(pk__in=ids, direction=Invoice.Direction.INPUT).values('partner_id')
    projects = PurchaseOrder.objects.filter(supplier_id__in=suppliers).values('project_id')
    list(Project.objects.filter(pk__in=projects).select_for_update().order_by('pk'))
    sales = {identity(row['sale'], 'sale') for row in links if row.get('sale') not in (None, '')}
    list(SalesOrder.objects.select_for_update().filter(pk__in=sales).order_by('pk'))
    return {
        inv.pk: inv
        for inv in Invoice.objects.select_for_update(of=('self',))
        .select_related('partner', 'project', 'document', 'created_by')
        .filter(pk__in=ids)
        .order_by('pk')
    }


def link_invoices(actor, key, data, *, automatic=None, settled=False):
    """给已登记的发票补关联或更换销售单 / 采购单，任一张不合规则整批不保存。"""
    fields(data, {'links', 'only_unlinked'})
    links = data.get('links')
    if not isinstance(links, list) or not 1 <= len(links) <= 1000 or not all(isinstance(row, dict) for row in links):
        raise ValidationError({'links': '请选择 1 至 1000 张要关联的发票。'})
    for row in links:
        fields(row, {'invoice', 'sale', 'purchase', 'entry', 'allocations', 'preview'})
        if 'allocations' in row and any(row.get(name) for name in ('sale', 'purchase', 'entry')):
            raise ValidationError({'allocations': '选了几张采购单时，不能再单独填写单据。'})
    ids = [identity(row.get('invoice'), 'invoice') for row in links]
    if len(set(ids)) != len(ids):
        raise ValidationError({'links': '同一张发票不能重复提交。'})

    def execute(user):
        found = lock_invoice_sources(ids, links)
        if invoice_claims.holds([inv for inv in found.values() if invoice_claims.full(inv.invoice_number)]):
            raise Conflict('此票号已有报销记录，请先核对原件，避免重复归单。')
        if any('preview' in row for row in links):
            if not data.get('only_unlinked') or not all('preview' in row for row in links):
                raise ValidationError('请按同一次预览选择未关联发票。')
            # 锁定销售单后按原预览顺序逐张重算，不能依赖已取消勾选的前一张票来占用额度。
            selected = [found[pk] for pk in ids if pk in found]
            fresh_rows = match_suggestions(user, waiting=selected, include_review=False, settled=settled)['results']
            if links != [suggested_link(row) for row in fresh_rows]:
                raise Conflict('发票、合同或分摊依据已变化，请刷新后重新核对。')
        automatic_evidence = invoice_funds.index(user, found.values()) if automatic is not None else {}
        for pk, row in zip(ids, links, strict=True):
            inv = found.get(pk)
            if inv is None:
                raise ValidationError({'links': '有发票已不存在，请刷新后重试。'})
            if automatic is not None:
                # 自动规则在预览之后仍可能遇到新 PO、改备注或撤销对账。额度充足不能证明原匹配仍然唯一。
                fresh = Matcher().suggest(inv.direction, inv.partner, inv.note, inv.amount, inv.project_id, _kind(inv))
                if (
                    not fresh
                    or invoice_funds.hold_reason(automatic_evidence.get(pk, {}), fresh)
                    or automatic.get('preview') != invoice_evidence(inv, fresh)
                    or any(
                        fresh.get(field) != automatic.get(field)
                        for field in ('target', 'entry', 'allocations', 'basis')
                    )
                    or inv.direction != 'input'
                    or f'{inv.amount:.2f}' != automatic['amount']
                    or inv.pk != automatic['invoice']
                ):
                    raise Conflict('发票或匹配依据已变化，请重新核对。')
            if data.get('only_unlinked') or automatic is not None:
                if inv.entry_id or inv.purchase_id or inv.sale_id or inv.allocations.exists():
                    raise Conflict('发票归属已变化，请刷新后重新核对。')
                if inv.direction == 'output':
                    sale = identity(row.get('sale'), 'sale')
                    parts = [{'purchase': sale, 'amount': inv.amount}]
                elif 'allocations' in row:
                    parts = row['allocations']
                    if not isinstance(parts, list):
                        raise ValidationError('分摊明细无效。')
                else:
                    parts = [{'purchase': identity(row.get('purchase'), 'purchase'), 'amount': inv.amount}]
                limits = Matcher().balances(inv.direction, inv.partner, inv.project_id, _kind(inv))
                for part in parts:
                    if not isinstance(part, dict) or not isinstance(part.get('purchase'), int):
                        raise ValidationError('关联目标无效。')
                    try:
                        amount = Decimal(str(part.get('amount')))
                    except ArithmeticError:
                        raise ValidationError('分摊金额无效。') from None
                    if not amount.is_finite() or amount <= 0 or amount > limits.get(part['purchase'], ZERO):
                        raise Conflict('候选单据或可开收票额度已变化，请重新核对。')
            _link(user, inv, row, **({'automatic': automatic['basis']} if automatic else {}))
        return {'count': len(ids)}

    return perform(
        actor=actor,
        key=key,
        operation='invoice.link',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
