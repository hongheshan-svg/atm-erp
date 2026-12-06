"""Phase 2B (P1B) 回归测试：物料图纸与采购图纸包、BOM 克隆、通用委外收发、公司 Logo 与四类打印、设备质保台账与结项后过保收费售后。"""

import io
import zipfile
from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    BOMLine,
    Delivery,
    Entry,
    Item,
    Partner,
    Project,
    PurchaseLine,
    PurchaseOrder,
    SalesOrder,
    Stock,
    Task,
)
from apps.business.tests.support import force_status
from apps.core.models import CodeRule, Company

PNG_1X1 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01'
    b'\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


class P1BEngineeringPrintsLedgerTests(TestCase):
    def setUp(self):
        CodeRule.objects.get_or_create(key='issue_slip', defaults={'prefix': 'LL'})
        Company.objects.update_or_create(
            pk=1,
            defaults={
                'name': '精益自动化有限公司',
                'address': '苏州市工业园区',
                'phone': '0512-88886666',
                'tax_id': '91320594MA1X000001',
                'bank_name': '招商银行苏州分行',
                'bank_account': '512900001111',
            },
        )
        self.admin = User.objects.create_user(username='p1b_admin', role='admin')
        self.manager = User.objects.create_user(username='p1b_mgr', role='manager')
        self.engineer = User.objects.create_user(username='p1b_eng', role='mechanical_engineer')
        self.outsider_eng = User.objects.create_user(username='p1b_eng2', role='mechanical_engineer')
        self.purchaser = User.objects.create_user(username='p1b_buy', role='purchaser')
        self.warehouse = User.objects.create_user(username='p1b_wh', role='warehouse')
        self.finance = User.objects.create_user(username='p1b_fin', role='finance')
        self.sales = User.objects.create_user(username='p1b_sales', role='sales_manager')
        self.prod = User.objects.create_user(username='p1b_prod', role='production_manager')

        self.customer = Partner.objects.create(code='CUST-P1B', name='星辰新能源', kind='customer')
        self.supplier = Partner.objects.create(code='SUP-P1B', name='精工外协厂', kind='supplier')
        self.item_a = Item.objects.create(
            code='M-P1B-A',
            name='精密底座',
            drawing_number='DWG-1001',
            drawing_revision='A1',
            unit='件',
        )
        self.item_b = Item.objects.create(code='M-P1B-B', name='导轨滑块', unit='套')
        self.item_inactive = Item.objects.create(code='M-P1B-OLD', name='停用旧件', is_active=False)

        self.project = Project.objects.create(
            code='PRJ-P1B-1',
            name='装配线一期',
            customer=self.customer,
            manager=self.manager,
            status='active',
            equipment_quantity=1,
            warranty_months=12,
        )
        self.project.members.add(self.engineer, self.prod)
        self.target_project = Project.objects.create(
            code='PRJ-P1B-2',
            name='装配线二期',
            customer=self.customer,
            manager=self.manager,
            status='active',
            equipment_quantity=2,
            warranty_months=12,
        )
        self.target_project.members.add(self.engineer)
        self.secret_project = Project.objects.create(
            code='PRJ-P1B-SEC',
            name='保密项目',
            customer=self.customer,
            manager=self.admin,
            status='active',
        )

    def test_item_drawings_and_po_zip_bundle(self):
        eng_cli = client_for(self.engineer)
        wh_cli = client_for(self.warehouse)
        buy_cli = client_for(self.purchaser)
        sales_cli = client_for(self.sales)

        pdf_bytes = b'%PDF-1.4\n%test-drawing\n'
        upload = SimpleUploadedFile('baseplate.pdf', pdf_bytes, content_type='application/pdf')
        # 销售无权上传物料图纸
        res = sales_cli.post(
            '/api/business/documents/',
            {'item': self.item_a.pk, 'category': 'drawing', 'file': upload},
            HTTP_IDEMPOTENCY_KEY='p1b-doc-sales',
        )
        self.assertEqual(res.status_code, 403)

        # 工程师上传物料图纸成功
        upload = SimpleUploadedFile('baseplate.pdf', pdf_bytes, content_type='application/pdf')
        res = eng_cli.post(
            '/api/business/documents/',
            {'item': self.item_a.pk, 'category': 'drawing', 'file': upload},
            HTTP_IDEMPOTENCY_KEY='p1b-doc-eng',
        )
        self.assertEqual(res.status_code, 201, res.data)
        doc_id = res.data['id']

        # 仓管可见/可下载物料图纸，但不可上传或删除
        res = wh_cli.get('/api/business/documents/', {'item': self.item_a.pk})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['count'], 1)
        self.assertFalse(res.data['results'][0]['can_remove'])
        self.assertEqual(sales_cli.get('/api/business/documents/', {'item': self.item_a.pk}).data['count'], 0)

        # 建采购单含 item_a（有图）与 item_b（无图）
        po = PurchaseOrder.objects.create(
            code='PO-P1B-1',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            due_date=timezone.localdate(),
            created_by=self.purchaser,
        )
        PurchaseLine.objects.create(purchase=po, item=self.item_a, quantity=Decimal('2'), unit_price=Decimal('100'))
        PurchaseLine.objects.create(purchase=po, item=self.item_b, quantity=Decimal('4'), unit_price=Decimal('50'))

        # 采购员一键打包下载图纸 ZIP
        bundle = buy_cli.get(f'/api/business/purchases/{po.pk}/drawing-bundle/')
        self.assertEqual(bundle.status_code, 200)
        self.assertEqual(bundle['Content-Type'], 'application/zip')
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as zf:
            names = zf.namelist()
            self.assertIn('M-P1B-A_DWG-1001_A1_baseplate.pdf', names)
            self.assertIn('缺少图纸的物料.txt', names)
            self.assertEqual(zf.read('M-P1B-A_DWG-1001_A1_baseplate.pdf'), pdf_bytes)
            self.assertIn('M-P1B-B', zf.read('缺少图纸的物料.txt').decode('utf-8'))

        # 项目成员工程师可下载，非成员工程师被拒
        self.assertEqual(eng_cli.get(f'/api/business/purchases/{po.pk}/drawing-bundle/').status_code, 200)
        self.assertEqual(
            client_for(self.outsider_eng).get(f'/api/business/purchases/{po.pk}/drawing-bundle/').status_code, 404
        )

        # 工程师可删自己上传的物料图纸
        rm = eng_cli.post(
            f'/api/business/documents/{doc_id}/remove/',
            {'reason': '图号更新重传'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-doc-rm',
        )
        self.assertEqual(rm.status_code, 200)

    def test_clone_bom_from_historical_project(self):
        BOMLine.objects.create(project=self.project, item=self.item_a, quantity=Decimal('3'), assembly_unit='上料单元')
        BOMLine.objects.create(
            project=self.project, item=self.item_inactive, quantity=Decimal('1'), assembly_unit='旧单元'
        )
        BOMLine.objects.create(project=self.secret_project, item=self.item_b, quantity=Decimal('5'))

        eng_cli = client_for(self.engineer)
        # 不能克隆无权访问的项目
        blocked = eng_cli.post(
            f'/api/business/projects/{self.target_project.pk}/clone-bom/',
            {'source_project': self.secret_project.pk, 'multiplier': '1'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-clone-sec',
        )
        self.assertEqual(blocked.status_code, 403)

        # 正常 2 倍克隆并加单元前缀，自动跳过停用物料
        res = eng_cli.post(
            f'/api/business/projects/{self.target_project.pk}/clone-bom/',
            {'source_project': self.project.pk, 'multiplier': '2', 'unit_prefix': '二期-', 'skip_inactive': True},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-clone-ok',
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['created'], 1)
        self.assertEqual(res.data['skipped'], 1)
        line = BOMLine.objects.get(project=self.target_project, item=self.item_a)
        self.assertEqual(line.quantity, Decimal('6.000'))
        self.assertEqual(line.assembly_unit, '二期-上料单元')

        # 再次克隆同源项目自动合并累加
        res2 = eng_cli.post(
            f'/api/business/projects/{self.target_project.pk}/clone-bom/',
            {'source_project': self.project.pk, 'multiplier': '1', 'unit_prefix': '二期-'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-clone-merge',
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.data['merged'], 1)
        line.refresh_from_db()
        self.assertEqual(line.quantity, Decimal('9.000'))

    def test_outsourcing_issue_return_and_custody_balance(self):
        stock = Stock.objects.create(
            item=self.item_a, location='主仓', quantity=Decimal('10.000'), value=Decimal('1000.00')
        )
        wh_cli = client_for(self.warehouse)
        fin_cli = client_for(self.finance)

        # 委外发料 4 件（原均价 100 元 -> 扣 400 元）
        res = wh_cli.post(
            '/api/business/stocks/outsource-issue/',
            {'partner': self.supplier.pk, 'stock': stock.pk, 'quantity': '4', 'reason': '发外阳极氧化'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-os-issue',
        )
        self.assertEqual(res.status_code, 201, res.data)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, Decimal('6.000'))
        self.assertEqual(stock.value, Decimal('600.00'))

        # 查外协代管余额：财务可见金额，仓管与工程师屏蔽金额
        bal_fin = fin_cli.get('/api/business/stocks/outsource-balance/').data
        self.assertEqual(bal_fin['count'], 1)
        self.assertEqual(Decimal(bal_fin['results'][0]['held']), Decimal('4.000'))
        self.assertEqual(Decimal(bal_fin['results'][0]['value']), Decimal('400.00'))
        bal_wh = wh_cli.get('/api/business/stocks/outsource-balance/').data
        self.assertNotIn('value', bal_wh['results'][0])
        self.assertEqual(client_for(self.engineer).get('/api/business/stocks/outsource-balance/').status_code, 200)

        # 超额回料被拒
        over = wh_cli.post(
            '/api/business/stocks/outsource-return/',
            {'partner': self.supplier.pk, 'item': self.item_a.pk, 'quantity': '5', 'location': '主仓'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-os-over',
        )
        self.assertEqual(over.status_code, 409)

        # 分两次全部回料，原成本精确还原
        r1 = wh_cli.post(
            '/api/business/stocks/outsource-return/',
            {'partner': self.supplier.pk, 'item': self.item_a.pk, 'quantity': '1.5', 'location': '主仓'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-os-ret1',
        )
        self.assertEqual(r1.status_code, 201, r1.data)
        r2 = wh_cli.post(
            '/api/business/stocks/outsource-return/',
            {'partner': self.supplier.pk, 'item': self.item_a.pk, 'quantity': '2.5', 'location': '主仓'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-os-ret2',
        )
        self.assertEqual(r2.status_code, 201, r2.data)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, Decimal('10.000'))
        self.assertEqual(stock.value, Decimal('1000.00'))
        self.assertEqual(fin_cli.get('/api/business/stocks/outsource-balance/').data['count'], 0)

    def test_company_logo_and_print_endpoints(self):
        admin_cli = client_for(self.admin)
        mgr_cli = client_for(self.manager)
        wh_cli = client_for(self.warehouse)

        # 拒绝 SVG / 假图片
        bad = admin_cli.post(
            '/api/core/company/logo/',
            {'file': SimpleUploadedFile('evil.svg', b'<svg></svg>', content_type='image/svg+xml')},
            HTTP_IDEMPOTENCY_KEY='p1b-logo-svg',
        )
        self.assertEqual(bad.status_code, 400)
        fake = admin_cli.post(
            '/api/core/company/logo/',
            {'file': SimpleUploadedFile('fake.png', b'not-a-png', content_type='image/png')},
            HTTP_IDEMPOTENCY_KEY='p1b-logo-fake',
        )
        self.assertEqual(fake.status_code, 400)

        # 非管理员无权上传
        self.assertEqual(
            mgr_cli.post(
                '/api/core/company/logo/',
                {'file': SimpleUploadedFile('logo.png', PNG_1X1, content_type='image/png')},
                HTTP_IDEMPOTENCY_KEY='p1b-logo-mgr',
            ).status_code,
            403,
        )

        # 管理员上传 PNG 成功，任意角色鉴权读取
        ok = admin_cli.post(
            '/api/core/company/logo/',
            {'file': SimpleUploadedFile('logo.png', PNG_1X1, content_type='image/png')},
            HTTP_IDEMPOTENCY_KEY='p1b-logo-ok',
        )
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.data['has_logo'])
        img = wh_cli.get('/api/core/company/logo/')
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img['Content-Type'], 'image/png')
        self.assertEqual(img.content, PNG_1X1)

        # 报价单打印数据
        sale = SalesOrder.objects.create(
            code='SO-P1B-1',
            name='高速贴标机',
            customer=self.customer,
            manager=self.sales,
            status='quoted',
            quote_amount=Decimal('280000.00'),
        )
        q_res = client_for(self.sales).get(f'/api/business/sales/{sale.pk}/quote-print/')
        self.assertEqual(q_res.status_code, 200)
        self.assertTrue(q_res.data['company']['has_logo'])
        self.assertEqual(q_res.data['sale']['quote_amount'], '280000.00')

        # 采购入库单打印：仓管不返回金额，财务返回金额
        po = PurchaseOrder.objects.create(
            code='PO-P1B-R',
            project=self.project,
            supplier=self.supplier,
            status='partial',
            due_date=timezone.localdate(),
            created_by=self.purchaser,
        )
        PurchaseLine.objects.create(
            purchase=po,
            item=self.item_a,
            quantity=Decimal('5'),
            received_quantity=Decimal('2'),
            unit_price=Decimal('80'),
        )
        rp_wh = wh_cli.get(f'/api/business/purchases/{po.pk}/receipt-print/').data
        self.assertFalse(rp_wh['money_visible'])
        self.assertNotIn('unit_price', rp_wh['lines'][0])
        rp_fin = client_for(self.finance).get(f'/api/business/purchases/{po.pk}/receipt-print/').data
        self.assertTrue(rp_fin['money_visible'])
        self.assertEqual(rp_fin['lines'][0]['unit_price'], '80.00')

        # 清除 Logo
        rm = admin_cli.delete('/api/core/company/logo/', HTTP_IDEMPOTENCY_KEY='p1b-logo-del')
        self.assertEqual(rm.status_code, 200)
        self.assertFalse(rm.data['has_logo'])
        self.assertEqual(wh_cli.get('/api/core/company/logo/').status_code, 404)

    def test_delivery_ledger_punch_items_and_post_closure_paid_service(self):
        today = timezone.localdate()
        # 准备一个已验收、20 天后过保的交付批次，以及一个已过保且已结项的项目
        force_status(self.project, 'warranty')
        d1 = Delivery.objects.create(
            code='DLV-P1B-1',
            project=self.project,
            quantity=1,
            shipped_date=today - timedelta(days=350),
            accepted_date=today - timedelta(days=345),
            warranty_until=today + timedelta(days=20),
            serial_numbers='SN-2026-001',
            logistics_info='顺丰快运 SF12345',
            material_requirements=[{'item': self.item_a.pk, 'quantity': '2'}],
        )

        prod_cli = client_for(self.prod)
        mgr_cli = client_for(self.manager)
        wh_cli = client_for(self.warehouse)
        fin_cli = client_for(self.finance)

        # 维护交付序列号与物流
        meta = prod_cli.post(
            f'/api/business/deliveries/{d1.pk}/metadata/',
            {'serial_numbers': 'SN-2026-001\nSN-2026-002', 'logistics_info': '德邦专车 京A88888'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-dlv-meta',
        )
        self.assertEqual(meta.status_code, 200, meta.data)

        # FAT/SAT 整改清单新增与关闭
        p_add = prod_cli.post(
            f'/api/business/deliveries/{d1.pk}/punch-items/',
            {'stage': 'sat', 'title': '安全光栅联锁复检', 'note': '现场待客户确认'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-punch-add',
        )
        self.assertEqual(p_add.status_code, 201, p_add.data)
        punch_id = p_add.data['id']

        sheet = mgr_cli.get(f'/api/business/deliveries/{d1.pk}/print-sheet/').data
        self.assertEqual(len(sheet['materials']), 1)
        self.assertEqual(len(sheet['punch_items']), 1)
        self.assertEqual(sheet['punch_items'][0]['status'], 'open')

        p_tog = prod_cli.post(
            f'/api/business/deliveries/{d1.pk}/punch-items/{punch_id}/toggle/',
            {'note': '已完成复检'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-punch-tog',
        )
        self.assertEqual(p_tog.status_code, 200)

        # 跨项目设备质保台账与工作台 60 天到期预警
        led = mgr_cli.get(
            '/api/business/deliveries/ledger/', {'warranty_status': 'expiring_30', 'search': 'SN-2026-002'}
        ).data
        self.assertEqual(led['count'], 1)
        self.assertEqual(led['results'][0]['code'], 'DLV-P1B-1')
        self.assertEqual(led['results'][0]['open_punch'], 0)
        wb = mgr_cli.get('/api/business/workbench/', {'bucket': 'expiring_warranties'}).data
        self.assertEqual(wb['expiring_warranties']['count'], 1)

        # 已结项项目：过保收费售后直达，但免费/质保内售后与非售后动作仍严格拦截
        closed_proj = Project.objects.create(
            code='PRJ-P1B-CLOSED',
            name='历史结项设备',
            customer=self.customer,
            manager=self.manager,
            status='closed',
            equipment_quantity=1,
            warranty_months=12,
        )
        closed_proj.members.add(self.prod)
        d_closed = Delivery.objects.create(
            code='DLV-P1B-OLD',
            project=closed_proj,
            quantity=1,
            shipped_date=today - timedelta(days=500),
            accepted_date=today - timedelta(days=490),
            warranty_until=today - timedelta(days=100),
        )
        contract_entry = Entry.objects.create(
            project=closed_proj, kind='receivable', title='原合同尾款', amount=Decimal('1000.00'), due_date=today
        )

        # 生产经理不能直接建已结项过保收费售后
        self.assertEqual(
            prod_cli.post(
                f'/api/business/projects/{closed_proj.pk}/service/',
                {
                    'delivery': d_closed.pk,
                    'date': today.isoformat(),
                    'title': '更换伺服驱动',
                    'assignee': self.prod.pk,
                    'fee': '5000',
                    'fee_due_date': today.isoformat(),
                },
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-svc-prod',
            ).status_code,
            403,
        )
        # 经理建免费售后被拒（409）
        self.assertEqual(
            mgr_cli.post(
                f'/api/business/projects/{closed_proj.pk}/service/',
                {
                    'delivery': d_closed.pk,
                    'date': today.isoformat(),
                    'title': '免费赠送巡检',
                    'assignee': self.prod.pk,
                    'fee': '0',
                    'free_reason': '赠送',
                },
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-svc-free',
            ).status_code,
            409,
        )
        # 经理建过保收费售后成功，自动生成售后任务与售后应收
        svc_res = mgr_cli.post(
            f'/api/business/projects/{closed_proj.pk}/service/',
            {
                'delivery': d_closed.pk,
                'date': today.isoformat(),
                'title': '过保伺服维修',
                'assignee': self.prod.pk,
                'fee': '5000.00',
                'fee_due_date': today.isoformat(),
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY='p1b-svc-paid',
        )
        self.assertEqual(svc_res.status_code, 200, svc_res.data)
        svc_task = Task.objects.get(pk=svc_res.data['id'])
        svc_entry = Entry.objects.get(task=svc_task)

        # 仓库：无任务普通领料被拒(409)，关联售后任务领料成功(200)
        stock = Stock.objects.create(item=self.item_b, location='主仓', quantity=Decimal('5'), value=Decimal('500'))
        self.assertEqual(
            wh_cli.post(
                '/api/business/stocks/issue/',
                {'project': closed_proj.pk, 'stock': stock.pk, 'quantity': '1'},
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-iss-notask',
            ).status_code,
            409,
        )
        self.assertEqual(
            wh_cli.post(
                '/api/business/stocks/issue/',
                {'project': closed_proj.pk, 'stock': stock.pk, 'task': svc_task.pk, 'quantity': '1'},
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-iss-svc',
            ).status_code,
            200,
        )

        # 经理记录售后工时并完成售后任务
        self.assertEqual(
            mgr_cli.post(
                f'/api/business/tasks/{svc_task.pk}/time/',
                {'user': self.prod.pk, 'date': today.isoformat(), 'hours': '3'},
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-time-svc',
            ).status_code,
            200,
        )
        self.assertEqual(
            mgr_cli.post(
                f'/api/business/tasks/{svc_task.pk}/complete/',
                {'completed_date': today.isoformat()},
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-done-svc',
            ).status_code,
            200,
        )

        # 财务：原合同应收在结项状态下仍不可收款(409)，售后应收可直接收款(200)
        self.assertEqual(
            fin_cli.post(
                f'/api/business/entries/{contract_entry.pk}/pay/',
                {'amount': '100', 'date': today.isoformat()},
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-pay-old',
            ).status_code,
            409,
        )
        self.assertEqual(
            fin_cli.post(
                f'/api/business/entries/{svc_entry.pk}/pay/',
                {'amount': '5000', 'date': today.isoformat(), 'method': 'bank'},
                format='json',
                HTTP_IDEMPOTENCY_KEY='p1b-pay-svc',
            ).status_code,
            200,
        )
