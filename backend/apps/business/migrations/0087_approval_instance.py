import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('business', '0086_logistics_expense'),
    ]

    operations = [
        migrations.CreateModel(
            name='ApprovalInstance',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('is_deleted', models.BooleanField(default=False)),
                ('deleted_at', models.DateTimeField(blank=True, null=True)),
                ('flow_key', models.CharField(max_length=40)),
                ('resource', models.CharField(max_length=80)),
                ('revision', models.PositiveIntegerField(default=1)),
                ('active', models.BooleanField(default=True)),
                ('strict_order', models.BooleanField(default=True)),
                ('steps', models.JSONField(blank=True, default=list)),
                ('current_index', models.PositiveSmallIntegerField(default=0)),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('pending', '审批中'),
                            ('approved', '已通过'),
                            ('rejected', '已驳回'),
                            ('cancelled', '已取消'),
                        ],
                        default='pending',
                        max_length=20,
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
                'db_table': 'lean_approval_instance',
                'ordering': ['-id'],
                'abstract': False,
            },
        ),
        migrations.AddIndex(
            model_name='approvalinstance',
            index=models.Index(fields=['resource', 'active'], name='lean_apr_inst_res_act'),
        ),
        migrations.AddIndex(
            model_name='approvalinstance',
            index=models.Index(fields=['flow_key', 'status'], name='lean_apr_inst_flow_st'),
        ),
        migrations.AddConstraint(
            model_name='approvalinstance',
            constraint=models.UniqueConstraint(
                condition=models.Q(('active', True), ('is_deleted', False)),
                fields=('resource',),
                name='lean_apr_inst_active_resource',
            ),
        ),
    ]
