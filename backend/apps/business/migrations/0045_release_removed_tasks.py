from django.db import migrations


def release_removed(apps, schema_editor):
    """升级前移入「已删除记录」的任务仍算在项目里（占节点、待办、排期）：统一标为已删除，释放占用；工时等事实不动。"""
    AuditLog = apps.get_model('core', 'AuditLog')
    Task = apps.get_model('business', 'Task')
    TimeDraft = apps.get_model('business', 'TimeDraft')
    removed = {}
    for resource, actor, created in AuditLog.objects.filter(
        operation='record.delete', resource__startswith='task:'
    ).values_list('resource', 'actor_id', 'created_at'):
        key = resource.split(':', 1)[1]
        if key.isdigit():
            removed[int(key)] = (actor, created)
    for task in Task.objects.filter(pk__in=list(removed), is_deleted=False):
        actor, created = removed[task.pk]
        TimeDraft.objects.filter(task=task, status='pending').update(
            status='rejected', reviewed_by_id=actor, reviewed_at=created, review_note='任务已删除，草稿自动作废'
        )
        Task.objects.filter(pk=task.pk).update(is_deleted=True, deleted_at=created, updated_by_id=actor)


class Migration(migrations.Migration):
    """释放升级前已删除任务的占用；与 0044 的约束调整分开事务执行。可重复执行：已标记删除的任务会跳过。"""

    dependencies = [
        ('business', '0044_task_milestone_release'),
        ('core', '0014_remove_feedback'),
    ]

    operations = [
        migrations.RunPython(release_removed, migrations.RunPython.noop),
    ]
