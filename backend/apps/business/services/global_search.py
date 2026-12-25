"""全局统一检索（Cmd/Ctrl+K）：严格按岗位数据范围并行检索项目、销售、采购、物料/图号与往来单位。"""

from django.db.models import Q

from apps.core.permissions import (
    ALL_ROLES,
    CUSTOMER_READERS,
    OPERATION_ROLES,
    PURCHASE_READERS,
    SALES_READERS,
    SUPPLIER_READERS,
    has_role,
    partners_for,
    projects_for,
    require_role,
    sales_for,
)

from ..models import Item, Partner, Project, PurchaseOrder, SalesOrder
from . import buy_kinds
from .deletions import visible_rows


def search(user, raw_query, *, limit=6):
    require_role(user, ALL_ROLES)
    q = str(raw_query or '').strip()[:100]
    if not q:
        return {'query': '', 'groups': []}
    groups = []

    if has_role(user, OPERATION_ROLES):
        projects = (
            projects_for(user, Project.objects.filter(is_stock_pool=False))
            .select_related('customer')
            .filter(Q(code__icontains=q) | Q(name__icontains=q) | Q(customer__name__icontains=q))
            .order_by('-id')[:limit]
        )
        if projects:
            groups.append(
                {
                    'key': 'projects',
                    'label': '项目',
                    'items': [
                        {
                            'id': p.pk,
                            'code': p.code,
                            'title': p.name,
                            'subtitle': f'{p.customer_name or p.get_project_type_display()} · {p.get_status_display()}',
                            'route': f'/projects/{p.pk}',
                        }
                        for p in projects
                    ],
                }
            )

    if has_role(user, SALES_READERS):
        sales = (
            sales_for(user, SalesOrder.objects.select_related('customer'))
            .filter(
                Q(code__icontains=q)
                | Q(name__icontains=q)
                | Q(contract_number__icontains=q)
                | Q(customer__name__icontains=q)
            )
            .order_by('-id')[:limit]
        )
        if sales:
            groups.append(
                {
                    'key': 'sales',
                    'label': '销售单',
                    'items': [
                        {
                            'id': s.pk,
                            'code': s.code,
                            'title': s.name,
                            'subtitle': f'{s.customer.name} · {s.get_status_display()}',
                            'route': f'/sales?search={s.code}',
                        }
                        for s in sales
                    ],
                }
            )

    if has_role(user, PURCHASE_READERS):
        purchases = (
            buy_kinds.scope(
                user,
                PurchaseOrder.objects.filter(project__in=projects_for(user, Project.objects.all(), PURCHASE_READERS)),
            )
            .select_related('supplier', 'project')
            .filter(Q(code__icontains=q) | Q(supplier__name__icontains=q) | Q(project__code__icontains=q))
            .order_by('-id')[:limit]
        )
        if purchases:
            groups.append(
                {
                    'key': 'purchases',
                    'label': '采购单',
                    'items': [
                        {
                            'id': po.pk,
                            'code': po.code,
                            'title': f'{po.supplier.name} · {po.project.name}',
                            'subtitle': po.get_status_display(),
                            'route': f'/purchases?resource=purchases&focus={po.pk}',
                        }
                        for po in purchases
                    ],
                }
            )

    if has_role(user, OPERATION_ROLES):
        items = Item.objects.filter(
            Q(code__icontains=q)
            | Q(name__icontains=q)
            | Q(specification__icontains=q)
            | Q(drawing_number__icontains=q)
            | Q(brand__icontains=q)
        ).order_by('-is_active', '-id')[:limit]
        if items:
            groups.append(
                {
                    'key': 'items',
                    'label': '物料 / 图号',
                    'items': [
                        {
                            'id': it.pk,
                            'code': it.code,
                            'title': it.name,
                            'subtitle': ' · '.join(
                                x
                                for x in (it.drawing_number, it.drawing_revision, it.specification[:40], it.brand)
                                if x
                            ),
                            'route': f'/masterdata?section=items&search={it.code}',
                        }
                        for it in items
                    ],
                }
            )

    if has_role(user, CUSTOMER_READERS | SUPPLIER_READERS):
        partners_qs = partners_for(user, visible_rows(Partner.objects.all()))
        partners = partners_qs.filter(
            Q(code__icontains=q) | Q(name__icontains=q) | Q(contact__icontains=q) | Q(tax_id__icontains=q)
        ).order_by('-is_active', '-id')[:limit]
        if partners:
            groups.append(
                {
                    'key': 'partners',
                    'label': '客户 / 供应商',
                    'items': [
                        {
                            'id': p.pk,
                            'code': p.code,
                            'title': p.name,
                            'subtitle': f'{p.get_kind_display()} {p.contact}'.strip(),
                            'route': f'/masterdata?section=partners&search={p.code}',
                        }
                        for p in partners
                    ],
                }
            )

    return {'query': q, 'groups': groups}
