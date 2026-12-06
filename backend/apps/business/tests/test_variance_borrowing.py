from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase

from apps.business.models import (
    BOMLine,
    Item,
    PriceAgreement,
    PurchaseLine,
    PurchaseOrder,
    Stock,
    StockMove,
)

from .test_commercial_chain import TODAY, BusinessFixtures


class VarianceAndBorrowingTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project1 = self.active_project()
        self.project2 = self.active_project()

    def test_project_variance_attribution_ecn_price_and_permissions(self):
        # 仓管与采购员不可查看项目超支归因（含项目成本与预算）
        for role in ('warehouse', 'purchaser', 'member'):
            with self.subTest(role=role):
                self.assertEqual(
                    self.clients[role].get(f'/api/business/projects/{self.project1.pk}/variance-analysis/').status_code,
                    403,
                )

        # 协议价基线 100 元，实际按 130 元采购 5 件 -> 涨价溢价 +150 元
        PriceAgreement.objects.create(
            supplier=self.supplier,
            item=self.item,
            unit_price=Decimal('100.00'),
            valid_from=date(2020, 1, 1),
        )
        po = PurchaseOrder.objects.create(
            code='PO-VAR-1',
            project=self.project1,
            supplier=self.supplier,
            status='approved',
            due_date=date.fromisoformat(TODAY),
        )
        PurchaseLine.objects.create(
            purchase=po,
            item=self.item,
            quantity=Decimal('5.000'),
            unit_price=Decimal('130.00'),
        )
        # 返修采购单 400 元 + 报废出库 250 元 -> ECN 损失 650 元
        rework_po = PurchaseOrder.objects.create(
            code='PO-VAR-RW',
            project=self.project1,
            supplier=self.supplier,
            status='approved',
            due_date=date.fromisoformat(TODAY),
        )
        PurchaseLine.objects.create(
            purchase=rework_po,
            item=self.item,
            quantity=Decimal('2.000'),
            unit_price=Decimal('200.00'),
            revision_role='rework_stock',
        )
        stock = Stock.objects.create(item=self.item, location='主仓', quantity=Decimal('5'), value=Decimal('500.00'))
        StockMove.objects.create(
            stock=stock,
            project=self.project1,
            kind='scrap',
            quantity=Decimal('-2.500'),
            value=Decimal('-250.00'),
            reason='设计升版报废',
        )

        resp = self.clients['finance'].get(f'/api/business/projects/{self.project1.pk}/variance-analysis/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['ecn_loss']['scrap_cost'], '250.00')
        self.assertEqual(resp.data['ecn_loss']['rework_purchase'], '400.00')
        self.assertEqual(resp.data['ecn_loss']['total'], '650.00')
        self.assertEqual(resp.data['price_variance']['overrun_total'], '350.00')  # 5*(130-100) + 2*(200-100) = 350

    def test_bom_borrowing_and_substitutes_hide_costs(self):
        today = date.fromisoformat(TODAY)
        shared = Item.objects.create(
            code='BRW-1', name='伺服驱动器', specification='400W-220V', drawing_number='DWG-100', unit='台'
        )
        alt_rev = Item.objects.create(
            code='BRW-1B',
            name='伺服驱动器B版',
            specification='400W-220V',
            drawing_number='DWG-100',
            drawing_revision='B',
            unit='台',
        )

        # 项目1 需求早（+2天），项目2 需求晚（+20天）且已有 4 台到货未领
        BOMLine.objects.create(
            project=self.project1, item=shared, quantity=Decimal('2'), required_date=today + timedelta(days=2)
        )
        BOMLine.objects.create(
            project=self.project2, item=shared, quantity=Decimal('4'), required_date=today + timedelta(days=20)
        )
        st = Stock.objects.create(item=shared, location='主仓', quantity=Decimal('4'), value=Decimal('4000.00'))
        StockMove.objects.create(
            stock=st,
            project=self.project2,
            kind='receipt',
            quantity=Decimal('4.000'),
            value=Decimal('4000.00'),
            reason='项目2收货',
        )
        Stock.objects.create(item=alt_rev, location='B-02', quantity=Decimal('3'), value=Decimal('3000.00'))

        resp = self.clients['warehouse'].get(
            f'/api/business/projects/{self.project1.pk}/bom-borrowing/?item={shared.pk}'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['borrowable_projects']), 1)
        donor = resp.data['borrowable_projects'][0]
        self.assertEqual(donor['project'], self.project2.pk)
        self.assertEqual(donor['claimed_quantity'], '4.000')
        self.assertTrue(donor['later_than_mine'])
        self.assertEqual(donor['days_slack'], 18)

        self.assertEqual(len(resp.data['substitute_stocks']), 1)
        sub = resp.data['substitute_stocks'][0]
        self.assertEqual(sub['item'], alt_rev.pk)
        self.assertEqual(sub['match_reason'], '同图号其他版本')
        self.assertNotIn('value', sub)
        self.assertNotIn('unit_cost', sub)
