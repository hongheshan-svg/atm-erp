"""材料成本按变更原因归类：每行采购标明是采购物料、设计更改、客户更改还是生产丢失/损坏，成本页据此拆开材料成本。

下单时没有选的，按说明、备注和超 BOM 原因里的明确说法自动识别；以前的采购单给出建议，由采购或项目经理确认。
拆分只是材料成本的投影，各部分相加恒等于材料一行，不另存金额。
"""

import re
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import PURCHASERS, project_allowed, require_project

from ..models import PurchaseLine, StockMove
from . import buy_kinds
from .common import (
    MATERIAL_KINDS,
    RECEIPT_CREDIT_KINDS,
    ZERO,
    audit,
    fields,
    identity,
    project_action,
    rounded,
    save,
    text,
)

Reason = PurchaseLine.CostReason
LABELS = {value: label for value, label in Reason.choices if value}
CHOICES = set(LABELS)
REWORK = {'rework_stock', 'rework_issued'}
LIMIT = 500
# 只认明确说法：「按客户要求送货」这类交付说明不算客户更改。
CHANGE = '新增|追加|增加|增补|加购|加装|变更|更改|改动'
CUSTOMER = re.compile(rf'(客户|甲方)(临时|后期|后来|要求|提出|又|再)*({CHANGE})')
DESIGN = re.compile(r'设计(变更|更改|改动|修改|调整|错误|失误|遗漏|漏)|改图|漏画|图纸(变更|更改|修改|错误|有误|升版)')

# 来料、运输损坏由供应商负责，不算生产丢失/损坏；「防止损坏」这类包装要求也不算。
BROKEN = '丢失|遗失|弄丢|丢了|损坏|弄坏|摔坏|打坏|烧坏|碰坏|撞坏|做坏|加工坏|报废'
LOSS = re.compile(
    rf'(生产|车间|装配|加工|调试|安装|现场)(过程|时|中|不慎|导致|造成)*({BROKEN})'
    rf'|(?<!运输)(?<!来料)(?<!到货)({BROKEN})(后|，|,|需|要|重新)*(补买|补购|补采|补料|重买|重购|采购)'
)


def recognise(*texts):
    for value in texts:
        # 在 BOM 里选了原因的，写成“设计更改：说明”，以选的为准。
        chosen = next((kind for kind, label in LABELS.items() if (value or '').startswith(label)), '')
        if chosen and chosen != Reason.NORMAL.value:
            return chosen
    words = '；'.join(value for value in texts if value)
    if CUSTOMER.search(words):
        return Reason.CUSTOMER.value
    if DESIGN.search(words):
        return Reason.DESIGN.value
    return Reason.LOSS.value if LOSS.search(words) else ''


def reason_value(data, key='cost_reason'):
    value = data.get(key) or ''
    if not isinstance(value, str) or (value and value not in CHOICES):
        raise ValidationError({key: '请选择采购物料、设计更改、客户更改或生产丢失/损坏。'})
    return value


def effective(revision_role, cost_reason):
    """计入哪一类：人标的优先；旧版返修没有标记时算设计更改，其余未归类的算采购物料。"""
    return cost_reason or (Reason.DESIGN.value if revision_role in REWORK else Reason.NORMAL.value)


def split(project, row, auxiliary=ZERO):
    """把成本分析里的材料一行按原因拆开；采购物料取余数，保证合计与材料一行一致。

    领料流水不带采购明细，同一物料按本项目各类净到货数量的比例分摊；领用超过到货的部分是公司共享库存，算采购物料。
    """
    marked = [kind for kind in LABELS if kind != Reason.NORMAL.value]
    arrived = defaultdict(lambda: dict.fromkeys(CHOICES, ZERO))
    committed = dict.fromkeys(CHOICES, ZERO)
    unmarked = 0
    lines = PurchaseLine.objects.filter(
        purchase__project=project, purchase__status__in=['approved', 'partial', 'received']
    )
    for line in lines.values(
        'item_id',
        'purchase__status',
        'revision_role',
        'cost_reason',
        'quantity',
        'replace_quantity',
        'cancelled_quantity',
        'received_quantity',
        'returned_quantity',
        'unit_price',
    ):
        kind = effective(line['revision_role'], line['cost_reason'])
        unmarked += not line['cost_reason'] and line['revision_role'] not in REWORK
        arrived[line['item_id']][kind] += line['received_quantity'] - line['returned_quantity']
        if line['purchase__status'] != 'received':
            # 与 budgets.commitments 同一取整口径。
            committed[kind] += rounded(
                (line['quantity'] + line['replace_quantity'] - line['cancelled_quantity']) * line['unit_price']
            ) - rounded(line['received_quantity'] * line['unit_price'])
    actual = dict.fromkeys(CHOICES, ZERO)
    used = defaultdict(lambda: [ZERO, ZERO])
    moves = StockMove.objects.filter(project=project)
    for move in (
        moves.filter(kind__in=MATERIAL_KINDS)
        .values('stock__item_id', 'kind')
        .annotate(v=Sum('value'), q=Sum('quantity'))
    ):
        if move['kind'] in {'scrap', 'rework'}:
            # 旧版报废、送修改制都由图纸换版引起。
            actual[Reason.DESIGN.value] -= move['v']
        else:
            used[move['stock__item_id']][0] -= move['v']
            used[move['stock__item_id']][1] -= move['q']
    for item, (value, quantity) in used.items():
        base = max(sum(arrived[item].values(), ZERO), quantity) if item in arrived else ZERO
        if base > ZERO:
            for kind in marked:
                actual[kind] += value * arrived[item][kind] / base
    for move in (
        moves.filter(kind__in=RECEIPT_CREDIT_KINDS)
        .values('purchase_line__revision_role', 'purchase_line__cost_reason')
        .annotate(v=Sum('value'), credit=Sum('supplier_credit'))
    ):
        kind = effective(move['purchase_line__revision_role'], move['purchase_line__cost_reason'])
        actual[kind] -= move['v'] + move['credit']
    totals = {'actual': Decimal(row['actual']) - auxiliary, 'committed': Decimal(row['committed'])}
    parts = {'actual': actual, 'committed': committed}
    result = {}
    for name, total in totals.items():
        values = {kind: rounded(parts[name][kind]) for kind in marked}
        result[name] = {'normal': total - sum(values.values(), ZERO), **values}
    return {
        'rows': [
            {
                'key': kind,
                'label': label,
                'actual': str(result['actual'][kind]),
                'committed': str(result['committed'][kind]),
                'occupied': str(result['actual'][kind] + result['committed'][kind]),
            }
            for kind, label in LABELS.items()
        ]
        + (
            [
                {
                    'key': 'auxiliary',
                    'label': '生产辅料分摊',
                    'actual': str(auxiliary),
                    'committed': '0.00',
                    'occupied': str(auxiliary),
                }
            ]
            if auxiliary
            else []
        ),
        'unmarked': unmarked,
    }


def _suggestions(lines):
    """未归类明细的建议：看本行备注、整单说明、BOM 变更说明和下单时写的超 BOM 原因。"""
    pending = [line for line in lines if not line.cost_reason and line.revision_role not in REWORK]
    if not pending:
        return {}
    causes = defaultdict(str)
    for log in AuditLog.objects.filter(
        operation__in=['purchase.create', 'purchase.edit'],
        resource__in={f'purchaseorder:{line.purchase_id}' for line in pending},
        detail__has_key='over_bom_reason',
    ).order_by('pk'):
        for item in log.detail.get('over_bom') or []:
            causes[log.resource, item.get('item')] = log.detail['over_bom_reason']
    return {
        line.pk: recognise(line.remark)
        or recognise(
            causes[f'purchaseorder:{line.purchase_id}', line.item_id],
            line.purchase.note,
            line.bom_line.change_note if line.bom_line_id else '',
        )
        for line in pending
    }


def form(user, project, params):
    """GET：带 purchase 时列出该单全部明细；不带时只列本项目认出来、还没确认的。"""
    require_project(user, project, PURCHASERS)
    lines = PurchaseLine.objects.filter(purchase__project=project).exclude(purchase__status='cancelled')
    lines = buy_kinds.scope(user, lines, 'purchase__')
    purchase = params.get('purchase')
    if purchase:
        lines = lines.filter(purchase_id=identity(purchase, 'purchase'))
    else:
        lines = lines.filter(cost_reason='')
    lines = list(lines.select_related('item', 'purchase__supplier', 'bom_line').order_by('-purchase_id', 'pk'))
    found = _suggestions(lines)
    shown = lines if purchase else [line for line in lines if found.get(line.pk)]
    return {
        'count': len(shown),
        'lines': [
            {
                'id': line.pk,
                'purchase_code': line.purchase.code,
                'item': f'{line.item.code} · {line.item.name}',
                'quantity': str(line.quantity),
                'remark': line.remark or line.purchase.note,
                'before': line.cost_reason,
                'cost_reason': line.cost_reason or found.get(line.pk) or effective(line.revision_role, ''),
                'suggested': bool(found.get(line.pk)),
            }
            for line in shown[:LIMIT]
        ],
    }


def mark(actor, key, project_id, data):
    """改归类：任何未作废的采购单都可以，包括已收货的；不动数量、金额、收货和应付，留审计。"""

    def execute(user, project):
        fields(data, {'lines', 'reason'})
        rows = data.get('lines')
        if not isinstance(rows, list) or not 1 <= len(rows) <= LIMIT:
            raise ValidationError({'lines': f'请提交 1 至 {LIMIT} 行采购明细。'})
        wanted, seen = {}, {}
        for row in rows:
            fields(row, {'id', 'cost_reason', 'before'})
            pk, value = identity(row.get('id')), reason_value(row)
            if pk in wanted or not value:
                raise ValidationError({'lines': '采购明细重复，或没有选择归类。'})
            wanted[pk], seen[pk] = value, reason_value(row, 'before')
        lines = list(
            PurchaseLine.objects.select_for_update(of=('self',))
            .filter(pk__in=wanted, purchase__project=project)
            .exclude(purchase__status='cancelled')
            .select_related('purchase')
            .order_by('pk')
        )
        if len(lines) != len(wanted):
            raise Conflict('有采购明细不属于本项目或已作废，请刷新后重试。')
        for line in lines:
            buy_kinds.require_purchase(user, line.purchase)
        if any(line.cost_reason != seen[line.pk] for line in lines):
            raise Conflict('归类已被他人修改，请刷新后重试。')
        changes = defaultdict(list)
        for line in lines:
            if line.cost_reason != wanted[line.pk]:
                changes[line.purchase].append(
                    {'line': line.pk, 'before_reason': line.cost_reason, 'after_reason': wanted[line.pk]}
                )
                line.cost_reason = wanted[line.pk]
                save(line, user)
        if not changes:
            raise ValidationError({'lines': '归类没有变化。'})
        reason = text(data, 'reason', default='') or '变更原因归类'
        for purchase, detail in changes.items():
            audit(user, 'purchase.cost_reason', purchase, lines=detail, reason=reason)
        return {'id': project.pk, 'count': sum(len(detail) for detail in changes.values())}

    return project_action(actor, key, 'purchase.cost_reason', project_id, data, PURCHASERS, execute)


def can_mark(user, project):
    return project_allowed(user, project, PURCHASERS)
