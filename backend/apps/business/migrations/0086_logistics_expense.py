import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('business', '0085_supplier_reconciliation_pm_review'),
    ]

    operations = [
        migrations.CreateModel(
            name='LogisticsExpense',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                (
                    'kind',
                    models.CharField(
                        choices=[('courier', '快递费'), ('freight', '物流货运')], default='courier', max_length=20
                    ),
                ),
                ('ship_date', models.DateField()),
                ('billing_month', models.CharField(max_length=7)),
                ('carrier', models.CharField(max_length=120)),
                ('waybill_no', models.CharField(blank=True, default='', max_length=80)),
                ('amount', models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ('description', models.CharField(max_length=200)),
                ('note', models.CharField(blank=True, default='', max_length=500)),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('pm_review', '待采购经理复核'),
                            ('approved', '待财务付款'),
                            ('paid', '已付款入账'),
                            ('rejected', '采购经理已退回'),
                            ('cancelled', '已作废'),
                        ],
                        default='pm_review',
                        max_length=20,
                    ),
                ),
                ('reviewed_at', models.DateTimeField(blank=True, null=True)),
                ('review_note', models.CharField(blank=True, default='', max_length=500)),
                ('paid_at', models.DateTimeField(blank=True, null=True)),
                ('pay_note', models.CharField(blank=True, default='', max_length=500)),
                ('cancel_reason', models.CharField(blank=True, default='', max_length=500)),
                (
                    'bank_record',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='logistics_expenses',
                        to='business.bankrecord',
                    ),
                ),
                (
                    'company_expense',
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='logistics_expense',
                        to='business.companyexpense',
                    ),
                ),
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
                    'entry',
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='logistics_expense',
                        to='business.entry',
                    ),
                ),
                (
                    'paid_by',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'payment',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='logistics_expenses',
                        to='business.payment',
                    ),
                ),
                (
                    'project',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='logistics_expenses',
                        to='business.project',
                    ),
                ),
                (
                    'reviewed_by',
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
                'db_table': 'lean_logistics_expense',
                'ordering': ['-id'],
                'abstract': False,
                'indexes': [
                    models.Index(fields=['billing_month', 'status'], name='lean_logexp_month_status'),
                    models.Index(fields=['carrier', 'billing_month'], name='lean_logexp_carrier_month'),
                    models.Index(fields=['waybill_no'], name='lean_logexp_waybill'),
                ],
                'constraints': [
                    models.CheckConstraint(condition=models.Q(('amount__gt', 0)), name='lean_logexp_positive'),
                ],
            },
        ),
    ]
