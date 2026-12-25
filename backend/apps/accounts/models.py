from django.contrib.auth.models import AbstractUser
from django.contrib.postgres.fields import ArrayField
from django.db import models, transaction


class User(AbstractUser):
    class Role(models.TextChoices):
        ADMIN = 'admin', '管理员'
        GENERAL_MANAGER = 'general_manager', '总经理'
        MANAGER = 'manager', '项目经理'
        PRODUCTION_MANAGER = 'production_manager', '生产经理'
        SALES_MANAGER = 'sales_manager', '销售经理'
        PURCHASE_MANAGER = 'purchase_manager', '采购经理'
        STANDARD_PURCHASER = 'standard_purchaser', '标准采购员'
        CUSTOM_PURCHASER = 'custom_purchaser', '非标采购员'
        # 分成标准、非标以前的老账号；保留到管理员改成新岗位为止，新账号不能再选。
        PURCHASER = 'purchaser', '采购员（未分类）'
        WAREHOUSE = 'warehouse', '仓管'
        FINANCE = 'finance', '财务'
        HR_ADMIN = 'hr_admin', '人事行政'
        MECHANICAL_ENGINEER = 'mechanical_engineer', '机械工程师'
        ELECTRICAL_ENGINEER = 'electrical_engineer', '电气工程师'
        MEMBER = 'member', '普通成员'

    groups = None
    user_permissions = None
    display_name = models.CharField(max_length=80, blank=True)
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.MEMBER)
    additional_roles = ArrayField(models.CharField(max_length=20, choices=Role.choices), default=list, blank=True)
    hourly_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    management_reports = models.BooleanField(default=False)
    wecom_userid = models.CharField(max_length=100, blank=True, default='')
    department = models.CharField(max_length=80, blank=True, default='')
    hire_date = models.DateField(null=True, blank=True)
    probation_end_date = models.DateField(null=True, blank=True)
    contract_end_date = models.DateField(null=True, blank=True)

    def save(self, *args, **kwargs):
        # set_password 留下的明文标记在 save 后才清空：据此判断本次改了密码（网页重设、本人修改、服务器
        # changepassword 都经过这里），提交后解除连续输错密码造成的登录暂停，新密码立即可用。
        password_changed = self._password is not None
        super().save(*args, **kwargs)
        if password_changed:
            from .login_guard import clear_login_lock

            username = self.username
            transaction.on_commit(lambda: clear_login_lock(username))

    class Meta:
        db_table = 'lean_user'
        ordering = ['id']
        constraints = [
            models.CheckConstraint(condition=models.Q(hourly_cost__gte=0), name='lean_nonnegative_hourly_cost'),
            models.UniqueConstraint(
                fields=['wecom_userid'],
                condition=~models.Q(wecom_userid=''),
                name='lean_user_wecom_userid_unique',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    role__in=[
                        'admin',
                        'general_manager',
                        'manager',
                        'production_manager',
                        'sales_manager',
                        'purchase_manager',
                        'standard_purchaser',
                        'custom_purchaser',
                        'purchaser',
                        'warehouse',
                        'finance',
                        'hr_admin',
                        'mechanical_engineer',
                        'electrical_engineer',
                        'member',
                    ]
                ),
                name='lean_fixed_role',
            ),
        ]
