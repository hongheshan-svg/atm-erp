"""总经理审批：超过设定金额的采购和付款。数据均为虚构。"""

from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.business.models import (
    BankMatch,
    BossApproval,
    CompanyExpense,
    Entry,
    ExpenseClaim,
    Partner,
    PartnerBankChange,
    Payment,
    PurchaseOrder,
    SalesOrder,
    Stock,
)
from apps.business.services import boss_approval, finance
from apps.core.models import Company

from .test_chat import ChatFixtures
from .test_commercial_chain import SUPPLIER_DETAILS, TODAY, BusinessFixtures, freeze_today
from .test_monthly_payment import PAY, ConfirmedMonth

LIST = 'boss-approvals/'


class BossFixtures(BusinessFixtures):
    def setUp(self):
        self.enterContext(freeze_today())
        self.setup_business()

    def turn_on(self, **values):
        """启用两条金额线；默认采购、付款都是超过 2000 元。"""
        values = {'boss_purchase_amount': '2000', 'boss_payment_amount': '2000', **values}
        return self.post('admin', 'procurement-rules/', values)

    def pending(self, role='general_manager'):
        return self.get(role, LIST)['results']

    def approve(self, approval=None, role='general_manager', status=200, **data):
        approval = approval or self.pending()[0]
        return self.post(role, f'{LIST}{approval["id"]}/approve/', data, status=status)

    def reject(self, reason='价格要再谈', role='general_manager'):
        return self.post(role, f'{LIST}{self.pending()[0]["id"]}/reject/', {'reason': reason})

    def payable(self, purchase, received='5'):
        line = purchase.lines.get()
        self.post(
            'warehouse', f'purchases/{purchase.pk}/receive/', {'lines': [{'line': line.pk, 'quantity': received}]}
        )
        return Entry.objects.get(purchase=purchase, kind='payable')

    def pay(self, entry, amount, status=200, role='finance', **data):
        return self.post(
            role, f'entries/{entry.pk}/pay/', {'amount': amount, 'date': TODAY, 'method': 'cash', **data}, status=status
        )


class SettingTests(BossFixtures, TestCase):
    def test_amounts_are_optional_and_start_date_is_kept_by_the_system(self):
        rules = self.get('admin', 'procurement-rules/')
        self.assertEqual((rules['boss_purchase_amount'], rules['boss_payment_amount']), (None, None))
        saved = self.turn_on()
        self.assertEqual(saved['boss_payment_amount'], '2000.00')
        # 只改别的规则时，没有送来的金额保持原值。
        self.post('admin', 'procurement-rules/', {'invoice_tolerance': '2'})
        self.assertEqual(self.get('admin', 'procurement-rules/')['boss_purchase_amount'], '2000.00')
        self.assertEqual(Company.objects.get().procurement_rules['boss_payment_since'], str(timezone.localdate()))
        for bad in ({'boss_payment_amount': '0'}, {'boss_payment_since': '2020-01-01'}):
            self.post('admin', 'procurement-rules/', bad, status=400)
        self.turn_on(boss_payment_amount='')
        self.assertIsNone(Company.objects.get().procurement_rules['boss_payment_since'])


class PurchaseTests(BossFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.turn_on()
        self.project = self.active_project()

    def test_a_large_order_does_not_drag_small_ones_along(self):
        large, small = self.order('700'), self.order('90')
        self.post('manager', f'purchases/{small.pk}/approve/')
        self.post('manager', f'purchases/{large.pk}/approve/')
        self.assertEqual((self.status(small), self.status(large)), ('approved', 'submitted'))

    def test_small_orders_to_one_supplier_are_added_up(self):
        first = self.purchase(self.project, price='300')
        second = self.order('200')
        check = self.get('manager', f'purchases/{second.pk}/budget-check/')
        self.assertIn('合计 2,500.00 元', check['boss_reason'])
        self.post('manager', f'purchases/{second.pk}/approve/')
        self.assertEqual((self.status(first), self.status(second)), ('approved', 'submitted'))
        self.post('general_manager', f'purchases/{second.pk}/approve/')
        # 只看单张时不合并；总经理批过的不再算进合计。
        self.turn_on(boss_purchase_days=0)
        third = self.order('200')
        self.post('manager', f'purchases/{third.pk}/approve/')
        self.assertEqual(self.status(third), 'approved')

    def order(self, price, qty='5'):
        return self.purchase(self.project, qty=qty, price=price, approve=False)

    def status(self, purchase):
        return PurchaseOrder.objects.get(pk=purchase.pk).status

    def test_manager_approval_goes_on_to_the_general_manager(self):
        self.turn_on(boss_purchase_days=0)
        exact, over = self.order('400'), self.order('400.01')
        for purchase in (exact, over):
            self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.assertEqual((self.status(exact), self.status(over)), ('approved', 'submitted'))
        check = self.get('general_manager', f'purchases/{over.pk}/budget-check/')
        self.assertEqual((check['boss_line'], check['is_boss']), ('2000.00', True))
        self.assertFalse(self.get('purchase_manager', f'purchases/{over.pk}/')['can_approve'])
        self.post('purchase_manager', f'purchases/{over.pk}/approve/', status=403)

        def waiting(role):
            return [row['id'] for row in self.get(role, 'workbench/', {'bucket': 'approvals'})['approvals']['results']]

        self.assertEqual((waiting('general_manager'), waiting('purchase_manager')), ([over.pk], []))
        self.post('general_manager', f'purchases/{over.pk}/approve/')
        self.assertEqual(self.status(over), 'approved')

    def test_general_manager_approves_in_one_step_and_admin_cannot_approve(self):
        self.turn_on(boss_purchase_days=0)
        first, second = self.order('500'), self.order('500')
        self.post('general_manager', f'purchases/{first.pk}/approve/')
        self.assertEqual(self.status(first), 'approved')
        self.post('admin', f'purchases/{second.pk}/approve/', status=403)
        self.post('admin', f'purchases/{second.pk}/approve/', {'reason': '总经理出差，已电话同意'}, status=403)
        self.get('admin', LIST, status=403)
        self.assertEqual(self.status(second), 'submitted')
        self.post('general_manager', f'purchases/{second.pk}/approve/')
        self.assertEqual(self.status(second), 'approved')

    def test_price_increase_over_the_line_needs_the_general_manager(self):
        purchase = self.purchase(self.project, price='390')
        line = purchase.lines.get()
        data = {
            'reason': '供应商涨价',
            'lines': [{'id': line.pk, 'unit_price': '410'}],
        }

        def amend(role, status=200):
            purchase.refresh_from_db()
            version = self.get(role, f'purchases/{purchase.pk}/')['updated_at']
            return self.post(
                role, f'purchases/{purchase.pk}/amend/', {**data, 'expected_updated_at': version}, status=status
            )

        amend('manager', status=403)
        amend('general_manager')
        entry = self.payable(purchase)
        self.pay(entry, '2050', **self.reconciliation_data(entry))


class PaymentTests(BossFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.project = self.active_project()

    def bought(self, price='600', by='manager'):
        purchase = self.purchase(self.project, price=price, approve=False)
        self.post(by, f'purchases/{purchase.pk}/approve/')
        return self.payable(purchase)

    def test_confirmed_statement_waits_for_the_general_manager(self):
        self.turn_on(boss_purchase_amount='')
        entry = self.bought()
        statement = self.reconciliation_data(entry)
        row = self.pending()[0]
        self.assertEqual((row['amount'], row['payee'], row['can_decide']), ('3000.00', '供应商', True))
        # 拆成几次小额付也不行：按整笔款项判断。
        self.assertIn('等总经理审批', str(self.pay(entry, '1000', status=409, **statement)))
        self.assertFalse(self.pending('finance')[0]['can_decide'])
        self.approve(role='finance', status=403)
        self.approve(role='manager', status=403)
        self.approve(role='admin', status=403)
        self.approve()
        self.approve(row, status=409)
        self.pay(entry, '1000', **statement)
        self.pay(entry, '2000', **statement)
        done = self.get('finance', LIST, {'status': 'approved'})['results']
        self.assertEqual([item['paid'] for item in done], [True])

    def test_purchase_approved_by_the_general_manager_is_not_asked_again(self):
        self.turn_on()
        entry = self.bought(by='general_manager')
        statement = self.reconciliation_data(entry)
        self.assertEqual(self.pending(), [])
        self.pay(entry, '3000', **statement)

    def test_rejected_payment_is_blocked_until_resubmitted(self):
        self.turn_on(boss_purchase_amount='')
        entry = self.bought()
        statement = self.reconciliation_data(entry)
        self.reject()
        self.assertIn('价格要再谈', str(self.pay(entry, '3000', status=409, **statement)))
        # 补提不会把没批准的又送上去；说明情况后可以重新提交。
        self.assertEqual(self.post('finance', LIST)['created'], 0)
        row = self.get('finance', LIST, {'status': 'rejected'})['results'][0]
        self.assertTrue(row['can_resubmit'])
        self.post('finance', f'{LIST}{row["id"]}/resubmit/', {}, status=400)
        self.post('finance', f'{LIST}{row["id"]}/resubmit/', {'reason': '已谈妥'})
        self.approve()
        self.pay(entry, '3000', **statement)

    def test_turning_it_on_asks_for_payments_already_confirmed(self):
        entry = self.bought()
        statement = self.reconciliation_data(entry)
        self.assertFalse(BossApproval.objects.exists())
        self.turn_on(boss_purchase_amount='')
        self.assertEqual([row['amount'] for row in self.pending()], ['3000.00'])
        self.assertEqual(self.post('finance', LIST)['created'], 0)
        self.approve()
        self.pay(entry, '3000', **statement)

    def test_small_payments_and_the_general_manager_need_nothing(self):
        self.turn_on(boss_purchase_amount='')
        small = self.bought('400')
        self.pay(small, '2000', **self.reconciliation_data(small))
        self.assertFalse(BossApproval.objects.exists())

    def test_voided_statement_takes_the_request_back(self):
        self.turn_on(boss_purchase_amount='')
        entry = self.bought()
        statement = self.reconciliation_data(entry)
        self.post('finance', f'reconciliations/{statement["reconciliation"]}/void/', {'reason': '金额有误'})
        self.assertEqual(self.pending(), [])
        self.assertEqual(BossApproval.objects.get().status, 'void')

    def test_refund_to_the_customer(self):
        self.turn_on()
        entry = Entry.objects.get(project=self.project, kind='receivable')
        self.pay(entry, '10000')
        self.assertFalse(BossApproval.objects.exists())
        Entry.objects.filter(pk=entry.pk).update(amount=Decimal('7000'))
        data = self.reconciliation_data(entry)
        self.assertEqual([(row['kind'], row['amount']) for row in self.pending()], [('refund', '3000.00')])
        refund = {'amount': '3000', 'date': TODAY, 'method': 'cash', 'reason': '减价', **data}
        self.post('finance', f'entries/{entry.pk}/refund/', refund, status=409)
        self.approve()
        self.post('finance', f'entries/{entry.pk}/refund/', refund)

    def test_project_expense(self):
        self.turn_on()
        body = {'project': self.project.pk, 'title': '吊装费', 'amount': '2500', 'due_date': TODAY}
        self.post('finance', 'entries/expense/', {**body, 'paid': True, 'method': 'cash'}, status=409)
        self.post('finance', 'entries/expense/', body, status=201)
        entry = Entry.objects.get(kind='expense')
        self.pay(entry, '2500', status=409)
        self.post('finance', f'entries/{entry.pk}/cancel-expense/', {'reason': '重复'})
        self.assertEqual(BossApproval.objects.get().status, 'void')

    def test_bank_facts_are_recorded_and_sent_for_approval_afterwards(self):
        self.turn_on(boss_purchase_amount='')
        entry = self.bought()
        statement = self.reconciliation_data(entry)
        self.reject()
        # 流水入账走 bank_allocation，已经付出去的钱照常入账，与手工登记分开判断。
        body = {
            'amount': '3000',
            'date': str(timezone.localdate()),
            'method': 'bank',
            'account': '基本户',
            'reference': 'B-1',
            **statement,
        }
        finance.pay(self.users['finance'], 'boss-bank-1', entry.pk, body, bank_allocation=True)
        self.assertEqual(Payment.objects.count(), 1)
        row = self.pending()[0]
        self.assertTrue(row['paid'])
        self.assertIn('待补批', row['title'])


class MonthlyTests(ConfirmedMonth, BossFixtures, TestCase):
    def test_one_request_for_the_whole_month_and_no_way_around_by_splitting(self):
        self.turn_on(boss_payment_amount='400')
        self.confirmed_month()
        row = self.pending()[0]
        self.assertEqual((len(self.pending()), row['amount'], len(row['lines'])), (1, '500.00', 2))
        self.assertIn('月结', row['title'])
        self.assertIn('等总经理审批', self.options()['approval_notice'])
        self.pay([self.line('cash', '500')], status=409)
        self.approve()
        self.assertEqual(self.options()['approval_notice'], '')
        self.assertEqual(self.pay([self.line('cash', '500')])['paid_total'], '500.00')
        self.get('manager', PAY, {'supplier': self.supplier.pk, 'month': self.month}, status=403)


class ClaimTests(BossFixtures, TestCase):
    def claim(self, amount='2600', role='member'):
        body = {'category': 'travel', 'title': '出差', 'amount': amount, 'expense_date': TODAY}
        pk = self.post(role, 'expense-claims/', body, status=201)['id']
        claim = ExpenseClaim.objects.get(pk=pk)
        if claim.status == 'draft':
            self.post(role, f'expense-claims/{pk}/submit/')
        self.post('hr_admin', f'expense-claims/{pk}/approve/')
        return pk

    def settle(self, pk, status=200):
        return self.post('finance', f'expense-claims/{pk}/pay/', {'pay_date': TODAY}, status=status)

    def test_claim_needs_the_general_manager_before_payment(self):
        self.turn_on()
        small, large = self.claim('2000'), self.claim()
        self.settle(small)
        self.settle(large, status=409)
        self.assertEqual([row['payee'] for row in self.pending()], ['member'])
        self.approve()
        self.settle(large)
        # 核付生成的公司费用不再另外要一次审批。
        self.assertEqual(self.pending(), [])

    def test_rejected_claim_goes_back_to_the_person(self):
        self.turn_on()
        pk = self.claim()
        self.reject('住宿超标')
        claim = ExpenseClaim.objects.get(pk=pk)
        self.assertEqual((claim.status, claim.approval_note), ('rejected', '总经理未批准：住宿超标'))

    def test_company_expense(self):
        self.turn_on()
        body = {
            'category': 'rent',
            'title': '房租',
            'amount': '8000',
            'date': str(timezone.localdate()),
            'payee': '房东',
        }
        self.post('finance', 'company-expenses/', body, status=201)
        self.assertEqual([row['kind'] for row in self.pending()], ['company'])
        self.reject('先核对合同')
        self.assertTrue(CompanyExpense.objects.get().cancelled)


class OtherPaymentTests(BossFixtures, TestCase):
    """借款、押金等按“其他往来”核销的银行支出。"""

    def setUp(self):
        super().setUp()
        self.turn_on()

    def bank(self, amount='-3000', person='王小明', reference='B-1'):
        body = {'amount': amount, 'date': str(timezone.localdate()), 'account': '基本户', 'reference': reference, 'counterparty': person, 'reason': '借款'}  # fmt: skip
        return self.post('finance', 'bank-records/', body, status=201)['id']

    def match(self, bank, amount='3000'):
        body = {'kind': 'staff_advance', 'amount': amount}
        return self.post('finance', f'bank-records/{bank}/match-non-operating/', body)

    def test_approved_first_then_matched_automatically(self):
        body = {'kind': 'other', 'title': '员工借款', 'payee': '王小明', 'amount': '3000', 'reason': '家里急用'}
        self.post('manager', LIST, body, status=403)
        self.post('finance', LIST, body)
        self.approve()
        self.match(self.bank())
        approval = BossApproval.objects.get()
        self.assertEqual(approval.bank_match, BankMatch.objects.get())
        self.assertEqual(self.pending(), [])

    def test_paid_first_is_sent_for_approval_afterwards(self):
        self.match(self.bank('-2000', reference='B-0'), '2000')
        self.assertFalse(BossApproval.objects.exists())
        self.match(self.bank())
        row = self.pending()[0]
        self.assertEqual((row['kind'], row['paid'], row['payee']), ('other', True, '王小明'))
        match = BankMatch.objects.latest('pk')
        self.post('finance', f'bank-records/{match.bank_id}/unmatch/', {'match': match.pk, 'reason': '分类错了'})
        self.assertEqual(self.pending(), [])


class SaleTests(BossFixtures, TestCase):
    def quoted(self, amount='10000', **estimate):
        body = {
            'name': '装配线',
            'customer': self.customer.pk,
            'manager': self.users['sales_manager'].pk,
            'equipment_quantity': 1,
            'warranty_months': 12,
        }
        pk = self.post('sales_manager', 'sales/', body, status=201)['id']
        self.quote(pk, amount, **estimate)
        return pk

    def quote(self, pk, amount, cost=None):
        parts = {'estimate_materials': cost, 'estimate_labor': '0', 'estimate_expenses': '0'} if cost else {}
        self.post('sales_manager', f'sales/{pk}/quote/', {'amount': amount, **parts})

    def sign(self, pk, amount='10000', role='sales_manager', status=200):
        body = {
            'date': TODAY,
            'manager': self.users['manager'].pk,
            'milestones': [{'title': '合同款', 'amount': amount, 'due_date': TODAY}],
        }
        return self.post(role, f'sales/{pk}/sign/', body, status=status)

    def test_low_margin_needs_approval_and_a_new_quote_starts_over(self):
        self.turn_on(boss_sale_margin='20')
        good, bad = self.quoted(cost='7000'), self.quoted(cost='9000')
        self.sign(good)
        self.assertIn('毛利 10.00%', str(self.sign(bad, status=409)))
        self.reject('报价太低')
        self.assertIn('报价太低', str(self.sign(bad, status=409)))
        self.quote(bad, '11000', cost='9000')
        self.approve()
        SalesOrder.objects.filter(pk=bad).update(estimate_materials='10500')
        self.sign(bad, '11000', status=409)  # 批准以后改了成本，要重新批
        self.quote(bad, '11000', cost='9000')
        self.sign(bad, '11000')

    def test_missing_estimate_and_large_contract(self):
        self.turn_on(boss_sale_margin='0')
        pk = self.quoted()
        self.assertIn('没有填成本测算', self.pending()[0]['detail'])
        self.sign(pk, role='general_manager')
        self.turn_on(boss_sale_margin='', boss_sale_amount='8000')
        pk = self.quoted(cost='1')
        self.assertIn('超过 8,000.00', [row for row in self.pending() if row['amount'] == '10000.00'][0]['detail'])
        self.post('sales_manager', f'sales/{pk}/cancel/', {'reason': '客户取消'})
        self.assertFalse(BossApproval.objects.filter(sale=pk, status='pending').exists())

    def test_turning_it_on_covers_open_quotes(self):
        self.quoted(cost='9900')
        self.turn_on(boss_sale_margin='5')
        self.assertEqual([row['kind'] for row in self.pending()], ['sale'])


class ShipmentTests(BossFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.project = self.active_project()
        Entry.objects.filter(project=self.project, kind='receivable').update(due_date='2020-01-01')
        self.turn_on(boss_overdue_ship=True)

    def release(self, role='manager'):
        return self.get(role, f'projects/{self.project.pk}/readiness/')['release']

    def test_manager_asks_and_one_release_covers_one_shipment(self):
        self.assertEqual((self.release(), self.release('general_manager')), ('needed', ''))
        body = {'kind': 'shipment', 'project': self.project.pk, 'reason': '客户承诺本周付'}
        self.post('member', LIST, body, status=403)
        self.post('manager', LIST, body)
        self.post('manager', LIST, body, status=409)
        self.assertEqual((self.release(), self.pending()[0]['amount']), ('pending', '10000.00'))
        with self.assertRaisesMessage(Exception, '批准后再登记发货'):
            boss_approval.require_release(self.users['manager'], self.project)
        self.approve()
        self.assertEqual(self.release(), 'approved')
        boss_approval.require_release(self.users['manager'], self.project)
        self.assertEqual(self.release(), 'needed')

    def test_nothing_overdue_or_switched_off(self):
        self.turn_on(boss_overdue_ship=False)
        self.assertEqual(self.release(), '')
        self.turn_on(boss_overdue_ship=True)
        Entry.objects.filter(project=self.project).update(due_date=timezone.localdate())
        self.assertEqual(self.release(), '')


class StockReviewTests(BossFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.turn_on(stock_review_amount='500')
        self.stock = Stock.objects.create(item=self.item, location='主仓', quantity=10, value=1000)

    def count(self, role, quantity, status=200):
        row = self.get('warehouse', f'stocks/{self.stock.pk}/')
        body = {
            'quantity': quantity,
            'expected_quantity': row['quantity'],
            'expected_updated_at': row['updated_at'],
            'reason': '盘点',
        }
        return self.post(role, f'stocks/{self.stock.pk}/count/', body, status=status)

    def test_large_single_adjustment_needs_a_manager(self):
        self.count('warehouse', '6')
        Stock.objects.filter(pk=self.stock.pk).update(quantity=10, value=1000)
        refused = self.count('warehouse', '4', status=403)
        # 仓库看不到成本，拒绝时也不告诉它金额。
        self.assertNotIn('600', str(refused))
        self.assertTrue(self.get('manager', f'stocks/{self.stock.pk}/')['manager_count'])
        self.count('manager', '4')

    def test_managers_cannot_count_while_the_review_is_off(self):
        self.turn_on(stock_review_amount='')
        self.assertFalse(self.get('manager', f'stocks/{self.stock.pk}/')['manager_count'])
        self.count('manager', '4', status=403)
        self.count('warehouse', '4')

    def test_batch_is_reviewed_by_someone_else(self):
        batch = self.post('warehouse', 'stocks/stocktakes/', {}, status=201)['id']
        line = self.get('warehouse', f'stocks/stocktakes/{batch}/')['lines'][0]['id']
        self.post(
            'warehouse', f'stocks/stocktakes/{batch}/submit/', {'lines': [{'line': line, 'counted_quantity': '2'}]}
        )
        self.post('warehouse', f'stocks/stocktakes/{batch}/approve/', status=403)
        self.post('manager', f'stocks/stocktakes/{batch}/approve/')
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 2)


class NewAccountTests(BossFixtures, TestCase):
    def create(self, code):
        body = {**SUPPLIER_DETAILS, 'code': code, 'name': f'新供应商{code}', 'kind': 'supplier', 'bank_name': '甲行', 'bank_account': '6222', 'phone': '138'}  # fmt: skip
        return Partner.objects.get(pk=self.post('purchaser', 'partners/', body, status=201)['id'])

    def test_first_account_waits_for_someone_else(self):
        self.assertEqual(self.create('N1').bank_account, '6222')
        self.turn_on(verify_new_accounts=True)
        partner = self.create('N2')
        self.assertEqual(partner.bank_account, '')
        row = self.get('finance', 'partner-bank-changes/')['results'][0]
        self.assertTrue(row['first_account'])
        self.post('finance', f'partner-bank-changes/{row["id"]}/confirm/', {'note': '按合同电话核实'})
        partner.refresh_from_db()
        self.assertEqual((partner.bank_account, PartnerBankChange.objects.get().status), ('6222', 'confirmed'))


class ProgressTests(BossFixtures, TestCase):
    """流程上的每个人都看得到走到哪一步、现在等谁；不相干的人看不到。"""

    def steps(self, role):
        rows = self.get(role, 'approval-progress/')['results']
        return [[(step['label'], step['state'], step['who']) for step in row['steps']] for row in rows]

    def test_purchase_shows_who_it_is_waiting_for(self):
        self.turn_on(boss_payment_amount='')
        purchase = self.purchase(self.active_project(), price='500', approve=False)
        steps = self.steps('purchaser')[0]
        self.assertEqual([state for _, state, _ in steps], ['done', 'now', 'todo', 'todo'])
        self.assertIn('manager', steps[1][2])
        self.assertEqual(self.steps('member'), [])
        self.assertEqual(self.steps('admin'), [])
        # 当前待审批人与后续总经理节点都能看到流程进度、用户名和角色；提交人不标记 waiting_on_me
        purchaser_row = self.get('purchaser', 'approval-progress/')['results'][0]
        mgr_row = self.get('manager', 'approval-progress/')['results'][0]
        boss_row = self.get('general_manager', 'approval-progress/')['results'][0]
        self.assertFalse(purchaser_row['waiting_on_me'])
        self.assertTrue(mgr_row['waiting_on_me'])
        self.assertTrue(boss_row['waiting_on_me'])
        self.assertEqual(mgr_row['current_step'], '经理审批')
        self.assertTrue(any(actor['username'] == 'manager' and actor['roles'] for actor in mgr_row['current_actors']))
        self.assertIn('manager', mgr_row['current_who_detail'])
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        for role in ('purchaser', 'manager', 'general_manager'):
            self.assertEqual(
                self.steps(role)[0][1:3], [('经理审批', 'done', 'manager'), ('总经理审批', 'now', 'general_manager')]
            )
        self.assertTrue(self.get('general_manager', 'approval-progress/')['results'][0]['waiting_on_me'])

    def test_claim_and_payment_follow_to_the_end(self):
        self.turn_on(boss_purchase_amount='')
        body = {'category': 'travel', 'title': '出差', 'amount': '2600', 'expense_date': TODAY}
        pk = self.post('member', 'expense-claims/', body, status=201)['id']
        if ExpenseClaim.objects.get(pk=pk).status == 'draft':
            self.post('member', f'expense-claims/{pk}/submit/')
        self.post('hr_admin', f'expense-claims/{pk}/approve/')
        waiting = [('提交', 'done', 'member'), ('审核', 'done', 'hr_admin'), ('总经理审批', 'now', 'general_manager'), ('财务付款', 'todo', '')]  # fmt: skip
        self.assertEqual((self.steps('member'), self.steps('hr_admin')), ([waiting], [waiting]))
        self.reject('超标')
        self.assertEqual(self.steps('member')[0][-1], ('总经理审批', 'no', 'general_manager'))

    def test_purchaser_sees_only_own_orders_in_a_joint_payment(self):
        self.turn_on(boss_purchase_amount='')
        purchase = self.purchase(self.active_project(), price='600')
        self.reconciliation_data(self.payable(purchase))
        row = self.get('purchaser', 'approval-progress/')['results'][0]
        self.assertEqual(
            (row['kind'], row['title'], row['amount']), ('供应商付款', purchase.original_po or purchase.code, '3000.00')
        )
        self.approve()
        self.assertEqual([state for _, state, _ in self.steps('purchaser')[0]], ['done', 'done', 'now'])

    def test_record_approval_flow_covers_all_models_and_enforces_detail_scope(self):
        self.turn_on(boss_purchase_amount='2000')
        project = self.active_project()

        # 1) 采购单：草稿 -> 待批准 -> 已批准；仓管可读流程但看不到金额；无关岗位 403；纯管理员不出现在审批人中。
        purchase = self.purchase(project, price='500', approve=False)
        res_key = f'purchaseorder:{purchase.pk}'
        flow = self.get('purchaser', 'approval-progress/', {'resource': res_key})
        self.assertTrue(flow['has_flow'])
        self.assertEqual(flow['current_step'], '经理审批')
        self.assertTrue(any(a['username'] == 'manager' and a['roles'] for a in flow['current_actors']))
        self.assertFalse(any(a['username'] == 'admin' for step in flow['steps'] for a in step['actors']))
        wh_flow = self.get('warehouse', 'approval-progress/', {'resource': res_key})
        self.assertEqual(wh_flow['amount'], '')
        self.assertTrue(wh_flow['steps'])
        self.get('sales_manager', 'approval-progress/', {'resource': res_key}, status=403)
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.post('general_manager', f'purchases/{purchase.pk}/approve/')
        done_flow = self.get('purchaser', 'approval-progress/', {'resource': res_key})
        self.assertEqual(done_flow['current_step'], '已完成')
        self.assertEqual(done_flow['steps'][1]['actors'][0]['username'], 'manager')
        self.assertEqual(done_flow['steps'][2]['actors'][0]['username'], 'general_manager')

        # 2) 供应商对账与客户对账：采购不能读客户对账详情审批流。
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '5'}]},
        )
        sup_rec = self.post(
            'purchaser',
            'reconciliations/',
            {
                'entry': purchase.entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '2500.00',
                'approved_amount': '2500.00',
                'reason': '对账测试',
            },
            status=201,
        )
        sup_flow = self.get('purchase_manager', 'approval-progress/', {'resource': f'reconciliation:{sup_rec["id"]}'})
        self.assertEqual(sup_flow['current_step'], '采购经理复核')
        self.assertTrue(sup_flow['waiting_on_me'])
        receivable = project.entries.get(kind='receivable')
        cust_rec = self.post(
            'finance',
            'reconciliations/',
            {
                'entry': receivable.pk,
                'kind': 'settlement',
                'counterparty_balance': '10000.00',
                'approved_amount': '1000.00',
                'reason': '客户收款对账',
            },
            status=201,
        )
        self.get('purchaser', 'approval-progress/', {'resource': f'reconciliation:{cust_rec["id"]}'}, status=403)
        cust_flow = self.get('finance', 'approval-progress/', {'resource': f'reconciliation:{cust_rec["id"]}'})
        self.assertEqual(cust_flow['current_step'], '财务确认')

        # 3) 快递与物流费：采购登记 -> 采购经理复核；他人项目经理 403。
        log_rec = self.post(
            'purchaser',
            'logistics-expenses/',
            {
                'kind': 'courier',
                'ship_date': TODAY,
                'carrier': '顺丰速运',
                'project': project.pk,
                'amount': '38.00',
                'description': '寄送样品',
            },
            status=201,
        )
        log_flow = self.get('purchase_manager', 'approval-progress/', {'resource': f'logisticsexpense:{log_rec["id"]}'})
        self.assertEqual(log_flow['current_step'], '采购经理复核')
        self.assertTrue(log_flow['waiting_on_me'])
        self.get('sales_manager', 'approval-progress/', {'resource': f'logisticsexpense:{log_rec["id"]}'}, status=403)

        # 4) 报销单、总经理审批卡片内嵌 approval_flow、无审批流单据（物料）与非法参数校验。
        claim_id = self.post(
            'member',
            'expense-claims/',
            {'category': 'travel', 'title': '差旅', 'amount': '2600', 'expense_date': TODAY, 'submit': True},
            status=201,
        )['id']
        claim_flow = self.get('member', 'approval-progress/', {'resource': f'expenseclaim:{claim_id}'})
        self.assertEqual(claim_flow['current_step'], '审核')
        self.get('warehouse', 'approval-progress/', {'resource': f'expenseclaim:{claim_id}'}, status=403)
        self.post('hr_admin', f'expense-claims/{claim_id}/approve/')
        boss_rows = self.get('general_manager', 'boss-approvals/')['results']
        self.assertTrue(boss_rows[0]['approval_flow']['steps'])
        self.assertEqual(boss_rows[0]['approval_flow']['current_step'], '总经理审批')

        item_flow = self.get('purchaser', 'approval-progress/', {'resource': f'item:{self.item.pk}'})
        self.assertFalse(item_flow['has_flow'])
        self.get('purchaser', 'approval-progress/', {'resource': 'bad'}, status=400)

        # 5) 销售单（已签约、草稿、已报价、已取消）及无关岗位 403。
        signed_sale_flow = self.get(
            'general_manager', 'approval-progress/', {'resource': f'salesorder:{project.sale.pk}'}
        )
        self.assertTrue(signed_sale_flow['has_flow'])
        self.assertEqual(signed_sale_flow['current_step'], '已完成')
        self.get('warehouse', 'approval-progress/', {'resource': f'salesorder:{project.sale.pk}'}, status=403)
        draft_sale = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '流程验证商机',
                'customer': self.customer.pk,
                'manager': self.users['sales_manager'].pk,
                'equipment_quantity': 1,
                'warranty_months': 12,
            },
            status=201,
        )
        draft_flow = self.get('sales_manager', 'approval-progress/', {'resource': f'salesorder:{draft_sale["id"]}'})
        self.assertEqual(draft_flow['steps'][-1]['state'], 'todo')
        self.post('sales_manager', f'sales/{draft_sale["id"]}/quote/', {'amount': '5000'})
        quoted_flow = self.get('sales_manager', 'approval-progress/', {'resource': f'salesorder:{draft_sale["id"]}'})
        self.assertEqual(quoted_flow['current_step'], '签约执行')
        self.post('sales_manager', f'sales/{draft_sale["id"]}/cancel/', {'reason': '客户暂缓'})
        cancelled_flow = self.get('sales_manager', 'approval-progress/', {'resource': f'salesorder:{draft_sale["id"]}'})
        self.assertEqual(cancelled_flow['current_step'], '未通过')

        # 6) 请假出差申请审批流与权限范围。
        hr_req = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'leave',
                'leave_type': 'annual',
                'approver': self.users['hr_admin'].pk,
                'start_date': TODAY,
                'start_half': 'am',
                'end_date': TODAY,
                'end_half': 'pm',
                'reason': '审批流测试',
                'submit': True,
            },
            status=201,
        )
        hr_flow = self.get('member', 'approval-progress/', {'resource': f'hrrequest:{hr_req["id"]}'})
        self.assertTrue(hr_flow['has_flow'])
        self.assertEqual(hr_flow['current_step'], '审批')
        self.assertEqual(hr_flow['current_actors'][0]['username'], 'hr_admin')
        self.get('warehouse', 'approval-progress/', {'resource': f'hrrequest:{hr_req["id"]}'}, status=403)


class ChatTests(ChatFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.post('admin', 'procurement-rules/', {'boss_purchase_amount': '2000', 'boss_payment_amount': '2000'})
        body = {'category': 'rent', 'title': '房租', 'amount': '8000', 'date': str(timezone.localdate())}
        self.post('finance', 'company-expenses/', body, status=201)
        self.met('general_manager', 'manager')

    def test_general_manager_approves_from_the_card(self):
        self.watch()
        item = self.pending('general_manager', kind='payment')
        self.assertIn('8000.00 元', item.title)
        self.press('general_manager', item)
        self.assertEqual(BossApproval.objects.get().status, 'approved')

    def test_saying_no_asks_for_a_reason(self):
        self.watch()
        self.press('general_manager', self.pending('general_manager', kind='payment'), 'no')
        self.assertEqual(BossApproval.objects.get().status, 'pending')
        self.say('general_manager', '先核对合同')
        self.assertEqual(BossApproval.objects.get().note, '先核对合同')
