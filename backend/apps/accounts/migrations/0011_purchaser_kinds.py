from django.contrib.postgres.fields import ArrayField
from django.db import migrations, models

ROLE_CHOICES = [
    ('admin', '管理员'),
    ('general_manager', '总经理'),
    ('manager', '项目经理'),
    ('production_manager', '生产经理'),
    ('sales_manager', '销售经理'),
    ('purchase_manager', '采购经理'),
    ('standard_purchaser', '标准采购员'),
    ('custom_purchaser', '非标采购员'),
    ('purchaser', '采购员（未分类）'),
    ('warehouse', '仓管'),
    ('finance', '财务'),
    ('hr_admin', '人事行政'),
    ('mechanical_engineer', '机械工程师'),
    ('electrical_engineer', '电气工程师'),
    ('member', '普通成员'),
]


class Migration(migrations.Migration):
    """采购员分为标准采购员、非标采购员；原有采购员账号不改，由管理员逐个改成新岗位。"""

    dependencies = [('accounts', '0010_general_manager_role')]
    operations = [
        migrations.RemoveConstraint(model_name='user', name='lean_fixed_role'),
        migrations.AlterField(
            model_name='user',
            name='role',
            field=models.CharField(choices=ROLE_CHOICES, default='member', max_length=20),
        ),
        migrations.AlterField(
            model_name='user',
            name='additional_roles',
            field=ArrayField(
                models.CharField(choices=ROLE_CHOICES, max_length=20), default=list, blank=True, size=None
            ),
        ),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.CheckConstraint(
                condition=models.Q(role__in=[value for value, _ in ROLE_CHOICES]), name='lean_fixed_role'
            ),
        ),
    ]
