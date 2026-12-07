"""网页恢复结束后由容器执行器调用：数据库此时可能已换成备份时的内容，结果直接写库而不经接口。

- 备份时刻仍在排队或进行中的备份 / 恢复任务随备份一起被带回来，一律收尾（文件在就算完成，否则算中断）；
- 写入本次恢复任务的结果（恢复成功时原任务行已不在库中，新建一条）；
- 恢复前自动备份登记为一条已完成的备份任务，便于在页面上找到；
- 写一条审计日志。发起人在备份里不存在时记在第一位在职管理员名下。
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.backups import NAME
from apps.core.models import AuditLog, BackupJob


class Command(BaseCommand):
    help = '登记网页数据恢复的结果（仅供容器执行器调用）'

    def add_arguments(self, parser):
        parser.add_argument('--job', type=int, required=True)
        parser.add_argument('--status', choices=('succeeded', 'failed'), required=True)
        parser.add_argument('--detail', default='')
        parser.add_argument('--archive', default='')
        parser.add_argument('--safety', default='')
        parser.add_argument('--actor', default='')

    def handle(self, *args, **options):
        archive, safety = options['archive'], options['safety']
        for name in (archive, safety):
            if name and not NAME.fullmatch(name):
                raise CommandError('备份文件名无效')
        users = get_user_model().objects
        actor = users.filter(pk=int(options['actor'])).first() if str(options['actor']).isdigit() else None
        if actor is None:
            actor = (
                users.filter(Q(role='admin') | Q(additional_roles__contains=['admin']), is_active=True)
                .order_by('pk')
                .first()
            )
        now = timezone.now()
        root = settings.BACKUP_ROOT
        # 备份文件名末尾是产生它的任务编号：备份时刻仍在进行的那条任务，文件在就算完成。
        produced = {
            int(match[3]): path.name
            for path in (root.iterdir() if root.is_dir() else [])
            if (match := NAME.fullmatch(path.name))
        }
        with transaction.atomic():
            for stale in BackupJob.all_objects.select_for_update().filter(status__in=('queued', 'running')):
                if stale.pk == options['job']:
                    continue
                if stale.kind == BackupJob.Kind.BACKUP and stale.pk in produced:
                    stale.status, stale.archive = 'succeeded', produced[stale.pk]
                    stale.detail = '备份完成'
                else:
                    stale.status = 'failed'
                    stale.detail = '数据恢复前未结束的任务，已随恢复收尾。'
                stale.finished_at = now
                stale.save()
            job = (
                BackupJob.all_objects.select_for_update().filter(pk=options['job'], kind=BackupJob.Kind.RESTORE).first()
            )
            if job is None:
                # 恢复成功后库里已是备份时的内容，原任务行不在了：新建一条记录结果（不复用编号，避免与序列冲突）。
                job = BackupJob(kind=BackupJob.Kind.RESTORE, created_by=actor, updated_by=actor)
            job.archive = archive
            job.status, job.detail, job.finished_at = options['status'], options['detail'][:500], now
            job.save()
            if safety and not BackupJob.all_objects.filter(archive=safety).exists():
                path = settings.BACKUP_ROOT / safety
                BackupJob.objects.create(
                    kind=BackupJob.Kind.BACKUP,
                    trigger=BackupJob.Trigger.PRE_RESTORE,
                    status='succeeded',
                    archive=safety,
                    size_bytes=path.stat().st_size if path.is_file() else None,
                    detail='恢复前自动备份',
                    finished_at=now,
                    created_by=actor,
                )
            if actor is not None:
                AuditLog.objects.create(
                    actor=actor,
                    operation='system.restore.succeeded'
                    if options['status'] == 'succeeded'
                    else 'system.restore.failed',
                    resource=f'backup:{job.pk}',
                    detail={'archive': archive, 'safety': safety, 'detail': options['detail'][:500]},
                )
        self.stdout.write(f'restore {options["status"]}')
