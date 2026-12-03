from django.db import migrations, models


class Migration(migrations.Migration):
    """物料采购周期（天），只加字段、默认 0（未设置）。"""

    dependencies = [
        ('business', '0045_release_removed_tasks'),
    ]

    operations = [
        migrations.AddField(
            model_name='item',
            name='lead_days',
            field=models.PositiveSmallIntegerField(default=0),
        ),
    ]
