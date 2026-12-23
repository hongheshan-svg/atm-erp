"""公司邮箱：岗位助手给供应商、客户发不涉及钱的邮件（催货、确认验收）；收信见 mailbox.py。

授权码加密保存，不回显；只允许加密连接。发送结果分三种：发出、没发出（可以再发）、不确定（不自动重发）。
"""

import smtplib
import ssl
from email.utils import formataddr, make_msgid

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import EmailMessage
from django.core.mail.backends.smtp import EmailBackend
from django.core.validators import validate_email
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .actions import perform, receipt_data
from .crypto import decrypt_secret, encrypt_secret
from .models import AuditLog, Company
from .permissions import ADMIN, PermissionMixin, require_role

TIMEOUT = 10
SECURITY = {'ssl', 'starttls'}


class NotSent(Exception):
    """确定没有发出，原因可以给人看。"""


class Uncertain(Exception):
    """连接在发送途中断开，不知道对方收没收到。"""


def _config(company=None):
    company = company or Company.objects.filter(pk=1).first()
    saved = (company.mail_settings if company else None) or {}
    return {
        'enabled': bool(saved.get('enabled')),
        'host': saved.get('host', ''),
        'port': saved.get('port', 465),
        'security': saved.get('security', 'ssl'),
        'address': saved.get('address', ''),
        'sender': saved.get('sender', ''),
        'receive': bool(saved.get('receive')),
        'imap_host': saved.get('imap_host', ''),
        'imap_port': saved.get('imap_port', 993),
        'password': decrypt_secret(company.mail_password_encrypted, 'mail', '发件邮箱授权码') if company else '',
    }


def ready():
    config = _config()
    return config['enabled'] and bool(config['host'] and config['address'] and config['password'])


def settings_snapshot(company=None):
    config = _config(company)
    return {**{k: v for k, v in config.items() if k != 'password'}, 'password_configured': bool(config['password'])}


def clean_address(value, field='email'):
    value = str(value or '').strip()
    if value:
        try:
            validate_email(value)
        except DjangoValidationError as exc:
            raise ValidationError({field: '请填写正确的邮箱地址。'}) from exc
    return value


def update_settings(actor, key, data):
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    extra = set(data) - {
        'enabled',
        'host',
        'port',
        'security',
        'address',
        'sender',
        'receive',
        'imap_host',
        'imap_port',
        'password',
    }
    if extra:
        raise ValidationError({field: '不支持的字段。' for field in sorted(extra)})

    def execute(user):
        company = Company.objects.select_for_update().filter(pk=1).first()
        if company is None:
            raise ValidationError('公司资料尚未初始化，请先完成公司资料。')
        saved = _config(company)
        config = {k: data.get(k, saved[k]) for k in saved if k != 'password'}
        for name in ('enabled', 'receive'):
            if not isinstance(config[name], bool):
                raise ValidationError({name: '必须为布尔值。'})
        for name, label in (('host', '服务器地址'), ('imap_host', '收信服务器地址'), ('sender', '发件人名称')):
            config[name] = str(config[name] or '').strip()
            if len(config[name]) > 150 or any(ord(c) < 32 for c in config[name]):
                raise ValidationError({name: f'{label}格式不正确。'})
        for name in ('port', 'imap_port'):
            if type(config[name]) is not int or not 1 <= config[name] <= 65535:
                raise ValidationError({name: '端口须为 1 到 65535 的整数。'})
        if config['security'] not in SECURITY:
            raise ValidationError({'security': '请选择 SSL 或 STARTTLS。'})
        config['address'] = clean_address(config['address'], 'address')
        password = data.get('password') or ''
        if not isinstance(password, str) or len(password) > 200:
            raise ValidationError({'password': '授权码格式不正确。'})
        places = ('host', 'imap_host', 'address')
        moved = any(config[name] != saved[name] for name in places)
        if password:
            company.mail_password_encrypted = encrypt_secret(password.strip(), 'mail')
        elif moved:
            # 换了服务器或邮箱，旧授权码不能跟着发到新地址。
            company.mail_password_encrypted = ''
        company.mail_settings = config
        if config['enabled'] and not (config['host'] and config['address'] and _config(company)['password']):
            raise ValidationError('启用前请填写服务器地址、发件邮箱和授权码；换了服务器或邮箱须重新填写授权码。')
        if config['receive'] and not (config['imap_host'] and config['address'] and _config(company)['password']):
            raise ValidationError('开启收信前请填写收信服务器地址、邮箱和授权码；换了服务器或邮箱须重新填写授权码。')
        company.save(update_fields=['mail_settings', 'mail_password_encrypted'])
        AuditLog.objects.create(
            actor=user,
            operation='company.mail',
            resource=f'company:{company.pk}',
            detail={'enabled': config['enabled'], 'receive': config['receive'], 'secret_changed': bool(password)},
        )
        return settings_snapshot(company)

    return perform(
        actor=actor,
        key=key,
        operation='company.mail',
        payload=receipt_data(data),
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


def connect():
    """连上并登录；失败时确定什么都没发出。"""
    config = _config()
    if not ready():
        raise NotSent('还没有启用公司发件邮箱')
    backend = EmailBackend(
        host=config['host'],
        port=config['port'],
        username=config['address'],
        password=config['password'],
        use_ssl=config['security'] == 'ssl',
        use_tls=config['security'] == 'starttls',
        timeout=TIMEOUT,
    )
    try:
        backend.open()
    except smtplib.SMTPAuthenticationError as exc:
        raise NotSent('邮箱登录失败，请检查邮箱和授权码') from exc
    except (OSError, smtplib.SMTPException, ssl.SSLError) as exc:
        raise NotSent('连不上邮件服务器') from exc
    return backend


def send(backend, to, subject, body):
    """返回信的编号，对方回信时凭它认出回的是哪一封。"""
    config = _config()
    number = make_msgid(domain=config['address'].rpartition('@')[2] or None)
    message = EmailMessage(
        ' '.join(subject.split())[:200],
        body,
        formataddr((config['sender'], config['address'])),
        [to],
        connection=backend,
        headers={'Message-ID': number},
    )
    try:
        message.send()
    except (smtplib.SMTPServerDisconnected, TimeoutError) as exc:
        raise Uncertain from exc
    except (smtplib.SMTPException, ValueError) as exc:
        raise NotSent('邮件服务器拒收，请检查对方邮箱地址') from exc
    except OSError as exc:
        raise Uncertain from exc
    return number


class MailSettingsView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        return Response(settings_snapshot())

    def post(self, request):
        return Response(update_settings(request.user, request.headers.get('Idempotency-Key'), request.data))


class MailTestView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def post(self, request):
        """只发给发件邮箱自己；开了收信的顺便试收信。"""
        from . import mailbox

        config = _config()
        address = config['address']
        if config['receive']:
            try:
                mailbox.check()
            except mailbox.MailboxError as exc:
                return Response({'sent': False, 'detail': f'{exc}。'})
            if not config['enabled']:
                return Response({'sent': True, 'detail': '可以收信。'})
        try:
            backend = connect()
            try:
                send(backend, address, 'ERP 发件邮箱测试', '收到这封邮件，说明 ERP 可以用这个邮箱发信。')
            finally:
                backend.close()
        except NotSent as exc:
            return Response({'sent': False, 'detail': f'{exc}。'})
        except Uncertain:
            return Response({'sent': False, 'detail': '发送途中连接断开，请到邮箱里看是否收到。'})
        return Response(
            {'sent': True, 'detail': f'测试邮件已发到 {address}。{"收信也正常。" if config["receive"] else ""}'}
        )
