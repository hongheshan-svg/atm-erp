"""网页数据备份与恢复的执行部分：由容器内执行器调用，不经过 Daphne。

备份包是一个 tar：第一个成员 manifest.json（版本、时间、数据库导出的 SHA256），然后是 PostgreSQL 自定义格式的
database.dump，最后是 uploads/ 下的附件原样文件。数据库用 pg_dump 导出，本身就是一致快照，备份期间业务照常。
备份包不含 .env、密钥或运行时目录，可以下载异地保存。

恢复只用本模块校验过的备份包：先校验清单、成员路径与数据库摘要，再整库替换（重建 public schema 后 pg_restore），
附件先解到临时目录再整体换入，旧附件留到恢复成功后才删除，便于失败时换回。
"""

import hashlib
import io
import json
import os
import re
import shutil
import tarfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

FORMAT = 'atm-erp-backup'
FORMAT_VERSION = 1
NAME = re.compile(r'^atm-erp-backup-(\d{8}-\d{6})-(manual|scheduled|pre_restore)-(\d+)\.tar$')
TRIGGERS = ('manual', 'scheduled', 'pre_restore')
# 附件目录里恢复用的临时目录，备份时跳过。
SCRATCH = re.compile(r'^\.(restore|previous)-\d+$')
CHUNK = 1024 * 1024


def pg_bin(name):
    return str(Path(os.environ.get('PG_BIN', '/opt/pg/bin')) / name)


def pg_env():
    env = {**os.environ, 'PGPASSWORD': os.environ['DB_PASSWORD']}
    if Path('/opt/pg/lib').is_dir():
        env['LD_LIBRARY_PATH'] = '/opt/pg/lib'
    return env


def pg_args():
    return ['-h', os.environ['DB_HOST'], '-p', os.environ.get('DB_PORT', '5432'),
            '-U', os.environ['DB_USER'], '-d', os.environ['DB_NAME']]


def connect():
    import psycopg2

    return psycopg2.connect(host=os.environ['DB_HOST'], port=os.environ.get('DB_PORT', '5432'),
                            dbname=os.environ['DB_NAME'], user=os.environ['DB_USER'],
                            password=os.environ['DB_PASSWORD'], connect_timeout=5)


def database_size():
    with closing(connect()) as connection, connection.cursor() as cursor:
        cursor.execute('SELECT pg_database_size(current_database())')
        return cursor.fetchone()[0]


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b''):
            digest.update(chunk)
    return digest.hexdigest()


def upload_files(media):
    """附件目录下的普通文件（跳过符号链接和恢复临时目录），按相对路径排序。"""
    media = Path(media)
    if not media.is_dir():
        return []
    found = []
    for root, dirs, files in os.walk(media):
        here = Path(root)
        if here == media:
            dirs[:] = [name for name in dirs if not SCRATCH.fullmatch(name)]
        dirs[:] = [name for name in dirs if not (here / name).is_symlink()]
        for name in files:
            path = here / name
            if path.is_file() and not path.is_symlink():
                found.append(path.relative_to(media))
    return sorted(found, key=str)


def require_space(directory, required, what):
    free = shutil.disk_usage(directory).free
    if free < required:
        raise RuntimeError(f'{what}磁盘空间不足：至少需要 {required // (1024 * 1024) + 1} MiB，当前可用 '
                           f'{free // (1024 * 1024)} MiB。')


def archive_name(trigger, job_id, now=None):
    if trigger not in TRIGGERS:
        raise ValueError('未知的备份类型')
    stamp = (now or datetime.now(timezone.utc)).astimezone().strftime('%Y%m%d-%H%M%S')
    return f'atm-erp-backup-{stamp}-{trigger}-{int(job_id)}.tar'


def create(directory, media, *, trigger, job_id, version, run, now=None):
    """生成完整备份包，返回 (路径, 清单)。run(argv, env) 执行外部命令（便于写日志和测试）。"""
    directory, media = Path(directory), Path(media)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    files = upload_files(media)
    upload_bytes = sum((media / path).stat().st_size for path in files)
    # 导出文件和最终备份包同时存在一会儿：按数据库物理大小两倍加附件再留 256 MiB 估算。
    require_space(directory, database_size() * 2 + upload_bytes + 256 * CHUNK, '备份')
    name = archive_name(trigger, job_id, now)
    work = directory / f'.work-{int(job_id)}'
    partial = directory / f'{name}.partial'
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(mode=0o700)
    try:
        dump = work / 'database.dump'
        run([pg_bin('pg_dump'), *pg_args(), '-Fc', '--no-owner', '--no-acl', '-f', str(dump)], pg_env())
        manifest = {
            'format': FORMAT,
            'format_version': FORMAT_VERSION,
            'version': version,
            'created_at': (now or datetime.now(timezone.utc)).isoformat(),
            'trigger': trigger,
            'job': int(job_id),
            'database': {'file': 'database.dump', 'size': dump.stat().st_size, 'sha256': sha256(dump)},
            'uploads': {'files': len(files), 'bytes': upload_bytes},
        }
        body = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
        with tarfile.open(partial, 'w', format=tarfile.PAX_FORMAT) as archive:
            info = tarfile.TarInfo('manifest.json')
            info.size, info.mode, info.mtime = len(body), 0o600, int(datetime.now(timezone.utc).timestamp())
            archive.addfile(info, io.BytesIO(body))
            archive.add(dump, arcname='database.dump', recursive=False)
            for path in files:
                source = media / path
                if source.is_file() and not source.is_symlink():  # 热备份期间被删掉的附件直接跳过
                    archive.add(source, arcname=f'uploads/{path.as_posix()}', recursive=False)
        with partial.open('rb') as stream:
            os.fsync(stream.fileno())
        final = directory / name
        partial.replace(final)
        os.chmod(final, 0o600)
        return final, manifest
    finally:
        shutil.rmtree(work, ignore_errors=True)
        partial.unlink(missing_ok=True)


def cleanup(directory):
    """执行器启动时清掉上次中断留下的半成品。"""
    directory = Path(directory)
    if not directory.is_dir():
        return
    for entry in directory.iterdir():
        if entry.name.endswith('.partial'):
            entry.unlink(missing_ok=True)
        elif entry.is_dir() and re.fullmatch(r'\.(work|restore-work)-\d+', entry.name):
            shutil.rmtree(entry, ignore_errors=True)


def prune(directory, keep):
    """自动备份只保留最近 keep 份；手动备份和恢复前备份不在此删除。"""
    if keep < 1:
        raise ValueError('至少保留 1 份自动备份')
    scheduled = sorted(
        (entry for entry in Path(directory).iterdir()
         if (match := NAME.fullmatch(entry.name)) and match[2] == 'scheduled'),
        key=lambda entry: (NAME.fullmatch(entry.name)[1], int(NAME.fullmatch(entry.name)[3])),
    )
    removed = scheduled[:-keep]
    for entry in removed:
        entry.unlink(missing_ok=True)
    return removed


def safe_member(member):
    """只接受 manifest.json、database.dump 和 uploads/ 下的普通文件与目录，拒绝链接、设备和越界路径。"""
    name = member.name
    path = Path(name)
    if path.is_absolute() or '..' in path.parts or '\\' in name or not name:
        return False
    if name in ('manifest.json', 'database.dump'):
        return member.isfile()
    if path.parts[0] != 'uploads' or len(path.parts) < 2:
        return member.isdir() and name.rstrip('/') == 'uploads'
    if SCRATCH.fullmatch(path.parts[1]):
        return False
    return member.isfile() or member.isdir()


def read_manifest(archive):
    with tarfile.open(archive, 'r:') as stream:
        first = stream.next()
        if first is None or first.name != 'manifest.json' or not first.isfile() or first.size > CHUNK:
            raise ValueError('不是本系统生成的备份文件（缺少备份清单）。')
        manifest = json.loads(stream.extractfile(first).read())
    if manifest.get('format') != FORMAT or manifest.get('format_version') != FORMAT_VERSION:
        raise ValueError('备份文件格式不受支持。')
    if not re.fullmatch(r'\d+\.\d+\.\d+', str(manifest.get('version', ''))):
        raise ValueError('备份清单缺少程序版本。')
    return manifest


def verify(archive):
    """完整校验备份包：清单、成员路径、数据库导出摘要。返回清单。"""
    manifest = read_manifest(archive)
    digest, seen_dump = hashlib.sha256(), False
    with tarfile.open(archive, 'r:') as stream:
        for member in stream:
            if not safe_member(member):
                raise ValueError(f'备份文件含有不允许的内容：{member.name[:80]}')
            if member.name == 'database.dump':
                seen_dump = True
                source = stream.extractfile(member)
                for chunk in iter(lambda: source.read(CHUNK), b''):
                    digest.update(chunk)
    if not seen_dump or digest.hexdigest() != manifest['database']['sha256']:
        raise ValueError('备份文件中的数据库导出校验失败，文件可能已损坏。')
    return manifest


def version_tuple(text):
    return tuple(map(int, str(text).split('.')))


def extract_dump(archive, work):
    work = Path(work)
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = work / 'database.dump'
    with tarfile.open(archive, 'r:') as stream:
        member = stream.getmember('database.dump')
        with stream.extractfile(member) as source, target.open('wb') as output:
            shutil.copyfileobj(source, output, CHUNK)
    return target


def load_database(dump, run):
    """整库替换：清空 public schema 后按导出重建。调用前应用必须已经停止写入。"""
    with closing(connect()) as connection:
        connection.autocommit = True
        with connection.cursor() as cursor:
            # 断开其他连接（如残留的应用连接），否则 DROP SCHEMA 会被锁住。
            cursor.execute(
                'SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                'WHERE datname = current_database() AND pid <> pg_backend_pid()'
            )
            cursor.execute('DROP SCHEMA IF EXISTS public CASCADE')
            cursor.execute('CREATE SCHEMA public')
    run([pg_bin('pg_restore'), *pg_args(), '--no-owner', '--no-acl', '--exit-on-error', '--single-transaction',
         str(dump)], pg_env())


def stage_uploads(archive, media, job_id):
    """把备份里的附件解到 <附件目录>/.restore-<id>，尚不影响现有附件。"""
    media = Path(media)
    staging = media / f'.restore-{int(job_id)}'
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(mode=0o700, parents=True)
    with tarfile.open(archive, 'r:') as stream:
        for member in stream:
            if not member.name.startswith('uploads/') or not safe_member(member):
                continue
            relative = Path(member.name).relative_to('uploads')
            target = staging / relative
            if not target.resolve().is_relative_to(staging.resolve()):
                raise ValueError('备份中的附件路径越界。')
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with stream.extractfile(member) as source, target.open('wb') as output:
                shutil.copyfileobj(source, output, CHUNK)
            os.chmod(target, 0o600)
    return staging


def swap_uploads(media, job_id):
    """把现有附件移到 .previous-<id>，再把 .restore-<id> 的内容移入附件目录（同一文件系统内重命名）。"""
    media = Path(media)
    staging, previous = media / f'.restore-{int(job_id)}', media / f'.previous-{int(job_id)}'
    previous.mkdir(mode=0o700, exist_ok=True)
    for entry in list(media.iterdir()):
        if entry.name in (staging.name, previous.name) or SCRATCH.fullmatch(entry.name):
            continue
        entry.replace(previous / entry.name)
    for entry in list(staging.iterdir()):
        entry.replace(media / entry.name)
    staging.rmdir()


def revert_uploads(media, job_id):
    """恢复失败时换回原附件。"""
    media = Path(media)
    previous = media / f'.previous-{int(job_id)}'
    if not previous.is_dir():
        shutil.rmtree(media / f'.restore-{int(job_id)}', ignore_errors=True)
        return
    for entry in list(media.iterdir()):
        if entry.name == previous.name or SCRATCH.fullmatch(entry.name):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    for entry in list(previous.iterdir()):
        entry.replace(media / entry.name)
    previous.rmdir()
    shutil.rmtree(media / f'.restore-{int(job_id)}', ignore_errors=True)


def finish_uploads(media, job_id):
    shutil.rmtree(Path(media) / f'.previous-{int(job_id)}', ignore_errors=True)
    shutil.rmtree(Path(media) / f'.restore-{int(job_id)}', ignore_errors=True)
