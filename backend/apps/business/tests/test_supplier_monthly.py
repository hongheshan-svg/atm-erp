import importlib
import io
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook

from apps.business.models import Invoice, Partner, Payment, Reconciliation, StockMove, SupplierStatement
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

    def check(self, row=None, status=200, role='purchaser', review=True, **extra):
        row = row or self.row()
        data = {
            'supplier': row['supplier'],
            'month': self.month,
            'expected_snapshot': row['check_hash'],
            'reason': '供应商次月开票',
            **extra,
        }
        res = self.post(role, PATH + 'check/', data, status=status)
        if status == 200 and role != 'purchase_manager' and review:
            return self.post(
                'purchase_manager',
                PATH + 'review/',
                {
                    'review_token': res['review_token'],
                    'supplier': row['supplier'],
                    'month': data['month'],
                    **({'kind': data['kind']} if 'kind' in data else {}),
                    'expected_snapshot': row['check_hash'],
                    'reason': '采购经理复核通过',
                },
            )
        return res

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

    def shares(self, *orders):
        found = monthly.invoiced_totals([order.pk for order in orders])
        return [int(found.get(order.pk, 0)) for order in orders]

    def test_note_naming_every_order_with_equal_total_is_linked(self):
        first, second = self.received(), self.received(self.active_project())
        self.bill('900.00', 'HB-2', note=f'{first.code} {second.code}')
        self.assertEqual(self.shares(first, second), [0, 0])
        self.bill('1000.00', note=f'{first.code} {second.code}')
        self.assertEqual(self.shares(first, second), [500, 500])

    def test_invoice_for_the_confirmed_amount_is_shared_by_its_orders(self):
        first, second = self.received(), self.received(self.active_project(), '3')
        self.check(reason='')
        self.bill('500.00')
        self.assertEqual(self.shares(first, second), [200, 300])
        row = self.row()
        self.assertEqual((row['status'], row['uninvoiced'], row['checked_uninvoiced']), ('confirmed', '0.00', '500.00'))
        self.assertFalse(self.get('finance', 'invoices/match/')['unmatched'])

    def test_invoices_in_parts_never_exceed_the_confirmed_amount(self):
        first, second = self.received(), self.received(self.active_project(), '3')
        self.check()
        self.bill('250.00')
        self.assertEqual(self.shares(first, second), [200, 50])
        # 超过已对账金额的、备注写了别的单号的不硬挂，留给人。
        self.bill('260.00', 'HB-2')
        self.bill('100.00', 'HB-3', note='PO-99999999')
        self.assertEqual(self.shares(first, second), [200, 50])
        waiting = self.get('finance', 'invoices/match/')['unmatched']
        self.assertEqual(len(waiting), 2)
        self.assertIn('大于已对账未开票金额 250.00', waiting[0]['reason'])
        self.bill('250.00', 'HB-4')
        self.assertEqual(self.shares(first, second), [200, 300])

    def test_invoice_waits_for_the_check_when_terms_are_monthly(self):
        first, second = self.received(), self.received(self.active_project(), '3')
        type(first).objects.update(payment_term='month30')
        # 对账前先到的发票照常登记，但备注写了单号也不关联。
        self.bill('200.00', note=first.code)
        self.bill('300.00', 'HB-2')
        [row, _] = self.get('finance', 'invoices/match/')['unmatched']
        self.assertIn('还没有和这家供应商对账', row['reason'])
        self.assertEqual(self.shares(first, second), [0, 0])
        result = self.check()
        self.assertEqual((result['linked'], result['to_invoice']), (2, '0.00'))
        self.assertEqual(self.shares(first, second), [200, 300])

    def test_foreign_po_never_matches_by_equal_amount_even_after_review(self):
        purchase = self.received()
        self.bill('500.00', 'WRONG1', note='PO-99999999')
        self.check()
        self.bill('200.00', 'WRONG2', note=f'{purchase.code}、PO-99999999')
        self.assertEqual(self.shares(purchase), [0])
        report = self.get('finance', 'invoices/match/')
        self.assertFalse(report['results'])
        self.assertTrue(all('单号' in row['reason'] for row in report['unmatched']))

    def test_review_may_only_link_waiting_invoices_for_its_selected_orders(self):
        first, other = self.received(), self.received(self.active_project(), '3')
        for purchase, amount in [(first, 200), (other, 300)]:
            Invoice.objects.create(
                direction='input',
                invoice_number=f'WAIT-{purchase.pk}',
                partner=self.supplier,
                invoice_date=timezone.localdate(),
                amount=amount,
                note=purchase.code,
            )
        params = {'supplier': self.supplier.pk, 'month': self.month}
        report = self.get('purchaser', PATH, params)
        sent = self.post(
            'purchaser',
            PATH + 'check/',
            {**params, 'purchases': [first.pk], 'expected_snapshot': report['snapshot_hash']},
        )
        result = self.post('purchase_manager', PATH + 'review/', {**params, 'review_token': sent['review_token']})
        self.assertEqual(result['linked'], 1)
        self.assertEqual(self.shares(first, other), [200, 0])
        self.assertEqual(Invoice.objects.count(), 2)
        self.assertFalse(Payment.objects.exists())

    def test_period_invoice_uses_reviews_for_every_project_and_rechecks_before_shared_link(self):
        from apps.business.services import invoice_ai, invoices
        from apps.business.services.chat import reconcile
        from apps.core import ai

        first, other = self.received(), self.received(self.active_project(), '3')
        params = {'supplier': self.supplier.pk, 'month': self.month}
        label = self.month.replace('-', '年') + '月份货款'
        pk = self.bill('500.00', note=label)

        def submit(order):
            report = self.get('purchaser', PATH, params)
            sent = self.post(
                'purchaser',
                PATH + 'check/',
                {**params, 'purchases': [order.pk], 'expected_snapshot': report['snapshot_hash']},
            )
            return {**params, 'review_token': sent['review_token'], 'reason': '核对本批'}

        self.post('purchase_manager', PATH + 'review/', submit(first))
        self.assertFalse(self.get('finance', 'invoices/match/')['results'])
        next_batch = submit(other)
        with patch.object(ai, 'ask') as model:
            before = invoice_ai.analyze(self.users['finance'], {'use_ai': True})
            self.assertFalse(before['results'])
            self.assertEqual(before['unmatched'][0]['category'], '采购账期待核')
            self.post('purchase_manager', PATH + 'review/', next_batch)
            self.assertEqual(self.shares(first, other), [0, 0])
            report = self.get('finance', 'invoices/match/')
            self.assertEqual(len(report['results']), 1, report)
            row = report['results'][0]
            self.assertEqual((row['invoice'], row['billing_month']), (pk, self.month))
            self.assertEqual([a['amount'] for a in row['allocations']], ['200.00', '300.00'])
            hit = invoice_ai.analyze(self.users['finance'], {'use_ai': True})['results'][0]
            self.assertIn(self.month, hit['basis'])
            self.assertEqual(hit['allocations'], row['allocations'])
            self.assertIn('按月匹配 1 张', reconcile.spoken_invoices(self.users['finance'], '发票查账期'))
            self.assertNotIn('HB-1', reconcile.spoken_invoices(self.users['manager'], '发票查账期'))
            model.assert_not_called()
        self.receive(other, '1')
        self.post(
            'finance', 'invoices/match/', {'links': [invoices.suggested_link(row)], 'only_unlinked': True}, status=409
        )
        self.assertFalse(self.get('finance', 'invoices/match/')['results'])
        self.assertEqual(self.shares(first, other), [0, 0])

    def test_explicit_period_resolves_equal_amounts_and_holds_incomplete_or_foreign_periods(self):
        from apps.business.services import invoices

        old = self.received()
        last = str(timezone.localdate().replace(day=1) - timedelta(days=1))[:7]
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE {StockMove._meta.db_table} SET received_date = %s', [f'{last}-15'])
        self.check(self.get('purchaser', PATH, {'month': last})['rows'][0], month=last)
        current = self.received(self.active_project())
        self.check()
        for n, label in enumerate(
            ['9月货款', '8月和9月货款', '2001年9月', '2098年1月货款', '2026年13月货款', f'{last}货款']
        ):
            self.bill('200.00', f'PERIOD-{n}', note=label)
        self.assertEqual(self.shares(old, current), [0, 0])
        report = self.get('finance', 'invoices/match/')
        self.assertEqual(len(report['results']), 1, report)
        self.assertEqual(report['results'][0]['target'], old.pk)
        self.assertEqual(len(report['unmatched']), 5)
        self.assertTrue(all(r['category'] == '采购账期待核' for r in report['unmatched']))
        link = invoices.suggested_link(report['results'][0])
        self.post('finance', 'invoices/match/', {'links': [link], 'only_unlinked': True})
        self.assertEqual(self.shares(old, current), [200, 0])

    def test_period_matching_does_not_use_legacy_review_or_cumulative_uninvoiced_as_monthly_net(self):
        from apps.business.services import invoices

        order = self.received()
        self.check()
        label = self.month.replace('-', '年') + '月'
        self.bill('200.00', note=label)
        row = self.get('finance', 'invoices/match/')['results'][0]
        active = SupplierStatement.objects.filter(supplier=self.supplier, void_reason='')
        active.update(uninvoiced=Decimal('123'))
        self.assertIn('未收票额', self.get('finance', 'invoices/match/')['unmatched'][0]['reason'])
        active.update(uninvoiced=Decimal('200'), reviewed_by=None)
        self.assertIn('复核记录', self.get('finance', 'invoices/match/')['unmatched'][0]['reason'])
        self.post(
            'finance', 'invoices/match/', {'links': [invoices.suggested_link(row)], 'only_unlinked': True}, status=409
        )
        self.assertEqual(self.shares(order), [0])
        self.assertFalse(Payment.objects.exists())

    def test_equal_months_with_different_pos_need_a_reference(self):
        old = self.received()
        last = str(timezone.localdate().replace(day=1) - timedelta(days=1))[:7]
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE {StockMove._meta.db_table} SET received_date = %s', [f'{last}-15'])
        new = self.received(self.active_project())
        self.check(self.get('purchaser', PATH, {'month': last})['rows'][0], month=last)
        self.check()
        self.bill('200.00')
        self.assertEqual(self.shares(old, new), [0, 0])
        self.bill('200.00', 'EXPLICIT', note=new.code)
        self.assertEqual(self.shares(old, new), [0, 200])

    def test_each_month_is_matched_by_its_own_amount(self):
        old = self.received()
        last_month = str(timezone.localdate().replace(day=1) - timedelta(days=1))[:7]
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE {StockMove._meta.db_table} SET received_date = %s', [f'{last_month}-15'])
        new = self.received(self.active_project(), '3')
        rows = self.get('purchaser', PATH, {'month': last_month})['rows']
        self.check(rows[0], month=last_month)
        self.assertEqual(monthly.confirmed_uninvoiced(self.supplier.pk), [(last_month, {old.pk: 200})])
        self.check()
        self.bill('300.00')
        self.assertEqual(self.shares(old, new), [0, 300])
        self.bill('200.00', 'HB-2')
        self.assertEqual(self.shares(old, new), [200, 300])

    def test_changed_statement_gives_no_amount_to_invoice(self):
        purchase = self.received()
        self.check()
        self.receive(purchase, '1')
        self.assertEqual(monthly.confirmed_uninvoiced(self.supplier.pk), [])

    def test_confirmation_waits_for_the_invoice_when_the_rule_blocks(self):
        from apps.business.services import procurement_rules

        self.received()
        self.check()
        rules = {**procurement_rules.rules(), 'invoice_match': 'block', 'invoice_tolerance': '0'}
        with patch.object(procurement_rules, 'rules', return_value=rules):
            self.assertIn('发票还没到', str(self.confirm(status=409)))
            self.bill('200.00')
            self.assertEqual(len(self.confirm()['reconciliations']), 1)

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

    def test_selected_print_and_exports_share_totals_and_details(self):
        first, other, last = self.received(), self.received(self.active_project(), '3'), self.received(quantity='1')
        type(other).objects.filter(pk=other.pk).update(source_po=first.code)
        params = {'supplier': self.supplier.pk, 'month': self.month, 'purchases': f'{first.pk},{last.pk}'}
        report = self.get('finance', PATH, params)
        self.assertEqual({row['code'] for row in report['rows']}, {first.code, last.code})
        self.assertEqual(report['totals']['closing'], '300.00')
        self.assertEqual(report['totals']['uninvoiced'], '300.00')
        self.assertEqual(report['po_totals'], [])
        details = self.get('purchaser', PATH, {**params, 'detail': 1})['details']
        self.assertEqual({row['po_code'] for row in details}, {first.code, last.code})
        for detail in (0, 1):
            response = self.clients['finance'].get(
                '/api/business/' + PATH, {**params, 'file_format': 'xlsx', 'detail': detail}
            )
            self.assertEqual(response.status_code, 200)
            book = load_workbook(io.BytesIO(response.content))
            rows = list(book.active.values)
            self.assertEqual({row[5] for row in rows[1:-1]}, {first.code, last.code})
            self.assertEqual(rows[-1][5], '所选 2 单')
            self.assertEqual(rows[-1][10], 300)
            if detail:
                self.assertEqual({row[2] for row in list(book['收退货明细'].values)[1:]}, {first.code, last.code})
        csv = (
            self.clients['finance']
            .get('/api/business/' + PATH, {**params, 'file_format': 'csv'})
            .content.decode('utf-8-sig')
        )
        self.assertIn('所选 2 单', csv)
        self.assertNotIn(other.code, csv)
        self.assertEqual(self.overview(supplier=self.supplier.pk)['totals']['closing'], '600.00')
        self.assertFalse(SupplierStatement.objects.exists() or Reconciliation.objects.exists())

    def test_output_cannot_fall_back_to_full_month_or_include_hidden_orders(self):
        first = self.received()
        hidden = self.active_project()
        other = self.received(hidden)
        type(hidden).objects.filter(pk=hidden.pk).update(manager=self.users['admin'])
        hidden.members.clear()
        params = {'supplier': self.supplier.pk, 'month': self.month, 'file_format': 'xlsx'}
        for value in ('', '0', '1,', 'NaN', ['1', '2']):
            self.get('finance', PATH, {**params, 'purchases': value}, status=400)
        self.get('finance', PATH, {'month': self.month, 'purchases': first.pk}, status=400)
        self.get('finance', PATH, {**params, 'purchases[]': first.pk}, status=400)
        self.get('finance', PATH, {**params, 'purchases': f'{first.pk},{first.pk}'}, status=409)
        self.get('manager', PATH, {**params, 'purchases': f'{first.pk},{other.pk}'}, status=409)
        self.get('warehouse', PATH, {**params, 'purchases': first.pk}, status=403)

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
        for role in ('finance', 'manager', 'warehouse', 'admin'):
            self.check(row, status=403, role=role)
        # 采购员提交后进入待采购经理复核，尚未复核前采购员可自行撤销；复核后仅采购经理可撤销。
        self.check(row, review=False)
        self.assertEqual(self.row()['status'], 'pending_review')
        data = {'supplier': self.supplier.pk, 'month': self.month}
        self.post('purchaser', PATH + 'uncheck/', data, status=400)
        self.post('finance', PATH + 'uncheck/', {**data, 'reason': '点错'}, status=403)
        self.post('purchaser', PATH + 'uncheck/', {**data, 'reason': '点错'})
        self.assertEqual(self.row()['status'], 'pending')
        self.post('purchaser', PATH + 'uncheck/', {**data, 'reason': '再撤'}, status=409)
        self.check(row)
        self.post('purchaser', PATH + 'uncheck/', {**data, 'reason': '已复核后采购员不可撤'}, status=403)
        self.post('purchase_manager', PATH + 'uncheck/', {**data, 'reason': '采购经理撤销'})
        self.assertEqual(self.row()['status'], 'pending')

    def test_monthly_statement_requires_purchase_manager_review_before_finance(self):
        purchase = self.received()
        type(purchase).objects.update(payment_term='month30')
        self.bill('200.00', note=purchase.code)
        row = self.row()
        submitted = self.check(row, review=False)
        self.assertTrue(submitted['needs_pm_review'])
        self.assertTrue(self.row('purchase_manager')['can_review'])
        self.assertFalse(self.row('purchaser')['can_review'])
        self.assertEqual(submitted['linked'], 0)
        self.assertEqual(self.row()['status'], 'pending_review')
        # 待采购经理复核期间财务不能确认，先到发票也不自动关联。
        self.confirm(status=409)
        self.assertEqual(self.shares(purchase), [0])
        # 纯管理员和采购员不能复核或退回。
        for bad_role in ('admin', 'purchaser', 'finance', 'manager'):
            self.post(bad_role, PATH + 'review/', {'supplier': self.supplier.pk, 'month': self.month}, status=403)
            self.post(
                bad_role,
                PATH + 'reject/',
                {'supplier': self.supplier.pk, 'month': self.month, 'reason': '越权'},
                status=403,
            )
        # 采购经理退回后进入 rejected，采购重新提交后由采购经理复核通过，自动关联先到发票并开放财务确认。
        self.post(
            'purchase_manager',
            PATH + 'reject/',
            {
                'review_token': self.row()['review_token'],
                'supplier': self.supplier.pk,
                'month': self.month,
                'reason': '单价差异请重核',
            },
        )
        rejected_row = self.row()
        self.assertEqual(rejected_row['status'], 'rejected')
        self.assertEqual(rejected_row['review_note'], '单价差异请重核')
        self.confirm(status=409)
        self.check(rejected_row, review=False)
        reviewed = self.post(
            'purchase_manager',
            PATH + 'review/',
            {
                'review_token': self.row()['review_token'],
                'supplier': self.supplier.pk,
                'month': self.month,
                'expected_snapshot': row['check_hash'],
            },
        )
        self.assertEqual(reviewed['linked'], 1)
        self.assertEqual(self.shares(purchase), [200])
        self.assertEqual(self.row()['status'], 'confirmed')
        self.assertEqual(len(self.confirm()['reconciliations']), 1)

        # 采购经理本人发起月度对账直接视为已过采购经理复核节点。
        second = self.received(self.active_project(), '1')
        pm_res = self.check(role='purchase_manager')
        self.assertFalse(pm_res['needs_pm_review'])
        self.assertEqual(self.row()['status'], 'confirmed')
        self.assertTrue(second.pk)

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

    def test_amount_is_checked_before_any_invoice(self):
        purchase = self.received()
        row = self.row()
        self.assertEqual((row['invoiced'], row['uninvoiced']), ('0.00', '200.00'))
        # 不用等发票，也不用写原因；对账期间登记发票不影响核对的金额。
        self.invoice(purchase, '120.00')
        self.assertEqual(self.check(row, reason='')['to_invoice'], '80.00')
        self.invoice(purchase, '80.00', 'INV-2')
        self.assertEqual((self.row()['status'], self.row()['uninvoiced']), ('confirmed', '0.00'))

    def test_voided_invoice_does_not_undo_the_checked_amount(self):
        purchase = self.received()
        invoice = self.invoice(purchase, '200.00')
        self.check(reason='')
        self.post('finance', f'invoices/{invoice["id"]}/void/', {'reason': '供应商重开'})
        self.assertEqual((self.row()['status'], self.row()['uninvoiced']), ('confirmed', '200.00'))
        self.bill('200.00', 'INV-3')
        self.assertEqual(self.shares(purchase), [200])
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

    def test_review_targets_only_new_batch_and_preserves_previous_approval(self):
        a, b = self.received(), self.received(self.active_project(), '3')
        params = {'supplier': self.supplier.pk, 'month': self.month}
        report = self.get('purchaser', PATH, params)

        def submit(po):
            sent = self.post(
                'purchaser',
                PATH + 'check/',
                {**params, 'purchases': [po.pk], 'expected_snapshot': report['snapshot_hash']},
            )
            return {**params, 'review_token': sent['review_token'], 'reason': '核对本批'}

        old = submit(a)
        self.post('purchase_manager', PATH + 'reject/', old)
        current = submit(b)
        for action in ('review/', 'reject/'):
            self.post('purchase_manager', PATH + action, old, status=409)
        self.post('purchase_manager', PATH + 'review/', current)
        next_batch = submit(a)
        self.assertEqual(self.row()['batch_closing'], '200.00')
        for pending in (True, False):
            state = self.get('finance', PATH, params)['statement']
            self.assertEqual(state['checked_purchases'], [b.pk])
            self.assertEqual(monthly.confirmed_uninvoiced(self.supplier.pk), [(self.month, {b.pk: 300})])
            if pending:
                self.post('purchase_manager', PATH + 'reject/', next_batch)
        self.post(
            'finance',
            PATH,
            {
                **params,
                'expected_snapshot': report['snapshot_hash'],
                'purchases': [b.pk],
                'counterparty_balance': '300',
            },
        )
        self.assertEqual(Reconciliation.objects.get().entry_id, b.entry.pk)

    def test_bot_has_no_twenty_batch_cutoff_and_finance_stops_after_confirmation(self):
        from apps.business.models import ChatItem
        from apps.business.services.chat import approvals, items

        self.received()
        self.check(review=False)
        pm, finance = self.users['purchase_manager'], self.users['finance']
        for n in range(21):
            SupplierStatement.objects.create(
                supplier=self.supplier,
                kind='standard',
                month=f'{2020 + n // 12}-{n % 12 + 1:02}',
                review_status='pending_review',
                created_by=self.users['purchaser'],
                reason='历史待复核',
            )
        approvals._offer_pm_monthly(pm)
        approvals._offer_pm_monthly(pm)
        from unittest.mock import Mock

        from apps.business.services.chat import outgoing

        pm.wecom_userid = 'audit-pm'
        pm.save(update_fields=['wecom_userid'])
        bot = Mock()
        outgoing.flush(bot, pm)
        bot.card.assert_called_once()
        self.assertEqual(ChatItem.objects.filter(user=pm, kind='pm_monthly', delivery_status='digest').count(), 22)
        card = ChatItem.objects.get(user=pm, kind='pm_monthly', payload__month=self.month)
        self.assertTrue(items.current(card))
        self.post(
            'purchase_manager',
            PATH + 'review/',
            {'supplier': self.supplier.pk, 'month': self.month, 'review_token': card.payload['review_token']},
        )
        self.assertFalse(items.current(card))
        approvals._offer_monthly(finance, timezone.localtime())
        reminder = ChatItem.objects.get(user=finance, kind='monthly', payload__month=self.month)
        self.assertTrue(items.current(reminder))
        self.confirm()
        self.assertFalse(items.current(reminder))

    def test_resubmission_blocks_a_previously_sure_bank_match_until_review(self):
        from apps.business.models import BankRecord
        from apps.business.services import bank_suggest, monthly_payment, smart_reconcile
        from apps.core.api import Conflict

        order = self.received()
        self.check()
        self.confirm()
        actor = self.users['finance']
        bank = BankRecord.objects.create(
            date=timezone.localdate(),
            amount=Decimal('-200.00'),
            counterparty=self.supplier.name,
            account='622200010001',
            reference='PAID-EARLIER',
            reason='货款',
            created_by=actor,
            updated_by=actor,
        )
        old = bank_suggest.suggest(bank)
        self.assertTrue(old['sure'])
        bank.date -= timedelta(days=1)
        early = bank_suggest.suggest(bank)
        self.assertFalse(early['sure'])
        self.assertIn('早于', early['doubt'])
        bank.refresh_from_db()
        SupplierStatement.objects.filter(void_reason='').update(void_reason='重新对账')
        pending = self.check(review=False)
        blocked = bank_suggest.suggest(bank)
        self.assertFalse(blocked['sure'])
        self.assertIn('复核', blocked['basis'])
        self.assertFalse(smart_reconcile._open_reconciliations(self.supplier))
        self.assertFalse(
            smart_reconcile._build_ai_candidates([{'incoming': False, 'project_id': self.project.pk, 'kind': 'bank'}])[
                'reconciliations'
            ]
        )
        self.assertFalse(monthly_payment.options(actor, self.supplier.pk, self.month)['orders'])
        with self.assertRaisesMessage(Conflict, '复核'):
            bank_suggest.apply(actor, 'obsolete-preview', bank, old, '确认旧建议')
        self.assertFalse(Payment.objects.exists())
        self.post(
            'purchase_manager',
            PATH + 'review/',
            {
                'review_token': pending['review_token'],
                'supplier': self.supplier.pk,
                'month': self.month,
                'expected_snapshot': self.row()['check_hash'],
                'reason': '已核对原始流水',
            },
        )
        fresh = bank_suggest.suggest(bank)
        self.assertTrue(fresh['sure'])
        bank_suggest.apply(actor, 'reviewed-match', bank, fresh, '确认对应原流水')
        self.assertEqual(Payment.objects.get().entry_id, order.entry.pk)
        self.assertFalse(bank_suggest.suggest(BankRecord.objects.get(pk=bank.pk)))

    def test_confirmation_deduplicates_retries_and_legacy_rows(self):
        from apps.business.services import monthly_payment

        self.received()
        self.check()
        first = self.confirm()['reconciliations']
        self.assertEqual(self.confirm()['reused'], first)
        rec = Reconciliation.objects.get()
        rec.pk = None
        rec.code = 'OLD-SECOND'
        rec.save()
        result = monthly_payment.options(self.users['finance'], self.supplier.pk, self.month)
        self.assertEqual((len(result['orders']), result['available'], result['approved']), (1, '200.00', '200.00'))
        self.assertEqual(len(result['blocked']), 1)
        from apps.business.services import data_checks, reconciliation
        from apps.core.api import Conflict

        with self.assertRaises(Conflict):
            reconciliation.authorize_payment(rec.entry, {'reconciliation': rec.pk}, Decimal('10'), False)
        self.assertEqual(data_checks.duplicate_settlements()[0]['amount'], '200.00')
        from apps.business.services import bank_suggest

        found = bank_suggest._settlement([rec.entry], Decimal('200.00'), '同名', False)
        self.assertFalse(found['sure'])
        self.assertIn('重复付款', found['label'])
        self.assertFalse(bank_suggest._settlement([rec.entry], Decimal('400.00'), '同名', False)['sure'])
        self.assertFalse(Payment.objects.exists())

    def test_partial_po_check_batches_gate_invoices_and_settlements(self):
        a, b, c = self.received(), self.received(self.active_project(), '3'), self.received(self.active_project(), '1')
        params = {'supplier': self.supplier.pk, 'month': self.month}
        report = self.get('purchaser', PATH, params)
        first = {**params, 'purchases': [a.pk, b.pk], 'expected_snapshot': report['snapshot_hash']}
        self.post('finance', PATH + 'check/', first, status=403)
        self.post('purchaser', PATH + 'check/', {**first, 'purchases': []}, status=400)
        for bad in ([a.pk, a.pk], [a.pk, 999999]):
            self.post('purchaser', PATH + 'check/', {**first, 'purchases': bad}, status=409)
        self.assertEqual(self.post('purchaser', PATH + 'check/', first)['to_invoice'], '500.00')
        self.assertEqual(self.row()['status'], 'pending_review')
        self.post('purchaser', PATH + 'check/', first, status=409)
        self.post(
            'purchase_manager',
            PATH + 'review/',
            {**params, 'review_token': self.row()['review_token'], 'reason': '复核首批'},
        )
        self.post('purchaser', PATH + 'check/', first, status=409)
        self.assertEqual(self.row()['status'], 'partial')
        self.assertEqual(monthly.confirmed_uninvoiced(self.supplier.pk), [(self.month, {a.pk: 200, b.pk: 300})])
        detail = self.get('finance', PATH, params)
        self.assertEqual(detail['statement']['checked_purchases'], sorted([a.pk, b.pk]))
        self.confirm(status=409)
        self.post('purchase_manager', 'reconciliations/', self.single(c, settlement_month=self.month), status=409)
        self.post('finance', PATH, {**first, 'counterparty_balance': '600'}, status=409)
        self.post('finance', PATH, {**first, 'purchases': [a.pk, c.pk], 'counterparty_balance': '300'}, status=409)
        self.assertFalse(Reconciliation.objects.exists())
        result = self.post('finance', PATH, {**first, 'counterparty_balance': '500'})
        self.assertEqual(len(result['reconciliations']), 2)
        self.assertSetEqual(set(Reconciliation.objects.values_list('entry_id', flat=True)), {a.entry.pk, b.entry.pk})
        second = {**first, 'purchases': [c.pk]}
        self.assertEqual(self.post('purchaser', PATH + 'check/', second)['to_invoice'], '100.00')
        # 新一批仍待复核，前批两个 PO 的依据继续有效，不能把整月都冻结或都放开。
        from apps.business.services import bank_suggest, reconciliation

        self.assertEqual(
            set(reconciliation.active_settlements([a.entry.pk, b.entry.pk, c.entry.pk])),
            {a.entry.pk, b.entry.pk},
        )
        matched = bank_suggest._settlement([a.entry, b.entry, c.entry], Decimal('500'), '同名', False)
        self.assertTrue(matched['sure'])
        self.assertEqual(len(matched['items']), 2)
        self.post(
            'purchase_manager',
            PATH + 'review/',
            {**params, 'review_token': self.row()['review_token'], 'reason': '复核第二批'},
        )
        self.assertEqual(self.row()['status'], 'confirmed')
        self.post('finance', PATH, {**second, 'counterparty_balance': '100'})
        self.assertEqual(Reconciliation.objects.count(), 3)
        self.assertFalse(Payment.objects.exists())

    def test_changed_order_does_not_invalidate_unrelated_po(self):
        a, b = self.received(), self.received(self.active_project())
        params = {'supplier': self.supplier.pk, 'month': self.month}
        detail = self.get('purchaser', PATH, params)
        first = {**params, 'purchases': [a.pk, b.pk], 'expected_snapshot': detail['snapshot_hash']}
        self.post('purchaser', PATH + 'check/', first)
        self.post(
            'purchase_manager',
            PATH + 'review/',
            {**params, 'review_token': self.row()['review_token'], 'reason': '复核'},
        )
        self.receive(a, '1')
        self.post('purchaser', PATH + 'check/', first, status=409)
        report = self.get('finance', PATH, params)
        self.assertEqual(report['statement']['status'], 'changed')
        self.assertEqual(report['statement']['checked_purchases'], [b.pk])
        self.assertEqual(monthly.confirmed_uninvoiced(self.supplier.pk), [(self.month, {b.pk: 200})])
        self.post('purchase_manager', PATH + 'uncheck/', {**params, 'reason': '撤销本月核对'})
        self.assertEqual(self.row()['status'], 'pending')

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
        self.post('finance', 'reconciliations/', single, status=403)
        self.post('purchase_manager', 'reconciliations/', single, status=409)
        self.assertFalse(Reconciliation.objects.exists())
        self.check()
        self.receive(purchase, '1')
        self.confirm(status=409)
        self.check()
        statement = self.confirm()['reconciliations'][0]
        # 财务已生成付款依据后，须先作废才能撤销对账。
        undo = {'supplier': self.supplier.pk, 'month': self.month, 'reason': '供应商账单有误'}
        self.post('purchase_manager', PATH + 'uncheck/', undo, status=409)
        self.post('finance', f'reconciliations/{statement}/void/', {'reason': '供应商账单有误'})
        self.post('purchase_manager', PATH + 'uncheck/', undo)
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
        draft = self.post('purchase_manager', 'reconciliations/', self.single(purchase), status=201)
        type(purchase).objects.filter(pk=purchase.pk).update(payment_term='month30')
        self.post('finance', f'reconciliations/{draft["id"]}/confirm/', {}, status=409)
        self.check()
        rejected = self.post('purchase_manager', 'reconciliations/', self.single(purchase), status=409)
        self.assertIn('供应商月度对账', str(rejected))
        self.assertTrue(self.get('finance', f'entries/{purchase.entry.pk}/')['monthly_settled'])
        # 预付款核准不受影响；财务仍可按采购完成并对采购经理复核通过的对账确认并付款。
        self.post(
            'purchase_manager',
            'reconciliations/',
            self.single(purchase, kind='prepayment', basis='合同预付'),
            status=201,
        )
        statement = self.confirm()['reconciliations'][0]
        pay = {'amount': '200.00', 'date': str(timezone.localdate()), 'reason': '月结付款', 'reconciliation': statement}
        self.post('finance', f'entries/{purchase.entry.pk}/pay/', pay)

    def test_cash_and_fixed_date_purchases_are_still_settled_one_by_one(self):
        for term in ('cash', 'manual'):
            purchase = self.received()
            type(purchase).objects.filter(pk=purchase.pk).update(payment_term=term)
            self.assertFalse(self.get('finance', f'entries/{purchase.entry.pk}/')['monthly_settled'])
            draft = self.post('purchase_manager', 'reconciliations/', self.single(purchase), status=201)
            self.post('finance', f'reconciliations/{draft["id"]}/confirm/', {})

    def test_draft_for_the_month_needs_the_check_to_still_stand(self):
        purchase = self.received()
        self.check()
        data = self.single(purchase, settlement_month=self.month, counterparty_balance='200.00')
        draft = self.post('purchase_manager', 'reconciliations/', data, status=201)
        undo = {'supplier': self.supplier.pk, 'month': self.month, 'reason': '供应商账单有误'}
        self.post('purchase_manager', PATH + 'uncheck/', undo)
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

    def test_prior_approved_statement_carries_forward_when_no_new_activity(self):
        # 1) 三个月前（如 2026-09）有一笔 200 元收货并在当月完成对账复核，之后再无新收退货或付款。
        today_first = timezone.localdate().replace(day=1)
        prev_m2_date = (today_first - timedelta(days=40)).replace(day=15)
        prev_m2 = f'{prev_m2_date:%Y-%m}'
        prev_m1_date = (today_first - timedelta(days=10)).replace(day=15)
        prev_m1 = f'{prev_m1_date:%Y-%m}'

        purchase = self.received()
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE {StockMove._meta.db_table} SET received_date = %s', [prev_m2_date])

        # 未对账前，后续月份均显示未对账。
        self.assertEqual(self.row()['status'], 'pending')

        # 在 prev_m2 完成采购对账并经采购经理复核通过。
        m2_rows = self.get('purchaser', PATH, {'month': prev_m2})['rows']
        self.check(m2_rows[0], month=prev_m2)

        # 2) 后续月份（prev_m1 与本月）无新发生，自动沿用 prev_m2 的已对账状态（总表与明细一致），财务也可直接确认。
        for later_month in (prev_m1, self.month):
            ov_row = self.get('finance', PATH, {'month': later_month})['rows'][0]
            self.assertEqual(
                (ov_row['status'], ov_row['carried_from'], ov_row['active']),
                ('confirmed', prev_m2, False),
            )
            detail = self.get('finance', PATH, {'supplier': self.supplier.pk, 'month': later_month})
            self.assertEqual(
                (detail['statement']['status'], detail['statement']['carried_from']),
                ('confirmed', prev_m2),
            )
        from apps.business.models import ChatItem
        from apps.business.services.chat import approvals

        finance = self.users['finance']
        approvals._offer_monthly(finance, timezone.localtime())
        card = ChatItem.objects.get(user=finance, kind='monthly')
        self.assertEqual(card.payload['month'], self.month)
        # 财务直接在本月确认付款依据时，自动关联前期已复核的对账单。
        confirmed = self.confirm()
        self.assertEqual(len(confirmed['reconciliations']), 1)

        # 3) 若在中间月份（prev_m1）针对已确认对账单部分付款 50 元，本月无新往来仍继续沿用已对账状态（余额 150）。
        rec_id = confirmed['reconciliations'][0]
        self.post(
            'finance',
            f'entries/{purchase.entry.pk}/pay/',
            {'amount': '50.00', 'date': str(prev_m1_date), 'reason': '部分月结付款', 'reconciliation': rec_id},
        )
        paid_later = self.row()
        self.assertEqual(
            (paid_later['status'], paid_later['carried_from'], paid_later['opening'], paid_later['closing']),
            ('confirmed', prev_m2, '150.00', '150.00'),
        )

        # 4) 若在中间月份（prev_m1）补录了一笔新收货且未在 prev_m1 对账，本月必须恢复为未对账（不能误沿用）。
        second = self.received(self.active_project(), '1')
        with connection.cursor() as cursor:
            cursor.execute(
                f'UPDATE {StockMove._meta.db_table} SET received_date = %s WHERE purchase_line_id = %s',
                [prev_m1_date, second.lines.get().pk],
            )
        after_new_receipt = self.row()
        self.assertEqual(after_new_receipt['status'], 'pending')
        self.assertNotIn('carried_from', after_new_receipt)

    def test_paying_confirmed_statement_with_earlier_month_bank_date_is_not_a_change(self):
        # 复现真实场景：4 月到货 200 元并完成 4 月对账与财务确认，财务关联一笔 3 月日期的预付银行支出核销该 4 月对账单。
        # 4 月期初变为 -200、期末 0，但该付款属于 4 月对账单授权付款，4 月对账状态必须保持「已对账」而非「对账后有变动」。
        earlier_date = timezone.localdate().replace(day=1) - timedelta(days=10)
        purchase = self.received()
        self.check()
        statement = self.confirm()['reconciliations'][0]
        self.post(
            'finance',
            f'entries/{purchase.entry.pk}/pay/',
            {
                'amount': '200.00',
                'date': str(earlier_date),
                'reason': '用上月预付银行流水核销本月月结',
                'reconciliation': statement,
            },
        )
        row = self.row()
        self.assertEqual(
            (row['status'], row['opening'], row['received'], row['closing']),
            ('confirmed', '-200.00', '200.00', '0.00'),
        )
        detail = self.get('finance', PATH, {'supplier': self.supplier.pk, 'month': self.month})
        self.assertEqual(detail['statement']['status'], 'confirmed')

        # 冲销该笔早日期授权付款后，仍保持「已对账」。
        payment = Payment.objects.get(entry=purchase.entry)
        self.post(
            'finance',
            f'payments/{payment.pk}/reverse/',
            {'date': str(earlier_date), 'reason': '冲销改绑银行流水'},
        )
        self.assertEqual(self.row()['status'], 'confirmed')

        # 分批勾选 PO 对账后，同样用早日期银行流水核销，该 PO 仍保持在 checked_purchases 中不回退待对账。
        a, b = self.received(self.active_project(), '1'), self.received(self.active_project(), '1')
        other_supplier = Partner.objects.create(code='SUP-EARLY', name='早付测试供应商', kind='supplier')
        type(a).objects.filter(pk=a.pk).update(supplier=other_supplier)
        type(b).objects.filter(pk=b.pk).update(supplier=other_supplier)
        params = {'supplier': other_supplier.pk, 'month': self.month}
        rep = self.get('purchaser', PATH, params)
        self.post(
            'purchase_manager',
            PATH + 'check/',
            {**params, 'purchases': [a.pk], 'expected_snapshot': rep['snapshot_hash']},
        )
        rec_a = self.post(
            'finance',
            PATH,
            {
                **params,
                'purchases': [a.pk],
                'expected_snapshot': rep['snapshot_hash'],
                'counterparty_balance': '100.00',
            },
        )['reconciliations'][0]
        self.post(
            'finance',
            f'entries/{a.entry.pk}/pay/',
            {'amount': '100.00', 'date': str(earlier_date), 'reason': '早日期核销分批PO', 'reconciliation': rec_a},
        )
        after_partial = self.get('finance', PATH, params)
        self.assertEqual(after_partial['statement']['status'], 'partial')
        self.assertEqual(after_partial['statement']['checked_purchases'], [a.pk])

        # 反例：若发生未经月度对账单授权的早日期预付款（settlement_month=''），仍须准确标为「对账后有变动」。
        prepay_rec = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': b.entry.pk,
                'kind': 'prepayment',
                'counterparty_balance': str(b.entry.amount),
                'approved_amount': '100.00',
                'basis': '合同预付',
            },
            status=201,
        )['id']
        self.post('manager', f'reconciliations/{prepay_rec}/confirm/', {})
        rep2 = self.get('purchaser', PATH, params)
        self.post(
            'purchase_manager',
            PATH + 'check/',
            {**params, 'purchases': [b.pk], 'expected_snapshot': rep2['snapshot_hash']},
        )
        self.post(
            'finance',
            f'entries/{b.entry.pk}/pay/',
            {'amount': '100.00', 'date': str(earlier_date), 'reason': '非月结预付款', 'reconciliation': prepay_rec},
        )
        after_unauth = self.get('finance', PATH, params)
        self.assertEqual(after_unauth['statement']['status'], 'changed')
        self.assertEqual(after_unauth['statement']['checked_purchases'], [a.pk])
