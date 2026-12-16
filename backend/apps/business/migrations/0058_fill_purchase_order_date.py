from django.db import migrations
from django.db.models.functions import TruncDate


def fill_order_date(apps, schema_editor):
    """已有采购单的下单日期取建单当天（业务时区），与此前合同上的制单日期一致。"""
    apps.get_model('business', 'PurchaseOrder')._base_manager.update(order_date=TruncDate('created_at'))


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0057_purchase_order_date'),
    ]

    operations = [migrations.RunPython(fill_order_date, migrations.RunPython.noop)]
