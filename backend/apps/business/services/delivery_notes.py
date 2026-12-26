"""客户送货单：由已登记的发货批次生成，带出客户与订单信息；销售、仓库可以改收货单位、收货人、电话和地址。

不含任何金额，也不带客户税号和银行信息：仓库和生产岗位看不到这些。
"""

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import Company
from apps.core.permissions import PRODUCTION_MANAGERS, WAREHOUSE, has_role, projects_for, require_role

from ..models import Delivery, Item, Project
from .common import audit, fields, identity, save, text

NOTE_ROLES = PRODUCTION_MANAGERS | WAREHOUSE | {'sales_manager'}
PROJECT_ROLES = PRODUCTION_MANAGERS | WAREHOUSE
RECEIVER = ('receiver_company', 'receiver_name', 'receiver_phone', 'receiver_address')
LIMITS = {'receiver_company': 150, 'receiver_name': 80, 'receiver_phone': 50, 'receiver_address': 250}


def visible(user):
    """仓库、总经理和管理员看全部，项目经理和生产经理看负责或参与的项目，销售经理看本人销售单的。"""
    require_role(user, NOTE_ROLES)
    scope = Q(pk__in=[])
    if has_role(user, PROJECT_ROLES):
        scope |= Q(project__in=projects_for(user, Project.objects.all(), PROJECT_ROLES).values('pk'))
    if has_role(user, {'sales_manager'}):
        scope |= Q(project__sale__manager=user, project__sale__is_deleted=False)
    return Delivery.objects.filter(scope)


def notes(user, params):
    rows = visible(user).select_related('project__customer', 'project__sale')
    search = str(params.get('search') or '').strip()[:100]
    if search:
        match = Q()
        for name in (
            'code',
            'receiver_company',
            'receiver_name',
            'project__code',
            'project__name',
            'project__customer__name',
            'project__sale__code',
            'project__sale__contract_number',
        ):
            match |= Q(**{f'{name}__icontains': search})
        rows = rows.filter(match)
    return rows.order_by('-shipped_date', '-pk')


def _sale(delivery):
    sale = getattr(delivery.project, 'sale', None)
    return sale if sale and not sale.is_deleted else None


def row(delivery):
    sale = _sale(delivery)
    return {
        'id': delivery.pk,
        'code': delivery.code,
        'project_code': delivery.project.code,
        'project_name': delivery.project.name,
        'customer_name': delivery.project.customer.name if delivery.project.customer_id else '',
        'sale_code': sale.code if sale else '',
        'contract_number': (sale.contract_number or '') if sale else '',
        'quantity': delivery.quantity,
        'shipped_date': delivery.shipped_date,
        'receiver_name': delivery.receiver_name,
        'receiver_address': delivery.receiver_address,
        'confirmed': bool(delivery.receiver_address),
    }


def receiver(delivery):
    """收货信息及来源：本批已保存的 > 同项目最近一批保存的 > 客户档案。"""
    if delivery.receiver_address:
        return {**{name: getattr(delivery, name) for name in RECEIVER}, 'source': 'saved'}
    previous = (
        Delivery.objects.filter(project_id=delivery.project_id)
        .exclude(pk=delivery.pk)
        .exclude(receiver_address='')
        .order_by('-shipped_date', '-pk')
        .first()
    )
    if previous:
        return {**{name: getattr(previous, name) for name in RECEIVER}, 'source': 'previous'}
    customer = delivery.project.customer
    return {
        'receiver_company': customer.name if customer else '',
        'receiver_name': customer.contact if customer else '',
        'receiver_phone': customer.phone if customer else '',
        'receiver_address': customer.address if customer else '',
        'source': 'customer',
    }


def _materials(delivery):
    lines = [line for line in delivery.material_requirements or [] if line.get('item')]
    items = Item.all_objects.in_bulk([int(line['item']) for line in lines])
    return [
        {
            'item_code': item.code,
            'item_name': item.name,
            'specification': item.specification,
            'brand': item.brand,
            'unit': item.unit,
            'quantity': str(line.get('quantity', '')),
        }
        for line in lines
        if (item := items.get(int(line['item'])))
    ]


def detail(user, delivery_id):
    source = visible(user).select_related('project__customer', 'project__sale')
    delivery = get_object_or_404(source, pk=identity(delivery_id))
    company = Company.objects.filter(pk=1).first()
    sale = _sale(delivery)
    return {
        **row(delivery),
        'company': {
            'name': company.name if company else '',
            'address': company.address if company else '',
            'phone': company.phone if company else '',
            'has_logo': bool(company and company.logo),
        },
        'order_name': sale.name if sale else delivery.project.name,
        'equipment_quantity': delivery.project.equipment_quantity,
        'is_trade': delivery.project.is_trade,
        'serial_numbers': delivery.serial_numbers,
        'logistics_info': delivery.logistics_info,
        'note': delivery.note,
        'receiver': receiver(delivery),
        'materials': _materials(delivery),
        'can_edit': delivery.project.status != 'cancelled',
        'updated_at': delivery.updated_at.isoformat(),
    }


def save_receiver(actor, key, delivery_id, data):
    context = {}

    def authorize(user):
        require_role(user, NOTE_ROLES)
        get_object_or_404(visible(user), pk=identity(delivery_id))
        context['delivery'] = get_object_or_404(Delivery.objects.select_for_update(), pk=identity(delivery_id))

    def execute(user):
        fields(data, {*RECEIVER, 'expected_updated_at'})
        delivery = context['delivery']
        if delivery.project.status == 'cancelled':
            raise Conflict('项目已取消，不能修改送货单。')
        if text(data, 'expected_updated_at', maximum=50) != delivery.updated_at.isoformat():
            raise Conflict('这张送货单已被他人修改，请刷新后重试。')
        before = {name: getattr(delivery, name) for name in RECEIVER}
        after = {name: text(data, name, default='', maximum=LIMITS[name]) for name in RECEIVER}
        missing = {
            name: f'请填写{label}。'
            for name, label in (
                ('receiver_company', '收货单位'),
                ('receiver_name', '收货人'),
                ('receiver_address', '收货地址'),
            )
            if not after[name]
        }
        if missing:
            raise ValidationError(missing)
        for name, value in after.items():
            setattr(delivery, name, value)
        save(delivery, user)
        return audit(user, 'delivery.receiver', delivery, before=before, after=after)

    return perform(
        actor=actor,
        key=key,
        operation='delivery.receiver',
        payload={'delivery': delivery_id, 'data': data},
        authorize=authorize,
        execute=execute,
    )
