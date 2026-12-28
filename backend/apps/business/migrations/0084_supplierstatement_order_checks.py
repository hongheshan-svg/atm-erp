from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('business', '0083_trade_projects_open_items')]

    operations = [
        migrations.AddField(
            model_name='supplierstatement',
            name='order_checks',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
