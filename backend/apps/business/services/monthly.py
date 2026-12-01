"""Supplier month projection from receipt, return and payment facts."""

import calendar
import uuid
from datetime import date

from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import FINANCE, PURCHASE_MONEY_READERS, projects_for, require_role

from ..models import Entry, Invoice, Partner, Payment, Project, PurchaseOrder, StockMove
from . import tabular
from .common import ZERO, fields, identity, text
from .purchase_contract import fingerprint


def bounds(month):
    try:
        start = date.fromisoformat(f'{month}-01')
    except (TypeError, ValueError):
        raise ValidationError({'month': '月份格式为 YYYY-MM。'})
    if start > timezone.localdate():
        raise ValidationError({'month': '不能核对未来月份。'})
    return start, min(start.replace(day=calendar.monthrange(start.year, start.month)[1]), timezone.localdate())


def entry_totals(entry, month, *, excluded_statement=None):
    start, end = bounds(month)
    opening, received, returned, paid = ZERO, ZERO, ZERO, ZERO
    for move in (move for line in entry.purchase.lines.all() for move in line.stockmove_set.all()):
        day = move.received_date or timezone.localdate(move.created_at)
        amount = (
            move.value
            if move.kind == 'receipt'
            else -move.supplier_credit
            if move.kind in ('purchase_return', 'receipt_reversal')
            else ZERO
        )
        if day < start:
            opening += amount
        elif day <= end:
            # 反审冲回是撤销原收货，按负数计入冲回当月的收货，不算退货。
            if move.kind in ('receipt', 'receipt_reversal'):
                received += amount
            else:
                returned -= amount
    for payment in entry.payments.all():
        if excluded_statement and payment.reconciliation_id == excluded_statement:
            continue
        if payment.date < start:
            opening -= payment.amount
        elif payment.date <= end:
            paid += payment.amount
    return {
        key: format(value, '.2f')
        for key, value in {
            'opening': opening,
            'received': received,
            'returned': returned,
            'paid': paid,
            'closing': opening + received - returned - paid,
        }.items()
    }


def summary(user, supplier, month):
    from decimal import Decimal

    require_role(user, PURCHASE_MONEY_READERS)
    start, end = bounds(month)
    if not str(supplier).isdigit():
        raise ValidationError({'supplier': '请选择供应商。'})
    entries_meta = list(
        Entry.objects.filter(
            purchase__supplier_id=supplier,
            project__in=projects_for(user, Project.objects.all(), PURCHASE_MONEY_READERS),
        )
        .values('pk', 'purchase_id', 'purchase__code', 'project_id', 'project__name')
        .order_by('project_id', 'id')
    )
    entry_ids = [item['pk'] for item in entries_meta]
    purchase_to_entry = {item['purchase_id']: item['pk'] for item in entries_meta if item['purchase_id']}
    buckets = {pk: [ZERO, ZERO, ZERO, ZERO] for pk in entry_ids}
    if entry_ids:
        for purchase_id, kind, received_date, created_at, value, supplier_credit in StockMove.objects.filter(
            purchase_line__purchase_id__in=list(purchase_to_entry),
            kind__in=['receipt', 'purchase_return', 'receipt_reversal'],
        ).values_list(
            'purchase_line__purchase_id',
            'kind',
            'received_date',
            'created_at',
            'value',
            'supplier_credit',
        ):
            day = received_date or timezone.localdate(created_at)
            amount = value if kind == 'receipt' else -supplier_credit
            row_totals = buckets[purchase_to_entry[purchase_id]]
            if day < start:
                row_totals[0] += amount
            elif day <= end:
                if kind in ('receipt', 'receipt_reversal'):
                    row_totals[1] += amount
                else:
                    row_totals[2] -= amount
        for entry_id, pay_date, amount in Payment.objects.filter(entry_id__in=entry_ids).values_list(
            'entry_id', 'date', 'amount'
        ):
            row_totals = buckets[entry_id]
            if pay_date < start:
                row_totals[0] -= amount
            elif pay_date <= end:
                row_totals[3] += amount
    rows = []
    for meta in entries_meta:
        opening, received, returned, paid = buckets[meta['pk']]
        closing = opening + received - returned - paid
        if opening == ZERO and received == ZERO and returned == ZERO and paid == ZERO and closing == ZERO:
            continue
        rows.append(
            {
                'entry': meta['pk'],
                'purchase': meta['purchase_id'],
                'code': meta['purchase__code'],
                'project': meta['project_id'],
                'project_name': meta['project__name'],
                'opening': format(opening, '.2f'),
                'received': format(received, '.2f'),
                'returned': format(returned, '.2f'),
                'paid': format(paid, '.2f'),
                'closing': format(closing, '.2f'),
            }
        )
    if len(rows) > 200:
        raise ValidationError('本月有余额或发生额的供应商应付超过200单，请分批在原应付页面核对。')
    active_po_ids = [row['purchase'] for row in rows if row.get('purchase')]
    invoiced_by_po = {
        item['purchase_id']: item['total'] or ZERO
        for item in Invoice.objects.filter(
            direction=Invoice.Direction.INPUT, void_reason='', purchase_id__in=active_po_ids
        )
        .values('purchase_id')
        .annotate(total=Sum('amount'))
    }
    cumulative_net_received = {}
    if active_po_ids:
        for pid, kind, value, supplier_credit in StockMove.objects.filter(
            purchase_line__purchase_id__in=active_po_ids,
            kind__in=['receipt', 'purchase_return', 'receipt_reversal'],
        ).values_list('purchase_line__purchase_id', 'kind', 'value', 'supplier_credit'):
            cumulative_net_received[pid] = cumulative_net_received.get(pid, ZERO) + (
                value if kind == 'receipt' else -supplier_credit
            )
    for row in rows:
        inv_amt = invoiced_by_po.get(row['purchase'], ZERO)
        net_recv = max(ZERO, cumulative_net_received.get(row['purchase'], ZERO))
        row['invoiced'] = format(inv_amt, '.2f')
        row['uninvoiced'] = format(max(ZERO, net_recv - inv_amt), '.2f')
    totals = {
        key: str(sum((Decimal(row[key]) for row in rows), ZERO))
        for key in ('opening', 'received', 'returned', 'paid', 'closing', 'invoiced', 'uninvoiced')
    }
    result = {'supplier': int(supplier), 'month': month, 'through': str(end), 'rows': rows, 'totals': totals}
    return {**result, 'snapshot_hash': fingerprint(result)}


def detail_rows(user, supplier, month):
    """查询该供应商在指定月份内的每一笔收货、退货及反审冲回物料明细（供供应商逐行核账导出）。"""
    require_role(user, PURCHASE_MONEY_READERS)
    start, end = bounds(month)
    if not str(supplier).isdigit():
        raise ValidationError({'supplier': '请选择供应商。'})
    allowed_projects = projects_for(user, Project.objects.all(), PURCHASE_MONEY_READERS)
    moves = (
        StockMove.objects.filter(
            purchase_line__purchase__supplier_id=supplier,
            project__in=allowed_projects,
            kind__in=['receipt', 'purchase_return', 'receipt_reversal'],
        )
        .select_related('purchase_line__purchase', 'purchase_line__item', 'project')
        .order_by('received_date', 'created_at', 'pk')
    )
    kind_labels = {'receipt': '采购收货', 'purchase_return': '采购退货', 'receipt_reversal': '反审冲回'}
    result = []
    for move in moves:
        day = move.received_date or timezone.localdate(move.created_at)
        if day < start or day > end:
            continue
        line = move.purchase_line
        item = line.item
        amount = move.value if move.kind == 'receipt' else -move.supplier_credit
        result.append(
            {
                'date': day.isoformat(),
                'kind': kind_labels.get(move.kind, move.kind),
                'po_code': line.purchase.code,
                'project_name': move.project.name if move.project_id else '',
                'item_code': item.code,
                'item_name': item.name,
                'specification': item.specification,
                'unit': item.unit,
                'quantity': str(move.quantity),
                'unit_price': f'{line.unit_price:.2f}',
                'amount': f'{amount:.2f}',
                'remark': move.remark or move.reason,
            }
        )
    return result


def export(user, supplier, month, file_format='xlsx', *, detail=False):
    """导出供应商月度对账单（与界面查询同一口径与权限范围，附带期末合计与进项收票进度；detail=True 附加物料逐行收退货明细）。"""
    report = summary(user, supplier, month)
    partner_name = Partner.all_objects.filter(pk=report['supplier']).values_list('name', flat=True).first() or ''
    headers = [
        '供应商',
        '对账月份',
        '截至日期',
        '项目',
        '采购单',
        '期初',
        '收货',
        '退货',
        '净付款',
        '期末',
        '累计已收票',
        '已到货未收票',
    ]
    rows = [
        [
            partner_name or f'供应商 #{report["supplier"]}',
            report['month'],
            report['through'],
            row['project_name'],
            row['code'],
            row['opening'],
            row['received'],
            row['returned'],
            row['paid'],
            row['closing'],
            row['invoiced'],
            row['uninvoiced'],
        ]
        for row in report['rows']
    ]
    totals = report['totals']
    rows.append(
        [
            partner_name or f'供应商 #{report["supplier"]}',
            report['month'],
            report['through'],
            '合计',
            f'共 {len(report["rows"])} 单',
            totals['opening'],
            totals['received'],
            totals['returned'],
            totals['paid'],
            totals['closing'],
            totals['invoiced'],
            totals['uninvoiced'],
        ]
    )
    if detail:
        details = detail_rows(user, supplier, month)
        d_headers = [
            '日期',
            '类型',
            '采购单',
            '项目',
            '物料编码',
            '物料名称',
            '规格型号',
            '单位',
            '数量',
            '单价',
            '对账金额',
            '备注/送货说明',
        ]
        d_rows = [
            [
                row['date'],
                row['kind'],
                row['po_code'],
                row['project_name'],
                row['item_code'],
                row['item_name'],
                row['specification'],
                row['unit'],
                row['quantity'],
                row['unit_price'],
                row['amount'],
                row['remark'],
            ]
            for row in details
        ]
        if file_format == 'csv':
            return tabular.document(
                f'supplier-monthly-detail-{report["supplier"]}-{report["month"]}',
                d_headers,
                d_rows,
                'csv',
                numeric={8, 9, 10},
            )
        return tabular.document(
            f'supplier-monthly-detail-{report["supplier"]}-{report["month"]}',
            headers,
            rows,
            file_format,
            numeric={5, 6, 7, 8, 9, 10, 11},
            sheet_name='月度汇总',
            extra_sheets=[('收退货明细', d_headers, d_rows, {8, 9, 10})],
        )
    return tabular.document(
        f'supplier-monthly-{report["supplier"]}-{report["month"]}',
        headers,
        rows,
        file_format,
        numeric={5, 6, 7, 8, 9, 10, 11},
    )


def confirm(actor, key, data):
    from decimal import Decimal

    from . import reconciliation

    def execute(user):
        fields(data, {'supplier', 'month', 'expected_snapshot', 'counterparty_balance', 'reason'})
        reason = text(data, 'reason', default='') or '月结确认'
        supplier = identity(data.get('supplier'), 'supplier')
        # Match the normal project-before-entry locking order across every affected order.
        project_ids = PurchaseOrder.objects.filter(supplier_id=supplier).values('project_id')
        list(Project.objects.filter(pk__in=project_ids).select_for_update().order_by('pk'))
        report = summary(user, data.get('supplier'), data.get('month'))
        if data.get('expected_snapshot') != report['snapshot_hash']:
            raise Conflict('收退货或资金事实已变化，请重新查询月度对账。')
        if reconciliation.signed_number(data.get('counterparty_balance'), 'counterparty_balance') != Decimal(
            report['totals']['closing']
        ):
            raise Conflict('月度期末余额与供应商不一致，请核对原收退货或资金记录后重试。')
        created = []
        if not report['rows']:
            raise Conflict('该供应商本月没有收退货、付款或期初余额可核对。')
        has_advances = any(Decimal(row['closing']) < 0 for row in report['rows'])
        advance_count = sum(1 for row in report['rows'] if Decimal(row['closing']) < 0)
        for row in report['rows']:
            if Decimal(row['closing']) <= 0:
                # 预付负余额或零余额采购单不自动跨单抵扣或生成付款授权，财务按原单核对退款或抵扣；
                # 其余正向应付采购单正常生成本单对账授权，避免单一预付采购单阻断整月对账。
                continue
            entry = Entry.objects.select_for_update().get(pk=row['entry'])
            provisional = reconciliation.Reconciliation(
                entry=entry, kind='settlement', settlement_month=report['month']
            )
            snap = reconciliation.snapshot(provisional)
            eligible = Decimal(snap['eligible'])
            if eligible <= 0:
                continue
            result = reconciliation.create(
                user,
                str(uuid.uuid5(uuid.NAMESPACE_URL, f'{key}:entry:{entry.pk}')),
                {
                    'entry': entry.pk,
                    'kind': 'settlement',
                    'settlement_month': report['month'],
                    'counterparty_balance': snap['balance'],
                    'approved_amount': str(eligible),
                    'basis': f'供应商 {report["supplier"]} 月度核对 {report["month"]}',
                    'reason': reason,
                },
                # Same entry, kind and month under the locks held since the provisional snapshot above.
                prepared=snap,
            )
            reconciliation.action(
                user, str(uuid.uuid5(uuid.NAMESPACE_URL, f'{key}:confirm:{entry.pk}')), result['id'], {'reason': reason}
            )
            created.append(result['id'])
        AuditLog.objects.create(
            actor=user,
            operation='supplier.monthly_confirm',
            resource=f'supplier:{report["supplier"]}',
            detail={
                'report': report,
                'reconciliations': created,
                'has_advances': has_advances,
                'advance_count': advance_count,
                'reason': reason,
            },
        )
        return {'reconciliations': created, 'requires_advance_review': has_advances, 'advance_count': advance_count}

    return perform(
        actor=actor,
        key=key,
        operation='supplier.monthly_confirm',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )
