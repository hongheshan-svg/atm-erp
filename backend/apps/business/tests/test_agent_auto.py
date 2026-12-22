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
    Entry,
    Inquiry,
    Item,
    Partner,
    Payment,
    PurchaseLine,
    PurchaseOrder,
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
            'finance': set(registry.AGENTS['finance'].kinds) - {'bank_history'},
            'purchasing': {'shortage_manual', 'low_stock', 'returned_purchase', 'stale_draft'},
            'project': {'over_budget', 'stale_forecast'},
            'hr': {'attendance_missing', 'attendance_pending', 'payroll_stuck', 'leave_balance'},
        }
        for name, agent in registry.AGENTS.items():
            self.assertEqual(set(agent.kinds) - set(agent.apply) - set(agent.send), reminders[name])

    def test_shortage_becomes_a_draft_once_and_is_never_submitted(self):
        self.shortage()
        self.agreement()
        self.run_auto()
        order = PurchaseOrder.objects.get()
        self.assertEqual((order.status, order.created_by), ('draft', self.users['purchaser']))
        view = self.mine()
        self.assertEqual(view['items'], [])
        self.assertIn(order.code, view['recent'][0]['detail'])
        self.assertTrue(AuditLog.objects.filter(operation='agent.auto').exists())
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

    def test_low_stock_with_an_agreement_becomes_a_stock_draft(self):
        Item.objects.filter(pk=self.item.pk).update(safety_stock='8', lead_days=4)
        self.agreement()
        self.run_auto()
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
        self.shortage()
        self.agreement()
        Item.objects.filter(pk=self.item.pk).update(safety_stock='8')
        with patch('apps.business.services.agents.purchasing.batch_create', side_effect=RuntimeError('内部细节')):
            self.enable(auto=True)
            agent = registry.AGENTS['purchasing']
            self.assertIn('order_shortage', agent.apply)
            with self.captureOnCommitCallbacks(execute=True):
                self.check()
        row = self.suggestion('order_shortage')
        self.assertEqual(row.result, {'blocked': '没有办成，请到原页面处理。'})
        self.assertEqual(self.rows('restock')[0].status, 'auto')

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
