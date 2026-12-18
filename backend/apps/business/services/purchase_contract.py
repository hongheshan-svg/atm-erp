"""Printable purchase agreement projected from the current order, without a second ledger."""

import hashlib
import json
from decimal import Decimal, InvalidOperation

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import F, OuterRef, Subquery
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.models import AuditLog, CodeRule, Company
from apps.core.permissions import MONEY_READERS, PURCHASERS, require_project, require_role

from ..models import Document, Entry, PurchaseContractVersion, PurchaseLine, PurchaseOrder
from .common import ZERO, audit, event_date, fields, lookup, price_text, rounded, save, state, text
from .contract_clauses import TEMPLATE_VERSION, clauses
from .supply import purchase_action, require_draft_owner, total

# 采购可按单改写的合同信息及长度上限；留空即恢复默认（项目编号、公司与供应商资料），不回写这些资料。
CONTRACT_FIELDS = {
    'project_code': 100,
    'buyer_name': 150,
    'buyer_address': 250,
    'buyer_contact': 80,
    'buyer_phone': 50,
    'supplier_contact': 80,
    'supplier_phone': 50,
}


def preview(actor, purchase):
    require_role(actor, MONEY_READERS | PURCHASERS)
    require_project(actor, purchase.project, MONEY_READERS | PURCHASERS)
    company = Company.objects.first()
    supplier = purchase.supplier
    custom = purchase.contract_info or {}
    lines = list(purchase.lines.all())
    cancelled = sum(
        (
            rounded(line.quantity * line.unit_price)
            - rounded((line.quantity - line.cancelled_quantity) * line.unit_price)
            for line in lines
        ),
        ZERO,
    )
    effective_total = sum(
        (rounded((line.quantity - line.cancelled_quantity) * line.unit_price) for line in lines),
        ZERO,
    )
    return {
        'template_version': TEMPLATE_VERSION,
        'clauses': clauses(purchase.warranty_months),
        'warranty_months': purchase.warranty_months,
        'id': purchase.pk,
        'code': purchase.code,
        **({'original_po': purchase.source_po} if purchase.source_po else {}),
        'status': purchase.status,
        'status_label': purchase.get_status_display(),
        'draft': purchase.status in {'draft', 'submitted'},
        'date': purchase.order_date,
        'updated_at': purchase.updated_at,
        'project': purchase.project.name,
        'project_code': custom.get('project_code') or purchase.project.code,
        'buyer': {
            'name': custom.get('buyer_name') or (company.name if company else ''),
            'address': custom.get('buyer_address') or (company.address if company else ''),
            'contact': custom.get('buyer_contact', ''),
            'phone': custom.get('buyer_phone') or (company.phone if company else ''),
            'tax_id': company.tax_id if company else '',
            'bank_name': company.bank_name if company else '',
            'bank_account': company.bank_account if company else '',
        },
        'supplier': {
            'name': supplier.name,
            'address': supplier.address,
            'contact': custom.get('supplier_contact') or supplier.contact,
            'phone': custom.get('supplier_phone') or supplier.phone,
            'tax_id': supplier.tax_id,
            'bank_name': supplier.bank_name,
            'bank_account': supplier.bank_account,
        },
        'due_date': purchase.due_date,
        'payment_term': purchase.payment_term,
        'payment_days': purchase.payment_days,
        'payment_due_date': purchase.payment_due_date or purchase.due_date
        if purchase.payment_term == 'manual'
        else None,
        'note': purchase.note,
        'total': str(total(purchase)),
        'cancelled_amount': str(cancelled),
        'effective_total': str(effective_total),
        'lines': [
            {
                'number': index,
                'code': line.item.code,
                'name': line.item.name,
                'specification': line.item.specification,
                'drawing_number': line.item.drawing_number,
                'drawing_revision': line.item.drawing_revision,
                'product_category': line.item.product_category,
                'brand': line.item.brand,
                'unit': line.item.unit,
                'quantity': str(line.quantity),
                'effective_quantity': str(line.quantity - line.cancelled_quantity),
                'unit_price': price_text(line.unit_price),
                'amount': str(rounded(line.quantity * line.unit_price)),
                'effective_amount': str(rounded((line.quantity - line.cancelled_quantity) * line.unit_price)),
                'due_date': line.due_date or purchase.due_date,
                'cancelled_quantity': str(line.cancelled_quantity),
            }
            for index, line in enumerate(lines, 1)
        ],
    }


def amount(value):
    try:
        return Decimal(str(value or '0'))
    except InvalidOperation:
        return Decimal('0')


def plain(value):
    return format(amount(value).normalize(), 'f')


def by_item(snapshot):
    """按物料编码汇总合同明细：同一物料分在多个 BOM 单元时合在一起比较，明细顺序变化不算合同变化。"""
    result = {}
    for line in snapshot.get('lines', []):
        row = result.setdefault(
            line['code'],
            {**line, 'effective': Decimal('0'), 'prices': [], 'due_dates': []},
        )
        row['effective'] += amount(line['quantity']) - amount(line.get('cancelled_quantity'))
        price = price_text(amount(line['unit_price']))
        for key, value in (('prices', price), ('due_dates', str(line.get('due_date') or '—'))):
            if value not in row[key]:
                row[key].append(value)
    return result


def contract_changes(archived, current):
    """归档版本到当前采购资料的合同实质变化：各物料（含图档版本）的有效数量（扣除取消）、单价、交期，
    以及合同编号、下单日期、整单交期、付款条件和甲方名称。收货进度、状态和双方联系方式不算合同变化。返回逐条中文说明，空列表表示一致。
    """
    changes = [
        f'{label} {archived.get(field) or "—"} → {current.get(field) or "—"}'
        for field, label in (('code', '合同编号'), ('date', '下单日期'))
        if str(archived.get(field) or '') != str(current.get(field) or '')
    ]
    old, new = by_item(archived), by_item(current)

    def name(line):
        return f'{line["code"]}（{line["drawing_revision"]} 版）' if line.get('drawing_revision') else line['code']

    def count(line, value):
        return f'{plain(value)} {line["unit"]}'.strip()

    for code in [*old, *(code for code in new if code not in old)]:
        before, after = old.get(code), new.get(code)
        if before is None:
            changes.append(
                f'新增 {name(after)} {after["name"]} {count(after, after["effective"])}，单价 {"/".join(after["prices"])}'
            )
            continue
        if after is None:
            changes.append(f'{name(before)} 已不在采购单')
            continue
        if before['effective'] != after['effective']:
            changes.append(f'{name(after)} 数量 {plain(before["effective"])} → {plain(after["effective"])}')
        if before['prices'] != after['prices']:
            changes.append(f'{name(after)} 单价 {"/".join(before["prices"])} → {"/".join(after["prices"])}')
        if before['due_dates'] != after['due_dates']:
            changes.append(f'{name(after)} 交期 {"/".join(before["due_dates"])} → {"/".join(after["due_dates"])}')
    if str(archived.get('due_date') or '') != str(current.get('due_date') or ''):
        changes.append(f'整单交期 {archived.get("due_date") or "—"} → {current.get("due_date") or "—"}')
    terms = ('payment_term', 'payment_days', 'payment_due_date')
    if any(str(archived.get(field) or '') != str(current.get(field) or '') for field in terms):
        changes.append('付款条件已变化')
    buyer_before, buyer_after = ((data.get('buyer') or {}).get('name') or '' for data in (archived, current))
    if buyer_before != buyer_after:
        changes.append(f'甲方名称 {buyer_before or "—"} → {buyer_after or "—"}')
    return changes


def stale_contracts(actor, queryset):
    """换版改单确认或取消余量后合同内容已变化、还没归档新版本的采购单 ID（工作台提醒采购重签）。"""
    archived = PurchaseContractVersion.objects.filter(purchase=OuterRef('purchase_id')).order_by('-version')
    candidates = (
        PurchaseLine.objects.filter(
            purchase__in=queryset,
            revision_role='converted',
            revision_pending=False,
        )
        .annotate(archived_at=Subquery(archived.values('created_at')[:1]))
        .filter(archived_at__isnull=False, updated_at__gt=F('archived_at'))
        .values_list('purchase_id', flat=True)
        .distinct()
    )
    result = []
    for purchase in queryset.filter(pk__in=list(candidates)).select_related('project', 'supplier'):
        saved = purchase.contract_versions.order_by('-version').first()
        if saved and contract_changes(saved.snapshot, preview(actor, purchase)):
            result.append(purchase.pk)
    return result


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(data, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def contact_default(actor):
    """本人最近一次在合同上填写的甲方联系人和电话：下一张合同打开修改时带出，免得每单重填。"""
    latest = (
        PurchaseOrder.objects.filter(created_by=actor)
        .filter(contract_info__has_any_keys=['buyer_contact', 'buyer_phone'])
        .order_by('-updated_at')
        .values_list('contract_info', flat=True)
        .first()
        or {}
    )
    return {'contact': latest.get('buyer_contact', ''), 'phone': latest.get('buyer_phone', '')}


def change_code(user, purchase, value):
    """改用原合同号：不能与其他采购单（含已删除）重复，也不能重用别的采购单改掉的旧号，以免与已打印的合同混淆。"""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError({'code': '请填写合同号。'})
    value = value.strip()
    if value == purchase.code:
        return
    if purchase.source_po:
        raise ValidationError({'code': '本单已关联跨项目原 PO，须保留原号及项目分单编号。'})
    code = CodeRule.generate_code('purchase', custom=value)
    if (
        AuditLog.objects.filter(operation='purchase.contract_info', detail__before__code=code)
        .exclude(resource=f'purchaseorder:{purchase.pk}')
        .exists()
    ):
        raise ValidationError({'code': '该合同号曾被其他采购单使用后改掉，为避免与已打印合同混淆，不能再用。'})
    # 应付款项的名称里写有采购单号，一并更新；改过名称的款项保持原样。
    for entry in Entry.objects.select_for_update().filter(purchase=purchase, title=f'采购 {purchase.code}'):
        entry.title = f'采购 {code}'
        save(entry, user)
    purchase.code = code


def update_info(actor, key, purchase_id, data):
    """改写本单的合同号、下单日期，以及合同上的项目号、甲方信息和乙方联系方式；已归档版本不变。

    合同号就是采购单号：其他单据按关联实时显示，改后各处同步为新号。
    """

    def execute(user, purchase):
        fields(data, {'code', 'order_date', *CONTRACT_FIELDS})
        state(purchase, {'draft', 'submitted', 'approved', 'partial', 'received'})
        if purchase.status in {'draft', 'submitted'}:
            require_draft_owner(user, purchase)
        old = {'code': purchase.code, 'order_date': str(purchase.order_date)}
        if 'code' in data:
            change_code(user, purchase, data['code'])
        if 'order_date' in data:
            purchase.order_date = event_date(data, 'order_date')
        before = purchase.contract_info or {}
        values = {
            name: text(data, name, default=before.get(name, ''), maximum=maximum)
            for name, maximum in CONTRACT_FIELDS.items()
        }
        company = Company.objects.first()
        defaults = {
            'project_code': purchase.project.code,
            'buyer_name': company.name if company else '',
            'buyer_address': company.address if company else '',
            'buyer_phone': company.phone if company else '',
            'supplier_contact': purchase.supplier.contact,
            'supplier_phone': purchase.supplier.phone,
        }
        # 与默认值相同的不另存，公司或供应商资料以后更新时合同照常跟随。
        purchase.contract_info = {
            name: value for name, value in values.items() if value and value != defaults.get(name)
        }
        save(purchase, user)
        new = {'code': purchase.code, 'order_date': str(purchase.order_date)}
        changed = [name for name in old if old[name] != new[name]]
        return audit(
            user,
            'purchase.contract_info',
            purchase,
            before={**before, **{name: old[name] for name in changed}},
            after={**purchase.contract_info, **{name: new[name] for name in changed}},
        )

    return purchase_action(actor, key, 'purchase.contract_info', purchase_id, data, PURCHASERS, execute)


def archive(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'expected_snapshot', 'document', 'delivery_address', 'reason', 'confirmed'})
        state(purchase, {'approved', 'partial', 'received'})
        current = preview(user, purchase)
        if data.get('expected_snapshot') != fingerprint(current):
            raise Conflict('采购或主体资料已变化，请刷新合同后重新确认签署版本。')
        if data.get('confirmed') is not True:
            raise ValidationError({'confirmed': '请确认上传的签署文件与当前完整合同、明细及条款一致。'})
        for party in ('buyer', 'supplier'):
            if not all(current[party].get(field, '').strip() for field in ('name', 'address', 'phone')):
                raise ValidationError('归档前请补齐双方名称、地址、电话，并重新核对合同。')
        doc = lookup(Document, data.get('document'), 'document', purchase=purchase, category='contract')
        current['delivery_address'] = text(data, 'delivery_address', maximum=250)
        latest = purchase.contract_versions.order_by('-version').first()
        version = save(
            PurchaseContractVersion(
                purchase=purchase,
                version=latest.version + 1 if latest else 1,
                snapshot=json.loads(json.dumps(current, cls=DjangoJSONEncoder)),
                document=doc,
                reason=text(data, 'reason', default='') or '归档采购合同',
            ),
            user,
        )
        return audit(
            user,
            'purchase.contract_archive',
            version,
            purchase=purchase.pk,
            version=version.version,
            document=doc.pk,
            sha256=doc.sha256,
            reason=version.reason,
        )

    return purchase_action(actor, key, 'purchase.contract_archive', purchase_id, data, PURCHASERS, execute)
