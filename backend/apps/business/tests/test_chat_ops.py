"""企业微信第一期全功能增强回归：全审批卡片、高频业务闭环、全单据免 AI 直查、岗位定制首页与安全边界。"""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase
from django.utils import timezone

from apps.business.models import (
    AcceptanceBill,
    BankMatch,
    BankRecord,
    BOMLine,
    ChatItem,
    Delivery,
    Document,
    Entry,
    Item,
    Partner,
    PartnerBankChange,
    Payment,
    PriceAgreement,
    Project,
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
from apps.business.services.chat import approvals, desk, items, outgoing, reports
from apps.core.models import Company

from .test_chat import ChatFixtures
from .test_commercial_chain import SUPPLIER_DETAILS


class WeComPhase1OpsTests(ChatFixtures, TestCase):
    def setUp(self):
        super().setUp()
        # 证明确定性能力不依赖 AI 也能完整办理。
        Company.objects.update(ai_settings={})

    def _approved_po(self, *, qty='5', price='100', due_offset=3, pending_qty='0', rev_pending=False):
        po = PurchaseOrder.objects.create(
            code=f'PO2026{uuid.uuid4().hex[:4].upper()}',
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

    def test_po_evidence_across_projects_never_books_or_leaks(self):
        first, _ = self._approved_po()
        second = self.order(self.active_project(), code='PO20260002')
        PurchaseOrder.objects.filter(pk__in=[first.pk, second.pk]).update(source_po='PO20260001')
        entry = Entry.objects.create(
            project=self.project,
            purchase=first,
            kind='payable',
            title='测试采购款',
            amount=Decimal('500.00'),
            due_date=self.today(),
        )
        bank = BankRecord.objects.create(
            date=self.today(),
            account='622200010001',
            reference='TEST-1',
            counterparty=self.supplier.name,
            amount=Decimal('-500.00'),
            reason='货款',
        )
        query = '核对付款 PO20260001 PO20260002 PO999999'
        reply = self.say('finance', query)
        self.assertIn(first.code, reply)
        self.assertIn(second.code, reply)
        self.assertIn(f'#{bank.pk}', reply)
        self.assertIn('未找到或不可见 PO999999', reply)
        self.assertIn('勿重复付款', reply)
        self.assertIn(first.code, self.say('finance', '付款风险'))
        Entry.objects.create(
            project=second.project,
            purchase=second,
            kind='payable',
            title='另一笔同额款',
            amount=Decimal('500.00'),
            due_date=self.today(),
        )
        finance = self.users['finance']
        page = desk.navigate(finance, '', 'payment_risks')
        self.assertIn(first.code, page['sub_title_text'])
        self.assertIn('勿重复付款', page['sub_title_text'])
        following = next(b['key'] for b in page['button_list'] if b['text'] == '下一页')
        self.assertIn(second.code, desk.navigate(finance, '', following)['sub_title_text'])
        self.assertNotIn(second.code, str(desk.navigate(self.users['warehouse'], '', following)))
        self.assertIn('无权', self.say('warehouse', query))
        trace = self.say('warehouse', '联查 PO20260001')
        self.assertIn('未关联 BOM', trace)
        self.assertNotIn('500.00', trace)
        self.assertNotIn('同额', trace)
        self.assertNotIn(first.code, self.say('member', '联查 PO20260001'))
        Project.objects.filter(pk=second.project_id).update(manager=self.users['general_manager'])
        second.project.members.remove(self.users['manager'])
        scoped = self.say('manager', '联查 PO20260001')
        self.assertIn(first.code, scoped)
        self.assertNotIn(second.code, scoped)
        self.assertFalse(Payment.objects.filter(entry=entry).exists())
        self.assertFalse(BankMatch.objects.exists())

    def test_project_risk_cards_refresh_and_obey_scope(self):
        from datetime import datetime
        from unittest.mock import patch

        from apps.business.services.chat import briefing

        manager = self.users['manager']
        Project.objects.filter(pk=self.project.pk).update(manager=manager, code='A2612', due_date=self.today(-1))
        self.shortage(self.project)
        self.task('现场整改', role='member', kind='service')
        Delivery.objects.create(
            code='DL-TEST', project=self.project, quantity=1, shipped_date=self.today(-50), warranty_until=self.today(6)
        )
        result = self.say('manager', 'A2612 项目体检')
        for term in ['缺料', '交期', '售后', '质保']:
            self.assertIn(term, result)
        self.assertNotIn('A2612', self.say('manager', 'A261 项目体检'))
        self.assertIn('无权', self.say('member', 'A2612 项目体检'))
        self.assertIn('风险检查', str(desk.quick(manager)))
        self.assertIn('A2612', str(desk.navigate(manager, '', 'project_risks')))
        self.assertNotIn('A2612', str(desk.navigate(self.users['member'], '', 'project_risks')))
        self.enable('project', 'manager')
        now = datetime(2026, 12, 21, 10)
        with patch('apps.business.services.chat.briefing.timezone.localdate', return_value=now.date()):
            briefing.ready(manager, now)
            briefing.ready(manager, now)
            notice = self.pending('manager', kind='project_risk')
            self.assertTrue(items.current(notice))
            Project.objects.filter(pk=self.project.pk).update(manager=self.users['general_manager'])
            self.project.members.remove(manager)
            self.assertNotIn('A2612', self.say('manager', '项目风险'))
            self.assertFalse(items.current(notice))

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
        created_po = PurchaseOrder.objects.order_by('-pk').first()
        self.assertNotIn('[合单', created_po.note)

        # 5b) 同型号存在多家历史供应商（无唯一协议价）时，企业微信缺料下单不自动归为一家。
        multi_item = Item.objects.create(code='M-MULTI-SUP', name='快插接头', part_type='standard', unit='PCS')
        sup2 = Partner.objects.create(code='SUP-CHAT-2', name='守信自动化', kind='supplier')
        other_proj = self.active_project()
        for idx, (sup, price) in enumerate(((self.supplier, Decimal('2.00')), (sup2, Decimal('3.30'))), 1):
            po_hist = PurchaseOrder.objects.create(
                code=f'PO-MULTI-{idx}',
                project=other_proj,
                supplier=sup,
                status='received',
                order_date=self.today() - timedelta(days=idx),
                due_date=self.today(),
            )
            PurchaseLine.objects.create(purchase=po_hist, item=multi_item, quantity=Decimal('10'), unit_price=price)
        BOMLine.objects.create(
            project=self.project,
            item=multi_item,
            quantity=Decimal('50'),
            required_date=self.today() + timedelta(days=5),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        multi_reply = self.say('purchaser', f'{self.project.name} 缺料下单')
        self.assertIn('多家历史供应商', multi_reply)
        self.assertFalse(ChatItem.objects.filter(user=self.users['purchaser'], kind='buyshort', status='open').exists())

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

    def test_phase2_finance_receive_expense_bank_claim_and_ar_queries(self):
        entry = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='进度款',
            amount=Decimal('100000.00'),
            due_date=self.today(),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        sale = SalesOrder.objects.filter(project=self.project).first()
        if sale:
            sale.contract_amount = Decimal('100000.00')
            sale.manager = self.users['sales_manager']
            sale.save()
        else:
            SalesOrder.objects.create(
                code='SO2026P2A',
                customer=self.customer,
                project=self.project,
                name='装配线',
                equipment_quantity=1,
                status='signed',
                contract_amount=Decimal('100000.00'),
                contract_date=self.today(),
                manager=self.users['sales_manager'],
                created_by=self.users['sales_manager'],
                updated_by=self.users['sales_manager'],
            )

        # 1) 非财务不能登记收款；问句不触发写操作。
        self.assertIn('财务', self.say('member', f'登记 {self.project.name} 收款 20000 元'))
        self.assertFalse(ChatItem.objects.filter(kind='recvpay').exists())

        # 2) 财务登记客户收款 30000 元。
        self.say('finance', f'登记 {self.project.name} 收款 30000 元')
        pay_card = self.pending('finance', kind='recvpay')
        self.press('finance', pay_card, 'ok')
        self.assertEqual(Payment.objects.filter(entry=entry).count(), 1)
        self.assertEqual(Payment.objects.get(entry=entry).amount, Decimal('30000.00'))

        # 3) 财务登记项目费用（只挂未付款应付，不直接打款）。
        self.say('finance', f'登记 {self.project.name} 运费 800 元')
        exp_card = self.pending('finance', kind='projexp')
        self.press('finance', exp_card, 'ok')
        exp_entry = Entry.objects.get(project=self.project, kind='expense')
        self.assertEqual(exp_entry.amount, Decimal('800.00'))
        self.assertFalse(Payment.objects.filter(entry=exp_entry).exists())

        # 4) 未核销银行流水/承兑直查 + 单笔到账认领。
        bank = BankRecord.objects.create(
            account='基本户',
            date=self.today(),
            amount=Decimal('25000.00'),
            counterparty=self.customer.name,
            reference='REF2026001',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        AcceptanceBill.objects.create(
            bill_type='bank_acceptance',
            direction='in',
            bill_no='BILL2026001',
            amount=Decimal('15000.00'),
            trade_date=self.today(),
            maturity_date=self.today() + timedelta(days=90),
            counterparty=self.customer.name,
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        self.assertIn('25000.00', self.say('finance', '查未匹配银行流水'))
        self.assertIn('BILL2026001', self.say('finance', '查未核销承兑'))

        self.say('finance', f'把 25000 的到账认领到 {self.project.name}')
        claim_card = self.pending('finance', kind='bankclaim')
        self.press('finance', claim_card, 'ok')
        self.assertTrue(BankMatch.objects.filter(bank=bank, amount=Decimal('25000.00')).exists())

        # 5) 欠款与项目回款直查（剩余 45000）。
        ar = self.say('finance', '查客户欠款')
        self.assertIn('45000.00', ar)

    def test_phase2_sales_create_delay_and_direct_file_delivery(self):
        # 1) 销售新建商机/报价单；普通成员无权建单。
        self.assertIn('销售', self.say('member', f'新建销售 {self.customer.name} 视觉检测设备 2 台'))
        self.say('sales_manager', f'新建销售 {self.customer.name} 视觉检测设备 2 台 报价 35 万')
        sale_card = self.pending('sales_manager', kind='newsale')
        self.press('sales_manager', sale_card, 'ok')
        created = SalesOrder.objects.get(name='视觉检测设备')
        self.assertEqual(
            (created.equipment_quantity, created.status, created.quote_amount), (2, 'quoted', Decimal('350000.00'))
        )
        self.assertIn('视觉检测设备', self.say('sales_manager', '我的销售单'))

        # 2) 销售调整已签合同交期（客户原因）。
        signed = SalesOrder.objects.filter(project=self.project).first()
        if signed:
            signed.status = 'signed'
            signed.manager = self.users['sales_manager']
            signed.due_date = self.today() + timedelta(days=30)
            signed.save()
        else:
            signed = SalesOrder.objects.create(
                code='SO2026D01',
                customer=self.customer,
                project=self.project,
                name='测试机',
                equipment_quantity=1,
                status='signed',
                contract_amount=Decimal('50000.00'),
                contract_date=self.today(),
                due_date=self.today() + timedelta(days=30),
                manager=self.users['sales_manager'],
                created_by=self.users['sales_manager'],
                updated_by=self.users['sales_manager'],
            )
        new_due = (self.today() + timedelta(days=45)).isoformat()
        self.say('sales_manager', f'{signed.code} 合同交期改到 {new_due}')
        due_card = self.pending('sales_manager', kind='saledue')
        self.press('sales_manager', due_card, 'ok')
        self.say('sales_manager', '客户产线改造顺延')
        signed.refresh_from_db()
        self.assertEqual(signed.due_date.isoformat(), new_due)

        # 3) 企微直接回传业务文件：BOM 表 XLSX、图纸包 ZIP、客户对账表 XLSX。
        BOMLine.objects.create(
            project=self.project,
            item=self.item,
            quantity=Decimal('4'),
            required_date=self.today() + timedelta(days=10),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        self.bot.files.clear()
        self.say('manager', f'导出 {self.project.name} BOM 表')
        self.assertTrue(
            any(name.endswith('.xlsx') and content.startswith(b'PK') for _, name, content in self.bot.files)
        )

        po, _ = self._approved_po(qty='2')
        doc = Document.objects.create(
            item=self.item,
            category='drawing',
            original_name='part-001.pdf',
            sha256='a' * 64,
            size=16,
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        doc.file.save('part-001.pdf', ContentFile(b'%PDF-1.4 dummy!!'))
        self.bot.files.clear()
        self.say('purchaser', f'{po.code} 图纸包')
        self.assertTrue(any(name.endswith('.zip') and content.startswith(b'PK') for _, name, content in self.bot.files))

        self.bot.files.clear()
        self.say('finance', f'导出 {self.customer.name} 对账单')
        self.assertTrue(
            any(name.endswith('.xlsx') and content.startswith(b'PK') for _, name, content in self.bot.files)
        )
        # 普通成员不能导出客户对账单。
        self.bot.files.clear()
        self.assertIn('没有', self.say('member', f'导出 {self.customer.name} 对账单'))
        self.assertEqual(self.bot.files, [])

    def test_phase3_multiturn_slots_card_revision_and_masterdata_bom(self):
        # 1) 多轮槽位追问：新增物料缺规格 -> 追问 -> 回复规格 -> 确认建档；以及中途回复“取消”放弃。
        ask_reply = self.say('manager', '新增物料 直线导轨模组')
        self.assertIn('规格', ask_reply)
        self.assertTrue(ChatItem.objects.filter(user=self.users['manager'], kind='slot', status='open').exists())
        confirm_reply = self.say('manager', 'HGR20-800MM')
        self.assertIn('确认', confirm_reply)
        item_card = self.pending('manager', kind='newitem')
        self.press('manager', item_card, 'ok')
        created_item = Item.objects.get(name='直线导轨模组')
        self.assertEqual(created_item.specification, 'HGR20-800MM')

        self.say('manager', '新增物料 临时测试件')
        cancel_reply = self.say('manager', '取消')
        self.assertIn('先不办', cancel_reply)
        self.assertFalse(Item.objects.filter(name='临时测试件').exists())

        # 2) 修改物料安全库存 & 修改往来单位联系人/账期。
        self.say('manager', f'把物料 {created_item.code} 的安全库存改成 15')
        self.press('manager', self.pending('manager', kind='edititem'), 'ok')
        created_item.refresh_from_db()
        self.assertEqual(created_item.safety_stock, Decimal('15'))

        request = f'把 {self.supplier.name} 的联系人改成 赵工 13900139000'
        self.assertIn('邮箱', self.say('purchaser', request))
        self.supplier.refresh_from_db()
        self.assertNotEqual(self.supplier.contact, '赵工')
        self.supplier.email = SUPPLIER_DETAILS['email']
        self.supplier.tax_id = SUPPLIER_DETAILS['tax_id']
        self.supplier.save()
        self.say('purchaser', request)
        self.press('purchaser', self.pending('purchaser', kind='editpartner'), 'ok')
        self.supplier.refresh_from_db()
        self.assertEqual((self.supplier.contact, self.supplier.phone), ('赵工', '13900139000'))

        # 3) BOM 单行加料 + 确认前口语微调修正（“数量改成 6”自动作废旧卡、重出新卡）。
        self.say('manager', f'给 {self.project.name} BOM 加 4 个 {self.item.name}')
        old_bom_card = self.pending('manager', kind='bomrevise')
        rev_reply = self.say('manager', '数量改成 6')
        self.assertIn('6', rev_reply)
        old_bom_card.refresh_from_db()
        self.assertEqual(old_bom_card.status, ChatItem.Status.CLOSED)
        new_bom_card = self.pending('manager', kind='bomrevise')
        self.press('manager', new_bom_card, 'ok')
        self.assertEqual(BOMLine.objects.get(project=self.project, item=self.item).quantity, Decimal('6'))

    def test_phase3_tasks_po_amend_note_end_to_end_requests_and_reopen(self):
        # 1) 任务改期（支持口语微调日期）与换执行人。
        task = self.task('机械调试', role='member', days=5)
        d1 = (self.today() + timedelta(days=10)).isoformat()
        d2 = (self.today() + timedelta(days=12)).isoformat()
        self.say('manager', f'把 机械调试 任务改到 {d1}')
        self.say('manager', f'日期改成 {d2}')
        self.press('manager', self.pending('manager', kind='taskresched'), 'ok')
        task.refresh_from_db()
        self.assertEqual(task.due_date.isoformat(), d2)

        self.say('manager', f'把 机械调试 任务转给 {self.users["manager"].username}')
        self.press('manager', self.pending('manager', kind='taskassign'), 'ok')
        task.refresh_from_db()
        self.assertEqual(task.assignee_id, self.users['manager'].pk)

        # 2) 采购批准后降价改单 & 补充说明。
        po, line = self._approved_po(qty='2', price='100')
        self.say('purchaser', f'{po.code} 的 {self.item.name} 单价改成 85，供应商让利')
        self.press('purchaser', self.pending('purchaser', kind='poamend'), 'ok')
        line.refresh_from_db()
        self.assertEqual(line.unit_price, Decimal('85'))

        self.say('purchaser', f'给 {po.code} 补充说明：附带材质证明')
        self.press('purchaser', self.pending('purchaser', kind='ponote'), 'ok')
        po.refresh_from_db()
        self.assertEqual(po.note, '附带材质证明')

        # 3) 端到端企微闭环：采购提修改申请 -> 经理收第一期审批卡 -> 同意退回草稿。
        po_sub = PurchaseOrder.objects.create(
            code='POE2E01',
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
        self.say('purchaser', f'{po_sub.code} 申请修改，数量填错')
        self.press('purchaser', self.pending('purchaser', kind='reqchg'), 'ok')
        approvals.ready(self.users['manager'], timezone.localtime())
        self.press('manager', self.pending('manager', kind='pochange'), 'ok')
        po_sub.refresh_from_db()
        self.assertEqual(po_sub.status, 'draft')

        # 4) 端到端企微闭环：仓库文字收货 -> 仓库提反审申请 -> 经理审批冲回。
        supply.receive(
            self.users['warehouse'],
            str(uuid.uuid4()),
            po.pk,
            {'location': '主仓', 'new_location': True, 'lines': [{'line': line.pk, 'quantity': '2'}]},
        )
        self.say('warehouse', f'{po.code} 申请反审入库，收错数量')
        self.press('warehouse', self.pending('warehouse', kind='reqrev'), 'ok')
        approvals.ready(self.users['manager'], timezone.localtime())
        self.press('manager', self.pending('manager', kind='poreversal'), 'ok')
        line.refresh_from_db()
        self.assertEqual(line.received_quantity, Decimal('0'))

        # 5) 重新打开已结项项目。
        Project.objects.filter(pk=self.project.pk).update(status='closed')
        self.project.refresh_from_db()
        self.say('manager', f'重新打开 {self.project.name}，补登质保费用')
        self.press('manager', self.pending('manager', kind='reopenproj'), 'ok')
        self.project.refresh_from_db()
        self.assertNotEqual(self.project.status, 'closed')

    def test_wecom_cards_and_markdown_layout_highlight_key_facts(self):
        # 1) 长详情采购审批卡：提取顶部徽标（有预警自动变红）、对齐键值列、告警置顶摘要，且正文走原生 Markdown。
        po_sub = PurchaseOrder.objects.create(
            code='POLAY01',
            project=self.project,
            supplier=self.supplier,
            status='submitted',
            due_date=self.today() + timedelta(days=3),
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        for idx in range(6):
            PurchaseLine.objects.create(
                purchase=po_sub,
                item=self.item,
                quantity=Decimal('2'),
                unit_price=Decimal('1000'),
                created_by=self.users['purchaser'],
                updated_by=self.users['purchaser'],
            )
        detail = (
            '注意：超出 BOM 预算 20%\n'
            '当前节点：采购经理审批\n'
            f'项目：{self.project.code} {self.project.name}\n'
            f'供应商：{self.supplier.name}\n'
            '申请人：采购员\n'
            f'交期：{po_sub.due_date}\n'
            '**采购明细（6 行）**\n' + '\n'.join(f'• 物料 {i} 规格型号-很长很长 × 2，单价 1000' for i in range(6))
        )
        item = items.offer(
            self.users['manager'],
            'purchase',
            f'purchase:{po_sub.pk}:layout',
            f'采购待批：{po_sub.code} · ¥12,000.00',
            detail,
            buttons=[['ok', '批准', 1], ['no', '退回', 2]],
            payload={'id': po_sub.pk, 'at': po_sub.updated_at.isoformat()},
            link=f'/purchases/{po_sub.pk}',
        )
        card = items.card(item)
        self.assertEqual(card['source']['desc_color'], 2)
        self.assertIn('采购审批', card['source']['desc'])
        kv = {row['keyname']: row['value'] for row in card['horizontal_content_list']}
        self.assertEqual(kv['当前节点'], '采购经理审批')
        self.assertEqual(kv['供应商'], self.supplier.name)
        self.assertIn('⚠️ 注意：超出 BOM 预算 20%', card['sub_title_text'])
        self.assertIn('完整明细见上方消息', card['sub_title_text'])
        self.assertLessEqual(len(card['sub_title_text']), items.SHORT)

        # 2) 已处理卡片区分成功与退回样式。
        done_ok = items.finished_card(item, '已批准采购单。')
        self.assertEqual(done_ok['source'], {'desc': '已处理', 'desc_color': 0})
        self.assertTrue(done_ok['sub_title_text'].startswith('✅ '))
        done_no = items.finished_card(item, '已退回采购单。')
        self.assertEqual(done_no['source'], {'desc': '已退回', 'desc_color': 2})
        self.assertTrue(done_no['sub_title_text'].startswith('❌ '))

        # 3) 企业微信伴随正文使用原生 Markdown 层次与告警高亮，短单行回复不受干扰。
        md = items.format_wecom_markdown(detail, title=item.title)
        self.assertTrue(md.startswith(f'### {item.title}'))
        self.assertIn('> <font color="warning">⚠️ 注意：超出 BOM 预算 20%</font>', md)
        self.assertIn('**当前节点**：<font color="info">采购经理审批</font>', md)
        self.assertEqual(items.format_wecom_markdown('已处理'), '已处理')
        url = '[核对](https://erp.example/erp/purchases/58?tab=1)'
        long = f'采购单：PO26091904，金额：1,234.56 元。风险提醒：逾期 3 天。下一步：请核对。{url}'
        formatted = items.format_wecom_markdown(long)
        self.assertGreaterEqual(formatted.count('\n'), 4)
        self.assertIn('1,234.56', formatted)
        self.assertIn('PO26091904', formatted)
        self.assertIn(url, formatted)
        self.assertIn('warning', formatted)

        # 4) 首页/待办卡片具备来源徽标与对齐岗位/待办字段。
        home = desk.home(self.users['manager'])
        self.assertEqual(home['source']['desc'], 'ERP 工作台助手')
        self.assertEqual(home['source']['desc_color'], 2)
        home_kv = {row['keyname']: row['value'] for row in home['horizontal_content_list']}
        self.assertIn('待办事项', home_kv)

        # 5) 经营日报分组清晰且不污染网页端（无原始 <font> 标签）。
        title, body = reports.build(self.users['general_manager'], 'daily', self.today())
        self.assertIn('经营日报', title)
        self.assertIn('**📊 经营与资金**', body)
        self.assertIn('**🚀 交付与执行**', body)
        self.assertIn('**📌 当前状态与风险**', body)
        self.assertNotIn('<font', body)

        # 6) 主动推送长卡片正文走格式化 Markdown。
        outgoing.flush(self.bot, self.users['manager'])
        self.assertTrue(any(msg.startswith(f'### {item.title}') for msg in self.bot.said))
