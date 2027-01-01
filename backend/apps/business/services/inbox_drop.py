"""服务器文件夹：把共享文件夹里的文件自动收进收件目录。

每个目录在 INBOX_DROP_ROOT 下有一个“编号-名称”的子文件夹。放进去的文件以管理员指定的人的名义收下，权限、
核对和入账与这个人在网页上传完全一样；收下的移到“已收/日期”，收不了的移到“未收”并附上原因。
"""

import hashlib
import logging
import os
import re
import stat
import time
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.utils import timezone
from rest_framework.exceptions import APIException

from ..models import InboxFile, InboxFolder
from . import bank_suggest, inbox, sheets

logger = logging.getLogger(__name__)

SETTLE = 5  # 隔几秒看两次，大小和时间都没变才算复制完
MAX_FILES = 50
MAX_SECONDS = 600
MAX_ROUNDS = 40
TAKEN, REFUSED, REASON = '已收', '未收', '.原因.txt'
PARTIAL = ('.tmp', '.part', '.crdownload', '.download', '.lnk', '.url')


def root():
    return Path(settings.INBOX_DROP_ROOT) if settings.INBOX_DROP_ROOT else None


def problem():
    """服务器文件夹用不了的原因，给管理员看；可用时为空。"""
    base = root()
    if base is None:
        return '这台服务器还没有配置共享文件夹'
    if not base.is_dir():
        return '配置的共享文件夹不存在'
    return '' if os.access(base, os.W_OK | os.X_OK) else '系统没有权限写共享文件夹'


def _place(base, folder):
    """目录改名后仍按编号找到原来的子文件夹。"""
    found = [path for path in base.glob(f'{folder.pk}-*') if path.is_dir() and not path.is_symlink()]
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', folder.name).strip('. ') or '收件目录'
    return sorted(found)[0] if found else base / f'{folder.pk}-{name}'


def place(folder):
    """子文件夹名，给管理员看。"""
    return _place(root(), folder).name if not problem() else ''


def _free(target):
    """同名文件不覆盖，后面加序号。"""
    path, number = target, 1
    while os.path.lexists(path):
        number += 1
        path = target.with_name(f'{target.stem} ({number}){target.suffix}')
    return path


def _move(path, folder, reason=''):
    target = folder / REFUSED if reason else folder / TAKEN / f'{timezone.localdate():%Y-%m-%d}'
    target.mkdir(parents=True, exist_ok=True)
    moved = _free(target / path.name)
    os.rename(path, moved)
    if reason:
        moved.with_name(moved.name + REASON).write_text(f'没有收下：{reason}\n改好后重新放回上一级文件夹。\n', 'utf-8')


def _candidates(folder):
    """文件夹这一层的普通文件；隐藏文件、没下载完的和链接不碰。"""
    found = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith(('.', '~$')) or name.lower().endswith(PARTIAL) or name in {'Thumbs.db', 'desktop.ini'}:
                continue
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                found[Path(entry.path)] = (info.st_size, info.st_mtime_ns)
    return found


def _content(path):
    handle = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(handle, 'rb') as file:
        return file.read(sheets.MAX_DOCUMENT + 1)


def _finish(user, result):
    """流水多时一次入不完，接着做完。"""
    for _ in range(MAX_ROUNDS):
        if not result['more']:
            return True
        result = inbox.process(user, result['id'], {'since': result['since']}, unattended=True, designated=True)
    return not result['more']


def receive(folder, name, content, mailed_from=''):
    """以目录指定的人的名义收下一份。返回收不了的原因；返回 None 表示已经收下、下一轮接着处理。"""
    folder = (
        InboxFolder.objects.select_related('drop_user')
        .filter(pk=folder.pk, is_active=True, drop_user_id=folder.drop_user_id, drop_user__is_active=True)
        .first()
    )
    if (
        not folder
        or not inbox.can_drop(folder.drop_user, folder)
        or (mailed_from and mailed_from not in folder.mail_from)
    ):
        return '投递人、来源或目录权限已变更，请检查目录设置'
    digest = hashlib.sha256(content).hexdigest()
    saved = InboxFile.objects.filter(folder=folder, sha256=digest).first()
    user = folder.drop_user
    try:
        if saved is None:
            finished = _finish(
                user,
                inbox.upload(
                    user,
                    f'drop:{uuid4()}',
                    folder.pk,
                    ContentFile(content, name=name),
                    unattended=True,
                    mailed_from=mailed_from,
                    designated=True,
                ),
            )
        elif saved.processed_at is None:
            # 上次收下了但没处理完（目录正忙或服务中断）。
            finished = _finish(user, inbox.process(user, saved.pk, {}, unattended=True, designated=True))
        else:
            return ''
        if not finished:
            return None
    except APIException as exc:
        if InboxFile.objects.filter(folder=folder, sha256=digest).exists():
            return None
        return bank_suggest.message(exc.detail).rstrip('。')
    return ''


def _take(folder, path):
    reason = receive(folder, path.name, _content(path))
    if reason is not None:
        _move(path, path.parent, reason)


def _ready_folders():
    rows = InboxFolder.objects.filter(is_active=True, drop_user__isnull=False).select_related('drop_user')
    return [folder for folder in rows if folder.drop_user.is_active and inbox.can_drop(folder.drop_user, folder)]


def prepare():
    """给每个启用的目录建好子文件夹。"""
    if problem():
        return []
    places = []
    for folder in _ready_folders():
        path = _place(root(), folder)
        path.mkdir(exist_ok=True)
        places.append((folder, path))
    return places


def scan():
    """后台巡查：收一遍所有子文件夹，返回收了几份。"""
    waiting = [(folder, _candidates(path)) for folder, path in prepare()]
    if not any(files for _, files in waiting):
        return 0
    time.sleep(SETTLE)
    started, count = time.monotonic(), 0
    for folder, before in waiting:
        for path, seen in sorted(before.items()):
            if count >= MAX_FILES or time.monotonic() - started > MAX_SECONDS:
                return count
            try:
                info = path.lstat()
                if (info.st_size, info.st_mtime_ns) != seen or not stat.S_ISREG(info.st_mode):
                    continue
                _take(folder, path)
                count += 1
            except OSError:
                logger.exception('服务器文件夹里的文件没有收下：目录 %s', folder.pk)
    return count
