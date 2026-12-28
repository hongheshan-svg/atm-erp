"""定标：报价齐了把比价结果发给建询价单的采购，点哪家就按哪家报价生成采购单并提交审批。选谁由人点，不替人选。"""

from datetime import date, timedelta
from decimal import Decimal

from rest_framework.exceptions import ValidationError

from apps.core.permissions import PURCHASERS, has_role

from ...models import Inquiry
from .. import buy_kinds, inquiries, supply
from ..autopilot.base import child_key, reason_of
from .items import offer, register

SHOWN = 4  # 按钮最多六个，留出“先不定”
SETTLE = timedelta(minutes=10)  # 几家报价往往一起登记，登完再发，免得来一家发一张
ALONE = timedelta(days=1)  # 只有一家报全时多等一天
OTHERS = tuple(f'w{index}' for index in range(1, SHOWN))
WHY = '这家不是最低价，请回复选它的原因，例如“交期快”“质量稳定”。'


def _print(table):
    """报价有没有变过；变了旧卡片作废。"""
    rows = [(row['supplier'], sorted(row['prices'].items()), row['lead_days']) for row in table['suppliers']]
    return child_key('award', *[(line['id'], line['quantity']) for line in table['lines']], *sorted(rows, key=str))


def _due(inquiry, lead_days, today):
    """要求交期：询价单写的；没写或已过的取 BOM 最早需求日期，再没有就按对方报的交货天数。"""
    needed = [line.bom_line.required_date for line in inquiry.lines.select_related('bom_line') if line.bom_line_id]
    for day in (inquiry.due_date, min(filter(None, needed), default=None)):
        if day and day >= today:
            return day
    return today + timedelta(days=lead_days) if lead_days else None


def ready(user, now):
    if now.weekday() > 4 or not 8 <= now.hour < 20 or not has_role(user, PURCHASERS):
        return
    rows = buy_kinds.scope(user, Inquiry.objects.all()).filter(
        status='open', created_by=user, project__status__in=['active', 'delivering', 'warranty']
    )
    for inquiry in rows.filter(quotes__is_deleted=False).select_related('project').distinct().order_by('pk')[:20]:
        newest = max(quote.created_at for quote in inquiry.quotes.all())
        if newest > now - SETTLE:
            continue
        table = inquiries.comparison(inquiry)
        # 同价时保持比价表的先后，第一家就是比价表标的最低价。
        complete = sorted((row for row in table['suppliers'] if row['complete']), key=lambda row: Decimal(row['total']))
        if not complete or (len(complete) == 1 and newest > now - ALONE):
            continue
        _ask(user, inquiry, table, complete, now.date())


def _ask(user, inquiry, table, complete, today):
    chosen, facts = [], [f'项目：{inquiry.project.code} {inquiry.project.name}']
    for line in table['lines'][:8]:
        facts.append(f'• {line["item_name"]} {line["specification"]} × {line["quantity"]} {line["unit"]}')
    facts += [f'另有 {len(table["lines"]) - 8} 行，请到系统里看全。'] if len(table['lines']) > 8 else []
    facts.append('比价（合计）：')
    for row in complete[:SHOWN]:
        due = _due(inquiry, row['lead_days'], today)
        if due is None:
            continue
        chosen.append([row['supplier'], due.isoformat(), row['name']])
        rating = row['rating'] or {}
        about = [
            '最低' if row['supplier'] == table['lowest'] else '',
            '' if row['lead_days'] is None else f'{row["lead_days"]} 天交货',
            f'评级 {rating["grade"]}' if rating.get('grade') else '',
            '有协议价' if row['agreement_items'] else '',
            f'要求 {due:%m-%d} 到',
            row['note'][:60],
        ]
        facts.append(
            f'{len(chosen)}. {row["name"]}：{Decimal(row["total"]):,.2f} 元（{"，".join(filter(None, about))}）'
        )
    facts += [f'另有 {len(complete) - SHOWN} 家报价更高，请到系统里看。'] if len(complete) > SHOWN else []
    partial = [row['name'] for row in table['suppliers'] if not row['complete']]
    facts += [f'没报全、不能选：{"、".join(partial)}'] if partial else []
    if not chosen or chosen[0][0] != table['lowest']:
        # 最低价那家定不出交期，按钮就对不上，整张请到系统里定。
        chosen = []
        facts.append('询价单没写要求交期，供应商也没报交货天数，请到系统里定标。')
    else:
        facts.append('点哪家，就按它的报价生成采购单并提交审批。')
    digest = _print(table)
    offer(
        user,
        'award',
        f'award:{inquiry.pk}:{digest[:12]}',
        f'报价齐了，选哪家：{inquiry.title}',
        '\n'.join(facts),
        buttons=[[f'w{index}', f'选第 {index + 1} 家', 2 if index else 1] for index in range(len(chosen))]
        + [['no', '先不定' if chosen else '知道了', 2]],
        payload={'inquiry': inquiry.pk, 'print': digest, 'suppliers': chosen},
        link='/purchases?section=inquiries',
    )


def _unchanged(user, item):
    if not has_role(user, PURCHASERS):
        return False
    inquiry = Inquiry.objects.filter(pk=item.payload['inquiry'], created_by=user, status='open').first()
    return inquiry is not None and _print(inquiries.comparison(inquiry)) == item.payload['print']


def _submit(user, item, button):
    """定标以后接着提交审批；提交不了的草稿留着，说明原因。"""
    if button == 'no':
        return ''
    order = Inquiry.objects.select_related('purchase').get(pk=item.payload['inquiry']).purchase
    try:
        supply.submit(user, child_key('award-submit', item.pk, item.round), order.pk, {})
    except Exception as exc:
        return f'采购单 {order.original_po} 还没有提交审批：{reason_of(exc)}'
    return f'采购单 {order.original_po} 已提交审批。'


@register('award', waiting=_unchanged, after=_submit, asks=dict.fromkeys(OTHERS, WHY))
def _award(user, item, button, words, key):
    if button == 'no':
        return '好的，先不定。有新报价会重新发给你，也可以到系统里定标。'
    if not _unchanged(user, item):
        raise ValidationError('报价在发出卡片以后变过，或已经定标，请看新卡片或到系统里核对。')
    supplier, due, name = item.payload['suppliers'][int(button[1:])]
    data = {'supplier': supplier, 'due_date': date.fromisoformat(due).isoformat()}
    inquiries.award(user, key, item.payload['inquiry'], data | ({'reason': words[:500]} if words else {}))
    return f'已选 {name}，采购单已生成。'
