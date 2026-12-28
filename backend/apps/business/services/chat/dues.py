"""供应商交期：采购打完电话说一句新的到货日期，核对后更新明细并记入催货跟进。"""

import re

from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import PURCHASERS, has_role

from ...models import PurchaseLine
from .. import buy_kinds, field_notes, purchase_expedite
from ..autopilot.base import child_key
from ..paper_reading import _key
from .items import offer, register

LIMIT = 50


def _open_lines(user):
    projects = [project.pk for project in field_notes._visible_projects(user)]
    return (
        buy_kinds.scope(user, PurchaseLine.objects.all(), 'purchase__')
        .filter(
            purchase__project__in=projects,
            purchase__status__in=purchase_expedite.OPEN_PO_STATUSES,
            quantity__gt=F('received_quantity') + F('cancelled_quantity') - F('replace_quantity'),
        )
        .select_related('purchase__supplier', 'purchase__project', 'item', 'bom_line')
        .order_by('purchase_id', 'pk')
    )


def _find(user, row, words):
    """说了单号按单号，没说按供应商、项目和物料一起找。"""
    lines, text = list(_open_lines(user)), _key(row['excerpt'] or words)
    coded = [
        line
        for line in lines
        for code in {_key(line.purchase.code), _key(line.purchase.original_po)}
        if len(code) >= 4 and re.search(rf'(?<![a-z0-9]){re.escape(code)}(?![a-z0-9])', text, re.I)
    ]
    supplier, project, thing = _key(row['place']), _key(row['project']), _key(row['item'])
    found = list(dict.fromkeys(coded)) or lines
    if not coded and len(supplier) < 2 and len(thing) < 2:
        return []
    if not coded and len(supplier) >= 2:
        found = [line for line in found if supplier in _key(line.purchase.supplier.name)]
    if len(project) >= 2:
        found = [line for line in found if project in _key(line.purchase.project.name + line.purchase.project.code)]
    if len(thing) >= 2 and not any(thing in _key(line.purchase.original_po) for line in coded):
        found = [line for line in found if thing in _key(f'{line.item.name}{line.item.specification}{line.item.code}')]
    return found


def _was(line):
    day = line.due_date or line.purchase.due_date
    return day.isoformat() if day else ''


def request(user, row, words):
    from .talk import _once, ask_again

    if not has_role(user, PURCHASERS):
        return '供应商交期由采购登记。'
    today = timezone.localdate()
    day = field_notes.relative_day(row['start'], today, future=True)
    if day is None or day < today:
        return ask_again('新的到货日期是哪天？请说清楚，例如“1 月 5 日到”。')
    found = _find(user, row, words)
    orders = {line.purchase_id: line.purchase for line in found}
    if not found:
        return ask_again('没有找到这张还没到齐的采购单，请说清采购单号，或供应商和物料名称。')
    if len(orders) > 1:
        names = '、'.join(f'{order.original_po}（{order.supplier.name}）' for order in list(orders.values())[:5])
        return ask_again(f'对得上几张采购单：{names}。请说清是哪一张。')
    changed = [line for line in found if _was(line) != day.isoformat()]
    if not changed:
        return f'这张采购单的交期已经是 {day}，不用改。'
    if len(changed) > LIMIT:
        return f'这张单有 {len(changed)} 行没到齐，一次最多改 {LIMIT} 行，请到系统里改。'
    order = changed[0].purchase
    facts = [f'供应商：{order.supplier.name}', f'项目：{order.project.code} {order.project.name}']
    facts += [f'• {line.item.name} {line.item.specification}：{_was(line) or "未定"} → {day}' for line in changed[:15]]
    facts += [f'另有 {len(changed) - 15} 行一起改。'] if len(changed) > 15 else []
    late = [line for line in changed if line.bom_line_id and line.bom_line.required_date and line.bom_line.required_date < day]  # fmt: skip
    if late:
        needed = min(line.bom_line.required_date for line in late)
        facts.append(f'注意：{len(late)} 行晚于需求日期，最早要求 {needed} 到，请告诉项目经理。')
    payload = {
        'purchase': order.pk,
        'day': day.isoformat(),
        'lines': [[line.pk, _was(line)] for line in changed],
        'note': (row['reason'] or row['excerpt'] or words)[:400],
    }
    offer(
        user,
        'due',
        _once(user, 'due', payload),
        f'改交期：{order.original_po} → {day}',
        '\n'.join(facts),
        payload=payload,
        link=f'/purchases/{order.pk}',
        again=True,
    )
    return '请核对卡片，点“确认”才会改交期。'


def _visible(user, item):
    ids = {pk for pk, _ in item.payload['lines']}
    return has_role(user, PURCHASERS) and _open_lines(user).filter(pk__in=ids).count() == len(ids)


@register('due', visible=_visible)
def _due(user, item, button, words, key):
    if button == 'no':
        return '好的，没有改。'
    wanted = dict(item.payload['lines'])
    lines = {line.pk: line for line in PurchaseLine.objects.filter(pk__in=wanted).select_related('purchase')}
    if any(pk not in lines or _was(lines[pk]) != before for pk, before in wanted.items()):
        raise Conflict('交期在发出卡片以后改过，请重新说一遍。')
    if item.payload['day'] < timezone.localdate().isoformat():
        raise ValidationError('这个日期已经过了，请重新说一遍。')
    for pk in wanted:
        purchase_expedite.record_expedite(
            user,
            child_key(key, pk),
            item.payload['purchase'],
            {'note': item.payload['note'], 'line': pk, 'due_date': item.payload['day']},
        )
    return f'已把 {len(wanted)} 行的交期改到 {item.payload["day"]}，并记入催货跟进。'
