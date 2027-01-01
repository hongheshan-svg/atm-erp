import uuid
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    BankRecord,
    Delivery,
    Entry,
    ExpenseClaim,
    HRRequest,
    Partner,
    Payment,
    Reconciliation,
    Task,
    TimeEntry,
)
from apps.business.services import banking, finance
from apps.business.services.bank_suggest import normalize

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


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


class ExpenseProjectSuggestionTests(BusinessFixtures, TestCase):
    """报销单按费用日期自动带出项目：出差申请 > 当天工时 > 在办任务；多个候选不替员工选。"""

    def setUp(self):
        self.setup_business()
        self.first = self.active_project()
        self.second = self.active_project()

    def suggest(self, when='2026-09-03'):
        return self.get('member', 'expense-claims/suggest-project/', {'date': when})

    def claim(self, project=None, when='2026-09-03'):
        data = {'category': 'travel', 'expense_date': when, 'amount': '100', 'title': '高铁', 'submit': False}
        if project:
            data['project'] = project.pk
        return ExpenseClaim.objects.get(pk=self.post('member', 'expense-claims/', data, status=201)['id'])

    def test_trip_then_time_then_tasks_and_basis_recorded_by_server(self):
        member = self.users['member']
        self.assertEqual(self.suggest(), {'project': None, 'label': '', 'basis': '', 'candidates': []})
        # 两个项目都有在办任务：只列候选，不替员工选。
        for project in (self.first, self.second):
            Task.objects.create(
                project=project, kind='design', title='设计', assignee=member, started_date='2026-09-01'
            )
        found = self.suggest()
        self.assertIsNone(found['project'])
        self.assertEqual({row['id'] for row in found['candidates']}, {self.first.pk, self.second.pk})
        # 当天工时只在第二个项目：按工时带出。
        task = self.second.tasks.get(title='设计')
        TimeEntry.objects.create(task=task, user=member, date='2026-09-03', hours=Decimal('8'), reason='现场')
        found = self.suggest()
        self.assertEqual((found['project'], found['basis']), (self.second.pk, '按 2026-09-03 当天登记的工时自动带出'))
        # 已批准的出差申请优先。
        trip = HRRequest.objects.create(
            code='HR-T1',
            category='business_trip',
            status='approved',
            applicant=member,
            project=self.first,
            start_date='2026-09-02',
            end_date='2026-09-05',
            duration_days=Decimal('4'),
            destination='苏州',
            reason='现场调试',
        )
        found = self.suggest()
        self.assertEqual((found['project'], found['basis']), (self.first.pk, f'按出差申请 {trip.code} 自动带出'))
        # 出差结束后、当天没有工时：两个项目都有在办任务，只给候选。
        self.assertIsNone(self.suggest('2026-09-06')['project'])
        # 服务端记录来源：与带出一致记依据，改选记「本人选择」，不选为空。
        self.assertEqual(self.claim(self.first).project_basis, f'按出差申请 {trip.code} 自动带出')
        self.assertEqual(self.claim(self.second).project_basis, '本人选择')
        self.assertEqual(self.claim().project_basis, '')
        self.get('member', 'expense-claims/suggest-project/', {'date': 'bad'}, status=400)


class BankSuggestionTests(BusinessFixtures, TestCase):
    """银行流水自动对到项目：户名对往来单位、金额对款项；只标项目不动钱，入账要财务确认。"""

    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def bank(self, amount, counterparty, **extra):
        return self.post(
            'finance',
            'bank-records/',
            {
                'amount': amount,
                'date': TODAY,
                'account': '9988776655',
                'reference': str(uuid.uuid4()),
                'counterparty': counterparty,
                **extra,
            },
            status=201,
        )['id']

    def row(self, bank_id):
        row = self.get('finance', f'bank-records/{bank_id}/')
        row['suggestion'] = self.get('finance', 'bank-records/suggestions/', {'ids': str(bank_id)}).get(str(bank_id))
        return row

    def test_income_by_customer_name_and_amount_then_confirm(self):
        self.assertEqual(normalize('客户（集团）有限公司'), normalize('客户集团'))
        entry = self.project.entries.get(kind='receivable')
        exact = self.bank('10000', '客户有限公司')
        row = self.row(exact)
        self.assertEqual(row['project'], self.project.pk)
        self.assertEqual((row['suggestion']['action'], row['suggestion']['target']), ('allocate', entry.pk))
        partial = self.bank('3000', '客户')
        row = self.row(partial)
        self.assertEqual(row['project'], self.project.pk)
        self.assertEqual((row['suggestion']['action'], row['suggestion']['exact']), ('', False))
        unknown = self.bank('10000', '陌生单位')
        self.assertIsNone(self.row(unknown)['project'])
        self.assertIsNone(self.row(unknown)['suggestion'])
        listed = {row['id'] for row in self.get('finance', 'bank-records/', {'state': 'suggested'})['results']}
        self.assertEqual(listed, {exact, partial})
        # 采购不能确认；财务确认后登记收款并匹配，只有给出入账建议的那条成功。
        self.post('purchaser', 'bank-records/confirm-suggestions/', {'ids': [exact]}, status=403)
        result = self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [exact, partial, unknown]})
        self.assertEqual(result['count'], 1)
        self.assertEqual({row['id'] for row in result['failed']}, {partial, unknown})
        self.assertEqual(finance.balance(entry), 0)
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=exact)), 0)
        self.assertIsNone(self.row(exact)['suggestion'])

    def test_order_number_in_memo_narrows_to_that_order(self):
        first, second = self.project, self.active_project()
        # 同一客户两个项目应收同额：只看金额无法确定，摘要写了单号才能对上。
        self.assertIsNone(self.row(self.bank('10000', '客户'))['suggestion'])
        bank_id = self.bank('10000', '客户', reason=f'{second.code} 验收款')
        found = self.row(bank_id)['suggestion']
        self.assertEqual((found['action'], found['target']), ('allocate', second.entries.get(kind='receivable').pk))
        self.assertIn(second.code, found['basis'])
        # 写有单号但金额对不上时，只标到该项目。
        row = self.row(self.bank('3000', '客户', reason=f'合同 {first.code}'))
        self.assertEqual((row['project'], row['suggestion']['action']), (first.pk, ''))
        # 导入文件名里的字样不算摘要。
        named = self.bank('3000', '客户', reason=f'银行导入：{first.code}.xlsx第2行；货款')
        self.assertIsNone(self.row(named)['suggestion'])

    def test_registered_payment_is_suggested_for_matching_not_claiming_again(self):
        entry = self.project.entries.get(kind='receivable')
        reference = 'HK-0001'
        payment = self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {
                'amount': '500',
                'date': TODAY,
                'reason': '先登记到账',
                'method': 'bank',
                'account': '9988776655',
                'reference': reference,
            },
        )['id']
        bank_id = self.bank('500', '客户', reference=reference)
        suggestion = self.row(bank_id)['suggestion']
        self.assertEqual((suggestion['action'], suggestion['target']), ('match', payment))
        self.assertEqual(self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [bank_id]})['count'], 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_payment_by_supplier_and_confirmed_statement(self):
        purchase = self.purchase(self.project)
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '5'}], 'reason': '收货核对'},
        )
        statement = self.reconciliation_data(purchase.entry)['reconciliation']
        bank_id = self.bank('-500', '供应商有限公司')
        suggestion = self.row(bank_id)['suggestion']
        self.assertEqual((suggestion['action'], suggestion['target']), ('batch', statement))
        self.assertEqual(self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [bank_id]})['count'], 1)
        self.assertEqual(finance.balance(purchase.entry), 0)

    def received_order(self, amount, day, project=None):
        with freeze_today(day):
            purchase = self.purchase(project or self.project, qty='1', price=amount)
            self.post(
                'warehouse',
                f'purchases/{purchase.pk}/receive/',
                {'lines': [{'line': purchase.lines.get().pk, 'quantity': '1'}], 'reason': '收货核对'},
            )
        return purchase

    def statement(self, amount, project=None):
        purchase = self.received_order(amount, TODAY, project)
        purchase.statement = self.reconciliation_data(purchase.entry)['reconciliation']
        return purchase

    def monthly_orders(self, month, *amounts):
        # 使用真实的采购复核和财务确认，单独填月份不能证明当月已复核。
        orders = [self.received_order(amount, month + '-01') for amount in amounts]
        path = 'reconciliations/supplier-monthly/'
        params = {'supplier': self.supplier.pk, 'month': month}
        self.check_month(month)
        report = self.get('finance', path, params)
        self.post(
            'finance',
            path,
            {
                **params,
                'expected_snapshot': report['snapshot_hash'],
                'counterparty_balance': report['totals']['closing'],
            },
        )
        for order in orders:
            order.statement = Reconciliation.objects.get(entry=order.entry, settlement_month=month).pk
        return orders

    def suggestion(self, amount, counterparty='供应商有限公司', **extra):
        bank_id = self.bank(amount, counterparty, **extra)
        return bank_id, self.row(bank_id)['suggestion']

    def planned(self, suggestion):
        return {item['reconciliation'] for item in suggestion['items']}

    def test_one_transfer_settles_every_outstanding_statement(self):
        orders = [self.statement(amount) for amount in ('120.50', '200', '330')]
        bank_id, found = self.suggestion('-650.50')
        self.assertEqual((found['action'], found['sure'], found['project']), ('batch', True, self.project.pk))
        self.assertEqual(self.planned(found), {order.statement for order in orders})
        self.assertIn('全部未付对账单合计', found['basis'])
        self.assertEqual(self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [bank_id]})['count'], 1)
        for order in orders:
            self.assertEqual(finance.balance(order.entry), 0)
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=bank_id)), 0)
        self.assertEqual(Payment.objects.count(), 3)

    def test_one_transfer_pays_the_orders_of_a_confirmed_month(self):
        today = str(timezone.localdate())
        path, orders = 'reconciliations/supplier-monthly/', []
        for amount in ('120', '230', '310'):
            purchase = self.purchase(self.project, qty='1', price=amount)
            lines = [{'line': purchase.lines.get().pk, 'quantity': '1'}]
            self.post('warehouse', f'purchases/{purchase.pk}/receive/', {'lines': lines})
            orders.append(purchase)
        self.check_month(today[:7])
        report = self.get('finance', path, {'supplier': self.supplier.pk, 'month': today[:7]})
        data = {
            'supplier': self.supplier.pk,
            'month': today[:7],
            'expected_snapshot': report['snapshot_hash'],
            'counterparty_balance': report['totals']['closing'],
        }
        self.assertEqual(len(self.post('finance', path, data)['reconciliations']), 3)
        bank_id, found = self.suggestion('-660', date=today)
        self.assertEqual((len(found['items']), found['sure']), (3, True))
        self.assertIn(f'{today[:7]} 月结合计', found['basis'])
        self.assertEqual(self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [bank_id]})['count'], 1)
        self.assertEqual([finance.balance(order.entry) for order in orders], [0, 0, 0])

    def test_one_month_total_is_found_among_other_months(self):
        august = self.monthly_orders('2026-08', '100', '250')
        self.monthly_orders('2026-09', '900')
        _, found = self.suggestion('-350')
        self.assertEqual((self.planned(found), found['sure']), ({order.statement for order in august}, True))
        self.assertIn('2026-08 月结合计', found['basis'])

    def test_only_one_possible_combination_is_accepted(self):
        first, second, third, fourth = [self.statement(amount) for amount in ('100', '200', '300', '450')]
        # 100+200=300 与单张 300 同额：单张优先，任意组合不算另一种对法。
        _, found = self.suggestion('-300')
        self.assertEqual((self.planned(found), found['sure']), ({third.statement}, True))
        # 550 只有 100+450 一种；750 有 300+450 和 100+200+450 两种，交给人。
        _, found = self.suggestion('-550')
        self.assertEqual((self.planned(found), found['sure']), ({first.statement, fourth.statement}, True))
        _, found = self.suggestion('-750')
        self.assertEqual((found['action'], found['sure']), ('', False))
        # 摘要写了单号时只在点名的单据里找。
        _, found = self.suggestion('-750', reason=f'货款 {third.code} {fourth.code}')
        self.assertEqual((self.planned(found), found['sure']), ({third.statement, fourth.statement}, True))
        self.assertIn(second.code, self.suggestion('-200', reason=f'货款 {second.code}')[1]['label'])

    def test_single_statement_equal_to_a_month_total_needs_a_person(self):
        [single] = self.monthly_orders('2026-07', '350')
        self.monthly_orders('2026-08', '100', '250')
        bank_id, found = self.suggestion('-350')
        self.assertEqual((self.planned(found), found['sure']), ({single.statement}, False))
        self.assertIn('2026-08 月结合计', found['doubt'])
        # 不算确定，但财务看过依据后仍可以确认。
        self.assertEqual(self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [bank_id]})['count'], 1)
        self.assertEqual(finance.balance(single.entry), 0)

    def test_transfer_across_projects_is_not_tagged_to_one_project(self):
        orders = [self.statement('100'), self.statement('250', project=self.active_project())]
        bank_id = self.bank('-350', '供应商')
        row = self.row(bank_id)
        self.assertEqual((row['project'], row['suggestion']['project']), (None, None))
        self.assertEqual(self.planned(row['suggestion']), {order.statement for order in orders})
        self.assertEqual(self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [bank_id]})['count'], 1)
        for order in orders:
            self.assertEqual(finance.balance(order.entry), 0)

    def test_payment_to_an_account_not_on_file_is_not_certain(self):
        self.statement('500')
        bank_id, found = self.suggestion('-500')
        self.assertTrue(found['sure'])
        record = BankRecord.objects.get(pk=bank_id)
        for paid, filed, sure in (
            ('6222 0011 2233', '622200112233', True),
            ('622200119999', '622200112233', False),
            ('6222****2233', '622200112233', True),
            ('622200119999', '', True),
        ):
            with self.subTest(paid=paid, filed=filed):
                BankRecord.objects.filter(pk=bank_id).update(source={**record.source, 'counterparty_account': paid})
                Partner.objects.filter(pk=self.supplier.pk).update(bank_account=filed)
                found = self.row(bank_id)['suggestion']
                self.assertEqual((found['action'], found['sure']), ('batch', sure))
                self.assertEqual('尾号 9999' in found['basis'], not sure)

    def test_wrong_auto_project_can_be_changed_or_cleared(self):
        other = self.active_project()
        bank_id = self.bank('3000', '客户')
        # 同一客户两个项目：不自动标项目。
        self.assertIsNone(self.row(bank_id)['project'])
        self.post('finance', f'bank-records/{bank_id}/set-project/', {'project': self.project.pk, 'reason': '核对合同'})
        self.assertEqual(self.row(bank_id)['project'], self.project.pk)
        self.post('finance', f'bank-records/{bank_id}/set-project/', {'project': self.project.pk}, status=400)
        self.post('purchaser', f'bank-records/{bank_id}/set-project/', {'project': other.pk}, status=403)
        self.post('finance', f'bank-records/{bank_id}/set-project/', {'project': other.pk})
        self.assertEqual(self.row(bank_id)['project'], other.pk)
        self.post('finance', f'bank-records/{bank_id}/set-project/', {'project': None, 'reason': '标错了'})
        self.assertIsNone(self.row(bank_id)['project'])
        # 已认领后不能再改，须先撤销匹配。
        entry = other.entries.get(kind='receivable')
        self.post(
            'finance', f'bank-records/{bank_id}/allocate/', {'entry': entry.pk, 'amount': '3000', 'reason': '认领'}
        )
        self.post('finance', f'bank-records/{bank_id}/set-project/', {'project': self.project.pk}, status=409)
