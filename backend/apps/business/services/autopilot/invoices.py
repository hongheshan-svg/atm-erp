"""进项发票：货收了票没到的每周催一次；已登记、只有一张单据对得上的自动关联。"""

from datetime import timedelta

from django.db.models import Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from apps.core.permissions import FINANCE

from ...models import Invoice, Partner, PurchaseOrder, StockMove
from .. import invoices, monthly
from ..common import ZERO
from .base import Option, Rule, child_key, note, options_of, reason_of, sweep
from .post import letter, working_hours

LISTED = 30


def _link(setting):
    fresh = set(
        Invoice.objects.filter(direction='input', created_at__gte=setting.since, void_reason='').values_list(
            'pk', flat=True
        )
    )
    if not fresh:
        return
    for row in invoices.match_suggestions(setting.actor)['results']:
        if row['invoice'] not in fresh or row['direction'] != 'input':
            continue
        key, title = f'link:{row["invoice"]}', f'{row["partner_name"]} 发票 {row["invoice_number"]}'
        parts = row.get('allocations')
        link = {'allocations': parts} if parts else {'purchase': row['target'], 'entry': row['entry']}
        chosen = '-'.join(str(part['purchase']) for part in parts) if parts else row['target']
        try:
            invoices.link_invoices(
                setting.actor,
                child_key('invoice', row['invoice'], chosen),
                {'links': [{'invoice': row['invoice'], **link}]},
            )
        except Exception as exc:
            detail, done = f'没有自动关联：{reason_of(exc)}', False
        else:
            detail, done = f'已关联采购单 {row["target_code"]}（{row["basis"]}）。', True
        note(setting, key, title, detail, done=done, link='/finance?section=invoices')
        yield key


def _owed(setting, days):
    """启用以后收的货，满 days 天还没收到发票的 {供应商: [(采购单, 金额)]}。"""
    cutoff = timezone.localdate() - timedelta(days=days)
    moves = StockMove.objects.filter(
        purchase_line__purchase__entry__isnull=False, kind__in=['receipt', 'purchase_return', 'receipt_reversal']
    ).annotate(day=Coalesce('received_date', TruncDate('created_at')))
    recent = set(
        moves.filter(kind='receipt', created_at__gte=setting.since, day__lte=cutoff).values_list(
            'purchase_line__purchase_id', flat=True
        )
    )
    delivered = dict.fromkeys(recent, ZERO)
    for row in (
        moves.filter(purchase_line__purchase_id__in=recent)
        .order_by()
        .values('kind', 'day', 'purchase_line__purchase_id')
        .annotate(value_sum=Sum('value'), credit=Sum('supplier_credit'))
    ):
        # 退货不论哪天都要扣；最近才收的货还没到该开票的时候。
        if row['kind'] != 'receipt':
            delivered[row['purchase_line__purchase_id']] -= row['credit'] or ZERO
        elif row['day'] <= cutoff:
            delivered[row['purchase_line__purchase_id']] += row['value_sum'] or ZERO
    invoiced = monthly.invoiced_totals(recent)
    result = {}
    for purchase in PurchaseOrder.objects.filter(pk__in=recent).select_related('supplier').order_by('pk'):
        amount = monthly.uninvoiced_amount(delivered[purchase.pk], invoiced.get(purchase.pk, ZERO))
        if amount > 0:
            result.setdefault(purchase.supplier_id, []).append((purchase, amount))
    return result


def _chase(setting, days):
    year, week, _ = timezone.localdate().isocalendar()
    for supplier_id, rows in _owed(setting, days).items():
        supplier = Partner.objects.get(pk=supplier_id)
        if supplier.invoice_type == 'none' or not supplier.is_active:
            continue
        total = sum((amount for _, amount in rows), ZERO)
        key = f'chase:{supplier_id}:{year}-{week:02d}'
        yield key
        body = '\n'.join(
            [
                f'{supplier.contact or supplier.name}您好，以下订单的货已收到，还没有收到发票：',
                *(f'{n}. 采购单 {p.code}｜未开票 {amount:.2f} 元' for n, (p, amount) in enumerate(rows[:LISTED], 1)),
                *([f'另有 {len(rows) - LISTED} 张采购单，请一并核对。'] if len(rows) > LISTED else []),
                f'合计 {total:.2f} 元。请开票后把电子发票直接回复到本邮箱；已经开过的，请回复发票号码，谢谢！',
            ]
        )
        letter(
            setting,
            key,
            supplier,
            title=f'催票：{supplier.name}，{len(rows)} 张采购单 {total:.2f} 元',
            subject='请开具发票',
            body=body,
            link='/finance?section=invoices',
        )


def run(setting):
    keys = list(_link(setting))
    if working_hours():
        keys += _chase(setting, options_of(setting, RULE)['days'])
        sweep(setting, keys)


RULE = Rule(
    name='invoice',
    label='催发票和自动关联',
    brief='收了货没收到票的，每周发邮件催；收到的票自动对上采购单',
    about='启用以后收的货，过了下面的天数还没收到发票的，每周给供应商发一封邮件，60 天内最多 4 封，之后转给人。已登记的进项发票，只有一张采购单对得上的，或备注写明几张采购单号、金额合计正好的，自动关联。对方发来的电子发票由“来信附件自动进目录”放进发票目录登记。档案里写“无需开票”的不催。',
    actor_label='以谁的名义催票',
    roles=frozenset(FINANCE),
    run=run,
    options={'days': Option('收货多少天后开始催', 'days', 15)},
)
