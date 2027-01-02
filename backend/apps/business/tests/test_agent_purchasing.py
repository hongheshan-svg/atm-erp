"""采购助手：缺料下单、催货、低库存和搁置草稿。"""

from decimal import Decimal

from django.test import TestCase

from apps.business.models import AgentSuggestion, BOMLine, Inquiry, Item, Partner, PurchaseOrder, Stock
from apps.business.services.agents import purchasing
from apps.core.api import Conflict

from .agent_fixtures import AgentFixtures


class PurchasingAgentTests(AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enable()

    def kinds(self):
        return sorted(AgentSuggestion.objects.filter(status='open').values_list('kind', flat=True))

    def test_shortage_due_today_drafts_a_purchase_without_submitting(self):
        self.item.lead_days = 10
        self.item.save()
        project, _ = self.shortage(days=10)
        self.agreement()
        self.check()
        row = self.suggestion('order_shortage')
        self.assertFalse(row.urgent)
        self.assertIn('有效协议价', str(row.facts))
        result = self.act(row, 'confirm')
        order = PurchaseOrder.objects.get(pk=result['result']['orders'][0]['id'])
        self.assertEqual((order.status, order.due_date), ('draft', self.today(10)))
        self.assertNotIn('[合单', order.note)
        self.assertEqual(
            list(order.lines.values_list('quantity', 'unit_price')), [(Decimal('5.000'), Decimal('88.0000'))]
        )
        # 草稿已计入在途，不再重复建议。
        self.check()
        self.assertEqual(self.kinds(), [])

    def test_an_open_inquiry_only_covers_its_own_bom_unit(self):
        project, first = self.shortage()
        self.check()
        payload = self.suggestion('inquiry').payload
        user = self.users['purchaser']
        purchasing.start_inquiry(user, 'created', payload)
        purchasing.start_inquiry(user, 'created', payload)
        with self.assertRaises(Conflict):
            purchasing.start_inquiry(user, 'concurrent', payload)
        other = BOMLine.objects.create(
            project=project, item=self.item, quantity=2, assembly_unit='另一单元', required_date=self.today()
        )
        self.check()
        self.assertEqual([line['bom_line'] for line in self.suggestion('inquiry').payload['lines']], [other.pk])
        self.assertEqual(Inquiry.objects.get().lines.get().bom_line, first)
        self.agreement()
        self.check()
        self.assertEqual([line['bom_line'] for line in self.suggestion('order_shortage').payload['lines']], [other.pk])

    def test_queued_inquiry_checks_live_demand_and_price(self):
        _, line = self.shortage()
        self.check()
        payload = self.suggestion('inquiry').payload
        line.quantity += 2
        line.save()
        with self.assertRaises(Conflict):
            purchasing.start_inquiry(self.users['purchaser'], 'quantity', payload)
        line.quantity -= 2
        line.save()
        self.agreement()
        with self.assertRaises(Conflict):
            purchasing.start_inquiry(self.users['purchaser'], 'price', payload)
        self.assertFalse(Inquiry.objects.exists())

    def test_not_yet_at_the_latest_order_date(self):
        self.shortage(days=5)
        self.agreement()
        self.check()
        self.assertEqual(self.kinds(), [])

    def test_history_is_a_basis_but_no_basis_or_two_agreements_only_reminds(self):
        other = Partner.objects.create(code='S2', name='第二供应商', kind='supplier')
        project, _ = self.shortage(days=-1)
        self.check()
        row = self.suggestion('inquiry')
        self.assertEqual((row.payload['project'], row.urgent), (project.pk, True))
        self.order(self.active_project(), status='received', price='12.0000', received_quantity=Decimal('5'))
        self.check()
        self.assertIn('上次采购单 PO-T1', str(self.suggestion('order_shortage').facts))
        self.agreement()
        self.agreement(supplier=other)
        self.check()
        self.assertIn('2 家供应商', str(self.suggestion('shortage_manual').facts))
        self.assertFalse(AgentSuggestion.objects.filter(kind='order_shortage', status='open').exists())

    def test_multi_supplier_history_and_stale_demand_never_auto_bind_one_supplier(self):
        other = Partner.objects.create(code='S-HIST-2', name='守信自动化', kind='supplier')
        self.shortage(days=-1)
        self.order(self.active_project(), code='PO-H1', status='received', price='2.0000', supplier=self.supplier)
        self.order(self.active_project(), code='PO-H2', status='received', price='3.3000', supplier=other)
        self.check()
        manual = self.suggestion('shortage_manual')
        self.assertIn('同型号不同供应商不能自动合单', str(manual.facts))
        self.assertFalse(AgentSuggestion.objects.filter(kind='order_shortage', status='open').exists())

        # 超过 30 天的历史/常备耗材缺口不生成下单建议，即使有唯一协议价也仅人工提醒。
        old_item = Item.objects.create(code='OLD-CON-1', name='历史耗材件', part_type='standard', unit='个')
        self.agreement('10.0000', item=old_item)
        self.shortage(days=-45, item=old_item)
        self.check()
        self.assertFalse(AgentSuggestion.objects.filter(kind='order_shortage', status='open').exists())
        manuals = list(AgentSuggestion.objects.filter(kind='shortage_manual', status='open'))
        self.assertTrue(any('早于 30 天前' in str(row.facts) for row in manuals))

    def test_chase_message_has_no_money_and_respects_recent_followups(self):
        project = self.active_project()
        purchase = self.order(project, due=-2)
        self.check()
        row = self.suggestion('chase')
        self.assertTrue(row.urgent)
        self.assertIn('PO-T1', row.message)
        self.assertIn('已逾期 2 天', row.message)
        for text in (row.message, str(row.facts), row.reason):
            self.assertNotIn('987', text)
            self.assertNotIn('4938', text)
            self.assertNotIn('单价', text)
        self.post('purchaser', f'purchases/{purchase.pk}/expedite/', {'note': '已联系'})
        self.check()
        row.refresh_from_db()
        self.assertEqual(row.status, 'expired')

    def test_dismissed_shortage_returns_only_when_another_line_goes_short(self):
        project, _ = self.shortage(days=-1)
        self.check()
        self.act(self.suggestion('inquiry'), 'dismiss')
        self.check()
        self.assertEqual(self.kinds(), [])
        self.shortage(project, item=Item.objects.create(code='I9', name='联轴器'))
        self.check()
        self.assertEqual(self.kinds(), ['inquiry'])

    def test_low_stock_reminder(self):
        item = Item.objects.create(code='SAFE-1', name='接近开关', safety_stock=Decimal('10'), unit='个')
        Stock.objects.create(item=item, location='A1', quantity=Decimal('4'))
        self.check()
        row = self.suggestion('low_stock')
        self.assertIn(['缺口', '6 个'], row.facts)
        self.assertEqual(row.payload, {})

    def test_returned_and_stale_drafts(self):
        project = self.active_project()
        returned = self.purchase(project, approve=False, over_bom_reason='备件')
        self.post('manager', f'purchases/{returned.pk}/reject/', {'reason': '数量不对'})
        stale = self.order(project, code='PO-STALE', status='draft', item=Item.objects.create(code='I2', name='线缆'))
        self.order(project, code='PO-NEW', status='draft', item=Item.objects.create(code='I3', name='接头'))
        PurchaseOrder.objects.filter(pk=stale.pk).update(updated_at=self.today(-5).isoformat() + 'T08:00:00+08:00')
        self.check()
        self.assertEqual(self.kinds(), ['returned_purchase', 'stale_draft'])
        self.assertIn('数量不对', str(self.suggestion('returned_purchase').facts))

    def test_another_persons_draft_goes_to_that_person(self):
        project = self.active_project()
        draft = self.order(project, status='draft')
        PurchaseOrder.objects.filter(pk=draft.pk).update(
            created_by=self.users['purchase_manager'], updated_at=self.today(-5).isoformat() + 'T08:00:00+08:00'
        )
        self.check()
        self.assertEqual(self.mine()['items'], [])
        self.assertEqual([row['kind'] for row in self.mine('purchase_manager')['items']], ['stale_draft'])
