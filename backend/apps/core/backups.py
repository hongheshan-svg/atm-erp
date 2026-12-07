"""网页数据备份与恢复（服务端）：排队、每日自动备份调度、备份文件列表 / 下载 / 删除、恢复确认。

实际的导出、打包与整库恢复由容器内执行器（scripts/container_ota.py + container_backup.py）完成，
它通过 /api/core/upgrade/agent/ 的 backup_poll / backup_report 领取和上报任务。只有执行器声明了
backup、restore 能力时页面才开放按钮；原生安装和旧镜像继续用 README 中的命令行备份。
"""

import hashlib
import hmac
import json
import re
import tarfile
from datetime import datetime

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import FileResponse
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .actions import perform
from .api import Conflict
from .models import AuditLog, BackupJob, Company, UpgradeJob
from .permissions import ADMIN, PermissionMixin, has_role, require_role
from .version import VERSION

NAME = re.compile(r'^atm-erp-backup-(\d{8}-\d{6})-(manual|scheduled|pre_restore)-(\d+)\.tar$')
DEFAULTS = {'daily': True, 'hour': 2, 'keep': 7}
OPEN = ('queued', 'running')
# 升级进入停机阶段后不再领取备份 / 恢复；仅准备好待重启（ready）时不影响。
UPGRADE_BUSY = ('queued', 'downloading', 'restarting', 'backing_up', 'installing', 'verifying')
CONFIRM_TEXT = '恢复'


def version_tuple(text):
    return tuple(map(int, str(text).split('.')))


def backup_settings():
    stored = Company.objects.filter(pk=1).values_list('backup_settings', flat=True).first() or {}
    return {**DEFAULTS, **{key: value for key, value in stored.items() if key in DEFAULTS}}


def capability():
    """返回 (是否可用, 不可用原因)。"""
    from .ota import runner_state

    if settings.OTA_MODE != 'container':
        return False, '当前部署方式不支持网页备份，请按安装说明用命令行备份与恢复。'
    runner = runner_state()
    if not runner:
        return False, '容器内升级服务未连接，暂时无法备份；请稍后刷新或检查应用容器日志。'
    if 'backup' not in (runner.get('capabilities') or []):
        return False, '当前 Docker 镜像版本较旧，不含网页备份功能；请用新版安装包更新镜像后使用（数据保留）。'
    return True, ''


def manifest_of(path):
    """备份包第一个成员是 manifest.json；读取失败的文件仍列出，但不能用于恢复。"""
    try:
        with tarfile.open(path, 'r:') as stream:
            first = stream.next()
            if first is None or first.name != 'manifest.json' or not first.isfile() or first.size > 1024 * 1024:
                return None
            data = json.loads(stream.extractfile(first).read())
        return data if data.get('format') == 'atm-erp-backup' else None
    except (OSError, ValueError, tarfile.TarError):
        return None


def archives():
    root = settings.BACKUP_ROOT
    if not root.is_dir():
        return []
    rows = []
    for path in root.iterdir():
        match = NAME.fullmatch(path.name)
        if not match or not path.is_file():
            continue
        manifest = manifest_of(path) or {}
        stamp = datetime.strptime(match[1], '%Y%m%d-%H%M%S')
        version = str(manifest.get('version', ''))
        rows.append(
            {
                'name': path.name,
                'trigger': match[2],
                'trigger_label': BackupJob.Trigger(match[2]).label,
                'created_at': manifest.get('created_at') or timezone.make_aware(stamp).isoformat(),
                'size_bytes': path.stat().st_size,
                'version': version,
                'uploads': (manifest.get('uploads') or {}).get('files'),
                'valid': bool(manifest),
                # 只能恢复同版本或更早版本的备份；更早的恢复后自动前向迁移。
                'restorable': bool(manifest)
                and bool(re.fullmatch(r'\d+\.\d+\.\d+', version))
                and version_tuple(version) <= version_tuple(VERSION),
            }
        )
    rows.sort(key=lambda row: (NAME.fullmatch(row['name'])[1], int(NAME.fullmatch(row['name'])[3])), reverse=True)
    return rows


def archive_path(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValidationError({'archive': '备份文件名无效。'})
    path = settings.BACKUP_ROOT / name
    if not path.is_file():
        raise NotFound('备份文件不存在，可能已被清理。')
    return path


def job_data(job):
    return {
        'id': job.pk,
        'kind': job.kind,
        'kind_label': job.get_kind_display(),
        'trigger': job.trigger,
        'trigger_label': job.get_trigger_display() if job.trigger else '',
        'status': job.status,
        'archive': job.archive,
        'size_bytes': job.size_bytes,
        'detail': job.detail,
        'created_at': job.created_at.isoformat(),
        'finished_at': job.finished_at.isoformat() if job.finished_at else None,
        'created_by': (job.created_by.display_name or job.created_by.username) if job.created_by_id else '系统',
    }


def busy_reason():
    if BackupJob.objects.filter(status__in=OPEN).exists():
        return '已有备份或恢复任务在进行，请等待完成。'
    if UpgradeJob.objects.filter(status__in=UPGRADE_BUSY).exists():
        return '系统正在升级，请升级完成后再操作。'
    return ''


def restore_pending():
    """升级接口用：有恢复任务排队或进行时不允许发起或重启升级。"""
    return BackupJob.objects.filter(kind=BackupJob.Kind.RESTORE, status__in=OPEN).exists()


class BackupView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        available, reason = capability()
        jobs = BackupJob.objects.select_related('created_by').order_by('-id')[:10]
        return Response(
            {
                'available': available,
                'reason': reason,
                'version': VERSION,
                'settings': backup_settings(),
                'confirm_text': CONFIRM_TEXT,
                'archives': archives(),
                'jobs': [job_data(job) for job in jobs],
                'active': next((job_data(job) for job in jobs if job.status in OPEN), None),
            }
        )

    def post(self, request):
        """立即备份（热备份，业务照常）。"""
        if request.data not in ({}, None):
            raise ValidationError('立即备份不需要参数。')

        def execute(actor):
            Company.objects.select_for_update().get(pk=1)
            available, reason = capability()
            if not available:
                raise Conflict(reason)
            busy = busy_reason()
            if busy:
                raise Conflict(busy)
            job = BackupJob.objects.create(
                kind=BackupJob.Kind.BACKUP,
                trigger=BackupJob.Trigger.MANUAL,
                created_by=actor,
                updated_by=actor,
                detail='等待升级服务领取备份任务',
            )
            AuditLog.objects.create(actor=actor, operation='system.backup.request', resource=f'backup:{job.pk}')
            return job_data(job)

        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='system.backup',
                payload={},
                authorize=lambda actor: require_role(actor, ADMIN),
                execute=execute,
            ),
            status=201,
        )


class BackupSettingsView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or set(data) != set(DEFAULTS):
            raise ValidationError('请提交每日自动备份开关、时刻和保留份数。')
        if not isinstance(data['daily'], bool):
            raise ValidationError({'daily': '请选择是否每日自动备份。'})
        hour, keep = data['hour'], data['keep']
        if type(hour) is not int or not 0 <= hour <= 23:
            raise ValidationError({'hour': '备份时刻须为 0–23 点。'})
        if type(keep) is not int or not 1 <= keep <= 60:
            raise ValidationError({'keep': '自动备份保留 1–60 份。'})
        configured = {'daily': data['daily'], 'hour': hour, 'keep': keep}

        def execute(actor):
            company = Company.objects.select_for_update().get(pk=1)
            before = backup_settings()
            company.backup_settings = configured
            company.save(update_fields=['backup_settings'])
            AuditLog.objects.create(
                actor=actor,
                operation='system.backup.settings',
                resource='company:1',
                detail={'before': before, 'after': configured},
            )
            return configured

        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='system.backup.settings',
                payload=configured,
                authorize=lambda actor: require_role(actor, ADMIN),
                execute=execute,
            )
        )


class BackupRestoreView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or set(data) != {'archive', 'password', 'confirm'}:
            raise ValidationError('请选择备份文件，输入当前密码并确认。')
        if data['confirm'] != CONFIRM_TEXT:
            raise ValidationError({'confirm': f'请输入「{CONFIRM_TEXT}」确认用备份覆盖当前全部数据。'})
        if not isinstance(data['password'], str) or not request.user.check_password(data['password']):
            raise ValidationError({'password': '当前密码不正确。'})
        name = data['archive']
        path = archive_path(name)
        manifest = manifest_of(path)
        if not manifest or not re.fullmatch(r'\d+\.\d+\.\d+', str(manifest.get('version', ''))):
            raise Conflict('该文件不是有效的备份，不能用于恢复。')
        if version_tuple(manifest['version']) > version_tuple(VERSION):
            raise Conflict(f'备份来自较新的程序版本 {manifest["version"]}，请先把系统升级到该版本或更新。')
        payload = {'archive': name}

        def execute(actor):
            Company.objects.select_for_update().get(pk=1)
            available, reason = capability()
            if not available:
                raise Conflict(reason)
            busy = busy_reason()
            if busy:
                raise Conflict(busy)
            job = BackupJob.objects.create(
                kind=BackupJob.Kind.RESTORE,
                archive=name,
                created_by=actor,
                updated_by=actor,
                detail='等待升级服务领取恢复任务；开始后系统将暂停使用',
            )
            AuditLog.objects.create(
                actor=actor,
                operation='system.restore.request',
                resource=f'backup:{job.pk}',
                detail={
                    'archive': name,
                    'backup_version': manifest['version'],
                    'backup_time': manifest.get('created_at'),
                },
            )
            return job_data(job)

        # 密码不进入幂等指纹，只用备份文件名。
        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='system.restore',
                payload=payload,
                authorize=lambda actor: require_role(actor, ADMIN),
                execute=execute,
            ),
            status=201,
        )


LINK_SALT = 'atm-erp.backup-download'
LINK_SECONDS = 300


class BackupFileView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def post(self, request, name):
        """生成 5 分钟有效的下载链接：浏览器直接流式下载大文件，不经前端内存。"""
        archive_path(name)
        token = signing.TimestampSigner(salt=LINK_SALT).sign_object({'name': name, 'user': request.user.pk})
        AuditLog.objects.create(actor=request.user, operation='system.backup.download', resource=f'backup-file:{name}')
        return Response({'url': f'/api/core/backups/download/?token={token}', 'expires_in': LINK_SECONDS})

    def delete(self, request, name):
        path = archive_path(name)

        def execute(actor):
            Company.objects.select_for_update().get(pk=1)
            if BackupJob.objects.filter(kind=BackupJob.Kind.RESTORE, status__in=OPEN, archive=name).exists():
                raise Conflict('该备份正用于恢复，不能删除。')
            path.unlink(missing_ok=True)
            AuditLog.objects.create(actor=actor, operation='system.backup.delete', resource=f'backup-file:{name}')
            return {'deleted': name}

        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='system.backup.delete',
                payload={'name': name},
                authorize=lambda actor: require_role(actor, ADMIN),
                execute=execute,
            )
        )


class BackupDownloadView(APIView):
    """凭短时签名下载；签名绑定文件名和管理员，过期或管理员失权即失效。"""

    authentication_classes = []
    permission_classes = []

    def get(self, request):
        from django.contrib.auth import get_user_model

        try:
            data = signing.TimestampSigner(salt=LINK_SALT).unsign_object(
                str(request.query_params.get('token', '')), max_age=LINK_SECONDS
            )
        except signing.BadSignature as exc:
            raise PermissionDenied('下载链接无效或已过期，请回到页面重新下载。') from exc
        user = get_user_model().objects.filter(pk=data.get('user'), is_active=True).first()
        if not user or not has_role(user, ADMIN):
            raise PermissionDenied('下载链接已失效。')
        path = archive_path(data.get('name'))
        return FileResponse(path.open('rb'), as_attachment=True, filename=path.name, content_type='application/x-tar')


# ---- 执行器接口（由 ota.AgentView 在令牌校验后调用） ----


def schedule(now=None):
    """每日到点后补一条自动备份；当天已有自动备份（无论成败）就不再重复。调用方持有公司行锁。"""
    config = backup_settings()
    if not config['daily']:
        return None
    now = timezone.localtime(now)
    if now.hour < config['hour']:
        return None
    today = BackupJob.all_objects.filter(
        kind=BackupJob.Kind.BACKUP, trigger=BackupJob.Trigger.SCHEDULED, created_at__date=now.date()
    )
    if today.exists() or busy_reason():
        return None
    return BackupJob.objects.create(
        kind=BackupJob.Kind.BACKUP, trigger=BackupJob.Trigger.SCHEDULED, detail='每日自动备份'
    )


def claim_for(job, runner_id):
    return hmac.new(
        settings.OTA_AGENT_TOKEN.encode(), f'backup:{job.pk}:{runner_id}'.encode(), hashlib.sha256
    ).hexdigest()


def finish(job, status, detail):
    job.status, job.detail, job.finished_at = status, detail[:500], timezone.now()
    job.save()


def agent_poll(data, runner):
    runner_id = data.get('runner_id')
    if not runner or runner['id'] != runner_id or 'backup' not in (runner.get('capabilities') or []):
        return {'job': None}
    with transaction.atomic():
        Company.objects.select_for_update().get(pk=1)
        running = BackupJob.objects.select_for_update().filter(status='running').order_by('id').first()
        if running:
            if data.get('busy') is True:
                return {'job': None}
            # 执行器空闲却仍有「进行中」：执行器重启或上报丢失，任务已中断。
            finish(running, 'failed', '升级服务中断，任务未完成；可重新发起。')
        if UpgradeJob.objects.filter(status__in=UPGRADE_BUSY).exists():
            return {'job': None}
        if data.get('busy') is True:
            return {'job': None}
        schedule()
        job = BackupJob.objects.select_for_update().filter(status='queued').order_by('id').first()
        if not job:
            return {'job': None}
        if job.created_by_id and (not job.created_by.is_active or not has_role(job.created_by, ADMIN)):
            finish(job, 'failed', '发起人已失去管理员权限，任务未执行')
            return {'job': None}
        claim = claim_for(job, runner_id)
        job.claim = hashlib.sha256(claim.encode()).hexdigest()
        job.status, job.detail = 'running', '升级服务已领取任务'
        job.save()
        return {
            'job': {
                'id': job.pk,
                'kind': job.kind,
                'trigger': job.trigger,
                'archive': job.archive,
                'keep': backup_settings()['keep'],
                'actor': job.created_by_id,
                'claim': claim,
            }
        }


def agent_report(data):
    if type(data.get('id')) is not int or data['id'] <= 0:
        raise ValidationError('任务编号无效。')
    status = data.get('status')
    if status not in ('running', 'succeeded', 'failed'):
        raise ValidationError('未知的任务状态。')
    with transaction.atomic():
        job = BackupJob.objects.select_for_update().filter(pk=data['id']).first()
        claim = data.get('claim')
        if (
            not job
            or not isinstance(claim, str)
            or not job.claim
            or not hmac.compare_digest(job.claim, hashlib.sha256(claim.encode()).hexdigest())
        ):
            raise PermissionDenied('任务凭据无效。')
        if job.status in ('succeeded', 'failed'):
            return {'ok': True}
        detail = str(data.get('detail') or '')[:500]
        if status == 'running':
            job.detail = detail
            job.save()
            return {'ok': True}
        if status == 'succeeded' and job.kind == BackupJob.Kind.BACKUP:
            name = data.get('archive')
            if not isinstance(name, str) or not NAME.fullmatch(name):
                raise ValidationError('备份文件名无效。')
            job.archive = name
            job.size_bytes = int(data.get('size') or 0) or None
        finish(job, status, detail)
    return {'ok': True}
