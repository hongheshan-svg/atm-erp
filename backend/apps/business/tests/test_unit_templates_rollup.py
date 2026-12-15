from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.business.models import (
    BOMLine,
    Item,
    PriceAgreement,
    PurchaseLine,
    PurchaseOrder,
    SalesOrder,
    Stock,
    UnitTemplate,
)

from .test_commercial_chain import TODAY, BusinessFixtures


class UnitTemplatesAndQuoteRollupTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project1 = self.active_project()
        self.project2 = self.active_project()

    def test_save_unit_template_from_project_and_import_to_another_project(self):
        item2 = Item.objects.create(code='UT-I2', name='光电开关', part_type='standard', unit='只')
        inactive = Item.objects.create(code='UT-OFF', name='停用件', part_type='standard', is_active=False)
        BOMLine.objects.create(project=self.project1, item=self.item, quantity=Decimal('2'), assembly_unit='上料单元')
        BOMLine.objects.create(project=self.project1, item=item2, quantity=Decimal('4'), assembly_unit='上料单元')
        BOMLine.objects.create(project=self.project1, item=inactive, quantity=Decimal('1'), assembly_unit='上料单元')

        # 仓管不能保存标准单元模板
        self.post(
            'warehouse',
            f'projects/{self.project1.pk}/save-unit-template/',
            {'assembly_unit': '上料单元', 'name': '无权保存'},
            status=403,
        )

        tpl = self.post(
            'manager',
            f'projects/{self.project1.pk}/save-unit-template/',
            {'assembly_unit': '上料单元', 'name': '标准振动盘上料', 'category': '上料单元'},
            status=201,
        )
        self.assertEqual(tpl['line_count'], 2)
        self.assertTrue(tpl['code'].startswith('UT-'))

        # 按 2 套导入到 project2
        imported = self.post(
            'manager',
            f'projects/{self.project2.pk}/import-unit-template/',
            {'template': tpl['id'], 'sets': '2', 'assembly_unit': '工位一上料'},
            status=200,
        )
        self.assertEqual(imported['created'], 2)
        self.assertEqual(imported['merged'], 0)
        p2_lines = {line.item_id: line.quantity for line in BOMLine.objects.filter(project=self.project2)}
        self.assertEqual(p2_lines[self.item.pk], Decimal('4.000'))
        self.assertEqual(p2_lines[item2.pk], Decimal('8.000'))

        # 同单元再次导入合并累加
        again = self.post(
            'manager',
            f'projects/{self.project2.pk}/import-unit-template/',
            {'template': tpl['id'], 'sets': '1', 'assembly_unit': '工位一上料'},
            status=200,
        )
        self.assertEqual(again['merged'], 2)
        self.assertEqual(
            BOMLine.objects.get(project=self.project2, item=self.item, assembly_unit='工位一上料').quantity,
            Decimal('6.000'),
        )

    def test_quote_cost_rollup_cascade_save_and_import_to_project(self):
        # 额外垫一个物料确保 i_agr.pk != self.supplier.pk，验证 (supplier_id, item_id) 协议价键解包正确
        Item.objects.create(code='QR-PAD', name='占位物料', part_type='standard', unit='个')
        i_agr = Item.objects.create(code='QR-AGR', name='协议价导轨', part_type='standard', unit='根')
        i_po = Item.objects.create(code='QR-PO', name='历史价电机', part_type='standard', unit='台')
        i_stk = Item.objects.create(code='QR-STK', name='库存均价气缸', part_type='standard', unit='支')
        i_new = Item.objects.create(code='QR-NEW', name='未定价非标件', part_type='custom', unit='件')

        PriceAgreement.objects.create(
            supplier=self.supplier,
            item=i_agr,
            unit_price=Decimal('100.00'),
            valid_from=date(2020, 1, 1),
        )
        po = PurchaseOrder.objects.create(
            code='PO-QR-1',
            project=self.project1,
            supplier=self.supplier,
            status='approved',
            due_date=date.fromisoformat(TODAY),
        )
        PurchaseLine.objects.create(purchase=po, item=i_po, quantity=Decimal('1'), unit_price=Decimal('250.00'))
        Stock.objects.create(item=i_stk, location='主仓', quantity=Decimal('10'), value=Decimal('500.00'))

        tpl = self.post(
            'manager',
            'unit-templates/',
            {
                'name': '标准检测模组',
                'lines': [
                    {'item': i_agr.pk, 'quantity': '2'},
                    {'item': i_po.pk, 'quantity': '1'},
                    {'item': i_stk.pk, 'quantity': '3'},
                    {'item': i_new.pk, 'quantity': '1'},
                ],
            },
            status=201,
        )
        self.assertEqual(UnitTemplate.objects.count(), 1)

        # 仓管不可使用报价成本卷算（含价格与库存均价）
        self.post('warehouse', 'sales/estimate-rollup/', {'unit_templates': [{'template': tpl['id']}]}, status=403)

        # 协议价 2*100=200 + 历史价 1*250=250 + 库存均价 3*50=150 + 未定价 0 = 600
        rollup = self.post(
            'general_manager',
            'sales/estimate-rollup/',
            {
                'unit_templates': [{'template': tpl['id'], 'sets': '1'}],
                'labor_cost': '200.00',
                'expense_cost': '200.00',
                'target_margin_pct': '20',
            },
            status=200,
        )
        self.assertEqual(rollup['materials_total'], '600.00')
        self.assertEqual(rollup['total_cost'], '1000.00')
        self.assertEqual(rollup['suggested_quote'], '1250.00')
        self.assertEqual(rollup['unpriced_count'], 1)
        src_map = {row['item_code']: row['price_source'] for row in rollup['lines']}
        self.assertEqual(
            src_map,
            {'QR-AGR': 'agreement', 'QR-PO': 'last_purchase', 'QR-STK': 'stock_avg', 'QR-NEW': 'unpriced'},
        )

        # 写入未签约销售单的报价测算与估算 BOM，签约后一键导入项目 BOM
        sale_res = self.post(
            'general_manager',
            'sales/',
            {'name': '估算转BOM销售单', 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
            status=201,
        )
        sale_id = sale_res['id']
        saved = self.post(
            'general_manager',
            f'sales/{sale_id}/save-estimate-bom/',
            {
                'estimate_labor': '200.00',
                'estimate_expenses': '200.00',
                'lines': rollup['lines'],
            },
            status=200,
        )
        self.assertEqual(saved['estimate_materials'], '600.00')
        sale = SalesOrder.objects.get(pk=sale_id)
        self.assertEqual(len(sale.estimate_bom), 4)

        # 关联到新项目后，demand 返回 has_quote_bom=True，且可一键导入正式 BOM
        proj3 = self.active_project()
        proj3.sale.estimate_bom = sale.estimate_bom
        proj3.sale.save(update_fields=['estimate_bom'])
        dem = self.clients['manager'].get(f'/api/business/projects/{proj3.pk}/demand/')
        self.assertTrue(dem.data['has_quote_bom'])
        imp = self.post('manager', f'projects/{proj3.pk}/import-quote-bom/', {}, status=200)
        self.assertEqual(imp['created'], 4)
        self.assertEqual(BOMLine.objects.filter(project=proj3).count(), 4)
