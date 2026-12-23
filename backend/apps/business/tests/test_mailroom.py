"""来信：只收有关的、认得出回的是哪封、按岗位可见、不自动办事。数据均为虚构。"""

import uuid
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.business.models import AgentSuggestion, InboxFile, MailMessage, Partner
from apps.business.services import mailroom
from apps.core import mailbox
from apps.core.models import Company
from apps.core.tests.imap_server import FakeInbox, letter
from apps.core.tests.mail_server import FakeMail, configure_mail

from .agent_fixtures import AgentFixtures
from .test_inbox import InboxFixtures, bank_file

SUPPLIER = 'sales@supplier.example.com'


class MailFixtures:
    def receive(self):
        configure_mail()
        company = Company.objects.get(pk=1)
        company.mail_settings |= {'receive': True, 'imap_host': 'imap.example.com', 'imap_port': 993}
        company.save()
        self.supplier.email = SUPPLIER
        self.supplier.save()
        self.box = self.enterContext(FakeInbox())
        self.box.put(letter(SUPPLIER, '以前的信', number='<old@x>'))
        mailroom.collect()

    def mail(self, role='purchaser', **params):
        return self.get(role, 'mail/', params)['results']


class MailroomTests(MailFixtures, InboxFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.receive()

    def test_only_new_letters_from_known_partners_are_kept_and_the_mailbox_is_not_changed(self):
        self.assertFalse(MailMessage.objects.exists())
        self.box.put(letter('谁 <stranger@example.com>', '广告', '正文'))
        self.box.put(letter(f'王工 <{SUPPLIER.upper()}>', '发货', '9月30日发出', number='<a@x>'))
        mailroom.collect()
        mailroom.collect()
        found = self.mail()
        self.assertEqual([(row['partner_name'], row['text']) for row in found], [(self.supplier.name, '9月30日发出')])
        fetched = [call for call in self.box.calls if call[0] == 'FETCH']
        # 不认识的人只看信头，不取正文。
        self.assertEqual([call[1] for call in fetched if 'HEADER' not in call[2]], ['3'])
        self.assertTrue(all('PEEK' in call[2] for call in fetched))
        self.assertTrue(all(call[2] for call in self.box.calls if call[0] == 'select'))

    def test_changed_mailbox_starts_again_from_now(self):
        self.box.put(letter(SUPPLIER, number='<a@x>'))
        self.box.validity = 2
        mailroom.collect()
        self.assertFalse(MailMessage.objects.exists())
        self.box.put(letter(SUPPLIER, number='<b@x>'))
        mailroom.collect()
        self.assertEqual(MailMessage.objects.get().number, '<b@x>')

    def test_quoted_history_and_account_changes(self):
        body = '收款账号变更为新账户，请查收。\n\n------------------ 原始邮件 ------------------\n旧内容'
        self.box.put(letter(SUPPLIER, '通知', body, number='<a@x>'))
        mailroom.collect()
        row = self.mail()[0]
        self.assertEqual(row['text'], '收款账号变更为新账户，请查收。')
        self.assertIn('旧内容', row['full'])
        self.assertTrue(row['account_warning'])
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.bank_account, '')

    def test_one_unreadable_letter_does_not_block_the_next(self):
        self.box.put(letter(SUPPLIER, '坏的', number='<a@x>'))
        self.box.put(letter(SUPPLIER, '好的', number='<b@x>'))
        real = mailroom._plain
        with patch.object(mailroom, '_plain', side_effect=lambda m: real(m) if m['Subject'] == '好的' else int('x')):
            mailroom.collect()
        self.assertEqual(MailMessage.objects.count(), 2)
        self.assertIn('读不出来', MailMessage.objects.get(number='<a@x>').body)

    def test_too_large_letter_is_listed_without_its_content(self):
        self.box.put(letter(SUPPLIER, '大', '正文', number='<a@x>', files=[('a.pdf', b'x' * 500)]))
        with patch.object(mailbox, 'MAX_BYTES', 300):
            mailroom.collect()
        row = self.mail()[0]
        self.assertEqual(row['attachments'], [])
        self.assertIn('太大', row['text'])

    def test_visibility_follows_supplier_customer_and_sale(self):
        self.customer.email = 'buyer@customer.example.com'
        self.customer.save()
        self.box.put(letter(SUPPLIER, number='<a@x>'))
        self.box.put(letter(self.customer.email, number='<b@x>'))
        mailroom.collect()
        seen = {role: {row['partner'] for row in self.mail(role)} for role in ('admin', 'purchaser', 'sales_manager')}
        self.assertEqual(seen['admin'], {self.supplier.pk, self.customer.pk})
        self.assertEqual(seen['purchaser'], {self.supplier.pk})
        # 销售经理名下没有这家客户的销售单。
        self.assertEqual(seen['sales_manager'], set())
        self.get('warehouse', 'mail/', status=403)
        customer = MailMessage.objects.get(number='<b@x>')
        self.post('purchaser', f'mail/{customer.pk}/done/', {}, status=403)

    def test_attachment_goes_through_the_inbox_with_the_persons_own_rights(self):
        content = bank_file([('2026-09-01', '100', '测试客户', '货款')]).read()
        self.box.put(letter(SUPPLIER, '附件', number='<a@x>', files=[('../流水.xlsx', content)]))
        mailroom.collect()
        message = MailMessage.objects.get()
        self.assertEqual(message.attachments[0]['name'], '流水.xlsx')
        folder = self.folder()
        body = {'folder': folder, 'attachment': 0}
        self.post('purchaser', f'mail/{message.pk}/file/', body, status=403)
        self.post('admin', f'mail/{message.pk}/file/', body)
        self.assertEqual(InboxFile.objects.get().original_name, '流水.xlsx')
        response = self.clients['purchaser'].get(f'/api/business/mail/{message.pk}/attachments/0/')
        self.assertEqual(b''.join(response.streaming_content), content)

    def test_handled_letters_leave_the_list(self):
        self.box.put(letter(SUPPLIER, number='<a@x>'))
        self.assertEqual(self.post('purchaser', 'mail/fetch/', {})['count'], 1)
        self.post('purchaser', f'mail/{MailMessage.objects.get().pk}/done/', {})
        self.assertEqual(self.mail(), [])
        self.assertEqual(len(self.mail(handled=1)), 1)

    def test_failed_login_is_explained(self):
        self.box.refuse = True
        self.assertIn('授权码', str(self.post('purchaser', 'mail/fetch/', {}, status=400)))

    def test_shared_address_is_said_to_be_shared(self):
        Partner.objects.create(code=f'S{uuid.uuid4().hex[:6]}', name='另一家', kind='supplier', email=SUPPLIER)
        self.box.put(letter(SUPPLIER, body='内容', number='<a@x>'))
        mailroom.collect()
        self.assertIn('另一家', self.mail()[0]['text'])


class ReplyTests(MailFixtures, AgentFixtures, TestCase):
    """回信要认得出回的是助手的哪封信，并让助手先别再催。"""

    def setUp(self):
        self.setup_business()
        self.receive()
        self.order(self.active_project(), due=-2)

    def run_auto(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.check('purchaser')

    def test_reply_is_matched_and_stops_further_reminders_until_read(self):
        self.enable('purchasing', 'purchaser', auto=True)
        with FakeMail() as box:
            self.run_auto()
            sent = box.sent[0].extra_headers['Message-ID']
            self.assertEqual(AgentSuggestion.objects.get(kind='chase').result['message_id'], sent)
            self.box.put(letter('someone@private.example.com', 'Re: 催货', '周五发', number='<r@x>', reply=sent))
            mailroom.collect()
            message = MailMessage.objects.get()
            self.assertEqual((message.partner, message.owner), (self.supplier, self.users['purchaser']))
            self.assertIn('催货', message.about)
            MailMessage.objects.update(received_at=timezone.now())
            self.assertIn('有来信还没处理', self.blocked())
            self.post('purchaser', f'mail/{message.pk}/done/', {})
            self.assertEqual(self.blocked(), '')

    def blocked(self):
        from apps.business.services.agents import outbox

        return outbox.blocked({'to': 'partner', 'partner': self.supplier.pk})

    def test_automatic_answers_and_bounces_do_not_count_as_a_reply(self):
        self.enable('purchasing', 'purchaser', auto=True)
        with FakeMail() as box:
            self.run_auto()
            sent = box.sent[0].extra_headers['Message-ID']
            self.box.put(letter(SUPPLIER, '自动回复', number='<a@x>', Auto_Submitted='auto-replied'))
            self.box.put(letter('MAILER-DAEMON@mx.example.com', '退信', f'Message-ID: {sent}\n', number='<b@x>'))
            self.box.put(letter('postmaster@mx.example.com', '别人的退信', number='<c@x>'))
            mailroom.collect()
            MailMessage.objects.update(received_at=timezone.now())
            self.assertEqual(self.blocked(), '')
        self.assertEqual(MailMessage.objects.count(), 2)
        self.assertTrue(MailMessage.objects.get(number='<b@x>').subject.startswith('退信：'))
