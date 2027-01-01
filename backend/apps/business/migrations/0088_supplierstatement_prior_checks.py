from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('business', '0087_approval_instance')]
    operations = [
        migrations.AddField(
            model_name='supplierstatement',
            name='prior_checks',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
