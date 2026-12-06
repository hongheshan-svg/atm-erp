from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.business.models import BOMLine, Item, Partner, PurchaseLine, PurchaseOrder

from .test_commercial_chain import TODAY, BusinessFixtures


class PurchaseExpediteAndConsolidateTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project1 = self.active_project()
        self.project2 = self.active_project()
        self.supplier2 = Partner.objects.create(
            code='SUP-EXP-2',
            name='二号协作供应商',
            kind='supplier',
            contact='赵工',
            phone='13800002222',
            payment_term='month30',
        )

    def test_expedite_board_grouping_scopes_and_followup_note(self):
        today = timezone.localdate()
        item2 = Item.objects.create(code='EXP-I2', name='精密气缸', part_type='standard', unit='支')

        # 供应商1：1 行已逾期（-3天）+ 1 行 15 天后到期
        po_late = PurchaseOrder.objects.create(
            code='PO-LATE-1',
            project=self.project1,
            supplier=self.supplier,
            status='approved',
            due_date=today - timedelta(days=3),
        )
        late_line = PurchaseLine.objects.create(
            purchase=po_late,
            item=self.item,
            quantity=Decimal('5.000'),
            unit_price=Decimal('120.00'),
            due_date=today - timedelta(days=3),
        )
        PurchaseLine.objects.create(
            purchase=po_late,
            item=item2,
            quantity=Decimal('2.000'),
            unit_price=Decimal('50.00'),
            due_date=today + timedelta(days=15),
        )

        # 供应商2：1 行 2 天后到期
        po_soon = PurchaseOrder.objects.create(
            code='PO-SOON-2',
            project=self.project2,
            supplier=self.supplier2,
            status='partial',
            due_date=today + timedelta(days=2),
        )
        PurchaseLine.objects.create(
            purchase=po_soon,
            item=item2,
            quantity=Decimal('10.000'),
            received_quantity=Decimal('4.000'),
            unit_price=Decimal('80.00'),
            due_date=today + timedelta(days=2),
        )

        # 仓管可读催货看板，且不暴露任何单价或金额字段
        wh = self.clients['warehouse'].get('/api/business/purchases/expedite/')
        self.assertEqual(wh.status_code, 200)
        self.assertEqual(wh.data['summary']['total_open_lines'], 3)
        self.assertEqual(wh.data['summary']['overdue_lines'], 1)
        self.assertEqual(wh.data['summary']['due_3d_lines'], 1)
        self.assertEqual(wh.data['suppliers'][0]['supplier'], self.supplier.pk)
        first_line = wh.data['suppliers'][0]['lines'][0]
        self.assertNotIn('unit_price', first_line)
        self.assertNotIn('total_amount', first_line)
        self.assertTrue(first_line['overdue'])
        self.assertEqual(first_line['overdue_days'], 3)

        only_overdue = self.clients['purchaser'].get('/api/business/purchases/expedite/?scope=overdue')
        self.assertEqual(only_overdue.status_code, 200)
        self.assertEqual(len(only_overdue.data['suppliers']), 1)
        self.assertEqual(len(only_overdue.data['suppliers'][0]['lines']), 1)

        # 仓管不可登记催货跟进
        self.post('warehouse', f'purchases/{po_late.pk}/expedite/', {'note': '催货'}, status=403)

        # 采购员登记催货跟进并更新承诺交期
        new_due = (today + timedelta(days=4)).isoformat()
        resp = self.post(
            'purchaser',
            f'purchases/{po_late.pk}/expedite/',
            {'note': '供应商已排产，承诺四天后顺丰发出', 'line': late_line.pk, 'due_date': new_due},
            status=200,
        )
        self.assertEqual(resp['id'], po_late.pk)
        late_line.refresh_from_db()
        self.assertEqual(late_line.due_date.isoformat(), new_due)

        refreshed = self.clients['purchaser'].get('/api/business/purchases/expedite/')
        refreshed_line = next(
            row for sup in refreshed.data['suppliers'] for row in sup['lines'] if row['id'] == late_line.pk
        )
        self.assertFalse(refreshed_line['overdue'])
        self.assertEqual(refreshed_line['latest_note']['note'], '供应商已排产，承诺四天后顺丰发出')

        history = self.clients['purchaser'].get(f'/api/business/purchases/{po_late.pk}/handling-history/')
        self.assertEqual(history.status_code, 200)
        self.assertTrue(any(row['operation'] == 'purchase.expedite' for row in history.data['results']))

    def test_consolidated_demand_and_atomic_batch_create(self):
        only_p1 = Item.objects.create(code='ONE-P1', name='专用支架', part_type='custom', unit='件')
        bom1 = BOMLine.objects.create(
            project=self.project1, item=self.item, quantity=Decimal('4'), assembly_unit='上料'
        )
        bom2 = BOMLine.objects.create(
            project=self.project2, item=self.item, quantity=Decimal('6'), assembly_unit='装配'
        )
        BOMLine.objects.create(project=self.project1, item=only_p1, quantity=Decimal('2'), assembly_unit='上料')

        # 仓管无权查看跨项目合单需求或合单生单
        self.assertEqual(
            self.clients['warehouse'].get('/api/business/purchases/consolidated-demand/').status_code,
            403,
        )
        self.post('warehouse', 'purchases/batch-create/', {}, status=403)

        summary = self.clients['purchaser'].get('/api/business/purchases/consolidated-demand/')
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.data['multi_project_items'], 1)
        shared = summary.data['items'][0]
        self.assertEqual(shared['item'], self.item.pk)
        self.assertEqual(shared['project_count'], 2)
        self.assertEqual(shared['total_shortage'], '10.000')

        multi_only = self.clients['purchaser'].get('/api/business/purchases/consolidated-demand/?multi_only=true')
        self.assertEqual(len(multi_only.data['items']), 1)

        # 原子回滚验证：第 2 个项目超缺口，整批拒绝且第 1 个项目也不生成采购单
        bad_payload = {
            'supplier': self.supplier.pk,
            'due_date': TODAY,
            'lines': [
                {
                    'project': self.project1.pk,
                    'item': self.item.pk,
                    'bom_line': bom1.pk,
                    'quantity': '4',
                    'unit_price': '100',
                },
                {
                    'project': self.project2.pk,
                    'item': self.item.pk,
                    'bom_line': bom2.pk,
                    'quantity': '9',
                    'unit_price': '100',
                },
            ],
        }
        self.post('purchaser', 'purchases/batch-create/', bad_payload, status=409)
        self.assertEqual(PurchaseOrder.objects.count(), 0)

        # 合法跨项目合单：一键按项目生成 2 张独立草稿采购单 + 合并发单清单
        good_payload = {
            'supplier': self.supplier.pk,
            'due_date': TODAY,
            'note': '跨项目谈价9折',
            'lines': [
                {
                    'project': self.project1.pk,
                    'item': self.item.pk,
                    'bom_line': bom1.pk,
                    'quantity': '4',
                    'unit_price': '90.00',
                },
                {
                    'project': self.project2.pk,
                    'item': self.item.pk,
                    'bom_line': bom2.pk,
                    'quantity': '6',
                    'unit_price': '90.00',
                },
            ],
        }
        created = self.post('purchaser', 'purchases/batch-create/', good_payload, key='batch-ok-1', status=201)
        self.assertEqual(created['order_count'], 2)
        self.assertEqual(created['grand_total'], '900.00')
        self.assertEqual(len(created['consolidated_lines']), 1)
        self.assertEqual(created['consolidated_lines'][0]['total_quantity'], '10.000')
        self.assertEqual(created['consolidated_lines'][0]['subtotal'], '900.00')
        self.assertEqual(PurchaseOrder.objects.count(), 2)
        self.assertEqual(
            set(PurchaseOrder.objects.values_list('project_id', flat=True)),
            {self.project1.pk, self.project2.pk},
        )
        # 相同 Idempotency-Key 幂等重放不重复建单
        replay = self.post('purchaser', 'purchases/batch-create/', good_payload, key='batch-ok-1', status=201)
        self.assertEqual(replay['batch_ref'], created['batch_ref'])
        self.assertEqual(PurchaseOrder.objects.count(), 2)
