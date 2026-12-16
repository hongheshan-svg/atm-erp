import calendar
from datetime import date
from decimal import Decimal

from django.db import migrations
from django.db.models import Q, Sum

ZERO = Decimal('0')


def backfill(apps, schema_editor):
    """升级前已确认的月度对账只记在审计日志里：每家每月取最近一次补成登记，免得升级后全部显示未对账。

    对账生成的付款授权已全部作废的不补。
    """
    AuditLog = apps.get_model('core', 'AuditLog')
    Partner = apps.get_model('business', 'Partner')
    Payment = apps.get_model('business', 'Payment')
    Reconciliation = apps.get_model('business', 'Reconciliation')
    SupplierStatement = apps.get_model('business', 'SupplierStatement')
    suppliers = set(Partner._base_manager.values_list('pk', flat=True))
    seen = set()
    for log in AuditLog._base_manager.filter(operation='supplier.monthly_confirm').order_by('-id').iterator():
        report = log.detail.get('report') or {}
        supplier, month, totals = report.get('supplier'), report.get('month'), report.get('totals') or {}
        if supplier not in suppliers or not month or (supplier, month) in seen:
            continue
        seen.add((supplier, month))
        created = log.detail.get('reconciliations') or []
        if created and not Reconciliation._base_manager.filter(pk__in=created).exclude(status='void').exists():
            continue
        start = date.fromisoformat(f'{month}-01')
        end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
        # 确认当时已按本月对账单付掉的部分，不算“对账单以外的付款”。
        authorized = (
            Payment._base_manager.filter(
                Q(reconciliation__settlement_month=month) | Q(reversal_of__reconciliation__settlement_month=month),
                entry__purchase__supplier_id=supplier,
                date__range=(start, end),
                created_at__lt=log.created_at,
            ).aggregate(total=Sum('amount'))['total']
            or ZERO
        )
        amounts = {key: Decimal(totals.get(key) or '0') for key in ('opening', 'received', 'returned', 'paid', 'closing')}
        row = SupplierStatement._base_manager.create(
            supplier_id=supplier,
            month=month,
            **amounts,
            paid_outside=amounts['paid'] - authorized,
            reason=log.detail.get('reason') or '月结确认',
            created_by_id=log.actor_id,
            updated_by_id=log.actor_id,
        )
        SupplierStatement._base_manager.filter(pk=row.pk).update(created_at=log.created_at)


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0059_supplier_statement'),
        ('core', '0018_backup_jobs'),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
