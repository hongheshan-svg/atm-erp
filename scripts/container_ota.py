"""In-container OTA, with no Docker API, root privileges or host service."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import container_backup as backups
import container_runtime as runtime
from ota_runner import Runner, atomic_json, download, file_hash, trusted_asset, unpack
from release_install import native_dependencies

JOB_DIR = re.compile(r'^job-([0-9]+)$')


def _job_id(path):
    match = JOB_DIR.fullmatch(path.name)
    return int(match.group(1)) if match else None


def _active_job_name(directory):
    active_file = directory / 'active.json'
    if not active_file.is_file():
        return None
    try:
        release = json.loads(active_file.read_text()).get('release')
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(release, str) or not release:
        return None
    parts = Path(release).parts
    return parts[0] if parts and JOB_DIR.fullmatch(parts[0]) else None


def _protected_jobs(directory):
    protected = set()
    active = _active_job_name(directory)
    if active:
        protected.add(active)
    state_file = directory / 'state.json'
    if state_file.is_file():
        try:
            state = json.loads(state_file.read_text())
        except (OSError, ValueError):
            state = {}
        for key in ('prepared', 'inflight'):
            item = state.get(key)
            if isinstance(item, dict) and item.get('id') is not None:
                protected.add(f'job-{item["id"]}')
    return protected


def prune_releases(directory, *, log=None):
    """删除已被新版本替代的历史 job-*/release 目录；严格保留当前 active、待重启 prepared 与所有备份和日志。"""
    active = _active_job_name(directory)
    if not active:
        return []
    protected = _protected_jobs(directory)
    removed = []
    for entry in sorted(directory.iterdir(), key=lambda path: _job_id(path) or 0):
        if not entry.is_dir() or _job_id(entry) is None or entry.name in protected:
            continue
        release = entry / 'release'
        if release.is_dir():
            try:
                shutil.rmtree(release)
                removed.append(release)
            except OSError as exc:
                if log is not None:
                    print(f'历史版本目录清理失败（{entry.name}/release）：{type(exc).__name__}', file=log, flush=True)
    return removed


def prune_backups(directory, *, keep_backups=3):
    """按需清理过旧的升级备份目录，始终至少保留最近 keep_backups 份及当前生效/进行中任务对应的备份。"""
    if keep_backups < 1:
        raise ValueError('keep_backups 至少为 1，禁止清空全部备份。')
    protected = _protected_jobs(directory)
    candidates = []
    for entry in directory.iterdir():
        job_num = _job_id(entry)
        if entry.is_dir() and job_num is not None and (entry / 'backup').is_dir():
            candidates.append((job_num, entry))
    candidates.sort(key=lambda item: item[0])
    keep = {entry.name for _, entry in candidates[-keep_backups:]} | protected
    removed = []
    for _, entry in candidates:
        if entry.name in keep:
            continue
        backup = entry / 'backup'
        shutil.rmtree(backup)
        removed.append(backup)
    return removed


class ContainerRunner(Runner):
    execution = 'container'
    capabilities = ('backup', 'restore')
    backup_thread = None

    def __init__(self):
        config = runtime.DATA / 'config.json'
        atomic_json(config, {key: value for key, value in os.environ.items() if key in (
            'SECRET_KEY', 'OTA_AGENT_TOKEN', 'DB_HOST', 'DB_PORT', 'DB_NAME', 'DB_USER', 'DB_PASSWORD',
            'REDIS_URL', 'MEDIA_ROOT', 'ALLOWED_HOSTS', 'APP_ENVIRONMENT', 'OTA_MODE',
        )})
        super().__init__(SimpleNamespace(mode='native', root=runtime.BASE, config=config,
                                        state_dir=runtime.DATA, url='http://127.0.0.1:8080'))

    def control(self, action, log):
        command = ['supervisorctl', '-c', '/etc/supervisord.conf']
        status = subprocess.run([*command, 'status', 'daphne'], capture_output=True, text=True, timeout=15)
        fields = status.stdout.split()
        if len(fields) >= 2 and ((action == 'start' and fields[1] in ('RUNNING', 'STARTING'))
                                or (action == 'stop' and fields[1] in ('STOPPED', 'EXITED', 'FATAL'))):
            return
        self.command([*command, action, 'daphne'], log, timeout=45)

    def phase(self, value, job):
        atomic_json(runtime.DATA / 'maintenance.json', {'phase': value, 'job': job['id']})

    def is_prepared(self, job):
        prepared = self.state.get('prepared', {})
        return prepared.get('id') == job['id'] and prepared.get('target') == job['target']

    # ---- 网页数据备份与恢复 ----

    @property
    def backup_dir(self):
        return runtime.DATA / 'backups'

    @property
    def media(self):
        return Path(os.environ.get('MEDIA_ROOT', '/app/uploads'))

    def program_version(self):
        return '.'.join(map(str, runtime.version(runtime.selected()[0])))

    def backup_api(self, data, attempts=3):
        for attempt in range(attempts):
            try:
                return self.api({**data, 'action': data['action']})
            except OSError:
                if attempt == attempts - 1:
                    raise
                time.sleep(2)

    def backup_report(self, job, status, detail='', **extra):
        try:
            self.backup_api({'action': 'backup_report', 'id': job['id'], 'claim': job['claim'],
                             'status': status, 'detail': detail[:480], **extra})
        except OSError:
            pass  # 服务端会在执行器下次轮询（不忙）时把卡住的任务标为中断。

    def maintenance(self):
        busy = self.backup_thread is not None and self.backup_thread.is_alive()
        job = self.backup_api({'action': 'backup_poll', 'runner_id': self.state['runner_id'], 'busy': busy}).get('job')
        if not job or busy:
            return
        if job.get('kind') == 'backup':
            self.backup_thread = threading.Thread(target=self.run_backup, args=(job,), daemon=True)
            self.backup_thread.start()
        elif job.get('kind') == 'restore':
            self.run_restore(job)

    def runner_command(self, log):
        return lambda argv, env: self.command(argv, log, env=env, timeout=6 * 3600)

    def run_backup(self, job):
        """热备份：业务照常，pg_dump 自身保证数据库快照一致。"""
        self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.backup_dir / 'backup.log').open('a') as log:
            print(f'--- 备份任务 {job["id"]}（{job.get("trigger")}）', file=log, flush=True)
            try:
                self.backup_report(job, 'running', '正在导出数据库并打包附件，业务可照常使用')
                path, manifest = backups.create(self.backup_dir, self.media, trigger=job.get('trigger', 'manual'),
                                                job_id=job['id'], version=self.program_version(),
                                                run=self.runner_command(log))
                if job.get('trigger') == 'scheduled':
                    backups.prune(self.backup_dir, int(job.get('keep') or 7))
                self.backup_report(job, 'succeeded', '备份完成', archive=path.name, size=path.stat().st_size)
            except Exception as exc:
                print(f'{type(exc).__name__}: {exc}', file=log, flush=True)
                message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                self.backup_report(job, 'failed', f'备份失败：{message}。详见运行时卷 backups/backup.log')

    def manage(self, log, *args):
        backend, python, _ = runtime.selected()
        self.command([python, 'manage.py', *args], log, cwd=backend, timeout=3600)

    def record_restore(self, log, journal, status, detail):
        """恢复后数据库可能已换成备份时的内容，结果直接写库（不经接口），并修正备份里残留的进行中任务。"""
        self.manage(log, 'record_restore', '--job', str(journal['job']), '--status', status, '--detail', detail[:480],
                    '--archive', journal.get('archive', ''), '--safety', journal.get('safety') or '',
                    '--actor', str(journal.get('actor') or ''))

    def wait_healthy(self):
        for _ in range(60):
            try:
                with urllib.request.urlopen(self.url + '/api/health/', timeout=3) as response:
                    if response.status == 200:
                        return
            except (OSError, ValueError):
                pass
            time.sleep(2)
        raise RuntimeError('恢复后应用未通过健康检查')

    def restore_journal(self, **values):
        journal = {**runtime.journal(), **values}
        atomic_json(runtime.DATA / 'maintenance.json', journal)
        return journal

    def rollback_restore(self, log, journal):
        """用恢复前自动备份把数据库和附件换回去；附件若已换入则直接换回原目录。"""
        job_id = journal['job']
        backups.revert_uploads(self.media, job_id)
        safety = self.backup_dir / journal['safety']
        work = self.backup_dir / f'.restore-work-{job_id}'
        dump = backups.extract_dump(safety, work / 'rollback')
        backups.load_database(dump, self.runner_command(log))
        self.manage(log, 'migrate', '--noinput')
        shutil.rmtree(work, ignore_errors=True)

    def run_restore(self, job):
        """停机整库恢复：校验 → 停止应用 → 恢复前自动备份 → 换数据库与附件 → 前向迁移 → 启动。失败自动换回。"""
        job_id = job['id']
        log_path = self.backup_dir / f'restore-{job_id}.log'
        self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        stopped = touched = restored = False
        journal = {}
        with log_path.open('a') as log:
            try:
                name = str(job.get('archive', ''))
                if not backups.NAME.fullmatch(name) or not (self.backup_dir / name).is_file():
                    raise ValueError('备份文件不存在或名称无效')
                archive = self.backup_dir / name
                self.backup_report(job, 'running', '正在校验备份文件')
                manifest = backups.verify(archive)
                if backups.version_tuple(manifest['version']) > backups.version_tuple(self.program_version()):
                    raise ValueError(f'备份来自较新的程序版本 {manifest["version"]}，请先把系统升级到该版本或更新')
                backups.require_space(self.media, int(manifest['uploads']['bytes']) + 64 * backups.CHUNK, '附件恢复')
                backups.require_space(self.backup_dir, int(manifest['database']['size']) * 2, '数据库恢复')
                self.backup_report(job, 'running', '正在停止业务服务并生成恢复前备份')
                journal = self.restore_journal(phase='restore', job=job_id, archive=name, actor=job.get('actor'),
                                               safety=None)
                stopped = True
                self.control('stop', log)
                safety, _ = backups.create(self.backup_dir, self.media, trigger='pre_restore', job_id=job_id,
                                           version=self.program_version(), run=self.runner_command(log))
                journal = self.restore_journal(safety=safety.name)
                dump = backups.extract_dump(archive, self.backup_dir / f'.restore-work-{job_id}')
                backups.stage_uploads(archive, self.media, job_id)
                touched = True
                backups.load_database(dump, self.runner_command(log))
                backups.swap_uploads(self.media, job_id)
                self.manage(log, 'migrate', '--noinput')
                self.manage(log, 'init_system')
                self.record_restore(log, journal, 'succeeded',
                                    f'已恢复到备份 {name}（{manifest["created_at"][:19]}）；恢复前数据已备份为 {safety.name}')
                backups.finish_uploads(self.media, job_id)
                shutil.rmtree(self.backup_dir / f'.restore-work-{job_id}', ignore_errors=True)
                (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
                restored = True
                self.control('start', log)
                self.wait_healthy()
            except Exception as exc:
                print(f'{type(exc).__name__}: {exc}', file=log, flush=True)
                message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                if restored:
                    # 恢复已完成并登记，只是启动或健康检查慢：不能再「换回」。
                    print('恢复已完成，等待应用启动', file=log, flush=True)
                elif touched:
                    self.fail_restore(log, journal, f'恢复失败（{message}），已自动换回恢复前的数据。')
                elif stopped:
                    if journal.get('safety'):
                        shutil.rmtree(self.backup_dir / f'.restore-work-{job_id}', ignore_errors=True)
                    shutil.rmtree(self.media / f'.restore-{job_id}', ignore_errors=True)
                    (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
                    self.control('start', log)
                    self.backup_report(job, 'failed', f'恢复未执行（{message}），数据未改动。')
                else:
                    self.backup_report(job, 'failed', f'恢复未执行（{message}），数据未改动。')

    def fail_restore(self, log, journal, detail):
        try:
            self.rollback_restore(log, journal)
            self.record_restore(log, journal, 'failed', detail)
            (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
        except Exception as exc:  # 换回也失败：保持停机，禁止在不完整的数据上启动
            print(f'换回失败 {type(exc).__name__}: {exc}', file=log, flush=True)
            self.restore_journal(phase='blocked')
            try:
                self.control('stop', log)
            except subprocess.SubprocessError:
                pass
            return
        # 数据已换回：启动失败只记日志，Supervisor 会继续拉起应用。
        try:
            self.control('start', log)
        except subprocess.SubprocessError as exc:
            print(f'启动应用失败 {type(exc).__name__}', file=log, flush=True)

    def recover(self):
        journal = runtime.journal()
        if journal.get('phase') == 'restore':
            # 恢复过程中容器被重启：已生成恢复前备份就整体换回，否则数据还没动过，直接清理后启动。
            with (self.backup_dir / f'restore-{journal.get("job")}.log').open('a') as log:
                if journal.get('safety'):
                    self.fail_restore(log, journal, '恢复过程中服务被中断，已自动换回恢复前的数据。')
                else:
                    shutil.rmtree(self.media / f'.restore-{journal.get("job")}', ignore_errors=True)
                    try:
                        self.record_restore(log, journal, 'failed', '恢复开始前服务被中断，数据未改动。')
                    except subprocess.SubprocessError:
                        pass
                    (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
                    self.control('start', log)
        backups.cleanup(self.backup_dir)
        self.recover_upgrade()

    def recover_upgrade(self):
        phase = runtime.journal().get('phase')
        inflight = self.state.get('inflight')
        with (self.directory / 'recovery.log').open('a') as log:
            if phase == 'backup':
                # No migration has begun. Restore availability before attempting HTTP reports.
                self.control('start', log)
                (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
            elif phase in ('migrating', 'blocked'):
                self.control('stop', log)
                if inflight:
                    self.phase('blocked', inflight)
            elif phase == 'verifying':
                try:
                    if not inflight or runtime.version(runtime.selected()[0]) != tuple(
                            map(int, inflight['target'].lstrip('v').split('.'))):
                        raise RuntimeError('无法确认已切换的目标版本')
                    self.control('start', log)
                    completed = self.state.get('terminal') == inflight['id']
                    if not completed:
                        self.report(inflight, 'verifying', '升级进程恢复，重新核验已切换的新版本',
                                    str(self.directory / f'job-{inflight["id"]}/backup'))
                    self.verify(inflight)
                    self.report(inflight, 'succeeded', '中断恢复后已确认新版本健康',
                                str(self.directory / f'job-{inflight["id"]}/backup'))
                    (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
                    self.state.pop('inflight', None)
                    self.save()
                    prune_releases(self.directory, log=log)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    atomic_json(runtime.DATA / 'maintenance.json', {
                        'phase': 'blocked', 'job': runtime.journal().get('job'),
                    })
                    self.control('stop', log)
        # A prepared package is inert. Recover this waiting state across container recreation.
        if not phase and inflight and self.is_prepared(inflight):
            self.state.pop('inflight')
            self.save()
        super().recover()

    def reserve_space(self, required):
        if shutil.disk_usage(self.directory).free < required:
            raise RuntimeError(f'升级磁盘空间不足，至少需要 {required // (1024 * 1024) + 1} MiB 可用空间；未开始迁移')

    def check_backup_space(self):
        import psycopg2
        with closing(psycopg2.connect(host=os.environ['DB_HOST'], port=os.environ.get('DB_PORT', '5432'),
                             dbname=os.environ['DB_NAME'], user=os.environ['DB_USER'],
                             password=os.environ['DB_PASSWORD'], connect_timeout=5)) as connection:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_database_size(current_database())')
                database_size = cursor.fetchone()[0]
        uploads = sum(path.stat().st_size for path in Path(
            os.environ.get('MEDIA_ROOT', '/app/uploads')).rglob('*') if path.is_file())
        # Conservative estimate; not a reservation against concurrent disk writers.
        self.reserve_space(database_size * 2 + uploads + 512 * 1024 * 1024)

    def verify(self, job):
        for _ in range(60):
            try:
                with urllib.request.urlopen(self.url + '/api/health/', timeout=3) as response:
                    if json.load(response).get('version') == job['target'].lstrip('v'):
                        return
            except (OSError, ValueError):
                pass
            time.sleep(2)
        raise RuntimeError('新版本健康检查未通过，不会自动回退数据库')

    def dispatch(self, job):
        if self.is_prepared(job):
            if tuple(self.state['prepared']['source']) != self.running_version():
                self.state.pop('prepared')
                self.save()
                self.report(job, 'failed', '运行版本已变化，已取消旧的待重启更新；未开始迁移')
                return
            if job['status'] == 'ready':
                return
            if job['status'] == 'downloading':
                self.report(job, 'ready', '新版本已准备完成，等待管理员重启生效')
                return
            if job['status'] == 'restarting':
                self.execute(job)
                return
        super().dispatch(job)

    def prepare(self, target, log, job):
        manifest = json.loads((target / 'INSTALL-MANIFEST.json').read_text())
        if manifest.get('container_runtime') != 1:
            raise ValueError('目标包不兼容当前容器运行时，请按文档更新基础镜像；不会强行迁移')
        dependencies = native_dependencies(target)
        self.command([sys.executable, '-m', 'venv', target / '.venv'], log)
        python = target / '.venv/bin/python'
        self.command([python, '-m', 'pip', 'install', *dependencies], log,
                     progress=lambda seconds: self.report(job, 'downloading', f'正在离线安装预编译依赖 · {seconds} 秒'))
        self.command([python, 'manage.py', 'check'], log, cwd=target / 'backend')

    def backup(self, directory, log):
        self.command(['/opt/pg/bin/pg_dump', '-h', os.environ['DB_HOST'], '-p', os.environ.get('DB_PORT', '5432'),
                      '-U', os.environ['DB_USER'], '-d', os.environ['DB_NAME'], '-Fc', '--no-owner', '--no-acl',
                      '-f', directory / 'database.dump'], log,
                     env={**os.environ, 'PGPASSWORD': os.environ['DB_PASSWORD'], 'LD_LIBRARY_PATH': '/opt/pg/lib'})
        with tarfile.open(directory / 'uploads.tar', 'w') as archive:
            archive.add(os.environ.get('MEDIA_ROOT', '/app/uploads'), arcname='uploads')
        shutil.copyfile(self.config, directory / 'config.json')
        for name in ('database.dump', 'uploads.tar', 'config.json'):
            with (directory / name).open('rb') as stream:
                os.fsync(stream.fileno())
        backend, _, _ = runtime.selected()
        atomic_json(directory / 'manifest.json', {
            'version': '.'.join(map(str, runtime.version(backend))),
            'sha256': {name: file_hash(directory / name) for name in ('database.dump', 'uploads.tar', 'config.json')},
        })

    def execute(self, job):
        folder = self.directory / f'job-{job["id"]}'
        restarting = job.get('status') == 'restarting'
        if restarting and not self.is_prepared(job):
            self.report(job, 'failed', '已准备的更新状态丢失，未开始备份或迁移，请重新下载更新')
            return
        folder.mkdir(mode=0o700, exist_ok=restarting)
        backup = folder / 'backup'
        self.state['inflight'] = job
        prepared = self.state.get('prepared', {})
        if restarting:
            self.state.pop('prepared', None)
        self.save()
        stopped = migrated = backed_up = False
        with (folder / 'upgrade.log').open('a') as log:
            try:
                current = self.running_version()
                target_version = tuple(map(int, job['target'].lstrip('v').split('.')))
                if target_version <= current:
                    raise ValueError('拒绝重复安装或降级')
                if restarting and tuple(prepared['source']) != current:
                    raise ValueError('运行版本已变化，请重新下载更新')
                asset = trusted_asset(job, 'native', 'linux')
                archive = folder / 'package.zip'
                if not restarting:
                    self.reserve_space(asset['size'] + 3 * 1024 ** 3)
                    self.report(job, 'downloading', '正在下载并校验容器内更新包，无需宿主机执行器')
                    download(asset, archive, lambda size, total: self.report(
                        job, 'downloading', f'下载并校验程序包：{size * 100 // total}%'))
                    target = unpack(archive, folder / 'release', job['target'], 'native', 'linux')
                    self.prepare(target, log, job)
                    self.state['prepared'] = {'id': job['id'], 'target': job['target'], 'source': current}
                    self.save()
                    self.report(job, 'ready', '新版本已准备完成，等待管理员重启生效；当前服务未停止')
                    return
                if file_hash(archive) != asset['sha256']:
                    raise ValueError('已准备的升级包校验失败，请重新下载更新')
                target = folder / 'release' / f'atm-erp-{job["target"]}-linux-native'
                if runtime.version(target / 'backend') != target_version or not (target / '.venv/bin/python').is_file():
                    raise ValueError('已准备的更新不完整，请重新下载更新')
                self.check_backup_space()
                backup.mkdir(mode=0o700)
                self.report(job, 'backing_up', '正在暂停业务服务并备份数据库、附件及配置')
                self.phase('backup', job)
                stopped = True
                self.control('stop', log)
                self.backup(backup, log)
                backed_up = True
                self.report(job, 'installing', '完整备份已完成，开始前向迁移', str(backup))
                self.phase('migrating', job)
                migrated = True
                self.command([target / '.venv/bin/python', 'manage.py', 'migrate', '--noinput'], log,
                             cwd=target / 'backend')
                self.command([target / '.venv/bin/python', 'manage.py', 'init_system'], log,
                             cwd=target / 'backend')
                atomic_json(runtime.DATA / 'active.json', {'release': str(target.relative_to(runtime.DATA))})
                runtime.frontend(target / 'frontend/dist')
                self.phase('verifying', job)
                self.control('start', log)
                self.report(job, 'verifying', '新版本已启动，正在验证运行版本', str(backup))
                self.verify(job)
                self.report(job, 'succeeded', '新版本已启动且已持久化，刷新页面即可使用', str(backup))
                (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
                # Only the reproducible download and superseded release copies are disposable.
                # Keep active code, logs and all backups.
                try:
                    archive.unlink(missing_ok=True)
                except OSError as exc:
                    print(f'下载缓存清理失败：{type(exc).__name__}', file=log, flush=True)
                prune_releases(self.directory, log=log)
            except Exception as exc:
                print(f'{type(exc).__name__}: {exc}', file=log, flush=True)
                if migrated:
                    self.phase('blocked', job)
                    try:
                        self.control('stop', log)
                    except subprocess.SubprocessError:
                        pass
                else:
                    if stopped:
                        try:
                            self.control('start', log)
                        except subprocess.SubprocessError:
                            # Keep the journal and inflight task for the supervised worker's recovery.
                            raise
                    (runtime.DATA / 'maintenance.json').unlink(missing_ok=True)
                self.report(job, 'failed',
                            ('迁移已开始，已停止应用，禁止自动回退。' if migrated else '升级未完成，数据库迁移尚未开始。')
                            + f'请检查 runtime 卷日志：job-{job["id"]}/upgrade.log', str(backup) if backed_up else '')
            finally:
                if runtime.journal().get('phase') != 'backup':
                    self.state.pop('inflight', None)
                self.save()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Container OTA worker and runtime cleanup')
    sub = parser.add_subparsers(dest='command')
    prune_cmd = sub.add_parser('prune', help='Prune superseded OTA release directories and old backups')
    prune_cmd.add_argument('--keep-backups', type=int, default=3, help='Number of newest backups to keep (min 1)')
    prune_cmd.add_argument('--data-dir', type=Path, default=runtime.DATA, help='Runtime data directory')
    args = parser.parse_args(argv)
    if args.command == 'prune':
        removed_releases = prune_releases(args.data_dir)
        removed_backups = prune_backups(args.data_dir, keep_backups=args.keep_backups)
        print(
            json.dumps(
                {
                    'removed_releases': [str(path) for path in removed_releases],
                    'removed_backups': [str(path) for path in removed_backups],
                },
                ensure_ascii=False,
            )
        )
        return
    if os.environ.get('OTA_MODE', 'container') == 'container':
        ContainerRunner().serve()
    else:
        # Supervisor keeps the optional worker idle for explicit legacy/disabled mode.
        while True:
            time.sleep(3600)


if __name__ == '__main__':
    os.umask(0o077)
    main()
