from django.db import migrations, models

import apps.business.models.procurement


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0056_stock_document_reversal'),
    ]

    operations = [
        migrations.AddField(
            model_name='purchaseorder',
            name='order_date',
            field=models.DateField(default=apps.business.models.procurement.today),
        ),
    ]
