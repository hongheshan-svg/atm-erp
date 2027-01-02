"""聊天助手：查卡在哪、带遗留发货、代采购签收单、撤销登错的发货、一起批准。数据均为虚构。"""

from django.test import TestCase

from apps.business.models import (
    BOMLine,
    BossApproval,
    ChatItem,
    Delivery,
    DeliveryPunchItem,
    Document,
    Entry,
    ExpenseClaim,
    Project,
    PurchaseOrder,
    Stock,
    StockMove,
    Task,
)
from apps.business.services.chat import batch, diagnose, fixes, shipping
from apps.core.models import Company

from .test_chat import PNG, said
from .test_chat_more import MoreFixtures


class Fixtures(MoreFixtures):
    def ask(self, role, words):
        """不给 AI 准备回答：这些话由程序直接听懂。"""
        return self.say(role, words)

    def equipment(self):
        """设计、装配做完，调试没做，BOM 5 件只领了 4 件。"""
        for kind in ('design', 'assembly', 'test'):
            task = self.task(kind, kind=kind, role='member')
            if kind != 'test':
                Task.objects.filter(pk=task.pk).update(status='done', completed_date=self.today())
        BOMLine.objects.create(project=self.project, item=self.item, quantity=5)
        stock = Stock.objects.create(item=self.item, location='主仓', quantity=5, value=500)
        self.post('warehouse', 'stocks/issue/', {'project': self.project.pk, 'stock': stock.pk, 'quantity': '4'})

    def trade(self):
        Project.objects.filter(pk=self.project.pk).update(project_type='trade')
        self.project.refresh_from_db()
        return self.purchase(self.project)


class DiagnoseTests(Fixtures, TestCase):
    def test_own_claim_is_found_by_a_role_without_projects(self):
        row = ExpenseClaim.objects.create(
            code='BX90001', title='办公用品', applicant=self.users['hr_admin'], amount=80, expense_date=self.today()
        )
        self.assertIn('还没有提交', self.ask('hr_admin', f'{row.code} 卡在哪'))
        self.assertNotIn('还没有提交', self.say('member', f'{row.code} 卡在哪', {'items': [said('other')]}))

    def test_project_blockers_are_listed_without_ai(self):
        Company.objects.update(ai_settings={})
        self.equipment()
        reply = self.ask('manager', '自动装配线为什么发不了货？')
        self.assertIn('还不能发货', reply)
        self.assertIn('调试', reply)
        self.assertIn('带遗留发货', reply)
        self.assertFalse(ChatItem.objects.exists())
        # 不管项目的人只知道概况和该找谁，不列条件。
        self.project.members.add(self.users['member'])
        other = self.ask('member', '自动装配线为什么发不了货')
        self.assertIn('项目经理', other)
        self.assertNotIn('还不能发货', other)

    def test_purchase_says_who_or_what_it_waits_for(self):
        order = self.purchase(self.project, approve=False, over_bom_reason='备件')
        self.assertIn('经理审批', self.ask('purchaser', f'{order.code} 走到哪一步了'))
        self.post('purchase_manager', f'purchases/{order.pk}/approve/', {})
        PurchaseOrder.objects.filter(pk=order.pk).update(due_date=self.today(-3))
        order.lines.update(due_date=self.today(-3))
        reply = self.ask('purchaser', f'{order.code} 卡在哪')
        self.assertIn('还差 5', reply)
        self.assertIn('已晚 3 天', reply)
        self.assertNotIn('100', reply)
        # 看不到采购的岗位查不到这张单。
        self.assertNotIn('还差 5', self.say('hr_admin', f'{order.code} 卡在哪', {'items': [said('other')]}))

    def test_site_notes_are_not_taken_for_questions_or_orders(self):
        manager = self.users['manager']
        for words in (
            '自动装配线气缸卡住了，工件卡在输送线上',
            '自动装配线现场还差两个气缸',
            '自动装配线为什么老报警',
            '自动装配线验收时发现标签贴错了',
            '自动装配线调试都通过了',
            '自动装配线的方案客户都批准了',
        ):
            with self.subTest(words):
                for module in (diagnose, fixes, batch):
                    self.assertEqual(module.spoken(manager, words), '')
        self.assertFalse(ChatItem.objects.exists())

    def test_general_question_still_goes_to_the_manual(self):
        Company.objects.update(ai_settings={})
        self.assertIn('来自使用手册', self.ask('manager', '为什么项目不能结项，一般要满足什么条件？'))


class ShippingCardTests(Fixtures, TestCase):
    def ship(self, words='自动装配线今天发货', **values):
        return self.say(
            'manager', words, {'items': [said('ship', excerpt=words, project='自动装配线', start='今天', **values)]}
        )

    def test_leftovers_are_shown_and_need_a_reason_and_a_date(self):
        self.equipment()
        self.assertIn('还有 2 项没做完', self.ship())
        item = self.pending('manager', kind='shipopen')
        self.assertIn('缺料', item.detail)
        self.press('manager', item)
        self.assertIn('没有认出完成期限', self.say('manager', '客户急用'))
        self.assertFalse(Delivery.objects.exists())
        self.press('manager', item)
        self.say('manager', '客户急用，10天后做完')
        self.assertEqual(Delivery.objects.get().quantity, 1)
        punches = {row.title.split('：')[0]: row for row in DeliveryPunchItem.objects.all()}
        self.assertEqual(len(punches), 2)
        owners = {row.owner for row in punches.values()}
        self.assertEqual(owners, {self.users['member'], self.users['manager']})
        self.assertEqual({row.due_date for row in punches.values()}, {self.today(10)})

    def test_goods_out_of_the_warehouse_are_asked_about_once(self):
        order = self.trade()
        self.assertIn('签收单拍给我', self.ship())
        line = order.lines.get()
        self.post('warehouse', f'purchases/{order.pk}/receive/', {'lines': [{'line': line.pk, 'quantity': '5'}]})
        self.post('warehouse', 'stocks/issue/', {'project': self.project.pk, 'stock': Stock.objects.get().pk, 'quantity': '5'})  # fmt: skip
        self.met('manager')
        shipping.cache.clear()
        self.watch(9)
        item = self.pending('manager', kind='ship')
        self.assertIn('最后一批', item.detail)
        self.press('manager', item)
        row = Delivery.objects.get()
        self.assertEqual((row.quantity, row.direct, row.shipped_date), (1, False, self.today()))


class SignedTests(Fixtures, TestCase):
    def paper(self, *, quantity='5', signer='李工', name=None, content=PNG, role='manager', text=''):
        line = {'code': self.item.code, 'name': name or self.item.name, 'specification': '', 'quantity': quantity, 'unit': ''}  # fmt: skip
        line['code'] = '' if name else line['code']
        answer = {'signer': signer, 'date': self.today().isoformat(), 'order': '', 'lines': [line]}
        return self.photo(role, answer, name='客户签收单.png', content=content, text=text)

    def test_photo_becomes_shipment_receipt_and_signature_at_once(self):
        order = self.trade()
        self.assertIn('签收单读好了', self.paper())
        item = self.pending('manager', kind='signed')
        self.assertIn('× 5', item.detail)
        self.assertFalse(Delivery.objects.exists() or StockMove.objects.exists() or Document.objects.exists())
        self.press('manager', item)
        row = Delivery.objects.get()
        self.assertEqual((row.direct, row.signed_by, row.accepted_date, row.quantity), (True, '李工', self.today(), 1))
        self.assertEqual(row.sign_document.category, 'delivery')
        order.refresh_from_db()
        self.assertEqual(order.status, 'received')
        self.assertEqual(sum(StockMove.objects.values_list('quantity', flat=True)), 0)

    def test_missing_signer_is_asked_and_part_of_the_goods_keeps_the_project_open(self):
        self.trade()
        self.paper(quantity='3', signer='')
        item = self.pending('manager', kind='signed')
        self.assertIn('还有货没发完', item.detail)
        self.press('manager', item, 'name')
        self.say('manager', '王工')
        row = Delivery.objects.get()
        self.assertEqual((row.signed_by, row.quantity), ('王工', 0))

    def test_unclear_or_unmatched_papers_register_nothing(self):
        self.trade()
        self.assertIn('对不上', self.paper(name='没有的东西'))
        self.assertIn('没读清', self.paper(quantity='?', content=PNG + b'1'))
        self.assertIn('没读清', self.paper(quantity='9', content=PNG + b'2'))
        self.assertFalse(ChatItem.objects.filter(kind='signed').exists() or Delivery.objects.exists())

    def test_two_projects_with_the_same_goods_are_not_guessed(self):
        self.trade()
        other = self.active_project()
        Project.objects.filter(pk=other.pk).update(project_type='trade', name='备件代购')
        self.purchase(other)
        self.assertIn('几个项目都对得上', self.paper())
        self.assertIn('签收单读好了', self.paper(content=PNG + b'1', text='备件代购的签收单'))
        self.assertEqual(self.pending('manager', kind='signed').payload['project'], other.pk)

    def test_card_is_void_after_the_goods_were_received_elsewhere(self):
        order = self.trade()
        self.paper()
        item = self.pending('manager', kind='signed')
        self.post('warehouse', f'purchases/{order.pk}/receive/', {'lines': [{'line': order.lines.get().pk, 'quantity': '1'}]})  # fmt: skip
        self.press('manager', item)
        self.assertFalse(Delivery.objects.exists())


class UndoAndBatchTests(Fixtures, TestCase):
    def shipped(self):
        self.equipment()
        arranged = {'reason': '急用', 'owner': self.users['manager'].pk, 'due_date': self.today(9).isoformat()}
        self.post('manager', f'projects/{self.project.pk}/ship/', {'quantity': 1, 'date': self.today().isoformat(), 'open_items': arranged})  # fmt: skip
        return Delivery.objects.get()

    def test_wrong_shipment_is_undone_after_a_reason(self):
        self.shipped()
        self.assertIn('核对', self.ask('manager', '自动装配线发货登错了，撤销'))
        item = self.pending('manager', kind='undo')
        self.assertTrue(Delivery.objects.exists())
        self.press('manager', item)
        self.assertIn('已撤销发货', self.say('manager', '台数登错'))
        self.assertFalse(Delivery.objects.exists())
        self.assertIn('没有登记过发货', self.ask('manager', '自动装配线发货登错了，撤销'))

    def test_acceptance_comes_first_and_questions_are_not_orders(self):
        delivery = self.shipped()
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': self.today().isoformat()})
        self.assertIn('先撤销验收', self.ask('manager', '自动装配线发货登错了，撤销'))
        Company.objects.update(ai_settings={})
        self.ask('manager', '发货登错了怎么撤销？')
        self.assertFalse(ChatItem.objects.filter(kind='undo').exists())
        self.assertIn('项目经理撤销', self.ask('hr_admin', '自动装配线验收登错了，撤销'))

    def test_undo_that_restarts_payment_terms_waits_for_the_general_manager(self):
        self.post('admin', 'procurement-rules/', {'boss_due_date': True})
        entry = Entry.objects.filter(kind='receivable', project=self.project).first() or Entry.objects.create(
            project=self.project, kind='receivable', title='尾款', amount=100, due_date=self.today(30)
        )
        Entry.objects.filter(pk=entry.pk).update(trigger='all_accepted', trigger_days=5, triggered_on=None)
        delivery = self.shipped()
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': self.today().isoformat()})
        self.ask('manager', '自动装配线验收登错了，撤销')
        self.press('manager', self.pending('manager', kind='undo'))
        self.assertIn('总经理', self.say('manager', '日期错'))
        delivery.refresh_from_db()
        self.assertIsNotNone(delivery.accepted_date)
        self.assertEqual(BossApproval.objects.get().status, 'pending')

    def test_everything_ready_is_approved_with_one_tap(self):
        first = self.purchase(self.project, '1', approve=False, over_bom_reason='备件')
        second = self.purchase(self.project, '2', approve=False, over_bom_reason='备件')
        BOMLine.objects.create(project=self.project, item=self.item, quantity=50)
        self.met('manager')
        self.watch(9)
        self.assertEqual(ChatItem.objects.filter(kind='purchase', status='open', user=self.users['manager']).count(), 2)
        self.assertIn('核对', self.ask('manager', '日常单据全部批准'))
        item = self.pending('manager', kind='batch')
        self.assertIn('2 张', item.title)
        PurchaseOrder.objects.get(pk=second.pk).lines.update(unit_price=999)
        PurchaseOrder.objects.filter(pk=second.pk).first().save()
        self.press('manager', item)
        item.refresh_from_db()
        self.assertIn('已批准 1 张', f'{self.bot.updated[-1]}{self.bot.said[-1]}')
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ('approved', 'submitted'))
        left = ChatItem.objects.get(kind='purchase', status='open', user=self.users['manager'])
        self.assertEqual(left.payload['id'], second.pk)
        self.assertIn('没有等你批', self.ask('member', '全部批准'))


class ReconcileChatTests(Fixtures, TestCase):
    def _bank(self, **kwargs):
        from apps.business.models import BankRecord

        defaults = {
            'date': self.today(),
            'account': '62220001',
            'reference': f'CHAT-{BankRecord.objects.count() + 1}',
            'counterparty': self.customer.name,
            'amount': '100.00',
            'reason': '货款',
            'created_by': self.users['finance'],
            'updated_by': self.users['finance'],
        }
        defaults.update(kwargs)
        return BankRecord.objects.create(**defaults)

    def test_invoice_link_by_message_and_button_only_updates_the_invoice(self):
        from apps.business.models import Invoice, Payment

        invoice = Invoice.objects.create(
            direction='output',
            invoice_number='WX-INV-001',
            invoice_date=self.today(),
            partner=self.customer,
            project=self.project,
            amount='300.00',
        )
        self.assertIn('财务', self.ask('warehouse', '匹配历史发票'))
        self.ask('finance', '匹配历史发票')
        card = self.pending('finance', kind='invoice_link')
        self.assertIn('WX-INV-001', card.detail)
        invoice.refresh_from_db()
        self.assertIsNone(invoice.sale_id)
        self.press('finance', card, 'ok')
        invoice.refresh_from_db()
        self.assertEqual(invoice.sale_id, self.project.sale.pk)
        self.assertFalse(Payment.objects.exists())

    def test_auto_match_bank_and_bills_via_chat_without_ai(self):
        from decimal import Decimal

        from apps.business.models import AcceptanceBill, BankMatch, Payment
        from apps.business.services import banking, bills

        Company.objects.update(ai_settings={})
        e1 = Entry.objects.create(
            project=self.project, kind='receivable', title='一期款', amount=Decimal('1200.00'), due_date=self.today(10)
        )
        e2 = Entry.objects.create(
            project=self.project, kind='receivable', title='二期款', amount=Decimal('1800.00'), due_date=self.today(20)
        )
        e_bill = Entry.objects.create(
            project=self.project, kind='receivable', title='票据款', amount=Decimal('950.00'), due_date=self.today(30)
        )
        bank_multi = self._bank(amount=Decimal('3000.00'), reason='合并回款')
        bank_fee = self._bank(counterparty='中国工商银行', amount=Decimal('-12.00'), reason='网银转账手续费')
        bill = AcceptanceBill.objects.create(
            bill_type=AcceptanceBill.BillType.BANK,
            direction=AcceptanceBill.Direction.IN,
            bill_no='539000000000000000000000009999',
            amount=Decimal('950.00'),
            trade_date=self.today(),
            counterparty=self.customer.name,
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )

        # 问句不当成办理指令，不出卡片
        reply_q = self.ask('finance', '怎么自动匹配银行流水？')
        self.assertIn('自动', reply_q)
        self.assertFalse(ChatItem.objects.filter(kind='reconcile').exists())

        # 非财务岗位被拒绝且不建卡片
        denied = self.ask('purchaser', '把确定的银行流水自动匹配了')
        self.assertIn('财务', denied)
        self.assertFalse(ChatItem.objects.filter(kind='reconcile').exists())

        # 财务直接说（不启用 AI 也能听懂）：发卡片前不入账
        self.assertIn('核对', self.ask('finance', '把确定的银行流水自动匹配了'))
        item = self.pending('finance', kind='reconcile')
        self.assertIn('2 笔', item.title)
        self.assertEqual(banking.remaining(bank_multi), Decimal('3000.00'))
        self.assertEqual(banking.remaining(bank_fee), Decimal('12.00'))

        # 点确认后真实入账并读回业务数据
        self.press('finance', item)
        self.assertIn('2 笔银行流水', f'{self.bot.updated[-1]}{self.bot.said[-1]}')
        self.assertEqual(banking.remaining(bank_multi), Decimal('0.00'))
        self.assertEqual(banking.remaining(bank_fee), Decimal('0.00'))
        self.assertEqual(Payment.objects.filter(entry=e1).count(), 1)
        self.assertEqual(Payment.objects.filter(entry=e2).count(), 1)
        self.assertTrue(BankMatch.objects.filter(bank=bank_fee, non_operating_kind='bank_fee').exists())

        # 承兑汇票自动匹配卡片
        self.assertIn('核对', self.ask('finance', '自动匹配承兑汇票'))
        bill_item = self.pending('finance', kind='reconcile')
        self.assertIn('1 笔', bill_item.title)
        self.press('finance', bill_item)
        self.assertEqual(bills.remaining(bill), Decimal('0.00'))
        self.assertEqual(Payment.objects.filter(entry=e_bill).count(), 1)

    def test_doubtful_or_changed_records_are_never_posted_by_chat_card(self):
        from decimal import Decimal

        from apps.business.services import banking
        from apps.business.services.chat import items

        Company.objects.update(ai_settings={})
        # 1) 仅有供应商账号不一致的疑点流水：不建卡片、不入账
        self.supplier.bank_account = '622299990001'
        self.supplier.save(update_fields=['bank_account'])
        po = self.purchase(self.project, price='100', qty='2', over_bom_reason='备件')
        self.post(
            'warehouse',
            f'purchases/{po.pk}/receive/',
            {'lines': [{'line': po.lines.get().pk, 'quantity': '2'}]},
        )
        rec = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': po.entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '200.00',
                'approved_amount': '200.00',
                'basis': '结算',
                'reason': '对账',
            },
            status=201,
        )
        self.post('finance', f'reconciliations/{rec["id"]}/confirm/', {'reason': '确认'})
        wrong_bank = self._bank(
            counterparty=self.supplier.name,
            amount=Decimal('-200.00'),
            reason='付供应商款',
            source={'counterparty_account': '622288889999'},
        )
        reply = self.ask('finance', '自动匹配银行流水')
        self.assertIn('存在疑点', reply)
        self.assertFalse(ChatItem.objects.filter(kind='reconcile').exists())
        self.assertEqual(banking.remaining(wrong_bank), Decimal('200.00'))

        # 2) 卡片发出后其中一笔被手工处理：卡片不再入账且 tidy() 自动收起
        e_ok = Entry.objects.create(
            project=self.project, kind='receivable', title='单笔款', amount=Decimal('500.00'), due_date=self.today(10)
        )
        b_ok = self._bank(amount=Decimal('500.00'), reason='单笔回款')
        b_fee = self._bank(counterparty='中国工商银行', amount=Decimal('-8.00'), reason='账户管理费')
        self.ask('finance', '自动匹配银行流水')
        card = self.pending('finance', kind='reconcile')
        self.post(
            'finance', f'bank-records/{b_ok.pk}/allocate/', {'entry': e_ok.pk, 'amount': '500.00', 'reason': '手工认领'}
        )
        self.press('finance', card)
        self.assertIn('状态已经变化', f'{self.bot.updated[-1]}{self.bot.said[-1]}')
        self.assertEqual(banking.remaining(b_fee), Decimal('8.00'))

        # 重新出卡后若作废原流水，tidy() 自动关闭失效卡片
        self.ask('finance', '自动匹配银行流水')
        card2 = self.pending('finance', kind='reconcile')
        self.post('finance', f'bank-records/{b_fee.pk}/void/', {'reason': '误录'})
        items.tidy(self.users['finance'])
        card2.refresh_from_db()
        self.assertEqual(card2.status, ChatItem.Status.CLOSED)

    def test_chat_joint_combo_and_ai_reconcile_skill_lifecycle(self):
        from decimal import Decimal
        from unittest.mock import patch

        from apps.business.models import AcceptanceBill, BankMatch, CompanyExpense, Payment
        from apps.business.services import banking, bills
        from apps.core import ai

        # 1) 联合结算（银行流水 + 承兑汇票）经小岗对话出卡片并确认核销
        Company.objects.update(ai_settings={})
        e_combo = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='联合结算款',
            amount=Decimal('5800.00'),
            due_date=self.today(10),
        )
        b_combo = self._bank(amount=Decimal('2800.00'), reason='现金部分')
        bl_combo = AcceptanceBill.objects.create(
            bill_type=AcceptanceBill.BillType.BANK,
            direction=AcceptanceBill.Direction.IN,
            bill_no='539000000000000000000000008801',
            amount=Decimal('3000.00'),
            trade_date=self.today(),
            counterparty=self.customer.name,
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        reply_combo = self.ask('finance', '自动匹配联合结算')
        self.assertIn('核对', reply_combo)
        combo_card = self.pending('finance', kind='reconcile')
        self.assertIn('联合结算', combo_card.detail)
        self.press('finance', combo_card)
        self.assertEqual(banking.remaining(b_combo), Decimal('0.00'))
        self.assertEqual(bills.remaining(bl_combo), Decimal('0.00'))
        self.assertEqual(
            sum((p.amount for p in Payment.objects.filter(entry=e_combo)), Decimal('0.00')), Decimal('5800.00')
        )

        # 2) AI 智能对账技能：未启用 AI、非财务、问句均安全拦下
        self.assertIn('财务', self.ask('purchaser', '用 AI 智能对账'))
        self.assertIn('自动', self.ask('finance', '怎么用 AI 智能对账？'))
        self.assertIn('尚未启用 AI', self.ask('finance', '用 AI 智能对账'))
        self.assertFalse(ChatItem.objects.filter(kind='ai_reconcile').exists())

        # 3) 启用 AI 后：1 条利息建议、1 条户名不符的费用和 1 条代付建议分开确认
        e_r1 = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='代付首款',
            amount=Decimal('2000.00'),
            due_date=self.today(10),
        )
        b_alias = self._bank(counterparty='李总个人代付', amount=Decimal('2000.00'), reason='代付客户首款')
        exp = CompanyExpense.objects.create(
            category=CompanyExpense.Category.OFFICE,
            title='软件年服务费',
            amount=Decimal('600.00'),
            date=self.today(),
            payee='云服务专户',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        b_exp = self._bank(counterparty='某云计算公司', amount=Decimal('-600.00'), reason='云主机服务费')
        interest = self._bank(counterparty='银行专户', amount=Decimal('37.13'), reason='存款收益')

        mocked_ai = [
            {
                'results': [
                    {
                        'item_key': f'bank:{b_exp.pk}',
                        'kind': 'company_expense',
                        'partner_id': None,
                        'allocations': [{'target_id': exp.pk, 'amount': '600.00'}],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '公司费用识别',
                        'reason': '云主机服务费对应软件年服务费 600 元',
                        'warnings': [],
                    },
                    {
                        'item_key': f'bank:{b_alias.pk}',
                        'kind': 'allocate',
                        'partner_id': self.customer.pk,
                        'allocations': [{'target_id': e_r1.pk, 'amount': '2000.00'}],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '代付识别',
                        'reason': '摘要写明代付客户首款',
                        'warnings': [],
                    },
                    {
                        'item_key': f'bank:{interest.pk}',
                        'kind': 'non_operating',
                        'non_operating_kind': 'interest',
                        'confidence': 'high',
                        'match_type': '存款收益',
                        'reason': '银行专户存款收益',
                        'warnings': [],
                    },
                ]
            }
        ]
        with (
            patch.object(
                ai, 'status', return_value={'ready': True, 'documents': False, 'name': '测试模型', 'document_name': ''}
            ),
            patch.object(ai, 'ask', return_value=mocked_ai),
        ):
            ai_reply = self.ask('finance', '用 AI 智能对账')
        self.assertIn('AI 智能对账建议', ai_reply)
        ai_card = self.pending('finance', kind='ai_reconcile')
        self.assertIn('仅确认 1 笔高置信无风险项', str(ai_card.buttons))
        self.assertIn('确认全部 3 笔 AI 建议', str(ai_card.buttons))
        self.assertIn('户名', ai_card.detail)
        self.assertEqual(banking.remaining(b_exp), Decimal('600.00'))
        self.assertEqual(banking.remaining(b_alias), Decimal('2000.00'))

        # 仅确认高置信无风险项，户名不同的费用和代付都不能随利息入账。
        self.press('finance', ai_card, 'ok_clean')
        self.assertEqual(banking.remaining(interest), Decimal('0.00'))
        self.assertEqual(banking.remaining(b_exp), Decimal('600.00'))
        self.assertFalse(BankMatch.objects.filter(bank=b_exp).exists())
        self.assertEqual(banking.remaining(b_alias), Decimal('2000.00'))
        # 复核后可以单独确认原费用，不产生第二笔费用。
        with (
            patch.object(
                ai, 'status', return_value={'ready': True, 'documents': False, 'name': '测试模型', 'document_name': ''}
            ),
            patch.object(ai, 'ask', return_value=[{'results': [mocked_ai[0]['results'][0]]}]),
        ):
            self.ask('finance', 'AI 匹配银行流水')
        review = self.pending('finance', kind='ai_reconcile')
        self.assertNotIn('ok_clean', str(review.buttons))
        self.assertIn('户名', review.detail)
        self.press('finance', review, 'ok')
        self.assertEqual(CompanyExpense.objects.filter(title=exp.title).count(), 1)
        self.assertEqual(banking.remaining(b_exp), Decimal('0.00'))
        self.assertTrue(BankMatch.objects.filter(bank=b_exp, company_expense=exp).exists())
        self.assertEqual(banking.remaining(b_alias), Decimal('2000.00'))

        # 4) 再次发起后若流水余额在点击前已变化，卡片自动作废不重复入账
        with (
            patch.object(
                ai, 'status', return_value={'ready': True, 'documents': False, 'name': '测试模型', 'document_name': ''}
            ),
            patch.object(ai, 'ask', return_value=[{'results': [mocked_ai[0]['results'][1]]}]),
        ):
            self.ask('finance', 'AI 匹配银行流水')
        ai_card2 = self.pending('finance', kind='ai_reconcile')
        self.post(
            'finance',
            f'bank-records/{b_alias.pk}/allocate/',
            {'entry': e_r1.pk, 'amount': '2000.00', 'reason': '人工先认领'},
        )
        self.press('finance', ai_card2, 'ok')
        self.assertIn('余额已经变化', f'{self.bot.updated[-1]}{self.bot.said[-1]}')
