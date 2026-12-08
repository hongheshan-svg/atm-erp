from decimal import Decimal

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('business', '0052_bank_match_payroll_part'),
    ]

    operations = [
        migrations.AlterField(
            model_name='payment',
            name='method',
            field=models.CharField(blank=True, max_length=30),
        ),
        migrations.CreateModel(
            name='AcceptanceBill',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                (
                    'bill_type',
                    models.CharField(
                        choices=[('bank_acceptance', '银行承兑'), ('commercial_acceptance', '商业承兑')],
                        max_length=30,
                    ),
                ),
                ('direction', models.CharField(choices=[('in', '收票'), ('out', '付票')], max_length=10)),
                ('bill_no', models.CharField(max_length=64)),
                ('sub_range', models.CharField(blank=True, default='', max_length=35)),
                ('amount', models.DecimalField(decimal_places=2, default=Decimal('0.00'), max_digits=18)),
                ('trade_date', models.DateField()),
                ('issue_date', models.DateField(blank=True, null=True)),
                ('maturity_date', models.DateField(blank=True, null=True)),
                ('counterparty', models.CharField(max_length=150)),
                ('drawer', models.CharField(blank=True, default='', max_length=150)),
                ('acceptor', models.CharField(blank=True, default='', max_length=150)),
                ('payee', models.CharField(blank=True, default='', max_length=150)),
                ('account', models.CharField(blank=True, default='', max_length=100)),
                ('business_type', models.CharField(blank=True, default='', max_length=40)),
                ('note', models.CharField(blank=True, default='', max_length=500)),
                ('source', models.JSONField(blank=True, default=dict)),
                ('import_fingerprint', models.CharField(blank=True, max_length=64, null=True, unique=True)),
                ('void_reason', models.CharField(blank=True, default='', max_length=500)),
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
                    'project',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='acceptance_bills',
                        to='business.project',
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
                'db_table': 'lean_acceptance_bill',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.CreateModel(
            name='BillMatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                ('amount', models.DecimalField(decimal_places=2, default=Decimal('0.00'), max_digits=18)),
                ('reason', models.CharField(max_length=500)),
                (
                    'bill',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='matches',
                        to='business.acceptancebill',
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
                    'payment',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='bill_matches',
                        to='business.payment',
                    ),
                ),
                (
                    'reversal_of',
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='reversal',
                        to='business.billmatch',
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
                'db_table': 'lean_bill_match',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.AddIndex(
            model_name='acceptancebill',
            index=models.Index(fields=['direction', 'trade_date'], name='lean_bill_dir_date'),
        ),
        migrations.AddIndex(
            model_name='acceptancebill',
            index=models.Index(fields=['bill_type', 'maturity_date'], name='lean_bill_type_mat'),
        ),
        migrations.AddConstraint(
            model_name='acceptancebill',
            constraint=models.CheckConstraint(condition=models.Q(('amount__gt', 0)), name='lean_bill_positive'),
        ),
        migrations.AddConstraint(
            model_name='acceptancebill',
            constraint=models.UniqueConstraint(
                condition=models.Q(('void_reason', '')),
                fields=('direction', 'bill_no', 'sub_range', 'trade_date'),
                name='lean_bill_unique_active',
            ),
        ),
        migrations.AddConstraint(
            model_name='billmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(('amount__gt', 0), ('reversal_of__isnull', True)),
                    models.Q(('amount__lt', 0), ('reversal_of__isnull', False)),
                    _connector='OR',
                ),
                name='lean_bill_match_direction',
            ),
        ),
    ]
