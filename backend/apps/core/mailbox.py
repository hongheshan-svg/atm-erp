"""公司邮箱收信：用和发件相同的邮箱、授权码，经加密的 IMAP 读收件箱。

只读不改：不标已读、不移动、不删除。启用时从当时的最新一封开始，以前的信不读。先只看信头，由业务判断和 ERP
有没有关系，有关系的才取正文和附件；无关的信不保存。
"""

import imaplib
import re
import ssl
from email import message_from_bytes, policy

from .crypto import decrypt_secret
from .models import Company

TIMEOUT = 20
BATCH = 100  # 一次最多看几封，其余下次接着看
MAX_BYTES = 25 * 1024 * 1024
imaplib.Commands.setdefault('ID', ('AUTH',))


class MailboxError(Exception):
    """收不了信，原因可以给人看。"""


def _login(settings, password):
    try:
        server = imaplib.IMAP4_SSL(
            settings['imap_host'], settings['imap_port'], ssl_context=ssl.create_default_context(), timeout=TIMEOUT
        )
    except (OSError, ssl.SSLError, imaplib.IMAP4.error) as exc:
        raise MailboxError('连不上收信服务器，请检查地址和端口') from exc
    try:
        server.login(settings['address'], password)
        try:
            # 网易等邮箱要求客户端先报名称，否则拒绝打开收件箱。
            server._simple_command('ID', '("name" "atm-erp" "version" "1")')
        except imaplib.IMAP4.error:
            pass
        status, _ = server.select('INBOX', readonly=True)
        if status != 'OK':
            raise MailboxError('打不开收件箱，请在邮箱设置里开启 IMAP')
    except imaplib.IMAP4.error as exc:
        _close(server)
        raise MailboxError('收信登录失败，请检查授权码，并在邮箱设置里开启 IMAP') from exc
    except OSError as exc:
        _close(server)
        raise MailboxError('收信服务器断开了') from exc
    except MailboxError:
        _close(server)
        raise
    return server


def _close(server):
    try:
        server.logout()
    except (OSError, imaplib.IMAP4.error):
        pass


def _status(server, name):
    """UIDVALIDITY 或 UIDNEXT；服务器没有给时返回 0。"""
    _, values = server.response(name)
    text = (values or [None])[0]
    return int(text) if text and str(text, 'ascii', 'ignore').isdigit() else 0


def _fetch(server, uid, part):
    status, data = server.uid('FETCH', str(uid), f'(RFC822.SIZE {part})')
    body = next((row for row in data or [] if isinstance(row, tuple)), None) if status == 'OK' else None
    if body is None:
        return None, 0
    text = b' '.join(row[0] if isinstance(row, tuple) else row for row in data if row)
    size = re.search(rb'RFC822\.SIZE (\d+)', text)
    return message_from_bytes(body[1], policy=policy.default), int(size[1]) if size else 0


def ready(company=None):
    company = company or Company.objects.filter(pk=1).first()
    saved = (company.mail_settings if company else None) or {}
    return bool(saved.get('receive') and saved.get('imap_host') and saved.get('address'))


def check():
    """连接测试；返回收件箱里能不能读。"""
    company = Company.objects.get(pk=1)
    server = _login(company.mail_settings, decrypt_secret(company.mail_password_encrypted, 'mail', '发件邮箱授权码'))
    _close(server)


def collect(wanted, keep):
    """看一遍新信。wanted(信头) 为真才取全文交给 keep(信, 大小)，太大的只交信头。返回看过几封。

    keep 成功后才记住进度；同一封信因中断重读时，由 keep 按信的编号去重。
    """
    company = Company.objects.filter(pk=1).first()
    if not ready(company):
        return 0
    saved = company.mail_settings
    place = f'{saved["imap_host"]}|{saved["address"]}'
    server = _login(saved, decrypt_secret(company.mail_password_encrypted, 'mail', '发件邮箱授权码'))
    try:
        validity, upcoming = _status(server, 'UIDVALIDITY'), _status(server, 'UIDNEXT')
        state = company.mail_state or {}
        if state.get('place') != place or state.get('validity') != validity:
            # 第一次收，或换了邮箱：从现在开始。
            if not upcoming:
                _, data = server.uid('SEARCH', None, 'ALL')
                upcoming = max((int(uid) for uid in (data[0] or b'').split()), default=0) + 1
            _remember(place, validity, upcoming - 1)
            return 0
        last = state['last']
        status, data = server.uid('SEARCH', None, f'UID {last + 1}:*')
        if status != 'OK':
            raise MailboxError('收信服务器没有给出新邮件')
        # “n:*” 在没有新信时也会返回最后一封。
        uids = sorted(int(uid) for uid in (data[0] or b'').split() if int(uid) > last)[:BATCH]
        for uid in uids:
            head, size = _fetch(server, uid, 'BODY.PEEK[HEADER]')
            if head is not None and wanted(head):
                full = _fetch(server, uid, 'BODY.PEEK[]')[0] if size <= MAX_BYTES else None
                keep(full or head, size)
            _remember(place, validity, uid)
        return len(uids)
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailboxError('收信途中断开了，下次接着收') from exc
    finally:
        _close(server)


def _remember(place, validity, last):
    Company.objects.filter(pk=1).update(mail_state={'place': place, 'validity': validity, 'last': last})
