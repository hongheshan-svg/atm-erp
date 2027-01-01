from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('business', '0088_supplierstatement_prior_checks')]
    operations = [
        migrations.AddField(
            model_name='chatitem',
            name='delivery_status',
            field=models.CharField(blank=True, default='', max_length=16),
        ),
    ]
