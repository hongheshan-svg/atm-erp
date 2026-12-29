"""快递与物流费全链路测试：采购登记/批量导入 -> 采购经理复核 -> 财务合并付款核销银行流水（项目费用 + 公司公共费用，不重复计成本）。"""

from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.business.models import BankMatch, BankRecord, ChatItem, CompanyExpense, Entry, LogisticsExpense, Payment
from apps.business.services import approval_progress, banking, finance
from apps.business.services.chat import approvals as chat_approvals

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today

PATH = 'logistics-expenses/'


class LogisticsExpenseTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.enterContext(freeze_today())
        self.setup_business()
        self.project = self.active_project()
        self.month = str(timezone.localdate())[:7]

    def test_full_loop_project_and_public_logistics_with_single_bank_payout(self):
        # 1) 财务、仓管不能登记快递费；采购员登记进入 pm_review（未进项目成本/公司费用）。
        payload = {
            'kind': 'courier',
            'ship_date': TODAY,
            'carrier': '顺丰速运',
            'waybill_no': 'SF-001',
            'project': self.project.pk,
            'amount': '38.50',
            'description': '寄送伺服电机样品',
        }
        for bad_role in ('finance', 'warehouse', 'member'):
            self.post(bad_role, PATH, payload, status=403)

        rec_proj = self.post('purchaser', PATH, payload, status=201)
        self.assertEqual(rec_proj['status'], 'pm_review')
        self.assertIsNone(rec_proj['entry'])
        # 重复承运商+运单号拦截防重。
        self.post('purchaser', PATH, payload, status=409)
        # 留空项目归为公司公共快递费。
        rec_pub = self.post(
            'purchaser',
            PATH,
            {
                'kind': 'freight',
                'ship_date': TODAY,
                'carrier': '顺丰速运',
                'waybill_no': 'SF-002',
                'amount': '61.50',
                'description': '公司公共展品寄送',
            },
            status=201,
        )
        self.assertEqual(rec_pub['status'], 'pm_review')
        self.assertIsNone(rec_pub['company_expense'])
        # 待复核阶段不计入项目成本，不进公司费用。
        self.assertEqual(Decimal(finance.project_cost(self.project)['expenses']), Decimal('0.00'))
        self.assertFalse(CompanyExpense.objects.exists())

        # 2) 工作台、审批进度与企微卡片均向采购经理推送，纯管理员无权复核/退回。
        pm_wb = self.get('purchase_manager', 'workbench/')
        self.assertEqual(pm_wb['pm_logistics']['count'], 2)
        self.assertNotIn('pm_logistics', self.get('admin', 'workbench/'))
        progress = approval_progress.mine(self.users['purchase_manager'])['results']
        log_prog = next(row for row in progress if row['key'] == f'logistics:{rec_proj["id"]}')
        self.assertEqual(log_prog['current_step'], '采购经理复核')
        self.assertTrue(log_prog['waiting_on_me'])
        chat_approvals.ready(self.users['purchase_manager'], timezone.localtime())
        self.assertTrue(
            ChatItem.objects.filter(
                user=self.users['purchase_manager'], kind='pm_logistics', key=f'pm_logistics:{rec_proj["id"]}'
            ).exists()
        )
        for bad_role in ('admin', 'purchaser', 'finance', 'manager'):
            self.post(bad_role, PATH + 'review/', {'ids': [rec_proj['id']]}, status=403)
            self.post(bad_role, PATH + 'reject/', {'ids': [rec_proj['id']], 'reason': '越权'}, status=403)
        # 未复核不能付款。
        self.post('finance', PATH + 'pay/', {'ids': [rec_proj['id']]}, status=409)

        # 3) 采购经理退回 -> 采购员修改重新提交 -> 采购经理批量复核通过。
        self.post('purchase_manager', PATH + 'reject/', {'ids': [rec_proj['id']], 'reason': '金额请核实'})
        self.assertEqual(LogisticsExpense.objects.get(pk=rec_proj['id']).status, 'rejected')
        edited = self.post('purchaser', f'{PATH}{rec_proj["id"]}/edit/', {**payload, 'amount': '40.00'})
        self.assertEqual(edited['status'], 'pm_review')
        self.assertEqual(edited['amount'], '40.00')

        reviewed = self.post(
            'purchase_manager',
            PATH + 'review/',
            {'ids': [rec_proj['id'], rec_pub['id']], 'reason': '核对顺丰月结账单无误'},
        )
        self.assertEqual(reviewed['count'], 2)
        # 复核通过后自动生成唯一项目费用与唯一公司费用，计入项目成本且不重复。
        self.assertEqual(Decimal(finance.project_cost(self.project)['expenses']), Decimal('40.00'))
        self.assertEqual(Entry.objects.filter(project=self.project, kind='expense', cancelled=False).count(), 1)
        self.assertEqual(CompanyExpense.objects.filter(cancelled=False).count(), 1)
        # 不能绕过物流单直接取消底层项目费用或公司费用。
        entry_id = reviewed['results'][0]['entry'] or reviewed['results'][1]['entry']
        comp_id = reviewed['results'][0]['company_expense'] or reviewed['results'][1]['company_expense']
        self.post('finance', f'entries/{entry_id}/cancel-expense/', {'reason': '绕过取消'}, status=409)
        self.post('finance', f'company-expenses/{comp_id}/cancel/', {'reason': '绕过取消'}, status=409)

        # 4) 财务工作台出现待付款快递费；一笔银行支出 -101.50 合并付款并同步核销两条记录（项目费用 + 公司公共费用）。
        fin_wb = self.get('finance', 'workbench/')
        self.assertEqual(fin_wb['finance_logistics']['count'], 2)
        bank = BankRecord.objects.create(
            account='基本户',
            reference='SF-MONTH-01',
            date=timezone.localdate(),
            amount=Decimal('-101.50'),
            counterparty='顺丰速运',
            reason='顺丰月结',
        )
        options = self.get('finance', PATH + 'bank-options/')['results']
        self.assertEqual(options[0]['id'], bank.pk)
        # 纯管理员不能付款。
        self.post('admin', PATH + 'pay/', {'ids': [rec_proj['id']], 'bank_record': bank.pk}, status=403)

        paid = self.post(
            'finance',
            PATH + 'pay/',
            {'ids': [rec_proj['id'], rec_pub['id']], 'bank_record': bank.pk, 'reason': '顺丰月结一次付清'},
        )
        self.assertEqual((paid['count'], paid['paid_total']), (2, '101.50'))
        self.assertEqual(banking.remaining(bank), Decimal('0.00'))
        self.assertEqual(Payment.objects.filter(entry_id=entry_id).count(), 1)
        self.assertEqual(BankMatch.objects.filter(bank=bank).count(), 2)
        # 成本仍精确为 40.00，不重复计费。
        self.assertEqual(Decimal(finance.project_cost(self.project)['expenses']), Decimal('40.00'))
        # 已付款记录不能再作废或重复付款。
        self.post('finance', PATH + 'pay/', {'ids': [rec_proj['id']]}, status=409)
        self.post('finance', PATH + 'cancel/', {'ids': [rec_proj['id']], 'reason': '误作废'}, status=409)

    def test_pm_direct_create_and_cancel_reverts_cost(self):
        # 采购经理本人登记直接生效为待财务付款并计入项目成本。
        created = self.post(
            'purchase_manager',
            PATH,
            {
                'kind': 'freight',
                'ship_date': TODAY,
                'carrier': '德邦物流',
                'project': self.project.pk,
                'amount': '520.00',
                'description': '整机发货物流费',
            },
            status=201,
        )
        self.assertEqual(created['status'], 'approved')
        self.assertIsNotNone(created['entry'])
        self.assertEqual(Decimal(finance.project_cost(self.project)['expenses']), Decimal('520.00'))
        # 采购员无权作废已复核的记录；采购经理作废后项目费用同步取消、成本回零。
        self.post('purchaser', PATH + 'cancel/', {'ids': [created['id']], 'reason': '越权作废'}, status=403)
        self.post('purchase_manager', PATH + 'cancel/', {'ids': [created['id']], 'reason': '录错金额'})
        self.assertEqual(Decimal(finance.project_cost(self.project)['expenses']), Decimal('0.00'))
        self.assertTrue(Entry.objects.get(pk=created['entry']).cancelled)

    def test_project_manager_sees_only_own_project_logistics(self):
        other = self.active_project()
        type(other).objects.filter(pk=other.pk).update(manager=self.users['admin'])
        other.members.clear()
        own_rec = self.post(
            'purchase_manager',
            PATH,
            {
                'kind': 'courier',
                'ship_date': TODAY,
                'carrier': '顺丰',
                'project': self.project.pk,
                'amount': '20.00',
                'description': '本项目快递',
            },
            status=201,
        )
        self.post(
            'purchase_manager',
            PATH,
            {
                'kind': 'courier',
                'ship_date': TODAY,
                'carrier': '顺丰',
                'project': other.pk,
                'amount': '30.00',
                'description': '他人项目快递',
            },
            status=201,
        )
        self.post(
            'purchase_manager',
            PATH,
            {
                'kind': 'courier',
                'ship_date': TODAY,
                'carrier': '顺丰',
                'amount': '15.00',
                'description': '公共快递',
            },
            status=201,
        )
        mgr_rows = self.get('manager', PATH)['results']
        self.assertEqual([r['id'] for r in mgr_rows], [own_rec['id']])
        self.assertEqual(len(self.get('finance', PATH)['results']), 3)
        self.assertEqual(len(self.get('purchase_manager', PATH + 'summary/')['results']), 1)
