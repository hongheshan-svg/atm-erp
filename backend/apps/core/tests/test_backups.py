import io
import json
import shutil
import tarfile
import tempfile
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core import backups
from apps.core.models import AuditLog, BackupJob, Company, UpgradeJob
from apps.core.version import VERSION

TOKEN = 'b' * 64
RUNNER = 'd' * 32


def write_archive(root, name, version=VERSION, manifest=True):
    path = Path(root) / name
    with tarfile.open(path, 'w') as archive:
        if manifest:
            body = json.dumps(
                {
                    'format': 'atm-erp-backup',
                    'format_version': 1,
                    'version': version,
                    'created_at': '2026-12-01T02:00:05+08:00',
                    'trigger': 'manual',
                    'uploads': {'files': 3, 'bytes': 10},
                    'database': {'sha256': '0' * 64, 'size': 4},
                }
            ).encode()
            info = tarfile.TarInfo('manifest.json')
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
        info = tarfile.TarInfo('database.dump')
        info.size = 4
        archive.addfile(info, io.BytesIO(b'PGDM'))
    return path


class BackupFixtures(TestCase):
    def setUp(self):
        cache.clear()
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = override_settings(OTA_AGENT_TOKEN=TOKEN, OTA_MODE='container', BACKUP_ROOT=self.root)
        patcher.enable()
        self.addCleanup(patcher.disable)
        Company.objects.create(pk=1)
        self.admin = User.objects.create_user(username='bk-admin', password='Secret-Pass-1', role='admin')
        self.finance = User.objects.create_user(username='bk-fin', password='p', role='finance')
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.connect()

    def connect(self, capabilities=('backup', 'restore')):
        cache.set(
            'ota.runner',
            {
                'id': RUNNER,
                'seen': timezone.now().timestamp(),
                'platform': 'linux',
                'mode': 'native',
                'execution': 'container',
                'capabilities': list(capabilities),
            },
            60,
        )

    def agent(self, data):
        response = APIClient().post('/api/core/upgrade/agent/', data, format='json', HTTP_X_OTA_TOKEN=TOKEN)
        return response

    def poll(self, busy=False):
        response = self.agent({'action': 'backup_poll', 'runner_id': RUNNER, 'busy': busy})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['job']

    def start_backup(self, key='bk-1'):
        return self.client.post('/api/core/backups/', {}, format='json', HTTP_IDEMPOTENCY_KEY=key)


class CapabilityTests(BackupFixtures):
    def test_unavailable_without_container_runner_or_capability(self):
        with override_settings(OTA_MODE='host'):
            self.assertIn('命令行', self.client.get('/api/core/backups/').data['reason'])
        self.connect(capabilities=())
        data = self.client.get('/api/core/backups/').data
        self.assertFalse(data['available'])
        self.assertIn('镜像版本较旧', data['reason'])
        self.assertEqual(self.start_backup().status_code, 409)
        cache.clear()
        self.assertIn('未连接', self.client.get('/api/core/backups/').data['reason'])

    def test_runner_poll_records_capabilities(self):
        response = self.agent(
            {
                'action': 'poll',
                'mode': 'native',
                'platform': 'linux',
                'execution': 'container',
                'runner_id': RUNNER,
                'capabilities': ['backup', 'restore', 'other'],
            }
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(cache.get('ota.runner')['capabilities'], ['backup', 'restore'])
        self.assertTrue(self.client.get('/api/core/backups/').data['available'])

    def test_admin_only(self):
        client = APIClient()
        client.force_authenticate(self.finance)
        self.assertEqual(client.get('/api/core/backups/').status_code, 403)
        self.assertEqual(
            client.post('/api/core/backups/', {}, format='json', HTTP_IDEMPOTENCY_KEY='x').status_code, 403
        )


class BackupJobTests(BackupFixtures):
    def test_manual_backup_handout_and_report(self):
        created = self.start_backup()
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(self.start_backup('bk-2').status_code, 409)  # 已有任务
        job = self.poll()
        self.assertEqual((job['kind'], job['trigger'], job['actor']), ('backup', 'manual', self.admin.pk))
        self.assertIsNone(self.poll(busy=True))
        bad = self.agent({'action': 'backup_report', 'id': job['id'], 'claim': 'x', 'status': 'succeeded'})
        self.assertEqual(bad.status_code, 403)
        name = f'atm-erp-backup-20261207-150000-manual-{job["id"]}.tar'
        ok = self.agent(
            {
                'action': 'backup_report',
                'id': job['id'],
                'claim': job['claim'],
                'status': 'succeeded',
                'detail': '备份完成',
                'archive': name,
                'size': 2048,
            }
        )
        self.assertEqual(ok.status_code, 200, ok.data)
        saved = BackupJob.objects.get(pk=job['id'])
        self.assertEqual((saved.status, saved.archive, saved.size_bytes), ('succeeded', name, 2048))
        self.assertIsNotNone(saved.finished_at)
        self.assertTrue(AuditLog.objects.filter(operation='system.backup.request').exists())

    def test_running_job_failed_when_runner_idle(self):
        self.start_backup()
        job = self.poll()
        self.assertIsNone(self.poll(busy=True))
        self.assertEqual(BackupJob.objects.get(pk=job['id']).status, 'running')
        self.poll(busy=False)
        self.assertEqual(BackupJob.objects.get(pk=job['id']).status, 'failed')

    def test_not_handed_out_during_upgrade(self):
        self.start_backup()
        UpgradeJob.objects.create(target='v9.0.0', status='installing', mode='native', platform='linux')
        self.assertIsNone(self.poll())

    def test_daily_schedule_once_per_day_after_hour(self):
        Company.objects.filter(pk=1).update(backup_settings={'daily': True, 'hour': 3, 'keep': 5})
        early = timezone.make_aware(datetime(2026, 12, 7, 2, 59))
        late = timezone.make_aware(datetime(2026, 12, 7, 3, 1))
        with patch('django.utils.timezone.now', return_value=early):
            self.assertIsNone(self.poll())
        with patch('django.utils.timezone.now', return_value=late):
            job = self.poll()
        self.assertEqual((job['trigger'], job['keep'], job['actor']), ('scheduled', 5, None))
        self.agent({'action': 'backup_report', 'id': job['id'], 'claim': job['claim'], 'status': 'failed'})
        with patch('django.utils.timezone.now', return_value=late):
            self.assertIsNone(self.poll())  # 当天失败也不重复
        Company.objects.filter(pk=1).update(backup_settings={'daily': False, 'hour': 3, 'keep': 5})
        self.assertEqual(BackupJob.objects.filter(trigger='scheduled').count(), 1)

    def test_settings_validation(self):
        url = '/api/core/backups/settings/'
        bad = self.client.post(url, {'daily': True, 'hour': 24, 'keep': 7}, format='json', HTTP_IDEMPOTENCY_KEY='s1')
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post(url, {'daily': False, 'hour': 23, 'keep': 30}, format='json', HTTP_IDEMPOTENCY_KEY='s2')
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(
            self.client.get('/api/core/backups/').data['settings'], {'daily': False, 'hour': 23, 'keep': 30}
        )


class ArchiveTests(BackupFixtures):
    def test_list_download_and_delete(self):
        name = 'atm-erp-backup-20261201-020005-scheduled-4.tar'
        write_archive(self.root, name)
        write_archive(self.root, 'atm-erp-backup-20261202-020005-manual-5.tar', version='999.0.0')
        write_archive(self.root, 'atm-erp-backup-20261203-020005-manual-6.tar', manifest=False)
        (self.root / 'other.tar').write_bytes(b'x')
        rows = self.client.get('/api/core/backups/').data['archives']
        self.assertEqual(
            [row['name'].rsplit('-', 2)[-2:] for row in rows],
            [['manual', '6.tar'], ['manual', '5.tar'], ['scheduled', '4.tar']],
        )
        self.assertEqual(
            [(row['valid'], row['restorable']) for row in rows], [(False, False), (True, False), (True, True)]
        )
        self.assertEqual(rows[2]['trigger_label'], '每日自动备份')

        link = self.client.post(f'/api/core/backups/{name}/', format='json')
        self.assertEqual(link.status_code, 200, link.data)
        download = APIClient().get(link.data['url'])
        self.assertEqual(download.status_code, 200)
        self.assertIn(name, download['Content-Disposition'])
        self.assertTrue(b''.join(download.streaming_content).startswith(b'manifest.json'))
        self.assertEqual(APIClient().get('/api/core/backups/download/?token=forged').status_code, 403)
        self.admin.role = 'finance'
        self.admin.save()
        self.assertEqual(APIClient().get(link.data['url']).status_code, 403)
        self.admin.role = 'admin'
        self.admin.save()

        self.assertEqual(self.client.post('/api/core/backups/../x/', format='json').status_code, 404)
        deleted = self.client.delete(f'/api/core/backups/{name}/', HTTP_IDEMPOTENCY_KEY='del-1')
        self.assertEqual(deleted.status_code, 200, deleted.data)
        self.assertFalse((self.root / name).exists())
        self.assertEqual(self.client.post(f'/api/core/backups/{name}/', format='json').status_code, 404)


class RestoreTests(BackupFixtures):
    name = 'atm-erp-backup-20261201-020005-manual-3.tar'

    def restore(self, **values):
        data = {'archive': self.name, 'password': 'Secret-Pass-1', 'confirm': '恢复', **values}
        return self.client.post('/api/core/backups/restore/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(values))

    def test_confirmation_password_and_version_checks(self):
        write_archive(self.root, self.name)
        self.assertEqual(self.restore(password='wrong').status_code, 400)
        self.assertEqual(self.restore(confirm='确定').status_code, 400)
        self.assertEqual(self.restore(archive='../../etc/passwd').status_code, 400)
        write_archive(self.root, self.name, version='999.0.0')
        newer = self.restore()
        self.assertEqual(newer.status_code, 409)
        self.assertIn('较新的程序版本', str(newer.data))

    def test_restore_queued_blocks_upgrade_and_handed_to_runner(self):
        write_archive(self.root, self.name)
        created = self.restore()
        self.assertEqual(created.status_code, 201, created.data)
        self.assertNotIn('password', str(AuditLog.objects.get(operation='system.restore.request').detail))
        self.assertEqual(self.start_backup().status_code, 409)
        with patch('apps.core.ota.release_info', return_value={'version': 'v9.0.0', 'assets': []}):
            upgrade = self.client.post(
                '/api/core/upgrade/', {'target': 'v9.0.0', 'confirmed': True}, format='json', HTTP_IDEMPOTENCY_KEY='up'
            )
        self.assertEqual(upgrade.status_code, 409)
        job = self.poll()
        self.assertEqual((job['kind'], job['archive'], job['actor']), ('restore', self.name, self.admin.pk))
        deleting = self.client.delete(f'/api/core/backups/{self.name}/', HTTP_IDEMPOTENCY_KEY='del')
        self.assertEqual(deleting.status_code, 409)


class RecordRestoreTests(BackupFixtures):
    def test_record_after_successful_restore(self):
        # 备份时刻仍在进行的备份任务随数据库一起被恢复回来，其文件已存在（文件名末尾是任务编号）。
        stale = BackupJob.objects.create(kind='backup', trigger='manual', status='running')
        orphan = BackupJob.objects.create(kind='backup', trigger='scheduled', status='queued')
        produced = f'atm-erp-backup-20261201-020005-manual-{stale.pk}.tar'
        safety = 'atm-erp-backup-20261207-150000-pre_restore-9999.tar'
        write_archive(self.root, produced)
        write_archive(self.root, safety)
        call_command(
            'record_restore',
            '--job',
            '9999',
            '--status',
            'succeeded',
            '--detail',
            '已恢复',
            '--archive',
            produced,
            '--safety',
            safety,
            '--actor',
            '424242',  # 发起人不在备份里：记到第一位管理员名下
            stdout=StringIO(),
        )
        stale.refresh_from_db()
        orphan.refresh_from_db()
        self.assertEqual((stale.status, stale.archive), ('succeeded', produced))
        self.assertEqual(orphan.status, 'failed')
        restore = BackupJob.objects.get(kind='restore')
        self.assertEqual((restore.status, restore.archive, restore.created_by), ('succeeded', produced, self.admin))
        self.assertEqual(BackupJob.objects.get(trigger='pre_restore').archive, safety)
        log = AuditLog.objects.get(operation='system.restore.succeeded')
        self.assertEqual(log.actor, self.admin)
        # 新建任务不占用指定编号，序列继续可用。
        self.assertEqual(self.start_backup().status_code, 201)

    def test_record_failure_updates_existing_job(self):
        job = BackupJob.objects.create(kind='restore', status='running', archive='', created_by=self.admin)
        call_command(
            'record_restore', '--job', str(job.pk), '--status', 'failed', '--detail', '已换回', stdout=StringIO()
        )
        job.refresh_from_db()
        self.assertEqual((job.status, job.detail), ('failed', '已换回'))
        self.assertEqual(BackupJob.objects.filter(kind='restore').count(), 1)
        self.assertTrue(backups.NAME.fullmatch('atm-erp-backup-20261201-020005-pre_restore-1.tar'))
