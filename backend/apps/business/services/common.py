import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db.models import Exists, OuterRef
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import require_project, require_role

from ..models import Entry, Item, Project, Stock, StockMove
from ..models.fields import UNIT_PRICE_DIGITS, UNIT_PRICE_PLACES

ZERO = Decimal('0')
# 计入项目材料成本的库存流水：领料、退料，以及换版后旧版的报废和送修出库。
MATERIAL_KINDS = ['issue', 'return', 'scrap', 'rework']
# 采购反审冲回原收货的流水（source 指向原收货）。原收货仍留在流水里，但已不算到货：
# 不能再退货、报修，也不再列为采购单的入库批次；金额上按 supplier_credit 抵减原收货，与采购退货同一口径。
RECEIPT_REVERSAL = 'receipt_reversal'
# 抵减原收货金额的流水：采购退货和反审冲回，都按 source 找到原收货、按 supplier_credit 冲减。
RECEIPT_CREDIT_KINDS = ['purchase_return', RECEIPT_REVERSAL]


def live_receipts(queryset=None):
    """尚未被反审冲回的采购收货。"""
    queryset = StockMove.objects.all() if queryset is None else queryset
    return queryset.filter(kind='receipt').exclude(
        Exists(StockMove.objects.filter(source=OuterRef('pk'), kind=RECEIPT_REVERSAL))
    )


def fields(data, allowed):
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    unknown = set(data) - set(allowed)
    if unknown:
        raise ValidationError({key: '不支持此字段。' for key in sorted(unknown)})


def text(data, key, *, default=None, maximum=500):
    value = data.get(key, default)
    if not isinstance(value, str) or len(value.strip()) > maximum or (default is None and not value.strip()):
        raise ValidationError({key: f'请填写不超过 {maximum} 字符的文本。'})
    return value.strip()


def identity(value, key='id'):
    if isinstance(value, bool) or not re.fullmatch(r'[1-9][0-9]{0,18}', str(value)):
        raise ValidationError({key: '必须是有效的正整数标识。'})
    result = int(value)
    if result > 9223372036854775807:
        raise ValidationError({key: '标识超出范围。'})
    return result


def integer(data, key, default, minimum=0, maximum=1000000):
    value = data.get(key, default)
    if isinstance(value, bool) or not re.fullmatch(r'[0-9]{1,10}', str(value)) or not minimum <= int(value) <= maximum:
        raise ValidationError({key: f'必须为 {minimum} 至 {maximum} 的整数。'})
    return int(value)


def number(value, key, places=2, *, positive=False, max_digits=18):
    try:
        if isinstance(value, bool) or len(str(value)) > 64:
            raise ValueError
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result >= Decimal(10) ** (max_digits - places):
            raise ValueError
        rounded = result.quantize(Decimal(10) ** -places)
        if result != rounded or (positive and result == 0):
            raise ValueError
        return rounded
    except (ValueError, InvalidOperation):
        # 写明规则本身（大于 0 / 不小于 0、几位小数），「范围内」让人猜不到范围是多少。
        raise ValidationError(
            {key: f'请输入{"大于 0 的" if positive else "不小于 0 的"}数字，最多 {places} 位小数，不要带单位或千分位。'}
        )


def purchase_price(value, key='unit_price'):
    return number(value, key, UNIT_PRICE_PLACES, max_digits=UNIT_PRICE_DIGITS)


def price_text(value):
    # 保留有效小数，兼容既有两位单价的合同和对账快照。
    whole, _, fraction = format(value, 'f').partition('.')
    return f'{whole}.{fraction.rstrip("0").ljust(2, "0")}'


def average_price(value):
    return value.quantize(Decimal(10) ** -UNIT_PRICE_PLACES, rounding=ROUND_HALF_UP)


def rounded(value):
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def day(data, key, *, optional=False):
    value = data.get(key)
    if optional and value in (None, ''):
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({key: '请填写有效日期 YYYY-MM-DD。'})


def move_day(move):
    """库存流水的业务日期：补录时填写的日期，没有填写的按登记当天。"""
    from django.utils import timezone

    return move.received_date or timezone.localdate(move.created_at)


def move_date(data, source=None):
    """出入库可选的业务日期，写入 StockMove.received_date；不填为空，即按登记当天。

    source：退料、退货对应的原流水，日期不能早于它。锁账由保存流水时的期间检查拦截。
    """
    if data.get('date') in (None, ''):
        return None
    result = event_date(data)
    if source is not None and result < move_day(source):
        raise ValidationError({'date': f'日期不能早于原单据日期 {move_day(source)}。'})
    return result


def event_date(data, field='date'):
    """已发生的业务事实日期，不能晚于今天。"""
    from django.utils import timezone

    result = day(data, field)
    if result > timezone.localdate():
        raise ValidationError({field: '实际业务日期不能晚于今天。'})
    return result


def rows(data, key='lines'):
    value = data.get(key)
    if not isinstance(value, list) or not 1 <= len(value) <= 1000 or not all(isinstance(row, dict) for row in value):
        raise ValidationError({key: '请提供 1 至 1000 行有效明细。'})
    return value


def lookup(model, value, key='id', **filters):
    return get_object_or_404(model.objects, pk=identity(value, key), **filters)


def save(obj, actor):
    from apps.core.periods import check_record

    check_record(obj)
    adding = obj._state.adding
    if adding:
        obj.created_by = actor
    obj.updated_by = actor
    obj.full_clean()
    obj.save()
    if isinstance(obj, Entry) and not adding:
        from .deletions import restore_entry_activity
        from .finance import balance

        # Contract/service changes can reopen a hidden balance without calling finance.pay/reverse.
        if balance(obj) != ZERO:
            restore_entry_activity(actor, obj)
    return obj


def audit(actor, operation, obj, **detail):
    AuditLog.objects.create(
        actor=actor, operation=operation, resource=f'{obj._meta.model_name}:{obj.pk}', detail=detail
    )
    return {'id': obj.pk}


def state(obj, allowed):
    if obj.status not in allowed:
        raise Conflict('当前状态不允许此操作，请刷新后确认。')


def project_action(actor, key, operation, project_id, data, roles, execute, *, authorize_action=None, stock_pool=None):
    """项目内写入的统一入口；stock_pool 见 permissions.stock_pool_open（经理办理补库预付款核准时显式开放）。"""
    context = {}

    def authorize(current_actor):
        require_role(current_actor, roles)
        project = get_object_or_404(Project.objects.select_for_update(), pk=identity(project_id, 'project'))
        current_actor.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(current_actor, roles)
        require_project(current_actor, project, roles, stock_pool=stock_pool)
        if authorize_action:
            authorize_action(current_actor, project)
        context['project'] = project

    return perform(
        actor=actor,
        key=key,
        operation=operation,
        payload={'project': project_id, 'data': data},
        authorize=authorize,
        execute=lambda user: execute(user, context['project']),
    )


DEFAULT_LOCATION = '主仓'


def location_value(data, *, allow_new=False):
    """库位统一全半角和空白；未用过的库位需显式确认，避免「主仓」「主仓 」「主仓库」拆成多条库存。"""
    import unicodedata

    raw = data.get('location', DEFAULT_LOCATION)
    if not isinstance(raw, str):
        raise ValidationError({'location': '请填写库位。'})
    location = ' '.join(unicodedata.normalize('NFKC', raw).split())
    if not location or len(location) > 80:
        raise ValidationError({'location': '库位不能为空且不超过 80 字符。'})
    confirmed = data.get('new_location', False)
    if not isinstance(confirmed, bool):
        raise ValidationError({'new_location': '必须为布尔值。'})
    if (
        not allow_new
        and not confirmed
        and location != DEFAULT_LOCATION
        and not Stock.objects.filter(location=location).exists()
    ):
        raise ValidationError(
            {'location': f'库位「{location}」尚未使用；请从已有库位选择，确需新建请勾选「新建库位」。'}
        )
    return location


def lock_items(item_ids):
    ids = sorted(set(item_ids))
    items = list(Item.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    if len(items) != len(ids):
        raise ValidationError('物料不存在或已删除。')
    return {item.pk: item for item in items}


def lock_stocks(item_ids, location, actor):
    items = lock_items(item_ids)
    stocks = {}
    for item_id in sorted(items):
        stock, _ = Stock.objects.get_or_create(
            item_id=item_id, location=location, defaults={'created_by': actor, 'updated_by': actor}
        )
        stocks[item_id] = Stock.objects.select_for_update().get(pk=stock.pk)
    return stocks
