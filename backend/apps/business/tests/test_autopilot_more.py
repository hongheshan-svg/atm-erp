"""自动办理规则（第二批）：对账、催票、排计划、来料推迟、补货参数、周报。数据均为虚构。"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.business.models import (
    AutoRecord,
    AutoRule,
    InboxFile,
    InboxFolder,
    Invoice,
    Item,
    MailMessage,
    PurchaseLine,
    StockMove,
    SupplierStatement,
    Task,
)
from apps.business.services import monthly
from apps.business.services.autopilot import plans, runner, stock, weekly
from apps.core import mail
from apps.core.preferences import Comment
from apps.core.tests.mail_server import FakeMail, configure_mail

from .agent_fixtures import AgentFixtures
from .test_autopilot import RuleFixtures
from .test_commercial_chain import freeze_today
from .test_layouts import RecognitionFixtures, book, columns
from .test_mailroom import FakeInbox, letter

PATH = 'apps.business.services.autopilot.'


def open_hours(test, module):
    test.enterContext(patch(f'{PATH}{module}.working_hours', return_value=True))


class StatementTests(RuleFixtures, RecognitionFixtures, TestCase):
    header = ['日期', '送货单号', '采购单号', '品名', '单位', '数量', '含税单价', '金额']

    def setUp(self):
        super().setUp()
        configure_mail()
        self.supplier.email = 'sales@supplier.example.com'
        self.supplier.save()
        self.item.unit = '台'
        self.item.save()
        self.order_ = self.purchase(self.project, '10', '100.00')
        self.receive(4)
        self.folder_ = self.folder('statement', roles=['purchaser'])
        self.rule('statement', 'purchaser')
        open_hours(self, 'statements')

    def receive(self, quantity):
        lines = [{'line': self.order_.lines.get().pk, 'quantity': str(quantity)}]
        self.post('warehouse', f'purchases/{self.order_.pk}/receive/', {'lines': lines})

    def statement(self, *rows):
        rows = [['2026-09-30', 'SH', self.order_.code, '伺服电机', '台', *row] for row in rows]
        return self.put(self.folder_, book([[f'供应商：{self.supplier.name}'], self.header, *rows]), role='purchaser')

    def next_month(self):
        self.enterContext(freeze_today('2026-10-08'))

    def header_bill(self, *numbers, quantity=3):
        rows = [
            [f'供应商：{self.supplier.name}'],
            *[[f'采购单号：{code}'] for code in numbers],
            [*self.header[:2], *self.header[3:]],
            ['2026-09-30', 'SH', '伺服电机', '台', quantity, 100, quantity * 100],
        ]
        return self.put(self.folder_, book(rows), role='purchaser')

    def receive_order(self, order, qty):
        lines = [{'line': order.lines.get().pk, 'quantity': str(qty)}]
        self.post('warehouse', f'purchases/{order.pk}/receive/', {'lines': lines})

    def test_header_po_before_first_receipt_resumes_once_after_month_end(self):
        order = self.purchase(self.active_project(), '3', '100.00')
        row = self.header_bill(order.code)
        self.assertEqual(row['status'], 'pending', row)
        self.assertIn('等待 1 张', row['message'])
        self.assertIn(order.code, row['message'])
        file = InboxFile.objects.get(pk=row['id'])
        self.assertEqual(file.summary['waiting_orders'], [order.pk])
        url = f'inbox/files/{file.pk}/statement/'
        params = {'supplier': self.supplier.pk, 'month': '2026-09', 'kind': order.kind}
        self.assertEqual(self.get('purchaser', url, params)['waiting'], 1)
        with FakeMail() as box:
            self.run_rules()
            self.assertFalse(SupplierStatement.objects.exists())
            self.receive_order(order, 3)
            self.run_rules()
            self.assertFalse(SupplierStatement.objects.exists())
            self.next_month()
            self.run_rules()
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertEqual(self.ai.requests, [])
        current = SupplierStatement.objects.get()
        self.assertEqual(set(current.order_checks), {str(order.pk)})
        self.assertEqual(current.received, 300)
        file.refresh_from_db()
        self.assertEqual(file.status, 'done')
        self.assertNotIn('waiting_orders', file.summary)
        params['snapshot'] = monthly.summary(self.users['purchaser'], self.supplier.pk, '2026-09', order.kind)[
            'snapshot_hash'
        ]
        result = self.get('purchaser', url, params)
        self.assertEqual(result['comparison']['header_order'], order.code)
        self.assertEqual(result['purchases'], [order.pk])

    def test_mixed_received_and_unreceived_orders_hold_entire_batch_until_all_posted(self):
        order = self.purchase(self.active_project(), '3', '100.00')
        row = self.batch((self.order_.code, 4), (order.code, 3))
        self.assertIn('等待 1 张', row['message'])
        with FakeMail() as box:
            with freeze_today('2026-10-08'), patch.object(monthly, 'lock_projects') as lock:
                self.run_rules()
                self.assertFalse(SupplierStatement.objects.exists())
                lock.assert_not_called()
            self.receive_order(order, 3)
            self.next_month()
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertEqual(SupplierStatement.objects.get().received, 700)

    def test_known_split_can_wait_but_new_scope_or_changed_terms_do_not_authorize(self):
        pending = self.purchase(self.active_project(), '3', '100.00')
        pending.code = self.order_.code + '-1'
        pending.source_po = self.order_.code
        pending.save()
        row = self.batch((self.order_.code, 4), (self.order_.code, 3))
        self.assertIn('等待 1 张', row['message'])
        self.receive_order(pending, 3)
        PurchaseLine.objects.filter(purchase_id=self.order_.pk).update(quantity=9)
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertFalse(SupplierStatement.objects.exists())
        self.assertIn('约定数量', self.record(rule='statement').detail)

    def test_waiting_for_first_receipt_does_not_ignore_changed_project_or_permission(self):
        pending = self.purchase(self.active_project(), '3', '100.00')
        self.header_bill(pending.code)
        self.receive_order(pending, 3)
        self.next_month()
        InboxFolder.objects.filter(pk=self.folder_).update(roles=[])
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertFalse(AutoRecord.objects.filter(rule='statement').exists())
        self.assertFalse(SupplierStatement.objects.exists())

    def test_conflicting_header_orders_or_unknown_numbers_do_not_create_a_waiting_batch(self):
        order = self.purchase(self.active_project(), '3', '100.00')
        one = self.header_bill(self.order_.code, order.code)
        two = self.header_bill('PO-UNKNOWN')
        draft = self.purchase(self.active_project(), '3', '100.00', approve=False)
        three = self.header_bill(draft.code)
        raw = book(
            [
                [f'供应商：{self.supplier.name}'],
                ['采购订单号', order.code],
                self.header,
                ['2026-09-30', 'SH', self.order_.code, '伺服电机', '台', 4, 100, 400],
            ]
        )
        four = self.put(self.folder_, raw, role='purchaser')
        ambiguous = book(
            [
                [f'供应商：{self.supplier.name}'],
                ['PO', order.code, self.order_.code],
                [*self.header[:2], *self.header[3:]],
                ['2026-09-30', 'SH', '伺服电机', '台', 3, 100, 300],
            ]
        )
        five = self.put(self.folder_, ambiguous, role='purchaser')
        self.assertIn('抬头', five['message'])
        for row in (one, two, three, four, five):
            self.assertEqual(row['status'], 'pending')
            self.assertNotIn('waiting_orders', InboxFile.objects.get(pk=row['id']).summary)
        self.assertIn('抬头', four['message'])
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertFalse(SupplierStatement.objects.exists())

    def test_after_receipts_catch_up_rechecks_original_without_resending_or_calling_ai(self):
        self.answer = columns('表头', 1, order=0)
        header = [*self.header[:2], '贵司订购凭据', *self.header[3:]]
        rows = [['2026-09-30', 'SH', self.order_.code, '伺服电机', '台', q, 100, q * 100] for q in (4, 6)]
        raw = book([[f'供应商：{self.supplier.name}'], header, *rows])
        file = self.put(self.folder_, raw, role='purchaser')
        self.assertEqual(file['status'], 'pending')
        self.assertEqual(len(self.ai.requests), 1)
        with FakeMail() as box:
            self.run_rules()
            self.assertEqual(len(box.sent), 1)
            self.receive(6)
            self.next_month()
            self.run_rules()
            self.run_rules()
        self.assertEqual(len(box.sent), 1)
        self.assertEqual(len(self.ai.requests), 1)
        self.assertEqual(SupplierStatement.objects.get().received, 1000)
        self.assertEqual(AutoRecord.objects.filter(rule='statement', done=True).count(), 2)
        fresh = InboxFile.objects.get()
        self.assertEqual(fresh.status, 'done')
        self.assertTrue(fresh.summary['matched'])
        self.assertIn('重新核对', fresh.message)
        self.assertNotIn('differences', fresh.summary)

    def test_stale_file_rechecks_only_when_original_unchanged_and_no_newer_revision(self):
        self.statement([4, 100, 400], [6, 100, 600])
        self.receive(6)
        self.batch((self.order_.code, 4), ('PO-NOT-FOUND', 6))
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertFalse(SupplierStatement.objects.exists())
        self.assertFalse(box.sent)
        self.assertIn('更新的来件', self.record(rule='statement').detail)

    def test_changed_original_blocks_registration_and_stale_difference_email(self):
        from pathlib import Path

        file = self.statement([4, 100, 400])
        other = self.other_order()
        diff = self.batch((other.code, 5))
        for pk in (file['id'], diff['id']):
            Path(InboxFile.objects.get(pk=pk).file.path).write_bytes(b'changed')
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertFalse(box.sent)
        self.assertFalse(SupplierStatement.objects.exists())
        self.assertEqual(AutoRecord.objects.filter(rule='statement', done=False, detail__contains='原件').count(), 2)

    def test_recheck_cannot_absorb_a_new_split_of_the_same_original_po(self):
        self.statement([4, 100, 400], [3, 100, 300])
        other = self.other_order()
        other.source_po = self.order_.code
        other.save()
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertFalse(box.sent)
        self.assertFalse(SupplierStatement.objects.exists())
        self.assertIn('分单', self.record(rule='statement').detail)

    def test_inbox_preview_uses_original_batch_and_latest_receipts_not_whole_month(self):
        second = self.other_order()
        self.other_order(2)
        file = self.batch((self.order_.code, 4), (self.order_.code, 6), (second.code, 3))
        url = f'inbox/files/{file["id"]}/statement/'
        user = self.users['purchaser']

        def params():
            report = monthly.summary(user, self.supplier.pk, '2026-09', self.order_.kind)
            return {
                'supplier': self.supplier.pk,
                'month': '2026-09',
                'kind': self.order_.kind,
                'snapshot': report['snapshot_hash'],
            }

        query = params()
        preview = self.get('purchaser', url, query)
        self.assertEqual(set(preview['purchases']), {self.order_.pk, second.pk})
        self.assertEqual(preview['comparison']['ours_total'], '700.00')
        self.assertEqual(preview['pending_file'], file['id'])
        self.get('purchaser', url, dict(query, month='2026-08'), status=409)
        self.receive(6)
        self.get('purchaser', url, query, status=409)
        fresh = self.get('purchaser', url, params())
        self.assertEqual(fresh['comparison']['matched'], 3)
        self.assertEqual(fresh['comparison']['ours_total'], '1300.00')
        self.assertFalse(SupplierStatement.objects.exists())
        InboxFolder.objects.filter(pk=self.folder_).update(roles=[])
        self.get('purchaser', url, params(), status=403)

    def test_trial_statement_creates_no_file_and_cannot_trigger_automatic_check(self):
        row = ['2026-09-30', 'SH', self.order_.code, '伺服电机', '台', 4, 100, 400]
        file = book([[f'供应商：{self.supplier.name}'], self.header, row])
        preview = self.upload(f'inbox/folders/{self.folder_}/upload/', file, role='purchaser', trial='1')
        self.assertIn('完全一致', preview['notes'][0])
        self.assertFalse(InboxFile.objects.exists())
        self.assertFalse(SupplierStatement.objects.exists())

    def test_identical_statement_is_checked_after_the_month_without_waiting_for_invoices(self):
        self.assertEqual(self.statement([4, 100, 400])['status'], 'done')
        self.run_rules()
        self.assertIn('还没结束', self.record(rule='statement').detail)
        self.next_month()
        self.run_rules()
        statement = SupplierStatement.objects.get()
        self.assertEqual((statement.month, statement.created_by), ('2026-09', self.users['purchaser']))
        self.assertTrue(self.record(rule='statement').done)
        # 人撤销以后不再自动登记。
        self.post(
            'purchaser',
            'reconciliations/supplier-monthly/uncheck/',
            {'supplier': self.supplier.pk, 'month': '2026-09', 'reason': '再核对一下'},
        )
        self.run_rules()
        self.assertFalse(SupplierStatement.objects.filter(void_reason='').exists())

    def test_removed_folder_role_stops_automatic_statement(self):
        self.statement([4, 100, 400])
        self.next_month()
        InboxFolder.objects.filter(pk=self.folder_).update(roles=[])
        self.run_rules()
        self.assertFalse(SupplierStatement.objects.exists())
        self.assertFalse(AutoRecord.objects.filter(rule='statement').exists())

    def test_removing_folder_rights_hides_previously_processed_receipt(self):
        self.statement([4, 100, 400])
        self.next_month()
        self.run_rules()
        records = AutoRecord.objects.filter(rule='statement', done=True)
        buyer = self.users['purchaser']
        self.assertTrue(runner._own(records, buyer).exists())
        InboxFolder.objects.filter(pk=self.folder_).update(roles=[])
        self.assertFalse(runner._own(records, buyer).exists())
        self.assertTrue(records.exists())

    def test_goods_received_after_the_comparison_stop_it(self):
        self.statement([4, 100, 400])
        self.receive(1)
        self.next_month()
        self.run_rules()
        self.assertIn('有变动', self.record(rule='statement').detail)
        self.assertFalse(SupplierStatement.objects.exists())

    def other_order(self, qty=3):
        order = self.purchase(self.active_project(), '10', '100.00')
        lines = [{'line': order.lines.get().pk, 'quantity': str(qty)}]
        self.post('warehouse', f'purchases/{order.pk}/receive/', {'lines': lines})
        return order

    def batch(self, *lines, number='SH'):
        rows = [['2026-09-30', number, code, '伺服电机', '台', qty, 100, qty * 100] for code, qty in lines]
        return self.put(self.folder_, book([[f'供应商：{self.supplier.name}'], self.header, *rows]), role='purchaser')

    def test_batches_wait_for_review_then_continue_without_overwriting_or_replaying(self):
        second, third = self.other_order(), self.other_order(2)
        self.assertEqual(self.batch((self.order_.code, 4), (second.code, 3))['status'], 'done')
        self.assertEqual(self.batch((third.code, 2))['status'], 'done')
        self.next_month()
        self.run_rules()
        first = SupplierStatement.objects.get()
        self.assertEqual(set(first.order_checks), {str(self.order_.pk), str(second.pk)})
        self.assertEqual(first.received, 700)
        self.assertIn('上一批', self.record(rule='statement', done=False).detail)
        self.post(
            'purchase_manager',
            'reconciliations/supplier-monthly/review/',
            {
                'supplier': self.supplier.pk,
                'month': '2026-09',
                'review_token': monthly.review_token(first),
                'reason': '核对第一批',
            },
        )
        self.run_rules()
        self.run_rules()
        current = SupplierStatement.objects.get(void_reason='')
        self.assertEqual(current.received, 200)
        self.assertEqual(set(current.order_checks), {str(third.pk)})
        self.assertEqual(set(current.prior_checks), set(first.order_checks))
        self.assertEqual(SupplierStatement.objects.count(), 2)
        self.assertEqual(AutoRecord.objects.filter(rule='statement', done=True).count(), 2)

    def test_original_po_resolves_cross_project_splits_and_ignores_unrelated_receipts(self):
        other = self.other_order()
        self.order_.source_po = self.order_.code
        self.order_.save()
        other.source_po = self.order_.code
        other.code = self.order_.code + '-1'
        other.save()
        self.assertEqual(self.batch((self.order_.code, 4), (self.order_.code, 3))['status'], 'done')
        self.other_order(1)
        self.next_month()
        self.run_rules()
        self.assertEqual(set(SupplierStatement.objects.get().order_checks), {str(self.order_.pk), str(other.pk)})

    def test_reissued_file_does_not_resubmit_rejected_batch(self):
        self.batch((self.order_.code, 4))
        self.next_month()
        self.run_rules()
        first = SupplierStatement.objects.get()
        self.post(
            'purchase_manager',
            'reconciliations/supplier-monthly/reject/',
            {
                'supplier': self.supplier.pk,
                'month': '2026-09',
                'review_token': monthly.review_token(first),
                'reason': '退回核实',
            },
        )
        self.batch((self.order_.code, 4), number='SH2')
        self.run_rules()
        self.assertEqual(SupplierStatement.objects.count(), 1)
        self.assertIn('历史批次', self.record(rule='statement', done=False).detail)

    def test_unnamed_supplier_attachment_to_ai_header_to_erp_review(self):
        from django.core.files.storage import default_storage

        self.rule('mail_file', 'purchaser')
        self.answer = columns('表头', 1, order=0)
        data = book(
            [
                ['九月对账单'],
                [f'供应商：{self.supplier.name}'],
                [*self.header[:2], '贵司订购凭据', *self.header[3:]],
                ['2026-09-30', 'SH', self.order_.code, '伺服电机', '台', 4, 100, 400],
            ]
        )
        path = default_storage.save('protected/mail/statement', data)
        MailMessage.objects.create(
            number='<statement>',
            received_at=timezone.now(),
            sender=self.supplier.email,
            subject='本月附件',
            body='请查收',
            partner=self.supplier,
            attachments=[{'name': '09.xlsx', 'size': data.size, 'file': path}],
        )
        self.next_month()
        self.run_rules()
        self.run_rules()
        self.assertTrue(self.record(rule='mail_file').done, self.record(rule='mail_file').detail)
        self.assertEqual(InboxFile.objects.get().summary['read_by'], 'columns')
        self.assertEqual(len(self.ai.requests), 1)
        self.assertIn('贵司订购凭据', self.sent())
        self.assertNotIn(self.order_.code, self.sent())
        self.assertNotIn('伺服电机', self.sent())
        current = SupplierStatement.objects.get()
        self.assertEqual(current.review_status, 'pending_review')
        self.assertEqual(set(current.order_checks), {str(self.order_.pk)})
        self.assertEqual(current.received, 400)

    def test_unsafe_ai_column_does_not_replace_original_cells_or_send(self):
        self.answer = columns('表头', 1, order=99)
        data = book(
            [
                [f'供应商：{self.supplier.name}'],
                [*self.header[:2], '客户引用', *self.header[3:]],
                ['2026-09-30', 'SH', self.order_.code, '伺服电机', '台', 4, 100, 400],
            ]
        )
        file = self.put(self.folder_, data, role='purchaser')
        self.assertEqual(file['status'], 'pending')
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertFalse(SupplierStatement.objects.exists())

    def test_unknown_po_or_missing_number_keeps_entire_file_for_review(self):
        for code in ('', 'PO-NOT-FOUND'):
            self.assertEqual(self.batch((self.order_.code, 4), (code, 1))['status'], 'pending')
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertFalse(SupplierStatement.objects.exists())

    def test_older_difference_cannot_be_mailed_after_correction(self):
        self.statement([5, 100, 500])
        self.statement([4, 100, 400])
        self.next_month()
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertEqual(SupplierStatement.objects.count(), 1)

    def test_differences_omit_the_other_project_and_stop_after_receipt_change(self):
        other = self.other_order()
        self.statement([5, 100, 500])
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(len(box.sent), 1)
        self.assertNotIn(other.code, box.sent[0].body)
        self.batch((self.order_.code, 6))
        self.receive(2)
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertIn('有变动', self.record(rule='statement', done=False).detail)

    def test_different_sender_or_legacy_scope_cannot_authorize_submission(self):
        self.statement([4, 100, 400])
        file = InboxFile.objects.get()
        InboxFile.objects.filter(pk=file.pk).update(mailed_from='unrelated@example.com')
        self.next_month()
        self.run_rules()
        self.assertIn('发件邮箱', self.record(rule='statement').detail)
        file.summary.pop('batches')
        InboxFile.objects.filter(pk=file.pk).update(mailed_from='', summary=file.summary)
        self.run_rules()
        self.assertIn('旧文件', self.record(rule='statement').detail)
        self.assertFalse(SupplierStatement.objects.exists())

    def test_differences_are_mailed_once(self):
        self.statement([5, 100, 500])
        with FakeMail() as box:
            self.run_rules()
            self.run_rules()
        self.assertEqual(len(box.sent), 1)
        self.assertEqual(box.sent[0].to, ['sales@supplier.example.com'])
        self.assertIn('数量不同：对方 5，系统 4', box.sent[0].body)
        self.assertTrue(self.record(rule='statement').done)
        self.assertEqual(InboxFile.objects.get().status, 'pending')

    def test_unclear_statement_is_never_mailed(self):
        rows = [['2026-09-30', 'SH', self.order_.code, '伺服电机', '台', 5, 100, 500]]
        header = [*self.header[:6], '单价', '金额']
        self.put(self.folder_, book([[f'供应商：{self.supplier.name}'], header, *rows]), role='purchaser')
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])

    def test_uncertain_letter_is_not_sent_again(self):
        self.statement([5, 100, 500])
        with FakeMail(drop=['sales@supplier.example.com']):
            self.run_rules()
        self.assertIn('不确定', self.record(rule='statement').detail)
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(box.sent, [])
        self.assertFalse(self.record(rule='statement').done)

    def test_refused_letter_is_tried_again(self):
        self.statement([5, 100, 500])
        with FakeMail(refuse=True):
            self.run_rules()
        self.assertIn('没有自动发出', self.record(rule='statement').detail)
        with FakeMail() as box:
            self.run_rules()
        self.assertEqual(len(box.sent), 1)


class InvoiceTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        configure_mail()
        self.supplier.email = 'sales@supplier.example.com'
        self.supplier.save()
        self.project = self.active_project()
        self.rule('invoice', 'finance', days=15)
        open_hours(self, 'invoices')
        self.order_ = self.purchase(self.project, '10', '100.00')
        lines = [{'line': self.order_.lines.get().pk, 'quantity': '4'}]
        self.post('warehouse', f'purchases/{self.order_.pk}/receive/', {'lines': lines})

    def later(self, days):
        self.enterContext(freeze_today(date.today() + timedelta(days=days)))

    def chase(self):
        with FakeMail() as box:
            self.run_rules()
        return box.sent

    def test_chase_preview_is_read_only_and_respects_already_sent(self):
        self.later(16)
        self.get('warehouse', 'auto-rules/', {'preview': 'invoice'}, status=403)
        with FakeMail() as box:
            result = self.get('admin', 'auto-rules/', {'preview': 'invoice'})['results']
            self.assertEqual(result[0]['orders'], [self.order_.code])
            self.assertFalse(box.sent)
        self.assertEqual(len(self.chase()), 1)
        again = self.get('admin', 'auto-rules/', {'preview': 'invoice'})['results']
        self.assertIn('不重复', again[0]['reason'])
        self.assertFalse(self.chase())

    def test_supplier_is_asked_weekly_after_the_waiting_days(self):
        self.assertEqual(self.chase(), [])
        self.later(16)
        sent = self.chase()
        self.assertEqual(len(sent), 1)
        self.assertIn(f'采购单 {self.order_.code}｜未开票 400.00 元', sent[0].body)
        self.assertEqual(self.chase(), [])
        for week in range(1, 5):
            self.later(16 + 7 * week)
            sent += self.chase()
        self.assertEqual(len(sent), 4)
        self.assertIn('请你联系对方', AutoRecord.objects.get(rule='invoice', done=False).detail)

    def test_monthly_supplier_is_asked_only_after_the_check(self):
        type(self.order_).objects.update(payment_term='month30')
        self.later(16)
        self.assertEqual(self.chase(), [])
        month = f'{date.today():%Y-%m}'
        path = 'reconciliations/supplier-monthly/'
        [row] = self.get('purchaser', path, {'month': month})['rows']
        data = {'supplier': self.supplier.pk, 'month': month, 'expected_snapshot': row['check_hash']}
        sent = self.post('purchaser', path + 'check/', data)
        data['review_token'] = sent['review_token']
        # 采购员提交后待采购经理复核，尚未复核通过前仍不向供应商催票。
        self.assertEqual(self.chase(), [])
        self.post('purchase_manager', path + 'review/', data)
        [sent] = self.chase()
        self.assertIn(f'采购单 {self.order_.code}｜已对账 400.00 元', sent.body)

    def test_no_letter_when_no_invoice_is_expected_or_it_arrived(self):
        self.later(16)
        self.supplier.invoice_type = 'none'
        self.supplier.save()
        self.assertEqual(self.chase(), [])
        self.supplier.invoice_type = ''
        self.supplier.save()
        self.invoice(purchase=self.order_, project=self.project)
        self.assertEqual(self.chase(), [])

    def invoice(self, **values):
        return Invoice.objects.create(
            **{
                'direction': 'input',
                'invoice_number': '26319000000000000001',
                'invoice_date': date.today(),
                'partner': self.supplier,
                'amount': '400.00',
                **values,
            }
        )

    def test_historical_unlinked_invoice_stops_chase_without_reposting(self):
        inv = self.invoice()
        Invoice.objects.filter(pk=inv.pk).update(
            created_at=AutoRule.objects.get(name='invoice').since - timedelta(days=2)
        )
        self.later(35)
        preview = self.get('admin', 'auto-rules/', {'preview': 'invoice'})['results']
        self.assertIn('暂缓催票', preview[0]['reason'])
        for _ in range(2):
            self.assertFalse(self.chase())
        self.assertEqual(AutoRecord.objects.filter(rule='invoice', done=False).count(), 1)
        inv.refresh_from_db()
        self.assertIsNone(inv.purchase_id)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_stale_invoice_target_is_rechecked_before_automatic_link(self):
        from apps.business.services import invoices

        invoice = self.invoice(note=self.order_.code)
        other = self.purchase(self.active_project())
        preview = invoices.match_suggestions(self.users['finance'])
        self.assertEqual(preview['results'][0]['target'], self.order_.pk)
        Invoice.objects.filter(pk=invoice.pk).update(note=other.code)
        with patch.object(invoices, 'match_suggestions', return_value=preview):
            self.run_rules()
        invoice.refresh_from_db()
        self.assertIsNone(invoice.purchase_id)
        self.assertFalse(self.record(rule='invoice').done)
        self.run_rules()
        invoice.refresh_from_db()
        self.assertEqual(invoice.purchase_id, other.pk)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_automatic_link_rechecks_the_original_even_when_target_is_unchanged(self):
        from apps.business.services import invoices

        inv = self.invoice(note=self.order_.code)
        preview = invoices.match_suggestions(self.users['finance'])
        Invoice.objects.filter(pk=inv.pk).update(note=f'{self.order_.code} 原票有误，请核实')
        with patch.object(invoices, 'match_suggestions', return_value=preview):
            self.run_rules()
        inv.refresh_from_db()
        self.assertIsNone(inv.purchase_id)
        self.assertFalse(self.record(rule='invoice').done)

    def test_registered_invoice_is_linked_when_only_one_order_fits(self):
        invoice = self.invoice(note=self.order_.code)
        self.run_rules()
        invoice.refresh_from_db()
        self.assertEqual(invoice.purchase, self.order_)
        self.assertTrue(self.record(rule='invoice').done)

    def test_invoice_naming_several_orders_is_shared_automatically(self):
        other = self.purchase(self.active_project(), '10', '30.00')
        invoice = self.invoice(note=f'{self.order_.code}，{other.code}', amount='1300.00')
        self.run_rules()
        shares = {part.entry.purchase: part.amount for part in invoice.allocations.select_related('entry__purchase')}
        self.assertEqual(shares, {self.order_: 1000, other: 300})
        self.assertTrue(self.record(rule='invoice').done)

    def test_reply_to_the_letter_is_recognised(self):
        self.later(16)
        sent = self.chase()
        company = mail.Company.objects.get(pk=1)
        company.mail_settings |= {'receive': True, 'imap_host': 'imap.example.com', 'imap_port': 993}
        company.save()
        from apps.business.services import mailroom

        box = self.enterContext(FakeInbox())
        box.put(letter('sales@supplier.example.com', '旧信', number='<old@x>'))
        mailroom.collect()
        box.put(letter('other@example.com', '发票已寄', reply=sent[0].extra_headers['Message-ID']))
        mailroom.collect()
        message = MailMessage.objects.get()
        self.assertEqual((message.owner, message.partner), (self.users['finance'], self.supplier))


class FilingTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.sale = self.project.sale

    def output(self, number='OLD-SALE', amount='10000.00', note=None):
        return Invoice.objects.create(
            direction='output',
            partner=self.customer,
            invoice_number=number,
            invoice_date=date.today(),
            amount=Decimal(amount),
            note=self.sale.code if note is None else note,
        )

    def settled_source(self, inv, entry, reason=None):
        from apps.business.models import BankMatch, BankRecord, Payment

        bank = BankRecord.objects.create(
            date=inv.invoice_date,
            account='验收专户',
            reference=f'TEST-{inv.pk}',
            counterparty=inv.partner.name,
            amount=inv.amount if inv.direction == 'output' else -inv.amount,
            reason=reason or f'发票号码：{inv.invoice_number}',
        )
        payment = Payment.objects.create(entry=entry, date=bank.date, amount=inv.amount, reason='历史收付款')
        return BankMatch.objects.create(payment=payment, bank=bank, amount=payment.amount, reason='原有核销')

    def test_settled_preview_is_independent_and_links_only_proven_entry_among_equal_contracts(self):
        from apps.business.models import BankMatch, CompanyExpense, Payment
        from apps.core import ai

        self.active_project()
        inv = self.output('00123456789012345678', note='')
        entry = self.project.entries.get(kind='receivable')
        link = self.settled_source(inv, entry)
        params = {'preview': 'invoice_filing', 'settled': '1'}
        self.get('finance', 'auto-rules/', params, status=403)
        with patch.object(ai, 'ask') as model, FakeMail() as box:
            self.assertEqual(self.get('admin', 'auto-rules/', {'preview': 'invoice_filing'})['ready'], 0)
            preview = self.get('admin', 'auto-rules/', params)
            self.assertEqual((preview['verified'], preview['ready']), (1, 1), preview)
            self.assertIn('完整数电票号', preview['results'][0]['basis'])
            self.rule('invoice_filing', 'finance', history=True)
            self.run_rules()
            self.rule('invoice_filing', 'finance', settled=True)
            self.run_rules()
            inv.refresh_from_db()
            self.assertIsNone(inv.sale_id)
            self.rule('invoice_filing', 'finance', history=True, settled=True)
            self.run_rules()
            self.run_rules()
            self.assertFalse(box.sent)
            model.assert_not_called()
        inv.refresh_from_db()
        self.assertEqual((inv.sale_id, inv.entry_id, inv.project_id), (self.sale.pk, entry.pk, self.project.pk))
        record = self.record(rule='invoice_filing', done=True)
        self.assertEqual(record.data['settled']['match'], link.pk)
        self.assertEqual(
            (Payment.objects.count(), BankMatch.objects.count(), CompanyExpense.objects.count()), (1, 1, 0)
        )

    def test_settled_purchase_requires_original_not_a_similar_open_po(self):
        from apps.business.models import Payment

        po = self.purchase(self.project, '5', '100')
        self.purchase(self.active_project(), '5', '100')
        inv = Invoice.objects.create(
            partner=self.supplier,
            direction='input',
            invoice_number='00881234567890123456',
            invoice_date=date.today(),
            amount=Decimal('500'),
        )
        self.settled_source(inv, po.entry)
        self.rule('invoice_filing', 'finance', settled=True, history=True)
        self.run_rules()
        inv.refresh_from_db()
        self.assertEqual((inv.purchase_id, inv.entry_id, inv.project_id), (po.pk, po.entry.pk, po.project_id))
        self.assertEqual(Payment.objects.count(), 1)

    def test_settled_verification_holds_conflicts_partial_references_and_reversed_match(self):
        from apps.business.models import BankMatch, BankRecord
        from apps.business.services.autopilot import filing

        inv = self.output('00000000000000002345', note='')
        link = self.settled_source(inv, self.project.entries.get(kind='receivable'))
        self.rule('invoice_filing', 'finance', settled=True, history=True)
        setting = AutoRule.objects.select_related('actor').get(name='invoice_filing')

        def ready():
            return [row for row in filing.plan(setting.actor, settled=True) if row['ready']]

        before = ready()[0]
        bank = BankRecord.objects.filter(pk=link.bank_id)
        for reason in (
            '历史货款',
            '发票号：00002345',
            '发票号：' + inv.invoice_number + '0',
            '作废发票号：' + inv.invoice_number,
        ):
            bank.update(reason=reason)
            self.assertFalse(ready(), reason)
        bank.update(reason=link.bank.reason, project_id=self.active_project().pk)
        self.assertFalse(ready())
        bank.update(project=None, date=inv.invoice_date - timedelta(days=91))
        self.assertFalse(ready())
        bank.update(date=inv.invoice_date, needs_review=True)
        self.assertFalse(ready())
        bank.update(needs_review=False)
        Invoice.objects.filter(pk=inv.pk).update(note='有疑问')
        self.assertFalse(ready())
        Invoice.objects.filter(pk=inv.pk).update(note='')
        other = self.output('OTHER', amount='10')
        self.assertFalse(ready())
        Invoice.objects.filter(pk=other.pk).update(void_reason='作废')
        self.assertEqual(len(ready()), 1)
        BankMatch.objects.create(
            bank_id=link.bank_id, payment_id=link.payment_id, amount=-inv.amount, reversal_of=link, reason='撤销核销'
        )
        self.assertTrue(filing._file(setting, before, None))
        self.assertFalse(ready())
        self.run_rules()
        inv.refresh_from_db()
        self.assertIsNone(inv.sale_id)
        self.assertFalse(AutoRecord.objects.filter(rule='invoice_filing', done=True).exists())

    def test_preview_and_independent_history_switch_link_only_original_invoices(self):
        from apps.business.models import CompanyExpense, Payment
        from apps.core import ai
        from apps.core.models import AuditLog

        first = self.purchase(self.project, '10', '100.00')
        second = self.purchase(self.active_project(), '10', '30.00')
        received = Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            invoice_number='OLD-BUY',
            invoice_date=date.today(),
            amount=Decimal('1300.00'),
            note=f'{first.code}，{second.code}',
        )
        issued = self.output()
        self.get('manager', 'auto-rules/', {'preview': 'invoice_filing'}, status=403)
        self.rule('invoice_filing', 'warehouse', status=400)
        with patch.object(ai, 'ask') as model, FakeMail() as box:
            preview = self.get('admin', 'auto-rules/', {'preview': 'invoice_filing'})
            self.assertEqual((preview['count'], preview['ready']), (2, 2), preview)
            self.assertFalse(AutoRecord.objects.exists())
            self.rule('invoice_filing', 'finance')
            self.run_rules()
            self.assertFalse(AuditLog.objects.filter(operation='invoice.link').exists())
            self.rule('invoice_filing', 'finance', history=True)
            self.run_rules()
            self.run_rules()
            model.assert_not_called()
            self.assertFalse(box.sent)
        issued.refresh_from_db()
        self.assertEqual((issued.sale, issued.entry.project), (self.sale, self.project))
        self.assertEqual({p.entry.purchase: p.amount for p in received.allocations.all()}, {first: 1000, second: 300})
        self.assertEqual(Invoice.objects.count(), 2)
        self.assertEqual(AutoRecord.objects.filter(rule='invoice_filing', done=True).count(), 2)
        self.assertEqual(AuditLog.objects.filter(operation='invoice.link', actor=self.users['finance']).count(), 2)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(CompanyExpense.objects.exists())

    def test_claimed_balances_ambiguous_references_and_manual_annotations_are_not_automatic(self):
        self.rule('invoice_filing', 'finance')
        self.rule('invoice', 'finance')
        self.output()
        self.output('OTHER')
        purchase = self.purchase(self.project, '10', '100.00')
        bought = Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            invoice_number='BUY',
            invoice_date=date.today(),
            amount=Decimal('1000.00'),
            note=f'{purchase.code} 原票有误',
        )
        self.run_rules()
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())
        bought.refresh_from_db()
        self.assertIsNone(bought.purchase_id)
        self.assertTrue(self.record(rule='invoice_filing', key='review').detail)
        Invoice.objects.filter(invoice_number='OTHER').update(void_reason='退票')
        self.run_rules()
        self.assertEqual(Invoice.objects.get(sale=self.sale).invoice_number, 'OLD-SALE')
        self.assertFalse(Invoice.objects.filter(purchase=purchase).exists())

    def test_legacy_suffix_needs_a_verified_origin_then_uses_only_received_shares(self):
        from apps.business.models import Payment
        from apps.business.services import invoices

        first = self.purchase(self.project, '10', '100.00')
        second = self.purchase(self.active_project(), '10', '100.00')
        second.code = first.code + '-1'
        second.save(update_fields=['code'])
        for order, qty in ((first, '2'), (second, '3')):
            self.post(
                'warehouse',
                f'purchases/{order.pk}/receive/',
                {'lines': [{'line': order.lines.get().pk, 'quantity': qty}]},
            )
        self.rule('invoice_filing', 'finance', history=True)
        invoice = Invoice.objects.create(
            partner=self.supplier,
            direction='input',
            amount=Decimal('500'),
            invoice_number='ONE-PO',
            note=first.code,
            invoice_date=date.today(),
        )
        self.run_rules()
        self.assertIn('后缀', self.record(rule='invoice_filing', key='review').detail)
        self.assertFalse(invoice.allocations.exists())
        self.post(
            'purchaser',
            'purchases/original-po/',
            {
                'items': [{'id': second.pk, 'supplier': self.supplier.pk, 'original_po': first.code}],
                'reason': '核对供应商原件',
            },
        )
        orders = type(first).objects.filter(pk__in=[first.pk, second.pk])
        terms = first.payment_term
        orders.update(payment_term='month30')
        self.run_rules()
        self.assertFalse(invoice.allocations.exists())
        orders.update(payment_term=terms)
        Invoice.objects.filter(pk=invoice.pk).update(amount=Decimal('500.01'))
        self.assertFalse(invoices.match_suggestions(self.users['finance'])['results'])
        Invoice.objects.filter(pk=invoice.pk).update(amount=Decimal('500'))
        self.run_rules()
        self.run_rules()
        shares = {p.entry.purchase_id: p.amount for p in invoice.allocations.all()}
        self.assertEqual(shares, {first.pk: 200, second.pk: 300})
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertEqual(StockMove.objects.filter(kind='receipt').count(), 2)
        self.assertFalse(Payment.objects.exists())

    def test_period_filing_opt_in_rechecks_siblings_and_links_only_existing_invoice_once(self):
        from apps.business.models import CompanyExpense, Payment
        from apps.business.services.autopilot import filing
        from apps.core.models import AuditLog

        order = self.purchase(self.project, '10', '100.00')
        self.post(
            'warehouse', f'purchases/{order.pk}/receive/', {'lines': [{'line': order.lines.get().pk, 'quantity': '4'}]}
        )
        today = timezone.localdate()
        month = f'{today:%Y-%m}'
        path = 'reconciliations/supplier-monthly/'
        [row] = self.get('purchaser', path, {'month': month})['rows']
        data = {'supplier': self.supplier.pk, 'month': month, 'expected_snapshot': row['check_hash']}
        sent = self.post('purchaser', path + 'check/', data)
        self.post('purchase_manager', path + 'review/', {**data, 'review_token': sent['review_token']})

        def bill(number):
            return Invoice.objects.create(
                direction='input',
                partner=self.supplier,
                invoice_date=today,
                invoice_number=number,
                amount=Decimal('400'),
                note=f'{today:%Y年%m月}货款',
            )

        invoice = bill('FIRST')
        params = {'preview': 'invoice_filing', 'monthly': '1'}
        self.get('finance', 'auto-rules/', params, status=403)
        self.assertEqual(self.get('admin', 'auto-rules/', {'preview': 'invoice_filing'})['ready'], 0)
        preview = self.get('admin', 'auto-rules/', params)
        self.assertEqual((preview['ready'], preview['by_month']), (1, 1), preview)
        self.rule('invoice_filing', 'finance', history=True)
        self.run_rules()
        self.rule('invoice_filing', 'finance', monthly=True)
        self.run_rules()
        self.assertFalse(Invoice.objects.filter(purchase=order).exists())
        self.rule('invoice_filing', 'finance', monthly=True, history=True)
        setting = AutoRule.objects.select_related('actor').get(name='invoice_filing')
        before = filing.plan(setting.actor, monthly=True)[0]
        sibling = bill('SECOND')
        self.assertTrue(filing._file(setting, before, None))
        self.assertEqual(self.get('admin', 'auto-rules/', params)['ready'], 0)
        self.assertFalse(Invoice.objects.filter(purchase=order).exists())
        self.post('finance', f'invoices/{sibling.pk}/void/', {'reason': '重复开票'})
        self.run_rules()
        self.run_rules()
        invoice.refresh_from_db()
        self.assertEqual((invoice.purchase_id, invoice.entry_id), (order.pk, order.entry.pk))
        self.assertEqual(self.record(rule='invoice_filing', done=True).data['billing_month'], month)
        self.assertEqual(AuditLog.objects.filter(operation='invoice.link').count(), 1)
        self.assertFalse(CompanyExpense.objects.exists())
        self.assertFalse(Payment.objects.exists())

    def test_grouped_history_waits_for_named_purchase_and_resumes_once_after_approval(self):
        from apps.business.models import CompanyExpense, Payment
        from apps.business.services.autopilot import filing
        from apps.core import ai
        from apps.core.models import AuditLog

        order = self.purchase(self.project, '10', '100.00', approve=False)
        for n, amount in enumerate(('300', '700')):
            Invoice.objects.create(
                direction='input',
                partner=self.supplier,
                invoice_number=f'HOLD-{n}',
                invoice_date=date.today(),
                amount=Decimal(amount),
                note=order.code,
            )
        with patch.object(ai, 'ask') as model:
            self.rule('invoice_filing', 'finance', history=True, grouped=True, assist=True)
            self.run_rules()
            rows = filing.plan(self.users['finance'], grouped=True)
            self.assertEqual(len(rows), 2)
            self.assertFalse(any(r['ready'] or r['assist'] for r in rows))
            self.assertIn(order.code, rows[0]['reason'])
            self.assertFalse(Invoice.objects.filter(purchase=order).exists())
            report = self.get('finance', 'invoices/match/')
            self.assertEqual(report['unmatched'][0]['po_status'][order.code], '待批准')
            self.post('manager', f'purchases/{order.pk}/approve/')
            order.refresh_from_db()
            self.run_rules()
            self.run_rules()
            model.assert_not_called()
        self.assertEqual(Invoice.objects.filter(purchase=order, entry=order.entry).count(), 2)
        self.assertEqual(AuditLog.objects.filter(operation='invoice.link').count(), 2)
        self.assertFalse(self.get('finance', 'invoices/match/')['unmatched'])
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(CompanyExpense.objects.exists())

    def test_grouped_history_exact_split_purchases_and_sales_only_once(self):
        from apps.business.models import CompanyExpense, Payment
        from apps.core import ai
        from apps.core.models import AuditLog

        order = self.purchase(self.project, '10', '100.00')
        for n, amount in enumerate(('399.99', '600.01')):
            Invoice.objects.create(
                direction='input',
                partner=self.supplier,
                invoice_number=f'IN-{n}',
                invoice_date=date.today(),
                amount=Decimal(amount),
                note=order.code,
            )
        self.output('SPLIT-1', '4000')
        self.rule('invoice_filing', 'finance', grouped=True)
        self.output('SPLIT-2', '6000')
        with patch.object(ai, 'ask') as model:
            self.run_rules()
            self.assertFalse(AuditLog.objects.filter(operation='invoice.link').exists())
            self.rule('invoice_filing', 'finance', history=True)
            self.run_rules()
            self.assertFalse(AuditLog.objects.filter(operation='invoice.link').exists())
            params = {'preview': 'invoice_filing', 'grouped': '1'}
            self.get('finance', 'auto-rules/', params, status=403)
            preview = self.get('admin', 'auto-rules/', params)
            self.assertEqual((preview['ready'], preview['batches']), (4, 2), preview)
            self.assertTrue(all('整组' in row['basis'] for row in preview['results']))
            self.assertFalse(Invoice.objects.filter(project=self.project).exists())
            self.rule('invoice_filing', 'finance', history=True, grouped=True)
            self.run_rules()
            self.run_rules()
            model.assert_not_called()
        self.assertEqual(Invoice.objects.filter(sale=self.sale, project=self.project).count(), 2)
        self.assertEqual(Invoice.objects.filter(purchase=order, entry=order.entry).count(), 2)
        self.assertEqual(AutoRecord.objects.filter(rule='invoice_filing', done=True).count(), 4)
        self.assertEqual(AuditLog.objects.filter(operation='invoice.link', actor=self.users['finance']).count(), 4)
        self.assertFalse(CompanyExpense.objects.exists())
        self.assertFalse(Payment.objects.exists())

    def test_grouped_uses_existing_invoices_and_never_skips_monthly_review(self):
        from apps.business.services.autopilot import filing

        order = self.purchase(self.project, '10', '100.00')
        terms = order.payment_term
        Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            invoice_number='HISTORY',
            invoice_date=date.today(),
            amount=Decimal('350'),
            purchase=order,
            entry=order.entry,
            project=self.project,
        )
        for n, amount in enumerate(('150', '500')):
            Invoice.objects.create(
                direction='input',
                partner=self.supplier,
                invoice_number=f'NEXT-{n}',
                invoice_date=date.today(),
                amount=Decimal(amount),
                note=order.code,
            )
        self.rule('invoice_filing', 'finance', grouped=True, history=True)
        type(order).objects.filter(pk=order.pk).update(payment_term='month30')
        self.run_rules()
        self.assertEqual(Invoice.objects.filter(purchase=order).count(), 1)
        type(order).objects.filter(pk=order.pk).update(payment_term=terms)
        preview = filing.preview(self.users['finance'], grouped=True)
        self.assertEqual((preview['count'], preview['ready'], preview['batches']), (2, 2, 1), preview)
        self.run_rules()
        self.assertEqual(Invoice.objects.filter(purchase=order).count(), 3)
        self.assertEqual(AutoRecord.objects.filter(rule='invoice_filing', done=True).count(), 2)

    def test_grouped_stale_sibling_and_second_failure_do_not_partially_link(self):
        from apps.business.services import invoices
        from apps.business.services.autopilot import filing
        from apps.core.api import Conflict
        from apps.core.models import AuditLog

        self.rule('invoice_filing', 'finance', grouped=True, history=True)
        self.output('ONE', '3000')
        second = self.output('TWO', '7000')
        setting = AutoRule.objects.select_related('actor').get(name='invoice_filing')
        row = filing.plan(setting.actor, grouped=True)[0]
        self.assertTrue(row['ready'])
        Invoice.objects.filter(pk=second.pk).update(note=self.sale.code + ' 原票有误')
        self.assertTrue(filing._file(setting, row, None))
        self.assertFalse(Invoice.objects.filter(sale=self.sale).exists())
        self.assertFalse(any(r['ready'] for r in filing.plan(setting.actor, grouped=True)))
        Invoice.objects.filter(pk=second.pk).update(note=self.sale.code)
        original = invoices._link

        def fail_second(user, inv, *args, **kwargs):
            if inv.pk == second.pk:
                raise Conflict('第二张票核对失败')
            return original(user, inv, *args, **kwargs)

        with patch.object(invoices, '_link', side_effect=fail_second) as link:
            self.run_rules()
            self.assertEqual(link.call_count, 2)
        self.assertFalse(AuditLog.objects.filter(operation='invoice.link').exists())
        self.assertFalse(Invoice.objects.filter(sale=self.sale).exists())
        self.assertEqual(
            AutoRecord.objects.filter(rule='invoice_filing', done=False, detail__contains='第二张').count(), 2
        )
        self.run_rules()
        self.assertEqual(Invoice.objects.filter(sale=self.sale).count(), 2)

    def test_grouped_never_uses_a_subset_or_another_project(self):
        from apps.business.services.autopilot import filing
        from apps.core.models import Company

        self.rule('invoice_filing', 'finance', grouped=True)
        actor = self.users['finance']
        first = self.output('SUB-1', '4000')
        second = self.output('SUB-2', '6000')
        extra = self.output('SUB-3', '0.01')
        self.assertFalse(any(row['ready'] for row in filing.plan(actor, grouped=True)))
        Invoice.objects.filter(pk=extra.pk).update(void_reason='作废')
        self.assertTrue(all(row['ready'] for row in filing.plan(actor, grouped=True)))
        with patch.object(filing, 'LIMIT', 1):
            self.assertFalse(any(row['ready'] for row in filing.plan(actor, grouped=True)))
        Invoice.objects.filter(pk=second.pk).update(project=self.active_project())
        self.run_rules()
        self.assertFalse(Invoice.objects.filter(sale=self.sale).exists())
        Invoice.objects.filter(pk=second.pk).update(project=None)
        Invoice.objects.filter(pk=first.pk).update(invoice_date=date.today() - timedelta(days=1))
        Company.objects.update_or_create(pk=1, defaults={'locked_through': date.today() - timedelta(days=1)})
        self.assertFalse(any(row['ready'] for row in filing.plan(actor, grouped=True)))
        self.run_rules()
        self.assertFalse(Invoice.objects.filter(sale=self.sale).exists())

    def test_reference_or_permission_change_prevents_stale_run(self):
        from apps.business.services.autopilot import filing

        self.rule('invoice_filing', 'finance', history=True)
        original = self.output()
        setting = AutoRule.objects.select_related('actor').get(name='invoice_filing')
        plan = filing.plan(setting.actor)
        Invoice.objects.filter(pk=original.pk).update(note='需复核')
        self.assertTrue(filing._file(setting, plan[0], None))
        Invoice.objects.filter(pk=original.pk).update(note=self.sale.code)
        self.rule('invoice_filing', 'finance', enabled=False)
        filing.run(setting)
        self.rule('invoice_filing', 'finance', history=True)
        self.users['finance'].role = 'member'
        self.users['finance'].save()
        self.run_rules()
        original.refresh_from_db()
        self.assertIsNone(original.sale_id)
        self.assertFalse(AutoRecord.objects.filter(done=True).exists())

    def test_model_only_analyzes_authorized_new_ambiguous_invoices_once_then_waits_for_confirmation(self):
        from apps.business.models import ChatItem, Payment
        from apps.business.services.chat import items, reconcile
        from apps.core import ai

        self.active_project()
        self.output('BEFORE', amount='600', note='启用前不发送')
        self.rule('invoice_filing', 'finance', assist=True)
        target = self.output('AFTER', amount='600', note='本月自动化设备')
        decision = {
            'invoice_id': target.pk,
            'action': 'link_sale',
            'target_id': self.sale.pk,
            'confidence': 'medium',
            'reason': '客户注明设备用途',
        }
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', return_value=[{'results': [decision]}]) as model,
        ):
            self.run_rules()
            self.run_rules()
            self.assertEqual(model.call_count, 1)
            self.assertNotIn('启用前不发送', str(model.call_args))
            self.assertIn('本月自动化设备', str(model.call_args))
            self.assertEqual(model.call_args.kwargs['actor'], self.users['finance'])
            self.assertEqual(model.call_args.kwargs['purpose'], 'invoice-match')
            card = ChatItem.objects.get(kind='invoice_link')
            self.assertIn('模型建议', card.detail)
            self.assertTrue(reconcile._invoice_current(self.users['finance'], card))
            self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())
            self.assertIn('不是发给你的', items.press(self.users['member'], card.pk, 'ok')[1])
            self.assertIn('已关联 1 张', items.press(self.users['finance'], card.pk, 'ok')[1])
            self.output('NEXT', amount='600', note='明天再分析')
            self.run_rules()
            self.assertEqual(model.call_count, 1)
        self.assertEqual(Invoice.objects.get(sale=self.sale).pk, target.pk)
        self.assertFalse(Payment.objects.exists())

    def test_changed_sale_during_model_answer_cannot_bind_a_stale_target(self):
        from apps.business.models import ChatItem
        from apps.core import ai
        from apps.core.models import AuditLog

        self.active_project()
        self.rule('invoice_filing', 'finance', assist=True)
        row = self.output('CHANGE', '600', '设备配套')
        decision = {
            'action': 'link_sale',
            'target_id': self.sale.pk,
            'invoice_id': row.pk,
            'confidence': 'high',
            'reason': '型号一致',
        }

        def changed(*args, **kwargs):
            type(self.sale).objects.filter(pk=self.sale.pk).update(name='已变更的合同')
            return [{'results': [decision]}]

        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', side_effect=changed),
        ):
            self.run_rules()
        card = ChatItem.objects.get(kind='invoice_link')
        self.assertEqual(card.status, ChatItem.Status.CLOSED)
        self.assertEqual(AuditLog.objects.get(operation='autorule.invoice_result').detail['offered'], 0)
        self.assertTrue(AuditLog.objects.filter(operation='autorule.invoice_scan').exists())
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())

    def test_disabling_while_waiting_for_the_provider_drops_the_reply(self):
        from apps.business.models import ChatItem
        from apps.core import ai

        self.active_project()
        self.rule('invoice_filing', 'finance', assist=True)
        row = self.output('CHANGED', '500', '设备附件')

        def disable(*args, **kwargs):
            AutoRule.objects.filter(name='invoice_filing').update(enabled=False)
            return [
                {
                    'results': [
                        {
                            'action': 'link_sale',
                            'invoice_id': row.pk,
                            'target_id': self.sale.pk,
                            'confidence': 'high',
                            'reason': '候选',
                        }
                    ]
                }
            ]

        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', side_effect=disable) as model,
        ):
            self.run_rules()
            model.assert_called_once()
        self.assertFalse(ChatItem.objects.filter(kind='invoice_link').exists())
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())

    def test_scheduled_model_card_is_hidden_after_disabling_and_invalid_answers_cannot_write(self):
        from apps.business.models import ChatItem
        from apps.business.services.chat import items
        from apps.core import ai

        self.active_project()
        self.rule('invoice_filing', 'finance', assist=True)
        good = self.output('GOOD', '600', '设备配套')
        bad = self.output('BAD', '700', '附件配套')
        answer = {'action': 'link_sale', 'confidence': 'high', 'reason': '用途相符'}
        decisions = [
            {**answer, 'invoice_id': good.pk, 'target_id': self.sale.pk},
            {**answer, 'invoice_id': bad.pk, 'target_id': 9999999},
        ]
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', return_value=[{'results': decisions}]),
        ):
            self.run_rules()
        user = self.users['finance']
        card = ChatItem.objects.get(kind='invoice_link')
        self.assertEqual([r['invoice'] for r in card.payload['items']], [good.pk])
        self.assertTrue(items.open_for(user).filter(pk=card.pk).exists())
        rules = self.get('admin', 'auto-rules/')['rules']
        result = next(row['last_analysis'] for row in rules if row['name'] == 'invoice_filing')
        self.assertEqual((result['requested'], result['received'], result['offered']), (2, 2, 1))
        self.rule('invoice_filing', 'finance', assist=False)
        self.assertFalse(items.open_for(user).filter(pk=card.pk).exists())
        self.assertIn('权限', items.press(user, card.pk, 'ok')[1])
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())


class ScheduleTests(SimpleTestCase):
    def test_dates_run_backwards_from_delivery_and_avoid_weekends(self):
        dates = plans.schedule(date(2026, 9, 1), date(2026, 12, 26))
        order = ['design_3d', 'design_standard_bom', 'purchase_other', 'assembly_install', 'test_auto']
        self.assertEqual([dates[code] for code in order], sorted(dates[code] for code in order))
        self.assertEqual(dates['shipping_dispatch'], date(2026, 12, 26))
        self.assertGreater(dates['site_acceptance'], dates['shipping_dispatch'])
        self.assertTrue(all(day.weekday() < 5 for code, day in dates.items() if code != 'shipping_dispatch'))


class PlanTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.rule('plan', 'general_manager')

    def signed(self, days=100):
        project = self.active_project()
        project.sale.due_date = None if days is None else self.today(days)
        project.sale.save()
        project.refresh_from_db()
        type(project).objects.filter(pk=project.pk).update(due_date=project.sale.due_date)
        return project

    def test_signed_project_gets_a_plan_with_people_from_the_last_one(self):
        first = self.signed()
        self.run_rules()
        self.assertEqual(first.tasks.count(), 20)
        self.assertEqual(set(first.tasks.values_list('assignee', flat=True)), {first.manager_id})
        self.assertEqual(first.tasks.get(milestone='shipping_dispatch').due_date, self.today(100))
        first.tasks.filter(milestone='assembly_install').update(assignee=self.users['member'])
        first.tasks.filter(milestone='test_auto').update(assignee=self.users['production_manager'])
        second = self.signed()
        second.members.set([self.users['member']])
        self.run_rules()
        self.assertEqual(second.tasks.get(milestone='assembly_install').assignee, self.users['member'])
        self.assertEqual(second.tasks.get(milestone='test_auto').assignee_id, second.manager_id)
        self.assertIn('不是本项目成员', self.record(key=f'plan:{second.pk}').detail)
        self.run_rules()
        self.assertEqual(second.tasks.count(), 20)
        # 项目经理在自己的工作台也能看到。
        self.assertEqual(len(self.get('manager', 'auto-records/')['results']), 2)

    def test_no_due_date_or_too_close_is_left(self):
        self.signed(None)
        self.signed(5)
        self.run_rules()
        details = ' '.join(AutoRecord.objects.values_list('detail', flat=True))
        self.assertIn('没有填交期', details)
        self.assertIn('不到 14 天', details)
        self.assertFalse(Task.objects.exists())


class DelayTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project, self.bom = self.shortage(days=10)
        self.order_ = self.order(self.project, due=5)
        PurchaseLine.objects.filter(purchase=self.order_).update(bom_line=self.bom)
        self.install = self.task('assembly', 12, milestone='assembly_install')
        self.early = self.task('assembly', 3)
        self.design = self.task('design', 15)
        self.rule('delay', 'general_manager')

    def task(self, kind, days, **values):
        return Task.objects.create(
            project=self.project,
            title=f'{kind}{days}',
            kind=kind,
            assignee=self.users['member'],
            due_date=self.today(days),
            **values,
        )

    def postpone(self, days):
        data = {'note': '供应商推迟', 'line': self.order_.lines.get().pk, 'due_date': self.today(days).isoformat()}
        self.post('purchaser', f'purchases/{self.order_.pk}/expedite/', data)

    def due(self, task):
        task.refresh_from_db()
        return task.due_date

    def test_transferred_project_removes_old_managers_automation_access(self):
        self.postpone(17)
        self.run_rules()
        row = self.get('manager', 'auto-records/')['results'][0]
        self.project.members.remove(self.users['manager'])
        type(self.project).objects.filter(pk=self.project.pk).update(manager=self.users['general_manager'])
        self.assertEqual(self.get('manager', 'auto-records/')['results'], [])
        self.post('manager', f'auto-records/{row["id"]}/apply/', status=404)
        self.assertEqual(self.due(self.install), self.today(12))

    def test_late_material_proposes_dates_and_the_manager_applies_them(self):
        self.postpone(9)
        self.run_rules()
        self.assertFalse(AutoRecord.objects.exists())
        self.postpone(17)
        self.run_rules()
        row = self.get('manager', 'auto-records/')['results'][0]
        self.assertEqual((row['apply_label'], len(row['proposal'])), ('按建议改期', 1))
        self.assertEqual(self.due(self.install), self.today(12))
        self.assertEqual(Comment.objects.count(), 1)
        self.run_rules()
        self.assertEqual(Comment.objects.count(), 1)
        self.post('member', f'auto-records/{row["id"]}/apply/', status=404)
        self.post('manager', f'auto-records/{row["id"]}/apply/')
        self.assertGreaterEqual(self.due(self.install), self.today(19))
        self.assertEqual((self.due(self.early), self.due(self.design)), (self.today(3), self.today(15)))
        self.post('manager', f'auto-records/{row["id"]}/apply/', status=409)
        self.run_rules()
        self.assertTrue(self.record(rule='delay').done)
        # 又推迟一次，重新提出。
        moved = self.due(self.install)
        self.postpone(30)
        self.run_rules()
        row = self.record(rule='delay')
        self.assertFalse(row.done)
        # 第一次晚 7 天已经顺延，这次晚 20 天只补 13 天（遇周末顺到周一）。
        extra = (date.fromisoformat(row.data['proposal'][0]['after']) - moved).days
        self.assertIn(extra, (13, 14, 15))

    def test_changed_task_stops_the_whole_batch(self):
        self.task('test', 14)
        self.postpone(17)
        self.run_rules()
        Task.objects.filter(pk=self.install.pk).update(due_date=self.today(13))
        self.post('manager', f'auto-records/{self.record().pk}/apply/', status=409)
        self.assertEqual(Task.objects.get(kind='test').due_date, self.today(14))
        # 人已经改过，不再一直挂着。
        self.run_rules()
        self.assertTrue(self.record().done)

    def test_note_disappears_when_the_date_is_good_again(self):
        self.postpone(17)
        self.run_rules()
        self.postpone(8)
        self.run_rules()
        self.assertFalse(AutoRecord.objects.exists())


class StockTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.big = Item.objects.create(code='BIG', name='大变化', unit='件', lead_days=2, safety_stock=5)
        Item.objects.filter(pk=self.item.pk).update(lead_days=10, safety_stock=100)

    def rules(self, leads, usage):
        self.enterContext(patch.object(stock, 'lead_days', return_value=leads))
        self.enterContext(patch.object(stock, 'daily_usage', return_value=usage))
        self.rule('stock', 'purchaser')
        self.run_rules()

    def test_small_changes_are_saved_and_large_ones_wait(self):
        self.rules({self.item.pk: 12, self.big.pk: 20}, {self.item.pk: Decimal('5'), self.big.pk: Decimal('1')})
        self.item.refresh_from_db()
        self.big.refresh_from_db()
        self.assertEqual((self.item.lead_days, self.item.safety_stock), (12, Decimal('90')))
        self.assertEqual((self.big.lead_days, self.big.safety_stock), (2, Decimal('5')))
        row = AutoRecord.objects.get(done=False)
        self.assertEqual(len(row.data['proposal']), 2)
        self.post('purchaser', f'auto-records/{row.pk}/apply/')
        self.big.refresh_from_db()
        self.assertEqual((self.big.lead_days, self.big.safety_stock), (20, Decimal('30')))
        self.run_rules()
        self.assertEqual(AutoRecord.objects.count(), 2)

    def test_items_without_safety_stock_never_start_being_stocked(self):
        Item.objects.filter(pk=self.item.pk).update(safety_stock=0)
        self.rules({}, {self.item.pk: Decimal('5')})
        self.item.refresh_from_db()
        self.assertEqual(self.item.safety_stock, 0)
        self.assertFalse(AutoRecord.objects.filter(done=False).exists())

    def test_lead_days_and_usage_come_from_real_records(self):
        project = self.active_project()
        for quantity in ('2', '2', '2'):
            purchase = self.purchase(project, quantity, '1.00')
            type(purchase).objects.filter(pk=purchase.pk).update(order_date=self.today(-7))
            lines = [{'line': purchase.lines.get().pk, 'quantity': quantity}]
            self.post('warehouse', f'purchases/{purchase.pk}/receive/', {'lines': lines})
        self.assertEqual(stock.lead_days(self.today()), {self.item.pk: 7})
        received = StockMove.objects.filter(kind='receipt').first()
        for _ in range(3):
            StockMove.objects.create(
                stock=received.stock, project=project, kind='issue', quantity=-1, value=-1, reason='领料'
            )
        self.assertEqual(stock.daily_usage(self.today()), {self.item.pk: Decimal('3') / 30})


class WeeklyTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.active_project()
        for role in ('general_manager', 'manager', 'member', 'sales_manager'):
            self.users[role].wecom_userid = role
            self.users[role].save()
        self.rule('weekly', 'general_manager')

    def run_at(self, moment, *, enabled=True, sent=1):
        now = timezone.make_aware(datetime.fromisoformat(moment))
        with (
            patch.object(weekly, 'timezone', SimpleNamespace(localtime=lambda: now)),
            patch('apps.core.wecom.settings_snapshot', return_value={'enabled': enabled}),
            patch('apps.core.wecom.send_card', return_value={'sent': sent}) as card,
        ):
            self.run_rules()
        return card

    def test_everyone_gets_their_own_report_once_on_friday(self):
        self.run_at('2026-12-24T17:00').assert_not_called()
        self.run_at('2026-12-25T16:00').assert_not_called()
        self.run_at('2026-12-25T17:00', sent=0)
        card = self.run_at('2026-12-25T17:05')
        got = {call.args[0][0].username: call.args for call in card.call_args_list}
        self.assertEqual(set(got), {self.users['general_manager'].username, self.users['manager'].username})
        self.assertIn('经营周报', got[self.users['general_manager'].username][1])
        self.assertIn('项目周报', got[self.users['manager'].username][1])
        self.assertTrue(all(len(args[2].encode()) <= 512 for args in got.values()))
        self.run_at('2026-12-25T17:10').assert_not_called()

    def test_without_wecom_it_says_so(self):
        self.run_at('2026-12-25T17:00', enabled=False).assert_not_called()
        self.assertIn('企业微信', self.record(rule='weekly').detail)


class OptionTests(RuleFixtures, AgentFixtures, TestCase):
    def test_days_and_percent_are_whole_numbers(self):
        self.setup_business()
        self.rule('invoice', 'finance', days='x', status=400)
        self.rule('invoice', 'finance', days=400, status=400)
        self.rule('stock', 'purchaser', percent=101, status=400)
        self.rule('invoice', 'finance', days='20')
        self.assertEqual(AutoRule.objects.get().options, {'days': 20})


class ReadinessTests(RuleFixtures, AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def test_gaps_name_what_is_missing_and_disappear_once_filled(self):
        self.supplier.email = ''
        self.supplier.save()
        self.purchase(self.project, '1', '10.00', over_bom_reason='备件')
        result = self.get('admin', 'auto-rules/')
        progress = result['activity']['progress']
        self.assertEqual((progress['recognized'], progress['handled'], progress['blocked']), (0, 0, 0))
        self.assertIn('岗位风险研判', str(result['activity']['calls']))
        rows, rules = result['gaps'], {row['name']: row for row in result['rules']}
        # 财务只有一个人，推荐他；能批采购的有好几个，不替管理员选。
        self.assertEqual(rules['invoice']['suggested'], self.users['finance'].pk)
        self.assertIsNone(rules['purchase']['suggested'])
        text = '\n'.join(row['title'] for row in rows)
        self.assertIn(self.supplier.name, text)
        self.assertIn('没有绑定企业微信', text)
        self.assertIn(f'{len(runner.RULES)} 条自动办理规则没有启用', text)
        self.supplier.email = 'supplier@example.com'
        self.supplier.save()
        text = '\n'.join(row['title'] for row in self.get('admin', 'auto-rules/')['gaps'])
        self.assertNotIn('有采购的供应商没有邮箱', text)
