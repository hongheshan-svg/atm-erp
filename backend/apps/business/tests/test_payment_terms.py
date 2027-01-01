import uuid
from datetime import date

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from apps.business.models import Entry, Payment, PurchaseOrder, Reconciliation, StockMove
from apps.business.services import payment_terms, reports

from .test_commercial_chain import SUPPLIER_DETAILS, TODAY, BusinessFixtures, freeze_today


class PaymentTermsTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def supplier_terms(self, term, days=30, status=200):
        result = self.clients['purchaser'].patch(
            f'/api/business/partners/{self.supplier.pk}/',
            {**SUPPLIER_DETAILS, 'payment_term': term, 'payment_days': days},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(result.status_code, status, result.data)

    def receive(self, purchase, qty, received, **extra):
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {
                'received_date': received,
                'backfill_reason': '补录已核对的历史到货单',
                'lines': [{'line': purchase.lines.get().pk, 'quantity': qty, **extra}],
                'reason': '按实际日期收货',
            },
        )

    def detail(self, entry):
        response = self.clients['finance'].get(f'/api/business/entries/{entry.pk}/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def assert_workbench_maturity(self, entry, expected, today):
        with freeze_today(today):
            response = self.clients['finance'].get('/api/business/workbench/')
        self.assertEqual(response.status_code, 200, response.data)
        ids = {r['id'] for r in response.data['settlements']['results']}
        self.assertEqual(entry.pk in ids, expected)

    def test_month_end_calendar_including_leap_year_and_year_boundary(self):
        for start, days, end in [
            ('2026-09-01', 30, '2026-10-30'),
            ('2026-09-30', 60, '2026-11-29'),
            ('2024-02-03', 30, '2024-03-30'),
            ('2026-12-01', 90, '2027-03-31'),
        ]:
            self.assertEqual(str(payment_terms.due_date(date.fromisoformat(start), 'custom', days)), end)
        self.assertEqual(payment_terms.due_date(date(2026, 9, 5), 'cash', 0), date(2026, 9, 5))

    def test_supplier_default_is_frozen_and_unreceived_amount_has_no_maturity(self):
        self.supplier_terms('month30')
        purchase = self.purchase(self.project)
        self.assertEqual(purchase.payment_term, 'month30')
        self.supplier_terms('month90')
        purchase.refresh_from_db()
        self.assertEqual(purchase.payment_days, 30)
        detail = self.detail(purchase.entry)
        self.assertIsNone(detail['due_date'])
        self.assertEqual(detail['payment_schedule'], [])
        self.assertEqual(detail['balance'], '500.00')
        self.assert_workbench_maturity(purchase.entry, False, date(2026, 9, 1))
        self.receive(purchase, '2', '2026-07-10')
        detail = self.detail(purchase.entry)
        self.assertEqual(str(detail['due_date']), '2026-08-30')
        self.assertEqual(detail['payment_schedule'][0]['amount'], '200.00')
        self.assert_workbench_maturity(purchase.entry, False, date(2026, 8, 29))
        self.assert_workbench_maturity(purchase.entry, True, date(2026, 8, 30))

    def test_cross_month_partial_payment_return_and_reversal_reuse_source_facts(self):
        self.supplier_terms('month30')
        purchase = self.purchase(self.project)
        self.receive(purchase, '2', '2026-07-10')
        original = StockMove.objects.get(kind='receipt')
        self.receive(purchase, '3', '2026-08-10')
        entry = purchase.entry
        with freeze_today(date(2026, 9, 1)):
            detail = self.detail(entry)
            self.assertEqual([str(r['due_date']) for r in detail['payment_schedule']], ['2026-08-30', '2026-09-30'])
            self.assertEqual(detail['due_amount'], '200.00')
            result = reports.summary({})
            self.assertEqual(result['summary']['overdue_payable'], '200.00')
        # 月结采购：采购完成对账后，财务按月确认生成付款依据。
        path, month = 'reconciliations/supplier-monthly/', str(TODAY)[:7]
        self.check_month(month)
        report = self.get('finance', path, {'supplier': self.supplier.pk, 'month': month})
        confirmed = self.post(
            'finance',
            path,
            {
                'supplier': self.supplier.pk,
                'month': month,
                'expected_snapshot': report['snapshot_hash'],
                'counterparty_balance': report['totals']['closing'],
            },
        )
        statement = {'reconciliation': confirmed['reconciliations'][0]}
        payment = self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '250', 'date': TODAY, 'reason': '先抵扣较早到期', **statement},
        )
        detail = self.detail(entry)
        self.assertEqual(str(detail['due_date']), '2026-09-30')
        self.assertEqual(detail['payment_schedule'][0]['amount'], '250.00')
        self.assert_workbench_maturity(entry, False, date(2026, 9, 1))
        self.post('warehouse', f'moves/{original.pk}/return-purchase/', {'quantity': '1', 'reason': '原批次退货'})
        self.assertEqual(self.detail(entry)['payment_schedule'][0]['amount'], '150.00')
        self.post('finance', f'payments/{payment["id"]}/reverse/', {'date': TODAY, 'reason': '付款录入有误'})
        self.assertEqual([r['amount'] for r in self.detail(entry)['payment_schedule']], ['100.00', '300.00'])
        self.assert_workbench_maturity(entry, True, date(2026, 9, 1))

    def test_cash_and_quarantine_only_start_on_qualified_receipt(self):
        self.supplier_terms('cash')
        purchase = self.purchase(self.project)
        self.receive(purchase, '0', '2026-07-10', pending_quantity='5')
        self.assertIsNone(self.detail(purchase.entry)['due_date'])
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/quality-accept/',
            {
                'received_date': '2026-08-01',
                'backfill_reason': '补录历史复检记录',
                'lines': [{'line': purchase.lines.get().pk, 'quantity': '5'}],
                'reason': '合格确认',
            },
        )
        self.assertEqual(str(self.detail(purchase.entry)['due_date']), '2026-08-01')

    def test_validation_manual_compatibility_and_order_override(self):
        self.supplier_terms('custom', 366, 400)
        self.supplier_terms('custom', '30.5', 400)
        self.supplier_terms('unknown', 30, 400)
        self.supplier_terms('month60')
        data = {
            'project': self.project.pk,
            'supplier': self.supplier.pk,
            'due_date': TODAY,
            'payment_term': 'manual',
            'payment_due_date': '2026-12-15',
            'lines': [{'item': self.item.pk, 'quantity': '1', 'unit_price': '100'}],
        }
        result = self.post('purchaser', 'purchases/', data, status=201)
        purchase = PurchaseOrder.objects.get(pk=result['id'])
        self.assertEqual(purchase.payment_term, 'manual')
        self.assertEqual(str(purchase.payment_due_date), '2026-12-15')
        self.post('purchaser', 'purchases/', {**data, 'payment_term': 'month60'}, status=400)

    def test_manual_agreed_payment_date_is_separate_from_received_maturity_and_allowance(self):
        purchase = self.purchase(self.project)
        agreed = date(2026, 7, 1)
        purchase.payment_due_date = agreed
        purchase.save()
        entry = purchase.entry
        entry.due_date = agreed
        entry.save()
        detail = self.detail(entry)
        self.assertEqual(str(detail['agreed_payment_date']), '2026-07-01')
        self.assertIsNone(detail['due_date'])
        self.assertEqual(detail['due_amount'], '0.00')
        self.assertEqual(detail['status'], 'open')
        self.assertEqual(detail['payment_schedule'], [])
        self.assert_workbench_maturity(entry, False, date(2026, 8, 1))
        self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '500',
                'approved_amount': '1',
                'reason': '有约定日期但尚未收货',
            },
            status=409,
        )
        self.assertFalse(Reconciliation.objects.exists())
        self.receive(purchase, '2', '2026-07-10')
        detail = self.detail(entry)
        self.assertEqual(str(detail['agreed_payment_date']), '2026-07-01')
        self.assertEqual(str(detail['due_date']), '2026-07-01')
        self.assertEqual(detail['due_amount'], '200.00')
        statement = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '500',
                'approved_amount': '200',
                'reason': '仅结算已收货部分',
            },
            status=201,
        )['id']
        self.post('finance', f'reconciliations/{statement}/confirm/', {'reason': '核对收货'})
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '200', 'date': TODAY, 'reason': '已收货部分付清', 'reconciliation': statement},
        )
        detail = self.detail(entry)
        self.assertEqual(str(detail['agreed_payment_date']), '2026-07-01')
        self.assertIsNone(detail['due_date'])
        self.assertEqual(detail['due_amount'], '0.00')
        self.assertEqual(detail['balance'], '300.00')

    def test_agreed_payment_date_manual_fallback_and_other_entry_kinds(self):
        purchase = self.purchase(self.project)
        self.assertIsNone(purchase.payment_due_date)
        detail = self.detail(purchase.entry)
        self.assertEqual(str(detail['agreed_payment_date']), str(purchase.entry.due_date))
        purchase.payment_term = 'month30'
        purchase.payment_days = 30
        purchase.save()
        self.assertIsNone(self.detail(purchase.entry)['agreed_payment_date'])
        receivable = self.project.entries.get(kind='receivable')
        self.assertIsNone(self.detail(receivable)['agreed_payment_date'])
        self.assertEqual(str(self.detail(receivable)['due_date']), str(receivable.due_date))
        expense = self.post(
            'finance',
            'entries/expense/',
            {'project': self.project.pk, 'title': '费用', 'amount': '20', 'due_date': TODAY},
            status=201,
        )
        expense_entry = Entry.objects.get(pk=expense['id'])
        self.assertIsNone(self.detail(expense_entry)['agreed_payment_date'])
        self.assertEqual(str(self.detail(expense_entry)['due_date']), TODAY)

    def prepaid_case(self, price='100.00'):
        purchase = self.purchase(self.project, qty='10.000', price=price)
        self.receive(purchase, '5', str(TODAY))
        entry = Entry.objects.get(purchase=purchase)
        statement = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '1000.00',
                'approved_amount': '500.00',
                'reason': '收货对账',
            },
            status=201,
        )
        self.post('finance', f'reconciliations/{statement["id"]}/confirm/', {'reason': '确认'})
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '500.00', 'date': str(TODAY), 'reason': '付已收货', 'reconciliation': statement['id']},
        )
        return purchase, entry

    def test_return_after_payment_flags_prepaid_excess_without_changing_amounts(self):
        purchase, entry = self.prepaid_case()
        before = self.detail(entry)
        self.assertIsNone(before['prepaid_excess'])
        receipt = StockMove.objects.get(purchase_line__purchase=purchase, kind='receipt')
        self.post('warehouse', f'moves/{receipt.pk}/return-purchase/', {'quantity': '2', 'reason': '不良退货'})
        row = self.detail(entry)
        self.assertEqual(row['prepaid_excess'], '200.00')
        self.assertEqual(row['balance'], '300.00')
        self.assertEqual(row['due_amount'], '0.00')
        self.assertEqual(row['paid_amount'], '500.00')
        listed = next(
            r for r in self.clients['finance'].get('/api/business/entries/').data['results'] if r['id'] == entry.pk
        )
        self.assertEqual(listed['prepaid_excess'], '200.00')

    def test_prepaid_excess_query_count_does_not_grow_with_rows(self):
        def queries(extra):
            for _ in range(extra):
                other = self.purchase(self.project, qty='2.000')
                Payment.objects.create(entry=other.entry, amount=50, date=TODAY)
            with CaptureQueriesContext(connection) as captured:
                response = self.clients['finance'].get('/api/business/entries/?page_size=100')
            self.assertEqual(response.status_code, 200, response.data)
            return len(captured)

        first = queries(1)
        self.assertEqual(first, queries(4))
