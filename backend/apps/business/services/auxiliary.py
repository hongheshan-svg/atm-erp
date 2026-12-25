"""生产辅料：采购上传自己买的扎带、胶水、螺丝等明细，按月分摊到用料的项目。

- 只计入项目成本，不产生应付、付款和库存；已经走采购单、报销或公司日常费用的不要再上传。
- 每月辅料合计按当月各项目的材料成本（领料减退料，加旧版报废和送修）比例分，与「预算与成本」的材料同一口径。
- 分摊不落库，每次按现有流水计算：补登领料、作废辅料后各项目自动跟着变，不会留下过期的分摊。
- 当月没有项目领料时不硬分，列为未分摊。
"""

from collections import defaultdict
from decimal import ROUND_DOWN, Decimal

from django.db.models import Count, DateField, Q, Sum
from django.db.models.functions import Coalesce, TruncDate, TruncMonth
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import PURCHASE_MONEY_READERS, PURCHASERS, projects_for, require_role

from ..models import AuxiliaryPurchase, Project, StockMove
from . import tabular
from .common import MATERIAL_KINDS, ZERO, audit, day, fields, identity, number, rounded, save, text

CENT = Decimal('0.01')
COLUMNS = ['购买日期', '辅料名称', '规格', '数量', '单位', '含税金额', '供应商', '备注']


def _basis(months):
    """{月份: {项目: 当月材料成本}}，只留大于 0 的；公共备库不是真实项目，不参与。"""
    found = defaultdict(dict)
    rows = (
        StockMove.objects.filter(kind__in=MATERIAL_KINDS, project__isnull=False, project__is_stock_pool=False)
        .annotate(on=Coalesce('received_date', TruncDate('created_at'), output_field=DateField()))
        .annotate(month=TruncMonth('on'))
        .filter(month__in=months)
        .values('month', 'project_id')
        .annotate(total=-Sum('value'))
        .order_by()
    )
    for row in rows:
        if row['total'] > ZERO:
            found[row['month']][row['project_id']] = row['total']
    return found


def _divide(total, weights):
    """按比例分到分，余下的几分给零头最大的项目，合计一定等于总额。"""
    if not weights:
        return {}
    base = sum(weights.values(), ZERO)
    exact = {pk: total * weight / base for pk, weight in weights.items()}
    shares = {pk: value.quantize(CENT, ROUND_DOWN) for pk, value in exact.items()}
    left = int((total - sum(shares.values(), ZERO)) / CENT)
    for pk in sorted(exact, key=lambda pk: (shares[pk] - exact[pk], pk))[:left]:
        shares[pk] += CENT
    return shares


def _months(queryset=None):
    rows = (AuxiliaryPurchase.objects.filter(cancelled=False) if queryset is None else queryset).order_by()
    return {
        row['month']: row
        for row in rows.annotate(month=TruncMonth('date'))
        .values('month')
        .annotate(total=Sum('amount'), count=Count('pk'))
    }


def shares():
    """{项目: 分摊金额}：所有月份合计，供项目成本使用。没有辅料时只多一次很小的查询。"""
    totals = _months()
    result = defaultdict(lambda: ZERO)
    if totals:
        basis = _basis(totals)
        for month, row in totals.items():
            for pk, value in _divide(row['total'], basis.get(month, {})).items():
                result[pk] += value
    return result


def project_months(project):
    """一个项目各月分到多少，供「追溯成本明细」。"""
    totals = _months()
    basis = _basis(totals) if totals else {}
    rows = []
    for month in sorted(totals, reverse=True):
        weights = basis.get(month, {})
        if project.pk in weights:
            total, used = totals[month]['total'], sum(weights.values(), ZERO)
            rows.append(
                {
                    'id': f'{month:%Y-%m}',
                    'description': (
                        f'{month:%Y-%m} 生产辅料 {total:.2f} 元，本项目当月用料 {weights[project.pk]:.2f} 元，'
                        f'占全部项目 {used:.2f} 元的 {weights[project.pk] / used * 100:.1f}%'
                    ),
                    'amount': f'{_divide(total, weights)[project.pk]:.2f}',
                    'date': f'{month:%Y-%m}',
                }
            )
    return rows


def serialize(row):
    return {
        'id': row.pk,
        'date': str(row.date),
        'name': row.name,
        'specification': row.specification,
        'quantity': '' if row.quantity is None else f'{row.quantity.normalize():f}',
        'unit': row.unit,
        'amount': f'{row.amount:.2f}',
        'vendor': row.vendor,
        'note': row.note,
        'cancelled': row.cancelled,
        'cancel_reason': row.cancel_reason,
        'created_by_name': (row.created_by.display_name or row.created_by.username) if row.created_by_id else '',
    }


def _year(params):
    value = str(params.get('year') or timezone.localdate().year)
    if not value.isdigit() or not 2000 <= int(value) <= 2100:
        raise ValidationError({'year': '请选择有效的年份。'})
    return int(value)


def _filtered(params):
    rows = AuxiliaryPurchase.objects.select_related('created_by').filter(date__year=_year(params))
    if str(params.get('include_cancelled') or '') != 'true':
        rows = rows.filter(cancelled=False)
    if month := str(params.get('month') or ''):
        if not month.isdigit() or not 1 <= int(month) <= 12:
            raise ValidationError({'month': '请选择有效的月份。'})
        rows = rows.filter(date__month=int(month))
    if words := str(params.get('search') or '').strip():
        rows = rows.filter(Q(name__icontains=words) | Q(specification__icontains=words) | Q(vendor__icontains=words))
    return rows.order_by('-date', '-pk')


def listing(user, params):
    require_role(user, PURCHASE_MONEY_READERS)
    rows = _filtered(params)
    try:
        page, size = max(1, int(params.get('page', 1))), max(1, min(200, int(params.get('page_size', 20))))
    except (TypeError, ValueError):
        raise ValidationError('页码与每页条数须为正整数。') from None
    start = (page - 1) * size
    return {
        'count': rows.count(),
        'results': [serialize(row) for row in rows[start : start + size]],
        'total_amount': f'{rows.filter(cancelled=False).aggregate(v=Sum("amount"))["v"] or ZERO:.2f}',
    }


def export(user, params):
    require_role(user, PURCHASE_MONEY_READERS)
    rows = _filtered(params)
    tabular.check_export_size(rows.count())
    body = [
        [str(r.date), r.name, r.specification, serialize(r)['quantity'], r.unit, f'{r.amount:.2f}', r.vendor, r.note]
        + ['已作废' if r.cancelled else '有效']
        for r in rows
    ]
    return tabular.document(
        'auxiliary-purchases', [*COLUMNS, '状态'], body, str(params.get('file_format') or 'xlsx'), numeric={3, 5}
    )


def allocation(user, params):
    """一年里每个月买了多少、分给了哪些项目。项目只列本人能看的，其余并成一行，合计仍对得上。"""
    require_role(user, PURCHASE_MONEY_READERS)
    year = _year(params)
    totals = _months(AuxiliaryPurchase.objects.filter(cancelled=False, date__year=year))
    basis = _basis(totals) if totals else {}
    ids = {pk for weights in basis.values() for pk in weights}
    visible = {
        project.pk: project
        for project in projects_for(user, Project.objects.filter(pk__in=ids), PURCHASE_MONEY_READERS).only(
            'code', 'name'
        )
    }
    months, total, unshared = [], ZERO, ZERO
    for month in sorted(totals):
        amount, weights = totals[month]['total'], basis.get(month, {})
        divided = _divide(amount, weights)
        rows = [
            {
                'project': pk,
                'code': visible[pk].code,
                'name': visible[pk].name,
                'materials': f'{weights[pk]:.2f}',
                'amount': f'{value:.2f}',
            }
            for pk, value in sorted(divided.items(), key=lambda item: (-item[1], item[0]))
            if pk in visible
        ]
        hidden = [value for pk, value in divided.items() if pk not in visible]
        months.append(
            {
                'month': f'{month:%Y-%m}',
                'total': f'{amount:.2f}',
                'count': totals[month]['count'],
                'projects': len(divided),
                'unallocated': f'{ZERO if divided else amount:.2f}',
                'rows': rows,
                'others': {'count': len(hidden), 'amount': f'{sum(hidden, ZERO):.2f}'} if hidden else None,
            }
        )
        total += amount
        unshared += ZERO if divided else amount
    return {'year': year, 'months': months, 'total': f'{total:.2f}', 'unallocated': f'{unshared:.2f}'}


def create(actor, key, data):
    fields(data, {'date', 'name', 'specification', 'quantity', 'unit', 'amount', 'vendor', 'note'})
    when = day(data, 'date')
    if when > timezone.localdate():
        raise ValidationError({'date': '购买日期不能晚于今天。'})
    quantity = data.get('quantity')
    values = {
        'date': when,
        'name': text(data, 'name', maximum=150),
        'specification': text(data, 'specification', default='', maximum=200),
        'quantity': None if quantity in (None, '') else number(quantity, 'quantity', places=3, positive=True),
        'unit': text(data, 'unit', default='', maximum=20),
        'amount': number(data.get('amount'), 'amount', positive=True),
        'vendor': text(data, 'vendor', default='', maximum=150),
        'note': text(data, 'note', default='', maximum=500),
    }

    def execute(user):
        row = save(AuxiliaryPurchase(**values), user)
        audit(user, 'auxiliary.create', row, name=row.name, amount=str(row.amount), date=str(row.date))
        return serialize(row)

    return perform(
        actor=actor,
        key=key,
        operation='auxiliary.create',
        payload=data,
        authorize=lambda user: require_role(user, PURCHASERS),
        execute=execute,
    )


def cancel(actor, key, data):
    """作废一条或多条（传错文件时一次勾选）；记录保留，不再参与分摊。"""
    fields(data, {'ids', 'reason'})
    reason = text(data, 'reason', maximum=500)
    if not isinstance(data.get('ids'), list) or not 1 <= len(data['ids']) <= 1000:
        raise ValidationError({'ids': '请选择要作废的记录，一次最多 1000 条。'})
    ids = {identity(value, 'ids') for value in data['ids']}

    def execute(user):
        rows = list(AuxiliaryPurchase.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
        if len(rows) != len(ids):
            raise ValidationError({'ids': '有记录不存在，请刷新后重试。'})
        if any(row.cancelled for row in rows):
            raise Conflict('有记录已经作废，请刷新后重试。')
        for row in rows:
            row.cancelled, row.cancel_reason = True, reason
            save(row, user)
            audit(user, 'auxiliary.cancel', row, reason=reason, amount=str(row.amount))
        return {'count': len(rows), 'amount': f'{rounded(sum((row.amount for row in rows), ZERO)):.2f}'}

    return perform(
        actor=actor,
        key=key,
        operation='auxiliary.cancel',
        payload=data,
        authorize=lambda user: require_role(user, PURCHASERS),
        execute=execute,
    )
