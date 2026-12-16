import importlib
from datetime import timedelta
from decimal import Decimal

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from apps.business.models import Partner, Payment, Reconciliation, StockMove, SupplierStatement
from apps.business.services import monthly
from apps.core.models import AuditLog

from .test_commercial_chain import BusinessFixtures, freeze_today

PATH = 'reconciliations/supplier-monthly/'


class SupplierMonthlyOverviewTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.enterContext(freeze_today())
        self.setup_business()
        self.project = self.active_project()
        self.month = str(timezone.localdate())[:7]

    def received(self, project=None, quantity='2'):
        purchase = self.purchase(project or self.project)
        self.receive(purchase, quantity)
        return purchase

    def receive(self, purchase, quantity):
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': quantity}]},
        )

    def overview(self, role='finance', **params):
        return self.get(role, PATH, {'month': self.month, **params})

    def row(self, role='finance', supplier=None):
        rows = {row['supplier']: row for row in self.overview(role)['rows']}
        return rows.get((supplier or self.supplier).pk)

    def check(self, row=None, status=200, role='finance', **extra):
        row = row or self.row()
        data = {'supplier': row['supplier'], 'month': self.month, 'expected_snapshot': row['check_hash'], **extra}
        return self.post(role, PATH + 'check/', data, status=status)

    def test_all_suppliers_are_listed_with_the_same_totals_as_the_single_report(self):
        second = Partner.objects.create(code='S-2', name='第二供应商', kind='supplier')
        idle = Partner.objects.create(code='S-3', name='无往来供应商', kind='supplier')
        self.received()
        other = self.received(quantity='3')
        type(other).objects.filter(pk=other.pk).update(supplier=second)
        report = self.overview()
        rows = {row['supplier']: row for row in report['rows']}
        self.assertEqual(set(rows), {self.supplier.pk, second.pk})
        self.assertNotIn(idle.pk, rows)
        for pk, row in rows.items():
            totals = self.get('finance', PATH, {'supplier': pk, 'month': self.month})['totals']
            for key in ('opening', 'received', 'returned', 'paid', 'closing'):
                self.assertEqual(Decimal(row[key]), Decimal(totals[key]), (pk, key))
            self.assertEqual((row['status'], row['active'], row['orders']), ('pending', True, 1))
        self.assertEqual(self.overview('purchaser')['rows'], report['rows'])
        self.assertEqual(self.clients['warehouse'].get('/api/business/' + PATH, {'month': self.month}).status_code, 403)
        exported = self.clients['finance'].get('/api/business/' + PATH, {'month': self.month, 'file_format': 'csv'})
        self.assertEqual(exported.status_code, 200)

    def test_older_balance_is_listed_as_not_active_this_month(self):
        self.received()
        # 测试数据直接改到上月：正常业务里流水不可修改。
        earlier = timezone.localdate().replace(day=1) - timedelta(days=5)
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE {StockMove._meta.db_table} SET received_date = %s', [earlier])
        row = self.row()
        self.assertFalse(row['active'])
        self.assertEqual((row['opening'], row['received'], row['closing']), ('200.00', '0.00', '200.00'))

    def test_check_only_marks_and_creates_no_payment_authority(self):
        purchase = self.received()
        self.check()
        row = self.row()
        self.assertEqual((row['status'], row['status_label']), ('confirmed', '已对账'))
        self.assertTrue(row['confirmed_by'])
        self.assertFalse(Reconciliation.objects.exists())
        self.post(
            'finance',
            f'entries/{purchase.entry.pk}/pay/',
            {'amount': '1.00', 'date': str(timezone.localdate()), 'reason': '无对账单付款'},
            status=409,
        )
        detail = self.get('finance', PATH, {'supplier': self.supplier.pk, 'month': self.month})
        self.assertEqual(detail['statement']['status'], 'confirmed')
        self.assertEqual(AuditLog.objects.filter(operation='supplier.monthly_check').count(), 1)

    def test_new_receipt_after_check_asks_for_another_check_and_stale_page_is_rejected(self):
        purchase = self.received()
        stale = self.row()
        self.check(stale)
        self.receive(purchase, '1')
        self.assertEqual(self.row()['status'], 'changed')
        self.check(stale, status=409)
        self.check()
        self.assertEqual(self.row()['status'], 'confirmed')
        self.assertEqual(SupplierStatement.objects.filter(void_reason='').count(), 1)
        self.assertEqual(SupplierStatement.objects.count(), 2)

    def test_uncheck_needs_a_reason_and_only_finance_may_mark(self):
        self.received()
        row = self.row()
        for role in ('purchaser', 'manager', 'warehouse'):
            self.check(row, status=403, role=role)
        self.check(row)
        data = {'supplier': self.supplier.pk, 'month': self.month}
        self.post('finance', PATH + 'uncheck/', data, status=400)
        self.post('purchaser', PATH + 'uncheck/', {**data, 'reason': '点错'}, status=403)
        self.post('finance', PATH + 'uncheck/', {**data, 'reason': '点错'})
        self.assertEqual(self.row()['status'], 'pending')
        self.post('finance', PATH + 'uncheck/', {**data, 'reason': '再撤'}, status=409)

    def confirm(self):
        report = self.get('finance', PATH, {'supplier': self.supplier.pk, 'month': self.month})
        return self.post(
            'finance',
            PATH,
            {
                'supplier': self.supplier.pk,
                'month': self.month,
                'expected_snapshot': report['snapshot_hash'],
                'counterparty_balance': report['totals']['closing'],
            },
        )

    def test_confirm_marks_too_and_paying_on_it_is_not_a_change(self):
        purchase = self.received()
        statement = self.confirm()['reconciliations'][0]
        self.assertEqual(self.row()['status'], 'confirmed')
        self.post(
            'finance',
            f'entries/{purchase.entry.pk}/pay/',
            {
                'amount': '50.00',
                'date': str(timezone.localdate()),
                'reason': '按对账单付款',
                'reconciliation': statement,
            },
        )
        row = self.row()
        self.assertEqual((row['status'], row['paid'], row['closing']), ('confirmed', '50.00', '150.00'))
        payment = Payment.objects.get(entry=purchase.entry)
        self.post(
            'finance',
            f'payments/{payment.pk}/reverse/',
            {'date': str(timezone.localdate()), 'reason': '付错冲销'},
        )
        self.assertEqual(self.row()['status'], 'confirmed')

    def test_project_manager_sees_only_own_projects_but_the_shared_status(self):
        self.received()
        hidden = self.active_project()
        self.received(hidden, '1')
        type(hidden).objects.filter(pk=hidden.pk).update(manager=self.users['admin'])
        hidden.members.clear()
        self.check()
        mine = self.row('manager')
        self.assertEqual(self.row()['received'], '300.00')
        self.assertEqual((mine['received'], mine['status']), ('200.00', 'confirmed'))

    def test_upgrade_marks_months_confirmed_before_this_version(self):
        self.received()
        self.confirm()
        SupplierStatement._base_manager.all()._raw_delete('default')
        self.assertEqual(self.row()['status'], 'pending')
        migration = importlib.import_module('apps.business.migrations.0060_backfill_supplier_statements')
        migration.backfill(apps, None)
        self.assertEqual(self.row()['status'], 'confirmed')
        # 生成的付款授权已全部作废的不补。
        SupplierStatement._base_manager.all()._raw_delete('default')
        Reconciliation._base_manager.update(status='void', void_reason='重做')
        migration.backfill(apps, None)
        self.assertEqual(self.row()['status'], 'pending')

    def test_month_is_validated(self):
        for month in ('', '2026-13', '2999-01'):
            response = self.clients['finance'].get('/api/business/' + PATH, {'month': month})
            self.assertEqual(response.status_code, 400, month)
        self.assertEqual(monthly.STATEMENT_LABELS['pending'], '未对账')
