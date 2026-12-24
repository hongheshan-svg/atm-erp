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

    def check(self, row=None, status=200, role='purchaser', **extra):
        row = row or self.row()
        data = {
            'supplier': row['supplier'],
            'month': self.month,
            'expected_snapshot': row['check_hash'],
            'reason': '供应商次月开票',
            **extra,
        }
        return self.post(role, PATH + 'check/', data, status=status)

    def bill(self, amount, number='HB-1', **extra):
        data = {
            'direction': 'input',
            'invoice_date': str(timezone.localdate()),
            'invoice_number': number,
            'amount': amount,
        }
        return self.post('finance', 'invoices/', {**data, 'partner': self.supplier.pk, **extra}, status=201)['id']

    def link(self, invoice, *parts, status=200, role='finance'):
        parts = [{'purchase': order.pk, 'amount': amount} for order, amount in parts]
        data = {'links': [{'invoice': invoice, 'allocations': parts}]}
        return self.post(role, 'invoices/match/', data, status=status)

    def test_one_invoice_is_shared_by_several_purchase_orders(self):
        from apps.business.models import Invoice, InvoiceAllocation

        first, second = self.received(), self.received(self.active_project())
        invoice = self.bill('400.00', purchase=first.pk)
        options = self.get('finance', f'invoices/{invoice}/purchases/')['results']
        self.assertEqual({row['id']: (row['uninvoiced'], row['linked']) for row in options},
                         {first.pk: ('500.00', True), second.pk: ('500.00', False)})  # fmt: skip
        self.get('purchaser', f'invoices/{invoice}/purchases/', status=403)
        parts = (first, '150.00'), (second, '250.00')
        self.link(invoice, *parts, status=403, role='purchaser')
        self.link(invoice, (first, '400.00'), status=400)
        self.link(invoice, (first, '150.00'), (second, '249.99'), status=400)
        self.link(invoice, (first, '150.00'), (first, '250.00'), status=400)
        draft = self.purchase(self.project, approve=False, over_bom_reason='测试')
        self.link(invoice, (first, '150.00'), (draft, '250.00'), status=409)
        foreign = self.received(self.active_project())
        other = Partner.objects.create(code='SUP-X', name='另一家', kind='supplier')
        type(foreign).objects.filter(pk=foreign.pk).update(supplier=other)
        self.link(invoice, (first, '150.00'), (foreign, '250.00'), status=409)
        self.assertEqual(Invoice.objects.get().purchase, first)

        self.link(invoice, *parts)
        row = Invoice.objects.get()
        self.assertEqual((row.purchase, row.entry, row.project), (None, None, None))
        self.assertEqual(monthly.invoiced_totals([first.pk, second.pk]), {first.pk: 150, second.pk: 250})
        listed = self.get('finance', 'invoices/', {'purchase': second.pk})['results'][0]
        self.assertEqual(listed['purchase_code'], f'{first.code}、{second.code}')
        # 分配记录不能改；作废后额度放回，可以重新登记。
        self.link(invoice, *parts, status=409)
        self.post('finance', f'invoices/{invoice}/void/', {'reason': '分错了'})
        self.assertEqual(monthly.invoiced_totals([first.pk, second.pk]), {})
        self.link(self.bill('400.00'), (first, '200.00'), (second, '200.00'))
        self.assertEqual(InvoiceAllocation.objects.filter(invoice__void_reason='').count(), 2)

    def test_note_naming_every_order_with_equal_total_is_suggested(self):
        first, second = self.received(), self.received(self.active_project())
        named = self.bill('1000.00', note=f'{first.code} {second.code}')
        self.bill('900.00', 'HB-2', note=f'{first.code} {second.code}')
        found = self.get('finance', 'invoices/match/')
        [row] = found['results']
        self.assertEqual((row['invoice'], len(found['unmatched'])), (named, 1))
        self.post('finance', 'invoices/match/', {'links': [{'invoice': named, 'allocations': row['allocations']}]})
        self.assertEqual(monthly.invoiced_totals([first.pk, second.pk]), {first.pk: 500, second.pk: 500})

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

    def test_only_purchasing_checks_and_unchecks_with_a_reason(self):
        self.received()
        row = self.row()
        for role in ('finance', 'manager', 'warehouse'):
            self.check(row, status=403, role=role)
        self.check(row)
        data = {'supplier': self.supplier.pk, 'month': self.month}
        self.post('purchaser', PATH + 'uncheck/', data, status=400)
        self.post('finance', PATH + 'uncheck/', {**data, 'reason': '点错'}, status=403)
        self.post('purchaser', PATH + 'uncheck/', {**data, 'reason': '点错'})
        self.assertEqual(self.row()['status'], 'pending')
        self.post('purchaser', PATH + 'uncheck/', {**data, 'reason': '再撤'}, status=409)

    def invoice(self, purchase, amount, number='INV-1'):
        return self.post(
            'finance',
            'invoices/',
            {
                'direction': 'input',
                'invoice_number': number,
                'invoice_date': str(timezone.localdate()),
                'amount': amount,
                'purchase': purchase.pk,
            },
            status=201,
        )

    def test_missing_invoices_need_an_explanation(self):
        purchase = self.received()
        row = self.row()
        self.assertEqual((row['invoiced'], row['uninvoiced']), ('0.00', '200.00'))
        self.assertIn('reason', self.check(row, status=400, reason=''))
        self.invoice(purchase, '120.00')
        # 发票登记后页面上的数据已过期，须刷新再对账。
        self.check(row, status=409)
        self.check(status=400, reason='')
        self.check(reason='余款次月开票')
        row = self.row('finance')
        self.assertEqual((row['status'], row['check_reason']), ('confirmed', '余款次月开票'))
        self.assertEqual((row['uninvoiced'], row['checked_uninvoiced']), ('80.00', '80.00'))
        # 补齐发票不算变动；发票齐全时不必写说明。
        self.invoice(purchase, '80.00', 'INV-2')
        self.assertEqual(self.row()['status'], 'confirmed')
        self.check(reason='')
        self.assertEqual(self.row()['uninvoiced'], '0.00')

    def test_voided_invoice_after_check_blocks_confirmation(self):
        purchase = self.received()
        invoice = self.invoice(purchase, '200.00')
        self.check(reason='')
        self.post('finance', f'invoices/{invoice["id"]}/void/', {'reason': '供应商重开'})
        self.assertEqual(self.row()['status'], 'changed')
        self.confirm(status=409)
        self.invoice(purchase, '200.00', 'INV-3')
        self.assertEqual(self.row()['status'], 'confirmed')
        self.confirm()

    def test_goods_received_after_the_month_do_not_count_as_uninvoiced(self):
        self.received()
        last_month = str(timezone.localdate().replace(day=1) - timedelta(days=1))[:7]
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE {StockMove._meta.db_table} SET received_date = %s', [f'{last_month}-15'])
        self.received(quantity='1')
        report = self.get('finance', PATH, {'supplier': self.supplier.pk, 'month': last_month})
        self.assertEqual(report['totals']['uninvoiced'], '200.00')
        self.assertEqual(self.get('finance', PATH, {'month': last_month})['rows'][0]['uninvoiced'], '200.00')
        self.assertEqual(self.row()['uninvoiced'], '300.00')

    def test_finance_confirms_only_after_purchasing_has_checked(self):
        purchase = self.received()
        self.confirm(status=409)
        single = {
            'entry': purchase.entry.pk,
            'kind': 'settlement',
            'settlement_month': self.month,
            'counterparty_balance': '200.00',
            'approved_amount': '200.00',
        }
        self.post('finance', 'reconciliations/', single, status=409)
        self.assertFalse(Reconciliation.objects.exists())
        self.check()
        self.receive(purchase, '1')
        self.confirm(status=409)
        self.check()
        statement = self.confirm()['reconciliations'][0]
        # 财务已生成付款依据后，须先作废才能撤销对账。
        undo = {'supplier': self.supplier.pk, 'month': self.month, 'reason': '供应商账单有误'}
        self.post('purchaser', PATH + 'uncheck/', undo, status=409)
        self.post('finance', f'reconciliations/{statement}/void/', {'reason': '供应商账单有误'})
        self.post('purchaser', PATH + 'uncheck/', undo)
        self.confirm(status=409)

    def single(self, purchase, **extra):
        return {
            'entry': purchase.entry.pk,
            'kind': 'settlement',
            'counterparty_balance': str(purchase.entry.amount),
            'approved_amount': '200.00',
            **extra,
        }

    def test_monthly_terms_cannot_be_settled_one_by_one_around_purchasing(self):
        purchase = self.received()
        # 升级前留下的单张草稿也不能再确认。
        draft = self.post('finance', 'reconciliations/', self.single(purchase), status=201)
        type(purchase).objects.filter(pk=purchase.pk).update(payment_term='month30')
        self.post('finance', f'reconciliations/{draft["id"]}/confirm/', {}, status=409)
        self.check()
        rejected = self.post('finance', 'reconciliations/', self.single(purchase), status=409)
        self.assertIn('供应商月度对账', str(rejected))
        self.assertTrue(self.get('finance', f'entries/{purchase.entry.pk}/')['monthly_settled'])
        # 预付款核准不受影响；财务仍可按采购完成的对账确认并付款。
        self.post('finance', 'reconciliations/', self.single(purchase, kind='prepayment', basis='合同预付'), status=201)
        statement = self.confirm()['reconciliations'][0]
        pay = {'amount': '200.00', 'date': str(timezone.localdate()), 'reason': '月结付款', 'reconciliation': statement}
        self.post('finance', f'entries/{purchase.entry.pk}/pay/', pay)

    def test_cash_and_fixed_date_purchases_are_still_settled_one_by_one(self):
        for term in ('cash', 'manual'):
            purchase = self.received()
            type(purchase).objects.filter(pk=purchase.pk).update(payment_term=term)
            self.assertFalse(self.get('finance', f'entries/{purchase.entry.pk}/')['monthly_settled'])
            draft = self.post('finance', 'reconciliations/', self.single(purchase), status=201)
            self.post('finance', f'reconciliations/{draft["id"]}/confirm/', {})

    def test_draft_for_the_month_needs_the_check_to_still_stand(self):
        purchase = self.received()
        self.check()
        data = self.single(purchase, settlement_month=self.month, counterparty_balance='200.00')
        draft = self.post('finance', 'reconciliations/', data, status=201)
        undo = {'supplier': self.supplier.pk, 'month': self.month, 'reason': '供应商账单有误'}
        self.post('purchaser', PATH + 'uncheck/', undo)
        self.post('finance', f'reconciliations/{draft["id"]}/confirm/', {}, status=409)
        self.check()
        self.post('finance', f'reconciliations/{draft["id"]}/confirm/', {})

    def test_marks_from_earlier_versions_stay_valid(self):
        self.received()
        self.check()
        SupplierStatement._base_manager.update(uninvoiced=None)
        row = self.row()
        self.assertEqual((row['status'], row['checked_uninvoiced']), ('confirmed', None))
        self.confirm()

    def confirm(self, status=200):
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
            status=status,
        )

    def test_review_suffix_then_one_invoice_and_one_transfer_for_two_projects(self):
        from apps.business.models import BankMatch, Invoice, InvoiceAllocation

        first, second = self.received(), self.received(self.active_project(), '3')
        second.code = first.code + '-1'
        second.save(update_fields=['code'])
        path = 'purchases/original-po/'
        self.get('warehouse', path, status=403)
        self.assertEqual(self.get('purchaser', path)['rows'][0]['code'], second.code)
        item = {'id': second.pk, 'original_po': first.code, 'supplier': self.supplier.pk}
        payload = {'items': [item], 'reason': '已核对原始合同'}
        self.post('purchaser', path, {**payload, 'items': [item, item]}, status=409)
        first.refresh_from_db()
        self.assertEqual(first.source_po, '')
        self.post('purchaser', path, payload)
        self.assertFalse(self.get('purchaser', path)['rows'])
        self.assertEqual(StockMove.objects.filter(kind='receipt').count(), 2)
        params = {'supplier': self.supplier.pk, 'month': self.month}
        report = self.get('finance', PATH, params)
        self.assertEqual(report['po_totals'][0]['received'], '500.00')
        self.post('purchaser', f'purchases/{first.pk}/contract-info/', {'code': 'RENAMED'}, status=400)
        from apps.business.services.invoice_matching import Matcher

        self.assertIsNone(Matcher().find('input', self.supplier, first.code, Decimal('500')))
        self.post(
            'finance',
            'invoices/',
            {
                'purchase': first.pk,
                'amount': '500',
                'direction': 'input',
                'invoice_number': 'MISDIRECTED',
                'invoice_date': str(timezone.localdate()),
            },
            status=409,
        )
        today = str(timezone.localdate())
        bill = {
            'direction': 'input',
            'invoice_date': today,
            'invoice_number': 'INV-PO',
            'amount': '500.00',
            'partner': self.supplier.pk,
            'original_po': first.code,
            'allocations': [{'entry': first.entry.pk, 'amount': '200'}, {'entry': second.entry.pk, 'amount': '300'}],
        }
        self.post('finance', 'invoices/', {**bill, 'amount': '400'}, status=400)
        self.post('finance', 'invoices/', {**bill, 'original_po': 'WRONG'}, status=409)
        self.assertFalse(Invoice.objects.exists())
        inv = self.post('finance', 'invoices/', bill, status=201)
        self.assertEqual(len(inv['allocations']), 2)
        from apps.business.services.four_flow import project_four_flow

        # 两个项目均可见时能按任一项目查到同一张票，移出其中一个项目后只能看本项目分摊。
        for project in (first.project, second.project):
            self.assertEqual(self.get('manager', 'invoices/', {'project': project.pk})['count'], 1)
        second.project.manager = self.users['general_manager']
        second.project.save(update_fields=['manager'])
        self.assertEqual(self.get('manager', 'invoices/', {'search': first.code})['count'], 0)
        self.assertEqual(self.get('purchaser', 'invoices/', {'project': second.project_id})['count'], 1)
        self.assertEqual(
            project_four_flow(self.users['manager'], first.project)['purchase']['invoiced_amount'], '200.00'
        )
        self.assertEqual(InvoiceAllocation.objects.count(), 2)
        for order, expected in [(first, '200.00'), (second, '300.00')]:
            facts = project_four_flow(self.users['finance'], order.project)['purchase']
            self.assertEqual(facts['invoiced_amount'], expected)
            self.assertEqual(StockMove.objects.get(project=order.project, kind='receipt').value, Decimal(expected))
        self.assertEqual(self.get('finance', 'invoices/', {'search': first.code})['count'], 1)
        self.post('finance', 'invoices/', {**bill, 'invoice_number': 'MORE'}, status=409)
        self.assertEqual(self.row()['uninvoiced'], '0.00')
        self.post('finance', f'invoices/{inv["id"]}/void/', {'reason': '供应商重开'})
        self.assertEqual(self.row()['uninvoiced'], '500.00')
        self.post('finance', 'invoices/', bill, status=201)
        self.check()
        ids = self.confirm()['reconciliations']
        self.assertEqual(len(ids), 2)
        bank = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '-500',
                'date': today,
                'account': '基本户',
                'reference': 'PAY-01',
                'counterparty': self.supplier.name,
                'reason': '按原 PO 付款',
            },
            status=201,
        )
        payment = {'original_po': first.code, 'items': [{'reconciliation': pk} for pk in ids]}
        url = f'bank-records/{bank["id"]}/batch-match/'
        self.post('finance', url, {**payment, 'original_po': 'WRONG'}, status=409)
        self.assertFalse(Payment.objects.exists())
        self.post('finance', url, payment)
        self.assertEqual(BankMatch.objects.filter(bank_id=bank['id']).count(), 2)
        self.assertEqual(self.get('finance', PATH, params)['po_totals'][0]['closing'], '0.00')
        self.assertEqual(Payment.objects.get(entry=first.entry).amount, Decimal('200'))
        self.assertEqual(Payment.objects.get(entry=second.entry).amount, Decimal('300'))

    def test_paying_on_the_confirmed_statement_is_not_a_change(self):
        purchase = self.received()
        self.check()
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
        self.check()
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
