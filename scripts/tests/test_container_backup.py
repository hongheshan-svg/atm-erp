import importlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
backups = importlib.import_module('container_backup')
runtime = importlib.import_module('container_runtime')
ota = importlib.import_module('container_ota')

NOW = datetime(2026, 12, 7, 7, 0, 0, tzinfo=timezone.utc)


def fake_dump(argv, env):
    """模拟 pg_dump：把 -f 指定的文件写成固定内容。"""
    Path(argv[argv.index('-f') + 1]).write_bytes(b'PGDMP-fake-dump')


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.store, self.media = root / 'backups', root / 'uploads'
        (self.media / 'attachments/2026').mkdir(parents=True)
        (self.media / 'attachments/2026/a.pdf').write_bytes(b'pdf-a')
        (self.media / 'logo.png').write_bytes(b'logo')
        (self.media / '.restore-3').mkdir()  # 恢复临时目录不进备份
        (self.media / '.restore-3/stale').write_bytes(b'x')
        (self.media / 'link').symlink_to('/etc/hosts')
        size = patch.object(backups, 'database_size', return_value=1024)
        size.start()
        self.addCleanup(size.stop)
        for key, value in {'DB_HOST': 'db', 'DB_USER': 'u', 'DB_NAME': 'n', 'DB_PASSWORD': 'p'}.items():
            env = patch.dict(backups.os.environ, {key: value})
            env.start()
            self.addCleanup(env.stop)

    def make(self, trigger='manual', job_id=1, version='1.8.80', now=NOW):
        return backups.create(self.store, self.media, trigger=trigger, job_id=job_id, version=version, run=fake_dump,
                              now=now)


class CreateVerifyTests(Fixture):
    def test_archive_layout_manifest_first_and_verify(self):
        path, manifest = self.make()
        self.assertTrue(backups.NAME.fullmatch(path.name), path.name)
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')
        with tarfile.open(path) as archive:
            names = archive.getnames()
        self.assertEqual(names[:2], ['manifest.json', 'database.dump'])
        self.assertEqual(sorted(names[2:]), ['uploads/attachments/2026/a.pdf', 'uploads/logo.png'])
        self.assertEqual(manifest['uploads'], {'files': 2, 'bytes': 9})
        self.assertEqual(backups.verify(path)['version'], '1.8.80')
        self.assertEqual(sorted(p.name for p in self.store.iterdir()), [path.name])  # 无半成品

    def test_verify_rejects_tampered_dump_and_unsafe_members(self):
        path, manifest = self.make()
        bad = self.store / 'atm-erp-backup-20261207-150000-manual-2.tar'
        with tarfile.open(path) as source, tarfile.open(bad, 'w') as target:
            for member in source:
                data = source.extractfile(member).read()
                if member.name == 'database.dump':
                    data = b'tampered-dump!!'
                    member.size = len(data)
                target.addfile(member, io.BytesIO(data))
        with self.assertRaisesRegex(ValueError, '校验失败'):
            backups.verify(bad)
        evil = self.store / 'atm-erp-backup-20261207-150000-manual-3.tar'
        with tarfile.open(path) as source, tarfile.open(evil, 'w') as target:
            for member in source:
                target.addfile(member, source.extractfile(member))
            link = tarfile.TarInfo('uploads/evil')
            link.type, link.linkname = tarfile.SYMTYPE, '/etc/passwd'
            target.addfile(link)
        with self.assertRaisesRegex(ValueError, '不允许的内容'):
            backups.verify(evil)
        for name in ('../x', '/abs', 'uploads/../../x', 'other.txt', 'uploads/.previous-1/x'):
            member = tarfile.TarInfo(name)
            self.assertFalse(backups.safe_member(member), name)
        plain = self.store / 'plain.tar'
        with tarfile.open(plain, 'w') as target:
            info = tarfile.TarInfo('database.dump')
            target.addfile(info, io.BytesIO(b''))
        with self.assertRaisesRegex(ValueError, '缺少备份清单'):
            backups.read_manifest(plain)

    def test_failed_dump_leaves_nothing(self):
        def broken(argv, env):
            raise RuntimeError('pg_dump failed')

        with self.assertRaises(RuntimeError):
            backups.create(self.store, self.media, trigger='manual', job_id=5, version='1.8.80', run=broken, now=NOW)
        self.assertEqual(list(self.store.iterdir()), [])

    def test_space_check(self):
        with patch.object(backups.shutil, 'disk_usage', return_value=Mock(free=10)):
            with self.assertRaisesRegex(RuntimeError, '磁盘空间不足'):
                self.make()

    def test_prune_keeps_newest_scheduled_only(self):
        made = [self.make('scheduled', job_id=i, now=NOW.replace(day=i)) for i in range(1, 5)]
        manual, _ = self.make('manual', job_id=9, now=NOW.replace(day=1))
        safety, _ = self.make('pre_restore', job_id=10, now=NOW.replace(day=1))
        removed = backups.prune(self.store, 2)
        self.assertEqual([path.name for path in removed], [made[0][0].name, made[1][0].name])
        left = sorted(path.name for path in self.store.iterdir())
        self.assertEqual(left, sorted([made[2][0].name, made[3][0].name, manual.name, safety.name]))
        with self.assertRaises(ValueError):
            backups.prune(self.store, 0)

    def test_cleanup_removes_leftovers(self):
        self.store.mkdir()
        (self.store / 'x.tar.partial').write_bytes(b'')
        (self.store / '.work-3').mkdir()
        (self.store / '.restore-work-4').mkdir()
        keep = self.store / 'atm-erp-backup-20261207-150000-manual-2.tar'
        keep.write_bytes(b'')
        backups.cleanup(self.store)
        self.assertEqual(list(self.store.iterdir()), [keep])


class UploadSwapTests(Fixture):
    def test_stage_swap_finish_and_revert(self):
        path, _ = self.make()
        # 备份之后附件有变化
        (self.media / 'logo.png').write_bytes(b'new-logo')
        (self.media / 'added.txt').write_bytes(b'added')
        backups.stage_uploads(path, self.media, 7)
        self.assertEqual((self.media / 'logo.png').read_bytes(), b'new-logo')  # 换入前不影响现有附件
        backups.swap_uploads(self.media, 7)
        self.assertEqual((self.media / 'logo.png').read_bytes(), b'logo')
        self.assertFalse((self.media / 'added.txt').exists())
        self.assertEqual((self.media / 'attachments/2026/a.pdf').read_bytes(), b'pdf-a')
        backups.revert_uploads(self.media, 7)
        self.assertEqual((self.media / 'logo.png').read_bytes(), b'new-logo')
        self.assertEqual((self.media / 'added.txt').read_bytes(), b'added')
        self.assertFalse((self.media / '.previous-7').exists())
        backups.stage_uploads(path, self.media, 8)
        backups.swap_uploads(self.media, 8)
        backups.finish_uploads(self.media, 8)
        self.assertFalse((self.media / '.previous-8').exists())
        self.assertFalse((self.media / 'added.txt').exists())


class RestoreFlowTests(Fixture):
    def setUp(self):
        super().setUp()
        self.data = self.store.parent / 'runtime'
        self.data.mkdir()
        for name, value in [('DATA', self.data)]:
            patcher = patch.object(runtime, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.archive, _ = self.make(job_id=2, version='1.8.79')
        self.runner = object.__new__(ota.ContainerRunner)
        self.runner.directory = self.data
        self.runner.state = {'pending': [], 'runner_id': 'r' * 32}
        self.runner.url = 'http://127.0.0.1:8080'
        self.runner.control = Mock()
        self.runner.command = Mock()
        self.runner.backup_report = Mock()
        self.runner.wait_healthy = Mock()
        self.runner.program_version = Mock(return_value='1.8.80')
        self.runner.manage = Mock()
        for name, value in {'backup_dir': self.store, 'media': self.media}.items():
            patcher = patch.object(ota.ContainerRunner, name, new=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.load = patch.object(backups, 'load_database')
        self.loaded = self.load.start()
        self.addCleanup(self.load.stop)
        original = backups.create
        self.create = patch.object(backups, 'create', side_effect=lambda directory, media, **k: original(
            directory, media, trigger=k['trigger'], job_id=k['job_id'], version=k['version'], run=fake_dump,
            now=NOW.replace(hour=9)))
        self.create.start()
        self.addCleanup(self.create.stop)
        (self.media / 'logo.png').write_bytes(b'changed')

    def job(self, **extra):
        return {'id': 11, 'kind': 'restore', 'archive': self.archive.name, 'actor': 5, 'claim': 'c', **extra}

    def manage_calls(self):
        return [call.args[1:] for call in self.runner.manage.call_args_list]

    def test_success_stops_backs_up_swaps_migrates_and_records(self):
        self.runner.run_restore(self.job())
        self.assertEqual([call.args[0] for call in self.runner.control.call_args_list], ['stop', 'start'])
        self.assertEqual(self.loaded.call_count, 1)
        self.assertEqual((self.media / 'logo.png').read_bytes(), b'logo')
        calls = self.manage_calls()
        self.assertEqual(calls[0], ('migrate', '--noinput'))
        self.assertEqual(calls[1], ('init_system',))
        record = calls[2]
        self.assertEqual(record[:5], ('record_restore', '--job', '11', '--status', 'succeeded'))
        self.assertIn('pre_restore-11.tar', record[record.index('--safety') + 1])
        self.assertEqual(record[record.index('--actor') + 1], '5')
        self.assertFalse((self.data / 'maintenance.json').exists())
        self.assertFalse(any(p.name.startswith('.') for p in self.media.iterdir() if p.name != '.restore-3'))
        self.assertTrue(any('pre_restore-11' in p.name for p in self.store.iterdir()))

    def test_failure_after_database_touched_rolls_back(self):
        self.loaded.side_effect = [RuntimeError('pg_restore failed'), None]
        self.runner.run_restore(self.job())
        self.assertEqual(self.loaded.call_count, 2)  # 第二次是用恢复前备份换回
        self.assertEqual((self.media / 'logo.png').read_bytes(), b'changed')
        record = self.manage_calls()[-1]
        self.assertEqual(record[4], 'failed')
        self.assertIn('已自动换回', record[record.index('--detail') + 1])
        self.assertEqual(self.runner.control.call_args_list[-1].args[0], 'start')
        self.assertFalse((self.data / 'maintenance.json').exists())

    def test_slow_start_after_success_is_not_rolled_back(self):
        self.runner.wait_healthy.side_effect = RuntimeError('恢复后应用未通过健康检查')
        self.runner.run_restore(self.job())
        self.assertEqual(self.loaded.call_count, 1)
        self.assertEqual((self.media / 'logo.png').read_bytes(), b'logo')
        self.assertEqual(self.manage_calls()[-1][4], 'succeeded')

    def test_rollback_failure_blocks_and_keeps_app_stopped(self):
        self.loaded.side_effect = RuntimeError('database gone')
        self.runner.run_restore(self.job())
        self.assertEqual(json.loads((self.data / 'maintenance.json').read_text())['phase'], 'blocked')
        self.assertEqual(self.runner.control.call_args_list[-1].args[0], 'stop')

    def test_newer_backup_or_bad_name_refused_without_stopping(self):
        self.runner.program_version.return_value = '1.8.70'
        self.runner.run_restore(self.job())
        self.runner.control.assert_not_called()
        self.assertIn('较新的程序版本', self.runner.backup_report.call_args.args[2])
        self.runner.run_restore(self.job(archive='../../etc/passwd'))
        self.runner.control.assert_not_called()
        self.assertEqual(self.runner.backup_report.call_args.args[1], 'failed')

    def test_interrupted_restore_recovered_on_start(self):
        safety, _ = self.make('pre_restore', job_id=11)
        ota.atomic_json(self.data / 'maintenance.json', {'phase': 'restore', 'job': 11, 'archive': self.archive.name,
                                                         'actor': 5, 'safety': safety.name})
        self.runner.recover_upgrade = Mock()
        self.runner.recover()
        self.assertEqual(self.loaded.call_count, 1)
        self.assertEqual(self.manage_calls()[-1][4], 'failed')
        self.assertFalse((self.data / 'maintenance.json').exists())
        self.assertEqual(self.runner.control.call_args_list[-1].args[0], 'start')

    def test_interrupted_before_safety_backup_just_restarts(self):
        ota.atomic_json(self.data / 'maintenance.json', {'phase': 'restore', 'job': 11, 'safety': None})
        self.runner.recover_upgrade = Mock()
        self.runner.recover()
        self.loaded.assert_not_called()
        self.assertIn('数据未改动', self.manage_calls()[-1][6])
        self.assertFalse((self.data / 'maintenance.json').exists())

    def test_launcher_refuses_to_serve_during_restore(self):
        ota.atomic_json(self.data / 'maintenance.json', {'phase': 'restore', 'job': 11})
        runtime.assert_bootable()  # 初始化不阻止：由执行器负责换回
        with self.assertRaisesRegex(RuntimeError, '数据恢复尚未完成'):
            runtime.assert_serveable()


class BackupThreadTests(Fixture):
    def test_scheduled_backup_reports_and_prunes(self):
        runner = object.__new__(ota.ContainerRunner)
        runner.backup_report = Mock()
        runner.command = Mock(side_effect=lambda argv, log, **kwargs: fake_dump(argv, None))
        runner.program_version = Mock(return_value='1.8.80')
        with patch.object(ota.ContainerRunner, 'backup_dir', new=self.store), \
                patch.object(ota.ContainerRunner, 'media', new=self.media), \
                patch.object(backups, 'prune') as prune:
            runner.run_backup({'id': 4, 'kind': 'backup', 'trigger': 'scheduled', 'keep': 3, 'claim': 'c'})
        status, detail = runner.backup_report.call_args.args[1:3]
        self.assertEqual((status, detail), ('succeeded', '备份完成'))
        self.assertTrue(backups.NAME.fullmatch(runner.backup_report.call_args.kwargs['archive']))
        prune.assert_called_once_with(self.store, 3)


if __name__ == '__main__':
    unittest.main()
