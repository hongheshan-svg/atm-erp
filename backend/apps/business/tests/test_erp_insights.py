from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.business.models import BOMLine, Entry, Stock, Task
from apps.core.models import Company

from .test_commercial_chain import TODAY, BusinessFixtures


class InsightFixtures(BusinessFixtures):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.post(
            'manager',
            f'projects/{self.project.pk}/revise-bom/',
            {
                'expected_revision': self.bom_version(self.project.pk),
                'lines': [{'item': self.item.pk, 'quantity': '5'}],
            },
        )

    def received_purchase(self, qty='5', price='100'):
        purchase = self.purchase(self.project, qty=qty, price=price)
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': qty}], 'reason': '到货'},
        )
        return purchase

    def issue(self, quantity):
        stock = Stock.objects.get(item=self.item)
        return self.post(
            'warehouse',
            'stocks/issue/',
            {'project': self.project.pk, 'stock': stock.pk, 'quantity': quantity, 'reason': '生产领料'},
        )


class StockSummaryTests(InsightFixtures, TestCase):
    """收发存汇总：期初 + 收入 − 发出 = 期末，收入、发出按来源去向分类，仓管看不到金额。"""

    def test_summary_balances_and_hides_value_from_warehouse(self):
        self.received_purchase()
        self.issue('2')
        today = timezone.localdate().isoformat()
        data = self.get('finance', 'stock-summary/', {'start': today, 'end': today})
        row = next(item for item in data['rows'] if item['item'] == self.item.pk)
        self.assertEqual(
            (row['opening_quantity'], row['in_quantity'], row['out_quantity'], row['closing_quantity']),
            ('0', '5.000', '2.000', '3.000'),
        )
        self.assertEqual((row['in_value'], row['out_value'], row['closing_value']), ('500.00', '200.00', '300.00'))
        self.assertEqual(row['in_detail'], {'采购收货': '5.000'})
        self.assertEqual(row['out_detail'], {'项目领料': '2.000'})
        self.assertTrue(data['balanced'])
        self.assertEqual(data['checks']['mismatched'], 0)
        later = (timezone.localdate() + timedelta(days=1)).isoformat()
        next_day = self.get('finance', 'stock-summary/', {'start': later, 'end': later})
        row = next(item for item in next_day['rows'] if item['item'] == self.item.pk)
        self.assertEqual(
            (row['opening_quantity'], row['in_quantity'], row['closing_quantity']), ('3.000', '0', '3.000')
        )
        hidden = self.get('warehouse', 'stock-summary/', {'start': today, 'end': today})
        self.assertFalse(hidden['value_visible'])
        self.assertIsNone(hidden['rows'][0]['closing_value'])
        self.get('member', 'stock-summary/', status=403)
        self.get('finance', 'stock-summary/', {'start': TODAY, 'end': '2000-01-01'}, status=400)
        response = self.clients['finance'].get(
            '/api/business/stock-summary/',
            {'start': TODAY, 'end': timezone.localdate().isoformat(), 'file_format': 'csv'},
        )
        self.assertEqual(response.status_code, 200)


class DocumentFlowTests(InsightFixtures, TestCase):
    """关联单据：采购单上查项目、BOM，下查收货、应付、付款；财务分组只给能看金额的岗位。"""

    def test_purchase_and_sale_flow(self):
        purchase = self.received_purchase()
        flow = self.get('purchaser', f'purchases/{purchase.pk}/flow/')
        up = {group['key'] for group in flow['upstream']}
        down = {group['key'] for group in flow['downstream']}
        self.assertEqual(up, {'project'})
        self.assertTrue({'receipts', 'entries'} <= down)
        receipts = next(group for group in flow['downstream'] if group['key'] == 'receipts')
        self.assertEqual(receipts['nodes'][0]['status'], '采购收货')
        self.assertEqual(receipts['nodes'][0]['amount'], '500.00')
        warehouse = self.get('warehouse', f'purchases/{purchase.pk}/flow/')
        self.assertNotIn('entries', {group['key'] for group in warehouse['downstream']})
        self.assertIsNone(next(g for g in warehouse['downstream'] if g['key'] == 'receipts')['nodes'][0]['amount'])
        sale = self.project.sale
        flow = self.get('general_manager', f'sales/{sale.pk}/flow/')
        keys = [group['key'] for group in flow['downstream']]
        self.assertIn('project', keys)
        self.assertIn('entries', keys)
        self.assertIn('purchases', keys)
        purchases = next(group for group in flow['downstream'] if group['key'] == 'purchases')
        self.assertEqual(purchases['nodes'][0]['code'], purchase.code)


class OrderPlanTests(InsightFixtures, TestCase):
    """按需求日期倒推最晚下单日：需求日期 − 物料采购周期，缺料时给出紧急程度。"""

    def test_order_by_and_urgency_follow_lead_days(self):
        today = timezone.localdate()
        BOMLine.objects.filter(project=self.project).update(required_date=today + timedelta(days=20))
        self.item.lead_days = 30
        self.item.save(update_fields=['lead_days'])
        row = self.get('purchaser', f'projects/{self.project.pk}/demand/')['lines'][0]
        self.assertEqual(row['lead_days'], 30)
        self.assertEqual(row['order_by'], (today - timedelta(days=10)).isoformat())
        self.assertEqual(row['order_urgency'], 'overdue')
        self.item.lead_days = 15
        self.item.save(update_fields=['lead_days'])
        self.assertEqual(
            self.get('purchaser', f'projects/{self.project.pk}/demand/')['lines'][0]['order_urgency'], 'soon'
        )
        self.item.lead_days = 0
        self.item.save(update_fields=['lead_days'])
        self.assertEqual(
            self.get('purchaser', f'projects/{self.project.pk}/demand/')['lines'][0]['order_urgency'], 'ok'
        )
        self.received_purchase()
        self.assertEqual(self.get('purchaser', f'projects/{self.project.pk}/demand/')['lines'][0]['order_urgency'], '')

    def test_item_lead_days_is_editable(self):
        response = self.clients['purchaser'].patch(
            f'/api/business/items/{self.item.pk}/', {'lead_days': 21}, format='json', HTTP_IDEMPOTENCY_KEY='lead-1'
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.item.refresh_from_db()
        self.assertEqual(self.item.lead_days, 21)
        response = self.clients['purchaser'].patch(
            f'/api/business/items/{self.item.pk}/', {'lead_days': 400}, format='json', HTTP_IDEMPOTENCY_KEY='lead-2'
        )
        self.assertEqual(response.status_code, 400)


class PerformanceTests(InsightFixtures, TestCase):
    """进度与成本表现：按阶段权重的完成百分比、挣值、CPI 和按效率推算的完工成本。"""

    def test_completion_cpi_and_warnings(self):
        project = self.project
        project.budget_materials = Decimal('1000')
        project.budget_labor = project.budget_expenses = Decimal('0')
        project.save(update_fields=['budget_materials', 'budget_labor', 'budget_expenses'])
        member = self.users['member']
        Task.objects.create(project=project, title='设计', kind='design', assignee=member, status='done')
        Task.objects.create(project=project, title='采购', kind='purchase', assignee=member)
        self.received_purchase()
        self.issue('5')
        result = self.get('manager', f'projects/{project.pk}/cost-analysis/')['performance']
        # 设计 15 权重已完成、采购 30 权重未完成：完成 15/45 = 33.3%。
        self.assertEqual(result['completion'], '33.3')
        self.assertEqual(result['actual_cost'], '500.00')
        self.assertEqual(result['earned_value'], '333.33')
        self.assertEqual(result['cpi'], '0.67')
        self.assertEqual(result['eac_by_efficiency'], '1500.00')
        self.assertEqual(result['margin_basis'], 'efficiency')
        self.assertTrue(any('成本绩效' in text for text in result['warnings']))
        self.assertTrue(any('超预算' in text for text in result['warnings']))


class VoucherTests(InsightFixtures, TestCase):
    """凭证草稿：收货、领料、付款各生成借贷平衡的凭证，科目可按公司科目表修改。"""

    def test_vouchers_balance_and_follow_accounts(self):
        purchase = self.received_purchase()
        self.issue('2')
        payable = Entry.objects.get(purchase=purchase)
        self.post(
            'finance',
            f'entries/{payable.pk}/pay/',
            {'amount': '500', 'date': TODAY, 'reason': '付货款', **self.reconciliation_data(payable)},
        )
        data = self.get('finance', 'vouchers/', {'start': TODAY, 'end': timezone.localdate().isoformat()})
        self.assertEqual(data['unbalanced'], 0)
        by_summary = {row['source'].split(' ')[0]: row for row in data['vouchers']}
        receipt = by_summary['采购']
        self.assertEqual(
            [(line['account_code'], line['debit'], line['credit']) for line in receipt['lines']],
            [('1403', '500.00', ''), ('2202', '', '500.00')],
        )
        self.assertEqual(receipt['lines'][1]['supplier'], self.supplier.name)
        issue = next(row for row in data['vouchers'] if '领料' in row['summary'])
        self.assertEqual(
            [(line['account_code'], line['debit'], line['credit']) for line in issue['lines']],
            [('4001', '200.00', ''), ('1403', '', '200.00')],
        )
        payment = by_summary['收付款']
        self.assertEqual([line['account_code'] for line in payment['lines']], ['2202', '1002'])

        accounts = self.get('finance', 'vouchers/accounts/')
        rows = [
            {**row, 'code': '140301', 'name': '原材料-外购件'} if row['key'] == 'inventory' else row for row in accounts
        ]
        denied = self.clients['manager'].post('/api/business/vouchers/accounts/', {'accounts': rows}, format='json')
        self.assertEqual(denied.status_code, 403)
        self.assertFalse(Company.objects.filter(pk=1).exclude(voucher_accounts={}).exists())
        response = self.clients['finance'].post('/api/business/vouchers/accounts/', {'accounts': rows}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        data = self.get('finance', 'vouchers/', {'start': TODAY, 'end': timezone.localdate().isoformat()})
        self.assertIn('140301', [line['account_code'] for row in data['vouchers'] for line in row['lines']])
        response = self.clients['finance'].get(
            '/api/business/vouchers/', {'start': TODAY, 'end': timezone.localdate().isoformat(), 'file_format': 'csv'}
        )
        self.assertEqual(response.status_code, 200)
        self.get('warehouse', 'vouchers/', status=403)
