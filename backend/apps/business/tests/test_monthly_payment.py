from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.business.models import AcceptanceBill, BankMatch, BillMatch, Payment, Project
from apps.core.models import AuditLog

from .test_commercial_chain import BusinessFixtures, freeze_today

PATH = 'reconciliations/supplier-monthly/'
PAY = PATH + 'payment/'


class ConfirmedMonth:
    """两张采购单共 500 元（200 + 300），采购已对账、财务已确认，等付款。"""

    def confirmed_month(self):
        self.today = str(timezone.localdate())
        self.month = self.today[:7]
        self.first = self.received(self.active_project(), '2')
        self.second = self.received(self.active_project(), '3')
        row = next(
            row
            for row in self.get('finance', PATH, {'month': self.month})['rows']
            if row['supplier'] == self.supplier.pk
        )
        res = self.post(
            'purchaser',
            PATH + 'check/',
            {
                'supplier': self.supplier.pk,
                'month': self.month,
                'expected_snapshot': row['check_hash'],
                'reason': '次月开票',
            },
        )
        self.post(
            'purchase_manager',
            PATH + 'review/',
            {
                'review_token': res['review_token'],
                'supplier': self.supplier.pk,
                'month': self.month,
                'expected_snapshot': row['check_hash'],
                'reason': '采购经理复核通过',
            },
        )
        report = self.report()
        self.post(
            'finance',
            PATH,
            {
                'supplier': self.supplier.pk,
                'month': self.month,
                'expected_snapshot': report['snapshot_hash'],
                'counterparty_balance': report['totals']['closing'],
            },
        )
        self.recs = {row['purchase_code']: row['reconciliation'] for row in self.options()['orders']}

    def received(self, project, quantity):
        purchase = self.purchase(project)
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': quantity}]},
        )
        return purchase

    def report(self):
        return self.get('finance', PATH, {'supplier': self.supplier.pk, 'month': self.month})

    def options(self, role='finance', **kwargs):
        return self.get(role, PAY, {'supplier': self.supplier.pk, 'month': self.month}, **kwargs)

    def pay(self, payments, amounts=(200, 300), status=200, role='finance', **extra):
        orders = [
            {'reconciliation': self.recs[purchase.code], 'amount': str(amount)}
            for purchase, amount in zip((self.first, self.second), amounts, strict=True)
            if amount
        ]
        data = {'supplier': self.supplier.pk, 'month': self.month, 'payments': payments, 'orders': orders, **extra}
        return self.post(role, PAY, data, status=status)

    def line(self, method, amount, **extra):
        return {'method': method, 'amount': str(amount), 'date': self.today, **extra}

    def transfer(self, amount, reference='T-1'):
        return self.line('bank', amount, account='基本户', reference=reference)

    def bank(self, amount='-300', **extra):
        return self.post(
            'finance',
            'bank-records/',
            {
                'amount': amount,
                'date': self.today,
                'account': '基本户',
                'reference': 'BANK-1',
                'counterparty': self.supplier.name,
                'reason': '货款',
                **extra,
            },
            status=201,
        )['id']

    def bill(self, amount='200', **extra):
        return AcceptanceBill.objects.create(
            bill_type='bank_acceptance',
            direction='out',
            bill_no='530110000000120260101000000001',
            amount=Decimal(amount),
            trade_date=self.today,
            counterparty=self.supplier.name,
            created_by=self.users['finance'],
            **extra,
        )


class MonthlyPaymentTests(ConfirmedMonth, BusinessFixtures, TestCase):
    def setUp(self):
        self.enterContext(freeze_today())
        self.setup_business()
        self.confirmed_month()

    def test_transfer_bill_and_cash_in_one_go(self):
        before = self.options()
        self.assertEqual((before['approved'], before['available'], before['paid']), ('500.00', '500.00', []))
        self.assertEqual(sum(Decimal(slot['amount']) for row in before['orders'] for slot in row['due']), 500)
        result = self.pay(
            [
                self.transfer('250'),
                self.line('bank_acceptance', '200', reference='BILL-9'),
                self.line('cash', '50'),
            ]
        )
        self.assertEqual((result['paid_total'], result['orders']), ('500.00', 2))
        paid = list(Payment.objects.order_by('pk').values_list('entry__purchase', 'method', 'amount', 'reference'))
        self.assertEqual(
            paid,
            [
                (self.first.pk, 'bank', Decimal('200'), 'T-1'),
                (self.second.pk, 'bank', Decimal('50'), 'T-1'),
                (self.second.pk, 'bank_acceptance', Decimal('200'), 'BILL-9'),
                (self.second.pk, 'cash', Decimal('50'), ''),
            ],
        )
        self.assertFalse(Payment.objects.filter(reconciliation=None).exists())
        after = self.options()
        self.assertEqual((after['available'], after['orders']), ('0.00', []))
        methods = [('bank', '250.00'), ('bank_acceptance', '200.00'), ('cash', '50.00')]
        self.assertEqual([(row['method'], row['amount']) for row in after['paid']], methods)
        report = self.report()
        self.assertEqual([(row['method'], row['amount']) for row in report['paid_methods']], methods)
        self.assertEqual((report['totals']['closing'], report['statement']['status']), ('0.00', 'confirmed'))
        self.assertTrue(AuditLog.objects.filter(operation='supplier.monthly_pay').exists())

    def test_known_bank_record_and_bill_are_matched_not_typed_again(self):
        bank, bill = self.bank(), self.bill()
        listed = self.options()
        self.assertEqual([row['id'] for row in listed['banks']], [bank])
        self.assertEqual([row['id'] for row in listed['bills']], [bill.pk])
        self.pay([{'method': 'bank', 'amount': '300', 'bank': bank}, self.transfer('200', 'BANK-1')], status=409)
        self.pay(
            [
                {'method': 'bank', 'amount': '300', 'bank': bank},
                self.line('bank_acceptance', '200', reference=bill.bill_no),
            ],
            status=409,
        )
        self.assertFalse(Payment.objects.exists())
        self.pay(
            [
                {'method': 'bank', 'amount': '300', 'bank': bank},
                {'method': 'bank_acceptance', 'amount': '200', 'bill': bill.pk},
            ]
        )
        self.assertEqual(sum(row.amount for row in BankMatch.objects.filter(bank_id=bank)), 300)
        self.assertEqual(sum(row.amount for row in BillMatch.objects.filter(bill=bill)), 200)
        self.assertEqual(self.report()['totals']['closing'], '0.00')
        self.assertEqual((self.options()['banks'], self.options()['bills']), ([], []))

    def test_record_for_one_project_only_pays_that_project(self):
        bank = self.bank()
        # 金额只对得上第二张单，登记时已自动标了归属项目。
        self.assertEqual(self.options()['banks'][0]['project'], self.second.project_id)
        # 写在后面也先分配：指定项目的流水只能付第二张单，转账付第一张。
        self.pay([self.transfer('200'), {'method': 'bank', 'amount': '300', 'bank': bank}])
        self.assertEqual(Payment.objects.get(bank_matches__bank_id=bank).entry.purchase_id, self.second.pk)
        self.assertEqual(Payment.objects.get(reference='T-1').entry.purchase_id, self.first.pk)

    def test_partial_payment_then_the_rest(self):
        self.pay([self.transfer('150')], amounts=(150, 0))
        left = self.options()
        self.assertEqual(left['approved'], '500.00')
        self.assertEqual((left['available'], left['orders'][0]['available']), ('350.00', '50.00'))
        self.pay([self.line('commercial_acceptance', '350', reference='C-1')], amounts=(50, 300))
        self.assertEqual(self.options()['available'], '0.00')

    def test_wrong_input_records_nothing(self):
        bank = self.bank()
        cases = [
            ([], 400),
            ([self.transfer('400')], 409),
            ([self.line('bank', '500')], 400),
            ([self.line('bank_acceptance', '500')], 400),
            ([self.line('gold', '500')], 400),
            ([{'method': 'cash', 'amount': '500', 'bank': bank}], 400),
            ([{'method': 'bank', 'amount': '500', 'bank': bank}], 409),
            ([{'method': 'bank', 'amount': '250', 'bank': bank}] * 2, 400),
            ([self.line('cash', '500', date='2999-01-01')], 400),
        ]
        for payments, status in cases:
            with self.subTest(payments=payments):
                self.pay(payments, status=status)
        self.pay([self.line('cash', '600')], amounts=(300, 300), status=409)
        # 前一笔已写入、后一笔才被拒绝：整次撤回。
        self.pay([self.transfer('300'), self.transfer('200')], amounts=(500, 0), status=409)
        self.pay([self.line('cash', '100'), self.transfer('50'), self.transfer('50')], amounts=(200, 0), status=409)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(BankMatch.objects.exists())

    def test_same_request_twice_is_recorded_once(self):
        data = {
            'supplier': self.supplier.pk,
            'month': self.month,
            'payments': [self.line('cash', '200')],
            'orders': [{'reconciliation': self.recs[self.first.code], 'amount': '200'}],
        }
        for _ in range(2):
            response = self.clients['finance'].post(
                '/api/business/' + PAY, data, format='json', HTTP_IDEMPOTENCY_KEY='same-monthly-payment'
            )
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Payment.objects.count(), 1)

    def test_only_finance_pays_and_large_orders_need_another_payer(self):
        for role in ('purchaser', 'purchase_manager', 'general_manager', 'warehouse'):
            with self.subTest(role=role):
                self.options(role, status=403)
                self.pay([self.line('cash', '500')], role=role, status=403)
        with (
            patch(
                'apps.business.services.procurement_rules.purchase_approvers', return_value={self.users['finance'].pk}
            ),
            patch('apps.business.services.procurement_rules.separation_line', return_value=Decimal('1')),
        ):
            self.pay([self.line('cash', '500')], status=409)
        self.assertFalse(Payment.objects.exists())

    def test_changed_or_closed_orders_are_listed_as_blocked(self):
        self.post(
            'warehouse',
            f'purchases/{self.first.pk}/receive/',
            {'lines': [{'line': self.first.lines.get().pk, 'quantity': '1'}]},
        )
        Project.objects.filter(pk=self.second.project_id).update(status='closed')
        info = self.options()
        self.assertEqual((info['orders'], info['available']), ([], '0.00'))
        self.assertEqual(len(info['blocked']), 2)
        self.pay([self.line('cash', '500')], status=409)

    def test_reversed_payment_leaves_its_method(self):
        self.pay([self.line('cash', '200'), self.transfer('300')])
        payment = Payment.objects.get(method='cash')
        self.post('finance', f'payments/{payment.pk}/reverse/', {'date': self.today, 'reason': '付错'})
        for rows in (self.options()['paid'], self.report()['paid_methods']):
            self.assertEqual([(row['method'], row['amount']) for row in rows], [('bank', '300.00')])
