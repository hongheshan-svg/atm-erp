"""未来 30/60/90 天资金滚动预测测试：覆盖权限隔离、应收/待触发/应付/在途采购/预付扣减/工资与固定费用估算。"""

from datetime import date, timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.business.models import (
    BankAccount,
    BankRecord,
    CompanyExpense,
    Entry,
    ExpenseClaim,
    HRPayrollItem,
    HRPayrollPeriod,
    Item,
    Partner,
    Payment,
    Project,
    PurchaseLine,
    PurchaseOrder,
)
from apps.business.services.cashflow_forecast import forecast

User = get_user_model()


class CashflowForecastTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='cf_admin', password='p', role='admin')
        self.finance = User.objects.create_user(username='cf_fin', password='p', role='finance')
        self.gm = User.objects.create_user(username='cf_gm', password='p', role='manager', management_reports=True)
        self.manager = User.objects.create_user(
            username='cf_mgr', password='p', role='manager', management_reports=False
        )
        self.purchaser = User.objects.create_user(username='cf_buy', password='p', role='purchaser')
        self.warehouse = User.objects.create_user(username='cf_wh', password='p', role='warehouse')

        self.customer = Partner.objects.create(code='CUS-CF', name='资金客户', kind='customer')
        self.supplier = Partner.objects.create(code='SUP-CF', name='资金供应商', kind='supplier')
        self.project = Project.objects.create(
            code='PRJ-CF-01',
            name='高速装配线',
            customer=self.customer,
            manager=self.manager,
            status='active',
            due_date=date(2026, 7, 1),
        )
        self.item = Item.objects.create(code='M-CF-01', name='精密模组', unit='套', part_type='standard')

    def test_permissions_strictly_restricted_to_admin_finance_and_authorized_gm(self):
        for allowed in (self.admin, self.finance, self.gm):
            self.client.force_authenticate(allowed)
            res = self.client.get('/api/business/entries/cashflow-forecast/', {'horizon': 30})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.data['horizon_days'], 30)

        for denied in (self.manager, self.purchaser, self.warehouse):
            self.client.force_authenticate(denied)
            res = self.client.get('/api/business/entries/cashflow-forecast/', {'horizon': 30})
            self.assertEqual(res.status_code, 403)

    def test_expired_plans_and_fully_prepaid_purchase_are_not_projected_again(self):
        today = timezone.localdate()
        Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='过期待触发',
            amount=Decimal('240'),
            due_date=today - timedelta(days=1),
            trigger='all_accepted',
        )
        po = PurchaseOrder.objects.create(
            code='PAID',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            payment_term='cash',
            due_date=today,
        )
        PurchaseLine.objects.create(purchase=po, item=self.item, quantity=2, unit_price=100)
        e = Entry.objects.create(
            project=self.project, purchase=po, kind='payable', title='全额预付', amount=200, due_date=today
        )
        Payment.objects.create(entry=e, amount=200, date=today)
        f = forecast(self.finance)
        self.assertEqual(f['stale_pending'], {'count': 1, 'amount': '240.00'})
        self.assertEqual(f['summary']['pending_inflow'], '0.00')
        self.assertEqual(f['summary']['committed_po_outflow'], '0.00')
        self.assertEqual(f['overdue']['receivable'], '0.00')

    def test_health_distinguishes_unknown_opening_future_records_and_missing_business_data(self):
        from apps.business.services.reports import data_health

        today = timezone.localdate()
        BankAccount.objects.create(account='bank1', opening_balance=100, opening_date=today - timedelta(days=7))
        BankAccount.objects.create(account='bank2')
        for days, value in [(0, -20), (1, 250)]:
            BankRecord.objects.create(
                account='bank1',
                date=today + timedelta(days=days),
                amount=value,
                reference=f'bank-{days}',
                counterparty='客户',
                reason='流水',
            )
        f = forecast(self.finance)
        self.assertFalse(f['opening_cash']['complete'])
        self.assertEqual(f['opening_cash']['amount'], '80.00')
        health = data_health(today)
        self.assertIsNone(health['balance'])
        issues = {row['key']: row for row in health['issues']}
        self.assertEqual(issues['out']['amount'], '20.00')
        self.assertTrue({'payroll', 'opening', 'expenses'}.issubset(issues))
        BankAccount.objects.filter(account='bank2').update(opening_balance=0, opening_date=today)
        self.assertEqual(data_health(today)['balance'], '80.00')

    def test_invalid_horizon_returns_400(self):
        self.client.force_authenticate(self.finance)
        res = self.client.get('/api/business/entries/cashflow-forecast/', {'horizon': 45})
        self.assertEqual(res.status_code, 400)

    def test_rolling_forecast_aggregates_inflows_outflows_commitments_payroll_and_expenses(self):
        today = date(2026, 6, 1)

        # 1. 逾期应收 10,000（进入 overdue 池，不虚增未来周流入）
        Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='逾期尾款',
            amount=Decimal('10000.00'),
            due_date=today - timedelta(days=5),
        )
        # 2. 第 1 周确定应收 50,000（已收 20,000 -> 剩余 30,000）
        rec_ok = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='预付款',
            amount=Decimal('50000.00'),
            due_date=today + timedelta(days=3),
        )
        Payment.objects.create(entry=rec_ok, amount=Decimal('20000.00'), date=today - timedelta(days=1), method='bank')

        # 3. 第 2 周待触发里程碑预计应收 40,000
        Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='发货款',
            amount=Decimal('40000.00'),
            due_date=today + timedelta(days=10),
            trigger='shipment',
            triggered_on=None,
        )

        # 4. 第 1 周项目费用应付 5,000 + 逾期项目费用 2,000
        Entry.objects.create(
            project=self.project,
            kind='expense',
            title='现场吊装费',
            amount=Decimal('5000.00'),
            due_date=today + timedelta(days=4),
        )
        Entry.objects.create(
            project=self.project,
            kind='expense',
            title='逾期运费',
            amount=Decimal('2000.00'),
            due_date=today - timedelta(days=2),
        )

        # 5. 在途未收货采购单 25,000（货到现结 cash，预计第 2 周到货），且已预付 10,000 -> 未来仅计 15,000，不重复计算！
        po = PurchaseOrder.objects.create(
            code='PO-CF-01',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            payment_term='cash',
            payment_days=0,
            due_date=today + timedelta(days=9),
        )
        PurchaseLine.objects.create(
            purchase=po,
            item=self.item,
            quantity=Decimal('5.000'),
            unit_price=Decimal('5000.00'),
            due_date=today + timedelta(days=9),
        )
        po_entry = Entry.objects.create(
            project=self.project,
            purchase=po,
            kind='payable',
            title='采购单 PO-CF-01',
            amount=Decimal('25000.00'),
            due_date=today + timedelta(days=9),
        )
        Payment.objects.create(entry=po_entry, amount=Decimal('10000.00'), date=today, method='bank')

        # 6. 上月已发工资基线：雇主全口径 30,000（发薪日 15 号）-> 2026-06-15 落在 30 天预测期内
        prev_month = (today.replace(day=1) - relativedelta(months=1)).strftime('%Y-%m')
        period = HRPayrollPeriod.objects.create(
            month=prev_month,
            status=HRPayrollPeriod.Status.PAID,
            pay_date=date(2026, 5, 15),
        )
        HRPayrollItem.objects.create(
            period=period,
            employee=self.admin,
            gross_pay=Decimal('25000.00'),
            net_pay=Decimal('22000.00'),
            employer_cost=Decimal('30000.00'),
        )

        # 7. 近 3 个月公司固定运营费用（前两个月分别 8,000 和 12,000 -> 均值 10,000，投影至 2026-06-25）
        CompanyExpense.objects.create(
            title='4月房租',
            category='rent',
            date=date(2026, 4, 10),
            amount=Decimal('8000.00'),
        )
        CompanyExpense.objects.create(
            title='5月房租',
            category='rent',
            date=date(2026, 5, 10),
            amount=Decimal('12000.00'),
        )

        data = forecast(self.admin, {'horizon': 30}, today=today)
        summary = data['summary']
        self.assertEqual(summary['confirmed_inflow'], '30000.00')
        self.assertEqual(summary['pending_inflow'], '40000.00')
        self.assertEqual(summary['total_inflow'], '70000.00')
        self.assertEqual(summary['payable_outflow'], '5000.00')
        self.assertEqual(summary['committed_po_outflow'], '15000.00')
        self.assertEqual(summary['payroll_outflow'], '30000.00')
        self.assertEqual(summary['company_expense_outflow'], '10000.00')
        self.assertEqual(summary['total_outflow'], '60000.00')
        self.assertEqual(summary['net_cashflow'], '10000.00')
        self.assertEqual(summary['conservative_net'], '-30000.00')
        self.assertEqual(data['overdue']['receivable'], '10000.00')
        self.assertEqual(data['overdue']['payable'], '2000.00')
        self.assertEqual(data['assumptions']['payroll_monthly'], '30000.00')
        self.assertEqual(data['assumptions']['company_expense_monthly'], '10000.00')
        self.assertEqual(len(data['weeks']), 5)  # 30 days -> 5 rolling weeks

    def test_empty_dataset_returns_zeroed_forecast(self):
        data = forecast(self.finance, {'horizon': 60}, today=timezone.localdate())
        self.assertEqual(data['summary']['total_inflow'], '0.00')
        self.assertEqual(data['summary']['total_outflow'], '0.00')
        self.assertEqual(data['summary']['net_cashflow'], '0.00')
        self.assertGreaterEqual(len(data['weeks']), 9)

    def test_approved_unpaid_expense_claims_count_as_first_week_outflow(self):
        today = timezone.localdate()
        ExpenseClaim.objects.create(
            code='BX-CF-1',
            applicant=self.finance,
            expense_date=today,
            amount=Decimal('680.00'),
            title='现场差旅',
            status=ExpenseClaim.Status.APPROVED,
        )
        ExpenseClaim.objects.create(
            code='BX-CF-2',
            applicant=self.finance,
            expense_date=today,
            amount=Decimal('99.00'),
            title='尚未审批',
            status=ExpenseClaim.Status.SUBMITTED,
        )
        data = forecast(self.admin, {'horizon': 30}, today=today)
        self.assertEqual(data['summary']['total_outflow'], '680.00')
        first = data['weeks'][0]
        self.assertEqual([row['kind'] for row in first['items']], ['expense_claim'])

    def test_opening_cash_projected_from_account_opening_and_later_records(self):
        today = timezone.localdate()
        opened = today - timedelta(days=10)
        BankAccount.objects.create(account='6222000011112222', alias='基本户')
        self.client.force_authenticate(self.finance)
        url = '/api/business/bank-accounts/'
        account = BankAccount.objects.get(account='6222000011112222')
        # 余额和日期须成对填写
        half = self.client.patch(
            f'{url}{account.pk}/', {'opening_balance': '10000'}, format='json', HTTP_IDEMPOTENCY_KEY='open-1'
        )
        self.assertEqual(half.status_code, 400, half.data)
        saved = self.client.patch(
            f'{url}{account.pk}/',
            {'opening_balance': '10000.00', 'opening_date': opened.isoformat()},
            format='json',
            HTTP_IDEMPOTENCY_KEY='open-2',
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        BankAccount.objects.create(account='6222000033334444', alias='一般户')  # 未填期初
        for offset, amount, ref, void in [
            (0, '500.00', 'R0', ''),  # 余额日期当天：已含在期初余额中
            (3, '2000.00', 'R1', ''),
            (5, '-300.00', 'R2', ''),
            (6, '999.00', 'R3', '重复导入'),  # 作废不计
        ]:
            BankRecord.objects.create(
                account=account.account,
                date=opened + timedelta(days=offset),
                amount=Decimal(amount),
                reference=ref,
                counterparty='客户',
                reason='流水',
                void_reason=void,
            )
        data = forecast(self.finance, {'horizon': 30}, today=today)
        opening = data['opening_cash']
        self.assertEqual(opening['amount'], '11700.00')
        self.assertEqual(opening['as_of'], (opened + timedelta(days=5)).isoformat())  # 作废流水不计入截至日期
        self.assertEqual(len(opening['accounts']), 1)
        self.assertEqual(len(opening['missing']), 1)
        self.assertIn('一般户', opening['missing'][0])
        listed = self.client.get(url).data['results']
        self.assertEqual(
            {row['alias']: (row['opening_balance'], row['opening_date']) for row in listed},
            {'基本户': ('10000.00', opened.isoformat()), '一般户': (None, None)},
        )

    def test_opening_cash_absent_without_any_opening_balance(self):
        BankAccount.objects.create(account='6222000055556666')
        opening = forecast(self.finance, {'horizon': 30}, today=timezone.localdate())['opening_cash']
        self.assertIsNone(opening['amount'])
        self.assertEqual(len(opening['missing']), 1)

    def test_continuous_statement_derives_balance_and_flags_conflicting_manual_record(self):
        from apps.business.services.reports import data_health

        today = timezone.localdate()
        d1 = today - timedelta(days=2)
        d2 = today
        BankAccount.objects.create(account='6222000077778888', bank='ICBC', alias='工行基本户')
        BankRecord.objects.create(
            account='6222000077778888',
            date=d1,
            amount=Decimal('200.00'),
            reference='IMP-1',
            counterparty='客户A',
            reason='货款',
            source={'bank': 'ICBC', 'balance': '1200.00', 'timestamp': f'{d1.isoformat()} 10:00:00'},
        )
        BankRecord.objects.create(
            account='6222000077778888',
            date=d2,
            amount=Decimal('-50.00'),
            reference='IMP-2',
            counterparty='供应商B',
            reason='付款',
            source={'bank': 'ICBC', 'balance': '1150.00', 'timestamp': f'{d2.isoformat()} 15:00:00'},
        )
        health = data_health(today)
        self.assertTrue(health['complete'])
        self.assertEqual(health['balance'], '1150.00')
        self.assertNotIn('opening', {row['key'] for row in health['issues']})

        # 在连续导入区间内混入一条手工录入流水（如把承兑误录进银行流水）必须触发冲突告警并取消 complete
        BankRecord.objects.create(
            account='6222000077778888',
            date=today - timedelta(days=1),
            amount=Decimal('34000.00'),
            reference='BILL-MISTAKE-1',
            counterparty='客户C',
            reason='误录承兑',
        )
        health2 = data_health(today)
        self.assertFalse(health2['complete'])
        self.assertIsNone(health2['balance'])
        issues2 = {row['key']: row for row in health2['issues']}
        self.assertIn('bank_conflict', issues2)
        self.assertEqual(issues2['bank_conflict']['count'], 1)
        self.assertEqual(issues2['bank_conflict']['amount'], '34000.00')
