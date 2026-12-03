from django.db import migrations, models
from django.db.models import Q


def release_removed(apps, schema_editor):
    """已移入「已删除记录」的任务仍留在库里，释放它们占用的里程碑节点，节点可以重新创建（原节点记在删除日志快照里）。"""
    AuditLog = apps.get_model('core', 'AuditLog')
    Task = apps.get_model('business', 'Task')
    ids = [
        int(resource.split(':', 1)[1])
        for resource in AuditLog.objects.filter(operation='record.delete', resource__startswith='task:').values_list(
            'resource', flat=True
        )
        if resource.split(':', 1)[1].isdigit()
    ]
    if ids:
        Task.objects.filter(pk__in=ids).exclude(milestone='').update(milestone='')


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0043_expense_project_basis'),
        ('core', '0014_remove_feedback'),
    ]

    operations = [
        migrations.RunPython(release_removed, migrations.RunPython.noop),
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
