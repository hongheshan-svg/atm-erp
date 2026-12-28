"""代采购项目的发货签收，与设备项目带遗留发货。数据均为虚构。"""

import uuid
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.accounts.models import User
from apps.business.models import (
    BOMLine,
    BossApproval,
    Delivery,
    DeliveryPunchItem,
    Entry,
    Project,
    PurchaseOrder,
    Reconciliation,
    Stock,
    StockMove,
    Task,
)
from apps.core.models import Company

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


class ShippingFixtures(BusinessFixtures):
    def setUp(self):
        self.enterContext(freeze_today(TODAY))
        self.setup_business()

    def ready(self, project, role='manager'):
        return self.get(role, f'projects/{project.pk}/readiness/')

    def ship(self, project, role='manager', status=200, **data):
        return self.post(role, f'projects/{project.pk}/ship/', {'date': TODAY, **data}, status=status)

    def receive(self, purchase, quantity):
        line = purchase.lines.get()
        self.post(
            'warehouse', f'purchases/{purchase.pk}/receive/', {'lines': [{'line': line.pk, 'quantity': quantity}]}
        )

    def issue(self, project, quantity, status=200):
        stock = Stock.objects.get(item=self.item)
        return self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'quantity': quantity},
            status=status,
        )


class TradeTests(ShippingFixtures, TestCase):
    def trade_project(self):
        sale = self.post(
            'general_manager',
            'sales/',
            {'name': '代购电机', 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
            status=201,
        )
        self.post('general_manager', f'sales/{sale["id"]}/quote/', {'amount': '800'})
        signed = self.post(
            'general_manager',
            f'sales/{sale["id"]}/sign/',
            {
                'date': TODAY,
                'project_type': 'trade',
                'manager': self.users['manager'].pk,
                'members': [],
                'milestones': [{'title': '货款', 'amount': '800', 'due_date': TODAY}],
            },
        )
        return Project.objects.get(pk=signed['project'])

    def receipt(self, project):
        response = self.clients['manager'].post(
            '/api/business/documents/',
            {'project': project.pk, 'category': 'delivery', 'file': SimpleUploadedFile('sign.pdf', b'%PDF-1.4 signed')},
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def test_goods_go_through_the_warehouse_in_batches_without_bom_or_tasks(self):
        project = self.trade_project()
        self.assertEqual((project.project_type, project.status), ('trade', 'active'))
        self.ship(project, status=409)
        purchase = self.purchase(project)
        self.receive(purchase, '3')
        self.issue(project, '3')
        self.assertEqual(self.ready(project)['goods']['warehouse'][0]['quantity'], '3.000')
        self.ship(project, final=True, status=409)  # 还有 2 件没到货
        self.ship(project, lines=[{'item': self.item.pk, 'quantity': '4'}], status=409)
        self.assertFalse(Delivery.objects.exists())
        self.ship(project)
        first = Delivery.objects.get()
        self.assertEqual((first.quantity, first.tasks.get().kind), (0, 'acceptance'))
        # 已发走的货不能再退回仓库。
        move = StockMove.objects.get(kind='issue')
        self.post('warehouse', f'moves/{move.pk}/return-material/', {'quantity': '1', 'reason': '多领'}, status=409)
        self.receive(purchase, '2')
        self.issue(project, '2')
        self.ship(project, final=True)
        last = Delivery.objects.latest('pk')
        self.assertEqual(last.quantity, 1)
        for delivery in (first, last):
            self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY})
        project.refresh_from_db()
        self.assertEqual(project.status, 'warranty')
        self.assertEqual(self.get('manager', f'deliveries/{last.pk}/')['stage'], 'accepted')

    def test_direct_shipment_books_receipt_issue_and_signature_together(self):
        project = self.trade_project()
        purchase = self.purchase(project)
        line = purchase.lines.get()
        data = {
            'mode': 'direct',
            'final': True,
            'signed_by': '李工',
            'purchase_lines': [{'line': line.pk, 'quantity': '5'}],
        }
        # 项目经理批准过这张采购：没有签收单不能自己确认到货，什么都不留下。
        self.assertTrue(self.ready(project)['goods']['direct'][0]['document_required'])
        self.assertIn('签收单', str(self.ship(project, **data, status=400)))
        self.assertFalse(StockMove.objects.exists() or Delivery.objects.exists())
        document = self.receipt(project)
        self.ship(project, **data, document=document)
        purchase.refresh_from_db()
        project.refresh_from_db()
        delivery = Delivery.objects.get()
        self.assertEqual((purchase.status, project.status), ('received', 'warranty'))
        self.assertEqual((delivery.direct, delivery.signed_by, str(delivery.accepted_date)), (True, '李工', TODAY))
        stock = Stock.objects.get(location='供应商直发')
        self.assertEqual((stock.quantity, stock.value), (Decimal('0'), Decimal('0')))
        self.assertEqual(
            list(StockMove.objects.order_by('pk').values_list('kind', 'value')),
            [('receipt', Decimal('500.00')), ('issue', Decimal('-500.00'))],
        )
        self.assertFalse(project.tasks.filter(status='open').exists())
        # 签收单是付款依据，不能删，也不能重复用。
        self.post('manager', f'documents/{document}/remove/', {'reason': '传错'}, status=409)

    def test_someone_who_did_not_approve_may_sign_without_document(self):
        project = self.trade_project()
        other = User.objects.create_user(username='manager2', role='manager')
        project.members.add(other)
        self.users['manager2'] = other
        self.setup_business()
        purchase = self.purchase(project)
        lines = [{'line': purchase.lines.get().pk, 'quantity': '2'}]
        self.ship(project, 'manager2', mode='direct', purchase_lines=lines, status=400)  # 没填签收人
        self.ship(project, 'manager2', mode='direct', purchase_lines=lines, signed_by='李工')
        purchase.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual((purchase.status, project.status), ('partial', 'delivering'))
        self.ship(
            project,
            'manager2',
            mode='direct',
            purchase_lines=[{**lines[0], 'quantity': '9'}],
            signed_by='李工',
            status=409,
        )
        self.assertEqual(Delivery.objects.count(), 1)
        # 最后一批漏勾「全部发完」：没有货可发时单独补登记，不另建发货单。
        self.ship_finish(project, status=409)
        self.ship(
            project,
            'manager2',
            mode='direct',
            purchase_lines=[{**lines[0], 'quantity': '3'}],
            signed_by='李工',
        )
        self.assertTrue(self.ready(project)['goods']['can_finish'])
        self.ship_finish(project)
        project.refresh_from_db()
        self.assertEqual((project.status, Delivery.objects.count()), ('warranty', 2))

    def ship_finish(self, project, status=200):
        self.post('manager', f'projects/{project.pk}/ship/', {'mode': 'finish'}, status=status)

    def test_signed_project_can_be_corrected_between_equipment_and_trade(self):
        project = self.active_project()
        path = f'projects/{project.pk}/edit/'
        task = Task.objects.create(
            project=project, kind='design', title='画图', assignee=self.users['manager'], status='open'
        )
        self.post('manager', path, {'project_type': 'trade', 'reason': '建错'}, status=409)
        Task.objects.filter(pk=task.pk).update(status='cancelled')
        self.post('manager', path, {'project_type': 'research', 'reason': '建错'}, status=409)
        self.post('manager', path, {'project_type': 'trade', 'reason': '建错'})
        project.refresh_from_db()
        self.assertTrue(project.is_trade)
        self.assertEqual(Entry.objects.get(project=project, kind='receivable').amount, Decimal('10000'))
        stages = self.get('manager', 'tasks/milestone-template/', {'project': project.pk})
        self.assertEqual([row['value'] for row in stages['stages']], ['purchase', 'shipping', 'site'])
        self.assertNotIn('site_install', [row['milestone'] for row in stages['nodes']])
        self.post(
            'manager',
            'tasks/',
            {'project': project.pk, 'kind': 'design', 'title': '画图', 'assignee': self.users['manager'].pk},
            status=400,
        )


class OpenItemTests(ShippingFixtures, TestCase):
    def equipment(self, quantity='5'):
        project = self.active_project()
        BOMLine.objects.create(project=project, item=self.item, quantity=quantity)
        for kind in ('design', 'assembly', 'test'):
            Task.objects.create(
                project=project,
                kind=kind,
                title=f'{kind} 任务',
                assignee=self.users['manager'],
                status='open' if kind == 'test' else 'done',
            )
        purchase = self.purchase(project)
        self.receive(purchase, '5')
        self.issue(project, '4')
        return project

    def leftovers(self, **values):
        return {'reason': '客户急用，现场收尾', 'owner': self.users['member'].pk, 'due_date': '2026-09-20', **values}

    def test_missing_material_and_open_task_travel_as_tracked_items(self):
        project = self.equipment()
        self.ship(project, quantity=1, status=409)
        preview = self.ready(project)['open_items']
        self.assertEqual(len(preview), 2)
        for bad in ({'reason': ''}, {'owner': None}, {'due_date': None}, {'due_date': '2026-09-01'}):
            self.ship(project, quantity=1, open_items=self.leftovers(**bad), status=400)
        self.assertFalse(Delivery.objects.exists())
        task_row = next(row for row in preview if row['key'].startswith('task:'))
        lines = [{'key': task_row['key'], 'owner': self.users['manager'].pk, 'due_date': '2026-09-12'}]
        result = self.ship(project, quantity=1, open_items=self.leftovers(lines=lines))
        self.assertEqual(result['open_items'], 2)
        delivery = Delivery.objects.get()
        # 只记实际随货的 4 件。
        self.assertEqual(delivery.material_requirements, [{'item': self.item.pk, 'quantity': '4.000'}])
        task_item, material = (DeliveryPunchItem.objects.get(**{f'{name}__isnull': False}) for name in ('task', 'item'))
        self.assertEqual((task_item.owner, str(task_item.due_date)), (self.users['manager'], '2026-09-12'))
        self.assertEqual((material.quantity, material.owner), (Decimal('1.000'), self.users['member']))

        # 客户可以先验收；没关完不能结项。
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY})
        project.refresh_from_db()
        self.assertEqual(project.status, 'warranty')
        checks = {row['key']: row for row in self.ready(project)['close']}
        self.assertFalse(checks['punch_items']['ok'])

        # 任务完成、缺料补领后自动关闭；验收后补领不必另开售后任务。
        self.post('manager', f'tasks/{task_item.task_id}/complete/', {'completed_date': TODAY})
        self.issue(project, '1')
        self.assertFalse(DeliveryPunchItem.objects.filter(status='open').exists())
        self.assertTrue({row['key']: row for row in self.ready(project)['close']}['punch_items']['ok'])
        # 补发的也算已交付，不能再退；补齐以后恢复原规则。
        move = StockMove.objects.filter(kind='issue').latest('pk')
        self.post('warehouse', f'moves/{move.pk}/return-material/', {'quantity': '1', 'reason': '多领'}, status=409)

    def test_missing_bom_and_excess_quantity_still_block(self):
        project = self.equipment()
        self.ship(project, quantity=2, open_items=self.leftovers(), status=409)
        BOMLine.objects.update(is_deleted=True)
        self.ship(project, quantity=1, open_items=self.leftovers(), status=409)
        self.assertEqual(self.ready(project)['open_items'], [])
        self.assertFalse(DeliveryPunchItem.objects.exists())

    def test_second_batch_does_not_register_the_same_leftover_twice(self):
        project = self.active_project(equipment=2)
        BOMLine.objects.create(project=project, item=self.item, quantity='10')
        for kind in ('design', 'assembly', 'test'):
            Task.objects.create(project=project, kind=kind, title=kind, assignee=self.users['manager'], status='done')
        purchase = self.purchase(project)
        self.receive(purchase, '5')
        self.issue(project, '4')
        self.ship(project, quantity=1, open_items=self.leftovers())
        self.assertEqual(DeliveryPunchItem.objects.get().quantity, Decimal('1.000'))
        self.issue(project, '1')
        self.assertEqual(DeliveryPunchItem.objects.get().status, 'closed')
        self.ship(project, quantity=1, open_items=self.leftovers())
        item = DeliveryPunchItem.objects.get(status='open')
        self.assertEqual(item.quantity, Decimal('5.000'))


class BatchApprovalTests(ShippingFixtures, TestCase):
    LIST = 'batch-approvals/'

    def rows(self, role='manager'):
        return self.get(role, self.LIST)['results']

    def send(self, rows, role='manager', status=200, key=None):
        items = [{name: row[name] for name in ('type', 'id', 'version')} for row in rows]
        return self.post(role, self.LIST, {'items': items}, status=status, key=key)

    def test_each_order_is_approved_on_its_own_and_failures_stay(self):
        project = self.active_project()
        first, second = (self.purchase(project, qty='1', approve=False) for _ in range(2))
        rows = self.rows()
        self.assertEqual({row['id'] for row in rows}, {first.pk, second.pk})
        # 列表打开以后第二张被改过。
        second.lines.update(unit_price='120')
        result = self.send(rows, key='same-key')
        self.assertEqual((result['approved'], result['failed']), (1, 1))
        self.assertEqual(
            set(PurchaseOrder.objects.values_list('pk', 'status')), {(first.pk, 'approved'), (second.pk, 'submitted')}
        )
        self.assertEqual(self.send(rows, key='same-key')['approved'], 1)
        self.assertEqual(Entry.objects.filter(purchase=first).count(), 1)

    def test_over_budget_and_own_orders_need_a_reason(self):
        project = self.active_project()
        Project.objects.filter(pk=project.pk).update(budget_materials='50', budget_labor='0', budget_expenses='0')
        purchase = self.purchase(project, qty='1', approve=False)
        row = self.rows()[0]
        self.assertIn('超预算', row['blocked'])
        self.assertEqual(self.send([row])['failed'], 1)
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        for role in ('admin', 'purchaser', 'member', 'warehouse'):
            self.send([row], role=role, status=403)

    def test_general_manager_batches_payments_but_not_important_changes(self):
        self.post('admin', 'procurement-rules/', {'boss_purchase_amount': '2000', 'boss_payment_amount': '2000'})
        self.post(
            'finance', 'boss-approvals/', {'kind': 'other', 'title': '投标押金', 'payee': '某某', 'amount': '3000'}
        )
        rows = self.rows('general_manager')
        self.assertEqual([row['type'] for row in rows], ['boss'])
        self.assertEqual(self.send(rows, 'general_manager')['approved'], 1)
        self.post('general_manager', self.LIST, {'items': [{'type': 'payroll', 'id': 1, 'version': ''}]}, status=400)
        self.send([rows[0], rows[0]], 'general_manager', status=400)


class CorrectionTests(ShippingFixtures, TestCase):
    """发货、签收、整改项和审批填错以后都能改回来。"""

    trade_project, receipt = TradeTests.trade_project, TradeTests.receipt
    equipment, leftovers = OpenItemTests.equipment, OpenItemTests.leftovers

    def undo(self, delivery, step, status=200, role='manager', **data):
        return self.post(role, f'deliveries/{delivery.pk}/undo-{step}/', {'reason': '填错了', **data}, status=status)

    def problems(self, delivery):
        return self.get('manager', f'deliveries/{delivery.pk}/corrections/')

    def test_acceptance_then_shipment_are_undone_and_registered_again(self):
        project = self.equipment()
        entry = Entry.objects.get(project=project, kind='receivable')
        Entry.objects.filter(pk=entry.pk).update(trigger='all_accepted', trigger_days=5, triggered_on=None)
        self.ship(project, quantity=1, open_items=self.leftovers())
        delivery = Delivery.objects.get()
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY})
        entry.refresh_from_db()
        self.assertIsNotNone(entry.triggered_on)
        due = entry.due_date
        self.assertIn('先撤销验收', self.problems(delivery)['undo_ship'][0])
        self.undo(delivery, 'ship', status=409)
        self.undo(delivery, 'accept', status=403, role='warehouse')
        self.undo(delivery, 'accept', status=400, reason='')
        self.undo(delivery, 'accept')
        for row in (project, delivery, entry):
            row.refresh_from_db()
        self.assertEqual((project.status, delivery.accepted_date, delivery.warranty_until), ('delivering', None, None))
        self.assertEqual((entry.triggered_on, entry.due_date), (None, due))
        # 随验收自动完成的安装任务一起退回，可以重新登记验收。
        self.assertEqual(set(delivery.tasks.values_list('status', flat=True)), {'open'})
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY})
        self.undo(delivery, 'accept')
        self.undo(delivery, 'ship')
        project.refresh_from_db()
        self.assertEqual(project.status, 'active')
        self.assertFalse(project.deliveries.exists() or DeliveryPunchItem.objects.exists())
        self.assertFalse(project.tasks.filter(kind__in=['install', 'acceptance']).exists())
        # 领料出库不变；发货恢复到登记以前，可以按正确内容重新发。
        self.assertEqual(StockMove.objects.filter(project=project, kind='issue').count(), 1)
        self.ship(project, quantity=1, open_items=self.leftovers())
        self.assertEqual(Delivery.objects.get().material_requirements, [{'item': self.item.pk, 'quantity': '4.000'}])

    def test_direct_shipment_is_undone_together_with_receipt_and_issue(self):
        project = self.trade_project()
        purchase = self.purchase(project)
        document = self.receipt(project)
        data = {
            'mode': 'direct',
            'final': True,
            'signed_by': '李工',
            'document': document,
            'purchase_lines': [{'line': purchase.lines.get().pk, 'quantity': '5'}],
        }
        self.ship(project, **data)
        delivery = Delivery.objects.get()
        payable = Entry.objects.get(purchase=purchase)
        self.assertIn('直接撤销发货', self.problems(delivery)['undo_accept'][0])
        self.undo(delivery, 'accept', status=409)
        self.undo(delivery, 'ship')
        purchase.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual((purchase.status, project.status), ('approved', 'active'))
        self.assertEqual(purchase.lines.get().received_quantity, Decimal('0'))
        stock = Stock.objects.get(location='供应商直发')
        self.assertEqual((stock.quantity, stock.value), (Decimal('0'), Decimal('0')))
        self.assertEqual(sum(StockMove.objects.values_list('value', flat=True)), Decimal('0'))
        self.assertEqual(Entry.objects.get(pk=payable.pk).amount, payable.amount)
        # 同一份签收单可以重新使用；数量改小再登记。
        data.update(final=False, purchase_lines=[{**data['purchase_lines'][0], 'quantity': '3'}])
        self.ship(project, **data)
        purchase.refresh_from_db()
        self.assertEqual((purchase.status, purchase.lines.get().received_quantity), ('partial', Decimal('3')))

    def test_reconciled_or_locked_direct_shipment_names_what_to_undo_first(self):
        project = self.trade_project()
        purchase = self.purchase(project)
        self.ship(
            project,
            mode='direct',
            final=True,
            signed_by='李工',
            document=self.receipt(project),
            purchase_lines=[{'line': purchase.lines.get().pk, 'quantity': '5'}],
        )
        delivery = Delivery.objects.get()
        payable = Entry.objects.get(purchase=purchase)
        Reconciliation.objects.create(
            entry=payable,
            code='RC-T',
            kind='settlement',
            counterparty_balance='500',
            approved_amount='500',
            basis='合同',
        )
        self.assertIn('作废对账单', self.problems(delivery)['undo_ship'][0])
        self.undo(delivery, 'ship', status=409)
        Reconciliation.objects.update(status='void')
        Company.objects.update_or_create(pk=1, defaults={'locked_through': TODAY})
        self.undo(delivery, 'ship', status=409)
        self.assertTrue(Delivery.objects.exists())

    def test_only_the_latest_batch_and_the_finish_flag_can_be_taken_back(self):
        project = self.trade_project()
        purchase = self.purchase(project)
        for quantity, final in (('2', False), ('3', True)):
            self.receive(purchase, quantity)
            self.issue(project, quantity)
            self.ship(project, final=final)
        first, last = Delivery.objects.order_by('pk')
        self.undo(first, 'ship', status=409)
        self.undo(first, 'finish', status=409)
        self.undo(last, 'finish')
        self.assertTrue(self.ready(project)['goods']['can_finish'])
        self.undo(last, 'ship', expected_updated_at='旧版本', status=409)
        self.undo(last, 'ship')
        self.assertEqual(self.ready(project)['goods']['warehouse'][0]['quantity'], '3.000')
        project.refresh_from_db()
        self.assertEqual(project.status, 'delivering')

    def test_signature_and_punch_items_can_be_corrected(self):
        project = self.trade_project()
        purchase = self.purchase(project)
        old = self.receipt(project)
        self.ship(
            project,
            mode='direct',
            signed_by='李公',
            document=old,
            purchase_lines=[{'line': purchase.lines.get().pk, 'quantity': '1'}],
        )
        delivery = Delivery.objects.get()
        path = f'deliveries/{delivery.pk}/'
        self.post('manager', path + 'metadata/', {'signed_by': '李工'}, status=400)
        new = self.receipt(project)
        self.post('manager', path + 'metadata/', {'signed_by': '李工', 'document': new, 'reason': '名字写错'})
        delivery.refresh_from_db()
        self.assertEqual((delivery.signed_by, delivery.sign_document_id), ('李工', new))
        self.post('manager', f'documents/{old}/remove/', {'reason': '传错'})

        self.post('manager', path + 'punch-items/', {'stage': 'fat', 'title': '漏由'}, status=201)
        item = DeliveryPunchItem.objects.get()
        edit = {'title': '漏油', 'owner': self.users['manager'].pk, 'due_date': '2026-09-30'}
        self.post('manager', f'{path}punch-items/{item.pk}/edit/', edit)
        item.refresh_from_db()
        self.assertEqual((item.title, item.owner), ('漏油', self.users['manager']))
        self.post('warehouse', f'{path}punch-items/{item.pk}/remove/', {'reason': '重复'}, status=403)
        self.post('manager', f'{path}punch-items/{item.pk}/remove/', {'reason': '重复'})
        self.assertFalse(DeliveryPunchItem.objects.exists())

    def test_leftover_owner_changes_but_its_content_stays(self):
        project = self.equipment()
        self.ship(project, quantity=1, open_items=self.leftovers())
        item = DeliveryPunchItem.objects.get(item__isnull=False)
        path = f'deliveries/{item.delivery_id}/punch-items/{item.pk}/'
        self.post('manager', path + 'edit/', {'title': '别的'}, status=400)
        self.post('manager', path + 'edit/', {'owner': None}, status=400)
        self.post('manager', path + 'edit/', {'owner': self.users['manager'].pk, 'due_date': '2026-10-08'})
        self.post('manager', path + 'remove/', {'reason': '不要'}, status=409)
        item.refresh_from_db()
        self.assertEqual((item.owner, str(item.due_date)), (self.users['manager'], '2026-10-08'))

    def test_wrong_general_manager_approval_goes_back_to_pending_until_used(self):
        self.post('admin', 'procurement-rules/', {'boss_purchase_amount': '2000', 'boss_payment_amount': '2000'})
        self.post('finance', 'boss-approvals/', {'kind': 'other', 'title': '押金', 'payee': '某某', 'amount': '3000'})
        approval = BossApproval.objects.get()
        path = f'boss-approvals/{approval.pk}/'
        self.post('general_manager', path + 'revoke/', {'reason': '还没批'}, status=409)
        self.post('general_manager', path + 'approve/')
        self.assertTrue(self.get('general_manager', 'boss-approvals/?status=approved')['results'][0]['can_revoke'])
        self.post('finance', path + 'revoke/', {'reason': '批错'}, status=403)
        self.post('general_manager', path + 'revoke/', {'reason': '批错'})
        approval.refresh_from_db()
        self.assertEqual((approval.status, approval.decided_by), ('pending', None))
        self.post('general_manager', path + 'approve/')

    def test_restarting_due_dates_needs_the_general_manager_when_that_rule_is_on(self):
        self.post('admin', 'procurement-rules/', {'boss_due_date': True})
        project = self.equipment()
        entry = Entry.objects.get(project=project, kind='receivable')
        Entry.objects.filter(pk=entry.pk).update(trigger='all_accepted', trigger_days=5, triggered_on=None)
        self.ship(project, quantity=1, open_items=self.leftovers())
        delivery = Delivery.objects.get()
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY})
        self.undo(delivery, 'accept', status=409)
        delivery.refresh_from_db()
        self.assertIsNotNone(delivery.accepted_date)
        approval = BossApproval.objects.get()
        self.post('general_manager', f'boss-approvals/{approval.pk}/approve/')
        delivery.refresh_from_db()
        entry.refresh_from_db()
        self.assertEqual((delivery.accepted_date, entry.triggered_on), (None, None))
