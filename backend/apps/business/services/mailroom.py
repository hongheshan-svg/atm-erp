"""来信：认出是哪家客户或供应商、回的是哪封信，交给负责的人看。

系统不按来信内容自动做任何事：发件人可以伪造，尤其是改收款账号的信，要按档案里的电话核实。
"""

import hashlib
import logging
import re
from datetime import UTC, timedelta
from email.utils import parseaddr
from pathlib import Path
from uuid import uuid4

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core import mail, mailbox
from apps.core.actions import perform
from apps.core.permissions import ADMIN, PURCHASERS, SALES, has_role, require_role
from apps.core.permissions import sales_for as visible_sales
from apps.core.wecom import notify_on_commit

from ..models import AgentSuggestion, AutoRecord, InboxFolder, MailMessage, Partner, PurchaseOrder, SalesOrder
from . import buy_kinds
from .common import audit, identity, lookup, save

logger = logging.getLogger(__name__)

READERS = PURCHASERS | SALES
LOCK = 731960915
PICTURES = {'.png', '.jpg', '.jpeg', '.webp', '.bmp'}
WAIT_DAYS = 7
MAX_BODY = 20_000
MAX_FILES = 10
MAX_FILE = 10 * 1024 * 1024
QUOTED = re.compile(
    r'^\s*(?:-{2,}\s*(?:原始邮件|Original Message|回复的原邮件|转发的邮件).*|(?:发件人|From)\s*[:：].*|(?:在|于).{4,80}写道\s*[:：]|On .{4,120}wrote:)\s*$',
    re.M | re.I,
)
ACCOUNT = re.compile(
    r'(?:更换|变更|更新|新的?|改).{0,12}(?:账号|账户|帐号|帐户|开户行|收款)|(?:账号|账户|帐号|帐户|开户行).{0,12}(?:更换|变更|更新|改为)'
)


# ---- 收信 ----


def _numbers(message):
    raw = ' '.join(str(message.get(name) or '') for name in ('In-Reply-To', 'References'))
    return re.findall(r'<[^<>\s]{3,250}>', raw)


def _sender(message):
    return parseaddr(str(message.get('From') or ''))[1].strip().lower()[:254]


def _bounce(message):
    return _sender(message).partition('@')[0] in {'mailer-daemon', 'postmaster'} or (
        message.get_content_type() == 'multipart/report'
    )


def _partners(address):
    return list(Partner.objects.filter(email__iexact=address, is_active=True)[:2]) if address else []


def _letters(numbers):
    """我们发出的信：岗位助手发的，和自动办理规则发的。"""
    if not numbers:
        return []
    return [
        *AgentSuggestion.objects.filter(result__message_id__in=numbers).order_by('-pk'),
        *AutoRecord.objects.filter(data__message_id__in=numbers).order_by('-pk'),
    ]


def _addressee(letter):
    return (letter.data if isinstance(letter, AutoRecord) else letter.payload).get('partner')


def _buy_kind(letter):
    """信说的是哪一类采购；看不出来为空。"""
    return (letter.data.get('kind') if isinstance(letter, AutoRecord) else letter.buy_kind) or ''


def _folder_for(address):
    """管理员给收件目录指定的发件邮箱，如银行的对账单邮箱。"""
    if not address:
        return None
    rows = InboxFolder.objects.filter(is_active=True, drop_user__is_active=True, mail_from__contains=[address])
    return rows.select_related('drop_user').first()


def _wanted(head):
    own = str((mail._config())['address']).lower()
    address = _sender(head)
    if not address or address == own:
        return False
    return bool(_folder_for(address)) or bool(_partners(address)) or bool(_letters(_numbers(head))) or _bounce(head)


def _plain(message):
    part = message.get_body(preferencelist=('plain', 'html'))
    if part is None:
        return ''
    try:
        text = part.get_content()
    except (LookupError, UnicodeDecodeError, ValueError):
        text = (part.get_payload(decode=True) or b'').decode('gb18030', 'replace')
    if part.get_content_subtype() == 'html':
        from html import unescape

        text = re.sub(r'(?is)<(script|style|head)\b.*?</\1>', '', text)
        text = unescape(re.sub(r'<[^>]*>', '', re.sub(r'(?i)<br\s*/?>|</(?:p|div|tr|li)>', '\n', text)))
    text = text.replace('\x00', '').replace('\r\n', '\n')
    return re.sub(r'\n\s*\n\s*\n+', '\n\n', text).strip()[:MAX_BODY]


def _files(message):
    for part in list(message.iter_attachments())[:MAX_FILES]:
        content = part.get_payload(decode=True)
        name = str(part.get_filename() or '').replace('\\', '/').rpartition('/')[2]
        name = ''.join(char for char in name if ord(char) >= 32)[:200]
        if content and name and len(content) <= MAX_FILE:
            yield name, content


def _when(message):
    try:
        when = message['Date'].datetime
    except (AttributeError, TypeError, ValueError):
        return timezone.now()
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    return min(when, timezone.now())


def _safe(run, fallback, *args):
    """信的格式千奇百怪，一封读不了不能挡住后面的信。"""
    try:
        return run(*args)
    except (ValueError, LookupError, TypeError, AttributeError, UnicodeError):
        logger.warning('有一封来信的格式读不了', exc_info=True)
        return fallback


def _keep(message, size):
    number = str(message.get('Message-ID') or '').strip()[:255]
    raw = f'{message.get("Date")}|{message.get("From")}|{message.get("Subject")}|{size}'
    number = number or f'no-id:{hashlib.sha256(raw.encode()).hexdigest()}'
    if MailMessage.all_objects.filter(number=number).exists():
        return
    if _folder_for(_sender(message)):
        _keep_files(message, size, number)
        return
    bounce = _bounce(message)
    numbers = _numbers(message)
    if bounce:
        # 退信里附着原信，编号在它的信头里。
        numbers += re.findall(r'(?im)^Message-ID:\s*(<[^<>\s]{3,250}>)', message.as_string()[:200_000])
    letters = _letters(numbers)
    if bounce and not letters:
        return
    partners = _partners(_sender(message))
    partner = partners[0] if len(partners) == 1 else None
    if letters and (partner is None or bounce):
        partner = Partner.objects.filter(pk=_addressee(letters[0])).first()
    shared = ''
    if partner is None and partners:
        # 几家共用一个邮箱，又不是回信：记在第一家名下，并在正文前写明。
        partner = partners[0]
        shared = f'（这个邮箱登记在不止一家名下，如 {"、".join(row.name for row in partners)}，请先确认是谁的。）\n'
    if partner is None:
        return
    body = shared + _safe(_plain, '（正文读不出来，请到邮箱里查看。）', message)
    files = [] if bounce or size > mailbox.MAX_BYTES else _safe(lambda: list(_files(message)), [])
    if size > mailbox.MAX_BYTES:
        body = '（这封信太大，没有读取正文和附件，请到邮箱里查看。）'
    auto = str(message.get('Auto-Submitted') or 'no').lower() != 'no' or bool(message.get('X-Autoreply'))
    record = MailMessage(
        number=number,
        received_at=_when(message),
        sender=_sender(message),
        subject=('退信：' if bounce else '') + ' '.join(str(message.get('Subject') or '').split())[:290],
        body=body,
        partner=partner,
        about=letters[0].title if letters else '',
        buy_kind=_buy_kind(letters[0]) if letters else '',
        link=letters[0].link if letters else '',
        owner=letters[0].owner if letters else None,
        automatic=auto or bounce,
    )
    title = f'{partner.name}{"的邮件被退回" if bounce else "回信了"}'
    _store(record, files, title if record.owner and not auto else '')


def _store(record, files, title=''):
    """信和附件一起存；title 不为空时提醒负责人。"""
    stored = []
    try:
        with transaction.atomic():
            for name, content in files:
                path = default_storage.save(
                    f'protected/mail/{timezone.localdate():%Y/%m}/{uuid4().hex}', ContentFile(content)
                )
                stored.append(path)
                record.attachments.append({'name': name, 'size': len(content), 'file': path})
            save(record, None)
            if title:
                notify_on_commit([record.owner], title, record.subject, '/workbench')
    except IntegrityError:
        _discard(stored)
    except Exception:
        _discard(stored)
        raise


TO_FILE, FILED, NOT_FILED = '待放进收件目录', '已放进收件目录', '没有放进收件目录'


def _keep_files(message, size, number):
    """指定邮箱发来的信只为取附件，不当成来信等人回复。"""
    large = size > mailbox.MAX_BYTES
    record = MailMessage(
        number=number,
        received_at=_when(message),
        sender=_sender(message),
        subject=' '.join(str(message.get('Subject') or '').split())[:300],
        body='（这封信太大，没有读取附件，请到邮箱里查看。）' if large else '',
        about=TO_FILE,
        link='/inbox',
        automatic=True,
    )
    _store(record, [] if large else _safe(lambda: list(_files(message)), []))


def file_letters():
    """把指定邮箱发来的附件放进收件目录；收不了的只提醒一次，请人到邮箱里取。"""
    from . import inbox_drop, sheets

    for message in MailMessage.objects.filter(handled_at=None, about=TO_FILE).order_by('id')[:20]:
        folder = _folder_for(message.sender)
        if folder is None:
            continue
        problems, waiting, taken = [], False, 0
        for item in message.attachments:
            suffix = Path(item['name']).suffix.lower()
            if suffix in PICTURES and not (
                folder.flow == 'invoice' and ('发票' in item['name'] or 'invoice' in item['name'].lower())
            ):
                continue  # 多半是签名里的图标
            if suffix not in sheets.SUFFIXES:
                problems.append(f'{item["name"]}：不支持这种格式，压缩包请解压后放入')
                continue
            with default_storage.open(item['file']) as handle:
                reason = inbox_drop.receive(folder, item['name'], handle.read(), message.sender)
            waiting |= reason is None
            taken += not reason
            if reason:
                problems.append(f'{item["name"]}：{reason}')
        if waiting:
            continue
        if not taken and not problems:
            problems.append(message.body or '信里没有附件')
        message.about = NOT_FILED if problems else FILED
        if problems:
            message.body = '；'.join(problems)
            notify_on_commit(
                [folder.drop_user],
                f'有邮件附件没有放进「{folder.name}」',
                f'{message.subject}：{message.body}'[:400],
                '/inbox',
            )
        else:
            message.handled_at = timezone.now()
        save(message, None)


def _discard(paths):
    for path in paths:
        default_storage.delete(path)


def _collect():
    """后台和“现在收信”不同时进行，免得同一封信收两遍。"""
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [LOCK])
        if not cursor.fetchone()[0]:
            raise mailbox.MailboxError('正在收信，请稍后刷新')
    try:
        mailbox.collect(lambda head: _safe(_wanted, False, head), lambda full, size: _safe(_keep, None, full, size))
    finally:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [LOCK])


def collect():
    """后台巡查：读新信，再把银行等指定邮箱的附件放进收件目录。"""
    if mailbox.ready():
        try:
            _collect()
        finally:
            file_letters()


def fetch_now(user):
    require_role(user, READERS)
    if not mailbox.ready():
        raise ValidationError('还没有开启收信，请管理员在“设置 → 公司资料 → 公司邮箱”里填写。')
    try:
        _collect()
    except mailbox.MailboxError as exc:
        raise ValidationError(f'{exc}。') from exc


# ---- 看信 ----


def unread_from(partner):
    """对方最近几天还没处理的来信；自动回复不算。一直没人看的不会让催货永远停下。"""
    since = timezone.now() - timedelta(days=WAIT_DAYS)
    rows = MailMessage.objects.filter(partner=partner, handled_at=None, automatic=False, received_at__gte=since)
    return rows.order_by('-received_at').first()


def visible(user):
    """供应商的信采购看，客户的信销售看；销售经理只看本人销售单的客户，或回复自己助手的信。"""
    rows = MailMessage.objects.all()
    if has_role(user, ADMIN | {'general_manager'}):
        return rows
    scope = Q(owner=user)
    if has_role(user, PURCHASERS):
        letters = Q(partner__kind__in=['supplier', 'both'])
        if kind := buy_kinds.limited(user):
            # 另一类的信、只供另一类的供应商来信不给看；两类都供又看不出说的哪一类的，两边都能看。
            orders = PurchaseOrder.objects.all()
            other = orders.exclude(kind=kind).values('supplier')
            letters &= Q(buy_kind__in=['', kind])
            letters &= ~Q(partner__in=other) | Q(partner__in=orders.filter(kind=kind).values('supplier'))
        scope |= letters
    if has_role(user, SALES):
        scope |= Q(partner__in=visible_sales(user, SalesOrder.objects.all()).values('customer'))
    return rows.filter(scope)


def _fresh(body):
    """去掉引用的往来原文，只留这次写的。"""
    found = QUOTED.search(body)
    return (body[: found.start()] if found else body).strip() or body


def view(user, *, handled=False, pk=None):
    require_role(user, READERS)
    rows = visible(user)
    rows = rows.filter(pk=identity(pk, 'id')) if pk else rows.filter(handled_at__isnull=not handled)
    rows = rows.select_related('partner', 'handled_by')
    rows = rows.order_by('-handled_at' if handled else '-received_at')
    return {
        'ready': mailbox.ready(),
        'count': rows.count(),
        'results': [
            {
                'id': row.pk,
                'partner': row.partner_id,
                'partner_name': row.partner.name if row.partner else '',
                'supplier': bool(row.partner and row.partner.kind in {'supplier', 'both'})
                and has_role(user, PURCHASERS),
                'sender': row.sender,
                'subject': row.subject,
                'received_at': row.received_at.isoformat(),
                'text': _fresh(row.body),
                'full': row.body,
                'about': row.about,
                'link': row.link,
                'automatic': row.automatic,
                # 冒充供应商改账号是最常见的诈骗，提醒走核实流程。
                'account_warning': bool(ACCOUNT.search(row.body) or ACCOUNT.search(row.subject)),
                'attachments': [{'name': item['name'], 'size': item['size']} for item in row.attachments],
                'handled_by': (row.handled_by.display_name or row.handled_by.username) if row.handled_by else '',
            }
            for row in rows[:50]
        ],
    }


def _message(user, pk):
    require_role(user, READERS)
    message = lookup(MailMessage, pk, 'message')
    if not visible(user).filter(pk=message.pk).exists():
        raise PermissionDenied('你不能查看这封信。')
    return message


def attachment(user, pk, index):
    items = _message(user, pk).attachments
    if not 0 <= index < len(items):
        raise ValidationError('没有这个附件。')
    with default_storage.open(items[index]['file']) as handle:
        return items[index]['name'], ContentFile(handle.read(), name=items[index]['name'])


def finish(actor, key, pk):
    message = _message(actor, pk)

    def execute(user):
        row = MailMessage.objects.select_for_update().get(pk=message.pk)
        if row.handled_at is None:
            row.handled_at, row.handled_by = timezone.now(), user
            save(row, user)
        return audit(user, 'mail.handled', row, partner=row.partner_id)

    return perform(
        actor=actor,
        key=key,
        operation='mail.handled',
        payload={'message': message.pk},
        authorize=lambda user: _message(user, message.pk),
        execute=execute,
    )


def to_folder(actor, key, pk, data):
    """把附件放进收件目录，按目录原来的流程和权限处理。"""
    from . import inbox

    index = data.get('attachment')
    if not isinstance(index, int) or isinstance(index, bool):
        raise ValidationError({'attachment': '请选择附件。'})
    _, content = attachment(actor, pk, index)
    sender = _message(actor, pk).sender
    if not sender:
        raise ValidationError('发件邮箱不明，请核对原件。')
    return inbox.upload(actor, key, identity(data.get('folder'), 'folder'), content, mailed_from=sender)
