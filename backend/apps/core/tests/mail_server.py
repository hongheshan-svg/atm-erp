"""假的发信连接：记下发出的信，可指定连接失败、拒收或中途断开。"""

import smtplib
from unittest.mock import patch

from apps.core.crypto import encrypt_secret
from apps.core.models import Company


def configure_mail():
    company, _ = Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})
    company.mail_settings = {
        'enabled': True,
        'host': 'smtp.example.com',
        'port': 465,
        'security': 'ssl',
        'address': 'erp@example.com',
        'sender': '测试公司',
    }
    company.mail_password_encrypted = encrypt_secret('auth-code', 'mail')
    company.save()


class FakeMail:
    def __init__(self, *, refuse=False, reject=(), drop=()):
        self.sent, self.refuse, self.reject, self.drop = [], refuse, set(reject), set(drop)
        self.options = None

    def __call__(self, **options):
        self.options = options
        return self

    def __enter__(self):
        self._patch = patch('apps.core.mail.EmailBackend', self)
        self._patch.start()
        return self

    def __exit__(self, *args):
        self._patch.stop()

    def open(self):
        if self.refuse:
            raise ConnectionRefusedError

    def close(self):
        pass

    def send_messages(self, messages):
        for message in messages:
            to = message.to[0]
            if to in self.drop:
                raise smtplib.SMTPServerDisconnected('gone')
            if to in self.reject:
                raise smtplib.SMTPRecipientsRefused({to: (550, b'no')})
            self.sent.append(message)
        return len(messages)
