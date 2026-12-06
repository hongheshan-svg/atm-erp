"""全链路例外管理雷达与企微每日异常早报测试：覆盖 5 类风险、权限与金额隔离、幂等推送与管理命令。"""

from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.business.models import (
    BOMLine,
    Delivery,
    DeliveryPunchItem,
    Entry,
    Item,
    Partner,
    Payment,
    Project,
    PurchaseLine,
    PurchaseOrder,
    SalesOrder,
    Stock,
    StockMove,
)

User = get_user_model()


class ExceptionRadarTests(APITestCase):
    def setUp(self):
        today = timezone.localdate()
        self.admin = User.objects.create_user(
            username='radar_admin', password='p', role='admin', wecom_userid='wx_admin'
        )
        self.manager = User.objects.create_user(
            username='radar_mgr', password='p', role='manager', wecom_userid='wx_mgr'
        )
        self.purchaser = User.objects.create_user(
            username='radar_buyer', password='p', role='purchaser', wecom_userid='wx_buyer'
        )
        self.warehouse = User.objects.create_user(username='radar_wh', password='p', role='warehouse')
        self.engineer = User.objects.create_user(username='radar_eng', password='p', role='mechanical_engineer')

        self.customer = Partner.objects.create(code='CUS-RAD', name='雷达客户', kind='customer')
        self.supplier = Partner.objects.create(code='SUP-RAD', name='雷达供应商', kind='supplier')

        self.project = Project.objects.create(
            code='PRJ-RAD-01',
            name='自动贴标线',
            customer=self.customer,
            manager=self.manager,
            status='active',
            due_date=today + timedelta(days=3),
            budget_materials=Decimal('50000.00'),
            budget_labor=Decimal('20000.00'),
            budget_expenses=Decimal('10000.00'),
        )
        self.sale = SalesOrder.objects.create(
            code='SO-RAD-01',
            name='自动贴标线',
            customer=self.customer,
            manager=self.manager,
            project=self.project,
            contract_amount=Decimal('100000.00'),
            status='signed',
            due_date=today + timedelta(days=3),
        )
        self.project.members.add(self.engineer)

        self.item = Item.objects.create(code='M-RAD-01', name='工业相机', unit='套', part_type='standard')
        # 1. BOM 交期倒挂：需要 2 套，需求日 = 今天+2，但 PO 承诺交期 = 今天+12
        self.bom_line = BOMLine.objects.create(
            project=self.project,
            item=self.item,
            assembly_unit='视觉工位',
            quantity=Decimal('2.000'),
            required_date=today + timedelta(days=2),
        )
        self.po_late = PurchaseOrder.objects.create(
            code='PO-RAD-LATE',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            due_date=today + timedelta(days=12),
        )
        PurchaseLine.objects.create(
            purchase=self.po_late,
            item=self.item,
            bom_line=self.bom_line,
            quantity=Decimal('2.000'),
            unit_price=Decimal('46000.00'),  # 92,000 在途 -> 超 80,000 总预算且毛利率仅 8%
            due_date=today + timedelta(days=12),
        )

        # 2. 逾期未催采购：到期日 = 6 天前，且近 3 天无催货记录
        self.item2 = Item.objects.create(code='M-RAD-02', name='光纤传感器', unit='个', part_type='standard')
        self.po_overdue = PurchaseOrder.objects.create(
            code='PO-RAD-OLD',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            due_date=today - timedelta(days=6),
        )
        PurchaseLine.objects.create(
            purchase=self.po_overdue,
            item=self.item2,
            quantity=Decimal('5.000'),
            unit_price=Decimal('100.00'),
            due_date=today - timedelta(days=6),
        )

        # 3. 四流缺口：采购应付已付款 60,000 但未收进项票
        payable = Entry.objects.create(
            project=self.project,
            purchase=self.po_late,
            kind='payable',
            title='预付货款',
            amount=Decimal('60000.00'),
            due_date=today,
        )
        Payment.objects.create(entry=payable, amount=Decimal('60000.00'), date=today, method='bank')

        # 4. FAT 整改未闭环（项目交期在 3 天内）
        delivery = Delivery.objects.create(
            project=self.project,
            code='DLV-RAD-01',
            quantity=1,
            shipped_date=today,
        )
        DeliveryPunchItem.objects.create(
            delivery=delivery,
            stage=DeliveryPunchItem.Stage.FAT,
            title='安全光栅联锁复检',
            status=DeliveryPunchItem.Status.OPEN,
        )

        # 确保实际领料成本字段也可正常叠加
        stock = Stock.objects.create(
            item=self.item2, location='主仓', quantity=Decimal('1.000'), value=Decimal('100.00')
        )
        StockMove.objects.create(
            stock=stock,
            project=self.project,
            kind='issue',
            quantity=Decimal('-1.000'),
            value=Decimal('-100.00'),
            reason='领料',
        )

    def test_admin_sees_all_five_exception_categories(self):
        self.client.force_authenticate(self.admin)
        res = self.client.get('/api/business/workbench/exceptions/')
        self.assertEqual(res.status_code, 200)
        cats = {c['key'] for c in res.data['categories']}
        self.assertEqual(
            cats,
            {
                'schedule_mismatch',
                'stale_overdue_po',
                'four_flow_risk',
                'margin_budget_risk',
                'delivery_punch_risk',
            },
        )
        self.assertGreaterEqual(res.data['high_count'], 4)
        self.assertEqual(res.data['total_count'], len(res.data['items']))

    def test_draft_purchase_dates_are_not_supplier_commitments(self):
        self.po_late.status = 'draft'
        self.po_late.save(update_fields=['status'])
        self.client.force_authenticate(self.admin)
        res = self.client.get('/api/business/workbench/exceptions/')
        self.assertEqual(res.status_code, 200)
        self.assertFalse([row for row in res.data['items'] if row['category'] == 'schedule_mismatch'])

    def test_non_money_roles_never_see_financial_exception_categories(self):
        # 仓管只能看交期倒挂与逾期未催采购，绝对不能看到四流缺口与超预算/低毛利
        self.client.force_authenticate(self.warehouse)
        res = self.client.get('/api/business/workbench/exceptions/')
        self.assertEqual(res.status_code, 200)
        cats = {c['key'] for c in res.data['categories']}
        self.assertIn('schedule_mismatch', cats)
        self.assertIn('stale_overdue_po', cats)
        self.assertNotIn('four_flow_risk', cats)
        self.assertNotIn('margin_budget_risk', cats)

        # 工程师能看参与项目的交期倒挂与 FAT/SAT 整改，绝对不能看到金额类风险
        self.client.force_authenticate(self.engineer)
        eng_res = self.client.get('/api/business/workbench/exceptions/')
        self.assertEqual(eng_res.status_code, 200)
        eng_cats = {c['key'] for c in eng_res.data['categories']}
        self.assertIn('schedule_mismatch', eng_cats)
        self.assertIn('delivery_punch_risk', eng_cats)
        self.assertNotIn('four_flow_risk', eng_cats)
        self.assertNotIn('margin_budget_risk', eng_cats)

    def test_push_daily_brief_permissions_idempotency_and_audience_isolation(self):
        # 非管理员/经理拒绝推送
        self.client.force_authenticate(self.purchaser)
        denied = self.client.post('/api/business/workbench/push-daily-brief/', {}, HTTP_IDEMPOTENCY_KEY='brief-deny-1')
        self.assertEqual(denied.status_code, 403)

        # 管理员推送：模拟 wecom.send_card 断言运营组消息绝不含金额类风险
        sent_calls = []

        def fake_send_card(targets, title, description, path=''):
            sent_calls.append({'targets': list(targets), 'title': title, 'description': description, 'path': path})
            return {'sent': len(targets), 'skipped': False}

        self.client.force_authenticate(self.admin)
        with (
            patch('apps.core.wecom.send_card', side_effect=fake_send_card),
            patch('apps.core.wecom.config_public', return_value={'enabled': True}),
        ):
            r1 = self.client.post('/api/business/workbench/push-daily-brief/', {}, HTTP_IDEMPOTENCY_KEY='brief-ok-1')
            r2 = self.client.post('/api/business/workbench/push-daily-brief/', {}, HTTP_IDEMPOTENCY_KEY='brief-ok-1')

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.data['total_exceptions'], 5)
        # 幂等重放不会重复发卡
        self.assertEqual(len(sent_calls), 2)
        mgmt_call, ops_call = sent_calls
        self.assertIn('四流缺口', mgmt_call['description'])
        self.assertIn('超预算', mgmt_call['description'])
        self.assertNotIn('四流缺口', ops_call['description'])
        self.assertNotIn('超预算', ops_call['description'])
        self.assertNotIn('毛利', ops_call['description'])
        self.assertIn(self.purchaser.pk, ops_call['targets'])

    def test_management_command_dry_run(self):
        out = StringIO()
        call_command('send_daily_brief', '--dry-run', stdout=out)
        output = out.getvalue()
        self.assertIn('[dry-run]', output)
        self.assertIn('共 5 项例外', output)
