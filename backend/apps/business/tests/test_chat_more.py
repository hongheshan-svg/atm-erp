"""聊天助手：导入 BOM、登记发货、盘点、报价。数据均为虚构。"""

import io
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from openpyxl import load_workbook

from apps.business.models import (
    BOMLine,
    ChatItem,
    Delivery,
    Item,
    Partner,
    Project,
    SalesOrder,
    Stock,
    StockMove,
    StocktakeBatch,
    Task,
)
from apps.business.services import execution
from apps.business.services.bom_material_import import HEADERS
from apps.business.services.chat import customers, quotes, shipping
from apps.core.mail import NotSent

from .test_chat import ChatFixtures, said
from .test_layouts import book, pdf


class MoreFixtures(ChatFixtures):
    def document(self, role, name, content, *answers, text=''):
        """发一个文件；content 是表格行或现成的字节。"""
        content = content if isinstance(content, bytes) else book(content).read()
        return self.photo(role, *answers, name=name, text=text, content=content)


class BomTests(MoreFixtures, TestCase):
    def row(self, name, quantity, **values):
        row = dict.fromkeys(HEADERS, '')
        row |= {
            '物料名称': name,
            '规格': 'X-1',
            '需求数量': quantity,
            '单元': '上料',
            '单位': '件',
            '物料类别': '标准件',
            '产品编码类别': '无图·标准件',
            **values,
        }
        return [row[head] for head in HEADERS]

    def test_file_is_checked_shown_and_imported_with_one_tap(self):
        said = self.document(
            'manager', '自动装配线 BOM.xlsx', [HEADERS, self.row('测试气缸', 2), self.row('测试阀', 3)]
        )
        self.assertIn('BOM 读好了', said)
        self.assertFalse(BOMLine.objects.exists())
        self.assertFalse(Item.objects.filter(name='测试气缸').exists())
        item = self.pending('manager', kind='bom')
        self.assertIn('新建物料 2 种', item.detail)
        self.assertIn('新增 测试气缸 X-1（上料） × 2', item.detail)
        self.assertEqual(self.press('manager', item).status, 'done')
        self.assertEqual(
            sorted(BOMLine.objects.values_list('item__name', 'quantity')), [('测试气缸', 2), ('测试阀', 3)]
        )
        self.press('manager', item)
        self.assertEqual(BOMLine.objects.count(), 2)

    def test_problems_come_back_with_the_marked_file(self):
        said = self.document('manager', '自动装配线 BOM.xlsx', [HEADERS, self.row('测试气缸', '两个')])
        self.assertIn('第 2 行', said)
        self.assertEqual(self.bot.files[-1][1], 'BOM待修改.xlsx')
        self.assertFalse(ChatItem.objects.filter(kind='bom').exists())

    def test_project_is_asked_when_the_file_does_not_say(self):
        self.assertIn('哪个项目', self.document('manager', 'BOM.xlsx', [HEADERS, self.row('测试气缸', 2)]))
        item = self.pending('manager', kind='which')
        self.press('manager', item, 'say')
        self.assertIn('没有找到', self.say('manager', '不存在的线'))
        self.press('manager', item, 'say')
        self.say('manager', '自动装配线')
        self.assertEqual(self.pending('manager', kind='bom').payload['project'], self.project.pk)

    def test_changed_bom_makes_the_card_useless_and_others_cannot_import(self):
        self.document('manager', '自动装配线 BOM.xlsx', [HEADERS, self.row('测试气缸', 2)])
        BOMLine.objects.create(project=self.project, item=self.item, quantity=1)
        item = self.press('manager', self.pending('manager', kind='bom'))
        self.assertEqual(item.status, 'open')
        self.assertIn('BOM 已变化', self.bot.said[-1])
        self.document('member', '自动装配线 BOM.xlsx', [HEADERS, self.row('测试气缸', 2)])
        self.assertFalse(ChatItem.objects.filter(user=self.users['member'], kind='bom').exists())


class ShippingTests(MoreFixtures, TestCase):
    def prepare(self, equipment=1):
        Project.objects.filter(pk=self.project.pk).update(equipment_quantity=equipment)
        for kind in ('design', 'assembly', 'test'):
            task = self.task(kind, kind=kind)
            Task.objects.filter(pk=task.pk).update(status='done', completed_date=self.today())
        BOMLine.objects.create(project=self.project, item=self.item, quantity=2)
        stock = Stock.objects.create(item=self.item, location='主仓', quantity=5, value=500)
        self.post('warehouse', 'stocks/issue/', {'project': self.project.pk, 'stock': stock.pk, 'quantity': '2', 'reason': '领料'})  # fmt: skip

    def tell(self, words='自动装配线今天发货，顺丰 SF123', role='manager', **values):
        values = {'project': '自动装配线', 'start': '今天', 'reason': '顺丰 SF123', **values}
        return self.say(role, words, {'items': [said('ship', excerpt=words, **values)]})

    def test_spoken_shipment_is_registered_after_confirmation(self):
        self.prepare()
        self.assertIn('才会登记发货', self.tell())
        self.assertFalse(Delivery.objects.exists())
        item = self.pending('manager', kind='ship')
        self.assertIn('顺丰 SF123', item.detail)
        self.assertIn('未收', item.detail)
        self.press('manager', item)
        row = Delivery.objects.get()
        self.assertEqual((row.quantity, row.logistics_info, row.shipped_date), (1, '顺丰 SF123', self.today()))
        self.press('manager', item)
        self.assertEqual(Delivery.objects.count(), 1)

    def test_what_is_missing_is_told_and_nothing_is_left_behind(self):
        self.assertIn('还不能登记发货', self.tell())
        self.assertFalse(ChatItem.objects.exists() or Delivery.objects.exists())
        self.assertIn('没有可以登记发货的项目', self.tell(role='member'))

    def test_several_units_need_a_count(self):
        self.prepare(equipment=2)
        self.assertIn('这次发了几台', self.tell())
        self.tell('自动装配线今天发货 1 台', count='1 台', reason='')
        self.press('manager', self.pending('manager', kind='ship'))
        self.assertEqual(Delivery.objects.get().quantity, 1)

    def test_manager_is_asked_when_everything_is_ready(self):
        self.met('manager')
        self.watch(9)
        self.assertFalse(ChatItem.objects.filter(kind='shipready').exists())
        self.prepare()
        shipping.cache.clear()
        self.watch(9)
        item = self.pending('manager', kind='shipready')
        self.press('manager', item)
        self.assertFalse(Delivery.objects.exists())
        self.say('manager', '自送')
        self.assertEqual(Delivery.objects.get().logistics_info, '自送')

    def test_card_for_a_batch_already_shipped_is_refused(self):
        self.prepare(equipment=2)
        self.tell('自动装配线今天发货 1 台', count='1 台')
        execution.ship(self.users['manager'], 'web', self.project.pk, {'quantity': 1, 'date': self.today().isoformat()})
        self.press('manager', self.pending('manager', kind='ship'))
        self.assertIn('已经登记过发货', self.bot.said[-1])
        self.assertEqual(Delivery.objects.count(), 1)


class StocktakeTests(MoreFixtures, TestCase):
    def setUp(self):
        super().setUp()
        other = Item.objects.create(code='I2', name='传感器')
        self.stock = Stock.objects.create(item=self.item, location='A-01', quantity=10, value=1000)
        Stock.objects.create(item=other, location='A-01', quantity=4, value=40)
        Stock.objects.create(item=other, location='B-01', quantity=1, value=10)
        self.met('warehouse', 'general_manager')

    def sheet(self, words='盘点 A-01', place='A-01'):
        self.say('warehouse', words, {'items': [said('stocktake', excerpt=words, place=place)]})
        self.press('warehouse', self.pending('warehouse', kind='stocktake'))
        person, name, content = self.bot.files[-1]
        self.assertEqual(person, 'wx-warehouse')
        return name, load_workbook(io.BytesIO(content))

    def back(self, name, workbook):
        content = io.BytesIO()
        workbook.save(content)
        return self.document('warehouse', name, content.getvalue())

    def test_counted_sheet_is_checked_submitted_and_posted_by_someone_else(self):
        name, workbook = self.sheet()
        sheet = workbook.active
        self.assertEqual(sheet.max_row, 3)
        self.assertNotIn('10', [str(cell.value) for cell in sheet[2]])
        self.assertIn('没有填实盘数', self.back(name, workbook))
        sheet['H2'], sheet['H3'] = 8, 4
        self.assertIn('请核对差异', self.back(name, workbook))
        item = self.pending('warehouse', kind='counted')
        self.assertIn('账面 10，实盘 8，少 2', item.detail)
        self.press('warehouse', item)
        self.watch(9)
        self.assertFalse(ChatItem.objects.filter(user=self.users['warehouse'], kind='posting').exists())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 10)
        item = self.pending('general_manager', kind='posting')
        self.assertIn('-200.00', item.detail)
        self.press('general_manager', item)
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.quantity, self.stock.value), (8, 800))
        self.assertEqual(StockMove.objects.get(kind='count').quantity, -2)

    def test_wrong_count_goes_back_and_can_be_sent_again(self):
        name, workbook = self.sheet()
        workbook.active['H2'], workbook.active['H3'] = 0, 4
        self.back(name, workbook)
        self.press('warehouse', self.pending('warehouse', kind='counted'))
        self.watch(9)
        self.press('general_manager', self.pending('general_manager', kind='posting'), 'no')
        self.say('general_manager', '电机再数一遍')
        self.assertEqual(self.pending('warehouse', kind='news').detail, '电机再数一遍')
        self.assertEqual(StocktakeBatch.objects.get().status, 'submitted')
        workbook.active['H2'] = 10
        self.back(name, workbook)
        self.press('warehouse', self.pending('warehouse', kind='counted'))
        self.watch(9)
        self.press('general_manager', self.pending('general_manager', kind='posting'))
        self.assertEqual(StocktakeBatch.objects.get().status, 'approved')
        self.assertFalse(StockMove.objects.exists())

    def test_edited_rows_unknown_place_and_other_roles_are_refused(self):
        name, workbook = self.sheet()
        workbook.active['H2'], workbook.active['H3'], workbook.active['B3'] = 1, 1, '999999'
        self.assertIn('“行号”改过', self.back(name, workbook))
        words = '盘点 Z-9'
        self.assertIn('没有找到这个库位', self.say('warehouse', words, {'items': [said('stocktake', excerpt=words, place='Z-9')]}))  # fmt: skip
        self.assertIn('由仓库办理', self.say('member', words, {'items': [said('stocktake', excerpt=words)]}))

    def moved(self):
        self.stock.quantity, self.stock.value = 9, 900
        self.stock.save()

    def recount(self):
        item = self.pending('warehouse', kind='recount')
        self.assertIn(self.item.name, item.detail)
        self.press('warehouse', item)
        old, new = StocktakeBatch.objects.order_by('pk')
        self.assertEqual((old.status, new.status, new.location), ('cancelled', 'draft', 'A-01'))
        _, name, content = self.bot.files[-1]
        workbook = load_workbook(io.BytesIO(content))
        # 没动过的带上数，动过的空着重新数。
        self.assertEqual([workbook.active['H2'].value, workbook.active['H3'].value], [None, 3])
        workbook.active['H2'] = 9
        self.back(name, workbook)
        self.press('warehouse', self.pending('warehouse', kind='counted'))
        self.watch(9)
        self.press('general_manager', self.pending('general_manager', kind='posting'))
        new.refresh_from_db()
        self.assertEqual(new.status, 'approved')
        self.assertEqual(StockMove.objects.get(kind='count').quantity, -1)

    def test_stock_moved_while_counting_only_those_rows_are_counted_again(self):
        name, workbook = self.sheet()
        workbook.active['H2'], workbook.active['H3'] = 10, 3
        self.moved()
        self.assertIn('又收发过', self.back(name, workbook))
        self.assertFalse(ChatItem.objects.filter(kind='counted').exists())
        self.recount()

    def test_stock_moved_before_posting_goes_back_to_the_counter(self):
        name, workbook = self.sheet()
        workbook.active['H2'], workbook.active['H3'] = 10, 3
        self.back(name, workbook)
        self.press('warehouse', self.pending('warehouse', kind='counted'))
        self.moved()
        self.watch(9)
        self.watch(10)
        self.assertFalse(ChatItem.objects.filter(kind='posting').exists())
        self.assertEqual(self.pending('warehouse', kind='recount').round, 1)
        self.recount()


class CustomerTests(MoreFixtures, TestCase):
    def new(self, name):
        return Partner.objects.get(name=name)

    def test_spoken_customer_is_checked_and_saved_once(self):
        words = '登记新客户 虚构精机有限公司，联系人王工 13800000000'
        self.assertIn('请核对', self.say('sales_manager', words))
        self.assertFalse(Partner.objects.filter(name='虚构精机有限公司').exists())
        self.press('sales_manager', self.pending('sales_manager'))
        row = self.new('虚构精机有限公司')
        self.assertEqual((row.kind, row.contact, row.phone), ('customer', '王工', '13800000000'))
        self.assertIn('已经登记过', self.say('sales_manager', words))
        self.say('sales_manager', '新客户：虚构精机')
        self.assertIn('名称相近', self.pending('sales_manager').detail)
        self.assertIn('由销售', self.say('member', words))

    def test_other_sentences_and_suppliers_are_not_taken_as_new_customers(self):
        for words in ('添加客户反馈的问题', '客户：明天到', '新客户那边进度怎么样'):
            self.assertIsNone(customers.SPOKEN.fullmatch(words), words)
        self.assertIn('登记为供应商', self.say('sales_manager', f'登记新客户{self.supplier.name}'))

    def test_requirements_from_a_new_customer_go_all_the_way_to_a_sale(self):
        self.document('sales_manager', '涂胶机技术要求.pdf', pdf([QuoteTests.TEXT]))
        item = self.pending('sales_manager', kind='which')
        self.press('sales_manager', item, 'new')
        self.say('sales_manager', '虚构科技，涂胶机，李工 13900000000')
        self.script(QuoteTests.READ)
        self.press('sales_manager', self.pending('sales_manager', kind='customer'))
        self.press('sales_manager', self.pending('sales_manager', kind='needs'))
        sale = SalesOrder.objects.get(name='涂胶机')
        self.assertEqual((sale.customer, sale.manager), (self.new('虚构科技'), self.users['sales_manager']))


class QuoteTests(MoreFixtures, TestCase):
    TEXT = 'takt time 12 s per part'
    READ = {
        'items': [{'category': 'takt', 'requirement': '节拍 12 s', 'quote': TEXT}],
        'questions': [],
        'keywords': ['自动装配线'],
    }

    def setUp(self):
        super().setUp()
        self.customer.name = '某某精机'
        self.customer.save()
        self.sale = SalesOrder.objects.create(
            code='SO-T1', name='拧紧工作站', customer=self.customer, manager=self.users['sales_manager']
        )

    def test_requirements_are_saved_then_the_price_is_asked_and_a_quotation_comes_back(self):
        self.document('sales_manager', '拧紧工作站技术要求.pdf', pdf([self.TEXT]), self.READ)
        item = self.pending('sales_manager', kind='needs')
        self.assertIn('请问验收标准有什么要求？', item.detail)
        self.press('sales_manager', item)
        self.sale.refresh_from_db()
        self.assertIn('节拍 12 s', self.sale.requirements)
        self.assertEqual(self.sale.quote_amount, 0)
        price = self.pending('sales_manager', kind='price')
        self.press('sales_manager', price)
        self.assertIn('没有认出金额', self.say('sales_manager', '58'))
        self.press('sales_manager', price)
        self.say('sales_manager', '58 万')
        self.sale.refresh_from_db()
        self.assertEqual((self.sale.quote_amount, self.sale.status), (Decimal('580000.00'), 'quoted'))
        _, name, content = self.bot.files[-1]
        self.assertEqual(name, '报价单 SO-T1.xlsx')
        cells = [value for row in load_workbook(io.BytesIO(content)).active.values for value in row]
        self.assertIn(580000, cells)
        self.assertNotIn('实际成本', str(cells))

    def test_new_sale_is_created_for_a_known_customer(self):
        self.document('sales_manager', '某某精机涂胶机技术要求.pdf', pdf([self.TEXT]), self.READ)
        self.press('sales_manager', self.pending('sales_manager', kind='needs'))
        sale = SalesOrder.objects.exclude(pk=self.sale.pk).get(name='涂胶机')
        self.assertEqual((sale.customer, sale.manager), (self.customer, self.users['sales_manager']))
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.requirements, '')

    def test_spoken_price_is_confirmed_and_other_roles_cannot_quote(self):
        words = '拧紧工作站报价58万'
        row = said('quote', excerpt=words, project='拧紧工作站', count='58万')
        self.say('sales_manager', words, {'items': [row]})
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.quote_amount, 0)
        self.press('sales_manager', self.pending('sales_manager', kind='quoted'))
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.quote_amount, 580000)
        self.assertIn('由销售办理', self.say('member', words, {'items': [row]}))

    def test_amounts(self):
        for words, amount in (
            ('58万', 580000), ('58.5 万元', 585000), ('580,000 元', 580000), ('580000', 580000), ('800 元', 800),
            ('58', None), ('58万或60万', None), ('不知道', None), ('0 元', None),
        ):  # fmt: skip
            self.assertEqual(quotes.amount_of(words), amount, words)

    def test_file_that_could_not_be_sent_is_told(self):
        with patch.object(self.bot, 'file', side_effect=NotSent('没有会话')):
            quotes_item = said('quote', excerpt='拧紧工作站报价58万', project='拧紧工作站', count='58万')
            self.say('sales_manager', '拧紧工作站报价58万', {'items': [quotes_item]})
            self.press('sales_manager', self.pending('sales_manager', kind='quoted'))
        self.assertIn('没有发出去', self.bot.said[-1])
