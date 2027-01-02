"""岗位助手直接办事：不涉及钱的办完并留痕，办不成的如实留给负责人，不重复发，不碰钱。"""

from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.business.models import (
    AgentRun,
    AgentSuggestion,
    BankMatch,
    BankRecord,
    Delivery,
    Entry,
    Inquiry,
    Item,
    Partner,
    Payment,
    PurchaseLine,
    PurchaseOrder,
    SalesOrder,
    Task,
)
from apps.business.services.agents import registry
from apps.core.models import AuditLog, Comment, Company
from apps.core.tests.mail_server import FakeMail, configure_mail

from .agent_fixtures import AgentFixtures
from .test_agents import collecting, reminder


class AutoTests(AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()

    def run_auto(self, role='purchaser', name='purchasing', *, enable=True):
        if enable:
            self.enable(name, role, auto=True)
        with self.captureOnCommitCallbacks(execute=True):
            return self.check(role)

    def with_mail(self, supplier=None):
        configure_mail()
        supplier = supplier or self.supplier
        supplier.email = 'sales@supplier.example.com'
        supplier.save()

    def rows(self, kind):
        return list(AgentSuggestion.objects.filter(kind=kind).order_by('id'))

    def test_money_matters_are_never_automatic(self):
        reminders = {
            'finance': set(registry.AGENTS['finance'].kinds)
            - {'bank_history', 'bill_history', 'joint_history', 'invoice_link'},
            'purchasing': {'shortage_manual', 'low_stock', 'returned_purchase', 'stale_draft'},
            'project': {'over_budget', 'stale_forecast'},
            'sales': {'pending_quote', 'stale_sale'},
            'hr': {'attendance_missing', 'attendance_pending', 'payroll_stuck', 'leave_balance'},
        }
        for name, agent in registry.AGENTS.items():
            self.assertEqual(set(agent.kinds) - set(agent.apply) - set(agent.send), reminders[name])

    def test_shortage_only_reminds_until_human_confirms_and_is_never_auto_drafted(self):
        self.shortage()
        self.agreement()
        self.run_auto()
        # 采购助手不自动生成采购草稿，仅保留待确认提醒卡片。
        self.assertFalse(PurchaseOrder.objects.exists())
        row = self.suggestion('order_shortage')
        self.assertEqual(row.status, 'open')
        result = self.act(row, 'confirm')
        order = PurchaseOrder.objects.get(pk=result['result']['orders'][0]['id'])
        self.assertEqual((order.status, order.created_by), ('draft', self.users['purchaser']))
        self.assertNotIn('[合单', order.note)
        self.run_auto(enable=False)
        self.assertEqual(PurchaseOrder.objects.count(), 1)

    def received(self, reference='R1', amount='300', **values):
        return BankRecord.objects.create(
            date=self.today(-40),
            account='工行',
            reference=reference,
            counterparty=self.customer.name,
            amount=amount,
            reason='货款',
            created_by=self.users['finance'],
            **values,
        )

    def owed(self, project, amount='300'):
        return Entry.objects.create(
            project=project,
            kind='receivable',
            title='进度款',
            amount=amount,
            due_date=self.today(-30),
            created_by=self.users['finance'],
        )

    def test_finance_review_rotates_without_random_repeats(self):
        from datetime import date

        from apps.business.services.agents import finance as scan

        rows = [self.received(f'ROUND-{n}', '77') for n in range(3)]
        candidates = BankRecord.objects.filter(pk__in=[b.pk for b in rows])
        friday, saturday, monday = date(2026, 10, 9), date(2026, 10, 10), date(2026, 10, 12)
        with patch.object(scan, 'BANK_LIMIT', 2):
            first = list(scan._window(candidates, friday))
            self.assertEqual(first, list(scan._window(candidates, saturday)))
            self.assertCountEqual(first + list(scan._window(candidates, monday)), rows)
        self.assertFalse(Payment.objects.exists())

    def test_same_label_different_target_and_legacy_proposal_never_post(self):
        from rest_framework.exceptions import ValidationError

        from apps.business.services.agents import finance

        first = self.owed(self.active_project())
        self.received()
        plan = finance._settled_bank(self.today())[0].payload
        first.cancelled = True
        first.save()
        self.owed(first.project)
        with self.assertRaises(ValidationError):
            finance.book(self.users['finance'], 'different-target', plan)
        plan.pop('plan')
        with self.assertRaises(ValidationError):
            finance.book(self.users['finance'], 'old-plan', plan)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(BankMatch.objects.exists())

    def test_permission_removed_before_auto_commit_does_not_book(self):
        self.owed(self.active_project())
        self.received()
        self.enable('finance', 'finance', auto=True)
        with self.captureOnCommitCallbacks() as callbacks:
            self.check('finance')
        self.assertTrue(callbacks)
        User.objects.filter(pk=self.users['finance'].pk).update(role='warehouse')
        for callback in callbacks:
            callback()
        self.assertFalse(Payment.objects.exists())

    def joint_sources(self):
        from apps.business.models import AcceptanceBill

        project = self.active_project()
        self.owed(project, '10800')
        bank = self.received(amount='4800')
        bill = AcceptanceBill.objects.create(
            bill_type=AcceptanceBill.BillType.BANK,
            direction=AcceptanceBill.Direction.IN,
            bill_no='539000000000000000000000000098',
            amount='6000.00',
            trade_date=bank.date,
            counterparty=self.customer.name,
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        return bank, bill

    def test_finance_assistant_prepares_one_joint_confirmation_without_silent_posting(self):
        from apps.business.models import BillMatch

        self.joint_sources()
        self.run_auto('finance', 'finance')
        row = self.suggestion('joint_history')
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(self.rows('unclaimed_bank'))
        self.assertIn('10800.00', row.title)
        self.assertTrue(self.act(row, 'confirm', 'finance')['done'])
        self.run_auto('finance', 'finance', enable=False)
        self.assertEqual(BankMatch.objects.count(), 1)
        self.assertEqual(BillMatch.objects.count(), 1)
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(len(self.rows('joint_history')), 1)

    def test_joint_proposal_expires_if_bank_needs_review(self):
        bank, _ = self.joint_sources()
        self.run_auto('finance', 'finance')
        row = self.suggestion('joint_history')
        BankRecord.objects.filter(pk=bank.pk).update(needs_review=True)
        self.assertFalse(self.act(row, 'confirm', 'finance')['done'])
        self.assertFalse(Payment.objects.exists())

    def test_finance_prepares_historical_invoice_links_without_registering_receipts(self):
        from apps.business.models import Invoice

        project = self.active_project()
        for idx in range(2):
            Invoice.objects.create(
                direction='output',
                invoice_number=f'PAST-{idx}',
                amount='200.00',
                partner=self.customer,
                invoice_date=self.today(-150),
            )
        self.run_auto('finance', 'finance')
        proposal = self.suggestion('invoice_link')
        self.assertEqual(len(proposal.payload['links']), 2)
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())
        result = self.act(proposal, 'confirm', 'finance', key='link-past')
        self.assertTrue(result['done'])
        self.assertEqual(self.act(proposal, 'confirm', 'finance', key='link-past'), result)
        self.run_auto('finance', 'finance', enable=False)
        self.assertFalse(AgentSuggestion.objects.filter(kind='invoice_link', status='open').exists())
        self.assertEqual(Invoice.objects.filter(sale=project.sale).count(), 2)
        self.assertFalse(Payment.objects.exists())

    def test_agent_links_one_bank_to_two_existing_payments_once(self):
        bank = self.received()
        for amount in ('120', '180'):
            entry = self.owed(self.active_project(), amount)
            Payment.objects.create(
                entry=entry,
                amount=amount,
                date=bank.date,
                reason='已登记',
                method='bank',
                account=bank.account,
                reference=bank.reference,
                created_by=self.users['finance'],
            )
        self.run_auto('finance', 'finance')
        self.run_auto('finance', 'finance', enable=False)
        self.assertEqual(bank.matches.count(), 2)
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(len(self.rows('bank_history')), 1)

    def test_money_already_received_is_booked_once_and_only_when_certain(self):
        project = self.active_project()
        entry = self.owed(project)
        bank = self.received()
        self.received('R2', '77')
        self.run_auto('finance', 'finance')
        payment = Payment.objects.get(entry=entry)
        self.assertEqual((payment.amount, payment.created_by), (300, self.users['finance']))
        self.assertEqual([row['title'] for row in self.mine('finance')['recent']], [self.rows('bank_history')[0].title])
        self.assertIn('1 笔', self.suggestion('unclaimed_bank').reason)
        # 财务解除匹配后，助手不再把它入回去。
        match = BankMatch.objects.get(bank=bank)
        self.post('finance', f'bank-records/{bank.pk}/unmatch/', {'match': match.pk, 'reason': '认错了'})
        self.run_auto('finance', 'finance', enable=False)
        self.assertEqual(BankMatch.objects.filter(bank=bank, reversal_of__isnull=True).count(), 1)

    def test_bill_and_internal_transfer_auto_book_once_and_respect_undo(self):
        from apps.business.models import AcceptanceBill, BankAccount, BankOffset, BillMatch

        project = self.active_project()
        entry = self.owed(project, '500')
        bill = AcceptanceBill.objects.create(
            bill_type=AcceptanceBill.BillType.BANK,
            direction=AcceptanceBill.Direction.IN,
            bill_no='539000000000000000000000000099',
            amount='500.00',
            trade_date=self.today(-5),
            counterparty=self.customer.name,
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        BankAccount.objects.create(
            account='622200010001',
            bank='ICBC',
            alias='基本户',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        BankAccount.objects.create(
            account='622200020002',
            bank='CCB',
            alias='一般户',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        out_bank = BankRecord.objects.create(
            date=self.today(-3),
            account='622200010001',
            reference='TR-OUT-1',
            counterparty='本公司一般户',
            amount='-1200.00',
            reason='内部资金调拨',
            source={'counterparty_account': '622200020002'},
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        BankRecord.objects.create(
            date=self.today(-3),
            account='622200020002',
            reference='TR-IN-1',
            counterparty='本公司基本户',
            amount='1200.00',
            reason='内部资金调拨',
            source={'counterparty_account': '622200010001'},
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        self.run_auto('finance', 'finance')
        self.assertEqual(Payment.objects.filter(entry=entry).count(), 1)
        self.assertEqual(BillMatch.objects.filter(bill=bill, reversal_of__isnull=True).count(), 1)
        offset = BankOffset.objects.get(kind=BankOffset.Kind.TRANSFER, reversal_of__isnull=True)
        # 撤销票据核销与撤销内部互转后，财务助手不再重新入账。
        bm = BillMatch.objects.get(bill=bill, reversal_of__isnull=True)
        self.post('finance', f'acceptance-bills/{bill.pk}/unmatch/', {'match': bm.pk, 'reason': '人工复核'})
        self.post(
            'finance', f'bank-records/{out_bank.pk}/reverse-transfer/', {'offset': offset.pk, 'reason': '人工复核'}
        )
        self.run_auto('finance', 'finance', enable=False)
        self.assertEqual(BillMatch.objects.filter(bill=bill, reversal_of__isnull=True).count(), 1)
        self.assertEqual(BankOffset.objects.filter(kind=BankOffset.Kind.TRANSFER, reversal_of__isnull=True).count(), 1)

    def test_two_possible_receivables_are_left_to_a_person(self):
        project = self.active_project()
        self.owed(project)
        self.owed(project)
        self.received()
        self.run_auto('finance', 'finance')
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(self.suggestion('unclaimed_bank').status, 'open')

    def test_locked_period_keeps_the_line_for_a_person(self):
        project = self.active_project()
        self.owed(project)
        self.received()
        Company.objects.update_or_create(pk=1, defaults={'name': '测试公司', 'locked_through': self.today(-10)})
        self.run_auto('finance', 'finance')
        self.assertFalse(Payment.objects.exists())
        self.assertIn('没有办成', self.suggestion('bank_history').result['blocked'])

    def test_switching_auto_off_only_reminds(self):
        self.shortage()
        self.agreement()
        self.enable(auto=False)
        with self.captureOnCommitCallbacks(execute=True):
            self.check()
        self.assertFalse(PurchaseOrder.objects.exists())
        self.assertEqual(self.suggestion('order_shortage').status, 'open')

    def test_unpriced_shortage_starts_one_inquiry_and_then_waits_for_a_person(self):
        project, line = self.shortage()
        self.run_auto()
        inquiry = Inquiry.objects.get()
        self.assertEqual((inquiry.project, inquiry.lines.get().bom_line), (project, line))
        self.run_auto(enable=False)
        self.assertEqual(Inquiry.objects.count(), 1)
        self.assertIn('等报价后定标', str(self.suggestion('shortage_manual').facts))
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_low_stock_with_an_agreement_requires_human_confirmation_to_draft(self):
        Item.objects.filter(pk=self.item.pk).update(safety_stock='8', lead_days=4)
        self.agreement()
        self.run_auto()
        self.assertFalse(PurchaseOrder.objects.exists())
        row = self.suggestion('restock')
        self.assertEqual(row.status, 'open')
        self.act(row, 'confirm')
        line = PurchaseLine.objects.select_related('purchase__project').get()
        self.assertTrue(line.purchase.project.is_stock_pool)
        self.assertEqual((line.purchase.status, line.quantity, line.due_date), ('draft', 8, self.today(4)))
        self.run_auto(enable=False)
        self.assertEqual(PurchaseOrder.objects.count(), 1)

    def test_one_letter_per_supplier_and_the_follow_up_is_recorded(self):
        project = self.active_project()
        for code in ('PO-A', 'PO-B'):
            self.order(project, code=code, due=-2)
        self.with_mail()
        with FakeMail() as box:
            self.run_auto()
            self.run_auto(enable=False)
        self.assertEqual(len(box.sent), 1)
        letter = box.sent[0]
        self.assertEqual(letter.to, ['sales@supplier.example.com'])
        self.assertIn('1. 采购单 PO-A', letter.body)
        self.assertIn('2. 采购单 PO-B', letter.body)
        self.assertEqual(letter.body.count('请回复预计发出日期'), 1)
        self.assertNotIn('987', letter.body)
        self.assertEqual({row.status for row in self.rows('chase')}, {'auto'})
        self.assertEqual(AuditLog.objects.filter(operation='purchase.expedite').count(), 2)

    def test_missing_address_or_mailbox_is_reported_not_claimed(self):
        self.order(self.active_project(), due=-2)
        self.run_auto()
        self.assertIn('没有填邮箱', self.mine()['items'][0]['blocked'])
        self.supplier.email = 'sales@supplier.example.com'
        self.supplier.save()
        self.run_auto(enable=False)
        self.assertIn('还没有启用公司发件邮箱', self.mine()['items'][0]['blocked'])
        self.assertFalse(AuditLog.objects.filter(operation='purchase.expedite').exists())

    def test_failed_letter_is_tried_again_but_an_uncertain_one_is_not(self):
        self.order(self.active_project(), due=-2)
        self.with_mail()
        address = self.supplier.email
        with FakeMail(refuse=True):
            self.run_auto()
        self.assertIn('连不上邮件服务器', self.suggestion('chase').result['blocked'])
        with FakeMail(reject=[address]):
            self.run_auto(enable=False)
        self.assertIn('拒收', self.suggestion('chase').result['blocked'])
        with FakeMail(drop=[address]):
            self.run_auto(enable=False)
        self.assertIn('不确定', self.suggestion('chase').result['blocked'])
        with FakeMail() as box:
            self.run_auto(enable=False)
            with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(minutes=30)):
                self.run_auto(enable=False)
        self.assertEqual(box.sent, [])
        self.assertIn('不确定', self.mine()['items'][0]['blocked'])
        self.act(self.suggestion('chase'), 'done')

    def test_dropped_connection_leaves_the_other_letters_for_next_time(self):
        project = self.active_project()
        other = Partner.objects.create(code='S-2', name='乙供应商', kind='supplier', email='b@example.com')
        self.order(project, code='PO-A', due=-2)
        self.order(project, code='PO-B', due=-2, supplier=other)
        self.with_mail()
        with FakeMail(drop=[self.supplier.email, other.email]):
            self.run_auto()
        texts = sorted(row.result['blocked'] for row in self.rows('chase'))
        self.assertEqual(sum('不会重发' in text for text in texts), 1)
        self.assertEqual(sum('下次再试' in text for text in texts), 1)
        with FakeMail() as box:
            self.run_auto(enable=False)
        self.assertEqual(len(box.sent), 1)

    def test_nothing_is_sent_when_the_run_is_rolled_back(self):
        self.order(self.active_project(), due=-2)
        self.with_mail()
        self.enable(auto=True)
        with FakeMail() as box, patch.object(AgentRun, 'save', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError), self.captureOnCommitCallbacks(execute=True):
                call_command('run_agents')
        self.assertEqual(box.sent, [])
        self.assertFalse(AgentSuggestion.objects.exists())

    def test_one_failure_keeps_its_reason_and_does_not_stop_the_rest(self):
        proj1, _ = self.shortage()
        proj2, _ = self.shortage(item=Item.objects.create(code='I-FAIL-2', name='垫片'))
        called = []

        def flaky(actor, key, payload):
            called.append(payload['project'])
            if payload['project'] == proj1.pk:
                raise RuntimeError('内部细节')
            return {'detail': '已建询价'}

        with patch.dict(registry.AGENTS['purchasing'].apply, {'inquiry': flaky}):
            self.enable(auto=True)
            with self.captureOnCommitCallbacks(execute=True):
                self.check()
        rows = {row.payload['project']: row for row in self.rows('inquiry')}
        self.assertEqual(rows[proj1.pk].status, 'open')
        self.assertEqual(rows[proj1.pk].result, {'blocked': '没有办成，请到原页面处理。'})
        self.assertEqual(rows[proj2.pk].status, 'auto')

    def test_handed_to_a_person_after_three_unsuccessful_reminders(self):
        self.enable(auto=True)
        self.with_mail()
        letter = reminder(
            message='请确认', payload={'to': 'partner', 'partner': self.supplier.pk, 'purchase': 0, 'subject': '主题'}
        )
        with FakeMail() as box, collecting('purchasing', letter):
            for _ in range(5):
                self.run_auto(enable=False)
                AgentSuggestion.objects.filter(status='auto').update(handled_at=timezone.now() - timedelta(days=8))
        self.assertEqual(len(box.sent), 3)
        self.assertIn('请你跟进', self.suggestion('chase').result['blocked'])

    def test_colleagues_are_reminded_inside_the_project(self):
        project = self.active_project()
        worker = self.users['purchaser']
        project.members.add(worker)
        Task.objects.create(
            project=project, title='装配护罩', kind='assembly', assignee=worker, due_date=self.today(-9)
        )
        self.run_auto('manager', 'project')
        comment = Comment.objects.get()
        self.assertEqual((comment.resource, comment.mentions), (f'project:{project.pk}', [worker.pk]))
        self.assertIn('装配护罩', comment.body)
        self.assertEqual(comment.author, self.users['manager'])
        self.run_auto('manager', 'project', enable=False)
        self.assertEqual(Comment.objects.count(), 1)
        rows = self.get('admin', 'agents/settings/')['agents']
        self.assertEqual(next(r for r in rows if r['name'] == 'project')['outcomes']['项目内部提醒'], 1)

    def test_people_who_cannot_open_the_project_are_left_to_the_owner(self):
        project = self.active_project()
        outsider = User.objects.create_user('outsider', password='x', role='warehouse')
        Task.objects.create(project=project, title='点料', kind='assembly', assignee=outsider, due_date=self.today(-9))
        with patch('apps.business.services.agents.notify.can_read_resource', return_value=False):
            self.run_auto('manager', 'project')
        self.assertFalse(Comment.objects.exists())
        self.assertEqual(self.suggestion('overdue_tasks').status, 'open')

    def test_contract_notice_goes_by_wecom_or_stays_with_hr(self):
        person = self.users['purchaser']
        person.contract_end_date = self.today(5)
        person.save()
        self.run_auto('hr_admin', 'hr')
        self.assertIn('没有绑定企业微信', self.suggestion('contract').result['blocked'])
        person.wecom_userid = 'wx-1'
        person.save()
        with (
            patch('apps.core.wecom.settings_snapshot', return_value={'enabled': True}),
            patch('apps.core.wecom.send_card', return_value={'sent': 1}) as card,
        ):
            self.run_auto('hr_admin', 'hr', enable=False)
        self.assertEqual(card.call_count, 1)
        self.assertEqual(self.rows('contract')[-1].status, 'auto')

    def sale(self, *, days=2, manager='sales_manager', **values):
        """建一张 days 天前建立、之后没动过的销售单。"""
        self.customer.email = 'buyer@customer.example.com'
        self.customer.save()
        sale = SalesOrder.objects.create(
            code=f'SO-T{SalesOrder.objects.count()}',
            name='检测线',
            customer=self.customer,
            manager=self.users[manager],
            **values,
        )
        when = timezone.now() - timedelta(days=days)
        SalesOrder.objects.filter(pk=sale.pk).update(created_at=when, updated_at=when)
        return sale

    def run_sales(self, role='sales_manager', *, enable=True):
        configure_mail()
        with FakeMail() as box:
            self.run_auto(role, 'sales', enable=enable)
        return box.sent

    def test_manual_check_cannot_mail_as_another_owner_or_consume_their_daily_run(self):
        from apps.business.services.agents import runner

        self.sale(manager='general_manager')
        self.assertEqual(self.run_sales(), [])
        self.assertEqual(AgentSuggestion.objects.get().owner, self.users['general_manager'])
        with FakeMail() as box, self.captureOnCommitCallbacks(execute=True):
            self.assertIsNotNone(runner.run('sales'))
        self.assertEqual(len(box.sent), 1)
        self.assertIsNone(runner.run('sales'))

    def test_customer_is_asked_for_missing_requirements_and_listed_questions(self):
        self.sale()
        self.sale(requirements='节拍 12 秒\n\n【要问客户的问题】\n- 产能按几班计算？\n- 请问付款要求有什么要求？')
        letters = self.run_sales()
        self.assertEqual([letter.to for letter in letters], [['buyer@customer.example.com']] * 2)
        self.assertIn('技术要求', letters[0].body)
        self.assertIn('1. 产能按几班计算？', letters[1].body)
        self.assertNotIn('付款要求', letters[1].body)
        self.assertIn(f'联系人：{self.users["sales_manager"].username}', letters[1].body)
        self.assertEqual(self.run_sales(enable=False), [])

    def test_questions_are_mailed_once_then_left_to_the_owner(self):
        self.sale(requirements='【要问客户的问题】\n- 产能按几班计算？')
        self.assertEqual(len(self.run_sales()), 1)
        AgentSuggestion.objects.filter(status='auto').update(handled_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.run_sales(enable=False), [])
        self.assertIn('请你跟进', self.suggestion('ask_customer').result['blocked'])

    def test_answered_questions_can_be_removed_without_asking_the_rest_again(self):
        sale = self.sale(requirements='【要问客户的问题】\n- 产能按几班计算？\n- 电压是多少？')
        self.assertEqual(len(self.run_sales()), 1)
        type(sale).objects.filter(pk=sale.pk).update(requirements='【要问客户的问题】\n- 电压是多少？')
        self.assertEqual(self.run_sales(enable=False), [])
        type(sale).objects.filter(pk=sale.pk).update(requirements='【要问客户的问题】\n- 电压是多少？\n- 气源压力？')
        letters = self.run_sales(enable=False)
        self.assertEqual(len(letters), 1)
        self.assertIn('1. 气源压力？', letters[0].body)
        self.assertNotIn('电压', letters[0].body)
        AgentSuggestion.objects.filter(status='auto').update(handled_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.run_sales(enable=False), [])
        self.assertIn('请你跟进', self.suggestion('ask_customer').result['blocked'])

    def test_background_runs_once_on_working_days_after_the_hour(self):
        from datetime import datetime

        from apps.business.services.agents import runner

        self.enable('purchasing', 'purchaser')
        tuesday = timezone.make_aware(datetime(2026, 12, 22, 9, 0))

        def at(moment):
            before = AgentRun.objects.count()
            with patch('django.utils.timezone.now', return_value=moment):
                runner.daily()
            return AgentRun.objects.count() - before

        settings = self.setting_rows()
        settings.update(updated_at=tuesday - timedelta(hours=1))
        self.assertEqual(at(tuesday), 0)
        settings.update(updated_at=tuesday - timedelta(days=3))
        self.assertEqual(at(tuesday - timedelta(hours=1)), 0)
        self.assertEqual(at(tuesday + timedelta(days=4)), 0)
        self.assertEqual(at(tuesday), 1)
        self.assertEqual(at(tuesday + timedelta(minutes=5)), 0)

    @staticmethod
    def setting_rows():
        from apps.business.models import AgentSetting

        return AgentSetting.objects.all()

    def test_quote_is_followed_up_without_amounts_but_old_ones_are_left_alone(self):
        self.sale(days=9, status='quoted', quote_amount='386000', requirements='x')
        self.sale(days=100, status='quoted', quote_amount='386000', requirements='x')
        self.sale(days=100)
        letters = self.run_sales()
        self.assertEqual(len(letters), 1)
        self.assertIn('方案和报价', letters[0].body)
        self.assertNotIn('386', letters[0].body)
        self.assertEqual(AgentSuggestion.objects.filter(kind='stale_sale', status='open').count(), 2)
        self.assertEqual(set(SalesOrder.objects.values_list('status', flat=True)), {'quoted', 'draft'})

    def test_pricing_is_left_to_a_person(self):
        self.sale(days=4, requirements='节拍 12 秒')
        self.assertEqual(self.run_sales(), [])
        self.assertEqual(self.suggestion('pending_quote').status, 'open')

    def test_shipping_and_warranty_notices(self):
        project = self.active_project()
        self.customer.email = 'buyer@customer.example.com'
        self.customer.save()
        for code, shipped, warranty in (('D1', 0, None), ('D2', -9, None), ('D3', -400, 20)):
            Delivery.objects.create(
                code=code,
                project=project,
                quantity=1,
                shipped_date=self.today(shipped),
                accepted_date=self.today(-380) if warranty else None,
                warranty_until=self.today(warranty) if warranty else None,
                logistics_info='示例物流 123' if code == 'D1' else '',
            )
        subjects = sorted(letter.subject for letter in self.run_sales('general_manager'))
        self.assertEqual(subjects, ['“自动装配线”已发货', '“自动装配线”质保即将到期'])
        self.assertEqual(self.run_sales('general_manager', enable=False), [])

    def test_long_unaccepted_delivery_is_not_mailed(self):
        project = self.active_project()
        self.customer.email = 'buyer@customer.example.com'
        self.customer.save()
        for code, days in (('D1', -20), ('D2', -200)):
            Delivery.objects.create(code=code, project=project, quantity=1, shipped_date=self.today(days))
        configure_mail()
        with FakeMail() as box:
            self.run_auto('manager', 'project')
        self.assertEqual(len(box.sent), 1)
        self.assertEqual(self.suggestion('pending_acceptance').payload, {})

    def test_recurring_matters_are_not_given_up_for_good(self):
        """同一个人、同一批物料过几个月又出现时照常自动办；短期内反复出现才交给人。"""
        from apps.business.services.agents import runner

        agent = registry.AGENTS['project']
        owner = self.users['manager']
        self.enable('project', 'manager', auto=True)
        old = timezone.now() - timedelta(days=90)
        for _ in range(3):
            AgentSuggestion.objects.create(
                agent='project', owner=owner, kind='overdue_tasks', key='user:1', title='旧事', status='auto',
                settled=True, handled_at=old, result={'detail': '已提醒', 'solved': True},
            )  # fmt: skip
        self.assertEqual(runner.tried(agent, 'overdue_tasks', 'user:1', {}), 0)
        AgentSuggestion.objects.filter(key='user:1').update(result={'detail': '已提醒'})
        self.assertEqual(runner.tried(agent, 'overdue_tasks', 'user:1', {}), 3)
        AgentSuggestion.objects.filter(key='user:1').update(handled_at=timezone.now(), result={'solved': True})
        self.assertEqual(runner.tried(agent, 'overdue_tasks', 'user:1', {}), 3)
        self.assertEqual(runner.tried(agent, 'chase', 'user:1', {'times': 1}), 0)

    def test_matter_that_went_away_is_marked_solved(self):
        self.shortage()
        self.run_auto()
        self.run_auto(enable=False)
        self.assertTrue(self.rows('inquiry')[0].result['solved'])

    def test_each_action_is_its_own_transaction(self):
        """几笔入账合在一个事务里会打乱加锁顺序；一笔失败也不影响别的。"""
        from apps.business.services.agents import runner

        seen = []

        def action(actor, key, payload):
            seen.append(payload)
            return {'detail': '办了'}

        self.shortage()
        self.enable('purchasing', 'purchaser', auto=True)
        with patch.dict(registry.AGENTS['purchasing'].apply, {'inquiry': action}):
            with self.captureOnCommitCallbacks() as callbacks:
                runner.run('purchasing')
            self.assertEqual(seen, [])
            for callback in callbacks:
                callback()
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.rows('inquiry')[0].status, 'auto')
