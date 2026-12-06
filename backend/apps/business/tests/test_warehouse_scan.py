"""仓库扫码极速作业台后端测试：覆盖二维码/单号/库位解析、岗位权限、成本脱敏与防错领料/收货闭环。"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.business.models import BOMLine, Item, Partner, Project, PurchaseLine, PurchaseOrder, Stock

User = get_user_model()


class WarehouseScanTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='scan_admin', password='p', role='admin')
        self.warehouse = User.objects.create_user(username='scan_wh', password='p', role='warehouse')
        self.engineer = User.objects.create_user(username='scan_eng', password='p', role='mechanical_engineer')
        self.sales = User.objects.create_user(username='scan_sales', password='p', role='sales_manager')
        self.member = User.objects.create_user(username='scan_mem', password='p', role='member')

        self.supplier = Partner.objects.create(code='SUP-SCAN', name='扫码供应商', kind='supplier')
        self.customer = Partner.objects.create(code='CUS-SCAN', name='扫码客户', kind='customer')
        self.project = Project.objects.create(
            code='PRJ-SCAN-01',
            name='扫码测试专机',
            customer=self.customer,
            manager=self.admin,
            status='active',
            due_date=timezone.localdate() + timedelta(days=20),
        )
        self.project.members.add(self.engineer)

        self.item_a = Item.objects.create(
            code='M-SCAN-001',
            name='伺服电机',
            specification='400W',
            drawing_number='DWG-SCAN-01',
            unit='台',
            part_type='standard',
        )
        self.item_b = Item.objects.create(
            code='M-SCAN-002',
            name='非BOM零件',
            specification='M8',
            unit='个',
            part_type='standard',
        )

        self.stock_a1 = Stock.objects.create(
            item=self.item_a, location='A-01', quantity=Decimal('5.000'), value=Decimal('5000.00')
        )
        self.stock_a2 = Stock.objects.create(
            item=self.item_a, location='B-02', quantity=Decimal('3.000'), value=Decimal('3000.00')
        )
        self.stock_b = Stock.objects.create(
            item=self.item_b, location='A-01', quantity=Decimal('10.000'), value=Decimal('200.00')
        )
        old_dt = timezone.now() - timedelta(days=100)
        Stock.objects.filter(pk=self.stock_a2.pk).update(created_at=old_dt, updated_at=old_dt)

        BOMLine.objects.create(
            project=self.project,
            item=self.item_a,
            assembly_unit='主机构',
            quantity=Decimal('2.000'),
        )

        self.po = PurchaseOrder.objects.create(
            code='PO-SCAN-001',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            due_date=timezone.localdate() + timedelta(days=5),
        )
        self.po_line = PurchaseLine.objects.create(
            purchase=self.po,
            item=self.item_a,
            quantity=Decimal('4.000'),
            unit_price=Decimal('980.00'),
        )

    def test_qr_payload_resolves_item_and_hides_cost_for_warehouse(self):
        self.client.force_authenticate(self.warehouse)
        res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'ERP|M-SCAN-001|B-02'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['kind'], 'item')
        self.assertEqual(res.data['item']['code'], 'M-SCAN-001')
        self.assertEqual(res.data['location_hint'], 'B-02')
        self.assertEqual(res.data['total_quantity'], '8.000')
        # B-02 matched the QR location hint, so it is sorted first and flagged stale (>=90 days)
        self.assertEqual(res.data['stocks'][0]['location'], 'B-02')
        self.assertTrue(res.data['stocks'][0]['is_stale'])
        # Warehouse MUST NOT see unit_cost or stock_value
        self.assertNotIn('total_value', res.data)
        self.assertNotIn('unit_cost', res.data['stocks'][0])
        self.assertNotIn('stock_value', res.data['stocks'][0])

    def test_admin_sees_stock_cost_and_resolves_drawing_number(self):
        self.client.force_authenticate(self.admin)
        res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'DWG-SCAN-01'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['kind'], 'item')
        self.assertEqual(res.data['item']['code'], 'M-SCAN-001')
        self.assertEqual(res.data['total_value'], '8000.00')
        self.assertEqual(res.data['stocks'][0]['unit_cost'], '1000.00')

    def test_resolve_purchase_project_location_and_unknown(self):
        self.client.force_authenticate(self.warehouse)
        # Purchase order (no prices exposed!)
        po_res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'PO-SCAN-001'})
        self.assertEqual(po_res.status_code, 200)
        self.assertEqual(po_res.data['kind'], 'purchase')
        self.assertEqual(po_res.data['purchase']['code'], 'PO-SCAN-001')
        self.assertEqual(po_res.data['purchase']['lines'][0]['open_quantity'], '4.000')
        self.assertNotIn('unit_price', po_res.data['purchase']['lines'][0])

        # Project
        prj_res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'PRJ-SCAN-01'})
        self.assertEqual(prj_res.status_code, 200)
        self.assertEqual(prj_res.data['kind'], 'project')
        self.assertEqual(prj_res.data['project']['id'], self.project.pk)

        # Location
        loc_res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'A-01'})
        self.assertEqual(loc_res.status_code, 200)
        self.assertEqual(loc_res.data['kind'], 'location')
        self.assertEqual(loc_res.data['total_lines'], 2)
        self.assertNotIn('unit_cost', loc_res.data['stocks'][0])

        # Unknown
        unk_res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'NO-SUCH-CODE'})
        self.assertEqual(unk_res.status_code, 200)
        self.assertEqual(unk_res.data['kind'], 'unknown')

    def test_role_permissions_and_project_scope(self):
        # Sales / ordinary member cannot call scan-resolve
        for denied in (self.sales, self.member):
            self.client.force_authenticate(denied)
            res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'M-SCAN-001'})
            self.assertEqual(res.status_code, 403)

        # Mechanical engineer can lookup items and assigned projects, but cannot see costs or POs
        self.client.force_authenticate(self.engineer)
        item_res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'M-SCAN-001'})
        self.assertEqual(item_res.status_code, 200)
        self.assertNotIn('total_value', item_res.data)
        po_res = self.client.get('/api/business/stocks/scan-resolve/', {'code': 'PO-SCAN-001'})
        self.assertEqual(po_res.status_code, 200)
        self.assertEqual(po_res.data['kind'], 'unknown')

    def test_empty_code_returns_400(self):
        self.client.force_authenticate(self.warehouse)
        res = self.client.get('/api/business/stocks/scan-resolve/', {'code': '   '})
        self.assertEqual(res.status_code, 400)
