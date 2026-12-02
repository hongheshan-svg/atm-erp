import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0038_p1a_supply_efficiency'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='delivery',
            name='logistics_info',
            field=models.CharField(blank=True, default='', max_length=500),
        ),
        migrations.AddField(
            model_name='delivery',
            name='serial_numbers',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.CreateModel(
            name='DeliveryPunchItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                (
                    'stage',
                    models.CharField(
                        choices=[('fat', '出厂预验收 (FAT)'), ('sat', '现场终验收 (SAT)')],
                        default='fat',
                        max_length=10,
                    ),
                ),
                ('title', models.CharField(max_length=200)),
                (
                    'status',
                    models.CharField(
                        choices=[('open', '待整改'), ('closed', '已关闭')],
                        default='open',
                        max_length=10,
                    ),
                ),
                ('closed_at', models.DateTimeField(blank=True, null=True)),
                ('note', models.CharField(blank=True, default='', max_length=500)),
                (
                    'created_by',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'delivery',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='punch_items',
                        to='business.delivery',
                    ),
                ),
                (
                    'owner',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'updated_by',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                'db_table': 'lean_delivery_punch_item',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.AddIndex(
            model_name='deliverypunchitem',
            index=models.Index(fields=['delivery', 'status'], name='lean_punch_deliv_status'),
        ),
        migrations.AddField(
            model_name='stockmove',
            name='partner',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='outsource_moves',
                to='business.partner',
            ),
        ),
        migrations.AlterField(
            model_name='stockmove',
            name='kind',
            field=models.CharField(
                choices=[
                    ('opening', '期初'),
                    ('receipt', '采购收货'),
                    ('issue', '项目领料'),
                    ('return', '项目退料'),
                    ('purchase_return', '采购退货'),
                    ('count', '盘点'),
                    ('scrap', '旧版报废'),
                    ('rework', '送修改制'),
                    ('outsource_issue', '委外发料'),
                    ('outsource_return', '委外回料'),
                    ('receipt_reversal', '反审冲回'),
                ],
                max_length=30,
            ),
        ),
        migrations.AddIndex(
            model_name='stockmove',
            index=models.Index(
                condition=models.Q(('is_deleted', False)),
                fields=['partner', 'kind'],
                name='lean_move_partner_kind',
            ),
        ),
        migrations.AddConstraint(
            model_name='stockmove',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(('kind__in', ['outsource_issue', 'outsource_return']), _negated=True),
                    ('partner__isnull', False),
                    _connector='OR',
                ),
                name='lean_move_outsource_partner',
            ),
        ),
        migrations.AddField(
            model_name='document',
            name='item',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='documents',
                to='business.item',
            ),
        ),
        migrations.RemoveConstraint(
            model_name='document',
            name='lean_document_one_owner',
        ),
        migrations.AddConstraint(
            model_name='document',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ('expense_claim__isnull', True),
                        ('hr_request__isnull', True),
                        ('item__isnull', True),
                        ('project__isnull', False),
                        ('purchase__isnull', True),
                        ('sale__isnull', True),
                    ),
                    models.Q(
                        ('expense_claim__isnull', True),
                        ('hr_request__isnull', True),
                        ('item__isnull', True),
                        ('project__isnull', True),
                        ('purchase__isnull', True),
                        ('sale__isnull', False),
                    ),
                    models.Q(
                        ('expense_claim__isnull', True),
                        ('hr_request__isnull', True),
                        ('item__isnull', True),
                        ('project__isnull', True),
                        ('purchase__isnull', False),
                        ('sale__isnull', True),
                    ),
                    models.Q(
                        ('expense_claim__isnull', True),
                        ('hr_request__isnull', False),
                        ('item__isnull', True),
                        ('project__isnull', True),
                        ('purchase__isnull', True),
                        ('sale__isnull', True),
                    ),
                    models.Q(
                        ('expense_claim__isnull', False),
                        ('hr_request__isnull', True),
                        ('item__isnull', True),
                        ('project__isnull', True),
                        ('purchase__isnull', True),
                        ('sale__isnull', True),
                    ),
                    models.Q(
                        ('expense_claim__isnull', True),
                        ('hr_request__isnull', True),
                        ('item__isnull', False),
                        ('project__isnull', True),
                        ('purchase__isnull', True),
                        ('sale__isnull', True),
                    ),
                    _connector='OR',
                ),
                name='lean_document_one_owner',
            ),
        ),
    ]
