"""进项发票：该开票还没到的每周催一次，月结的先对账再催；已登记的按已对账金额或单号自动关联采购单。"""

from datetime import timedelta

from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from apps.core.permissions import FINANCE

from ...models import AutoRule, PurchaseOrder, StockMove
from .. import invoices, monthly
from ..common import ZERO
from .base import Option, Rule, child_key, note, options_of, reason_of, sweep
from .post import letter, working_hours

LISTED = 30


def _link(setting):
    # 新归单规则范围更严格，不能由原催票流程再次按宽松条件代办。
    if AutoRule.objects.filter(name='invoice_filing', enabled=True).exists():
        return
    fresh = set(
        invoices.waiting_invoices()
        .filter(direction='input', created_at__gte=setting.since)
        .values_list('pk', flat=True)
    )
    if not fresh:
        return
    for row in invoices.match_suggestions(setting.actor, include_review=False)['results']:
        if row['invoice'] not in fresh or row['direction'] != 'input' or row.get('period_check'):
            continue
        key, title = f'link:{row["invoice"]}', f'{row["partner_name"]} 发票 {row["invoice_number"]}'
        parts = row.get('allocations')
        link = {'allocations': parts} if parts else {'purchase': row['target'], 'entry': row['entry']}
        chosen = '-'.join(str(part['purchase']) for part in parts) if parts else row['target']
        try:
            with transaction.atomic():
                if (
                    not AutoRule.objects.select_for_update()
                    .filter(pk=setting.pk, enabled=True, actor=setting.actor, since=setting.since)
                    .exists()
                ):
                    return
                if AutoRule.objects.filter(name='invoice_filing', enabled=True).exists():
                    return
                invoices.link_invoices(
                    setting.actor,
                    child_key('invoice', row['invoice'], chosen),
                    {'links': [{'invoice': row['invoice'], **link}], 'only_unlinked': True},
                    automatic=row,
                )
        except Exception as exc:
            detail, done = f'没有自动关联：{reason_of(exc)}', False
        else:
            detail, done = f'已关联采购单 {row["target_code"]}（{row["basis"]}）。', True
        note(setting, key, title, detail, done=done, link='/finance?section=invoices')
        yield key


def _owed(setting, days):
    """启用以后收的货还没收到发票的 {供应商: [(采购单, 金额, 是否已对账)]}：月结的对账后就请开票，其余收货满 days 天才催。"""
    cutoff = timezone.localdate() - timedelta(days=days)
    moves = StockMove.objects.filter(
        purchase_line__purchase__entry__isnull=False, kind__in=['receipt', 'purchase_return', 'receipt_reversal']
    ).annotate(day=Coalesce('received_date', TruncDate('created_at')))
    received = moves.filter(kind='receipt', created_at__gte=setting.since)
    ids = set(received.values_list('purchase_line__purchase_id', flat=True))
    orders = {
        order.pk: order for order in PurchaseOrder.objects.filter(pk__in=ids).select_related('supplier').order_by('pk')
    }
    result = {}
    # 月结的先对账确认金额，再请供应商开票；没对账的不催。
    by_supplier = monthly.confirmed_batch({order.supplier_id for order in orders.values() if order.monthly_settled})
    for supplier in sorted(by_supplier):
        confirmed = {}
        for _, shares in by_supplier[supplier]:
            for pk, amount in shares.items():
                confirmed[pk] = confirmed.get(pk, ZERO) + amount
        rows = [
            (orders[pk], confirmed[pk], True) for pk in sorted(confirmed) if pk in orders and orders[pk].monthly_settled
        ]
        if rows:
            result[supplier] = rows
    recent = {
        pk
        for pk in received.filter(day__lte=cutoff).values_list('purchase_line__purchase_id', flat=True)
        if not orders[pk].monthly_settled
    }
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
    for purchase in (order for pk, order in orders.items() if pk in recent):
        amount = monthly.uninvoiced_amount(delivered[purchase.pk], invoiced.get(purchase.pk, ZERO))
        if amount > 0:
            result.setdefault(purchase.supplier_id, []).append((purchase, amount, False))
    return result


def _recipients(setting, days):
    year, week, _ = timezone.localdate().isocalendar()
    owed = _owed(setting, days)
    pending = set(
        invoices.waiting_invoices().filter(direction='input', partner_id__in=owed).values_list('partner_id', flat=True)
    )
    for supplier_id, rows in owed.items():
        supplier = rows[0][0].supplier
        if supplier.invoice_type == 'none' or not supplier.is_active:
            continue
        total = sum((row[1] for row in rows), ZERO)
        key = f'chase:{supplier_id}:{year}-{week:02d}'
        yield key, supplier, rows, total, supplier_id in pending


CHECK_INVOICE = '该供应商有已登记但未关联的发票，暂缓催票。请先到发票台账核对原单，避免重复开票。'


def preview(setting):
    from .base import recorded
    from .post import UNSURE, delivery_problem

    result = []
    for key, partner, rows, total, pending in _recipients(setting, options_of(setting, RULE)['days']):
        before = recorded(setting.name, key)
        if before and before.done:
            reason = '本周已经处理，不重复发送'
        elif before and 'sending' in before.data:
            reason = UNSURE
        elif pending:
            reason = CHECK_INVOICE
        else:
            reason = delivery_problem(setting, key, partner) or '待工作时段再次核验'
        result.append(
            {
                'name': partner.name,
                'email': partner.email,
                'reason': reason,
                'amount': str(total),
                'orders': [p.code for p, _, _ in rows],
            }
        )
    return result


def _chase(setting, days):
    from .base import recorded

    for key, supplier, rows, total, pending in _recipients(setting, days):
        if pending:
            before = recorded(setting.name, key)
            if before and (before.done or 'sending' in before.data):
                yield key
                continue
            review_key = f'invoice-review:{supplier.pk}'
            yield review_key
            note(
                setting,
                review_key,
                f'{supplier.name} 催票前核对',
                CHECK_INVOICE,
                done=False,
                link='/finance?section=invoices',
            )
            continue
        yield key
        body = '\n'.join(
            [
                f'{supplier.contact or supplier.name}您好，以下订单的货已收到，请按下列金额开具发票：',
                *(
                    f'{n}. 采购单 {p.code}｜{"已对账" if checked else "未开票"} {amount:.2f} 元'
                    for n, (p, amount, checked) in enumerate(rows[:LISTED], 1)
                ),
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
    brief='对账后请供应商按确认的金额开票，每周催一次；收到的票自动对上采购单',
    about='只管启用以后收的货。账期是月结的，采购完成对账后请供应商按确认的金额开票；其他的过了下面的天数还没收到发票才催。每周一封邮件，60 天内最多 4 封，之后转给人。已登记的进项发票，按已对账未开票的金额、备注单号自动分到采购单；超过对账金额的留给人。对方发来的电子发票由“来信附件自动进目录”放进发票目录登记。档案里写“无需开票”的不催。有未关联进项发票的供应商先核对再催票。',
    actor_label='以谁的名义催票',
    roles=frozenset(FINANCE),
    run=run,
    options={'days': Option('非月结的，收货多少天后开始催', 'days', 15)},
)
