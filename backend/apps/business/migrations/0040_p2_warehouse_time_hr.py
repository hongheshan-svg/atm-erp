import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0039_p1b_eng_prints_ledger'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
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
                    ('transfer', '库位调拨'),
                    ('receipt_reversal', '反审冲回'),
                ],
                max_length=30,
            ),
        ),
        migrations.CreateModel(
            name='TimeDraft',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                ('date', models.DateField()),
                ('hours', models.DecimalField(decimal_places=2, max_digits=6)),
                ('reason', models.CharField(blank=True, default='', max_length=500)),
                (
                    'status',
                    models.CharField(
                        choices=[('pending', '待确认'), ('confirmed', '已确认入账'), ('rejected', '已驳回')],
                        default='pending',
                        max_length=20,
                    ),
                ),
                ('reviewed_at', models.DateTimeField(blank=True, null=True)),
                ('review_note', models.CharField(blank=True, default='', max_length=300)),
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
                    'task',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='time_drafts',
                        to='business.task',
                    ),
                ),
                (
                    'time_entry',
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='draft',
                        to='business.timeentry',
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
                (
                    'user',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='time_drafts',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                'db_table': 'lean_time_draft',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.AddIndex(
            model_name='timedraft',
            index=models.Index(fields=['status', 'date'], name='lean_time_draft_status_date'),
        ),
        migrations.AddConstraint(
            model_name='timedraft',
            constraint=models.CheckConstraint(
                condition=models.Q(('hours__gt', 0), ('hours__lte', 24)),
                name='lean_time_draft_hours_range',
            ),
        ),
        migrations.CreateModel(
            name='StocktakeBatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                ('code', models.CharField(max_length=30, unique=True)),
                ('location', models.CharField(blank=True, default='', max_length=80)),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('draft', '草稿盘点中'),
                            ('submitted', '待审核过账'),
                            ('approved', '已审核过账'),
                            ('cancelled', '已取消'),
                        ],
                        default='draft',
                        max_length=20,
                    ),
                ),
                ('note', models.CharField(blank=True, default='', max_length=500)),
                ('approved_at', models.DateTimeField(blank=True, null=True)),
                ('cancel_reason', models.CharField(blank=True, default='', max_length=500)),
                (
                    'approved_by',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to=settings.AUTH_USER_MODEL,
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
                'db_table': 'lean_stocktake_batch',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.CreateModel(
            name='StocktakeLine',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                ('book_quantity', models.DecimalField(decimal_places=3, default=0, max_digits=18)),
                ('counted_quantity', models.DecimalField(blank=True, decimal_places=3, max_digits=14, null=True)),
                ('variance_quantity', models.DecimalField(decimal_places=3, default=0, max_digits=18)),
                ('note', models.CharField(blank=True, default='', max_length=300)),
                (
                    'batch',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='lines',
                        to='business.stocktakebatch',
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
                    'stock',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='stocktake_lines',
                        to='business.stock',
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
                'db_table': 'lean_stocktake_line',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.AddConstraint(
            model_name='stocktakeline',
            constraint=models.UniqueConstraint(
                condition=models.Q(('is_deleted', False)),
                fields=('batch', 'stock'),
                name='lean_stocktake_batch_stock',
            ),
        ),
        migrations.AddConstraint(
            model_name='stocktakeline',
            constraint=models.CheckConstraint(
                condition=models.Q(('counted_quantity__isnull', True), ('counted_quantity__gte', 0), _connector='OR'),
                name='lean_stocktake_counted_nonneg',
            ),
        ),
        migrations.AddField(
            model_name='hrpayrollperiod',
            name='run_type',
            field=models.CharField(
                choices=[('monthly', '月度薪资'), ('bonus', '年终奖 / 专项奖金')],
                default='monthly',
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name='hrpayrollperiod',
            name='attendance_period',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='payroll_periods',
                to='business.hrattendanceperiod',
            ),
        ),
        migrations.AlterField(
            model_name='hrpayrollperiod',
            name='month',
            field=models.CharField(max_length=7),
        ),
        migrations.AddConstraint(
            model_name='hrpayrollperiod',
            constraint=models.UniqueConstraint(
                condition=models.Q(('is_deleted', False)),
                fields=('month', 'run_type'),
                name='lean_hr_payroll_month_type',
            ),
        ),
    ]
