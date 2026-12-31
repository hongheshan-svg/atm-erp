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
        self.assertEqual(Decimal(finance.cost(self.project)['expenses']), Decimal('0.00'))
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
        self.assertEqual(Decimal(finance.cost(self.project)['expenses']), Decimal('40.00'))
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
        self.assertEqual(Decimal(finance.cost(self.project)['expenses']), Decimal('40.00'))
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
        self.assertEqual(Decimal(finance.cost(self.project)['expenses']), Decimal('520.00'))
        # 采购员无权作废已复核的记录；采购经理作废后项目费用同步取消、成本回零。
        self.post('purchaser', PATH + 'cancel/', {'ids': [created['id']], 'reason': '越权作废'}, status=403)
        self.post('purchase_manager', PATH + 'cancel/', {'ids': [created['id']], 'reason': '录错金额'})
        self.assertEqual(Decimal(finance.cost(self.project)['expenses']), Decimal('0.00'))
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

    def test_bank_options_search_priority_and_pagination_beyond_100(self):
        # 构造 105 笔较新的无关银行支出 + 1 笔更早期的鑫宇勋 8800.00 支出，确认不再被旧的 [:100] 截断。
        base_date = timezone.localdate()
        early_date = base_date - timezone.timedelta(days=200)
        old_match = BankRecord.objects.create(
            account='基本户',
            reference='XYX-20260729-001',
            date=early_date,
            amount=Decimal('-8800.00'),
            counterparty='深圳市鑫宇勋物流有限公司',
            reason='整车物流费',
        )
        BankRecord.objects.bulk_create(
            [
                BankRecord(
                    account='基本户',
                    reference=f'OTHER-{i:03d}',
                    date=base_date - timezone.timedelta(days=i % 30),
                    amount=Decimal('-100.00'),
                    counterparty=f'普通供应商 {i}',
                    reason='普通货款',
                )
                for i in range(105)
            ]
        )
        # 1) 不带筛选分页返回全部 106 笔，next=True，可翻页加载更多。
        page1 = self.get('finance', PATH + 'bank-options/?page=1&page_size=20')
        self.assertEqual(page1['count'], 106)
        self.assertTrue(page1['next'])
        self.assertEqual(len(page1['results']), 20)
        # 2) 按承运商与金额优先排序，即便在 105 笔之后也能直接排在第一位。
        prioritized = self.get(
            'finance',
            PATH + 'bank-options/?carrier=深圳市鑫宇勋物流有限公司&amount=8800.00&page=1&page_size=20',
        )
        self.assertEqual(prioritized['results'][0]['id'], old_match.pk)
        # 3) 支持按户名关键词、金额数字、流水号与日期搜索，超大流水号数字不溢出。
        by_name = self.get('finance', PATH + 'bank-options/?search=鑫宇勋')
        self.assertEqual([r['id'] for r in by_name['results']], [old_match.pk])
        by_amount = self.get('finance', PATH + 'bank-options/?search=8800')
        self.assertEqual([r['id'] for r in by_amount['results']], [old_match.pk])
        by_date = self.get('finance', f'{PATH}bank-options/?search={early_date.isoformat()}')
        self.assertEqual([r['id'] for r in by_date['results']], [old_match.pk])
        by_huge_ref = self.get('finance', PATH + 'bank-options/?search=20260729000123456789012345')
        self.assertEqual(by_huge_ref['results'], [])

    def test_post_payment_match_bank_for_project_and_public_expenses(self):
        # 1) 财务先不选银行流水直接点击付款（项目物流费 + 公司公共物流费），列表明确显示 bank_matched=False。
        rec_proj = self.post(
            'purchase_manager',
            PATH,
            {
                'kind': 'freight',
                'ship_date': TODAY,
                'carrier': '深圳市鑫宇勋物流有限公司',
                'project': self.project.pk,
                'amount': '8800.00',
                'description': '整车发货运费',
            },
            status=201,
        )
        rec_pub = self.post(
            'purchase_manager',
            PATH,
            {
                'kind': 'courier',
                'ship_date': TODAY,
                'carrier': '顺丰速运有限公司',
                'amount': '203.00',
                'description': '小配件快递',
            },
            status=201,
        )
        self.post('finance', PATH + 'pay/', {'ids': [rec_proj['id'], rec_pub['id']], 'method': 'bank'})
        rows_before = {r['id']: r for r in self.get('finance', PATH)['results']}
        self.assertFalse(rows_before[rec_proj['id']]['bank_matched'])
        self.assertEqual(rows_before[rec_proj['id']]['bank_label'], '')
        self.assertFalse(rows_before[rec_pub['id']]['bank_matched'])

        # 2) 补核销银行流水权限校验：纯管理员/采购无权操作；未付款记录不能走 match-bank。
        bank_big = BankRecord.objects.create(
            account='基本户',
            reference='BANK-MATCH-9003',
            date=timezone.localdate(),
            amount=Decimal('-9003.00'),
            counterparty='深圳市鑫宇勋物流有限公司',
            reason='合并补核销测试',
        )
        bank_small = BankRecord.objects.create(
            account='基本户',
            reference='BANK-SMALL-100',
            date=timezone.localdate(),
            amount=Decimal('-100.00'),
            counterparty='顺丰速运有限公司',
            reason='余额不足',
        )
        for bad_role in ('admin', 'purchaser', 'purchase_manager', 'manager'):
            self.post(
                bad_role,
                PATH + 'match-bank/',
                {'ids': [rec_proj['id']], 'bank_record': bank_big.pk},
                status=403,
            )
        unpaid = self.post(
            'purchase_manager',
            PATH,
            {
                'kind': 'courier',
                'ship_date': TODAY,
                'carrier': '顺丰速运有限公司',
                'amount': '50.00',
                'description': '尚未付款',
            },
            status=201,
        )
        self.post(
            'finance',
            PATH + 'match-bank/',
            {'ids': [unpaid['id']], 'bank_record': bank_big.pk},
            status=409,
        )
        # 银行流水剩余不足拦截。
        self.post(
            'finance',
            PATH + 'match-bank/',
            {'ids': [rec_proj['id']], 'bank_record': bank_small.pk},
            status=409,
        )

        # 3) 财务对两条已付款记录（1 条项目 + 1 条公共）合并补核销，不重复生成 Payment 或重复计入成本。
        payment_count_before = Payment.objects.count()
        matched = self.post(
            'finance',
            PATH + 'match-bank/',
            {'ids': [rec_proj['id'], rec_pub['id']], 'bank_record': bank_big.pk, 'reason': '补核销历史物流费'},
        )
        self.assertEqual((matched['count'], matched['matched_total']), (2, '9003.00'))
        self.assertEqual(Payment.objects.count(), payment_count_before)
        self.assertEqual(banking.remaining(bank_big), Decimal('0.00'))
        self.assertEqual(Decimal(finance.cost(self.project)['expenses']), Decimal('8800.00'))

        rows_after = {r['id']: r for r in self.get('finance', PATH)['results']}
        self.assertTrue(rows_after[rec_proj['id']]['bank_matched'])
        self.assertIn('BANK-MATCH-9003', rows_after[rec_proj['id']]['bank_label'])
        self.assertTrue(rows_after[rec_pub['id']]['bank_matched'])
        self.assertEqual(rows_after[rec_pub['id']]['bank_record'], bank_big.pk)

        # 4) 已核销记录拦截重复核销；若在银行核对里撤销匹配，列表实时恢复为待核销且允许重新核销。
        bank_extra = BankRecord.objects.create(
            account='基本户',
            reference='BANK-EXTRA-9003',
            date=timezone.localdate(),
            amount=Decimal('-9003.00'),
            counterparty='深圳市鑫宇勋物流有限公司',
            reason='重复核销拦截',
        )
        self.post(
            'finance',
            PATH + 'match-bank/',
            {'ids': [rec_proj['id']], 'bank_record': bank_extra.pk},
            status=409,
        )
        match_obj = BankMatch.objects.get(
            bank=bank_big, payment_id=rec_proj['payment'] or rows_after[rec_proj['id']]['payment']
        )
        self.post('finance', f'bank-records/{bank_big.pk}/unmatch/', {'match': match_obj.pk, 'reason': '误匹配撤销'})
        rows_rev = {r['id']: r for r in self.get('finance', PATH)['results']}
        self.assertFalse(rows_rev[rec_proj['id']]['bank_matched'])
        self.assertIsNone(rows_rev[rec_proj['id']]['bank_record'])
        re_matched = self.post(
            'finance',
            PATH + 'match-bank/',
            {'ids': [rec_proj['id']], 'bank_record': bank_extra.pk, 'reason': '改绑正确流水'},
        )
        self.assertEqual(re_matched['count'], 1)
        self.assertTrue(re_matched['results'][0]['bank_matched'])
