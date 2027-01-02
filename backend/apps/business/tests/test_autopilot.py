"""自动办理规则：条件都满足才办，差一条就留给人并写明原因；申请人不能是批准人。数据均为虚构。"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from apps.business.models import (
    AgentSuggestion,
    AutoRecord,
    AutoRule,
    Document,
    Entry,
    ExpenseClaim,
    HRAttendancePeriod,
    HRAttendanceRecord,
    HRRequest,
    InboxFile,
    Inquiry,
    InquiryLine,
    InquiryQuote,
    Item,
    MailMessage,
    Partner,
    PurchaseLine,
    PurchaseOrder,
    Task,
    TimeDraft,
    TimeEntry,
)
from apps.business.services.autopilot import letters, runner
from apps.core import ai
from apps.core.models import AuditLog, Company
from apps.core.tests.mail_server import FakeMail, configure_mail

from .agent_fixtures import AgentFixtures
from .support import force_status
from .test_inbox import InboxFixtures
from .test_layouts import RecognitionFixtures, book, columns, pdf
from .test_paper_reading import photo, ticket
from .test_supplier_reply import row


class RuleFixtures:
    def _start_rule_clock(self):
        # 规则只处理启用后产生的记录。隔离机同步系统时钟可能回拨，测试按真实经过时间生成有序时间戳。
        from time import monotonic_ns

        start, origin = timezone.now(), monotonic_ns()
        self.enterContext(
            patch.object(timezone, 'now', new=lambda: start + timedelta(microseconds=(monotonic_ns() - origin) // 1000))
        )

    def rule(self, name, role='manager', *, enabled=True, status=200, **options):
        if not getattr(self, '_rule_clock_started', False):
            self._start_rule_clock()
            self._rule_clock_started = True
        return self.post(
            'admin',
            f'auto-rules/{name}/',
            {'enabled': enabled, 'actor': self.users[role].pk, 'options': options},
            status=status,
        )

    def run_rules(self):
        with (
            self.captureOnCommitCallbacks(execute=True),
            self.assertNoLogs('apps.business.services.autopilot', 'ERROR'),
        ):
            runner.run()

    def record(self, **values):
        return AutoRecord.objects.get(**values)


class SettingTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()

    def test_only_admin_sets_rules_and_everything_is_off_by_default(self):
        rules = {row['name']: row for row in self.get('admin', 'auto-rules/')['rules']}
        self.assertEqual(set(rules), set(runner.RULES))
        self.assertFalse(any(row['enabled'] for row in rules.values()))
        self.assertEqual([row['value'] for row in rules['purchase']['options']], ['2000.00', '5000.00'])
        self.get('manager', 'auto-rules/', status=403)
        self.post('manager', 'auto-rules/purchase/', {'enabled': False}, status=403)

    def test_the_named_person_must_have_the_right_and_limits_must_be_positive(self):
        self.rule('purchase', 'purchaser', status=400)
        self.rule('claim', 'member', status=400)
        self.rule('purchase', order_limit='0', status=400)
        self.rule('purchase', order_limit='abc', status=400)
        self.rule('purchase', other='1', status=400)
        self.rule('time', generate='yes', status=400)
        self.assertFalse(AutoRule.objects.exists())
        self.rule('purchase', order_limit='800')
        self.assertEqual(AutoRule.objects.get().options, {'order_limit': '800.00', 'daily_limit': '5000.00'})
        self.assertTrue(AuditLog.objects.filter(operation='autorule.setting').exists())

    def test_rule_stops_when_the_person_changes_role_and_ai_rules_need_ai(self):
        self.rule('purchase')
        self.rule('reply', 'purchaser')
        self.users['manager'].role = 'member'
        self.users['manager'].save()
        rules = {row['name']: row for row in self.get('admin', 'auto-rules/')['rules']}
        self.assertIn('换岗', rules['purchase']['problem'])
        self.assertIn('AI', rules['reply']['problem'])

    def test_changing_a_limit_keeps_the_starting_time(self):
        self.rule('purchase')
        since = AutoRule.objects.get().since
        self.rule('purchase', order_limit='900')
        self.assertEqual(AutoRule.objects.get().since, since)
        self.rule('purchase', enabled=False)
        self.rule('purchase')
        self.assertGreater(AutoRule.objects.get().since, since)


class PurchaseTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project, self.bom = self.shortage()
        # 以前向这家买过这个物料，单价 100。
        self.earlier = self.order(self.active_project(), code='PO-OLD', price='100', status='received')

    def submitted(self, *, price='100', quantity='5', who='purchaser', project=None, supplier=None):
        body = {
            'project': (project or self.project).pk,
            'supplier': (supplier or self.supplier).pk,
            'due_date': self.today(5).isoformat(),
            'over_bom_reason': '备件',
            'lines': [{'item': self.item.pk, 'quantity': quantity, 'unit_price': price}],
        }
        pk = self.post(who, 'purchases/', body, status=201)['id']
        self.post(who, f'purchases/{pk}/submit/')
        return PurchaseOrder.objects.get(pk=pk)

    def left(self, purchase, words):
        self.run_rules()
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        self.assertFalse(Entry.objects.filter(purchase=purchase).exists())
        self.assertIn(words, self.record(key=f'purchase:{purchase.pk}').detail)

    def test_small_order_is_approved_in_the_named_persons_name(self):
        self.rule('purchase')
        purchase = self.submitted()
        self.run_rules()
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'approved')
        self.assertEqual(Entry.objects.get(purchase=purchase).amount, Decimal('500'))
        log = AuditLog.objects.get(operation='purchase.approve', resource=f'purchaseorder:{purchase.pk}')
        self.assertEqual(log.actor, self.users['manager'])
        self.assertIn('自动批准', log.detail['reason'])
        self.run_rules()
        self.assertEqual(AutoRecord.objects.filter(done=True).count(), 1)
        self.assertEqual(len(self.get('manager', 'auto-records/')['results']), 1)
        self.assertEqual(self.get('purchaser', 'auto-records/')['results'], [])

    def test_higher_price_is_left_to_a_person(self):
        self.rule('purchase')
        self.left(self.submitted(price='100.01'), '高于上次采购价 100')

    def test_agreement_price_wins_over_the_last_purchase(self):
        self.agreement('90')
        self.rule('purchase')
        self.left(self.submitted(price='95'), '高于协议价 90')

    def test_new_supplier_is_left_to_a_person(self):
        other = Partner.objects.create(code='S-NEW', name='新供应商', kind='supplier')
        self.agreement('100', supplier=other)
        self.rule('purchase')
        self.left(self.submitted(supplier=other), '第一次')

    def test_more_than_the_bom_needs_is_left_to_a_person(self):
        self.rule('purchase')
        self.left(self.submitted(quantity='6'), '超出 BOM 需求')

    def test_over_budget_is_left_to_a_person(self):
        self.project.budget_materials = self.project.budget_labor = self.project.budget_expenses = Decimal('10')
        self.project.save()
        self.rule('purchase')
        self.left(self.submitted(), '预算')

    def test_order_limit_and_daily_limit(self):
        self.rule('purchase', order_limit='499.99')
        first = self.submitted()
        self.left(first, '超过单张限额')
        self.rule('purchase', order_limit='500', daily_limit='999')
        self.run_rules()
        first.refresh_from_db()
        self.assertEqual(first.status, 'approved')
        other, _ = self.shortage()
        self.left(self.submitted(project=other), '每日限额')

    def test_applicant_never_approves_own_order_and_admin_cannot_be_actor(self):
        self.post('admin', 'auto-rules/purchase/', {'enabled': True, 'actor': self.users['admin'].pk}, status=400)
        self.rule('purchase', 'general_manager')
        self.left(self.submitted(who='general_manager'), '申请人')

    def test_orders_from_before_the_rule_are_not_touched(self):
        purchase = self.submitted()
        self.rule('purchase')
        self.run_rules()
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        self.assertFalse(AutoRecord.objects.exists())

    def test_note_disappears_once_a_person_approved(self):
        self.rule('purchase', order_limit='1')
        purchase = self.submitted()
        self.left(purchase, '限额')
        self.post('manager', f'purchases/{purchase.pk}/approve/', {})
        self.run_rules()
        self.assertFalse(AutoRecord.objects.exists())

    def test_a_persons_own_draft_is_not_submitted(self):
        self.rule('purchase')
        purchase = self.order(self.project, code='PO-DRAFT', status='draft', price='100')
        self.run_rules()
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'draft')

    def test_assistant_draft_requires_human_submit_before_auto_approve_and_letter(self):
        configure_mail()
        self.supplier.email = 'sales@supplier.example.com'
        self.supplier.save()
        self.enable('purchasing', 'purchaser', auto=True)
        self.rule('purchase')
        with FakeMail() as box:
            with self.captureOnCommitCallbacks(execute=True):
                self.check('purchaser')
            # 采购助手不再自动建采购草稿，须人工确认
            self.assertFalse(PurchaseOrder.objects.filter(project=self.project).exists())
            row = self.suggestion('order_shortage')
            self.act(row, 'confirm')
            purchase = PurchaseOrder.objects.get(project=self.project)
            self.assertEqual(purchase.status, 'draft')
            # 自动办理规则绝不自动提交草稿
            self.run_rules()
            purchase.refresh_from_db()
            self.assertEqual(purchase.status, 'draft')
            # 人工核对并提交后，满足条件的小额单自动批准并自动发单
            self.post('purchaser', f'purchases/{purchase.pk}/submit/')
            self.run_rules()
            purchase.refresh_from_db()
            self.assertEqual(purchase.status, 'approved')
            for _ in range(2):
                with self.captureOnCommitCallbacks(execute=True):
                    self.check('purchaser')
        sent = [mail for mail in box.sent if purchase.code in mail.subject]
        self.assertEqual(len(sent), 1)
        self.assertIn('含税单价 100', sent[0].body)
        self.assertEqual(AgentSuggestion.objects.get(kind='order_letter').status, 'auto')

    def test_returned_order_is_not_approved_again(self):
        self.rule('purchase')
        purchase = self.submitted()
        self.run_rules()
        self.post('manager', f'purchases/{purchase.pk}/unapprove/', {'reason': '不买了'})
        force_status(purchase, 'submitted')
        self.run_rules()
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')


class ReplyTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project, bom = self.shortage(days=20)
        self.purchase = self.order(self.project, due=1)
        PurchaseLine.objects.filter(purchase=self.purchase).update(bom_line=bom)
        self.supplier.email = 'sales@supplier.example.com'
        self.supplier.save()
        self.enterContext(patch.object(ai, 'status', return_value={'ready': True, 'documents': True}))
        self.rule('reply', 'purchaser')

    def letter(self, text, **values):
        return MailMessage.objects.create(
            **{
                'number': f'<{uuid4().hex}@example.test>',
                'received_at': timezone.now(),
                'sender': self.supplier.email,
                'subject': '回复：请确认订单发货进度',
                'body': text,
                'partner': self.supplier,
                'owner': self.users['purchaser'],
                **values,
            }
        )

    def answer(self, days, **values):
        when = self.today(days)
        words = f'{when.month}月{when.day}日'
        text = f'PO-T1 {words}发出'
        return text, row(
            order='PO-T1', date_text=words, date=when.isoformat(), quote=text, item=self.item.name, **values
        )

    def run_with(self, *rows):
        with patch.object(ai, 'ask', return_value=[{'rows': list(rows)}]) as asked:
            self.run_rules()
        return asked

    def due(self):
        return self.purchase.lines.get().due_date

    def test_clear_date_is_recorded_and_the_letter_is_done(self):
        text, answer = self.answer(6)
        message = self.letter(text)
        self.run_with(answer)
        self.assertEqual(self.due(), self.today(6))
        message.refresh_from_db()
        self.assertEqual(message.handled_by, self.users['purchaser'])
        self.assertTrue(self.record(rule='reply').done)

    def test_late_cannot_supply_and_guessed_dates_are_left(self):
        text, answer = self.answer(30)
        self.letter(text)
        self.run_with(answer)
        self.assertIn('晚于需求日期', self.record(rule='reply').detail)
        self.letter('没货了')
        self.run_with(row(order='PO-T1', cannot_supply=True, quote='没货了'))
        self.letter('PO-T1 下周五发')
        self.run_with(row(order='PO-T1', date_text='下周五', date=self.today(5).isoformat(), quote='PO-T1 下周五发'))
        self.assertEqual(AutoRecord.objects.filter(done=False).count(), 3)
        self.assertEqual(self.due(), self.today(1))
        self.assertEqual(MailMessage.objects.filter(handled_at=None).count(), 3)

    def test_accounts_strangers_and_unasked_letters_never_reach_ai(self):
        text, answer = self.answer(6)
        self.letter(f'{text}，我们更换了收款账号')
        self.letter(text, sender='someone@private.example.com')
        self.letter(text, owner=None)
        self.run_with(answer).assert_not_called()
        self.assertEqual(self.due(), self.today(1))
        self.assertEqual(AutoRecord.objects.filter(done=False).count(), 2)

    def test_letter_is_read_only_once(self):
        self.letter('看不懂')
        self.run_with()
        self.run_with().assert_not_called()


class FileTests(RuleFixtures, InboxFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.item = Item.objects.create(code='A1', name='气缸', specification='SC50x100', unit='只')
        body = {'project': self.project.pk, 'title': '询价', 'lines': [{'item': self.item.pk, 'quantity': '4'}]}
        self.inquiry = Inquiry.objects.get(pk=self.post('purchaser', 'inquiries/', body, status=201)['id'])

    def sheet(self, price=120.5, header='含税单价（元）', supplier=None):
        return book(
            [
                [f'供应商：{supplier or self.supplier.name}'],
                ['品名', '规格型号', '单位', '数量', header],
                ['气缸', 'SC50×100', '只', 4, price],
            ]
        )

    def letter(self, name, subject='您好'):
        self.supplier.email = 'a@b.example.com'
        self.supplier.save()
        from django.core.files.storage import default_storage

        file = self.sheet()
        path = default_storage.save('protected/mail/x', file)
        return MailMessage.objects.create(
            number=f'<{name}{subject}>',
            received_at=timezone.now(),
            sender='a@b.example.com',
            subject=subject,
            body='见附件',
            partner=self.supplier,
            attachments=[{'name': name, 'size': file.size, 'file': path}],
        )

    def test_quote_goes_from_mail_to_the_inquiry(self):
        self.folder('quote', roles=['purchaser'])
        self.rule('mail_file', 'purchaser')
        self.rule('quote', 'purchaser')
        self.letter('气缸报价.xlsx')
        self.run_rules()
        quote = InquiryQuote.objects.get()
        self.assertEqual((quote.supplier, quote.unit_price), (self.supplier, Decimal('120.5')))
        self.assertEqual(InboxFile.objects.get().status, 'done')
        self.assertEqual(InboxFile.objects.get().mailed_from, 'a@b.example.com')
        self.assertIn('目前只有', self.record(rule='quote').detail)
        self.inquiry.refresh_from_db()
        # 只登记报价，不替人定标。
        self.assertEqual(self.inquiry.status, 'open')
        self.run_rules()
        self.assertEqual(InboxFile.objects.count(), 1)

    def test_unknown_type_or_missing_folder_is_left(self):
        self.rule('mail_file', 'purchaser')
        self.letter('附件1.xlsx')
        self.letter('9月对账单.xlsx')
        self.run_rules()
        details = [record.detail for record in AutoRecord.objects.order_by('id')]
        self.assertIn('认不出', details[0])
        self.assertIn('没有启用“供应商对账单”', details[1])
        self.assertFalse(InboxFile.objects.exists())

    def test_type_is_read_from_the_name_first_and_never_guessed_for_pictures(self):
        flow = letters._flow
        self.assertEqual(flow('a.pdf', '关于报价', self.supplier), 'quote')
        self.assertEqual(flow('发票.pdf', '关于报价', self.supplier), 'invoice')
        self.assertIsNone(flow('image001.png', '关于报价', self.supplier))
        self.assertIsNone(flow('报价和对账.xlsx', '', self.supplier))
        self.assertIsNone(flow('合同.pdf', '', self.supplier))
        self.assertEqual(flow('合同.pdf', '', self.customer), 'contract')

    def test_doubtful_quote_waits_for_a_person(self):
        folder = self.folder('quote', roles=['purchaser'])
        self.rule('quote', 'purchaser')
        self.put(folder, self.sheet(header='单价'), role='purchaser')
        self.put(folder, self.sheet(supplier='没听说过的厂'), role='purchaser')
        self.run_rules()
        self.assertFalse(InquiryQuote.objects.exists())
        details = ' '.join(AutoRecord.objects.values_list('detail', flat=True))
        self.assertIn('含税还是未税', details)
        self.assertIn('对不准', details)
        self.assertEqual(set(InboxFile.objects.values_list('status', flat=True)), {'pending'})

    def quote_folder(self):
        folder = self.folder('quote', roles=['purchaser'])
        self.rule('quote', 'purchaser')
        return folder

    def test_disjoint_and_overlapping_quotes_append_once_without_replacing(self):
        folder = self.quote_folder()
        other = Item.objects.create(code='A2', name='水泵', specification='X9', unit='台')
        InquiryLine.objects.create(inquiry=self.inquiry, item=other, quantity=1)
        self.put(folder, self.sheet(), role='purchaser')
        self.run_rules()
        first = InquiryQuote.objects.get()

        def more(price):
            return book(
                [
                    [f'供应商：{self.supplier.name}'],
                    ['品名', '规格型号', '单位', '数量', '含税单价（元）'],
                    ['气缸', 'SC50×100', '只', 4, price],
                    ['水泵', 'X9', '台', 1, 77.125],
                ]
            )

        self.put(folder, more(99), role='purchaser')
        self.run_rules()
        self.assertEqual(InquiryQuote.objects.get(), first)
        self.put(folder, more(120.5), role='purchaser')
        self.run_rules()
        self.put(folder, self.sheet(header='含税单价'), role='purchaser')
        self.run_rules()
        self.run_rules()
        self.assertEqual(InquiryQuote.all_objects.count(), 2)
        self.assertEqual(InquiryQuote.objects.get(line__item=other).unit_price, Decimal('77.125'))
        self.assertEqual(InquiryQuote.objects.get(line__item=self.item), first)
        self.assertEqual(InboxFile.objects.filter(status='done').count(), 3)
        self.assertEqual(InboxFile.objects.filter(status='pending').count(), 1)
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_explicit_inquiry_number_and_late_ambiguity(self):
        folder = self.quote_folder()
        self.put(folder, self.sheet(), role='purchaser')
        body = {'project': self.project.pk, 'title': '另一张', 'lines': [{'item': self.item.pk, 'quantity': '4'}]}
        self.post('purchaser', 'inquiries/', body, status=201)
        self.run_rules()
        self.assertFalse(InquiryQuote.objects.exists())

        def numbered(code):
            return book(
                [
                    [f'供应商：{self.supplier.name}'],
                    [f'询价单号：{code}'],
                    ['品名', '规格型号', '单位', '数量', '含税单价'],
                    ['气缸', 'SC50×100', '只', 4, 150],
                ]
            )

        wrong = self.put(folder, numbered('XJ999999999'), role='purchaser')
        self.assertEqual(wrong['status'], 'rejected')
        self.put(folder, numbered(f'XJ{self.inquiry.pk:06d}'), role='purchaser')
        self.run_rules()
        self.assertEqual(InquiryQuote.objects.get().inquiry, self.inquiry)

    def test_late_newer_inquiries_do_not_hide_an_old_match(self):
        from apps.business.services import quote_reading

        Inquiry.objects.bulk_create(
            [Inquiry(project=self.project, title=f'其他{i}', kind=self.inquiry.kind) for i in range(101)]
        )
        read = quote_reading.incoming(self.users['purchaser'], self.sheet())
        self.assertEqual(quote_reading.open_inquiries(self.users['purchaser'], read), [(self.inquiry, 1, 1)])

    def test_wrong_mailbox_does_not_register_a_suppliers_price(self):
        self.quote_folder()
        self.rule('mail_file', 'purchaser')
        self.letter('气缸报价.xlsx')
        self.supplier.email = 'updated@example.com'
        self.supplier.save()
        self.run_rules()
        self.assertFalse(InquiryQuote.objects.exists())

    def test_withdrawn_supplier_line_stays_withdrawn(self):
        folder = self.quote_folder()
        self.put(folder, self.sheet(), role='purchaser')
        self.run_rules()
        InquiryQuote.objects.get().soft_delete(self.users['purchaser'])
        self.put(folder, self.sheet(header='含税单价'), role='purchaser')
        self.run_rules()
        self.assertFalse(InquiryQuote.objects.exists())
        self.assertEqual(InboxFile.objects.filter(status='pending').count(), 1)

    def test_quote_and_file_roll_back_together(self):
        folder = self.quote_folder()
        self.put(folder, self.sheet(), role='purchaser')
        with (
            patch('apps.business.services.inbox._conclude', side_effect=RuntimeError('interrupted')),
            self.assertLogs('apps.business.services.autopilot.base', 'ERROR'),
        ):
            runner.run()
        self.assertFalse(InquiryQuote.objects.exists())
        self.assertEqual(InboxFile.objects.get().status, 'pending')

    def test_quote_stops_when_operator_is_disabled_during_read(self):
        from apps.business.services import quote_reading

        folder = self.quote_folder()
        self.put(folder, self.sheet(), role='purchaser')
        original = quote_reading.incoming

        def disable(*args, **kwargs):
            read = original(*args, **kwargs)
            AutoRule.objects.filter(name='quote').update(enabled=False)
            return read

        with patch.object(quote_reading, 'incoming', side_effect=disable):
            self.run_rules()
        self.assertFalse(InquiryQuote.objects.exists())
        self.assertEqual(InboxFile.objects.get().status, 'pending')

    def test_second_quote_from_the_same_supplier_is_not_replaced(self):
        folder = self.folder('quote', roles=['purchaser'])
        self.rule('quote', 'purchaser')
        self.put(folder, self.sheet(), role='purchaser')
        self.run_rules()
        self.put(folder, self.sheet(price=99), role='purchaser')
        self.run_rules()
        self.assertEqual(InquiryQuote.objects.get().unit_price, Decimal('120.5'))


class QuoteColumnTests(RuleFixtures, RecognitionFixtures, TestCase):
    def test_new_price_heading_is_read_once_and_only_sends_the_unknown_heading(self):
        item = Item.objects.create(code='AQ1', name='磁性气缸', specification='XY88', unit='只')
        body = {'project': self.project.pk, 'title': '单价识别', 'lines': [{'item': item.pk, 'quantity': '3'}]}
        self.post('purchaser', 'inquiries/', body, status=201)
        folder = self.folder('quote', roles=['purchaser'])
        self.rule('quote', 'purchaser')
        self.answer = columns('表头', 1, unit_price=0)
        self.put(
            folder,
            book(
                [
                    [f'供应商：{self.supplier.name}'],
                    ['品名', '规格型号', '单位', '数量', '含税优惠供货价'],
                    ['磁性气缸', 'XY88', '只', 3, 18.523],
                ]
            ),
            role='purchaser',
        )
        self.run_rules()
        self.assertEqual(len(self.ai.requests), 1)
        self.assertIn('含税优惠供货价', self.sent())
        self.assertNotIn('XY88', self.sent())
        self.assertNotIn('18.523', self.sent())
        self.assertEqual(InquiryQuote.objects.get().unit_price, Decimal('18.523'))


class ClaimTests(RuleFixtures, RecognitionFixtures, TestCase):
    TAX = '91310000TEST00001X'
    NUMBER = '26319000000000000001'

    def setUp(self):
        super().setUp()
        Company.objects.filter(pk=1).update(tax_id=self.TAX)
        self.originals = {}

    def token(self, *, file=None, **values):
        self.answer = {'tickets': [ticket(buyer_tax_id=self.TAX, **{'number': self.NUMBER, **values})]}
        number, amount = values.get('number', self.NUMBER), values.get('amount', '39.50')
        file = file or self.pdf(number, amount)
        file.seek(0)
        content = file.read()
        token_value = self.upload('expense-claims/read-ticket/', file, role='member')['token']
        self.originals[token_value] = (file.name, content)
        return token_value

    def pdf(self, number, amount):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile('票.pdf', pdf([f'Invoice {number}', f'Total {amount} yuan', f'Buyer {self.TAX}']))

    def claim(self, token, amount='39.50', *, attach=True):
        body = {
            'category': 'office',
            'expense_date': '2026-09-01',
            'amount': amount,
            'title': '办公用品',
            'detail': '',
            **({'ticket_tokens': [token] if isinstance(token, str) else token} if token else {}),
        }
        pk = self.post('member', 'expense-claims/', body, status=201)['id']
        claim = ExpenseClaim.objects.get(pk=pk)
        if attach:
            from django.core.files.uploadedfile import SimpleUploadedFile

            from apps.business.services import documents

            for value in set(body.get('ticket_tokens', [])):
                name, content = self.originals[value]
                documents.upload(
                    self.users['member'],
                    str(uuid4()),
                    None,
                    'receipt',
                    SimpleUploadedFile(name, content),
                    expense_claim_id=pk,
                )
        return claim

    def outcome(self, claim):
        self.run_rules()
        claim.refresh_from_db()
        return claim.status, self.record(key=f'claim:{claim.pk}').detail

    def ledger_invoice(self, number=None, **changes):
        from apps.business.models import Invoice

        data = dict(
            direction='input',
            invoice_number=number or self.NUMBER,
            invoice_date='2026-09-01',
            partner=self.supplier,
            amount=Decimal('39.50'),
            note='办公用品',
        )
        return Invoice.objects.create(**{**data, **changes})

    def test_claim_first_uses_existing_cost_and_reopens_on_unpay(self):
        from apps.business.models import CompanyExpense
        from apps.business.services import invoices

        claim = self.claim(self.token())
        self.post('hr_admin', f'expense-claims/{claim.pk}/approve/')
        self.post('finance', f'expense-claims/{claim.pk}/pay/', {'pay_date': '2026-09-02'})
        result = self.post(
            'finance',
            'invoices/',
            {
                'direction': 'input',
                'invoice_number': self.NUMBER,
                'invoice_date': '2026-09-01',
                'partner': self.supplier.pk,
                'amount': '39.50',
                'note': '办公用品',
            },
            status=201,
        )
        self.assertIn('报销', result['link_hint'])
        self.get('member', 'invoices/match/', status=403)
        report = self.get('finance', 'invoices/match/')
        self.assertEqual(report['claim_review'][0]['claim'], claim.code)
        self.assertFalse(report['claim_review'][0]['conflict'])
        self.assertFalse(report['unmatched'] or report['results'])
        self.assertFalse(invoices.waiting_invoices().exists())
        self.assertEqual(CompanyExpense.objects.count(), 1)
        self.post('finance', f'expense-claims/{claim.pk}/unpay/', {'reason': '核对归属'})
        review = self.get('finance', 'invoices/match/')
        self.assertFalse(review['claim_review'])
        self.assertEqual(review['unmatched'][0]['category'], '报销票号待核')
        self.assertTrue(invoices.waiting_invoices().exists())
        self.assertFalse(CompanyExpense.objects.filter(cancelled=False).exists())

    def test_existing_company_expense_prevents_automatic_approval_and_payment(self):
        from apps.business.models import CompanyExpense

        self.rule('claim', 'finance')
        invoice = self.ledger_invoice()
        item = {'invoice': invoice.pk, 'action': 'company_expense', 'expense_category': 'office'}
        self.post('finance', 'invoices/ai-apply/', {'items': [item]})
        # 即使旧备注不含转换标识，仍可按不可修改的审计找到原费用。
        type(invoice).objects.filter(pk=invoice.pk).update(note='')
        claim = self.claim(self.token())
        state, reason = self.outcome(claim)
        self.assertEqual(state, 'submitted')
        self.assertIn('已有入账依据', reason)
        self.post('hr_admin', f'expense-claims/{claim.pk}/approve/')
        self.post('finance', f'expense-claims/{claim.pk}/pay/', {'pay_date': '2026-09-02'}, status=409)
        claim.refresh_from_db()
        self.assertEqual(claim.status, 'approved')
        self.assertEqual(CompanyExpense.objects.count(), 1)

    def test_claim_after_preview_blocks_expense_and_cancellation_releases_it(self):
        from apps.business.models import CompanyExpense

        inv = self.ledger_invoice()
        claim = self.claim(self.token())
        item = {'invoice': inv.pk, 'action': 'company_expense', 'expense_category': 'office'}
        with patch('apps.core.ai.ask') as model:
            result = self.post('finance', 'invoices/ai-match/', {})
            self.assertIn(claim.code, result['unmatched'][0]['reason'])
            self.assertFalse(result['results'])
            self.post('finance', 'invoices/ai-apply/', {'items': [item]}, status=409)
            model.assert_not_called()
        self.assertFalse(CompanyExpense.objects.exists())
        self.post('member', f'expense-claims/{claim.pk}/cancel/')
        self.post('finance', 'invoices/ai-apply/', {'items': [item]})
        self.assertEqual(CompanyExpense.objects.count(), 1)

    def test_project_claim_and_accounting_history_conflict_are_not_auto_corrected(self):
        from apps.business.models import Payment
        from apps.business.services.agents import finance

        claim = self.claim(self.token())
        ExpenseClaim.objects.filter(pk=claim.pk).update(project=self.project)
        self.post('manager', f'expense-claims/{claim.pk}/approve/')
        self.post('finance', f'expense-claims/{claim.pk}/pay/', {'pay_date': '2026-09-02'})
        inv = self.ledger_invoice(note='[已转公司费用:历史]')
        report = self.get('finance', 'invoices/match/')
        self.assertTrue(report['claim_review'][0]['project_cost'])
        self.assertTrue(report['claim_review'][0]['conflict'])
        self.assertIn(
            'invoice:paid-claims', {r.key for r in finance.collect(self.users['finance'], timezone.localdate())}
        )
        self.assertEqual(finance.collect(self.users['member'], timezone.localdate()), [])
        self.assertEqual(Payment.objects.count(), 1)
        type(inv).objects.filter(pk=inv.pk).update(amount=Decimal('45.00'))
        self.assertFalse(self.get('finance', 'invoices/match/')['claim_review'])

    def test_no_false_positive_from_suffix_output_or_unrelated_short_number(self):
        from apps.business.services import invoice_claims

        claim = self.claim(None)
        ExpenseClaim.objects.filter(pk=claim.pk).update(detail=f'票号 {self.NUMBER}9，发票号码 12345678')
        inv = self.ledger_invoice()
        sale = self.ledger_invoice(direction='output', partner=self.customer)
        short = self.ledger_invoice('12345678', amount=Decimal('12.00'))
        self.assertEqual(invoice_claims.holds([inv, sale, short]), {})
        ExpenseClaim.objects.filter(pk=claim.pk).update(detail=f'票号 {self.NUMBER}')
        self.assertEqual(invoice_claims.holds([inv, sale, short]), {inv.pk: claim.code})

    def test_two_signed_originals_cross_dates_wait_for_whole_group_and_recheck_on_unpay(self):
        from apps.business.models import CompanyExpense
        from apps.business.services import invoices
        from apps.business.services.agents import finance
        from apps.business.services.chat import reconcile

        self.rule('claim', 'finance')
        second = '26319000000000000009'
        claim = self.claim([self.token(), self.token(number=second, date='2026-09-03', amount='12.35')], amount='51.85')
        self.assertEqual(len(claim.ticket_items), 2)
        self.assertEqual(claim.ticket_total, Decimal('51.85'))
        state, why = self.outcome(claim)
        self.assertEqual(state, 'approved', why)
        self.post('finance', f'expense-claims/{claim.pk}/pay/', {'pay_date': '2026-09-04'})
        first = self.ledger_invoice()
        report = self.get('finance', 'invoices/match/')
        self.assertFalse(report['claim_review'])
        self.assertEqual(report['claim_issues'][0]['missing'], [second])
        self.assertEqual(report['unmatched'][0]['category'], '报销票号待核')
        self.assertIn(
            'invoice:claim-gaps', {r.key for r in finance.collect(self.users['finance'], timezone.localdate())}
        )
        with patch.object(ai, 'ask') as model:
            self.assertIn(second, reconcile.spoken_invoices(self.users['finance'], '报销查发票'))
            self.assertNotIn(second, reconcile.spoken_invoices(self.users['member'], '报销查发票'))
            other = self.ledger_invoice(second, invoice_date='2026-09-03', amount=Decimal('12.35'))
            report = self.get('finance', 'invoices/match/')
            self.assertFalse(report['claim_issues'] or report['unmatched'])
            self.assertEqual({r['invoice'] for r in report['claim_review']}, {first.pk, other.pk})
            self.assertEqual({r['claim_amount'] for r in report['claim_review']}, {'51.85'})
            self.assertIn('逐票吻合 2 张', reconcile.spoken_invoices(self.users['finance'], '核对报销发票'))
            self.assertEqual(self.post('finance', 'invoices/ai-match/', {})['total_unlinked'], 0)
            model.assert_not_called()
        self.assertEqual(CompanyExpense.objects.filter(cancelled=False).count(), 1)
        self.post('finance', f'expense-claims/{claim.pk}/unpay/', {'reason': '核对报销单'})
        self.assertEqual(invoices.waiting_invoices().count(), 2)
        self.assertFalse(CompanyExpense.objects.filter(cancelled=False).exists())

    def test_same_sum_with_swapped_amounts_or_duplicate_ledger_rows_never_closes_a_group(self):
        from apps.business.services import invoices

        second = '26319000000000000009'
        claim = self.claim([self.token(), self.token(number=second, amount='12.35')], amount='51.85')
        self.post('hr_admin', f'expense-claims/{claim.pk}/approve/')
        self.post('finance', f'expense-claims/{claim.pk}/pay/', {'pay_date': '2026-09-04'})
        first = self.ledger_invoice(amount=Decimal('12.35'))
        other = self.ledger_invoice(second)
        report = self.get('finance', 'invoices/match/')
        self.assertIn('单票金额', report['claim_issues'][0]['reason'])
        self.assertFalse(report['claim_review'])
        self.assertEqual(invoices.waiting_invoices().count(), 2)
        type(first).objects.filter(pk=first.pk).update(amount=Decimal('39.50'))
        type(other).objects.filter(pk=other.pk).update(amount=Decimal('12.35'))
        self.ledger_invoice(second, partner=self.customer, amount=Decimal('12.35'))
        self.assertIn('多张有效', self.get('finance', 'invoices/match/')['claim_issues'][0]['reason'])
        self.assertEqual(invoices.waiting_invoices().count(), 3)
        ExpenseClaim.objects.filter(pk=claim.pk).update(ticket_items=[])
        self.assertIn('旧报销', self.get('finance', 'invoices/match/')['claim_issues'][0]['reason'])

    def test_automatic_approval_needs_original_attachment_and_consistent_ledger(self):
        self.rule('claim', 'finance')
        original = self.claim(self.token())
        Document.objects.filter(expense_claim=original).update(sha256='a' * 64)
        second = '26319000000000000008'
        wrong = self.claim(self.token(number=second))
        self.ledger_invoice(second, invoice_date='2026-09-02')
        self.run_rules()
        for claim, why in [(original, '附件已更换'), (wrong, '财务复核')]:
            claim.refresh_from_db()
            self.assertEqual(claim.status, 'submitted')
            self.assertIn(why, self.record(key=f'claim:{claim.pk}').detail)

    def test_legacy_single_invoice_can_still_be_reused_without_inventing_evidence(self):
        claim = self.claim(self.token())
        ExpenseClaim.objects.filter(pk=claim.pk).update(ticket_items=[])
        self.post('hr_admin', f'expense-claims/{claim.pk}/approve/')
        self.post('finance', f'expense-claims/{claim.pk}/pay/', {'pay_date': '2026-09-04'})
        self.ledger_invoice()
        report = self.get('finance', 'invoices/match/')
        self.assertEqual(report['claim_review'][0]['claim'], claim.code)
        self.assertFalse(report['claim_issues'])

    def test_clean_invoice_is_approved_but_not_paid(self):
        self.rule('claim', 'finance')
        claim = self.claim(self.token())
        status, detail = self.outcome(claim)
        self.assertEqual(status, 'approved', detail)
        self.assertEqual(claim.approver, self.users['finance'])
        self.assertIsNone(claim.company_expense)

    def test_reasons_to_leave_it_to_a_person(self):
        self.rule('claim', 'finance', claim_limit='100')
        cases = [
            (self.claim(None), '拍票识别'),
            (self.claim(self.token(), attach=False), '附件'),
            (self.claim(self.token(number='26319000000000000002', file=photo())), '核对'),
            (self.claim(self.token(number='26319000000000000004'), amount='50'), '票面合计'),
            (self.claim(self.token(number='26319000000000000005', amount='200.00'), amount='200'), '单张限额'),
        ]
        self.run_rules()
        for claim, words in cases:
            with self.subTest(words=words):
                claim.refresh_from_db()
                self.assertEqual(claim.status, 'submitted')
                self.assertIn(words, self.record(key=f'claim:{claim.pk}').detail)

    def test_same_ticket_twice_does_not_double_the_total(self):
        self.rule('claim', 'finance')
        token = self.token()
        claim = self.claim([token, token], amount='79')
        self.assertEqual(claim.ticket_total, Decimal('39.50'))
        self.assertEqual(len(claim.ticket_items), 1)
        status, detail = self.outcome(claim)
        self.assertEqual(status, 'submitted')
        self.assertIn('核对', detail)

    def test_used_invoice_and_monthly_limit(self):
        self.rule('claim', 'finance', month_limit='60')
        token = self.token()
        first = self.claim(token)
        self.assertEqual(self.outcome(first)[0], 'approved')
        self.assertIn('里报过', self.outcome(self.claim(token))[1])
        self.assertIn('每月限额', self.outcome(self.claim(self.token(number='26319000000000000009')))[1])

    def test_approver_never_approves_own_claim_and_admin_cannot_be_actor(self):
        self.post('admin', 'auto-rules/claim/', {'enabled': True, 'actor': self.users['admin'].pk}, status=400)
        self.rule('claim', 'finance')
        claim = self.claim(self.token())
        ExpenseClaim.objects.filter(pk=claim.pk).update(applicant=self.users['finance'])
        self.assertIn('就是报销人', self.outcome(claim)[1])


class HoursTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.member = self.users['member']
        self.work = Task.objects.create(
            project=self.project,
            title='装配',
            kind='assembly',
            assignee=self.member,
            started_date=self.today(-60),
            due_date=self.today(10),
        )
        self.last_month = timezone.localdate().replace(day=1) - timedelta(days=1)

    def draft(self, hours='8', day=None):
        return TimeDraft.objects.create(
            task=self.work, user=self.member, date=day or self.last_month, hours=Decimal(hours), created_by=self.member
        )

    def attendance(self, days='1', **values):
        period = HRAttendancePeriod.objects.create(month=f'{self.last_month:%Y-%m}')
        return HRAttendanceRecord.objects.create(
            period=period, employee=self.member, actual_days=Decimal(days), **values
        )

    def test_hours_within_attendance_are_booked(self):
        self.rule('time')
        draft = self.draft()
        self.run_rules()
        # 还没导入考勤：等着，不猜。
        self.assertFalse(AutoRecord.objects.exists())
        self.attendance()
        self.run_rules()
        draft.refresh_from_db()
        self.assertEqual((draft.status, draft.reviewed_by), ('confirmed', self.users['manager']))
        self.assertEqual(TimeEntry.objects.get().hours, Decimal('8'))
        self.assertTrue(self.record(rule='time').done)

    def test_more_than_attendance_or_unchecked_attendance_is_left(self):
        self.rule('time')
        self.draft()
        self.draft('1')
        record = self.attendance()
        self.run_rules()
        self.assertIn('超过考勤 8', self.record(rule='time').detail)
        HRAttendanceRecord.objects.filter(pk=record.pk).update(actual_days=5, review_status='pending_review')
        self.run_rules()
        self.assertIn('还没有核对完', self.record(rule='time').detail)
        self.assertFalse(TimeEntry.objects.exists())

    def generated(self):
        self.run_rules()
        return TimeDraft.objects.filter(user=self.member).count()

    def test_draft_is_generated_only_when_the_day_is_unambiguous(self):
        self.rule('time', generate=True)
        AutoRule.objects.update(since=timezone.now() - timedelta(days=10))
        other = Task.objects.create(
            project=self.project, title='调试', kind='test', assignee=self.member, started_date=self.today(-60)
        )
        self.assertEqual(self.generated(), 0)
        Task.objects.filter(pk=other.pk).update(status='cancelled')
        leave = HRRequest.objects.create(
            code='HR-1',
            category='leave',
            leave_type='annual',
            status='approved',
            applicant=self.member,
            start_date=self.today(-9),
            end_date=self.today(1),
            duration_days=5,
        )
        self.assertEqual(self.generated(), 0)
        HRRequest.objects.filter(pk=leave.pk).update(status='cancelled')
        self.assertEqual(self.generated(), 1)
        # 被驳回后不再生成。
        TimeDraft.objects.update(status='rejected')
        self.assertEqual(self.generated(), 1)
        self.assertFalse(TimeEntry.objects.exists())

    def test_nothing_is_generated_unless_asked(self):
        self.rule('time')
        AutoRule.objects.update(since=timezone.now() - timedelta(days=10))
        self.assertEqual(self.generated(), 0)


class EmailFillTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()

    def test_two_columns_fill_many_partners_at_once(self):
        rows = f'{self.supplier.name}\ta@supplier.example.com\n{self.customer.code}，b@customer.example.com\n\n'
        self.assertEqual(self.post('admin', 'partners/emails/', {'rows': rows}), {'changed': 2, 'same': 0})
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.email, 'a@supplier.example.com')
        self.assertEqual(self.post('admin', 'partners/emails/', {'rows': rows}), {'changed': 0, 'same': 2})
        self.assertEqual(AuditLog.objects.filter(operation='partner.email').count(), 2)

    def test_one_bad_line_saves_nothing_and_names_the_line(self):
        rows = f'{self.supplier.name},a@supplier.example.com\n没有这家,b@x.example.com\n{self.customer.name},不是邮箱\n只有名字'
        error = str(self.post('admin', 'partners/emails/', {'rows': rows}, status=400))
        for words in ('第 2 行', '第 3 行', '第 4 行'):
            self.assertIn(words, error)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.email, '')

    def test_people_only_change_partners_they_may_edit(self):
        self.post('purchaser', 'partners/emails/', {'rows': f'{self.supplier.name},a@s.example.com'})
        self.post('sales_manager', 'partners/emails/', {'rows': f'{self.supplier.name},a@s.example.com'}, status=400)
        self.post('member', 'partners/emails/', {'rows': f'{self.supplier.name},a@s.example.com'}, status=403)
