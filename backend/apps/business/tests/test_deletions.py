import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Event
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import User
from apps.business.models import (
    BankMatch,
    BankRecord,
    BOMLine,
    Delivery,
    Document,
    Entry,
    Item,
    Partner,
    Payment,
    Project,
    PurchaseLine,
    PurchaseOrder,
    Reconciliation,
    SalesOrder,
    Stock,
    StockMove,
    Task,
    TimeEntry,
)
from apps.business.services.deletions import RESOURCES
from apps.business.services.finance import balance, costs
from apps.business.tests.support import force_status
from apps.core.models import ActionReceipt, AuditLog, Company

from .test_commercial_chain import BusinessFixtures


class DeletionTests(BusinessFixtures, TestCase):
    def test_business_cancellation_restores_hidden_settled_entry_as_refund(self):
        entry = self.project.entries.get()
        payment = self.post(
            'finance', f'entries/{entry.pk}/pay/', {'amount': str(entry.amount), 'date': '2026-09-09', 'reason': '收清'}
        )
        self.remove('entries', [entry.pk])
        self.remove('payments', [payment['id']])
        self.post('manager', f'projects/{self.project.pk}/cancel/', {'reason': '合同终止需退款'})
        entry.refresh_from_db()
        self.assertEqual(balance(entry), -entry.amount)
        self.assertIn(entry.pk, self.listed('entries', 'finance'))
        self.assertIn(payment['id'], self.listed('payments', 'finance'))
        self.assertEqual(AuditLog.objects.filter(operation='record.restore').count(), 2)

    def test_reversal_restores_hidden_entry_and_payments_with_audit_and_replay(self):
        entry = self.project.entries.get()
        # A future due date makes the ordinary unsettled list the primary finance entry point.
        entry.due_date = timezone.localdate() + timedelta(days=30)
        entry.save()
        data = self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': str(entry.amount), 'date': '2026-09-09', 'reason': '登记收清'},
        )
        self.remove('entries', [entry.pk])
        self.remove('payments', [data['id']])
        self.assertNotIn(entry.pk, self.listed('entries', 'finance'))
        key = str(uuid.uuid4())
        payload = {'date': '2026-09-09', 'reason': '误登收款冲销'}
        result = self.post('finance', f'payments/{data["id"]}/reverse/', payload, key=key)
        self.assertEqual(self.post('finance', f'payments/{data["id"]}/reverse/', payload, key=key), result)
        self.assertEqual(balance(entry), entry.amount)
        self.assertIn(entry.pk, self.listed('entries', 'finance'))
        self.assertIn(data['id'], self.listed('payments', 'finance'))
        progress = (
            self.clients['member']
            .get(f'/api/business/projects/{self.project.pk}/progress/', {'category': 'entries'})
            .data
        )
        self.assertIn(entry.pk, [row['id'] for row in progress['results']])
        exported = self.clients['finance'].get('/api/business/entries/export/', {'file_format': 'csv'})
        self.assertEqual(exported.status_code, 200)
        self.assertIn(entry.title, exported.content.decode('utf-8-sig'))
        for resource in ['entries', 'payments']:
            self.assertTrue(self.history(resource)[0]['restored'])
        self.assertEqual(AuditLog.objects.filter(operation='record.restore').count(), 2)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 2)
        self.assertEqual(Payment.objects.count(), 2)

    def test_cancelled_expense_restores_entry_and_payment_once_by_resource(self):
        expense = self.post(
            'finance',
            'entries/expense/',
            {'project': self.project.pk, 'title': '外协加工', 'amount': '800', 'due_date': '2026-09-09'},
            status=201,
        )
        payment = self.post(
            'finance', f'entries/{expense["id"]}/pay/', {'amount': '800', 'date': '2026-09-09', 'reason': '付清'}
        )
        self.remove('entries', [expense['id']])
        self.remove('payments', [payment['id']])
        with CaptureQueriesContext(connection) as queries:
            self.post('finance', f'entries/{expense["id"]}/cancel-expense/', {'reason': '合同取消待退款'})
        lookups = [
            q['sql']
            for q in queries.captured_queries
            if q['sql'].startswith('SELECT') and "'record.delete'" in q['sql']
        ]
        # save() 已恢复过一次，entry_action 不再重复查；按资源名精确查找，不再按 JSON 快照扫描审计表。
        self.assertEqual(len(lookups), 1, lookups)
        self.assertIn(f"'payment:{payment['id']}'", lookups[0])
        self.assertNotIn('"lean_audit"."detail" ->', lookups[0])
        restored = AuditLog.objects.filter(operation='record.restore').order_by('pk')
        self.assertEqual([log.resource for log in restored], [f'entry:{expense["id"]}', f'payment:{payment["id"]}'])
        self.assertIn(expense['id'], self.listed('entries', 'finance'))
        self.assertIn(payment['id'], self.listed('payments', 'finance'))

    def test_unreferenced_project_and_task_check_references_once(self):
        from apps.business.services import deletions

        draft = Project.objects.create(
            code='DRAFT1', name='草稿项目', customer=self.customer, manager=self.users['manager']
        )
        task = Task.objects.create(
            project=self.project, title='误建任务', kind='design', assignee=self.users['manager']
        )
        with patch.object(deletions, 'references', wraps=deletions.references) as checked:
            self.remove('projects', [draft.pk])
            self.remove('tasks', [task.pk])
        self.assertEqual([call.args[0] for call in checked.call_args_list], [draft, task])
        self.assertFalse(Project.objects.filter(pk=draft.pk).exists())
        self.assertFalse(Task.objects.filter(pk=task.pk).exists())

    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def remove(self, resource, ids, *, role='admin', reason='清理误建记录', status=200, key=None):
        return self.post(
            role, 'record-deletions/', {'resource': resource, 'ids': ids, 'reason': reason}, status=status, key=key
        )

    def listed(self, resource, role='admin'):
        response = self.clients[role].get(f'/api/business/{resource}/')
        self.assertEqual(response.status_code, 200, response.data)
        return {row['id'] for row in response.data['results']}

    def history(self, resource, **params):
        response = self.clients['admin'].get('/api/business/record-deletions/', {'resource': resource, **params})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['results']

    def assert_batch_rejected(self, resource, ids, *fragments):
        before = AuditLog.objects.filter(operation='record.delete').count()
        key = str(uuid.uuid4())
        detail = str(self.remove(resource, ids, status=409, key=key))
        for fragment in (*fragments, '整批未删除'):
            self.assertIn(fragment, detail)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), before)
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())
        self.assertTrue(set(ids) <= self.listed(resource), '整批拒绝后已勾选记录仍在列表中')

    def settled_entry(self, title='已结清费用', amount='100'):
        entry = Entry.objects.create(
            project=self.project, kind='expense', title=title, amount=amount, due_date=timezone.localdate()
        )
        payment = Payment.objects.create(entry=entry, amount=amount, date=timezone.localdate(), reason='付清')
        return entry, payment

    def bank(self, reference, amount='10', **extra):
        return BankRecord.objects.create(
            project=self.project,
            amount=amount,
            date=timezone.localdate(),
            account='银行',
            reference=reference,
            counterparty='客户',
            reason='到账',
            **extra,
        )

    def test_batch_soft_delete_preserves_records_and_snapshots(self):
        second = Item.objects.create(code='I2', name='气缸')
        result = self.remove('items', [self.item.pk, second.pk])
        self.assertEqual(result['count'], 2)
        self.assertFalse(Item.objects.filter(pk__in=[self.item.pk, second.pk]).exists())
        self.assertEqual(Item.all_objects.filter(is_deleted=True).count(), 2)
        history = self.history('items')
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]['detail']['reason'], '清理误建记录')
        self.assertEqual(history[0]['detail']['record']['name'], '气缸')
        self.assertEqual(history[0]['actor_name'], 'admin')

    def test_material_batch_accepts_1000_records_and_replays_without_extra_audits(self):
        items = Item.objects.bulk_create([Item(code=f'BULK-{i}', name=f'批量物料{i}') for i in range(1000)])
        ids = [item.pk for item in items]
        key = str(uuid.uuid4())
        self.remove('items', ids, role='manager', status=403)
        result = self.remove('items', ids, key=key)
        self.assertEqual(result['count'], 1000)
        self.assertFalse(Item.objects.filter(pk__in=ids).exists())
        self.assertEqual(Item.all_objects.filter(pk__in=ids, is_deleted=True).count(), 1000)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 1000)
        self.assertEqual(self.remove('items', ids, key=key), result)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 1000)

    def test_bom_batch_accepts_1000_distinct_units_preserving_item_and_audits(self):
        lines = BOMLine.objects.bulk_create(
            [BOMLine(project=self.project, item=self.item, assembly_unit=f'单元{i}', quantity=1) for i in range(1000)]
        )
        result = self.remove('bom', [line.pk for line in lines])
        self.assertEqual(result['count'], 1000)
        self.assertFalse(BOMLine.objects.filter(project=self.project).exists())
        self.assertEqual(BOMLine.all_objects.filter(project=self.project, is_deleted=True).count(), 1000)
        self.assertTrue(Item.objects.filter(pk=self.item.pk).exists())
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 1000)

    def test_item_with_only_history_is_retired_keeping_its_code(self):
        line = BOMLine.objects.create(project=self.project, item=self.item, quantity=2)
        self.remove('bom', [line.pk])
        self.assertFalse(BOMLine.objects.filter(item=self.item).exists())
        # 已移除的 BOM 行仍指向该物料：软删除会释放其图号版本，历史 BOM 就失去唯一对应，所以只停用并移出列表。
        result = self.remove('items', [self.item.pk])
        self.assertEqual(result['records'], [{'id': self.item.pk, 'mode': 'disable'}])
        item = Item.all_objects.get(pk=self.item.pk)
        self.assertFalse(item.is_deleted)
        self.assertFalse(item.is_active)
        self.assertEqual(item.updated_by, self.users['admin'])
        self.assertNotIn(item.pk, self.listed('items'))
        self.assertEqual(self.history('items')[0]['detail']['mode'], 'disable')
        self.assertEqual(self.get('admin', f'items/{item.pk}/')['code'], 'I1')
        unused = Item.objects.create(code='FREE', name='未用物料')
        self.remove('items', [unused.pk])
        self.assertTrue(Item.all_objects.get(pk=unused.pk).is_deleted)

    def test_item_in_live_use_is_rejected_naming_the_project_purchase_or_stock(self):
        in_bom = Item.objects.create(code='LIVE', name='在用物料')
        BOMLine.objects.create(project=self.project, item=in_bom, quantity=1)
        self.assert_batch_rejected('items', [in_bom.pk], '未结束项目的 BOM', self.project.code)
        ordered = Item.objects.create(code='ORDERED', name='在途物料')
        purchase = PurchaseOrder.objects.create(
            code='PO-OPEN', project=self.project, supplier=self.supplier, due_date=timezone.localdate()
        )
        PurchaseLine.objects.create(purchase=purchase, item=ordered, quantity=1, unit_price=1)
        self.assert_batch_rejected('items', [ordered.pk], '未完成的采购单', 'PO-OPEN')
        stocked = Item.objects.create(code='STOCKED', name='有库存物料', unit='个')
        stock = Stock.objects.create(item=stocked, quantity=3, value=30)
        self.assert_batch_rejected('items', [stocked.pk], '还有库存', '主仓 3 个')
        # 采购单删除、库存清零后只剩历史引用，物料即可停用归档；零库存行不必先整理。
        self.remove('purchases', [purchase.pk])
        Stock.objects.filter(pk=stock.pk).update(quantity=0, value=0)
        result = self.remove('items', [ordered.pk, stocked.pk])
        self.assertEqual({row['mode'] for row in result['records']}, {'disable'})
        force_status(self.project, 'closed')
        self.assertEqual(self.remove('items', [in_bom.pk])['records'][0]['mode'], 'disable')

    def test_partner_with_only_ended_history_is_retired_and_live_business_is_named(self):
        self.assert_batch_rejected('partners', [self.customer.pk], '未结束项目的客户', self.project.code)
        quoting = Partner.objects.create(code='QUOTING', name='报价中客户', kind='customer')
        SalesOrder.objects.create(code='SO-Q', name='报价', customer=quoting, manager=self.users['manager'])
        self.assert_batch_rejected('partners', [quoting.pk], '未结束的销售单', 'SO-Q')
        self.assert_batch_rejected('partners', [self.supplier.pk], '未完成的采购单', self.purchase(self.project).code)
        owed = Partner.objects.create(code='OWED', name='待付款供应商', kind='supplier')
        received = PurchaseOrder.objects.create(
            code='PO-OWED', project=self.project, supplier=owed, due_date=timezone.localdate(), status='received'
        )
        payable = Entry.objects.create(
            project=self.project,
            purchase=received,
            kind='payable',
            title='PO-OWED 货款',
            amount=100,
            due_date=timezone.localdate(),
        )
        self.assert_batch_rejected('partners', [owed.pk], '未结清或待退款的款项', 'PO-OWED 货款')
        Payment.objects.create(entry=payable, amount=100, date=timezone.localdate(), reason='付清')
        result = self.remove('partners', [owed.pk])
        self.assertEqual(result['records'], [{'id': owed.pk, 'mode': 'disable'}])
        owed.refresh_from_db()
        self.assertFalse(owed.is_deleted)
        self.assertFalse(owed.is_active)
        self.assertNotIn(owed.pk, self.listed('partners'))
        # 历史采购单仍指向它，原单照常显示供应商。
        self.assertEqual(PurchaseOrder.objects.get(pk=received.pk).supplier_id, owed.pk)

    def test_retired_masterdata_cannot_be_edited_until_restored(self):
        line = BOMLine.objects.create(project=self.project, item=self.item, quantity=2)
        self.remove('bom', [line.pk])
        self.remove('items', [self.item.pk])
        edit = self.clients['admin'].patch(
            f'/api/business/items/{self.item.pk}/',
            {'is_active': True},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(edit.status_code, 409, edit.data)
        self.assertIn('已移入“已删除记录”', str(edit.data))
        self.restore(self.item.pk, role='finance', resource='items', status=403)
        restored = self.restore(self.item.pk, resource='items', reason='仍要使用，恢复')
        self.assertEqual(restored['is_active'], False)
        self.assertIn(self.item.pk, self.listed('items'))
        self.assertTrue(self.history('items')[0]['restored'])
        self.assertIn('未处于已删除状态', str(self.restore(self.item.pk, resource='items', status=409)))
        edit = self.clients['admin'].patch(
            f'/api/business/items/{self.item.pk}/',
            {'is_active': True},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(edit.status_code, 200, edit.data)
        self.assertTrue(Item.objects.get(pk=self.item.pk).is_active)
        # 从未被使用的误建资料是彻底软删除，没有可恢复的行。
        unused = Item.objects.create(code='FREE', name='未用物料')
        self.remove('items', [unused.pk])
        self.assertIn('不支持恢复', str(self.restore(unused.pk, resource='items', status=404)))
        self.remove('partners', [self.supplier.pk])
        self.assertIn('不支持恢复', str(self.restore(self.supplier.pk, resource='partners', status=404)))

    def test_bulk_material_reference_failure_rolls_back_all_rows(self):
        items = Item.objects.bulk_create([Item(code=f'ROLL-{i}', name=f'回滚物料{i}') for i in range(201)])
        BOMLine.objects.create(project=self.project, item=items[-1], quantity=1)
        key = str(uuid.uuid4())
        self.remove('items', [item.pk for item in items], key=key, status=409)
        self.assertEqual(Item.objects.filter(pk__in=[item.pk for item in items]).count(), 201)
        self.assertFalse(AuditLog.objects.filter(operation='record.delete').exists())
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())

    def test_all_resource_batch_limits_reject_1001_before_mutation(self):
        for resource in RESOURCES:
            limit = 1000
            with self.subTest(resource=resource):
                result = self.remove(resource, list(range(1, limit + 2)), status=400)
                self.assertIn(str(limit), str(result))
        self.assertFalse(AuditLog.objects.filter(operation='record.delete').exists())
        self.assertTrue(Item.objects.filter(pk=self.item.pk).exists())

    def test_archive_1000_time_records_preserves_hours_costs_and_replay(self):
        task = Task.objects.create(project=self.project, title='装配', kind='assembly', assignee=self.users['member'])
        rows = TimeEntry.objects.bulk_create(
            [
                TimeEntry(
                    task=task,
                    user=self.users['member'],
                    date=timezone.localdate() - timedelta(days=i),
                    hours='2',
                    hourly_cost='30',
                    cost='60',
                    reason='隔离测试',
                )
                for i in range(1000)
            ]
        )
        before = costs([self.project.pk])
        key = str(uuid.uuid4())
        result = self.remove('time', [row.pk for row in rows], key=key)
        self.assertEqual(result['count'], 1000)
        self.assertEqual(TimeEntry.objects.filter(task=task, is_deleted=False).count(), 1000)
        self.assertEqual(costs([self.project.pk]), before)
        self.assertEqual(self.clients['admin'].get('/api/business/time/').data['count'], 0)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 1000)
        self.assertEqual(self.remove('time', [row.pk for row in rows], key=key), result)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 1000)

    def test_batch_201_purchase_drafts_soft_delete_their_lines(self):
        orders = PurchaseOrder.objects.bulk_create(
            [
                PurchaseOrder(
                    code=f'BATCH-PO-{i}', project=self.project, supplier=self.supplier, due_date=timezone.localdate()
                )
                for i in range(201)
            ]
        )
        PurchaseLine.objects.bulk_create(
            [PurchaseLine(purchase=order, item=self.item, quantity='1', unit_price='10') for order in orders]
        )
        result = self.remove('purchases', [order.pk for order in orders])
        self.assertEqual(result['count'], 201)
        self.assertEqual(PurchaseOrder.objects.count(), 0)
        self.assertEqual(PurchaseLine.objects.count(), 0)
        self.assertEqual(PurchaseLine.all_objects.filter(is_deleted=True).count(), 201)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 201)

    def test_batch_201_users_disabled_and_audited_without_passwords(self):
        users = User.objects.bulk_create([User(username=f'batch-user-{i}', password='!') for i in range(201)])
        result = self.remove('users', [user.pk for user in users])
        self.assertEqual(result['count'], 201)
        self.assertEqual(User.objects.filter(pk__in=[user.pk for user in users], is_active=False).count(), 201)
        self.assertTrue(User.objects.get(pk=self.users['admin'].pk).is_active)
        logs = AuditLog.objects.filter(operation='record.delete')
        self.assertEqual(logs.count(), 201)
        for log in logs:
            self.assertNotIn('password', log.detail['record'])

    def test_reference_failure_rolls_back_whole_batch_and_receipt(self):
        unused = Partner.objects.create(code='EMPTY', name='未使用客户', kind='customer')
        # Sorting makes the unused row run before the referenced one.
        used = Partner.objects.create(code='USED', name='使用中客户', kind='customer')
        SalesOrder.objects.create(code='SO-USED', name='报价', customer=used, manager=self.users['manager'])
        key = str(uuid.uuid4())
        self.remove('partners', [unused.pk, used.pk], status=409, key=key)
        self.assertTrue(Partner.objects.filter(pk=unused.pk).exists())
        self.assertFalse(AuditLog.objects.filter(operation='record.delete').exists())
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())

    def test_batch_reports_every_blocked_record_before_rolling_back(self):
        unused = Partner.objects.create(code='EMPTY', name='未使用客户', kind='customer')
        first = Partner.objects.create(code='USED1', name='报价客户甲', kind='customer')
        second = Partner.objects.create(code='USED2', name='报价客户乙', kind='customer')
        for index, partner in enumerate((first, second), 1):
            SalesOrder.objects.create(code=f'SO-B{index}', name='报价', customer=partner, manager=self.users['manager'])
        key = str(uuid.uuid4())
        data = self.remove('partners', [second.pk, unused.pk, first.pk], status=409, key=key)
        # 每条被拦记录都带编号、名称和原因，页面据此一次列全，不必逐条试错。
        self.assertEqual([row['id'] for row in data['blocked']], [str(first.pk), str(second.pk)])
        self.assertEqual(data['blocked_id'], str(first.pk))
        self.assertIn('USED1 · 报价客户甲', data['blocked'][0]['label'])
        self.assertIn('SO-B1', data['blocked'][0]['reason'])
        self.assertIn('SO-B2', data['blocked'][1]['reason'])
        self.assertIn('另有 1 条也不能删除', str(data['detail']))
        self.assertIn('整批未删除', str(data['detail']))
        self.assertTrue(Partner.objects.filter(pk=unused.pk).exists())
        self.assertFalse(AuditLog.objects.filter(operation='record.delete').exists())
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())
        # 去掉被拦的两条后，其余记录照常删除。
        self.assertEqual(self.remove('partners', [unused.pk])['count'], 1)

    def document(self, name='误传.pdf', **owner):
        return Document.objects.create(
            category='other', file=f'protected/{name}', original_name=name, sha256='b' * 64, size=10, **owner
        )

    def test_mistaken_forms_take_their_unused_attachments_with_them(self):
        sale = SalesOrder.objects.create(
            code='SO-DOC', name='误建销售', customer=self.customer, manager=self.users['manager']
        )
        sale_doc = self.document('报价单.pdf', sale=sale)
        result = self.remove('sales', [sale.pk])
        self.assertEqual(result['records'], [{'id': sale.pk, 'mode': 'soft', 'documents': 1}])
        self.assertTrue(Document.all_objects.get(pk=sale_doc.pk).is_deleted)
        self.assertEqual(Document.all_objects.get(pk=sale_doc.pk).file.name, 'protected/报价单.pdf')
        removal = self.history('documents', sale=sale.pk)[0]['detail']
        self.assertEqual(removal['via'], {'resource': 'sales', 'id': sale.pk, 'label': 'SO-DOC · 误建销售'})
        self.assertEqual(removal['reason'], '清理误建记录')

        purchase = PurchaseOrder.objects.create(
            code='PO-DOC', project=self.project, supplier=self.supplier, due_date=timezone.localdate()
        )
        PurchaseLine.objects.create(purchase=purchase, item=self.item, quantity=1, unit_price=1)
        purchase_doc = self.document('询价.pdf', purchase=purchase)
        result = self.remove('purchases', [purchase.pk])
        self.assertEqual(result['records'], [{'id': purchase.pk, 'mode': 'purchase', 'documents': 1}])
        self.assertTrue(Document.all_objects.get(pk=purchase_doc.pk).is_deleted)

        draft = Project.objects.create(
            code='DRAFT-DOC', name='误建项目', customer=self.customer, manager=self.users['manager']
        )
        self.document('需求.pdf', project=draft)
        self.assertEqual(
            self.remove('projects', [draft.pk])['records'][0], {'id': draft.pk, 'mode': 'soft', 'documents': 1}
        )
        self.assertFalse(Document.objects.filter(project=draft).exists())

    def test_attachment_backing_a_posted_fact_keeps_its_form(self):
        sale = SalesOrder.objects.create(
            code='SO-EVID', name='带凭证销售', customer=self.customer, manager=self.users['manager']
        )
        evidence = self.document('回单.pdf', sale=sale)
        entry, _ = self.settled_entry()
        Payment.objects.create(entry=entry, amount=1, date=timezone.localdate(), reason='补付', document=evidence)
        self.assert_batch_rejected('sales', [sale.pk], '附件「回单.pdf」已作为收付款流水的依据')
        self.assertFalse(Document.all_objects.get(pk=evidence.pk).is_deleted)

    def test_ended_project_takes_its_cross_project_forms_off_their_lists(self):
        sale = self.project.sale
        receivable = Entry.objects.get(project=self.project, kind='receivable')
        task = Task.objects.create(
            project=self.project, title='已完成设计', kind='design', assignee=self.users['manager'], status='done'
        )
        hours = TimeEntry.objects.create(
            task=task, user=self.users['manager'], date=timezone.localdate(), hours=2, reason='设计'
        )
        idle = Task.objects.create(
            project=self.project, title='未开始任务', kind='design', assignee=self.users['manager']
        )
        cancelled = PurchaseOrder.objects.create(
            code='PO-CANCEL',
            project=self.project,
            supplier=self.supplier,
            due_date=timezone.localdate(),
            status='cancelled',
        )
        expense, payment = self.settled_entry()
        bom = BOMLine.objects.create(project=self.project, item=self.item, quantity=1)
        self.post('manager', f'projects/{self.project.pk}/cancel/', {'reason': '客户取消'})
        costs_before = costs([self.project.pk])

        result = self.remove('projects', [self.project.pk])['records'][0]
        self.assertEqual(result['mode'], 'archive')
        self.assertEqual(
            result['cascaded'],
            {'sales': 1, 'purchases': 1, 'tasks': 2, 'time': 1, 'entries': 2, 'payments': 1},
        )
        self.assertNotIn('kept', result)
        for resource, pk in (
            ('projects', self.project.pk),
            ('sales', sale.pk),
            ('purchases', cancelled.pk),
            ('tasks', task.pk),
            ('tasks', idle.pk),
            ('time', hours.pk),
            ('entries', receivable.pk),
            ('entries', expense.pk),
            ('payments', payment.pk),
        ):
            with self.subTest(resource=resource, pk=pk):
                self.assertNotIn(pk, self.listed(resource))
        # 事实都还在：任务删除即释放占用（标为已删除，行保留），其余仅移出列表，工时成本不变。
        self.assertFalse(Project.objects.get(pk=self.project.pk).is_deleted)
        self.assertFalse(SalesOrder.objects.get(pk=sale.pk).is_deleted)
        self.assertTrue(Task.all_objects.get(pk=idle.pk).is_deleted)
        self.assertTrue(Task.all_objects.get(pk=task.pk).is_deleted)
        self.assertEqual(costs([self.project.pk]), costs_before)
        # BOM 只在项目页内出现，不逐条另记删除；从已删除记录打开原项目仍能看到。
        self.assertFalse(AuditLog.objects.filter(operation='record.delete', resource=f'bomline:{bom.pk}').exists())
        via = {'resource': 'projects', 'id': self.project.pk, 'label': f'{self.project.code} · {self.project.name}'}
        self.assertEqual(self.history('sales')[0]['detail']['via'], via)
        self.assertEqual(self.history('projects')[0]['detail']['cascaded'], result['cascaded'])
        # 已随项目移出的单据不能再单独删除一次。
        self.remove('sales', [sale.pk], status=409)
        # 客户只剩这段已结束的历史，可以停用归档。
        self.assertEqual(self.remove('partners', [self.customer.pk])['records'][0]['mode'], 'disable')

    def test_open_children_stay_listed_when_their_ended_project_is_removed(self):
        receivable = Entry.objects.get(project=self.project, kind='receivable')
        Payment.objects.create(entry=receivable, amount=300, date=timezone.localdate(), reason='定金')
        self.post('manager', f'projects/{self.project.pk}/cancel/', {'reason': '客户取消'})
        result = self.remove('projects', [self.project.pk])['records'][0]
        # 取消后定金待退：款项和它的收款流水仍在办，不随项目隐藏。
        self.assertEqual(result['cascaded'], {'sales': 1})
        self.assertEqual(result['kept_count'], 2)
        self.assertEqual([row['resource'] for row in result['kept']], ['entries', 'payments'])
        self.assertIn('合同款', result['kept'][0]['label'])
        self.assertIn('待退款 300.00 元', result['kept'][0]['reason'])
        self.assertIn(receivable.pk, self.listed('entries'))
        self.assertNotIn(self.project.pk, self.listed('projects'))

    def test_permission_union_replay_and_role_revocation(self):
        self.remove('items', [self.item.pk], role='manager', status=403)
        actor = self.users['manager']
        actor.additional_roles = ['admin']
        actor.save()
        key = str(uuid.uuid4())
        first = self.remove('items', [self.item.pk], role='manager', key=key)
        self.assertEqual(self.remove('items', [self.item.pk], role='manager', key=key), first)
        self.assertEqual(len(self.history('items')), 1)
        actor.additional_roles = []
        actor.save()
        self.remove('items', [self.item.pk], role='manager', key=key, status=403)

    def test_permissions_and_payload_boundaries(self):
        for role in ['finance', 'warehouse', 'member', 'production_manager', 'purchase_manager']:
            with self.subTest(role=role):
                self.remove('items', [self.item.pk], role=role, status=403)
                response = self.clients[role].get('/api/business/record-deletions/', {'resource': 'items'})
                self.assertEqual(response.status_code, 403)
        for resource, ids, reason in [
            ('audit', [1], '原因'),
            ('items', [], '原因'),
            ('items', [True], '原因'),
            ('items', [self.item.pk] * 2, '原因'),
            ('items', list(range(1, 1002)), '原因'),
            ('items', [self.item.pk], '  '),
        ]:
            with self.subTest(resource=resource, ids=len(ids)):
                self.remove(resource, ids, reason=reason, status=400)
        self.remove('items', [999999], status=409)

    def test_payment_entry_and_time_removal_never_changes_balances_or_costs(self):
        entry = Entry.objects.filter(project=self.project).first()
        # Only settled money can be archived; paying the whole balance keeps the ledger facts under test.
        payment = Payment.objects.create(entry=entry, amount=balance(entry), date=timezone.localdate(), reason='收款')
        task = Task.objects.create(project=self.project, title='装配', kind='assembly', assignee=self.users['member'])
        hours = TimeEntry.objects.create(
            task=task,
            user=self.users['member'],
            date=timezone.localdate(),
            hours='2',
            hourly_cost='30',
            cost='60',
            reason='装配',
        )
        before_balance, before_costs = balance(entry), costs([self.project.pk])
        for resource, obj in [('payments', payment), ('time', hours), ('entries', entry)]:
            self.remove(resource, [obj.pk])
            obj.refresh_from_db()
            self.assertFalse(obj.is_deleted)
            self.assertNotIn(obj.pk, self.listed(resource))
            self.assertEqual(len(self.history(resource, project=self.project.pk)), 1)
            self.assertEqual(self.clients['admin'].get(f'/api/business/{resource}/{obj.pk}/').status_code, 200)
        self.assertEqual(balance(entry), before_balance)
        self.assertEqual(costs([self.project.pk]), before_costs)
        summary = self.clients['admin'].get('/api/business/entries/summary/')
        self.assertEqual(summary.status_code, 200)
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())

    def test_stock_moves_retained_zero_rows_reappear_after_new_stock(self):
        stock = Stock.objects.create(item=self.item, quantity='3', value='60')
        move = StockMove.objects.create(stock=stock, kind='opening', quantity='3', value='60', reason='期初')
        self.remove('stocks', [stock.pk], status=409)
        self.remove('moves', [move.pk])
        self.assertNotIn(move.pk, self.listed('moves'))
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, Decimal('3'))
        self.assertTrue(StockMove.objects.filter(pk=move.pk).exists())
        empty = Stock.objects.create(item=self.item, location='备用仓')
        self.remove('stocks', [empty.pk])
        self.assertNotIn(empty.pk, self.listed('stocks'))
        empty.quantity, empty.value = Decimal('1'), Decimal('5')
        empty.save()
        self.assertIn(empty.pk, self.listed('stocks'))

    def test_purchase_draft_deletes_owned_lines_but_approved_requires_processing(self):
        purchase = PurchaseOrder.objects.create(
            code='PO-DRAFT', project=self.project, supplier=self.supplier, due_date=timezone.localdate()
        )
        line = PurchaseLine.objects.create(purchase=purchase, item=self.item, quantity=2, unit_price=5)
        self.remove('purchases', [purchase.pk])
        line.refresh_from_db()
        self.assertTrue(line.is_deleted)
        self.assertEqual(len(self.history('purchases')[0]['detail']['record']['lines']), 1)
        active = PurchaseOrder.objects.create(
            code='PO-ACTIVE',
            project=self.project,
            supplier=self.supplier,
            due_date=timezone.localdate(),
            status='approved',
        )
        self.remove('purchases', [active.pk], status=409)

    def test_project_and_signed_sale_protected_until_ended_then_archived(self):
        detail = str(self.remove('projects', [self.project.pk], status=409))
        # 拦截原因写明是哪张单据，并说明取消或结项后会连带整理。
        self.assertIn(f'销售单（{self.project.sale.code}）', detail)
        self.assertIn('取消项目或完成结项', detail)
        self.remove('sales', [self.project.sale.pk], status=409)
        force_status(self.project, 'closed')
        self.remove('sales', [self.project.sale.pk])
        self.assertEqual(self.remove('projects', [self.project.pk])['records'][0]['mode'], 'archive')
        self.project.refresh_from_db()
        self.assertFalse(self.project.is_deleted)
        self.assertTrue(Entry.objects.filter(project=self.project).exists())

    def test_bom_removal_obeys_existing_demand_rules(self):
        line = BOMLine.objects.create(project=self.project, item=self.item, quantity=2)
        self.remove('bom', [line.pk])
        line.refresh_from_db()
        self.assertTrue(line.is_deleted)
        self.assertTrue(AuditLog.objects.filter(operation='bom.remove').exists())

    def test_closed_bom_hidden_in_demand_but_original_fact_retained(self):
        from apps.business.services import bom

        line = BOMLine.objects.create(project=self.project, item=self.item, quantity=2)
        force_status(self.project, 'closed')
        self.remove('bom', [line.pk])
        self.assertTrue(BOMLine.objects.filter(pk=line.pk).exists())
        self.assertTrue(bom.demand(self.project))
        response = self.clients['admin'].get(f'/api/business/projects/{self.project.pk}/demand/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['lines'], [])

    def test_completed_tasks_and_deliveries_preserve_execution_facts(self):
        task = Task.objects.create(
            project=self.project, title='设计', kind='design', status='done', assignee=self.users['member']
        )
        old = timezone.localdate() - timedelta(days=400)
        delivery = Delivery.objects.create(
            code='DL1',
            project=self.project,
            quantity=1,
            shipped_date=old,
            accepted_date=old,
            warranty_until=timezone.localdate() - timedelta(days=1),
        )
        # 交付是事实，只移出列表；任务删除即释放占用（标为已删除），行仍保留供删除记录追溯。
        for resource, obj, deleted in [('tasks', task, True), ('deliveries', delivery, False)]:
            self.remove(resource, [obj.pk])
            self.assertEqual(type(obj).all_objects.get(pk=obj.pk).is_deleted, deleted)

    def test_bank_and_reconciliation_history_preserves_all_facts(self):
        entry = Entry.objects.filter(project=self.project).first()
        bank = BankRecord.objects.create(
            project=self.project,
            amount=10,
            date=timezone.localdate(),
            account='银行',
            reference='BK1',
            counterparty='客户',
            reason='到账',
        )
        rec = Reconciliation.objects.create(
            code='RC1',
            entry=entry,
            kind='settlement',
            status='confirmed',
            approved_amount=10,
            snapshot={'balance': '100'},
            reason='核对',
        )
        payment = Payment.objects.create(
            entry=entry, reconciliation=rec, amount=10, date=timezone.localdate(), reason='收款'
        )
        match = BankMatch.objects.create(bank=bank, payment=payment, amount=10, reason='匹配')
        for resource, obj in [('bank-records', bank), ('reconciliations', rec), ('bank-matches', match)]:
            self.remove(resource, [obj.pk])
            self.assertTrue(type(obj).objects.filter(pk=obj.pk).exists())
            self.assertEqual(len(self.history(resource)), 1)

    def test_user_deletion_disables_login_and_preserves_identity_not_passwords(self):
        member = self.users['member']
        self.remove('users', [self.users['admin'].pk], status=409)
        self.remove('users', [member.pk])
        member.refresh_from_db()
        self.assertFalse(member.is_active)
        record = self.history('users')[0]['detail']['record']
        self.assertNotIn('password', record)
        self.assertEqual(record['username'], 'member')
        response = self.clients['admin'].get('/api/auth/users/')
        self.assertNotIn(member.pk, {row['id'] for row in response.data['results']})

    def restore(self, user_id, *, role='admin', resource='users', reason='误删账号，核对后恢复', status=200, key=None):
        return self.post(
            role,
            'record-deletions/restore/',
            {'resource': resource, 'id': user_id, 'reason': reason},
            status=status,
            key=key,
        )

    def user_rows(self):
        response = self.clients['admin'].get('/api/auth/users/')
        self.assertEqual(response.status_code, 200, response.data)
        return {row['id']: row for row in response.data['results']}

    def enable(self, url):
        return self.clients['admin'].patch(
            url, {'is_active': True}, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )

    def test_user_restore_reappears_disabled_with_audit_until_admin_enables(self):
        member = self.users['member']
        self.project.members.add(member)
        url = f'/api/auth/users/{member.pk}/'
        self.remove('users', [member.pk], reason='误删')
        deletion = AuditLog.objects.get(operation='record.delete', resource=f'user:{member.pk}')
        self.assertFalse(self.history('users')[0]['restored'])
        # 仍处于已删除状态的账号，普通编辑不能启用。
        self.assertEqual(self.enable(url).status_code, 404)
        result = self.restore(member.pk)
        self.assertEqual(result['id'], member.pk)
        self.assertEqual(result['deletion'], deletion.pk)
        self.assertFalse(result['is_active'])
        member.refresh_from_db()
        self.assertFalse(member.is_active)
        self.assertEqual(member.username, 'member')
        restored = AuditLog.objects.get(operation='record.restore', resource=f'user:{member.pk}')
        self.assertEqual(restored.actor, self.users['admin'])
        self.assertEqual(restored.detail['resource'], 'users')
        self.assertEqual(restored.detail['reason'], '误删账号，核对后恢复')
        self.assertEqual(restored.detail['deletion'], deletion.pk)
        self.assertEqual(restored.detail['record']['username'], 'member')
        self.assertFalse(restored.detail['record']['is_active'])
        self.assertNotIn('password', restored.detail['record'])
        self.assertTrue(AuditLog.objects.filter(pk=deletion.pk, detail__reason='误删').exists())
        self.assertFalse(self.user_rows()[member.pk]['is_active'])
        [history] = self.history('users')
        self.assertEqual(history['id'], deletion.pk)
        self.assertTrue(history['restored'])
        self.assertEqual(history['restored_by'], 'admin')
        self.assertIsNotNone(history['restored_at'])
        self.assertIn(member, self.project.members.all())
        response = self.enable(url)
        self.assertEqual(response.status_code, 200, response.data)
        member.refresh_from_db()
        self.assertTrue(member.is_active)
        # 用户名仍归该账号所有，不能新建同名账号。
        response = self.clients['admin'].post(
            '/api/auth/users/',
            {'username': 'member', 'password': 'temporary', 'role': 'member'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('username', response.data)

    def test_user_restore_rejects_live_accounts_and_replays_receipt(self):
        member = self.users['member']
        self.assertIn('未处于已删除状态', str(self.restore(member.pk, status=409)))
        self.remove('users', [member.pk])
        key = str(uuid.uuid4())
        first = self.restore(member.pk, key=key)
        self.assertEqual(self.restore(member.pk, key=key), first)
        self.assertEqual(AuditLog.objects.filter(operation='record.restore').count(), 1)
        self.assertIn('未处于已删除状态', str(self.restore(member.pk, status=409)))
        self.restore(member.pk, key=key, reason='更换原因', status=409)
        self.restore(999999, status=404)
        self.assertEqual(AuditLog.objects.filter(operation='record.restore').count(), 1)

    def test_user_restore_requires_admin_users_resource_reason_and_key(self):
        member = self.users['member']
        self.remove('users', [member.pk])
        for role in ['finance', 'warehouse', 'manager', 'production_manager', 'purchase_manager']:
            with self.subTest(role=role):
                self.restore(member.pk, role=role, status=403)
        self.assertIn('仅支持恢复用户账号', str(self.restore(self.item.pk, resource='entries', status=400)))
        self.assertIn('仅支持恢复用户账号', str(self.restore(member.pk, resource='audit', status=400)))
        for reason in ['  ', 'x' * 501]:
            self.restore(member.pk, reason=reason, status=400)
        for value in [True, 'abc', 0, None]:
            self.restore(value, status=400)
        self.post('admin', 'record-deletions/restore/', {'resource': 'users', 'id': member.pk}, status=400)
        self.post(
            'admin',
            'record-deletions/restore/',
            {'resource': 'users', 'id': member.pk, 'reason': '恢复', 'ids': [member.pk]},
            status=400,
        )
        response = self.clients['admin'].post(
            '/api/business/record-deletions/restore/',
            {'resource': 'users', 'id': member.pk, 'reason': '恢复'},
            format='json',
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(AuditLog.objects.filter(operation='record.restore').exists())
        actor = self.users['manager']
        actor.additional_roles = ['admin']
        actor.save()
        key = str(uuid.uuid4())
        first = self.restore(member.pk, role='manager', key=key)
        self.assertEqual(self.restore(member.pk, role='manager', key=key), first)
        actor.additional_roles = []
        actor.save()
        self.restore(member.pk, role='manager', key=key, status=403)
        self.assertEqual(AuditLog.objects.filter(operation='record.restore').count(), 1)

    def test_restored_user_can_be_deleted_and_restored_again(self):
        member = self.users['member']
        url = f'/api/auth/users/{member.pk}/'
        self.remove('users', [member.pk])
        with CaptureQueriesContext(connection) as single:
            self.history('users')
        self.restore(member.pk)
        self.remove('users', [member.pk], reason='再次删除')
        self.assertNotIn(member.pk, self.user_rows())
        self.assertEqual(self.enable(url).status_code, 404)
        self.assertEqual([row['restored'] for row in self.history('users')], [False, True])
        self.restore(member.pk, reason='再次恢复')
        self.assertIn(member.pk, self.user_rows())
        self.assertEqual([row['restored'] for row in self.history('users')], [True, True])
        with CaptureQueriesContext(connection) as both:
            self.history('users')
        self.assertEqual(len(both), len(single), '已删除记录的恢复状态不能逐条查询')
        removals = AuditLog.objects.filter(operation='record.delete', resource=f'user:{member.pk}').order_by('pk')
        restores = AuditLog.objects.filter(operation='record.restore', resource=f'user:{member.pk}').order_by('pk')
        self.assertEqual([log.detail['deletion'] for log in restores], [log.pk for log in removals])
        self.assertEqual(self.enable(url).status_code, 200)

    def test_unused_attachment_preserves_file_reference(self):
        doc = Document.objects.create(
            project=self.project,
            category='drawing',
            file='protected/test.pdf',
            original_name='测试图纸.pdf',
            sha256='a' * 64,
            size=10,
        )
        self.remove('documents', [doc.pk])
        doc.refresh_from_db()
        self.assertTrue(doc.is_deleted)
        self.assertEqual(doc.file.name, 'protected/test.pdf')

    def test_duplicate_new_request_rejected_and_archiving_locked_ledger_does_not_mutate_it(self):
        entry, _ = self.settled_entry()
        Company.objects.update_or_create(pk=1, defaults={'locked_through': timezone.localdate()})
        self.remove('entries', [entry.pk])
        self.remove('entries', [entry.pk], status=409)
        self.assertFalse(Entry.objects.get(pk=entry.pk).is_deleted)

    def test_missing_key_and_changed_payload_do_not_delete_extra_records(self):
        data = {'resource': 'items', 'ids': [self.item.pk], 'reason': '清理'}
        response = self.clients['admin'].post('/api/business/record-deletions/', data, format='json')
        self.assertEqual(response.status_code, 400)
        key = str(uuid.uuid4())
        self.remove('items', [self.item.pk], key=key)
        other = Item.objects.create(code='OTHER', name='其他物料')
        self.remove('items', [other.pk], key=key, status=409)
        self.assertTrue(Item.objects.filter(pk=other.pk).exists())

    def test_received_purchase_retains_its_lines_and_payable(self):
        purchase = self.purchase(self.project, qty='2', price='30')
        line = purchase.lines.get()
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {
                'lines': [{'line': line.pk, 'quantity': '2'}],
                'location': '主仓',
                'reason': '到货',
            },
        )
        payable = Entry.objects.get(purchase=purchase)
        before = balance(payable)
        self.assert_batch_rejected('purchases', [purchase.pk], '在办项目')
        # 老版本将已收货单移出列表，但收货和应付仍在。按原单号和项目号都应能找到。
        AuditLog.objects.create(
            actor=self.users['admin'],
            resource=f'purchaseorder:{purchase.pk}',
            operation='record.delete',
            detail={'resource': 'purchases', 'mode': 'archive', 'reason': '历史归档'},
        )
        for query in (purchase.code, self.project.code):
            response = self.clients['warehouse'].get(
                '/api/business/purchases/', {'status': 'received', 'search': query}
            )
            self.assertEqual(response.data['count'], 1)
            self.assertEqual(response.data['results'][0]['id'], purchase.pk)
            self.assertNotIn('unit_price', response.data['results'][0]['lines'][0])
        self.assertTrue(PurchaseOrder.objects.filter(pk=purchase.pk).exists())
        self.assertTrue(PurchaseLine.objects.filter(pk=line.pk).exists())
        self.assertEqual(balance(payable), before)
        self.assertIn(purchase.pk, self.listed('purchases'))

    def test_bom_batch_rolls_back_when_later_line_has_incoming_purchase(self):
        unused = BOMLine.objects.create(project=self.project, item=self.item, assembly_unit='A', quantity=2)
        protected = BOMLine.objects.create(project=self.project, item=self.item, assembly_unit='B', quantity=2)
        purchase = PurchaseOrder.objects.create(
            code='PO-BOM',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            due_date=timezone.localdate(),
        )
        PurchaseLine.objects.create(purchase=purchase, item=self.item, bom_line=protected, quantity=1, unit_price=10)
        key = str(uuid.uuid4())
        response = self.remove('bom', [protected.pk, unused.pk], status=409, key=key)
        self.assertEqual(str(response['blocked_id']), str(protected.pk))
        for fragment in [self.item.code, self.item.name, '单元：B', self.project.code, '整批未删除']:
            self.assertIn(fragment, str(response['detail']))
        self.assertEqual(BOMLine.objects.filter(pk__in=[unused.pk, protected.pk]).count(), 2)
        self.assertFalse(AuditLog.objects.filter(operation__in=['record.delete', 'bom.remove']).exists())
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())

    def test_referenced_document_remains_available_and_hidden_from_list(self):
        doc = Document.objects.create(
            project=self.project,
            category='receipt',
            file='protected/evidence.pdf',
            original_name='付款凭证.pdf',
            sha256='b' * 64,
            size=10,
        )
        entry = Entry.objects.filter(project=self.project).first()
        payment = Payment.objects.create(entry=entry, amount=10, date=timezone.localdate(), reason='收款')
        payment.evidence.create(document=doc, reason='补录凭证')
        self.remove('documents', [doc.pk])
        self.assertTrue(Document.objects.filter(pk=doc.pk).exists())
        self.assertNotIn(doc.pk, self.listed('documents'))
        self.assertTrue(payment.evidence.filter(document=doc).exists())

    def test_archive_is_excluded_from_list_export_but_not_financial_summary(self):
        # Open receivables can no longer be archived; a settled entry keeps the list/export/summary contract.
        entry, _ = self.settled_entry('已结清安装费')
        client = self.clients['admin']
        before = client.get('/api/business/entries/summary/').data
        self.assertNotEqual(before['receivable'], '0.00')
        self.remove('entries', [entry.pk])
        self.assertEqual(client.get('/api/business/entries/summary/').data, before)
        self.assertNotIn(entry.pk, self.listed('entries'))
        response = client.get('/api/business/entries/export/?file_format=csv')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(entry.title, response.content.decode('utf-8-sig'))

    def test_open_entries_rejected_until_settled_or_cancelled(self):
        today = timezone.localdate()
        settled, _ = self.settled_entry()
        cancelled = Entry.objects.create(
            project=self.project,
            kind='expense',
            title='已取消费用',
            amount='80',
            credit_amount='80',
            cancelled=True,
            due_date=today,
        )
        refund = Entry.objects.create(
            project=self.project,
            kind='expense',
            title='待退款费用',
            amount='60',
            credit_amount='60',
            cancelled=True,
            due_date=today,
        )
        Payment.objects.create(entry=refund, amount='60', date=today, reason='已付款后取消')
        drafted, _ = self.settled_entry('待对账费用')
        Reconciliation.objects.create(
            code='RC-DRAFT', entry=drafted, kind='settlement', approved_amount=10, reason='核对'
        )
        open_entry = Entry.objects.create(
            project=self.project, kind='expense', title='未付费用', amount='50', due_date=today
        )
        receivable = Entry.objects.get(project=self.project, kind='receivable')
        before = self.clients['admin'].get('/api/business/entries/summary/').data
        for obj, fragments in [
            (receivable, ('余额 10000.00 元', '结清')),
            (refund, ('待退款 60.00 元', '退款对账')),
            (drafted, ('待确认的对账单', '确认或作废')),
            (open_entry, ('余额 50.00 元',)),
        ]:
            with self.subTest(entry=obj.title):
                self.assert_batch_rejected('entries', [settled.pk, cancelled.pk, obj.pk], *fragments)
        self.assertEqual(self.clients['admin'].get('/api/business/entries/summary/').data, before)
        self.remove('entries', [settled.pk, cancelled.pk])
        self.assertFalse({settled.pk, cancelled.pk} & self.listed('entries'))

    def test_payment_rejected_while_its_entry_is_open(self):
        _, settled_payment = self.settled_entry()
        receivable = Entry.objects.get(project=self.project, kind='receivable')
        open_payment = Payment.objects.create(entry=receivable, amount='100', date=timezone.localdate(), reason='收款')
        self.assert_batch_rejected('payments', [settled_payment.pk, open_payment.pk], '9900.00 元', '冲销')
        self.remove('payments', [settled_payment.pk])
        self.assertNotIn(settled_payment.pk, self.listed('payments'))

    def test_reconciliation_rejected_while_draft_or_allowance_remains(self):
        entry = Entry.objects.create(
            project=self.project, kind='expense', title='对账费用', amount='100', due_date=timezone.localdate()
        )

        def statement(code, amount=100, **extra):
            return Reconciliation.objects.create(
                code=code,
                entry=entry,
                kind='settlement',
                approved_amount=amount,
                snapshot={'balance': '100'},
                reason='核对',
                **extra,
            )

        used = statement('RC-USED', status='confirmed')
        Payment.objects.create(entry=entry, reconciliation=used, amount='100', date=timezone.localdate(), reason='付清')
        voided = statement('RC-VOID', 50, status='void', void_reason='重复生成')
        draft = statement('RC-WAIT')
        left = statement('RC-LEFT', 30, status='confirmed')
        self.assert_batch_rejected('reconciliations', [used.pk, voided.pk, draft.pk], '待确认', '确认或作废')
        self.assert_batch_rejected('reconciliations', [used.pk, voided.pk, left.pk], '30.00 元', '作废')
        self.remove('reconciliations', [used.pk, voided.pk])
        self.assertFalse({used.pk, voided.pk} & self.listed('reconciliations'))

    def test_bank_records_and_matches_rejected_while_unmatched_or_under_review(self):
        receivable = Entry.objects.get(project=self.project, kind='receivable')
        payment = Payment.objects.create(entry=receivable, amount='30', date=timezone.localdate(), reason='收款')
        matched = self.bank('BK-FULL')
        full_match = BankMatch.objects.create(bank=matched, payment=payment, amount=10, reason='匹配')
        voided = self.bank('BK-VOID', void_reason='重复登记')
        partial = self.bank('BK-PART')
        partial_match = BankMatch.objects.create(bank=partial, payment=payment, amount=4, reason='部分匹配')
        review = self.bank('BK-REVIEW', needs_review=True)
        BankMatch.objects.create(bank=review, payment=payment, amount=10, reason='匹配')
        unclaimed = self.bank('BK-OPEN', amount='-8')
        for obj, fragments in [(partial, ('6.00 元', '认领')), (review, ('户名',)), (unclaimed, ('8.00 元',))]:
            with self.subTest(bank=obj.reference):
                self.assert_batch_rejected('bank-records', [matched.pk, voided.pk, obj.pk], *fragments)
        before = AuditLog.objects.filter(operation='record.delete').count()
        key = str(uuid.uuid4())
        detail = str(self.remove('bank-matches', [full_match.pk, partial_match.pk], status=409, key=key))
        self.assertIn('6.00 元', detail)
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), before)
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())
        self.remove('bank-records', [matched.pk, voided.pk])
        self.remove('bank-matches', [full_match.pk])
        self.assertFalse({matched.pk, voided.pk} & self.listed('bank-records'))

    def test_delivery_rejected_until_accepted_and_warranty_ends(self):
        today = timezone.localdate()
        old = today - timedelta(days=400)

        def delivery(code, **extra):
            return Delivery.objects.create(code=code, project=self.project, quantity=1, shipped_date=old, **extra)

        expired = delivery('DL-EXP', accepted_date=old, warranty_until=today - timedelta(days=1))
        waiting = delivery('DL-WAIT')
        # The last warranty day still allows free service against this batch.
        warranty = delivery('DL-WARR', accepted_date=old, warranty_until=today)
        self.assert_batch_rejected('deliveries', [expired.pk, waiting.pk], '尚未验收', '完成验收')
        self.assert_batch_rejected('deliveries', [expired.pk, warranty.pk], f'质保期内（至 {today}）', '售后')
        self.remove('deliveries', [expired.pk])
        self.assertNotIn(expired.pk, self.listed('deliveries'))
        # Ended projects can tidy their remaining batches.
        self.project.status = 'cancelled'
        self.project.save()
        self.remove('deliveries', [waiting.pk, warranty.pk])
        self.assertFalse({waiting.pk, warranty.pk} & self.listed('deliveries'))

    def test_accepted_project_bom_rejection_explains_lock(self):
        line = BOMLine.objects.create(project=self.project, item=self.item, quantity=2)
        force_status(self.project, 'warranty')
        detail = str(self.remove('bom', [line.pk], status=409))
        self.assertIn('项目已验收，BOM 已锁定', detail)
        self.assertIn('变更流程', detail)
        self.assertNotIn('当前状态不允许', detail)
        self.assertFalse(AuditLog.objects.filter(operation__in=['record.delete', 'bom.remove']).exists())


class DeletionConcurrencyTests(BusinessFixtures, TransactionTestCase):
    def setUp(self):
        self.setup_business()

    def test_reference_creation_waits_for_deletion_then_revalidates_live_customer(self):
        from apps.business.services import deletions

        checking, writer_started, writer_done = Event(), Event(), Event()
        original = deletions.references

        def held_references(obj, **kwargs):
            checking.set()
            self.assertTrue(writer_started.wait(5))
            self.assertFalse(writer_done.wait(0.2), '关联写入必须等待删除事务完成')
            return original(obj, **kwargs)

        def remove():
            close_old_connections()
            try:
                return self.post(
                    'admin',
                    'record-deletions/',
                    {
                        'resource': 'partners',
                        'ids': [self.customer.pk],
                        'reason': '并发验收',
                    },
                )
            finally:
                close_old_connections()

        def create_sale():
            close_old_connections()
            try:
                self.assertTrue(checking.wait(5))
                writer_started.set()
                return self.post(
                    'general_manager',
                    'sales/',
                    {
                        'name': '并发销售',
                        'customer': self.customer.pk,
                        'manager': self.users['general_manager'].pk,
                    },
                    status=404,
                )
            finally:
                writer_done.set()
                close_old_connections()

        with patch.object(deletions, 'references', held_references), ThreadPoolExecutor(max_workers=2) as pool:
            removal = pool.submit(remove)
            writer = pool.submit(create_sale)
            self.assertEqual(removal.result(timeout=10)['count'], 1)
            writer.result(timeout=10)
        self.assertFalse(SalesOrder.objects.exists())
        self.assertFalse(Partner.objects.filter(pk=self.customer.pk).exists())
        self.assertEqual(AuditLog.objects.filter(operation='record.delete').count(), 1)
