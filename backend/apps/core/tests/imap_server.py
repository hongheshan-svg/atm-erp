"""假的收件箱：按 UID 放信，记下客户端做过的命令，可指定登录失败。"""

import imaplib
from email.message import EmailMessage
from unittest.mock import patch


def letter(
    sender, subject='回复', body='', *, number='', reply='', files=(), date='Tue, 29 Sep 2026 10:00:00 +0800', **head
):
    message = EmailMessage()
    message['From'], message['To'], message['Subject'], message['Date'] = sender, 'erp@example.com', subject, date
    if number:
        message['Message-ID'] = number
    if reply:
        message['In-Reply-To'] = reply
    for name, value in head.items():
        message[name.replace('_', '-')] = value
    message.set_content(body)
    for name, content in files:
        message.add_attachment(content, maintype='application', subtype='octet-stream', filename=name)
    return message.as_bytes()


class FakeInbox:
    def __init__(self, *, refuse=False, validity=1):
        self.letters, self.refuse, self.validity, self.calls = {}, refuse, validity, []

    def put(self, raw):
        uid = max(self.letters, default=0) + 1
        self.letters[uid] = raw
        return uid

    def __call__(self, host, port, **options):
        self.calls.append(('connect', host, port))
        assert options['ssl_context'].verify_mode
        return self

    def __enter__(self):
        self._patch = patch('apps.core.mailbox.imaplib.IMAP4_SSL', self)
        self._patch.start()
        return self

    def __exit__(self, *args):
        self._patch.stop()

    def login(self, user, password):
        if self.refuse:
            raise imaplib.IMAP4.error('AUTHENTICATIONFAILED')
        self.calls.append(('login', user))

    def _simple_command(self, name, *args):
        self.calls.append((name,))

    def select(self, box, readonly=False):
        self.calls.append(('select', box, readonly))
        return 'OK', [b'1']

    def response(self, name):
        value = self.validity if name == 'UIDVALIDITY' else max(self.letters, default=0) + 1
        return name, [str(value).encode()]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == 'SEARCH':
            start = int(args[1].split()[1].partition(':')[0])
            found = [uid for uid in self.letters if uid >= start] or list(self.letters)[-1:]
            return 'OK', [' '.join(map(str, found)).encode()]
        uid, part = int(args[0]), args[1]
        raw = self.letters[uid]
        size = f'{uid} (UID {uid} RFC822.SIZE {len(raw)} BODY[] {{{len(raw)}}}'.encode()
        return 'OK', [(size, raw.partition(b'\n\n')[0] + b'\n\n' if 'HEADER' in part else raw), b')']

    def logout(self):
        self.calls.append(('logout',))
