"""Compare business content independently of file format, headers, filename or row order."""

import hashlib
import json
from decimal import Decimal

from apps.core.models import ActionReceipt

from ..models import Partner, Project
from .common import location_value
from .masterdata import normalized
from .payment_terms import terms


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def normalized_record(actor, resource, raw, people):
    from .transfers import payload

    data = payload(raw, dict(people or {}))
    data.pop('group', None)
    if resource == 'purchases':
        data['lines'] = [payload(line) for line in raw['lines']]
        data.update(terms(data, Partner.objects.get(pk=data['supplier'])))
    elif resource == 'partners':
        data.update(terms(data, Partner()))
    if resource in {'sales', 'projects'}:
        data.setdefault('equipment_quantity', '1')
        data.setdefault('warranty_months', '12')
    if resource == 'projects':
        if data.get('project_type') == Project.Type.SALES:
            data.pop('project_type')  # 与旧模板的默认类型保持相同指纹。
        data['members'] = sorted(set(data.get('members', [])))
    if resource == 'time':
        data.setdefault('user', actor.pk)
    if resource == 'tasks' and 'assignees' in data:
        people = sorted(data['assignees'])
        if len(people) == 1:
            data['assignee'] = people[0]
            del data['assignees']
        else:
            data['assignees'] = people
    if resource == 'deliveries':
        manager = Project.objects.get(pk=data['project']).manager_id
        data.setdefault('installer', manager)
        data.setdefault('acceptor', manager)
    if resource == 'stocks':
        data['location'] = location_value(data, allow_new=True)
    if resource == 'items':
        for key in ('name', 'specification', 'brand', 'unit'):
            if key in data:
                data[key] = normalized(data[key])

    numeric = {
        'amount',
        'quantity',
        'unit_cost',
        'unit_price',
        'hours',
        'equipment_quantity',
        'warranty_months',
        'payment_days',
        'stock',
        'task',
        'entry',
        'document',
        'reconciliation',
    }

    def canonical(row):
        return {
            key: str(Decimal(str(value)).normalize()) if key in numeric else value
            for key, value in row.items()
            if value not in ('', None)
        }

    if 'lines' in data:
        data['lines'] = sorted((canonical(line) for line in data['lines']), key=encoded)
    return canonical(data)


def content_digest(resource, records):
    return hashlib.sha256(
        encoded(
            {
                'resource': resource,
                'rows': sorted(
                    (record['normalized'] for record in records),
                    key=encoded,
                ),
            }
        ).encode()
    ).hexdigest()


def receipt_payload(digest):
    return {'content': digest}


def imported(resource, digest):
    fingerprint = hashlib.sha256(encoded(receipt_payload(digest)).encode()).hexdigest()
    return ActionReceipt.objects.filter(
        operation='import.' + resource, fingerprint=fingerprint, result__isnull=False
    ).exists()


DUPLICATE_MESSAGE = '相同业务归属和内容已成功导入。请先核对现有记录；确需再次新增，请明确确认再次导入。'


# 涉及金额的导入逐笔查重：整批摘要只认出完全相同的一批，部分重叠的文件会把旧行重复登记。
ROW_DEDUP = {'payments', 'entries', 'reconciliations', 'invoices', 'auxiliary-purchases'}
SKIPPED = '已登记（跳过）'
SUSPECT = '疑似重复（默认跳过，勾选后仍导入）'


def _decimal(value):
    try:
        return Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None


def _pk(value):
    amount = _decimal(value)
    return int(amount) if amount is not None and amount == amount.to_integral_value() else None


def _payment(data):
    from ..models import Payment

    entry, amount, day = _pk(data.get('entry')), _decimal(data.get('amount')), data.get('date')
    if entry is None or amount is None or not day:
        return None, ''
    reference = str(data.get('reference') or '').strip()
    live = Payment.objects.filter(entry_id=entry, date=day, reversal_of__isnull=True, reversal__isnull=True).filter(
        amount__in=[amount, -amount]
    )
    found = list(live.values_list('pk', 'reference'))
    if not found:
        return None, ''
    if reference:
        same = [pk for pk, ref in found if ref == reference]
        if same:
            return 'skip', f'与已登记收付款流水 ID {same[0]}（同款项、日期、金额、流水号“{reference}”）为同一笔'
        blank = [pk for pk, ref in found if not ref]
        if not blank:
            # 同日同额但流水号不同：银行里确实是两笔，照常导入。
            return None, ''
        return (
            'suspect',
            f'与已登记收付款流水 ID {blank[0]} 同款项、同日期、同金额，原记录未填流水号，无法确认是否同一笔',
        )
    pk, ref = found[0]
    known = f'流水号“{ref}”' if ref else '未填流水号'
    return 'suspect', f'与已登记收付款流水 ID {pk}（{known}）同款项、同日期、同金额，本行未填流水号，无法确认是否同一笔'


def _entry(data):
    from ..models import Entry

    project, amount = _pk(data.get('project')), _decimal(data.get('amount'))
    if project is None or amount is None or not data.get('due_date'):
        return None, ''
    found = (
        Entry.objects.filter(
            project_id=project,
            kind='expense',
            cancelled=False,
            title=str(data.get('title') or '').strip(),
            amount=amount,
            due_date=data['due_date'],
        )
        .values_list('pk', flat=True)
        .first()
    )
    # 费用没有流水号可比，现实中也可能有两笔完全相同的费用（同日两张同额差旅票），只标疑似、由用户决定。
    return (
        ('suspect', f'与已登记费用款项 ID {found} 同项目、同名称、同金额、同到期日，可能是同一笔')
        if found
        else (None, '')
    )


def _reconciliation(data):
    from ..models import Reconciliation

    entry, amount = _pk(data.get('entry')), _decimal(data.get('approved_amount'))
    if entry is None or amount is None:
        return None, ''
    found = (
        Reconciliation.objects.filter(
            entry_id=entry,
            kind=data.get('kind') or 'settlement',
            approved_amount=amount,
            settlement_month=str(data.get('settlement_month') or ''),
        )
        .exclude(status='void')
        .values_list('code', flat=True)
        .first()
    )
    # 同额分次核准（如预付款两次各 50%）是正常业务，只标疑似、由用户决定。
    return (
        ('suspect', f'与未作废对账单 {found} 同款项、同类型、同核准金额、同结算月份，可能是同一笔')
        if found
        else (None, '')
    )


def _invoice_partner(data):
    """与 create_invoice 一致：未填往来单位时由销售单、采购单或收付款节点带出。"""
    from ..models import Entry, PurchaseOrder, SalesOrder

    if data.get('partner'):
        return Partner.objects.filter(code=data['partner']).values_list('pk', flat=True).first()
    if data.get('sale'):
        return SalesOrder.objects.filter(code=data['sale']).values_list('customer_id', flat=True).first()
    if data.get('purchase'):
        return PurchaseOrder.objects.filter(code=data['purchase']).values_list('supplier_id', flat=True).first()
    entry = _pk(data.get('entry'))
    if entry is not None:
        path = 'project__sale__customer_id' if data.get('direction') == 'output' else 'purchase__supplier_id'
        return Entry.objects.filter(pk=entry).values_list(path, flat=True).first()
    return None


def _invoice(data):
    from ..models import Invoice

    number, partner, amount = data.get('invoice_number'), _invoice_partner(data), _decimal(data.get('amount'))
    if not number or partner is None or amount is None:
        return None, ''
    found = list(
        Invoice.objects.filter(direction=data.get('direction'), partner_id=partner, invoice_number=number).values_list(
            'amount', 'void_reason'
        )
    )
    active = next((value for value, voided in found if not voided), None)
    if active is not None:
        if active == amount:
            return 'skip', f'发票 {number} 已在台账登记'
        return 'skip', f'发票 {number} 已在台账登记，但台账含税金额 {active:.2f} 与本行 {amount:.2f} 不一致，请核对'
    if found:
        return 'suspect', f'发票 {number} 曾登记后作废（{found[0][1]}），请确认是否需要重新登记'
    return None, ''


def _auxiliary(data):
    from ..models import AuxiliaryPurchase

    amount = _decimal(data.get('amount'))
    if amount is None or not data.get('date'):
        return None, ''
    found = (
        AuxiliaryPurchase.objects.filter(
            cancelled=False,
            date=data['date'],
            name=str(data.get('name') or '').strip(),
            specification=str(data.get('specification') or '').strip(),
            vendor=str(data.get('vendor') or '').strip(),
            amount=amount,
        )
        .values_list('pk', flat=True)
        .first()
    )
    # 同一天同样的东西买两次也可能，只标疑似、由用户决定。
    return ('suspect', f'与已登记辅料 ID {found} 同日期、同名称规格、同供应商、同金额') if found else (None, '')


CHECKS = {
    'payments': _payment,
    'entries': _entry,
    'reconciliations': _reconciliation,
    'invoices': _invoice,
    'auxiliary-purchases': _auxiliary,
}


def row_duplicates(resource, records):
    """逐行判断是否已登记：{行号: (skip|suspect, 说明)}。

    skip 为可确认的同一笔，一律跳过；suspect 无法自动确认（如未填流水号），默认跳过，由用户逐行勾选后仍可导入。
    同一文件里内容完全相同的后一行也按疑似重复处理。只读取 normalized（预览已校验过的业务内容）。
    """
    if resource not in ROW_DEDUP:
        return {}
    result, seen = {}, {}
    for record in records:
        data = record.get('normalized')
        if data is None:
            continue
        verdict, reason = CHECKS[resource](data)
        if verdict is None:
            key = encoded(data)
            if key in seen:
                # 同一文件里流水号（发票号码）也相同的重复行必是同一笔；没有流水号的可能是两笔，交给用户确认。
                verdict = 'skip' if data.get('reference') or data.get('invoice_number') else 'suspect'
                reason = f'与本文件第 {seen[key]} 行内容完全相同'
            else:
                seen[key] = record['row']
        if verdict:
            result[record['row']] = (verdict, f'第 {record["row"]} 行：{reason}')
    return result
