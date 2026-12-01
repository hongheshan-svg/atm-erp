import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import F, Q


def seed_hr_code_rule(apps, schema_editor):
    CodeRule = apps.get_model('core', 'CodeRule')
    # 仅在已初始化的现有库升级时补齐默认编号规则；全新空库仍交由 init_system 统一创建。
    if CodeRule.objects.exists():
        CodeRule.objects.get_or_create(key='hr_request', defaults={'prefix': 'HR'})


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0033_receivable_trigger_quote_estimate'),
        ('core', '0010_feedback'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='HRRequest',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                ('code', models.CharField(max_length=30, unique=True)),
                (
                    'category',
                    models.CharField(
                        choices=[
                            ('leave', '请假'),
                            ('business_trip', '出差'),
                            ('outing', '外出'),
                            ('overtime', '加班'),
                        ],
                        max_length=20,
                    ),
                ),
                (
                    'leave_type',
                    models.CharField(
                        blank=True,
                        choices=[
                            ('annual', '年假'),
                            ('personal', '事假'),
                            ('sick', '病假'),
                            ('comp', '调休'),
                            ('marriage', '婚假'),
                            ('maternity', '产假/陪产假'),
                            ('bereavement', '丧假'),
                            ('other', '其他假期'),
                        ],
                        max_length=20,
                    ),
                ),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('draft', '草稿'),
                            ('pending', '待审批'),
                            ('approved', '已批准'),
                            ('rejected', '已驳回'),
                            ('cancelled', '已取消'),
                        ],
                        default='draft',
                        max_length=20,
                    ),
                ),
                ('start_date', models.DateField()),
                ('start_half', models.CharField(choices=[('am', '上午'), ('pm', '下午')], default='am', max_length=2)),
                ('end_date', models.DateField()),
                ('end_half', models.CharField(choices=[('am', '上午'), ('pm', '下午')], default='pm', max_length=2)),
                ('duration_days', models.DecimalField(decimal_places=1, default=0, max_digits=6)),
                ('duration_hours', models.DecimalField(decimal_places=1, default=0, max_digits=6)),
                ('destination', models.CharField(blank=True, max_length=150)),
                (
                    'transport',
                    models.CharField(
                        blank=True,
                        choices=[
                            ('train', '高铁/火车'),
                            ('flight', '飞机'),
                            ('car', '自驾/公车'),
                            ('other', '其他'),
                        ],
                        max_length=20,
                    ),
                ),
                ('estimated_cost', models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True)),
                ('reason', models.CharField(max_length=500)),
                ('handover_note', models.CharField(blank=True, max_length=300)),
                ('submitted_at', models.DateTimeField(blank=True, null=True)),
                ('decided_at', models.DateTimeField(blank=True, null=True)),
                ('decision_note', models.CharField(blank=True, max_length=500)),
                ('returned_early', models.BooleanField(default=False)),
                ('actual_end_date', models.DateField(blank=True, null=True)),
                ('actual_end_half', models.CharField(blank=True, choices=[('am', '上午'), ('pm', '下午')], max_length=2)),
                ('actual_days', models.DecimalField(blank=True, decimal_places=1, max_digits=6, null=True)),
                ('actual_hours', models.DecimalField(blank=True, decimal_places=1, max_digits=6, null=True)),
                ('return_note', models.CharField(blank=True, max_length=500)),
                ('returned_at', models.DateTimeField(blank=True, null=True)),
                ('cancel_reason', models.CharField(blank=True, max_length=500)),
                ('cancelled_at', models.DateTimeField(blank=True, null=True)),
                (
                    'applicant',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='hr_requests',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'approver',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='hr_approvals',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'cancelled_by',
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
                    'decided_by',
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
                        related_name='hr_requests',
                        to='business.project',
                    ),
                ),
                (
                    'returned_by',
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
                'db_table': 'lean_hr_request',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.AddIndex(
            model_name='hrrequest',
            index=models.Index(fields=['applicant', 'status', 'start_date'], name='lean_hr_applicant_status'),
        ),
        migrations.AddIndex(
            model_name='hrrequest',
            index=models.Index(fields=['approver', 'status'], name='lean_hr_approver_status'),
        ),
        migrations.AddIndex(
            model_name='hrrequest',
            index=models.Index(fields=['start_date', 'end_date'], name='lean_hr_date_range'),
        ),
        migrations.AddConstraint(
            model_name='hrrequest',
            constraint=models.CheckConstraint(
                condition=Q(end_date__gt=F('start_date'))
                | (Q(end_date=F('start_date')) & (Q(start_half='am') | Q(end_half='pm'))),
                name='lean_hr_date_order',
            ),
        ),
        migrations.AddConstraint(
            model_name='hrrequest',
            constraint=models.CheckConstraint(
                condition=Q(duration_days__gt=0) | Q(duration_hours__gt=0),
                name='lean_hr_positive_duration',
            ),
        ),
        migrations.AddConstraint(
            model_name='hrrequest',
            constraint=models.CheckConstraint(
                condition=Q(estimated_cost__isnull=True) | Q(estimated_cost__gte=0),
                name='lean_hr_nonneg_cost',
            ),
        ),
        migrations.RemoveConstraint(model_name='document', name='lean_document_one_owner'),
        migrations.AddField(
            model_name='document',
            name='hr_request',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='documents',
                to='business.hrrequest',
            ),
        ),
        migrations.AddConstraint(
            model_name='document',
            constraint=models.CheckConstraint(
                condition=(
                    Q(project__isnull=False, sale__isnull=True, purchase__isnull=True, hr_request__isnull=True)
                    | Q(project__isnull=True, sale__isnull=False, purchase__isnull=True, hr_request__isnull=True)
                    | Q(project__isnull=True, sale__isnull=True, purchase__isnull=False, hr_request__isnull=True)
                    | Q(project__isnull=True, sale__isnull=True, purchase__isnull=True, hr_request__isnull=False)
                ),
                name='lean_document_one_owner',
            ),
        ),
        migrations.RunPython(seed_hr_code_rule, migrations.RunPython.noop),
    ]
