import csv
import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from urllib.parse import quote

from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    AcceptanceBill,
    BankMatch,
    BankRecord,
    BillMatch,
    Delivery,
    Document,
    Entry,
    Partner,
    Payment,
    Project,
    PurchaseLine,
    PurchaseOrder,
    PurchaseWarranty,
    Reconciliation,
    SalesOrder,
    Stock,
    StockMove,
)
from apps.business.services import banking, finance, reconciliation
from apps.core.api import Conflict
from apps.core.models import ActionReceipt, AuditLog, CodeRule, Company

from .test_commercial_chain import SUPPLIER_DETAILS, TODAY, BusinessFixtures, freeze_today


class ReconciliationTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def request(self, role, path, data, status=200, key=None):
        response = self.clients[role].post(
            '/api/business/' + path, data, format='json', HTTP_IDEMPOTENCY_KEY=key or str(uuid.uuid4())
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def purchase_entry(self, receive=True):
        purchase = self.purchase(self.project)
        if receive:
            self.post(
                'warehouse',
                f'purchases/{purchase.pk}/receive/',
                {'lines': [{'line': purchase.lines.get().pk, 'quantity': '5'}], 'reason': '收货核对'},
            )
        return purchase.entry

    def history_bank(self, amount, name=None, ref='HIS-1'):
        return BankRecord.objects.create(
            account='BANK-H',
            reference=ref,
            date=timezone.localdate(),
            amount=Decimal(amount),
            counterparty=name or self.customer.name,
            reason='导入原流水',
        )

    def history(self, rows, key=None, preview=False):
        items = {'items': rows}
        plan = self.request('finance', 'entries/history-preview/', items)
        if preview:
            return plan
        return self.request(
            'finance', 'entries/history-confirm/', {**items, 'token': plan['token'], 'reason': '原单复核'}, key=key
        )

    def test_history_purchase_review_reuses_original_order_and_settlement(self):
        e = self.purchase_entry()
        bank = self.history_bank('-500', self.supplier.name)
        path = '/api/business/entries/history-review/'
        for role in ('warehouse', 'manager'):
            self.assertEqual(self.clients[role].get(path).status_code, 403)
        row = self.clients['finance'].get(path, {'state': 'suggested', 'search': e.purchase.code}).data['results'][0]
        self.assertEqual((row['entry'], row['bank']['id'], row['receipt']), (e.pk, bank.pk, '已收货'))
        line = {'entry': e.pk, 'bank': bank.pk, 'amount': '500'}
        self.request('finance', 'entries/history-preview/', {'items': [line]}, 409)
        line['reconciliation'] = self.statement(e)
        plan = self.history([line], preview=True)
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(plan['rows'][0]['action'], 'pay')
        payload = {'items': [line], 'token': plan['token'], 'reason': '已比对回单'}
        self.request('manager', 'entries/history-confirm/', payload, 403)
        self.request('finance', 'entries/history-confirm/', {**payload, 'token': 'changed'}, 409)
        self.assertEqual(self.request('finance', 'entries/history-confirm/', payload, key='check1')['created'], 1)
        self.assertEqual(self.request('finance', 'entries/history-confirm/', payload, key='check1')['created'], 1)
        self.assertEqual(self.history([line])['skipped'], 1)
        self.assertEqual((Payment.objects.count(), BankMatch.objects.count(), StockMove.objects.count()), (1, 1, 1))
        archived = self.clients['admin'].get(path, {'state': 'settled'}).data['results'][0]
        self.assertEqual((archived['entry'], archived['balance']), (e.pk, '0.00'))

    def test_history_multi_project_bank_reuse_and_stale_plan(self):
        a = self.project.entries.get(kind='receivable')
        b = self.active_project().entries.get(kind='receivable')
        bank = self.history_bank('1000')
        rows = [{'entry': e.pk, 'bank': bank.pk, 'amount': s} for e, s in [(a, '350'), (b, '650')]]
        self.request('finance', 'entries/history-preview/', {'items': [rows[0]] * 2}, 400)
        self.request('finance', 'entries/history-preview/', {'items': [rows[0], {**rows[1], 'amount': '651'}]}, 409)
        old = self.history(rows, preview=True)
        self.assertEqual(self.history(rows)['created'], 2)
        self.request(
            'finance', 'entries/history-confirm/', {'items': rows, 'token': old['token'], 'reason': '提交过期内容'}, 409
        )
        self.assertEqual(self.history(rows)['skipped'], 2)
        self.assertEqual(banking.remaining(bank), 0)
        self.assertEqual(finance.paid(a), 350)
        self.assertEqual(finance.paid(b), 650)
        self.assertEqual(Payment.objects.count(), 2)

    def test_history_manual_registration_is_matched_even_if_settled(self):
        e = self.project.entries.get(kind='receivable')
        bank = self.history_bank('10000')
        self.request(
            'finance',
            f'entries/{e.pk}/pay/',
            {
                'amount': '10000',
                'date': TODAY,
                'method': 'bank',
                'account': bank.account,
                'reference': bank.reference,
            },
        )
        # 查询含不同往来单位时，已登记款项也必须用它自身的户名核对。
        payable = self.purchase_entry()
        Entry.objects.filter(pk=payable.pk).update(due_date=e.due_date + timedelta(days=5))
        result = self.clients['finance'].get('/api/business/entries/history-review/', {'state': 'suggested'})
        self.assertEqual(result.data['results'][0]['bank']['payment'], Payment.objects.get().pk)
        rows = [{'entry': e.pk, 'bank': bank.pk, 'amount': '10000'}]
        self.assertEqual(self.history(rows), {'created': 0, 'matched': 1, 'skipped': 0})
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(banking.remaining(bank), 0)

    def test_history_ambiguity_cash_reimport_and_atomic_failure(self):
        e = self.project.entries.get(kind='receivable')
        b = self.history_bank('10000')
        self.history_bank('10000', ref='ANOTHER')
        url = '/api/business/entries/history-review/'
        self.assertEqual(self.clients['finance'].get(url, {'state': 'suggested'}).data['count'], 0)
        self.assertEqual(self.clients['finance'].get(url, {'state': 'ambiguous'}).data['count'], 1)
        cash = {'entry': e.pk, 'reference': 'CASH-1', 'date': TODAY, 'amount': '25'}
        rows = [cash, {'entry': e.pk, 'bank': b.pk, 'amount': '300'}]
        data = self.history(rows, preview=True)
        with patch.object(banking, 'match', side_effect=Conflict('并发变化')):
            self.request(
                'finance', 'entries/history-confirm/', {'items': rows, 'token': data['token'], 'reason': '复核'}, 409
            )
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(self.history([cash])['created'], 1)
        self.assertEqual(self.history([cash])['skipped'], 1)
        other = self.active_project().entries.get(kind='receivable')
        reuse = {**cash, 'entry': other.pk, 'reference': 'ＣＡＳＨ-１'}
        self.request('finance', 'entries/history-preview/', {'items': [reuse]}, 409)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(finance.balance(e), 9975)
        self.request('finance', 'entries/history-preview/', {'items': [{**cash, 'amount': '26'}]}, 409)

    def test_create_takes_one_snapshot_and_inserts_once(self):
        entry = self.purchase_entry()
        with (
            patch.object(reconciliation, 'snapshot', wraps=reconciliation.snapshot) as taken,
            CaptureQueriesContext(connection) as queries,
        ):
            statement_id = self.statement(entry, confirm=False)
        writes = [q['sql'].split(' ')[0] for q in queries.captured_queries if '"lean_reconciliation"' in q['sql']]
        self.assertEqual(taken.call_count, 1)
        self.assertEqual(writes.count('INSERT'), 1)
        self.assertEqual(writes.count('UPDATE'), 0)
        statement = Reconciliation.objects.get(pk=statement_id)
        self.assertTrue(reconciliation.current(statement))
        self.assertEqual(statement.snapshot['balance'], '500.00')

    def test_monthly_confirm_reuses_provisional_snapshot(self):
        entry = self.purchase_entry()
        month = str(timezone.localdate())[:7]
        path = 'reconciliations/supplier-monthly/'
        self.check_month(month)
        report = self.clients['finance'].get('/api/business/' + path, {'supplier': self.supplier.pk, 'month': month})
        data = {
            'supplier': self.supplier.pk,
            'month': month,
            'expected_snapshot': report.data['snapshot_hash'],
            'counterparty_balance': report.data['totals']['closing'],
            'reason': '月结核对',
        }
        with patch.object(reconciliation, 'snapshot', wraps=reconciliation.snapshot) as taken:
            result = self.request('finance', path, data)
        # 预备快照直接用于建单，确认时仍按当前事实复核一次：原来每单 3 次，现在 2 次。
        self.assertEqual(taken.call_count, 2)
        statement = Reconciliation.objects.get(pk=result['reconciliations'][0])
        self.assertEqual((statement.entry_id, statement.status), (entry.pk, 'confirmed'))
        self.assertEqual(statement.snapshot['monthly']['month'], month)
        self.assertTrue(reconciliation.current(statement))

    def statement(self, entry, amount='500', kind='settlement', counterparty=None, confirm=True):
        creator = 'purchase_manager' if entry.purchase_id else 'finance'
        result = self.request(
            creator,
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': kind,
                'approved_amount': amount,
                'counterparty_balance': counterparty if counterparty is not None else str(finance.balance(entry)),
                'basis': 'HT-001 合同约定预付额度',
                'reason': '双方核对',
            },
            201,
        )
        if confirm:
            self.request(
                'manager' if kind == 'prepayment' else 'finance',
                f'reconciliations/{result["id"]}/confirm/',
                {'reason': '逐项核准'},
            )
        return result['id']

    def pay(self, entry, amount='500', statement=None, refund=False, status=200, key=None):
        return self.request(
            'finance',
            f'entries/{entry.pk}/{"refund" if refund else "pay"}/',
            {
                'amount': amount,
                'date': TODAY,
                'reason': '实际收付',
                **({'reconciliation': statement} if statement else {}),
            },
            status,
            key,
        )

    def bank(self, amount='500', project=True):
        return self.request(
            'finance',
            'bank-records/',
            {
                'amount': amount,
                'date': TODAY,
                'account': 'BANK-A',
                'reference': str(uuid.uuid4()),
                'counterparty': '客户银行户名',
                'reason': '银行实际记录',
                **({'project': self.project.pk} if project else {}),
            },
            201,
        )['id']

    def test_gate_difference_partial_payments_and_replay(self):
        entry = self.purchase_entry()
        self.pay(entry, status=409)
        bad = self.statement(entry, counterparty='501', confirm=False)
        self.request('finance', f'reconciliations/{bad}/confirm/', {'reason': '有差异'}, 409)
        self.request('finance', f'reconciliations/{bad}/void/', {'reason': '更正对方账单'})
        statement = self.statement(entry)
        key = str(uuid.uuid4())
        first = self.pay(entry, '300', statement, key=key)
        self.assertEqual(self.pay(entry, '300', statement, key=key), first)
        self.pay(entry, '250', statement, status=409)
        self.pay(entry, '200', statement)
        self.assertEqual(entry.payments.count(), 2)
        detail = self.clients['finance'].get(f'/api/business/reconciliations/{statement}/').data
        self.assertTrue(detail['valid'])
        self.assertEqual(detail['remaining_amount'], '0.00')
        self.assertEqual(finance.balance(entry), 0)

    def test_invalid_kind_shape_is_rejected_without_statement_or_receipt(self):
        entry = self.project.entries.get(kind='receivable')
        receipts = ActionReceipt.objects.count()
        audits = AuditLog.objects.count()
        for kind in (['settlement'], {'value': 'settlement'}):
            with self.subTest(kind=kind):
                response = self.request(
                    'finance',
                    'reconciliations/',
                    {
                        'entry': entry.pk,
                        'kind': kind,
                        'counterparty_balance': '10000',
                        'approved_amount': '10000',
                        'reason': '异常类型校验',
                    },
                    400,
                )
                self.assertIn('kind', response)
                self.assertFalse(Reconciliation.objects.exists())
                self.assertEqual(ActionReceipt.objects.count(), receipts)
                self.assertEqual(AuditLog.objects.count(), audits)
                entry.refresh_from_db()
                self.assertEqual(finance.balance(entry), 10000)

    def test_prepayment_requires_contract_basis_and_manager_confirmation(self):
        entry = self.purchase_entry(receive=False)
        self.request(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'settlement',
                'approved_amount': '500',
                'counterparty_balance': '500',
                'reason': '未收货不能普通结算',
            },
            409,
        )
        self.request(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'prepayment',
                'approved_amount': '200',
                'counterparty_balance': '500',
                'reason': '缺条款',
            },
            400,
        )
        statement = self.statement(entry, amount='200', kind='prepayment', confirm=False)
        self.request('finance', f'reconciliations/{statement}/confirm/', {'reason': '财务不能核准预付款'}, 403)
        self.request('manager', f'reconciliations/{statement}/confirm/', {'reason': '合同约定预付40%'})
        self.pay(entry, '201', statement, status=409)
        self.pay(entry, '200', statement)

    def test_supplier_reconciliation_requires_purchase_manager_review_before_finance_or_manager(self):
        from apps.business.services import approval_progress
        from apps.business.services.chat import approvals as chat_approvals

        entry = self.purchase_entry()
        customer_entry = self.project.entries.get(kind='receivable')
        customer_rec = self.statement(customer_entry, amount='100', confirm=False)

        # 财务与纯管理员不能直接发起供应商对账。
        payload = {
            'entry': entry.pk,
            'kind': 'settlement',
            'approved_amount': '500',
            'counterparty_balance': '500',
            'basis': '到货结算',
            'reason': '采购发起对账',
        }
        for bad_role in ('finance', 'admin'):
            self.request(bad_role, 'reconciliations/', payload, 403)

        # 采购员读取本单对账信息并由采购员发起对账，进入 pm_review；仓管与财务不可读采购侧专用入口。
        self.assertEqual(
            self.clients['warehouse']
            .get(f'/api/business/purchases/{entry.purchase_id}/reconciliation-info/')
            .status_code,
            403,
        )
        self.assertEqual(
            self.clients['finance']
            .get(f'/api/business/purchases/{entry.purchase_id}/reconciliation-info/')
            .status_code,
            403,
        )
        info = self.clients['purchaser'].get(f'/api/business/purchases/{entry.purchase_id}/reconciliation-info/').data
        self.assertEqual((info['id'], info['balance']), (entry.pk, '500.00'))

        created = self.request('purchaser', 'reconciliations/', payload, 201)
        self.assertEqual(created['status'], 'pm_review')
        self.assertTrue(created['is_supplier'])
        # 采购角色列表仅见供应商对账，绝不泄露客户对账。
        for role in ('purchaser', 'purchase_manager'):
            ids = {row['id'] for row in self.clients[role].get('/api/business/reconciliations/').data['results']}
            self.assertIn(created['id'], ids)
            self.assertNotIn(customer_rec, ids)
            self.assertEqual(self.clients[role].get(f'/api/business/reconciliations/{customer_rec}/').status_code, 404)

        # 待采购经理复核阶段：财务不可确认、非采购经理不可复核、工作台/审批进度/企微卡片仅向采购经理推送。
        self.request('finance', f'reconciliations/{created["id"]}/confirm/', {'reason': '越过采购经理'}, 409)
        for bad_role in ('purchaser', 'finance', 'admin', 'manager'):
            self.request(bad_role, f'reconciliations/{created["id"]}/pm-review/', {'reason': '越权复核'}, 403)
        pm_wb = self.clients['purchase_manager'].get('/api/business/workbench/').data
        self.assertIn(created['id'], [row['id'] for row in pm_wb['pm_reconciliations']['results']])
        self.assertNotIn('pm_reconciliations', self.clients['admin'].get('/api/business/workbench/').data)
        fin_recs = (
            self.clients['finance'].get('/api/business/workbench/').data.get('reconciliations', {}).get('results', [])
        )
        self.assertNotIn(created['id'], [row['id'] for row in fin_recs])

        progress = approval_progress.mine(self.users['purchase_manager'])['results']
        rec_progress = next(row for row in progress if row['key'] == f'reconciliation:{created["id"]}')
        self.assertTrue(rec_progress['waiting_on_me'])
        self.assertEqual(rec_progress['current_step'], '采购经理复核')
        self.assertTrue(rec_progress['current_actors'])

        chat_approvals.ready(self.users['purchase_manager'], timezone.localtime())
        from apps.business.models import ChatItem

        self.assertTrue(
            ChatItem.objects.filter(
                user=self.users['purchase_manager'], kind='pm_reconcile', key=f'pm_reconcile:{created["id"]}'
            ).exists()
        )

        # 采购经理复核通过后进入 draft，财务才能最终确认并付款。
        reviewed = self.request(
            'purchase_manager', f'reconciliations/{created["id"]}/pm-review/', {'reason': '核对无误'}
        )
        self.assertEqual(reviewed['status'], 'draft')
        self.assertEqual(reviewed['pm_review_note'], '核对无误')
        self.request('finance', f'reconciliations/{created["id"]}/confirm/', {'reason': '财务终确'})
        self.pay(entry, '500', created['id'])

        # 预付款核准同样必经采购经理复核再交项目经理确认。
        prep_entry = self.purchase_entry(receive=False)
        prep = self.request(
            'purchaser',
            'reconciliations/',
            {
                'entry': prep_entry.pk,
                'kind': 'prepayment',
                'approved_amount': '100',
                'counterparty_balance': '500',
                'basis': '合同预付20%',
                'reason': '采购申请预付',
            },
            201,
        )
        self.assertEqual(prep['status'], 'pm_review')
        self.request('manager', f'reconciliations/{prep["id"]}/confirm/', {'reason': '未复核不能核准'}, 409)
        self.request('purchase_manager', f'reconciliations/{prep["id"]}/pm-review/', {'reason': '同意预付'})
        self.request('manager', f'reconciliations/{prep["id"]}/confirm/', {'reason': '经理核准预付'})

    def test_partial_receipt_allowance_is_checked_on_application_without_side_effects(self):
        entry = self.purchase_entry(receive=False)
        self.post(
            'warehouse',
            f'purchases/{entry.purchase_id}/receive/',
            {'lines': [{'line': entry.purchase.lines.get().pk, 'quantity': '2'}], 'reason': '部分收货'},
        )
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        counters = list(CodeRule.objects.order_by('pk').values('key', 'counter'))
        result = self.request(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'settlement',
                'approved_amount': '500',
                'counterparty_balance': '500',
                'reason': '额度超出实际收货',
            },
            409,
        )
        self.assertIn('200.00', str(result['approved_amount']))
        self.assertNotIn('amount', result)
        self.assertFalse(Reconciliation.objects.exists())
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)
        self.assertEqual(list(CodeRule.objects.order_by('pk').values('key', 'counter')), counters)
        statement = self.statement(entry, amount='200')
        self.pay(entry, '200', statement)
        self.assertEqual(finance.balance(entry), 300)

    def test_confirmation_rechecks_allowance_for_existing_over_limit_draft(self):
        entry = self.purchase_entry()
        statement = self.statement(entry, confirm=False)
        # A draft saved before application validation was introduced still needs confirmation validation.
        draft = Reconciliation.objects.get(pk=statement)
        draft.approved_amount = Decimal('500.01')
        draft.save()
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        result = self.request('finance', f'reconciliations/{statement}/confirm/', {'reason': '旧草稿'}, 409)
        self.assertIn('500.00', str(result['approved_amount']))
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'draft')
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)

    def test_invalid_settlement_month_errors_target_request_field(self):
        entry = self.purchase_entry()
        for month in ['2026-13', '9999-01']:
            with self.subTest(month=month):
                result = self.request(
                    'purchase_manager',
                    'reconciliations/',
                    {
                        'entry': entry.pk,
                        'settlement_month': month,
                        'approved_amount': '500',
                        'counterparty_balance': '500',
                        'reason': '月份检查',
                    },
                    400,
                )
                self.assertIn('settlement_month', result)
                self.assertNotIn('month', result)
                self.assertFalse(Reconciliation.objects.exists())

    def test_receipt_change_invalidates_confirmed_authorization(self):
        entry = self.purchase_entry(receive=False)
        statement = self.statement(entry, kind='prepayment')
        purchase = entry.purchase
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '1'}], 'reason': '新增收货'},
        )
        self.pay(entry, '100', statement, status=409)
        self.assertFalse(Payment.objects.exists())

    def patch(self, role, path, data):
        response = self.clients[role].patch(
            '/api/business/' + path, data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(response.status_code, 200, response.data)

    def detail(self, statement):
        return self.clients['finance'].get(f'/api/business/reconciliations/{statement}/').data

    def test_master_data_renames_keep_confirmed_purchase_settlement_usable(self):
        entry = self.purchase_entry()
        statement = self.statement(entry)
        self.patch('purchaser', f'partners/{self.supplier.pk}/', {**SUPPLIER_DETAILS, 'name': '供应商（更正名称）'})
        self.patch('purchaser', f'items/{self.item.pk}/', {'name': '伺服电机（更正名称）'})
        detail = self.detail(statement)
        self.assertTrue(detail['valid'])
        # The statement keeps showing what finance actually reconciled.
        self.assertEqual(detail['snapshot']['purchase']['supplier'], '供应商')
        self.assertEqual(detail['snapshot']['lines'][0]['item__name'], '伺服电机')
        self.pay(entry, '500', statement)
        self.assertEqual(finance.balance(entry), 0)

    def test_project_text_edit_keeps_customer_authorization_valid(self):
        entry = self.project.entries.get(kind='receivable')
        statement = self.statement(entry, amount='100')
        sale = SalesOrder.objects.get(project=self.project)
        self.post(
            'general_manager',
            f'projects/{self.project.pk}/edit/',
            {'name': '自动装配线（改名）', 'requirements': '补充一行技术说明', 'reason': '完善需求'},
        )
        self.assertNotEqual(SalesOrder.objects.get(pk=sale.pk).updated_at, sale.updated_at)
        detail = self.detail(statement)
        self.assertTrue(detail['valid'])
        self.assertEqual(detail['snapshot']['project']['name'], '自动装配线')
        self.pay(entry, '100', statement)

    def test_contract_amendment_amount_still_invalidates_customer_authorization(self):
        entry = self.project.entries.get(kind='receivable')
        statement = self.statement(entry, amount='100')
        sale = SalesOrder.objects.get(project=self.project)
        document = Document.objects.create(
            project=self.project, category='contract', original_name='补充协议.pdf', file='isolated/a.pdf', size=1
        )
        self.post(
            'general_manager',
            f'sales/{sale.pk}/amend/',
            {
                'expected_updated_at': sale.updated_at.isoformat(),
                'reason': '增加调试内容',
                'date': TODAY,
                'document': document.pk,
                'amount': '12000.00',
                'equipment_quantity': 1,
                'warranty_months': 12,
                'milestones': [{'title': '增补款', 'amount': '2000.00', 'due_date': TODAY}],
            },
        )
        entry.refresh_from_db()
        self.assertEqual(entry.amount, 10000)
        self.assertFalse(self.detail(statement)['valid'])
        self.pay(entry, '100', statement, status=409)
        self.assertFalse(Payment.objects.exists())

    def test_purchase_line_and_counterparty_facts_still_invalidate_authorization(self):
        entry = self.purchase_entry()
        statement = self.statement(entry)
        line = entry.purchase.lines.get()
        other = Partner.objects.create(code='S2', name='其他供应商', kind='supplier')
        for model, pk, change in [
            (PurchaseLine, line.pk, {'quantity': '6'}),
            (PurchaseLine, line.pk, {'unit_price': '101'}),
            (PurchaseOrder, entry.purchase_id, {'supplier': other}),
            (PurchaseOrder, entry.purchase_id, {'payment_term': 'month30'}),
            (PurchaseOrder, entry.purchase_id, {'payment_days': 45}),
            (PurchaseOrder, entry.purchase_id, {'payment_due_date': timezone.localdate() + timedelta(days=10)}),
            (Entry, entry.pk, {'due_date': timezone.localdate() + timedelta(days=10)}),
            (Entry, entry.pk, {'amount': '501'}),
            (Entry, entry.pk, {'credit_amount': '1'}),
            (Entry, entry.pk, {'cancelled': True}),
            (Project, self.project.pk, {'customer': other}),
        ]:
            with self.subTest(change=change), transaction.atomic():
                model.objects.filter(pk=pk).update(**change)
                self.assertFalse(reconciliation.current(Reconciliation.objects.get(pk=statement)))
                transaction.set_rollback(True)
        self.assertTrue(reconciliation.current(Reconciliation.objects.get(pk=statement)))

    def test_titles_and_purchase_note_keep_original_snapshot_and_authorization(self):
        entry = self.purchase_entry()
        statement = self.statement(entry)
        original = self.detail(statement)['snapshot']
        Entry.objects.filter(pk=entry.pk).update(title='修正款项标题')
        PurchaseOrder.objects.filter(pk=entry.purchase_id).update(note='补充非金额备注')
        self.assertTrue(self.detail(statement)['valid'])
        self.assertEqual(self.detail(statement)['snapshot'], original)
        self.pay(entry, '500', statement)

    def test_other_payment_invalidates_customer_authorization(self):
        entry = self.project.entries.get(kind='receivable')
        statement = self.statement(entry, amount='100')
        self.pay(entry, '1')
        self.assertFalse(self.detail(statement)['valid'])
        self.pay(entry, '100', statement, status=409)
        self.assertEqual(Payment.objects.count(), 1)

    def test_historical_bank_evidence_exception_does_not_allow_locked_refund_or_reversal(self):
        entry = self.project.entries.get(kind='receivable')
        original = Payment.objects.create(entry=entry, amount='10000', date='2026-01-01', reason='历史已登记收款')
        entry.credit_amount = Decimal('100')
        entry.save()
        statement = self.statement(entry, amount='100', kind='refund')
        company, _ = Company.objects.get_or_create(pk=1)
        company.locked_through = '2026-01-31'
        company.save()
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        for path, data in [
            (
                f'entries/{entry.pk}/refund/',
                {'amount': '100', 'date': '2026-01-02', 'reason': '锁定期退款', 'reconciliation': statement},
            ),
            (f'payments/{original.pk}/reverse/', {'date': '2026-01-02', 'reason': '锁定期冲销'}),
        ]:
            with self.subTest(path=path):
                response = self.request('finance', path, data, 409)
                self.assertIn('锁账', str(response))
                self.assertEqual(Payment.objects.count(), 1)
                self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)
                self.assertEqual(finance.balance(entry), -100)

    def test_purchase_return_invalidates_confirmed_authorization(self):
        entry = self.purchase_entry()
        statement = self.statement(entry)
        receipt = entry.purchase.lines.get().stockmove_set.get(kind='receipt')
        self.post('warehouse', f'moves/{receipt.pk}/return-purchase/', {'quantity': '1', 'reason': '退回一件'})
        self.assertFalse(self.detail(statement)['valid'])
        self.pay(entry, '100', statement, status=409)
        self.assertFalse(Payment.objects.exists())

    def test_refund_requires_current_reconciliation_and_keeps_original(self):
        entry = self.purchase_entry(receive=False)
        self.pay(entry, statement=self.statement(entry, kind='prepayment'))
        self.post('purchaser', f'purchases/{entry.purchase_id}/cancel-remainder/', {'reason': '停止采购'})
        entry.refresh_from_db()
        self.pay(entry, '100', refund=True, status=409)
        statement = self.statement(entry, kind='refund')
        self.pay(entry, '100', statement, refund=True)
        self.pay(entry, '400', statement, refund=True)
        self.assertEqual(list(entry.payments.order_by('id').values_list('amount', flat=True)), [500, -100, -400])
        self.assertEqual(finance.balance(entry), 0)

    def test_bank_allocation_is_partial_idempotent_and_does_not_double_cash(self):
        entry = self.project.entries.get(kind='receivable')
        bank = self.bank(project=False)
        payload = {'entry': entry.pk, 'amount': '200', 'reason': '认领合同款'}
        key = str(uuid.uuid4())
        first = self.request('finance', f'bank-records/{bank}/allocate/', payload, key=key)
        self.assertEqual(self.request('finance', f'bank-records/{bank}/allocate/', payload, key=key), first)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(BankMatch.objects.count(), 1)
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=bank)), 300)
        self.assertEqual(finance.balance(entry), 9800)
        self.request('finance', f'bank-records/{bank}/allocate/', {**payload, 'amount': '301'}, 409)
        self.assertEqual(Payment.objects.count(), 1)
        with self.assertRaises(Conflict):
            banking.check_close(self.project)
        self.request('finance', f'bank-records/{bank}/allocate/', {**payload, 'amount': '300'})
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=bank)), 0)

    def test_bank_match_does_not_create_payment_and_unmatch_preserves_history(self):
        entry = self.project.entries.get(kind='receivable')
        bank_id = self.bank()
        bank = BankRecord.objects.get(pk=bank_id)
        payment = self.request(
            'finance',
            f'entries/{entry.pk}/pay/',
            {
                'amount': '500',
                'date': TODAY,
                'reason': '先登记到账',
                'method': 'bank',
                'account': bank.account,
                'reference': bank.reference,
            },
        )['id']
        match = self.request('finance', f'bank-records/{bank_id}/match/', {'payment': payment, 'reason': '核对银行'})[
            'id'
        ]
        self.assertEqual(Payment.objects.count(), 1)
        self.request('finance', f'bank-records/{bank_id}/match/', {'payment': payment, 'reason': '重复匹配'}, 409)
        self.request('finance', f'payments/{payment}/reverse/', {'date': TODAY, 'reason': '先解除匹配'}, 409)
        self.request('finance', f'bank-records/{bank_id}/unmatch/', {'match': match, 'reason': '认领项目有误'})
        self.request('finance', f'payments/{payment}/reverse/', {'date': TODAY, 'reason': '纠错原收款'})
        self.assertEqual(BankMatch.objects.count(), 2)
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(banking.remaining(bank), 500)
        self.assertEqual(finance.balance(entry), 10000)

    def test_bank_match_is_only_unmatched_through_its_bank_record(self):
        entry = self.project.entries.get(kind='receivable')
        bank_id = self.bank()
        bank = BankRecord.objects.get(pk=bank_id)
        payment = self.request(
            'finance',
            f'entries/{entry.pk}/pay/',
            {
                'amount': '500',
                'date': TODAY,
                'reason': '登记到账',
                'method': 'bank',
                'account': bank.account,
                'reference': bank.reference,
            },
        )['id']
        match = self.request('finance', f'bank-records/{bank_id}/match/', {'payment': payment, 'reason': '核对'})['id']
        # 解除匹配只有 bank-records/{id}/unmatch/ 一个入口，旧的 bank-matches/{id}/reverse/ 已移除。
        response = self.clients['finance'].post(
            f'/api/business/bank-matches/{match}/reverse/',
            {'match': match, 'reason': '旧入口'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(BankMatch.objects.count(), 1)
        self.assertEqual(banking.remaining(bank), 0)
        self.request('finance', f'bank-records/{bank_id}/unmatch/', {'match': match, 'reason': '认领有误'})
        self.assertEqual(banking.remaining(bank), 500)

    def test_reconciliation_list_omits_snapshot_that_detail_keeps(self):
        statement = self.statement(self.purchase_entry())
        listed = self.clients['finance'].get('/api/business/reconciliations/')
        self.assertEqual(listed.status_code, 200, listed.data)
        row = next(row for row in listed.data['results'] if row['id'] == statement)
        self.assertNotIn('snapshot', row)
        detail = self.clients['finance'].get(f'/api/business/reconciliations/{statement}/').data
        self.assertTrue(detail['snapshot'])
        self.assertEqual({key: value for key, value in detail.items() if key != 'snapshot'}, row)

    def bank_with(self, amount, reference, account='A1', project=True):
        return self.request(
            'finance',
            'bank-records/',
            {
                'amount': amount,
                'date': TODAY,
                'account': account,
                'reference': reference,
                'counterparty': '客户银行户名',
                'reason': '银行实际记录',
                **({'project': self.project.pk} if project else {}),
            },
            201,
        )['id']

    def bank_pay(self, entry, amount, reference, account='A1', status=200, key=None, **extra):
        return self.request(
            'finance',
            f'entries/{entry.pk}/pay/',
            {
                'amount': amount,
                'date': TODAY,
                'reason': '手工登记到账',
                'method': 'bank',
                'account': account,
                'reference': reference,
                **extra,
            },
            status,
            key,
        )

    def test_allocation_rejects_bank_transaction_already_registered_manually(self):
        entry = self.project.entries.get(kind='receivable')
        payment = self.bank_pay(entry, '3000', 'R1')['id']
        bank = self.bank_with('3000', 'R1')
        receipts = ActionReceipt.objects.count()
        rejected = self.request(
            'finance', f'bank-records/{bank}/allocate/', {'entry': entry.pk, 'amount': '3000', 'reason': '认领'}, 409
        )
        self.assertIn('匹配已有收付款', str(rejected['detail']))
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertFalse(BankMatch.objects.exists())
        self.assertEqual(finance.balance(entry), 7000)
        duplicate = self.bank_pay(entry, '1000', 'R1', status=409)
        self.assertIn('重复登记', str(duplicate['detail']))
        self.assertEqual(Payment.objects.count(), 1)
        self.request('finance', f'bank-records/{bank}/match/', {'payment': payment, 'reason': '核对银行'})
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(finance.balance(entry), 7000)
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=bank)), 0)

    def test_matched_manual_payment_lets_bank_remainder_be_split_to_other_entries(self):
        entry = self.project.entries.get(kind='receivable')
        other = self.active_project().entries.get(kind='receivable')
        bank = self.bank_with('5000', 'R1', project=False)
        payment = self.bank_pay(entry, '3000', 'R1')['id']
        claim = {'entry': other.pk, 'amount': '2000', 'reason': '认领剩余'}
        self.request('finance', f'bank-records/{bank}/allocate/', claim, 409)
        self.request('finance', f'bank-records/{bank}/match/', {'payment': payment, 'reason': '核对银行'})
        key = str(uuid.uuid4())
        first = self.request('finance', f'bank-records/{bank}/allocate/', claim, key=key)
        self.assertEqual(self.request('finance', f'bank-records/{bank}/allocate/', claim, key=key), first)
        self.assertEqual(Payment.objects.filter(account='A1', reference='R1').count(), 2)
        self.assertEqual(BankMatch.objects.count(), 2)
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=bank)), 0)
        self.assertEqual(finance.balance(entry), 7000)
        self.assertEqual(finance.balance(other), 8000)

    def test_claimed_transfer_remainder_may_be_registered_manually_within_bank_balance(self):
        # 一笔到账先认领部分到款项，剩余部分手工登记后再匹配，是合法拆分；银行剩余额度限制继续登记。
        entry = self.project.entries.get(kind='receivable')
        other = self.active_project().entries.get(kind='receivable')
        bank = self.bank_with('1100', 'R7')
        self.request(
            'finance', f'bank-records/{bank}/allocate/', {'entry': entry.pk, 'amount': '400', 'reason': '认领'}
        )
        manual = self.bank_pay(entry, '600', 'R7')['id']
        self.request('finance', f'bank-records/{bank}/match/', {'payment': manual, 'reason': '核对银行'})
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=bank)), 100)
        receipts = ActionReceipt.objects.count()
        rejected = self.bank_pay(entry, '200', 'R7', status=409)
        self.assertIn('尚未匹配的金额只剩 100.00 元', str(rejected['detail']))
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.bank_pay(other, '100', 'R7')
        self.bank_pay(other, '50', 'R7', status=409)
        self.assertEqual(finance.balance(entry), 9000)
        self.assertEqual(finance.balance(other), 9900)

    def test_manual_bank_reference_is_unique_per_entry_and_direction_but_may_split(self):
        entry = self.project.entries.get(kind='receivable')
        other = self.active_project().entries.get(kind='receivable')
        key = str(uuid.uuid4())
        first = self.bank_pay(entry, '3000', 'R1', key=key)
        self.assertEqual(self.bank_pay(entry, '3000', 'R1', key=key), first)
        receipts = ActionReceipt.objects.count()
        rejected = self.bank_pay(entry, '1000', 'R1', status=409)
        self.assertIn('核对流水号', str(rejected['detail']))
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.bank_pay(entry, '1000', 'R2')
        self.bank_pay(entry, '1000', 'R1', account='A2')
        self.bank_pay(other, '1000', 'R1')
        self.pay(entry, '100')
        self.pay(entry, '100')
        self.assertEqual(finance.balance(entry), 4800)
        self.assertEqual(finance.balance(other), 9000)
        purchase = self.purchase_entry(receive=False)
        self.bank_pay(purchase, '500', 'R9', **{'reconciliation': self.statement(purchase, kind='prepayment')})
        self.post('purchaser', f'purchases/{purchase.purchase_id}/cancel-remainder/', {'reason': '停止采购'})
        purchase.refresh_from_db()
        statement = self.statement(purchase, kind='refund')
        refund = {'amount': '100', 'date': TODAY, 'reason': '供应商退回', 'method': 'bank', 'account': 'A1'}
        self.request(
            'finance', f'entries/{purchase.pk}/refund/', {**refund, 'reference': 'R9', 'reconciliation': statement}
        )
        self.assertEqual(finance.balance(purchase), -400)

    def test_over_balance_message_follows_entry_direction(self):
        receivable = self.project.entries.get(kind='receivable')
        self.assertEqual(str(self.pay(receivable, '10000.01', status=409)['detail']), '收款超过当前未收余额。')
        payable = self.purchase_entry()
        self.assertEqual(str(self.pay(payable, '500.01', status=409)['detail']), '付款超过当前未付余额。')
        self.assertFalse(Payment.objects.exists())

    def test_reversed_payment_no_longer_blocks_reregistration_or_allocation(self):
        entry = self.project.entries.get(kind='receivable')
        first = self.bank_pay(entry, '3000', 'R1')['id']
        self.request('finance', f'payments/{first}/reverse/', {'date': TODAY, 'reason': '登记金额有误'})
        second = self.bank_pay(entry, '3000', 'R1')['id']
        bank = self.bank_with('3000', 'R1')
        claim = {'entry': entry.pk, 'amount': '3000', 'reason': '认领'}
        self.request('finance', f'bank-records/{bank}/allocate/', claim, 409)
        self.request('finance', f'payments/{second}/reverse/', {'date': TODAY, 'reason': '改为银行认领'})
        self.request('finance', f'bank-records/{bank}/allocate/', claim)
        self.assertEqual(finance.balance(entry), 7000)
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=bank)), 0)

    def test_bank_direction_account_scope_and_permissions(self):
        bank = self.bank('-500')
        # JSON 数字的负数与字符串写法同样按支出登记。
        self.assertEqual(BankRecord.objects.get(pk=self.bank(-120.5)).amount, Decimal('-120.50'))
        entry = self.project.entries.get(kind='receivable')
        self.request(
            'finance',
            f'bank-records/{bank}/allocate/',
            {'entry': entry.pk, 'amount': '100', 'reason': '支出不能认领成收入'},
            409,
        )
        for role in [
            'manager',
            'sales_manager',
            'purchaser',
            'warehouse',
            'member',
            'purchase_manager',
            'mechanical_engineer',
            'electrical_engineer',
        ]:
            self.assertEqual(self.clients[role].get('/api/business/bank-records/').status_code, 403)
        for role in [
            'sales_manager',
            'warehouse',
            'member',
            'mechanical_engineer',
            'electrical_engineer',
        ]:
            self.assertEqual(self.clients[role].get('/api/business/reconciliations/').status_code, 403)
        other = self.active_project()
        other_entry = other.entries.get()
        self.request(
            'finance',
            f'bank-records/{self.bank()}/allocate/',
            {'entry': other_entry.pk, 'amount': '100', 'reason': '错项目'},
            409,
        )
        self.assertFalse(Payment.objects.exists())

    def test_changed_role_cannot_replay_payment_or_confirmation(self):
        entry = self.purchase_entry()
        statement = self.statement(entry, confirm=False)
        confirm, confirm_key = f'reconciliations/{statement}/confirm/', str(uuid.uuid4())
        self.request('finance', confirm, {'reason': '逐项核准'}, key=confirm_key)
        key = str(uuid.uuid4())
        self.pay(entry, statement=statement, key=key)
        self.users['finance'].role = 'member'
        self.users['finance'].save()
        self.pay(entry, statement=statement, key=key, status=403)
        self.request('finance', confirm, {'reason': '逐项核准'}, status=403, key=confirm_key)

    def test_customer_receipt_is_not_blocked_by_unconfirmed_statement(self):
        entry = self.project.entries.get()
        self.statement(entry, amount='100', counterparty='9999', confirm=False)
        self.pay(entry, '100')
        self.assertEqual(finance.balance(entry), 9900)
        with self.assertRaises(Conflict):
            banking.check_close(self.project)

    def test_void_bank_and_reenter_corrected_record_preserves_original(self):
        bank = BankRecord.objects.get(pk=self.bank())
        payload = {
            'amount': '450',
            'date': TODAY,
            'account': bank.account,
            'reference': bank.reference,
            'counterparty': bank.counterparty,
            'reason': '金额录入更正',
        }
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        duplicate = self.request('finance', 'bank-records/', payload, 409)
        self.assertIn('reference', duplicate)
        self.assertIn('此账户和银行流水号已登记', str(duplicate['reference']))
        self.assertNotIn('amount', duplicate)
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)
        bank.refresh_from_db()
        self.assertEqual(bank.amount, 500)
        self.request('finance', f'bank-records/{bank.pk}/void/', {'reason': '录入金额有误'})
        self.request('finance', 'bank-records/', payload, 201)
        self.assertEqual(BankRecord.objects.count(), 2)
        self.assertEqual(Reconciliation.objects.count(), 0)

    def test_public_bank_request_cannot_supply_internal_import_evidence(self):
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        result = self.request(
            'finance',
            'bank-records/',
            {
                'amount': '100',
                'date': TODAY,
                'account': 'B',
                'reference': 'R',
                'counterparty': '客户',
                'reason': '不能伪造导入凭据',
                'import_evidence': {'import_fingerprint': 'forged'},
            },
            400,
        )
        self.assertIn('import_evidence', result)
        self.assertFalse(BankRecord.objects.exists())
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)

    def test_reference_conflict_detected_by_full_clean_after_stale_precheck_uses_same_field(self):
        bank = BankRecord.objects.get(pk=self.bank())
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        # Model validation can observe a competitor committed after the initial existence check.
        with patch.object(BankRecord.objects, 'filter') as precheck:
            precheck.return_value.exists.return_value = False
            response = self.request(
                'finance',
                'bank-records/',
                {
                    'amount': '100',
                    'date': TODAY,
                    'account': bank.account,
                    'reference': bank.reference,
                    'counterparty': bank.counterparty,
                    'reason': '预检后发生竞争',
                },
                409,
            )
        self.assertIn('reference', response)
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)

    def test_unrelated_real_integrity_errors_are_not_reported_as_duplicate_bank_reference(self):
        payload = {
            'amount': '100',
            'date': TODAY,
            'account': 'B',
            'reference': 'R',
            'counterparty': '客户',
            'reason': '核对',
        }
        existing = BankRecord.objects.create(
            amount='1',
            date=TODAY,
            account='OLD',
            reference='OLD',
            counterparty='客户',
            reason='原始记录',
            import_fingerprint='a' * 64,
        )
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        for expected, change in [
            ('23514', {'amount': 0}),
            ('23505', {'import_fingerprint': existing.import_fingerprint}),
        ]:
            with self.subTest(sqlstate=expected):

                def invalid_save(bank, actor):
                    for key, value in change.items():
                        setattr(bank, key, value)
                    bank.save()
                    return bank

                with patch('apps.business.services.banking.save', side_effect=invalid_save):
                    with self.assertRaises(IntegrityError) as caught:
                        banking.create(self.users['finance'], str(uuid.uuid4()), payload)
                self.assertEqual(caught.exception.__cause__.pgcode, expected)
                self.assertNotEqual(caught.exception.__cause__.diag.constraint_name, 'lean_bank_reference_unique')
                self.assertEqual(BankRecord.objects.count(), 1)
                self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)

    def test_unclaimed_overpayment_can_be_returned_without_fake_business_entry(self):
        incoming, outgoing = self.bank('500'), self.bank('-100')
        entry = self.project.entries.get(kind='receivable')
        self.request(
            'finance',
            f'bank-records/{incoming}/allocate/',
            {'entry': entry.pk, 'amount': '400', 'reason': '实际合同回款'},
        )
        payload = {'returned': outgoing, 'amount': '100', 'reason': '多汇部分实际退回'}
        key = str(uuid.uuid4())
        result = self.request('finance', f'bank-records/{incoming}/return-unclaimed/', payload, key=key)
        self.assertEqual(
            self.request('finance', f'bank-records/{incoming}/return-unclaimed/', payload, key=key), result
        )
        for bank_id in [incoming, outgoing]:
            detail = self.clients['finance'].get(f'/api/business/bank-records/{bank_id}/').data
            self.assertEqual(detail['remaining_amount'], '0.00')
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Entry.objects.count(), 1)
        self.assertEqual(finance.balance(entry), 9600)
        self.request('finance', f'bank-records/{incoming}/return-unclaimed/', payload, 409)
        self.request(
            'finance', f'bank-records/{incoming}/reverse-return/', {'offset': result['id'], 'reason': '关联错了'}
        )
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=incoming)), 100)
        self.assertEqual(banking.remaining(BankRecord.objects.get(pk=outgoing)), 100)
        self.assertEqual(Payment.objects.count(), 1)

    def test_payment_import_cannot_bypass_gate_or_consume_limit_during_preview(self):
        import csv
        import io

        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.business.services.transfers import SCHEMAS

        entry = self.purchase_entry()

        def preview(statement=''):
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow([label for label, _ in SCHEMAS['payments'][1]])
            writer.writerow([entry.pk, '500', TODAY, '批量付款', '', 'A', 'R1', '', statement])
            return self.clients['finance'].post(
                '/api/business/payments/import-file/',
                {'file': SimpleUploadedFile('payments.csv', output.getvalue().encode())},
                format='multipart',
            )

        denied = preview()
        self.assertEqual(denied.status_code, 200)
        self.assertFalse(denied.data['can_import'])
        statement = self.statement(entry)
        valid = preview(statement)
        self.assertTrue(valid.data['can_import'], valid.data)
        self.assertFalse(Payment.objects.exists())
        self.request('finance', 'payments/import-confirm/', {'token': valid.data['token']})
        self.assertEqual(Payment.objects.get().reconciliation_id, statement)


class BankReferenceConcurrencyTests(BusinessFixtures, TransactionTestCase):
    def setUp(self):
        self.setup_business()

    def test_history_reconcile_two_operators_cannot_pay_twice(self):
        from apps.business.services import finance_history

        e = self.active_project().entries.get(kind='receivable')
        b = BankRecord.objects.create(
            account='B-2', reference='M', date=TODAY, amount=100, counterparty=self.customer.name, reason='银行'
        )
        items = [{'entry': e.pk, 'bank': b.pk, 'amount': '100'}]
        barrier = Barrier(2)

        def run(role):
            close_old_connections()
            try:
                actor = self.users[role]
                token = finance_history.reconcile(actor, None, {'items': items})['token']
                barrier.wait(timeout=10)
                try:
                    finance_history.reconcile(
                        actor, str(uuid.uuid4()), {'items': items, 'token': token, 'reason': '核实'}, confirm=True
                    )
                    return 200
                except Conflict:
                    return 409
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(run, ['admin', 'finance'])), [200, 409])
        self.assertEqual((Payment.objects.count(), BankMatch.objects.count()), (1, 1))

    def test_concurrent_bank_creation_serializes_and_rejects_duplicate(self):
        barrier = Barrier(2)
        payload = {
            'amount': '100',
            'date': TODAY,
            'account': 'SERIALIZED',
            'reference': 'SAME',
            'counterparty': '客户',
            'reason': '同时登记同一银行事实',
        }
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())

        def run(role):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    banking.create(self.users[role], str(uuid.uuid4()), payload)
                    return 201
                except Conflict:
                    return 409
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(run, ['admin', 'finance'])), [201, 409])
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertEqual(ActionReceipt.objects.count(), counts[0] + 1)
        self.assertEqual(AuditLog.objects.count(), counts[1] + 1)
        self.assertFalse(Payment.objects.exists())

    def test_real_unique_constraint_race_returns_reference_conflict_without_side_effects(self):
        barrier = Barrier(2)
        original_save = BankRecord.save
        payload = {
            'amount': '100',
            'date': TODAY,
            'account': 'RACE',
            'reference': 'SAME',
            'counterparty': '客户',
            'reason': '同时登记同一银行事实',
        }
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())

        def synchronized_save(bank, *args, **kwargs):
            # Both full_clean/precheck calls finish before either INSERT, proving the real 23505 path.
            if bank._state.adding:
                barrier.wait(timeout=10)
            return original_save(bank, *args, **kwargs)

        def run(role):
            close_old_connections()
            try:
                try:
                    return 201, banking.create(self.users[role], str(uuid.uuid4()), payload)
                except Conflict as exc:
                    self.assertEqual(exc.__cause__.__cause__.pgcode, '23505')
                    self.assertEqual(exc.__cause__.__cause__.diag.constraint_name, 'lean_bank_reference_unique')
                    return 409, exc.detail
            finally:
                close_old_connections()

        # Exercise the DB-constraint fallback for an unsynchronized/legacy writer. Normal API account
        # serialization is covered separately; otherwise the barrier inside INSERT would deadlock by design.
        with (
            patch('apps.business.services.bank_identity.lock_accounts'),
            patch.object(BankRecord, 'save', synchronized_save),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(run, ['admin', 'finance']))
        self.assertEqual(sorted(status for status, _ in results), [201, 409])
        failure = next(detail for status, detail in results if status == 409)
        self.assertIn('reference', failure)
        self.assertIn('此账户和银行流水号已登记', str(failure['reference']))
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertEqual(ActionReceipt.objects.count(), counts[0] + 1)
        self.assertEqual(AuditLog.objects.count(), counts[1] + 1)
        self.assertFalse(Payment.objects.exists())


class DataCheckTests(BusinessFixtures, TestCase):
    """Administrator read-only checklist of historical records that today's rules would reject."""

    CATEGORIES = (
        'duplicate-payments',
        'claim-manual',
        'duplicate-banks',
        'bank-aliases',
        'bank-balance-drift',
        'unmatched-bills',
        'warranty-links',
        'deleted-open',
        'duplicate-settlements',
        'bom-links',
        'unpriced-work',
    )

    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.today = timezone.localdate()
        self.stock = Stock.objects.create(item=self.item, location='主仓', quantity=100, value=10000)

    def checks(self, category=None, *, role='admin', status=200, **params):
        response = self.clients[role].get(
            '/api/business/data-checks/', {**({'category': category} if category else {}), **params}
        )
        self.assertEqual(response.status_code, status, getattr(response, 'data', response))
        return response

    def counts(self):
        return {row['key']: row['count'] for row in self.checks().data['categories']}

    def rows(self, category):
        return self.checks(category, page_size=200).data['results']

    def entry(self, title, *, kind='receivable', amount='1000'):
        return Entry.objects.create(project=self.project, kind=kind, title=title, amount=amount, due_date=self.today)

    def pay(self, entry, amount, reference='', account='基本户', **extra):
        return Payment.objects.create(
            entry=entry,
            amount=amount,
            date=self.today,
            reason=extra.pop('reason', '历史登记'),
            account=account,
            reference=reference,
            **extra,
        )

    def bank(self, reference, amount, account='基本户', **extra):
        return BankRecord.objects.create(
            amount=amount,
            date=extra.pop('date', self.today),
            account=account,
            reference=reference,
            counterparty='客户',
            reason='到账',
            **extra,
        )

    def match(self, bank, payment, amount):
        return BankMatch.objects.create(bank=bank, payment=payment, amount=amount, reason='历史匹配')

    def removed(self, obj):
        return AuditLog.objects.create(
            actor=self.users['admin'],
            operation='record.delete',
            resource=f'{obj._meta.model_name}:{obj.pk}',
            detail={'resource': 'history', 'record': {}, 'reason': '历史删除', 'mode': 'archive'},
        )

    def receipt(self, code, quantity='5'):
        purchase = PurchaseOrder.objects.create(
            code=code, project=self.project, supplier=self.supplier, status='received', due_date=self.today
        )
        line = PurchaseLine.objects.create(
            purchase=purchase, item=self.item, quantity=quantity, unit_price='100', received_quantity=quantity
        )
        move = StockMove.objects.create(
            stock=self.stock,
            project=self.project,
            purchase_line=line,
            kind='receipt',
            quantity=quantity,
            value=Decimal(quantity) * 100,
            received_date=self.today,
            reason='采购收货',
        )
        return purchase, move

    def give_back(self, receipt, quantity):
        return StockMove.objects.create(
            stock=self.stock,
            project=self.project,
            purchase_line=receipt.purchase_line,
            source=receipt,
            kind='purchase_return',
            quantity=-Decimal(quantity),
            value=-Decimal(quantity) * 100,
            reason='采购退货',
        )

    def warranty(self, receipt, quantity, **links):
        return PurchaseWarranty.objects.create(
            receipt=receipt, date=self.today, quantity=quantity, description='报修', **links
        )

    def group(self, index):
        """One hit for every category; groups never share an identity with each other."""
        duplicated = self.entry(f'重复登记款项{index}')
        self.pay(duplicated, '100', f'DUP-{index}')
        self.pay(duplicated, '100', f'DUP-{index}')

        amount = Decimal(300 + index)
        claimed = self.bank(f'CLM-{index}', amount)
        self.match(claimed, self.pay(self.entry(f'认领款项{index}'), amount, f'CLM-{index}'), amount)
        self.pay(self.entry(f'手工款项{index}'), amount, f'CLM-{index}')

        self.bank(f'M-{index}', '500', account=f'核查户{index}')
        self.bank(f'IMPORT-HXB-{index}', '500', account=f'核查户{index}', import_fingerprint=f'fp-{index}')

        # One Huaxia transfer imported as "date:core" and typed again as the core number with another amount.
        self.bank(
            f'{self.today.isoformat()}:HX{index}',
            '410',
            account=f'华夏户{index}',
            import_fingerprint=f'fp-hx-{index}',
            source={'bank': 'HXB', 'original_reference': f'HX{index}'},
        )
        self.bank(f'HX{index}', '401', account=f'华夏户{index}')

        AcceptanceBill.objects.create(
            bill_type=AcceptanceBill.BillType.BANK,
            direction=AcceptanceBill.Direction.IN,
            bill_no=f'539000000000000000000000{index:06d}',
            amount='600',
            trade_date=self.today,
            counterparty='客户',
            project=self.project,
        )

        _, receipt = self.receipt(f'PO-DC-{index}')
        returned = self.give_back(receipt, '2')
        expense = self.entry(f'质保费用{index}', kind='expense', amount='50')
        self.warranty(receipt, '1', returned=returned, expense=expense)
        self.warranty(receipt, '2', returned=returned, expense=expense)

        self.removed(self.entry(f'已删未结款项{index}', amount='100'))
        zero = self.entry(f'已删待确认对账款项{index}', amount='0')
        Reconciliation.objects.create(
            code=f'REC-Z-{index}', entry=zero, kind='settlement', approved_amount='10', reason='待确认'
        )
        self.removed(zero)
        self.removed(self.pay(self.entry(f'未结款项{index}'), '100'))
        self.removed(
            Reconciliation.objects.create(
                code=f'REC-D-{index}',
                entry=self.entry(f'对账款项{index}'),
                kind='settlement',
                approved_amount='10',
                reason='待确认',
            )
        )
        self.removed(self.bank(f'DEL-{index}', '700', account=f'删除户{index}'))
        open_bank = self.bank(f'DM-{index}', '800', account=f'匹配户{index}')
        self.removed(self.match(open_bank, self.pay(self.entry(f'匹配款项{index}'), '100'), '100'))
        self.removed(
            Delivery.objects.create(code=f'DEL-DC-{index}', project=self.project, quantity=1, shipped_date=self.today)
        )

    def test_every_category_lists_its_hits_with_links_and_reasons(self):
        self.group(1)
        self.assertEqual(
            self.counts(),
            {
                'duplicate-payments': 2,
                'claim-manual': 1,
                'duplicate-banks': 2,
                'bank-aliases': 2,
                'bank-balance-drift': 0,
                'unmatched-bills': 1,
                'warranty-links': 2,
                'deleted-open': 7,
                'duplicate-settlements': 0,
                'bom-links': 1,
                'unpriced-work': 0,
            },
        )
        body = self.checks().data
        self.assertEqual(body['category'], 'duplicate-payments')
        self.assertIn('只读核查，不会修改任何数据', body['notice'])
        first = body['results'][0]
        self.assertEqual(
            set(first),
            {
                'category',
                'category_label',
                'record_type',
                'record_type_label',
                'record_id',
                'title',
                'project_code',
                'amount',
                'problem',
                'path',
            },
        )
        self.assertEqual(first['project_code'], self.project.code)
        self.assertEqual(first['amount'], '100.00')
        self.assertIn('可能重复登记', first['problem'])
        self.assertEqual(
            first['path'], f'/finance?section=payments&resource=payments&focus={first["record_id"]}&project=all'
        )

        manual = self.rows('claim-manual')[0]
        self.assertEqual(Payment.objects.get(pk=manual['record_id']).entry.title, '手工款项1')
        self.assertIn('已有 1 条收付款匹配了银行流水', manual['problem'])
        self.assertIn('可能重复计收', manual['problem'])

        banks = self.rows('duplicate-banks')
        self.assertEqual({row['record_type'] for row in banks}, {'bank-records'})
        self.assertIn('本条为手工录入', banks[0]['problem'])
        self.assertIn('本条为导入记录', banks[1]['problem'])
        self.assertTrue(banks[0]['path'].startswith('/finance?section=bank&resource=bank-records&focus='))

        aliases = self.rows('bank-aliases')
        self.assertEqual([row['amount'] for row in aliases], ['410.00', '401.00'])
        self.assertIn('核心流水号「HX1」', aliases[0]['problem'])
        self.assertIn('本条尚未认领、匹配或退回', aliases[1]['problem'])
        self.assertTrue(aliases[1]['path'].startswith('/finance?section=bank&resource=bank-records&focus='))

        warranties = self.rows('warranty-links')
        self.assertIn('同时关联了 2 张质保单', warranties[0]['problem'])
        self.assertIn('关联退货数量 2.000 超过本质保单报修数量 1.000', warranties[0]['problem'])
        self.assertIn('费用「质保费用1」同时关联了 2 张质保单', warranties[0]['problem'])
        self.assertNotIn('超过本质保单报修数量', warranties[1]['problem'])
        purchase = PurchaseOrder.objects.get(code='PO-DC-1')
        self.assertEqual(warranties[0]['path'], f'/purchases?resource=purchases&focus={purchase.pk}')

        deleted = self.rows('deleted-open')
        self.assertEqual(
            [row['record_type'] for row in deleted],
            ['entries', 'entries', 'payments', 'reconciliations', 'bank-records', 'bank-matches', 'deliveries'],
        )
        self.assertTrue(all(row['problem'].startswith('已移入“已删除记录”，但按现行在办规则仍在办') for row in deleted))
        self.assertIn('账款余额 100.00 元尚未结清', deleted[0]['problem'])
        self.assertIn('待确认的对账单', deleted[1]['problem'])
        self.assertIn('余额 900.00 元尚未结清', deleted[2]['problem'])
        self.assertIn('对账单待确认', deleted[3]['problem'])
        self.assertIn('还有 700.00 元未认领或未匹配', deleted[4]['problem'])
        self.assertIn('还有 700.00 元未认领或未匹配', deleted[5]['problem'])
        self.assertIn('交付批次尚未验收', deleted[6]['problem'])
        delivery = Delivery.objects.get(code='DEL-DC-1')
        self.assertEqual(
            deleted[6]['path'],
            f'/projects/{self.project.pk}?tab=deliveries&section=deliveries&resource=deliveries&focus={delivery.pk}',
        )

    def test_bank_aliases_cover_manual_spellings_and_report_used_amount(self):
        day = self.today.isoformat()
        prefixed = self.bank(f'{day}:000777', '-300', account='华夏户')
        raw = self.bank('000777', '-300', account='华夏户')
        self.match(raw, self.pay(self.entry('采购付款', kind='payable'), '200', '000777', account='华夏户'), '200')
        # An older Huaxia import whose stored reference is not "date:core" still carries its core number.
        legacy = self.bank('LEGACY-HX9', '700', account='华夏户', source={'bank': 'HXB', 'original_reference': 'HX9'})
        typed = self.bank(f'{day}:HX9', '700', account='华夏户')
        rows = {row['record_id']: row for row in self.rows('bank-aliases')}
        self.assertEqual(set(rows), {prefixed.pk, raw.pk, legacy.pk, typed.pk})
        self.assertIn(f'银行日期 {day}、核心流水号「000777」', rows[raw.pk]['problem'])
        self.assertIn('本条已认领、匹配或退回 200.00 元', rows[raw.pk]['problem'])
        self.assertIn('本条尚未认领、匹配或退回', rows[prefixed.pk]['problem'])

    def test_records_that_current_rules_accept_are_not_listed(self):
        entry = self.entry('正常款项')
        reversed_payment = self.pay(entry, '100', 'R-1')
        self.pay(entry, '-100', 'R-1', reversal_of=reversed_payment, reason='冲销')
        self.pay(entry, '100', 'R-1')
        self.pay(entry, '100', '')
        self.pay(entry, '100', '')
        # Same reference in another entry is a split of one transfer; a refund is the other direction.
        self.pay(self.entry('拆分款项'), '100', 'R-1')
        self.pay(entry, '-50', 'R-1')
        # All registrations of a claimed transfer are matched.
        bank = self.bank('ALL-MATCHED', '200')
        for title in ('认领一', '认领二'):
            self.match(bank, self.pay(self.entry(title), '100', 'ALL-MATCHED'), '100')
        # Bank groups: two imported rows, a voided manual row, or a different date.
        self.bank('A', '600', account='导入户', import_fingerprint='fp-a')
        self.bank('B', '600', account='导入户', source={'bank': 'ICBC'})
        self.bank('C', '600', account='作废户', void_reason='误录')
        self.bank('D', '600', account='作废户')
        self.bank('E', '600', account='日期户')
        self.bank('F', '600', account='日期户', date=self.today - timedelta(days=1))
        # Huaxia aliases: core reused on another day, other account, voided copy, ICBC voucher, non-date prefix.
        day = self.today.isoformat()
        self.bank(f'{day}:HX-OK', '601', account='华夏户', source={'bank': 'HXB', 'original_reference': 'HX-OK'})
        self.bank('HX-OK', '602', account='华夏户', date=self.today - timedelta(days=1))
        self.bank('HX-OK', '603', account='另一华夏户')
        self.bank(f'{day}:HX-VOID', '604', account='华夏户')
        self.bank('HX-VOID', '605', account='华夏户', void_reason='误录')
        self.bank('IMPORT-ICBC-OK', '606', account='工行户', source={'bank': 'ICBC', 'original_reference': 'V-1'})
        self.bank('V-1', '607', account='工行户')
        self.bank('2026-13-01:HX-BAD', '608', account='华夏户')
        self.bank('HX-BAD', '609', account='华夏户')
        # Warranty linked to its own partial return and expense.
        _, receipt = self.receipt('PO-OK')
        self.warranty(receipt, '2', returned=self.give_back(receipt, '1'), expense=self.entry('质保', kind='expense'))
        # Deleted but ended: settled entry, void statement, accepted delivery out of warranty, restored record.
        settled = self.entry('已结清', amount='100')
        self.pay(settled, '100')
        self.removed(settled)
        self.removed(
            Reconciliation.objects.create(
                code='REC-V', entry=settled, kind='settlement', approved_amount='10', reason='作废', status='void'
            )
        )
        self.removed(
            Delivery.objects.create(
                code='DEL-OK',
                project=self.project,
                quantity=1,
                shipped_date=self.today,
                accepted_date=self.today,
                warranty_until=self.today - timedelta(days=1),
            )
        )
        restored = self.entry('已恢复未结款项', amount='100')
        self.removed(restored)
        AuditLog.objects.create(
            actor=self.users['admin'], operation='record.restore', resource=f'entry:{restored.pk}', detail={}
        )
        # In progress but never deleted.
        self.entry('未删除未结款项', amount='100')
        self.assertEqual(self.counts(), {**dict.fromkeys(self.CATEGORIES, 0), 'bom-links': 1})

    def test_bank_balance_drift_warranty_and_overmatched_bill_checks(self):
        d1 = self.today - timedelta(days=2)
        d2 = self.today
        self.bank(
            'IMP-DRIFT-1',
            '200',
            account='4000091109100670379',
            date=d1,
            source={'bank': 'ICBC', 'balance': '1200.00', 'timestamp': f'{d1.isoformat()} 10:00:00'},
        )
        self.bank(
            'IMP-DRIFT-2',
            '-50',
            account='4000091109100670379',
            date=d2,
            source={'bank': 'ICBC', 'balance': '1150.00', 'timestamp': f'{d2.isoformat()} 16:00:00'},
        )
        stray = self.bank(
            '5 307331002517 20260828 001783764',
            '34000',
            account='4000091109100670379',
            date=self.today - timedelta(days=1),
        )
        drift_rows = self.rows('bank-balance-drift')
        self.assertEqual([r['record_id'] for r in drift_rows], [stray.pk])
        self.assertIn('余额链已连贯不含此笔', drift_rows[0]['problem'])

        # 质保关联了已取消费用或已反审冲回收货时，也能被 warranty-links 检出
        _, receipt = self.receipt('PO-DC-EXT')
        cancelled_exp = self.entry('已取消质保费', kind='expense', amount='80')
        cancelled_exp.cancelled = True
        cancelled_exp.credit_amount = Decimal('80')
        cancelled_exp.save(update_fields=['cancelled', 'credit_amount'])
        StockMove.objects.create(
            stock=self.stock,
            project=self.project,
            purchase_line=receipt.purchase_line,
            source=receipt,
            kind='receipt_reversal',
            quantity=-Decimal('5'),
            value=-Decimal('500'),
            reason='反审冲回',
        )
        w = self.warranty(receipt, '1', expense=cancelled_exp)
        w_rows = [r for r in self.rows('warranty-links') if r['record_id'] == w.pk]
        self.assertEqual(len(w_rows), 1)
        self.assertIn('已被反审冲回', w_rows[0]['problem'])
        self.assertIn('已取消', w_rows[0]['problem'])

        # 超额核销承兑汇票（net_remaining < 0）也会被 unmatched-bills 检出
        bill = AcceptanceBill.objects.create(
            bill_type=AcceptanceBill.BillType.BANK,
            direction=AcceptanceBill.Direction.IN,
            bill_no='539000000000000000000000999999',
            amount='100',
            trade_date=self.today,
            counterparty='客户',
            project=self.project,
        )
        BillMatch.objects.create(
            bill=bill, payment=self.pay(self.entry('超核销'), '120'), amount='120', reason='历史异常'
        )
        b_rows = [r for r in self.rows('unmatched-bills') if r['record_id'] == bill.pk]
        self.assertEqual(len(b_rows), 1)
        self.assertIn('超出票面 20.00 元', b_rows[0]['problem'])

    def test_only_administrators_can_read_or_export(self):
        self.group(1)
        for role in ('finance', 'manager', 'purchaser', 'member'):
            self.checks(role=role, status=403)
            self.checks('deleted-open', role=role, status=403, file_format='csv')
        actor = self.users['finance']
        actor.additional_roles = ['admin']
        actor.save()
        self.assertEqual(self.checks(role='finance').data['categories'][0]['count'], 2)
        self.checks('unknown', status=400)
        self.checks(status=400, file_format='pdf')
        self.assertIn(self.client.get('/api/business/data-checks/').status_code, {401, 403})

    def test_export_uses_chinese_name_and_blocks_formulas(self):
        entry = self.entry('=HYPERLINK("http://bad")')
        self.pay(entry, '100', '+SUM(1)')
        self.pay(entry, '100', '+SUM(1)')
        response = self.checks('duplicate-payments', file_format='csv')
        self.assertIn("filename*=utf-8''", response['Content-Disposition'])
        self.assertIn(quote('历史数据核查_同一款项重复登记的银行收付款_'), response['Content-Disposition'])
        lines = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual(
            lines[0], ['类别', '记录类型', '记录ID', '编号/标题', '项目编号', '金额', '问题说明', '原单路径']
        )
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[1][0], '同一款项重复登记的银行收付款')
        self.assertTrue(lines[1][3].startswith('\'=HYPERLINK("http://bad")'), lines[1][3])
        self.assertEqual(lines[1][5], '100.00')
        self.assertTrue(lines[1][7].startswith('/finance?section=payments'))
        workbook = load_workbook(io.BytesIO(self.checks('duplicate-payments', file_format='xlsx').content))
        values = list(workbook.active.iter_rows(values_only=True))
        self.assertEqual(values[1][5], 100)
        self.assertTrue(values[1][3].startswith("'="))

    def test_checks_are_read_only(self):
        self.group(1)
        models = (Entry, Payment, BankRecord, BankMatch, Reconciliation, PurchaseWarranty, Delivery, StockMove)

        def snapshot():
            return (
                [
                    (model.all_objects.count(), model.all_objects.order_by('-updated_at').values('updated_at').first())
                    for model in models
                ],
                ActionReceipt.objects.count(),
                AuditLog.objects.count(),
            )

        before = snapshot()
        for category in self.CATEGORIES:
            self.checks(category)
            self.checks(category, file_format='csv')
            self.checks(category, file_format='xlsx')
        self.assertEqual(snapshot(), before)

    def test_query_count_does_not_grow_with_problem_records(self):
        def measured():
            total = 0
            for category in self.CATEGORIES:
                with CaptureQueriesContext(connection) as queries:
                    self.checks(category, page_size=200)
                total += len(queries)
            return total

        for index in range(2):
            self.group(index)
        small = measured()
        self.assertEqual(self.counts()['deleted-open'], 14)
        for index in range(2, 10):
            self.group(index)
        self.assertEqual(self.counts()['deleted-open'], 70)
        self.assertEqual(measured(), small)


class DomainReconciliationTests(BusinessFixtures, TestCase):
    """方案 B：采购开放供应商月度对账只读查询/导出（确认仍归财务），销售新增按权限隔离的客户对账。"""

    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))

    def make_client(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def test_supplier_monthly_allows_purchasing_read_and_export_but_blocks_confirm_and_warehouse(self):
        project = self.active_project()
        po = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'quantity': '4', 'unit_price': '125'}],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{po["id"]}/submit/', {})
        self.post('manager', f'purchases/{po["id"]}/approve/', {'reason': '批准'})
        line_id = self.clients['admin'].get(f'/api/business/purchases/{po["id"]}/').data['lines'][0]['id']
        self.post(
            'warehouse',
            f'purchases/{po["id"]}/receive/',
            {'received_date': TODAY, 'lines': [{'line': line_id, 'quantity': '4'}]},
        )

        month = TODAY[:7]
        path = '/api/business/reconciliations/supplier-monthly/'
        pm_buyer = User.objects.create_user(username='pm_buyer_b', password='x', role='purchase_manager')
        buyer_client = self.clients['purchaser']
        pm_buyer_client = self.make_client(pm_buyer)

        for client in (buyer_client, pm_buyer_client):
            resp = client.get(path, {'supplier': self.supplier.pk, 'month': month})
            self.assertEqual(resp.status_code, 200, resp.data)
            self.assertEqual(resp.data['totals']['closing'], '500.00')
            self.assertEqual(len(resp.data['rows']), 1)
            # 支持 CSV 与 XLSX 导出
            csv_resp = client.get(path, {'supplier': self.supplier.pk, 'month': month, 'file_format': 'csv'})
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn('500.00', csv_resp.content.decode('utf-8-sig'))
            xlsx_resp = client.get(path, {'supplier': self.supplier.pk, 'month': month, 'file_format': 'xlsx'})
            self.assertEqual(xlsx_resp.status_code, 200)
            wb = load_workbook(io.BytesIO(xlsx_resp.content))
            self.assertEqual(wb.active.cell(row=2, column=11).value, 500)
            # 采财分离：采购不能确认月度对账，也不能读取通用对账单列表
            confirm_resp = client.post(
                path,
                {
                    'supplier': self.supplier.pk,
                    'month': month,
                    'expected_snapshot': resp.data['snapshot_hash'],
                    'counterparty_balance': '500.00',
                    'reason': '越权确认',
                },
                format='json',
                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            )
            self.assertEqual(confirm_resp.status_code, 403)
            # 采购岗位仅可见供应商对账单，不可见客户应收对账单。
            self.assertEqual(client.get('/api/business/reconciliations/').status_code, 200)

        # 仓管、销售经理、普通成员均不可读供应商月度对账
        for role in ('warehouse', 'sales_manager', 'member'):
            self.assertEqual(
                self.clients[role].get(path, {'supplier': self.supplier.pk, 'month': month}).status_code, 403
            )

    def test_customer_reconciliation_scopes_roles_filters_and_exports(self):
        other_sales = User.objects.create_user(username='other_sales_b', password='x', role='sales_manager')
        other_sales_client = self.make_client(other_sales)
        other_customer = Partner.objects.create(code='CUS-B2', name='乙客户', kind='customer')
        past_due = (date.fromisoformat(TODAY) - timedelta(days=5)).isoformat()
        future_due = (date.fromisoformat(TODAY) + timedelta(days=10)).isoformat()

        # 销售经理 1 签约销售单（含一笔已逾期、一笔未到期且已部分回款）
        s1 = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '甲客户专机',
                'customer': self.customer.pk,
                'manager': self.users['sales_manager'].pk,
                'equipment_quantity': 2,
                'warranty_months': 12,
                'due_date': future_due,
            },
            status=201,
        )
        self.post('sales_manager', f'sales/{s1["id"]}/quote/', {'amount': '10000', 'reason': '报价'})
        signed1 = self.post(
            'sales_manager',
            f'sales/{s1["id"]}/sign/',
            {
                'date': TODAY,
                'manager': self.users['manager'].pk,
                'members': [self.users['member'].pk],
                'milestones': [
                    {'title': '首付款', 'amount': '4000', 'due_date': past_due},
                    {'title': '发货款', 'amount': '6000', 'due_date': future_due},
                ],
            },
        )
        e1_first = Entry.objects.get(project_id=signed1['project'], title='首付款')
        self.post('finance', f'entries/{e1_first.pk}/pay/', {'amount': '1000', 'date': TODAY, 'reason': '部分回款'})

        # 销售经理 2 签约另一客户销售单，交由管理员（非 self.users['manager']）负责项目
        s2_resp = other_sales_client.post(
            '/api/business/sales/',
            {
                'name': '乙客户专机',
                'customer': other_customer.pk,
                'manager': other_sales.pk,
                'equipment_quantity': 1,
                'warranty_months': 12,
                'due_date': future_due,
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(s2_resp.status_code, 201, s2_resp.data)
        s2_id = s2_resp.data['id']
        other_sales_client.post(
            f'/api/business/sales/{s2_id}/quote/',
            {'amount': '5000', 'reason': '报价'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        other_sales_client.post(
            f'/api/business/sales/{s2_id}/sign/',
            {
                'date': TODAY,
                'manager': self.users['admin'].pk,
                'members': [self.users['admin'].pk],
                'milestones': [{'title': '全款', 'amount': '5000', 'due_date': future_due}],
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        url = '/api/business/sales/customer-reconciliation/'
        # 1) 财务看到全部两张销售单（3 条应收节点），按合同计数分页，汇总精确
        fin_data = self.clients['finance'].get(url).data
        self.assertEqual(fin_data['count'], 2)
        self.assertEqual(len(fin_data['results']), 3)
        self.assertEqual(fin_data['totals']['row_count'], 3)
        self.assertEqual(fin_data['totals']['contract_amount'], '15000.00')
        self.assertEqual(fin_data['totals']['paid_amount'], '1000.00')
        self.assertEqual(fin_data['totals']['balance_amount'], '14000.00')
        self.assertEqual(fin_data['totals']['overdue_amount'], '3000.00')

        # 2) 按客户与仅看逾期筛选
        overdue_data = self.clients['finance'].get(url, {'customer': self.customer.pk, 'overdue': 'true'}).data
        self.assertEqual(overdue_data['count'], 1)
        self.assertEqual(overdue_data['results'][0]['title'], '首付款')
        self.assertEqual(overdue_data['results'][0]['balance'], '3000.00')

        # 3) 销售经理严格隔离：只看本人负责的销售单
        sm1_data = self.clients['sales_manager'].get(url).data
        self.assertEqual(sm1_data['count'], 1)
        self.assertEqual(len(sm1_data['results']), 2)
        self.assertEqual({r['sale'] for r in sm1_data['results']}, {s1['id']})
        sm2_data = other_sales_client.get(url).data
        self.assertEqual(sm2_data['count'], 1)
        self.assertEqual(sm2_data['results'][0]['sale'], s2_id)

        # 4) 项目经理只看负责/参与项目，看不到管理员负责的乙客户销售单
        pm_data = self.clients['manager'].get(url).data
        self.assertEqual({r['sale'] for r in pm_data['results']}, {s1['id']})

        # 同一合同的全部节点不被分页拆开：每页 1 个合同时第一页含甲客户合同的两个节点
        paged = self.clients['finance'].get(url, {'page_size': 1}).data
        self.assertEqual(paged['count'], 2)
        self.assertEqual(len({r['sale'] for r in paged['results']}), 1)
        first_sale = paged['results'][0]['sale']
        self.assertEqual(len(paged['results']), 2 if first_sale == s1['id'] else 1)
        second = self.clients['finance'].get(url, {'page_size': 1, 'page': 2}).data
        self.assertNotIn(first_sale, {r['sale'] for r in second['results']})

        # 5) 导出 CSV / XLSX
        csv_resp = self.clients['sales_manager'].get(url, {'file_format': 'csv'})
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.content.decode('utf-8-sig')
        self.assertIn('首付款', csv_text)
        self.assertNotIn('乙客户', csv_text)
        xlsx_resp = self.clients['finance'].get(url, {'file_format': 'xlsx'})
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = load_workbook(io.BytesIO(xlsx_resp.content))
        self.assertGreaterEqual(wb.active.max_row, 4)
        # 同一合同的两个节点：合同级列纵向合并，节点列不合并；合计行保留
        ws = wb.active
        merged = {str(r) for r in ws.merged_cells.ranges}
        first_row = next(r for r in range(2, ws.max_row + 1) if ws.cell(r, 8).value == '首付款')
        for col in ('A', 'B', 'C', 'D', 'E', 'F', 'G', 'Q', 'R'):
            self.assertIn(f'{col}{first_row}:{col}{first_row + 1}', merged)
        self.assertFalse(any(rng.startswith(('H', 'M', 'O')) for rng in merged))
        self.assertEqual(len(merged), 9)
        self.assertEqual(ws.cell(first_row, 1).value, self.customer.name)
        self.assertEqual(ws.cell(first_row + 1, 8).value, '发货款')
        self.assertEqual(ws.cell(ws.max_row, 1).value, '合计')
        self.assertEqual(ws.cell(first_row, 6).value, 10000)

        # 6) 无权限角色拒绝
        for role in ('purchaser', 'warehouse', 'member'):
            self.assertEqual(self.clients[role].get(url).status_code, 403)

    def test_supplier_monthly_ignores_closed_history_for_200_cap_and_allows_positive_rows_with_advances(self):
        project = self.active_project()
        month = TODAY[:7]
        # 1) 造 205 笔无收货/无付款的历史零发生采购应付，不应触碰当月 200 单上限
        old_pos = [
            PurchaseOrder(
                code=f'PO-HIST-{idx:04d}',
                project=project,
                supplier=self.supplier,
                status='approved',
                due_date=date.fromisoformat(TODAY),
                created_by=self.users['purchaser'],
                updated_by=self.users['purchaser'],
            )
            for idx in range(205)
        ]
        PurchaseOrder.objects.bulk_create(old_pos)
        Entry.objects.bulk_create(
            [
                Entry(
                    project=project,
                    purchase=po,
                    kind='payable',
                    title=f'采购 {po.code}',
                    amount=Decimal('100.00'),
                    due_date=date.fromisoformat(TODAY),
                    created_by=self.users['purchaser'],
                    updated_by=self.users['purchaser'],
                )
                for po in old_pos
            ]
        )

        # 2) 本月一笔正向已收货未付采购单（+500）+ 一笔预付负余额采购单（-200）
        po_pos = self.purchase(project, price='100', qty='5')
        self.post(
            'warehouse',
            f'purchases/{po_pos.pk}/receive/',
            {'received_date': TODAY, 'lines': [{'line': po_pos.lines.get().pk, 'quantity': '5'}]},
        )
        po_adv = self.purchase(project, price='100', qty='5')
        prep = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': po_adv.entry.pk,
                'kind': 'prepayment',
                'counterparty_balance': '500.00',
                'approved_amount': '200.00',
                'basis': '合同预付',
                'reason': '预付定金',
            },
            status=201,
        )
        self.post('manager', f'reconciliations/{prep["id"]}/confirm/', {'reason': '核准预付'})
        self.post(
            'finance',
            f'entries/{po_adv.entry.pk}/pay/',
            {'amount': '200.00', 'date': TODAY, 'reason': '付预付款', 'reconciliation': prep['id']},
        )

        path = 'reconciliations/supplier-monthly/'
        self.check_month(month)
        report = self.get('finance', path, {'supplier': self.supplier.pk, 'month': month})
        self.assertEqual(len(report['rows']), 2)
        self.assertEqual(report['totals']['closing'], '300.00')

        confirmed = self.post(
            'finance',
            path,
            {
                'supplier': self.supplier.pk,
                'month': month,
                'expected_snapshot': report['snapshot_hash'],
                'counterparty_balance': '300.00',
                'reason': '核对含预付月结',
            },
        )
        # 正向采购单正常生成 1 笔结算授权，负余额预付单不跨单抵扣并给出提醒
        self.assertEqual(len(confirmed['reconciliations']), 1)
        self.assertTrue(confirmed['requires_advance_review'])
        self.assertEqual(confirmed['advance_count'], 1)
        stmt = Reconciliation.objects.get(pk=confirmed['reconciliations'][0])
        self.assertEqual(stmt.entry_id, po_pos.entry.pk)
        self.assertEqual(stmt.approved_amount, Decimal('500.00'))


class BankAutoMatchTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.enterContext(freeze_today(TODAY))
        self.setup_business()
        self.project = self.active_project()

    def _bank(self, **kwargs):
        defaults = {
            'date': date.fromisoformat(TODAY),
            'account': '622200010001',
            'reference': f'REF-{uuid.uuid4().hex[:8]}',
            'counterparty': self.customer.name,
            'amount': Decimal('100.00'),
            'reason': '往来款',
            'created_by': self.users['finance'],
            'updated_by': self.users['finance'],
        }
        defaults.update(kwargs)
        return BankRecord.objects.create(**defaults)

    def test_recurring_expenses_require_one_full_payment_close_to_the_expense_date(self):
        from apps.business.models import CompanyExpense
        from apps.business.services import bank_suggest

        today = date.fromisoformat(TODAY)
        expense = CompanyExpense.objects.create(
            category='rent', title='厂房租金', payee='园区服务公司', amount=Decimal('3020'), date=today
        )

        def outgoing(name, days):
            return self._bank(
                counterparty=name, amount=-expense.amount, date=today - timedelta(days=days), reason=expense.title
            )

        prior = outgoing('园区服务有限公司', 32)
        wrong = outgoing('其他公司', 0)
        first = outgoing('园区服务有限公司', 31)
        self.assertTrue(bank_suggest.suggest(first)['sure'])
        second = outgoing('园区服务有限公司', 0)
        for row, hint in ((prior, '31 天'), (wrong, '户名'), (first, '同额'), (second, '同额')):
            found = bank_suggest.suggest(row)
            self.assertFalse(found['sure'])
            self.assertIn(hint, found['doubt'])
        preview = self.get('finance', 'bank-records/auto-apply/')
        self.assertEqual(preview['doubt_count'], 4)
        self.assertEqual(preview['ready_count'], 0)
        self.assertFalse(BankMatch.objects.filter(company_expense=expense).exists())

    def test_auto_apply_covers_transfer_salary_expense_non_operating_and_multi_receivable(self):
        from apps.business.models import BankAccount, BankOffset, CompanyExpense, HRPayrollItem, HRPayrollPeriod

        # 1) 内部账户互转（精确本公司对方账号 + 反向等额）
        BankAccount.objects.create(
            account='622200010001',
            bank='ICBC',
            alias='基本户',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        BankAccount.objects.create(
            account='622200020002',
            bank='CCB',
            alias='一般户',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        t_out = self._bank(
            account='622200010001',
            counterparty='本公司一般户',
            amount=Decimal('-8000.00'),
            reason='内部调拨',
            source={'counterparty_account': '622200020002'},
        )
        t_in = self._bank(
            account='622200020002',
            counterparty='本公司基本户',
            amount=Decimal('8000.00'),
            reason='内部调拨',
            source={'counterparty_account': '622200010001'},
        )

        # 2) 已发工资表实发工资代发（part=''）
        period = HRPayrollPeriod.objects.create(
            month='2026-08',
            status=HRPayrollPeriod.Status.PAID,
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        HRPayrollItem.objects.create(
            period=period,
            employee=self.users['member'],
            net_pay=Decimal('12345.67'),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        b_salary = self._bank(counterparty='代发工资专户', amount=Decimal('-12345.67'), reason='2026-08月工资代发')

        # 3) 公司日常运营费用
        expense = CompanyExpense.objects.create(
            category=CompanyExpense.Category.RENT,
            title='8月厂房房租',
            amount=Decimal('6600.00'),
            date=date.fromisoformat(TODAY),
            payee='苏州工业园物业公司',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        b_expense = self._bank(counterparty='苏州工业园物业有限公司', amount=Decimal('-6600.00'), reason='房租转账')

        # 4) 银行手续费 & 结息（非经营往来）
        b_fee = self._bank(counterparty='中国工商银行', amount=Decimal('-15.00'), reason='网银转账手续费')
        b_interest = self._bank(counterparty='中国工商银行', amount=Decimal('42.50'), reason='季度活期结息')
        # 贷款利息不应误判为结息
        b_loan = self._bank(counterparty='中国工商银行', amount=Decimal('42.50'), reason='贷款贴息退回')

        # 5) 客户同一项目两笔未结应收汇总回款（allocate_multi）
        e1 = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='发货款',
            amount=Decimal('1500.00'),
            due_date=date.fromisoformat(TODAY),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        e2 = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='验收款',
            amount=Decimal('2500.00'),
            due_date=date.fromisoformat(TODAY),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        b_multi = self._bank(counterparty=self.customer.name, amount=Decimal('4000.00'), reason='合并回款')

        # 非财务无权预览或执行一键自动匹配
        self.assertEqual(self.clients['purchaser'].get('/api/business/bank-records/auto-apply/').status_code, 403)
        self.post('purchaser', 'bank-records/auto-apply/', {}, status=403)

        # GET 预览：内部互转成对去重，贷款贴息不命中
        preview = self.get('finance', 'bank-records/auto-apply/')
        self.assertEqual(preview['ready_count'], 6)
        self.assertEqual(preview['doubt_count'], 0)
        actions = {row['action'] for row in preview['ready']}
        self.assertEqual(
            actions, {'internal_transfer', 'payroll', 'company_expense', 'non_operating', 'allocate_multi'}
        )

        # POST 一键自动匹配
        res = self.post('finance', 'bank-records/auto-apply/', {})
        self.assertEqual(res['count'], 6)
        self.assertEqual(res['failed'], [])
        self.assertEqual(res['skipped'], [])

        self.assertEqual(banking.remaining(t_out), Decimal('0.00'))
        self.assertEqual(banking.remaining(t_in), Decimal('0.00'))
        self.assertTrue(BankOffset.objects.filter(source=t_in, returned=t_out, kind=BankOffset.Kind.TRANSFER).exists())
        self.assertTrue(BankMatch.objects.filter(bank=b_salary, payroll_period=period, payroll_part='').exists())
        self.assertTrue(BankMatch.objects.filter(bank=b_expense, company_expense=expense).exists())
        self.assertTrue(BankMatch.objects.filter(bank=b_fee, non_operating_kind='bank_fee').exists())
        self.assertTrue(BankMatch.objects.filter(bank=b_interest, non_operating_kind='interest').exists())
        self.assertEqual(banking.remaining(b_loan), Decimal('42.50'))
        self.assertEqual(banking.remaining(b_multi), Decimal('0.00'))
        self.assertEqual(Payment.objects.filter(entry=e1).count(), 1)
        self.assertEqual(Payment.objects.filter(entry=e2).count(), 1)

    def test_auto_apply_skips_wrong_supplier_account_and_previously_reversed_records(self):
        self.supplier.bank_account = '622299990001'
        self.supplier.save(update_fields=['bank_account'])
        po = self.purchase(self.project, price='100', qty='3')
        self.post(
            'warehouse',
            f'purchases/{po.pk}/receive/',
            {'received_date': TODAY, 'lines': [{'line': po.lines.get().pk, 'quantity': '3'}]},
        )
        rec = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': po.entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '300.00',
                'approved_amount': '300.00',
                'basis': '结算',
                'reason': '对账',
            },
            status=201,
        )
        self.post('finance', f'reconciliations/{rec["id"]}/confirm/', {'reason': '确认'})
        # 实际付款账号与供应商档案不一致 → sure=False，必须跳过
        b_wrong_acc = self._bank(
            counterparty=self.supplier.name,
            amount=Decimal('-300.00'),
            reason='付供应商款',
            source={'counterparty_account': '622288889999'},
        )

        # 曾经人工撤销过的流水 → by_hand() 跳过
        e_ok = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='首付款',
            amount=Decimal('500.00'),
            due_date=date.fromisoformat(TODAY),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        b_reverted = self._bank(counterparty=self.customer.name, amount=Decimal('500.00'), reason='客户回款')
        alloc = self.post(
            'finance',
            f'bank-records/{b_reverted.pk}/allocate/',
            {'entry': e_ok.pk, 'amount': '500.00', 'reason': '认领'},
        )
        self.post('finance', f'bank-records/{b_reverted.pk}/unmatch/', {'match': alloc['id'], 'reason': '认错撤销'})

        preview = self.get('finance', 'bank-records/auto-apply/')
        self.assertEqual(preview['ready_count'], 0)
        self.assertEqual(preview['doubt_count'], 1)
        self.assertEqual(preview['manual_count'], 1)
        self.assertIn('尾号 9999', preview['doubt'][0]['reason'])

        res = self.post('finance', 'bank-records/auto-apply/', {})
        self.assertEqual(res['count'], 0)
        self.assertEqual(len(res['skipped']), 1)
        self.assertEqual(res['skipped'][0]['id'], b_wrong_acc.pk)
        self.assertEqual(banking.remaining(b_wrong_acc), Decimal('300.00'))
        self.assertEqual(banking.remaining(b_reverted), Decimal('500.00'))
