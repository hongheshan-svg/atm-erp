"""聊天助手：定标、供应商交期、整改闭环、退料、送货单、疑似变更采购。数据均为虚构。"""

import io
from datetime import datetime, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.exceptions import ValidationError

from apps.business.models import (
    BOMLine,
    ChatItem,
    Delivery,
    DeliveryPunchItem,
    Inquiry,
    InquiryLine,
    InquiryQuote,
    Partner,
    PurchaseLine,
    PurchaseOrder,
    Stock,
    StockMove,
)
from apps.business.services.chat import items, slips
from apps.core.models import AuditLog

from .test_chat import ChatFixtures, said


class ClosingFixtures(ChatFixtures):
    def setUp(self):
        super().setUp()
        self.day = datetime(2026, 12, 23)  # 周三，与 watch() 默认一致

    def ago(self, **delta):
        return timezone.make_aware(self.day) - timedelta(**delta)

    def text_of(self, role, **values):
        return self.pending(role, **values).detail


class AwardTests(ClosingFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.other = Partner.objects.create(code='S2', name='第二供应商', kind='supplier')
        self.bom = BOMLine.objects.create(project=self.project, item=self.item, quantity=2, required_date='2027-01-20')
        self.inquiry = Inquiry.objects.create(
            project=self.project, title='伺服电机', due_date='2027-01-15', created_by=self.users['purchaser']
        )
        self.line = InquiryLine.objects.create(inquiry=self.inquiry, item=self.item, bom_line=self.bom, quantity=2)
        self.met('purchaser', 'member')

    def quote(self, supplier, price, line=None, **age):
        row = InquiryQuote.objects.create(
            inquiry=self.inquiry, line=line or self.line, supplier=supplier, unit_price=Decimal(price), lead_days=7
        )
        InquiryQuote.objects.filter(pk=row.pk).update(created_at=self.ago(**(age or {'hours': 1})))
        return row

    def test_lowest_quote_is_one_tap_to_a_submitted_purchase(self):
        self.quote(self.supplier, '100')
        self.quote(self.other, '90')
        self.watch()
        item = self.pending('purchaser', kind='award')
        self.assertIn('1. 第二供应商：180.00 元（最低', item.detail)
        self.assertIn('2. 供应商：200.00 元', item.detail)
        self.assertFalse(PurchaseOrder.objects.exists())
        self.press('purchaser', item, 'w0')
        order = PurchaseOrder.objects.get()
        self.assertEqual((order.supplier, order.status, str(order.due_date)), (self.other, 'submitted', '2027-01-15'))
        self.assertEqual(order.lines.get().bom_line, self.bom)
        self.assertIn('已提交审批', self.bot.said[-1])
        self.press('purchaser', item, 'w0')
        self.assertEqual(PurchaseOrder.objects.count(), 1)

    def test_other_supplier_needs_a_reason(self):
        self.quote(self.supplier, '100')
        self.quote(self.other, '90')
        self.watch()
        item = self.press('purchaser', self.pending('purchaser', kind='award'), 'w1')
        self.assertFalse(PurchaseOrder.objects.exists())
        self.assertIn('不是最低价', self.bot.said[-1])
        self.assertIn('已提交审批', self.say('purchaser', '交期快'))
        self.inquiry.refresh_from_db()
        self.assertEqual((self.inquiry.supplier, self.inquiry.award_reason), (self.supplier, '交期快'))
        item.refresh_from_db()
        self.assertEqual(item.status, 'done')

    def test_waits_for_quotes_and_a_changed_quote_voids_the_card(self):
        self.quote(self.supplier, '100')
        self.watch()
        self.assertFalse(ChatItem.objects.filter(kind='award').exists())  # 只有一家，再等一天
        second = self.quote(self.other, '90', minutes=-540)
        self.watch()
        self.assertFalse(ChatItem.objects.filter(kind='award').exists())  # 刚登记，可能还有
        InquiryQuote.objects.filter(pk=second.pk).update(created_at=self.ago(hours=1))
        self.watch()
        item = self.pending('purchaser', kind='award')
        InquiryQuote.objects.filter(pk=second.pk).update(unit_price=Decimal('120'))
        self.press('purchaser', item, 'w0')
        self.assertIn('没有办成', self.bot.said[-1])
        self.assertFalse(PurchaseOrder.objects.exists())
        self.watch()
        self.assertIn('1. 供应商：200.00 元（最低', self.text_of('purchaser', kind='award'))

    def test_partial_quote_cannot_be_chosen_and_others_are_not_asked(self):
        second = InquiryLine.objects.create(inquiry=self.inquiry, item=self.item, quantity=1)
        for line in (self.line, second):
            self.quote(self.supplier, '100', line, days=2)
        self.quote(self.other, '10', days=2)
        self.watch()
        item = self.pending('purchaser', kind='award')
        self.assertEqual([name for name, *_ in item.buttons], ['w0', 'no'])
        self.assertIn('没报全、不能选：第二供应商', item.detail)
        self.assertEqual(ChatItem.objects.filter(kind='award').count(), 1)

    def test_no_date_anywhere_means_no_buttons(self):
        Inquiry.objects.filter(pk=self.inquiry.pk).update(due_date=None)
        BOMLine.objects.filter(pk=self.bom.pk).update(required_date=None)
        self.quote(self.supplier, '100', days=2)
        InquiryQuote.objects.update(lead_days=None)
        self.watch()
        item = self.pending('purchaser', kind='award')
        self.assertEqual([name for name, *_ in item.buttons], ['no'])
        self.assertIn('请到系统里定标', item.detail)


class DueTests(ClosingFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.purchase = self.order(self.project, code='PO-T1', due=3)
        self.line = self.purchase.lines.get()

    def tell(self, words='PO-T1 改到后天到', role='purchaser', **values):
        return self.say(role, words, {'items': [said('due', excerpt=words, start='后天', **values)]})

    def test_order_number_and_date_update_the_line_after_confirmation(self):
        self.assertIn('才会改交期', self.tell())
        self.line.refresh_from_db()
        self.assertEqual(self.line.due_date, self.today(3))
        item = self.pending('purchaser', kind='due')
        self.assertIn(f'{self.today(3)} → {self.today(2)}', item.detail)
        self.press('purchaser', item)
        self.line.refresh_from_db()
        self.assertEqual(self.line.due_date, self.today(2))
        self.assertEqual(AuditLog.objects.filter(operation='purchase.expedite').count(), 1)

    def test_several_orders_are_asked_and_number_prefix_is_not_confused(self):
        other = self.order(self.project, code='PO-T10', due=3)
        self.assertIn('对得上几张', self.tell('供应商后天到', place='供应商'))
        self.tell()
        self.assertEqual(self.pending('purchaser', kind='due').payload['purchase'], self.purchase.pk)
        self.assertNotEqual(other.pk, self.purchase.pk)

    def test_unknown_order_missing_date_and_other_roles(self):
        self.assertIn('没有找到', self.tell('后天到'))
        words = 'PO-T1 改交期'
        self.assertIn('哪天', self.say('purchaser', words, {'items': [said('due', excerpt=words)]}))
        self.assertIn('由采购登记', self.tell(role='warehouse'))
        self.assertFalse(ChatItem.objects.exists())

    def test_late_for_the_project_is_pointed_out_and_stale_card_is_refused(self):
        bom = BOMLine.objects.create(project=self.project, item=self.item, quantity=5, required_date=self.today(1))
        PurchaseLine.objects.filter(pk=self.line.pk).update(bom_line=bom)
        self.tell()
        item = self.pending('purchaser', kind='due')
        self.assertIn('晚于需求日期', item.detail)
        PurchaseLine.objects.filter(pk=self.line.pk).update(due_date=self.today(9))
        self.press('purchaser', item)
        self.assertIn('没有办成', self.bot.said[-1])
        self.line.refresh_from_db()
        self.assertEqual(self.line.due_date, self.today(9))


class PunchTests(ClosingFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.delivery = Delivery.objects.create(
            code='JF-1', project=self.project, quantity=1, shipped_date='2026-12-20', created_by=self.users['admin']
        )
        self.project.members.add(self.users['member'])
        self.punch = DeliveryPunchItem.objects.create(
            delivery=self.delivery, title='护罩松动', owner=self.users['member']
        )
        self.met('member', 'manager')

    def status(self):
        self.punch.refresh_from_db()
        return self.punch.status

    def test_owner_is_told_and_the_manager_closes_it(self):
        self.watch()
        item = self.press('member', self.pending('member', kind='fix'))
        self.assertIn('已转给', item.result)
        self.assertEqual(self.status(), 'open')
        self.watch()
        self.assertFalse(ChatItem.objects.filter(kind='fix', status='open').exists())
        done = self.press('manager', self.pending('manager', kind='fixed'))
        self.assertEqual(self.status(), 'closed')
        self.assertIn('可以约客户验收', done.result)
        self.press('manager', done)
        self.assertEqual(self.status(), 'closed')

    def test_not_finished_goes_to_the_manager_and_back(self):
        self.watch()
        self.press('member', self.pending('member', kind='fix'), 'later')
        self.say('member', '等螺丝，周五能好')
        self.assertIn('等螺丝', self.text_of('manager', kind='news', title__contains='整改还没好'))
        self.say('member', '护罩松动改好了', {'items': [said('done', excerpt='护罩松动改好了', task='护罩松动')]})
        self.press('member', self.pending('member', kind='fix'))
        self.press('manager', self.pending('manager', kind='fixed'), 'no')
        self.say('manager', '还有异响')
        self.assertIn('还有异响', self.text_of('member', kind='news', title__contains='还没算完成'))
        self.assertEqual(self.status(), 'open')

    def test_manager_closes_directly_and_a_closed_one_is_not_reopened(self):
        other = DeliveryPunchItem.objects.create(delivery=self.delivery, title='铭牌缺失')
        words = '护罩松动改好了'
        self.say('manager', words, {'items': [said('done', excerpt=words, task='护罩松动')]})
        item = self.pending('manager', kind='fix')
        self.assertIn('还有 1 项', self.press('manager', item).result)
        self.assertEqual((self.status(), other.status), ('closed', 'open'))
        ChatItem.objects.filter(pk=item.pk).update(status='open')
        self.press('manager', item)
        self.assertEqual(self.status(), 'closed')

    def test_people_without_the_item_find_nothing(self):
        words = '护罩松动改好了'
        reply = self.say('warehouse', words, {'items': [said('done', excerpt=words, task='护罩松动')]})
        self.assertIn('没有在你名下找到', reply)


class ReturnTests(ClosingFixtures, TestCase):
    def setUp(self):
        super().setUp()
        BOMLine.objects.create(project=self.project, item=self.item, quantity=5)
        self.stock = Stock.objects.create(item=self.item, location='主仓', quantity=5, value=500)
        for quantity in ('2', '3'):
            self.post('warehouse', 'stocks/issue/', {'project': self.project.pk, 'stock': self.stock.pk, 'quantity': quantity, 'reason': '领料'})  # fmt: skip
        self.met('warehouse', 'manager')

    def tell(self, count='4个', role='manager', item='伺服电机'):
        words = f'自动装配线退 {count}{item}'
        return self.say(role, words, {'items': [said('return', excerpt=words, project='自动装配线', item=item, count=count)]})  # fmt: skip

    def test_warehouse_takes_it_back_with_one_tap(self):
        self.assertIn('已发给仓库', self.tell())
        self.assertFalse(StockMove.objects.filter(kind='return').exists())
        item = self.press('warehouse', self.pending('warehouse', kind='return'))
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.quantity, self.stock.value), (4, 400))
        self.assertEqual(sorted(StockMove.objects.filter(kind='return').values_list('quantity', flat=True)), [1, 3])
        self.assertIn('退料已入库', self.pending('manager', kind='news', title__contains='退料').title)
        self.press('warehouse', item)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 4)

    def test_only_one_keeper_can_take_it(self):
        self.tell()
        item = self.pending('warehouse', kind='return')
        ChatItem.objects.create(user=self.users['admin'], key='copy', kind='return', title='x', payload=item.payload, status='done')  # fmt: skip
        self.press('warehouse', item)
        self.assertIn('另一位仓管', self.bot.said[-1])
        self.assertFalse(StockMove.objects.filter(kind='return').exists())

    def test_too_many_unknown_and_missing_count_are_told(self):
        self.assertIn('最多还能退 5', self.tell('6个'))
        self.assertIn('没有可退的领料记录', self.tell('1个', item='减速机'))
        self.assertIn('退几个', self.tell(''))
        self.assertFalse(ChatItem.objects.filter(kind='return').exists())


class SlipTests(ClosingFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.delivery = Delivery.objects.create(
            code='JF-1', project=self.project, quantity=1, shipped_date='2026-12-23', created_by=self.users['manager']
        )
        Delivery.objects.filter(pk=self.delivery.pk).update(created_at=self.ago(hours=1))
        self.met('manager', 'warehouse')

    def test_slip_comes_after_shipping_and_the_sheet_is_sent(self):
        self.watch()
        item = self.pending('manager', kind='slip')
        self.assertFalse(ChatItem.objects.filter(user=self.users['warehouse'], kind='slip').exists())
        self.press('manager', item, 'file')
        person, name, content = self.bot.files[-1]
        self.assertEqual((person, name), ('wx-manager', '送货单 JF-1.xlsx'))
        values = [cell for row in load_workbook(io.BytesIO(content)).active.iter_rows(values_only=True) for cell in row]
        self.assertIn('JF-1', values)
        self.assertFalse([value for value in values if '金额' in str(value) or '单价' in str(value)])

    def test_receiver_is_changed_after_confirmation_only_on_this_slip(self):
        words = '自动装配线的送货单'
        self.say('manager', words, {'items': [said('slip', excerpt=words, project='自动装配线')]})
        self.press('manager', self.pending('manager', kind='slip'), 'edit')
        self.say('manager', '随便改改')
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.receiver_name, '')
        self.assertEqual(ChatItem.objects.filter(kind='receiver').count(), 0)  # 认不出就不改，不猜
        self.press('manager', self.pending('manager', kind='slip'), 'edit')
        self.say('manager', '收货人李工 13900000000，地址苏州市虚构路 8 号')
        self.press('manager', self.pending('manager', kind='receiver'))
        self.delivery.refresh_from_db()
        self.assertEqual(
            (self.delivery.receiver_name, self.delivery.receiver_phone, self.delivery.receiver_address),
            ('李工', '13900000000', '苏州市虚构路 8 号'),
        )
        self.assertEqual(Partner.objects.get(pk=self.project.customer_id).address, '')
        self.assertEqual(self.bot.files[-1][1], '送货单 JF-1.xlsx')

    def test_other_roles_and_unshipped_projects(self):
        words = '自动装配线的送货单'
        answer = {'items': [said('slip', excerpt=words, project='自动装配线')]}
        self.assertIn('不能看送货单', self.say('finance', words, answer))
        self.delivery.soft_delete(self.users['admin'])
        self.assertIn('登记过发货', self.say('manager', words, answer))

    def test_parse(self):
        for words, expected in (
            ('收货人改成李工', {'receiver_name': '李工'}),
            ('电话：0512-88886666', {'receiver_phone': '0512-88886666'}),
            ('地址苏州市虚构路 8 号，3 号门，单位星辰二厂', {'receiver_address': '苏州市虚构路 8 号，3 号门', 'receiver_company': '星辰二厂'}),
            ('收货地址是虚构路 8 号，联系人王工，电话 13900000000', {'receiver_address': '虚构路 8 号', 'receiver_name': '王工', 'receiver_phone': '13900000000'}),
        ):  # fmt: skip
            self.assertEqual(slips.parse(words), expected, words)
        for words in ('随便改改', '电话李工', '收货人李工，收货人王工', '收货人' + '长' * 81):
            with self.assertRaises(ValidationError, msg=words):
                slips.parse(words)


class CostTests(ClosingFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.first = self.order(self.project, code='PO-C1', remark='客户新增工位').lines.get()
        self.plain = self.order(self.project, code='PO-C2').lines.get()
        self.met('purchaser')

    def reason(self, line):
        return PurchaseLine.objects.get(pk=line.pk).cost_reason

    def test_buyer_confirms_what_was_recognised(self):
        self.watch()
        item = self.pending('purchaser', kind='costs')
        self.assertIn('客户新增成本', item.detail)
        self.assertNotIn('PO-C2', item.detail)
        self.assertEqual(self.reason(self.first), '')
        self.press('purchaser', item)
        self.assertEqual((self.reason(self.first), self.reason(self.plain)), ('customer', ''))
        cache.clear()
        self.watch()
        self.assertFalse(ChatItem.objects.filter(kind='costs', status='open').exists())

    def test_not_a_change_is_remembered_and_marked_elsewhere_closes_the_card(self):
        self.watch()
        self.press('purchaser', self.pending('purchaser', kind='costs'), 'normal')
        self.assertEqual(self.reason(self.first), 'normal')
        PurchaseLine.objects.filter(pk=self.first.pk).update(cost_reason='')
        ChatItem.objects.filter(kind='costs').update(key='old')
        cache.clear()
        self.watch()
        item = self.pending('purchaser', kind='costs')
        PurchaseLine.objects.filter(pk=self.first.pk).update(cost_reason='design')
        items.tidy()
        item.refresh_from_db()
        self.assertEqual(item.status, 'closed')
