import csv
import io

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import Workbook
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.business.models import Entry, Task
from apps.business.services import transfers
from apps.business.tests.support import force_status
from apps.core.api import Conflict
from apps.core.models import ActionReceipt, AuditLog

from .test_commercial_chain import TODAY, BusinessFixtures


class ImportDedupTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def preview(self, resource, rows, *, actor=None, xlsx=False, legacy=False):
        columns = transfers.LEGACY_SCHEMAS[resource][1] if legacy else transfers.SCHEMAS[resource][1]
        values = [[label for label, _ in columns], *[[row.get(key, '') for _, key in columns] for row in rows]]
        if xlsx:
            book, stream = Workbook(), io.BytesIO()
            for row in values:
                book.active.append(row)
            book.save(stream)
            book.close()
        else:
            stream = io.StringIO()
            csv.writer(stream).writerows(values)
        content = stream.getvalue()
        upload = SimpleUploadedFile(
            'renamed.xlsx' if xlsx else 'rows.csv', content if isinstance(content, bytes) else content.encode()
        )
        return transfers.preview(actor or self.users['admin'], resource, upload)

    def expense(self, **overrides):
        return {'project': self.project.code, 'title': '差旅费用', 'amount': '10', 'due_date': TODAY, **overrides}

    def confirm(self, preview, *, actor=None, resource='entries', **kwargs):
        self.assertTrue(preview['can_import'], preview)
        return transfers.confirm(actor or self.users['admin'], resource, preview['token'], **kwargs)

    def work(self, **overrides):
        # 整批内容查重用工时验证：费用、收付款、对账已改为逐笔查重。
        if not hasattr(self, 'task'):
            self.task = Task.objects.create(
                project=self.project, title='设计', kind='design', assignee=self.users['manager']
            )
        return {
            'task': str(self.task.pk),
            'user': 'manager',
            'date': TODAY,
            'hours': '1',
            'reason': '设计',
            **overrides,
        }

    def test_success_only_and_same_token_or_request_key_are_idempotent(self):
        from apps.business.models import TimeEntry

        before = ActionReceipt.objects.count()
        first = self.preview('time', [self.work()])
        self.assertIsNone(first['duplicate_import'])
        self.assertEqual(ActionReceipt.objects.count(), before)
        self.assertIsNone(self.preview('time', [self.work()])['duplicate_import'])
        result = self.confirm(first, resource='time', key='request-one')
        self.assertEqual(self.confirm(first, resource='time', key='request-two', allow_duplicate=True), result)
        second = self.preview('time', [self.work()])
        self.assertTrue(second['duplicate_import'])
        self.assertEqual(self.confirm(second, resource='time', key='request-one'), result)
        with self.assertRaises(Conflict):
            self.confirm(second, resource='time', key='request-three')
        self.assertEqual(TimeEntry.objects.count(), 1)
        repeated = self.confirm(second, resource='time', key='request-three', allow_duplicate=True)
        self.assertNotEqual(repeated['results'], result['results'])
        self.assertEqual(self.confirm(second, resource='time', key='another-retry'), repeated)
        self.assertEqual(TimeEntry.objects.count(), 2)

    def test_equivalent_formats_headers_order_blanks_whitespace_and_numbers_match(self):
        original = self.preview('time', [self.work(reason='住宿'), self.work(reason='差旅')])
        self.confirm(original, resource='time')
        equivalent = self.preview(
            'time',
            [self.work(reason=' 差旅 ', hours=1.0), {}, self.work(reason='住宿', hours='1.00')],
            xlsx=True,
        )
        self.assertTrue(equivalent['can_import'], equivalent)
        self.assertTrue(equivalent['duplicate_import'])
        with self.assertRaises(Conflict):
            self.confirm(equivalent, resource='time')
        changed = self.preview('time', [self.work(reason='住宿', hours='2'), self.work(reason='差旅')])
        self.assertIsNone(changed['duplicate_import'])

    def test_business_ownership_and_resource_are_part_of_content(self):
        self.confirm(self.preview('entries', [self.expense()]))
        other = self.active_project()
        another_project = self.preview('entries', [self.expense(project=other.code)])
        self.assertIsNone(another_project['duplicate_import'])
        self.confirm(another_project)
        task = self.preview(
            'tasks', [{'project': self.project.code, 'kind': 'design', 'title': '差旅费用', 'assignee': 'manager'}]
        )
        self.assertIsNone(task['duplicate_import'])

    def test_original_po_across_files_and_projects_preserves_prior_receipt(self):
        from apps.business.models import PurchaseOrder, StockMove

        row = {
            'group': 'G1',
            'code': 'EXT-101',
            'project': self.project.code,
            'supplier': self.supplier.code,
            'item': self.item.code,
            'quantity': '2',
            'unit_price': '3.524',
            'due_date': TODAY,
        }
        self.confirm(self.preview('purchases', [row]), resource='purchases')
        root = PurchaseOrder.objects.get(code=row['code'])
        self.post('admin', f'purchases/{root.pk}/submit/')
        self.post('manager', f'purchases/{root.pk}/approve/')
        self.post(
            'warehouse', f'purchases/{root.pk}/receive/', {'lines': [{'line': root.lines.get().pk, 'quantity': 2}]}
        )
        before = StockMove.objects.get(purchase_line__purchase=root)
        other, third = self.active_project(), self.active_project()
        batch = [{**row, 'project': p.code} for p in (other, third)]
        preview = self.preview('purchases', batch, xlsx=True)
        root.refresh_from_db()
        self.assertEqual(root.source_po, '')
        self.confirm(preview, resource='purchases')
        orders = PurchaseOrder.objects.filter(source_po=row['code'])
        self.assertEqual(set(orders.values_list('project_id', flat=True)), {self.project.pk, other.pk, third.pk})
        self.assertEqual(orders.filter(status='draft').count(), 2)
        self.assertEqual(StockMove.objects.get(purchase_line__purchase__in=orders).pk, before.pk)
        self.assertEqual(self.get('warehouse', 'purchases/', {'search': row['code']})['count'], 3)
        self.assertFalse(self.preview('purchases', [{**batch[0], 'quantity': '1'}])['can_import'])
        self.assertEqual(orders.count(), 3)

    def test_purchase_group_labels_enum_aliases_and_numeric_cells_are_normalized(self):
        row = {
            'project': self.project.code,
            'supplier': self.supplier.code,
            'due_date': TODAY,
            'group': 'A',
            'item': self.item.code,
            'quantity': '2.000',
            'unit_price': '10.00',
            'payment_term': '月结30天',
        }
        self.confirm(self.preview('purchases', [row]), resource='purchases')
        second = self.preview(
            'purchases',
            [
                {
                    **row,
                    'group': 'renamed',
                    'quantity': 2,
                    'unit_price': 10,
                    'payment_term': 'month30',
                    'payment_days': '30',
                }
            ],
            xlsx=True,
            legacy=True,
        )
        self.assertTrue(second['can_import'], second)
        self.assertTrue(second['duplicate_import'])

    def test_people_aliases_and_default_time_owner_are_normalized(self):
        task = Task.objects.create(project=self.project, title='设计', kind='design', assignee=self.users['manager'])
        row = {'task': str(task.pk), 'date': TODAY, 'hours': '1', 'reason': '设计'}
        self.users['manager'].display_name = '项目经理'
        self.users['manager'].save()
        first = self.preview('time', [row], actor=self.users['manager'])
        self.confirm(first, resource='time', actor=self.users['manager'])
        equivalent = self.preview(
            'time', [{**row, 'user': '项目经理（manager）', 'hours': '1.00'}], actor=self.users['admin']
        )
        self.assertTrue(equivalent['duplicate_import'])
        different_owner = self.preview('time', [row], actor=self.users['admin'])
        self.assertIsNone(different_owner['duplicate_import'])

    def test_other_user_warning_contains_no_receipt_person_or_result_details(self):
        first = self.preview('entries', [self.expense()])
        self.confirm(first)
        other = User.objects.create_user(username='private-operator', display_name='另一财务', role='finance')
        preview = self.preview('entries', [self.expense()], actor=other)
        self.assertIsNone(preview['duplicate_import'])
        [row] = preview['duplicate_rows']
        self.assertEqual(row['kind'], 'suspect')
        self.assertNotIn('admin', row['message'])
        self.assertNotIn('results', preview)
        with self.assertRaises(ValidationError):
            self.confirm(first, actor=other)

    def test_invalid_preview_or_confirmation_records_no_success_and_rolls_back_earlier_rows(self):
        invalid = self.preview('entries', [self.expense(amount='-1')])
        self.assertFalse(invalid['can_import'])
        self.assertIsNone(invalid['duplicate_import'])
        other = self.active_project()
        rows = [self.expense(), self.expense(project=other.code)]
        good = self.preview('entries', rows)
        force_status(other, 'closed')
        receipts, audits = ActionReceipt.objects.count(), AuditLog.objects.count()
        with self.assertRaises(ValidationError) as failed:
            self.confirm(good, key='failed-confirmation')
        self.assertIn('rows', failed.exception.detail)
        self.assertIn('error_file', failed.exception.detail)
        self.assertFalse(Entry.objects.filter(kind='expense').exists())
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), (receipts, audits))
        force_status(other, 'active')
        retry = self.preview('entries', rows)
        self.assertIsNone(retry['duplicate_import'])
        self.confirm(retry)

    def test_same_request_key_with_different_content_is_rejected(self):
        self.confirm(self.preview('entries', [self.expense()]), key='same-key')
        with self.assertRaises(Conflict):
            self.confirm(self.preview('entries', [self.expense(amount='11')]), key='same-key')
        with self.assertRaises(ValidationError):
            self.confirm(self.preview('entries', [self.expense(amount='12')]), allow_duplicate='true')
        self.assertEqual(Entry.objects.filter(kind='expense').count(), 1)

    def test_replay_reauthorizes_project_scope_and_denied_preview_discloses_no_duplicate(self):
        rows = [{'project': self.project.code, 'kind': 'design', 'title': '设计', 'assignee': 'manager'}]
        preview = self.preview('tasks', rows, actor=self.users['manager'])
        self.confirm(preview, resource='tasks', actor=self.users['manager'], key='manager-import')
        self.project.manager = self.users['admin']
        self.project.members.remove(self.users['manager'])
        self.project.save()
        with self.assertRaises(PermissionDenied):
            self.confirm(preview, resource='tasks', actor=self.users['manager'], key='manager-import')
        denied = self.preview('tasks', rows, actor=self.users['manager'])
        self.assertFalse(denied['can_import'])
        self.assertIsNone(denied['duplicate_import'])


class RowDedupTests(ImportDedupTests):
    """收付款、费用、对账逐笔查重：部分重叠的文件只导入新行，确认同一笔跳过，疑似重复勾选后才导入。"""

    def payment(self, **overrides):
        entry = Entry.objects.get(project=self.project, kind='receivable')
        return {'entry': str(entry.pk), 'amount': '100', 'date': TODAY, 'reason': '回款', 'account': 'A', **overrides}

    def test_overlapping_payment_file_imports_only_new_rows(self):
        from apps.business.models import Payment

        self.confirm(
            self.preview('payments', [self.payment(reference='A1'), self.payment(reference='A2')]), resource='payments'
        )
        rows = [self.payment(reference='A1'), self.payment(reference='A2'), self.payment(reference='A3')]
        preview = self.preview('payments', rows)
        self.assertIsNone(preview['duplicate_import'])
        self.assertEqual([r['kind'] for r in preview['duplicate_rows']], ['skip', 'skip'])
        self.assertEqual([r.get('status') for r in preview['rows']], ['已登记（跳过）', '已登记（跳过）', '新增'])
        result = self.confirm(preview, resource='payments')
        self.assertEqual((result['count'], result['skipped']), (1, 2))
        self.assertEqual(sorted(Payment.objects.values_list('reference', flat=True)), ['A1', 'A2', 'A3'])
        # 全部已登记：不能再确认。
        again = self.preview('payments', rows)
        self.assertFalse(again['can_import'])

    def test_payment_without_reference_is_suspect_and_imported_only_when_ticked(self):
        from apps.business.models import Payment

        self.confirm(self.preview('payments', [self.payment(method='现金')]), resource='payments')
        preview = self.preview('payments', [self.payment(method='现金'), self.payment(method='现金', amount='50')])
        [suspect] = preview['duplicate_rows']
        self.assertEqual((suspect['row'], suspect['kind']), (2, 'suspect'))
        result = self.confirm(preview, resource='payments')
        self.assertEqual((result['count'], result['skipped']), (1, 1))
        self.assertEqual(Payment.objects.count(), 2)
        ticked = self.preview('payments', [self.payment(method='现金')])
        self.assertEqual(self.confirm(ticked, resource='payments', confirm_rows=[2])['count'], 1)
        self.assertEqual(Payment.objects.filter(amount=100).count(), 2)
        # 同日同额但流水号不同是两笔，照常导入。
        self.confirm(self.preview('payments', [self.payment(amount='70', reference='B1')]), resource='payments')
        distinct = self.preview('payments', [self.payment(amount='70', reference='B2')])
        self.assertEqual(distinct['duplicate_rows'], [])

    def test_identical_expense_is_suspect_and_same_file_repeat_is_flagged(self):
        self.confirm(self.preview('entries', [self.expense()]))
        preview = self.preview('entries', [self.expense(), self.expense(title='住宿'), self.expense(title='住宿')])
        self.assertEqual([(r['row'], r['kind']) for r in preview['duplicate_rows']], [(2, 'suspect'), (4, 'suspect')])
        self.assertIn('第 3 行', preview['duplicate_rows'][1]['message'])
        result = self.confirm(preview, confirm_rows=[2])
        self.assertEqual((result['count'], result['skipped']), (2, 1))
        self.assertEqual(Entry.objects.filter(kind='expense', title='差旅费用').count(), 2)
        self.assertEqual(Entry.objects.filter(kind='expense', title='住宿').count(), 1)
        with self.assertRaises(ValidationError):
            transfers.confirm(self.users['admin'], 'entries', 'x', confirm_rows='2')

    def test_same_reconciliation_statement_is_suspect_and_imported_when_ticked(self):
        entry = Entry.objects.get(project=self.project, kind='receivable')
        row = {
            'entry': str(entry.pk),
            'kind': '普通结算',
            'counterparty_balance': '10000',
            'approved_amount': '10000',
            'basis': '合同 HT-1 约定',
            'reason': '核对原始业务',
        }
        self.confirm(self.preview('reconciliations', [row]), resource='reconciliations')
        again = self.preview('reconciliations', [row])
        self.assertEqual([r['kind'] for r in again['duplicate_rows']], ['suspect'])
        with self.assertRaises(Conflict):
            self.confirm(again, resource='reconciliations')
        self.assertEqual(self.confirm(again, resource='reconciliations', confirm_rows=[2])['count'], 1)
