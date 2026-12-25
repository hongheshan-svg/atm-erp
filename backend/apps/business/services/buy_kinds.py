"""采购分工：标准件归标准采购员，非标件归非标采购员，互相看不到对方的采购单、价格、对账和发票。

一张采购单、询价单只属于一类，建单时按物料确定。管理员、总经理、财务、采购经理和还没改岗位的老采购员看两类；
仓管收两类货、不看价格；项目经理看自己项目的全部采购。BOM 和库存数量两类都能看，另一类只是不给价格和供应商。
"""

from django.db.models import Case, CharField, F, Q, Value, When
from rest_framework.exceptions import PermissionDenied

from apps.core.permissions import KIND_PURCHASERS, roles

from ..models import Entry, Item, Project, PurchaseOrder
from ..models.procurement import BuyKind
from .common import identity

LABELS = dict(BuyKind.choices)
KINDS = tuple(LABELS)
SEE_ALL = {'admin', 'general_manager', 'finance', 'purchase_manager', 'purchaser'}
# 物料没填标准件/非标件时：编码类别是有图的、或填了图号的算非标件，其余算标准件。
DRAWN = ('11', '12', '13', '19')


def item_kind(item):
    if item.part_type:
        return item.part_type
    if item.product_category:
        return 'custom' if item.product_category in DRAWN else 'standard'
    return 'custom' if item.drawing_number else 'standard'


def item_kind_expression(path=''):
    """与 item_kind 同一规则的数据库表达式。path 如 item__。"""
    return Case(
        When(~Q(**{f'{path}part_type': ''}), then=F(f'{path}part_type')),
        When(**{f'{path}product_category__in': DRAWN}, then=Value('custom')),
        When(~Q(**{f'{path}product_category': ''}), then=Value('standard')),
        When(~Q(**{f'{path}drawing_number': ''}), then=Value('custom')),
        default=Value('standard'),
        output_field=CharField(),
    )


def limited(user):
    """只能看一类的，返回那一类；两类都能看的返回 None。"""
    held = roles(user)
    own = {KIND_PURCHASERS[name] for name in held & set(KIND_PURCHASERS)}
    return own.pop() if len(own) == 1 and not held & SEE_ALL else None


def kinds_of(user):
    kind = limited(user)
    return (kind,) if kind else KINDS


def allowed(user, kind):
    return not kind or kind in kinds_of(user)


def _managed(user):
    """兼项目经理的，自己项目里两类都能看。"""
    if 'manager' not in roles(user):
        return None
    return Project.objects.filter(Q(manager=user) | Q(members=user)).values('pk')


def scope(user, queryset, path=''):
    """采购单、采购明细、询价单等查询按类别收窄；path 是到采购单（或询价单）的关联路径。"""
    kind = limited(user)
    if not kind:
        return queryset
    condition = Q(**{f'{path}kind': kind})
    managed = _managed(user)
    if managed is not None:
        condition |= Q(**{f'{path}project__in': managed})
    return queryset.filter(condition)


def hidden_entries(user, project):
    """项目款项里属于另一类采购的应付。"""
    orders = PurchaseOrder.objects.filter(project=project)
    return Entry.objects.filter(purchase__in=orders.exclude(pk__in=scope(user, orders).values('pk'))).values('pk')


def sees(user, order):
    """能不能看这张采购单或询价单。"""
    if allowed(user, order.kind):
        return True
    managed = _managed(user)
    return managed is not None and managed.filter(pk=order.project_id).exists()


class Viewer:
    """逐行判断时用：项目范围只查一次。"""

    def __init__(self, user):
        self.kind = limited(user)
        managed = _managed(user) if self.kind else None
        self.managed = set() if managed is None else set(managed.values_list('pk', flat=True))

    def sees(self, kind, project_id=None):
        return not self.kind or kind == self.kind or project_id in self.managed

    def sees_item(self, item, project_id=None):
        return self.sees(item_kind(item), project_id)

    def own_items(self, ids):
        """这些物料里归他采购的。"""
        if not self.kind:
            return set(ids)
        rows = Item.all_objects.filter(pk__in=ids).annotate(buy_kind=item_kind_expression())
        return set(rows.filter(buy_kind=self.kind).values_list('pk', flat=True))


def require_purchase(user, order):
    if not sees(user, order):
        raise PermissionDenied(f'这是{order.get_kind_display()}的单据，由{LABELS[order.kind][:-1]}采购员办理。')


def sees_item(user, item):
    """能不能看这个物料的价格、金额和供应商。"""
    return allowed(user, item_kind(item))


def audiences(ids):
    """把要通知的人按能看的类别分开：{类别或 None: [编号]}，None 是两类都能看的。"""
    from django.contrib.auth import get_user_model

    groups = {}
    for user in get_user_model().objects.filter(pk__in=ids).order_by('pk'):
        groups.setdefault(limited(user), []).append(user.pk)
    return groups


def split(user, lines):
    """{类别: [(第几行, 明细)]}，标准件在前；只能办一类的人选了另一类物料时拒绝。"""
    ids = {identity(row['item'], 'item') for row in lines if isinstance(row, dict) and row.get('item')}
    items = Item.objects.in_bulk(ids)
    kind = limited(user)
    groups = {}
    for index, row in enumerate(lines):
        found = items.get(identity(row['item'], 'item')) if isinstance(row, dict) and row.get('item') else None
        current = item_kind(found) if found else None
        if kind and current and current != kind:
            raise PermissionDenied(
                f'{found.code} {found.name} 是{LABELS[current]}，由{LABELS[current][:-1]}采购员下单。'
            )
        # 物料不存在的行跟着第一组走，由后面的校验报错。
        groups.setdefault(current, []).append((index, row))
    unknown = groups.pop(None, [])
    if unknown or not groups:
        groups.setdefault(next(iter(groups), kind or 'standard'), []).extend(unknown)
    return {name: groups[name] for name in KINDS if name in groups}
