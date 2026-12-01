from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('core', '0011_p0_invoices_expenses_cockpit'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='wecom_agent_id',
            field=models.CharField(blank=True, default='', max_length=50),
        ),
        migrations.AddField(
            model_name='company',
            name='wecom_base_url',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='company',
            name='wecom_corp_id',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
        migrations.AddField(
            model_name='company',
            name='wecom_enabled',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='company',
            name='wecom_secret_encrypted',
            field=models.CharField(blank=True, default='', max_length=500),
        ),
    ]
