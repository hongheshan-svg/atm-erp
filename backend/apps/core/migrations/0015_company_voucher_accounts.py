from django.db import migrations, models


class Migration(migrations.Migration):
    """公司凭证科目对照，只加字段、默认空（使用默认科目）。"""

    dependencies = [
        ('core', '0014_remove_feedback'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='voucher_accounts',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
