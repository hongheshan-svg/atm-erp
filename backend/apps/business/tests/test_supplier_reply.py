"""供应商回复识别：只预填、不写入；对不上、有歧义、提到付款的都要交给人。AI 回答为模拟。"""

from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from apps.business.models import Item, Partner, PurchaseLine, Task
from apps.core import ai

from .agent_fixtures import AgentFixtures

URL = 'purchases/read-reply/'


def row(**values):
    empty = dict.fromkeys(['order', 'item', 'quantity', 'date_text', 'date', 'quote'], '')
    return {**empty, 'cannot_supply': False, 'all_items': False, **values}


class SupplierReplyTests(AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project, self.bom = self.shortage(days=5)
        self.cylinder = Item.objects.create(code='CY-1', name='气缸', specification='SC63x100', unit='支')
        self.first = self.order(self.project, due=1)
        PurchaseLine.objects.filter(purchase=self.first).update(bom_line=self.bom)
        self.order(self.project, code='PO-T2', due=2, item=self.cylinder)
        Task.objects.create(
            project=self.project,
            title='发货',
            milestone='shipping_dispatch',
            due_date=self.today(7),
            assignee=self.users['manager'],
        )

    def read(self, text, *rows, role='purchaser', status=200, supplier=None):
        with patch.object(ai, 'ask', return_value=[{'rows': list(rows)}]) as asked:
            data = self.post(role, URL, {'supplier': (supplier or self.supplier).pk, 'text': text}, status=status)
        self.asked = asked
        return data

    def test_prefills_the_matching_line_and_lists_affected_milestones(self):
        later = self.today(20)
        text = f'伺服电机要到{later.month}月{later.day}日才能发'
        data = self.read(text, row(item='伺服电机', date_text=f'{later.month}月{later.day}日', quote=text))
        (found,) = data['rows']
        self.assertEqual((found['purchase_code'], found['new_date'], found['late']), ('PO-T1', later.isoformat(), True))
        self.assertEqual(
            found['milestones'], [{'title': '发货', 'due_date': self.today(7).isoformat(), 'at_risk': True}]
        )
        self.assertIn(text, found['note'])
        self.assertEqual((data['alerts'], data['unmatched']), ([], []))
        # 不写入任何东西，也不把采购明细发出去。
        self.assertEqual(PurchaseLine.objects.get(purchase=self.first).due_date, self.today(1))
        sent = self.asked.call_args.args[1][0]
        for secret in ('PO-T1', '987', 'CY-1'):
            self.assertNotIn(secret, sent)

    def test_relative_dates_are_flagged_and_invented_ones_dropped(self):
        later = self.today(9).isoformat()
        text = '气缸下周五发。电机还在排产'
        data = self.read(
            text,
            row(item='气缸', date_text='下周五', date=later),
            row(item='伺服电机', date_text='8月1日', date=later),
        )
        rows = {r['item_code']: r for r in data['rows']}
        self.assertEqual(rows['CY-1']['new_date'], later)
        self.assertIn('推算', rows['CY-1']['warnings'][0])
        self.assertEqual(rows['I1']['new_date'], '')
        self.assertIn('对不上', rows['I1']['warnings'][0])

    def test_ambiguous_and_unknown_items_are_left_to_a_person(self):
        second = self.order(self.project, code='PO-T3', due=3)
        data = self.read(
            '电机下周五，阀门停产了，另外东西下周发',
            row(item='伺服电机', date_text='下周五', date=self.today(8).isoformat()),
            row(item='电磁阀', cannot_supply=True),
            row(date_text='下周', date=self.today(7).isoformat()),
        )
        self.assertEqual({r['purchase'] for r in data['rows']}, {self.first.pk, second.pk})
        self.assertEqual([r['new_date'] for r in data['rows']], ['', ''])
        self.assertEqual(len(data['unmatched']), 2)

    def test_order_wide_reply_and_cannot_supply(self):
        data = self.read('PO-T2 做不了了', row(order='PO-T2', cannot_supply=True, date_text='', quote='PO-T2 做不了了'))
        (found,) = data['rows']
        self.assertEqual((found['cannot_supply'], found['new_date']), (True, ''))
        self.assertIn('无法供货', found['note'])
        missing = self.read('PO-X9 下周发', row(order='PO-X9'))
        self.assertIn('没有找到采购单', missing['unmatched'][0]['reason'])

    def test_payment_or_account_mentions_are_flagged_and_numbers_masked(self):
        self.supplier.phone = '13800000000'
        self.supplier.save()
        data = self.read('我们换账号了，货款打到 6222 0000 1111 2222 333')
        self.assertIn('13800000000', data['alerts'][0])
        self.assertNotIn('6222', self.asked.call_args.args[1][0])
        self.assertEqual(data['rows'], [])

    def test_permissions_supplier_scope_and_ai_failure(self):
        for role in ('warehouse', 'finance', 'member', 'sales_manager'):
            self.read('下周发', role=role, status=403)
        other = Partner.objects.create(code='S2', name='第二供应商', kind='supplier')
        self.read('下周发', supplier=other, status=400)
        with patch.object(ai, 'ask', side_effect=ai.AIError('还没有启用 AI 识别')):
            data = self.post('purchaser', URL, {'supplier': self.supplier.pk, 'text': '下周发'}, status=400)
        self.assertIn('没有启用', str(data))
        self.read('长' * 4001, status=400)

    def test_quantity_difference_is_flagged(self):
        data = self.read('气缸先发 2 支', row(item='气缸', quantity='2'))
        self.assertIn('分批', data['rows'][0]['warnings'][0])
        self.assertEqual(Decimal(data['rows'][0]['open_quantity']), Decimal('5'))
