from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core import mail
from apps.core.models import ActionReceipt, AuditLog, Company
from apps.core.tests.mail_server import FakeMail

CONFIG = {
    'enabled': True,
    'host': 'smtp.example.com',
    'port': 465,
    'security': 'ssl',
    'address': 'erp@example.com',
    'sender': '测试公司',
    'password': 'very-secret-code',
}


class MailSettingsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('mail-admin', password='test-pass', role='admin')
        Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def save(self, key='k', **values):
        return self.client_for(self.admin).post(
            '/api/core/mail/settings/', {**CONFIG, **values}, format='json', HTTP_IDEMPOTENCY_KEY=key
        )

    def test_only_admin_and_the_code_is_never_shown_or_stored_in_plain(self):
        finance = self.client_for(User.objects.create_user('mail-finance', password='test-pass', role='finance'))
        self.assertEqual(finance.get('/api/core/mail/settings/').status_code, 403)
        self.assertEqual(finance.post('/api/core/mail/test/').status_code, 403)
        result = self.save()
        self.assertEqual((result.status_code, result.data['password_configured']), (200, True))
        stored = [
            str(result.data),
            str(list(Company.objects.values())),
            str(list(ActionReceipt.objects.values())),
            str(list(AuditLog.objects.values())),
        ]
        self.assertNotIn('very-secret-code', ''.join(stored))
        self.assertTrue(mail.ready())

    def test_changing_the_server_needs_the_code_again(self):
        self.save()
        self.assertEqual(self.save('k2', host='evil.example.com', password='').status_code, 400)
        self.assertEqual(self.save('k3', sender='新名称', password='').status_code, 200)
        self.assertTrue(mail.ready())

    def test_bad_settings_are_refused(self):
        for number, values in enumerate(
            ({'security': 'none'}, {'port': 0}, {'port': '465'}, {'address': 'x'}, {'sender': 'a\nb'}, {'host': ''})
        ):
            self.assertEqual(self.save(f'bad{number}', **values).status_code, 400, values)

    def test_test_mail_goes_to_the_mailbox_itself_and_reports_failure(self):
        self.save()
        client = self.client_for(self.admin)
        with FakeMail() as box:
            self.assertTrue(client.post('/api/core/mail/test/').data['sent'])
        self.assertEqual(box.sent[0].to, ['erp@example.com'])
        self.assertTrue(box.options['use_ssl'])
        with FakeMail(refuse=True):
            self.assertIn('连不上', client.post('/api/core/mail/test/').data['detail'])
