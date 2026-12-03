from decimal import Decimal

from django.test import TestCase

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
