from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import BankRecord, Delivery, Entry, Payment, Task, TimeEntry

from .test_commercial_chain import TODAY, BusinessFixtures


class ListFilterTests(BusinessFixtures, TestCase):
    """列表搜索与筛选：收付款流水、交付批次、工时、库存流水、银行流水状态。"""

    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def ids(self, role, path, **params):
        data = self.get(role, path, params)
        return {row['id'] for row in data.get('results', data)}

    def test_payments_filter_by_direction_date_and_search(self):
        receivable = Entry.objects.filter(project=self.project, kind='receivable').first()
        income = Payment.objects.create(
            entry=receivable, date='2026-09-01', amount=Decimal('100'), method='bank', reference='HK-IN-1'
        )
        expense_id = self.post(
            'finance',
            'entries/expense/',
            {
                'project': self.project.pk,
                'title': '现场打车',
                'amount': '86',
                'due_date': TODAY,
                'paid': True,
                'method': 'cash',
            },
            status=201,
        )['id']
        outgo = Payment.objects.get(entry_id=expense_id)
        # 费用退款（负数）是现金流入，归「收款」。
        refund = Payment.objects.create(
            entry_id=expense_id, date='2026-09-02', amount=Decimal('-20'), method='cash', reason='退回多付'
        )
        self.assertEqual(self.ids('finance', 'payments/', direction='in'), {income.pk, refund.pk})
        self.assertEqual(self.ids('finance', 'payments/', direction='out'), {outgo.pk})
        self.assertEqual(self.ids('finance', 'payments/', date_to='2026-09-05'), {income.pk, refund.pk})
        self.assertEqual(self.ids('finance', 'payments/', date_from='2026-09-05'), {outgo.pk})
        self.assertEqual(self.ids('finance', 'payments/', search='打车'), {outgo.pk, refund.pk})
        self.assertEqual(self.ids('finance', 'payments/', search='HK-IN'), {income.pk})
        self.get('finance', 'payments/', {'direction': 'sideways'}, status=400)

    def test_deliveries_filter_by_acceptance_and_search(self):
        waiting = Delivery.objects.create(code='DEL-A', project=self.project, quantity=1, shipped_date=TODAY)
        accepted = Delivery.objects.create(
            code='DEL-B',
            project=self.project,
            quantity=1,
            shipped_date=TODAY,
            accepted_date=TODAY,
            logistics_info='顺丰 SF123',
        )
        self.assertEqual(self.ids('manager', 'deliveries/', accepted='false'), {waiting.pk})
        self.assertEqual(self.ids('manager', 'deliveries/', accepted='true'), {accepted.pk})
        self.assertEqual(self.ids('manager', 'deliveries/', search='SF123'), {accepted.pk})

    def test_time_filter_by_person_date_and_search(self):
        task = Task.objects.create(project=self.project, kind='design', title='机架设计', assignee=self.users['member'])
        mine = TimeEntry.objects.create(
            task=task, user=self.users['member'], date='2026-09-01', hours=Decimal('8'), reason='画图'
        )
        other = TimeEntry.objects.create(
            task=task, user=self.users['manager'], date='2026-09-08', hours=Decimal('4'), reason='调试'
        )
        self.assertEqual(self.ids('manager', 'time/', user=self.users['member'].pk), {mine.pk})
        self.assertEqual(self.ids('manager', 'time/', date_from='2026-09-05'), {other.pk})
        self.assertEqual(self.ids('manager', 'time/', search='调试'), {other.pk})

    def test_moves_are_searchable(self):
        self.get('warehouse', 'moves/', {'search': '伺服'})

    def test_bank_records_filter_by_state(self):
        def record(reference):
            return self.post(
                'finance',
                'bank-records/',
                {'amount': '10', 'date': TODAY, 'account': '1234567', 'reference': reference, 'counterparty': '甲'},
                status=201,
            )['id']

        open_id, review_id, void_id = record('S-1'), record('S-2'), record('S-3')
        BankRecord.objects.filter(pk=review_id).update(needs_review=True)
        BankRecord.objects.filter(pk=void_id).update(void_reason='误录')
        self.assertEqual(self.ids('finance', 'bank-records/', state='open'), {open_id})
        self.assertEqual(self.ids('finance', 'bank-records/', state='review'), {review_id})
        self.assertEqual(self.ids('finance', 'bank-records/', state='void'), {void_id})
        self.assertEqual(self.ids('finance', 'bank-records/', state='done'), set())
        self.get('finance', 'bank-records/', {'state': 'bogus'}, status=400)


class CancelledTaskRemovalTests(BusinessFixtures, TestCase):
    """项目经理或任务创建人清理本项目已取消的任务；列表「全部」默认不显示已取消。"""

    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def task(self, title, role='manager'):
        task_id = self.post(
            role,
            'tasks/',
            {'project': self.project.pk, 'kind': 'design', 'title': title, 'assignee': self.users['member'].pk},
            status=201,
        )['id']
        return Task.objects.get(pk=task_id)

    def test_project_manager_removes_cancelled_tasks_and_list_hides_them(self):
        wrong, logged, keep = self.task('填错的任务'), self.task('已登记工时'), self.task('正常任务')
        TimeEntry.objects.create(task=logged, user=self.users['member'], date=TODAY, hours=Decimal('16'), reason='画图')
        for task in (wrong, logged):
            self.post('manager', f'tasks/{task.pk}/cancel/', {'reason': '填错'})
        listed = {row['id']: row for row in self.get('manager', 'tasks/', {'project': self.project.pk})['results']}
        self.assertTrue(listed[wrong.pk]['can_remove'])
        self.assertFalse(listed[keep.pk]['can_remove'])
        visible = self.ids('tasks/', project=self.project.pk, hide_cancelled='true')
        self.assertNotIn(wrong.pk, visible)
        self.assertIn(keep.pk, visible)
        self.assertEqual(self.ids('tasks/', project=self.project.pk, status='cancelled'), {wrong.pk, logged.pk})
        # 未取消的任务不能这样删；整批不删。
        self.post(
            'manager',
            'tasks/remove-cancelled/',
            {'resource': 'tasks', 'ids': [wrong.pk, keep.pk], 'reason': '清理'},
            status=409,
        )
        # 不是本项目经理、也不是创建人的管理角色不能删。
        other = User.objects.create_user(username='manager2', role='manager')
        client = APIClient()
        client.force_authenticate(other)
        response = client.post(
            '/api/business/tasks/remove-cancelled/',
            {'resource': 'tasks', 'ids': [wrong.pk], 'reason': '清理'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='other-manager',
        )
        self.assertIn(response.status_code, {403, 404}, response.data)
        self.post(
            'member', 'tasks/remove-cancelled/', {'resource': 'tasks', 'ids': [wrong.pk], 'reason': '清理'}, status=403
        )
        self.post(
            'manager', 'tasks/remove-cancelled/', {'resource': 'partners', 'ids': [1], 'reason': '清理'}, status=400
        )
        result = self.post(
            'manager',
            'tasks/remove-cancelled/',
            {'resource': 'tasks', 'ids': [wrong.pk, logged.pk], 'reason': '任务填错，已取消'},
        )
        self.assertEqual(result['count'], 2)
        self.assertEqual(self.ids('tasks/', project=self.project.pk, status='cancelled'), set())
        # 已登记工时的任务移入已删除记录，工时保留。
        self.assertTrue(TimeEntry.objects.filter(task_id=logged.pk, hours=Decimal('16')).exists())

    def ids(self, path, **params):
        data = self.get('manager', path, params)
        return {row['id'] for row in data.get('results', data)}
