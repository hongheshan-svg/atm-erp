"""销售合同识别：只预填签约表单；比例由程序换算，和销售单对不上的写明。数据均为虚构。"""

from django.test import TestCase

from apps.business.models import SalesOrder
from apps.core.models import Company

from .test_layouts import RecognitionFixtures
from .test_paper_reading import photo


def payment(title, percent='', event='signed', **values):
    return {
        'title': title, 'percent': percent, 'amount': '', 'period': '0', 'due_date': '', 'terms': f'{title}{percent}%',
        'event': event, 'unit': 'day', **values,
    }  # fmt: skip


class ContractTests(RecognitionFixtures, TestCase):
    url = 'sales/read-contract/'

    def setUp(self):
        super().setUp()
        self.sale = self.new_sale('100000.01')

    def new_sale(self, amount):
        data = {
            'name': '测试线', 'customer': self.customer.pk, 'manager': self.users['sales_manager'].pk,
            'equipment_quantity': 1, 'warranty_months': 12, 'quote_amount': amount,
        }  # fmt: skip
        return self.post('general_manager', 'sales/', data, status=201)['id']

    def contract(self, *payments, role='sales_manager', status=200, **head):
        page = {
            'contract_number': 'HT-2026-09', 'buyer': self.customer.name, 'seller': '本公司', 'subject': '测试线',
            'sign_date': '2026-09-01', 'total': '100000.01', 'total_words': '', 'equipment_quantity': '1',
            'warranty_months': '12', **head,
        }  # fmt: skip
        self.answer = {**page, 'payments': list(payments)}
        return self.upload(self.url, photo(tail=str(len(self.ai.requests)).encode()), role=role, status=status)

    def test_percentages_become_milestones_that_sign_without_retyping(self):
        result = self.contract(
            payment('预付款', '30', period='7'),
            payment('发货款', '30', 'all_shipped'),
            payment('验收款', '30', 'all_accepted', period='1', unit='month'),
            payment('质保金', '10', 'warranty_end'),
        )
        rows = result['milestones']
        self.assertEqual([row['amount'] for row in rows], ['30000.00', '30000.00', '30000.00', '10000.01'])
        self.assertEqual((rows[0]['trigger'], rows[0]['due_date']), ('signed', '2026-09-08'))
        self.assertEqual((rows[2]['trigger_days'], rows[2]['due_date']), ('30', ''))
        self.assertIn('折算成 30 天', '；'.join(result['milestone_notices']))
        found = result['sales'][0]
        self.assertEqual((found['id'], found['can_sign'], found['issues']), (self.sale, True, []))
        self.assertEqual(SalesOrder.objects.get(pk=self.sale).status, 'quoted')
        for row in rows:
            row['due_date'] = row['due_date'] or '2026-12-01'
        self.post(
            'sales_manager',
            f'sales/{self.sale}/sign/',
            {
                'date': result['date'], 'contract_number': result['contract_number'], 'milestones': rows,
                'manager': self.users['manager'].pk, 'members': [],
            },
        )  # fmt: skip
        again = self.contract(payment('全款', '100'))
        self.assertIn('HT-2026-09 已经用过', '；'.join(again['notices']))
        self.assertEqual(again['sales'], [])

    def test_mismatches_are_explained_and_not_forced(self):
        result = self.contract(
            payment('预付款', '30'),
            payment('尾款', '60', 'other'),
            total='120000',
            total_words='壹拾万元整',
            equipment_quantity='2',
        )
        self.assertFalse(result['sales'][0]['can_sign'])
        issues = '；'.join(result['sales'][0]['issues'])
        self.assertIn('请先按合同重新报价', issues)
        self.assertIn('合同 2 台', issues)
        self.assertIn('大写是 100000.00', '；'.join(result['notices']))
        notes = '；'.join(result['milestone_notices'])
        self.assertIn('差 12000.00 元', notes)
        self.assertIn('起算方式请人工选择', notes)

    def test_other_customers_own_company_and_roles(self):
        Company.objects.filter(pk=1).update(name='本公司测试有限公司')
        other = self.contract(payment('全款', '100'), buyer='本公司测试有限公司')
        self.assertEqual((other['sales'], other['customer']), ([], None))
        self.assertIn('像是采购合同', '；'.join(other['notices']))
        self.contract(role='purchaser', status=403)
        self.contract(role='sales_manager', status=400, buyer='', total='', contract_number='')
        # 销售经理只看得到自己负责的销售单。
        SalesOrder.objects.filter(pk=self.sale).update(manager=self.users['general_manager'])
        self.assertEqual(self.contract(payment('全款', '100'))['sales'], [])
