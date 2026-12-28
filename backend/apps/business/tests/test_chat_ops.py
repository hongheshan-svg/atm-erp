"""企业微信第一期全功能增强回归：全审批卡片、高频业务闭环、全单据免 AI 直查、岗位定制首页与安全边界。"""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.business.models import (
    BOMLine,
    ChatItem,
    Delivery,
    PartnerBankChange,
    PriceAgreement,
    PurchaseLine,
    PurchaseOrder,
    SalesOrder,
    Stock,
    StockMove,
    Task,
)
from apps.business.services import (
    expenses,
    purchase_changes,
    purchase_reversals,
    supply,
)
from apps.business.services.chat import approvals, desk
from apps.core.models import Company

from .test_chat import ChatFixtures


class WeComPhase1OpsTests(ChatFixtures, TestCase):
    def setUp(self):
        super().setUp()
        # 证明确定性能力不依赖 AI 也能完整办理。
        Company.objects.update(ai_settings={})

    def _approved_po(self, *, qty='5', price='100', due_offset=3, pending_qty='0', rev_pending=False):
        po = PurchaseOrder.objects.create(
            code=f'PO{uuid.uuid4().hex[:6].upper()}',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            due_date=self.today() + timedelta(days=due_offset),
            order_date=self.today() - timedelta(days=1),
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        line = PurchaseLine.objects.create(
            purchase=po,
            item=self.item,
            quantity=Decimal(qty),
            unit_price=Decimal(price),
            pending_quantity=Decimal(pending_qty),
            revision_pending=rev_pending,
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        return po, line

    def test_role_based_home_and_quick_menu_keep_two_column_layout(self):
        for role_name, user in self.users.items():
            home = desk.home(user)
            quick = desk.quick(user)
            self.assertIn(len(home['button_list']), (2, 4), role_name)
            self.assertIn(len(quick['button_list']), (2, 4), role_name)
            self.assertTrue(any(b['key'] == 'quick' for b in home['button_list']))

        # 采购员点“岗位常用”看到催货与缺料入口，仓管看到隔离待检入口。
        buyer_quick = desk.quick(self.users['purchaser'])
        self.assertIn('待催货清单', [b['text'] for b in buyer_quick['button_list']])
        wh_quick = desk.quick(self.users['warehouse'])
        self.assertIn('隔离待检品', [b['text'] for b in wh_quick['button_list']])

    def test_employee_self_service_hr_and_approval_progress_without_ai(self):
        reply_hr = self.say('member', '我的假期')
        self.assertIn('我的假期与工资条', reply_hr)
        self.assertIn('年假', reply_hr)

        claim = expenses.create_claim(
            self.users['member'],
            str(uuid.uuid4()),
            {
                'category': 'travel',
                'expense_date': self.today().isoformat(),
                'amount': '88.00',
                'title': '客户现场打车',
                'project': self.project.pk,
                'submit': True,
            },
        )
        progress = self.say('member', '我的审批进度')
        self.assertIn('我的审批进度', progress)
        self.assertIn(claim['code'], progress)
        # 纯管理员审批进度看不到他人业务报销。
        admin_progress = self.say('admin', '我的审批进度')
        self.assertNotIn(claim['code'], admin_progress)

    def test_universal_document_stock_and_partner_lookup_respects_permissions(self):
        po, _ = self._approved_po(qty='6', price='200')
        Stock.objects.create(item=self.item, location='A-01', quantity=Decimal('12'), value=Decimal('2400'))

        # 经理查采购单能看到金额；仓库查采购单看不到金额。
        mgr_po = self.say('manager', po.code)
        self.assertIn(po.code, mgr_po)
        self.assertIn('采购总额', mgr_po)

        wh_po = self.say('warehouse', po.code)
        self.assertIn(po.code, wh_po)
        self.assertNotIn('采购总额', wh_po)

        # 仓库和工程师查库存看不到成本金额；普通成员不能查库存。
        wh_stock = self.say('warehouse', f'查库存 {self.item.name}')
        self.assertIn('A-01', wh_stock)
        self.assertIn('12', wh_stock)
        self.assertNotIn('2400', wh_stock)

        mem_stock = self.say('member', f'查库存 {self.item.name}')
        self.assertIn('仅对仓库', mem_stock)

        # 采购查供应商档案正常返回。
        sup_info = self.say('purchaser', f'查供应商 {self.supplier.name}')
        self.assertIn(self.supplier.name, sup_info)

        # 销售单直查按本人范围返回。
        sale = SalesOrder.objects.create(
            code='SO2026999',
            customer=self.customer,
            name='自动锁附机',
            equipment_quantity=1,
            status='quoted',
            quote_amount=Decimal('120000'),
            manager=self.users['sales_manager'],
            created_by=self.users['sales_manager'],
            updated_by=self.users['sales_manager'],
        )
        sale_info = self.say('sales_manager', sale.code)
        self.assertIn('自动锁附机', sale_info)
        self.assertIn('120000', sale_info)

    def test_missing_approval_cards_push_and_execute_with_admin_excluded(self):
        # 1) 采购修改申请审批：采购经理可批，纯管理员不收卡片。
        po_sub = PurchaseOrder.objects.create(
            code='POCHG01',
            project=self.project,
            supplier=self.supplier,
            status='submitted',
            due_date=self.today() + timedelta(days=5),
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        PurchaseLine.objects.create(
            purchase=po_sub,
            item=self.item,
            quantity=Decimal('2'),
            unit_price=Decimal('50'),
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        purchase_changes.request_change(self.users['purchaser'], str(uuid.uuid4()), po_sub.pk, {'reason': '数量有误'})

        approvals.ready(self.users['admin'], timezone.localtime())
        self.assertFalse(ChatItem.objects.filter(user=self.users['admin'], kind='pochange').exists())

        approvals.ready(self.users['manager'], timezone.localtime())
        chg_card = self.pending('manager', kind='pochange')
        self.press('manager', chg_card, 'ok')
        po_sub.refresh_from_db()
        self.assertEqual(po_sub.status, 'draft')

        # 2) BOM 换版改单确认：采购员按原价确认新图。
        po_rev, line_rev = self._approved_po(rev_pending=True)
        approvals.ready(self.users['purchaser'], timezone.localtime())
        rev_card = self.pending('purchaser', kind='bomrev')
        self.press('purchaser', rev_card, 'ok')
        line_rev.refresh_from_db()
        self.assertFalse(line_rev.revision_pending)

        # 3) 仓库隔离待检品判定：合格入库。
        po_q, line_q = self._approved_po(qty='4', pending_qty='4')
        approvals.ready(self.users['warehouse'], timezone.localtime())
        q_card = self.pending('warehouse', kind='quarantine')
        self.press('warehouse', q_card, 'ok')
        line_q.refresh_from_db()
        self.assertEqual(line_q.pending_quantity, Decimal('0'))
        self.assertEqual(line_q.received_quantity, Decimal('4'))

        # 4) 供应商收款账号变动电话核实：另一位财务回复核实记录生效，登记人自己和纯管理员收不到。
        fin2 = get_user_model().objects.create_user(
            username='fin2',
            password='x',
            role='finance',
            display_name='第二财务',
            wecom_userid='wx-fin2',
            is_active=True,
        )
        self.users['fin2'] = fin2
        PartnerBankChange.objects.create(
            partner=self.supplier,
            old_bank_name=self.supplier.bank_name,
            old_bank_account=self.supplier.bank_account,
            new_bank_name='招商银行',
            new_bank_account='622588889999',
            contact='李会计',
            phone='13800138000',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        approvals.ready(self.users['finance'], timezone.localtime())
        approvals.ready(self.users['admin'], timezone.localtime())
        self.assertFalse(ChatItem.objects.filter(user=self.users['finance'], kind='bankverify').exists())
        self.assertFalse(ChatItem.objects.filter(user=self.users['admin'], kind='bankverify').exists())

        approvals.ready(fin2, timezone.localtime())
        bv_card = self.pending('fin2', kind='bankverify')
        self.press('fin2', bv_card, 'ok')
        self.say('fin2', '已致电李会计核实尾号9999无误')
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.bank_account, '622588889999')

    def test_text_receive_transfer_cancel_remainder_expedite_and_shortage(self):
        # 1) 仓库文字收货 + 过期卡片拦截。
        po, line = self._approved_po(qty='5', due_offset=-2)
        reply = self.say('warehouse', f'{po.code} 到货 3 个 放 A-02')
        self.assertIn('确认', reply)
        card = self.pending('warehouse', kind='textrecv')
        self.press('warehouse', card, 'ok')
        line.refresh_from_db()
        self.assertEqual(line.received_quantity, Decimal('3'))
        self.assertEqual(Stock.objects.get(item=self.item, location='A-02').quantity, Decimal('3'))

        # 2) 仓库库位调拨：把 A-02 的 2 个调拨到 B-01，以及余额不足时旧卡片失效。
        self.say('warehouse', f'把 A-02 的 2 个 {self.item.name} 调拨到 B-01')
        t_card = self.pending('warehouse', kind='transfer')
        # 卡片发出后库存减少导致不足时，卡片自动失效不落账。
        Stock.objects.filter(item=self.item, location='A-02').update(quantity=Decimal('1'))
        self.press('warehouse', t_card, 'ok')
        self.assertFalse(Stock.objects.filter(location='B-01').exists())

        Stock.objects.filter(item=self.item, location='A-02').update(quantity=Decimal('3'))
        self.say('warehouse', f'把 A-02 的 2 个 {self.item.name} 调拨到 B-01')
        t_card2 = self.pending('warehouse', kind='transfer')
        self.press('warehouse', t_card2, 'ok')
        self.assertEqual(Stock.objects.get(item=self.item, location='B-01').quantity, Decimal('2'))

        # 3) 采购催货清单与单家催货话术。
        exp = self.say('purchaser', '催货')
        self.assertIn(self.supplier.name, exp)
        self.assertIn(po.code, exp)

        # 4) 取消采购未收余量（问句不触发写操作，确认后需写原因）。
        q_reply = self.say('purchaser', f'怎么取消 {po.code} 未收余量？')
        self.assertFalse(ChatItem.objects.filter(user=self.users['purchaser'], kind='cancelrem').exists())
        self.assertTrue(q_reply)

        self.say('purchaser', f'取消 {po.code} 未收余量')
        c_card = self.pending('purchaser', kind='cancelrem')
        self.press('purchaser', c_card, 'ok')
        self.say('purchaser', '剩余2个不再需要')
        line.refresh_from_db()
        self.assertEqual(line.cancelled_quantity, Decimal('2'))

        # 5) 按项目缺料直查 + 协议价一键建采购草稿。
        BOMLine.objects.create(
            project=self.project,
            item=self.item,
            quantity=Decimal('10'),
            required_date=self.today() + timedelta(days=5),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        PriceAgreement.objects.create(
            supplier=self.supplier,
            item=self.item,
            unit_price=Decimal('95.00'),
            valid_from=self.today() - timedelta(days=10),
            valid_to=self.today() + timedelta(days=30),
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        shortage_reply = self.say('purchaser', f'{self.project.name} 缺料下单')
        self.assertIn('采购草稿卡片', shortage_reply)
        b_card = self.pending('purchaser', kind='buyshort')
        before_count = PurchaseOrder.objects.count()
        self.press('purchaser', b_card, 'ok')
        self.assertEqual(PurchaseOrder.objects.count(), before_count + 1)

    def test_project_accept_service_start_task_and_close_via_wecom(self):
        # 1) 开始任务（由有确认权限的主管/项目经理登记）。
        task = self.task('气路安装', role='member')
        self.say('manager', '开始气路安装')
        st_card = self.pending('manager', kind='starttask')
        self.press('manager', st_card, 'ok')
        task.refresh_from_db()
        self.assertEqual(task.started_date, self.today())

        # 2) 客户终验收与售后报修（普通成员不能办理终验收）。
        self.project.status = 'delivering'
        self.project.save()
        delivery = Delivery.objects.create(
            code='DL2026001',
            project=self.project,
            quantity=1,
            shipped_date=self.today() - timedelta(days=2),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        Task.objects.create(
            project=self.project,
            delivery=delivery,
            kind='install',
            title='现场安装',
            assignee=self.users['member'],
            status='done',
            completed_date=self.today() - timedelta(days=1),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        mem_acc = self.say('member', f'{self.project.name} 验收通过')
        self.assertIn('项目经理', mem_acc)
        self.assertFalse(ChatItem.objects.filter(kind='accept').exists())

        self.say('manager', f'{self.project.name} 验收通过')
        acc_card = self.pending('manager', kind='accept')
        self.press('manager', acc_card, 'ok')
        delivery.refresh_from_db()
        self.assertEqual(delivery.accepted_date, self.today())

        # 3) 登记保内售后。
        self.say('manager', f'{self.project.name} 客户报修：光电开关误触发')
        svc_card = self.pending('manager', kind='service')
        self.press('manager', svc_card, 'ok')
        self.assertTrue(Task.objects.filter(project=self.project, kind='service', title__contains='光电开关').exists())

    def test_reversal_request_approval_card(self):
        po, line = self._approved_po(qty='2')
        supply.receive(
            self.users['warehouse'],
            str(uuid.uuid4()),
            po.pk,
            {'location': '主仓', 'new_location': True, 'lines': [{'line': line.pk, 'quantity': '2'}]},
        )
        move = StockMove.objects.get(kind='receipt', purchase_line=line)
        purchase_reversals.request_reversal(
            self.users['warehouse'],
            str(uuid.uuid4()),
            po.pk,
            {'kind': 'receipt', 'receipts': [move.pk], 'reason': '收错批次'},
        )
        approvals.ready(self.users['manager'], timezone.localtime())
        rev_card = self.pending('manager', kind='poreversal')
        self.press('manager', rev_card, 'ok')
        line.refresh_from_db()
        self.assertEqual(line.received_quantity, Decimal('0'))
