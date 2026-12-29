import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('business', '0084_supplierstatement_order_checks'),
    ]

    operations = [
        migrations.AlterField(
            model_name='reconciliation',
            name='status',
            field=models.CharField(
                choices=[
                    ('pm_review', '待采购经理复核'),
                    ('draft', '待确认'),
                    ('confirmed', '已确认'),
                    ('void', '已作废'),
                ],
                default='draft',
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name='reconciliation',
            name='pm_review_note',
            field=models.CharField(blank=True, default='', max_length=500),
        ),
        migrations.AddField(
            model_name='reconciliation',
            name='pm_reviewed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='reconciliation',
            name='pm_reviewed_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='+',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name='supplierstatement',
            name='review_note',
            field=models.CharField(blank=True, default='', max_length=500),
        ),
        migrations.AddField(
            model_name='supplierstatement',
            name='review_status',
            field=models.CharField(
                choices=[('pending_review', '待采购经理复核'), ('approved', '已复核'), ('rejected', '已退回')],
                default='approved',
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name='supplierstatement',
            name='reviewed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='supplierstatement',
            name='reviewed_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='+',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
