from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    """只调整里程碑节点唯一约束（已取消的任务不占节点）。

    已删除任务的数据处理放在 0045 单独的事务里：同一事务先改 lean_task 数据再改约束，
    PostgreSQL 会因外键触发器待执行而拒绝（pending trigger events），v1.8.67 升级即因此失败。
    """

    dependencies = [
        ('business', '0043_expense_project_basis'),
    ]

    operations = [
        migrations.RemoveConstraint(model_name='task', name='lean_task_project_milestone'),
        migrations.AddConstraint(
            model_name='task',
            constraint=models.UniqueConstraint(
                condition=Q(is_deleted=False) & ~Q(milestone='') & ~Q(status='cancelled'),
                fields=('project', 'milestone'),
                name='lean_task_project_milestone',
            ),
        ),
    ]
