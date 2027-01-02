"""三期全系统 AI 能力集成与权限边界测试套件。

覆盖：
1. 一期（财务积压清淤与防呆）：手工录入 30 位电票拦截、银行流水聚类清淤（公户互转对冲 / 公司费用 / 非经营往来 + 闭环记忆）、
   发票智能归属 / 跨单分摊 / 转日常公司费用；
2. 二期（工程、采购、仓库与现场效率）：物料别名闭环学习与岗位历史参考价、BOM 缺口智能分包、多源报价（文件+微信文字）横向比价、
   跨单送货 FIFO 合并收货、图纸标题栏万能投递、10 秒快捷报工与多项目分段报工、历史对标 AI 预算草案与 0 时薪预警；
3. 三期（经营洞察与异常雷达）：ask_data 新增四流/预算偏差/单价波动数据集与脱敏归因摘要、
   exceptions_radar 大额待认领进账 / 未设预算项目 / 零时薪工时入账及非金额岗位早报隔离。
"""

import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.business.models import (
    BankAccount,
    BankMatch,
    BankOffset,
    BankRecord,
    BOMLine,
    ChatItem,
    ChatMessage,
    CompanyExpense,
    Inquiry,
    InquiryLine,
    Invoice,
    InvoiceAllocation,
    Item,
    Partner,
    PriceAgreement,
    Project,
    Task,
    TimeDraft,
    TimeEntry,
)
from apps.business.services import ai_documents, ai_memory, ask_data, exceptions_radar, material_match, paper_reading
from apps.business.services.chat import inbound, items, papers
from apps.core import ai
from apps.core.models import Company

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


class AISuiteTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.enterContext(freeze_today(TODAY))
        self.setup_business()
        Company.objects.update_or_create(pk=1, defaults={'name': '深圳市奥特迈智能装备有限公司'})
        self.project = self.active_project()

    def _bank(self, **kwargs):
        defaults = {
            'date': date.fromisoformat(TODAY),
            'account': '622200018888',
            'reference': f'REF-{uuid.uuid4().hex[:12]}',
            'counterparty': '中国工商银行',
            'amount': Decimal('-15.00'),
            'reason': '网银转账手续费',
            'created_by': self.users['finance'],
            'updated_by': self.users['finance'],
        }
        defaults.update(kwargs)
        return BankRecord.objects.create(**defaults)

    def test_manual_bank_record_blocks_30_digit_electronic_acceptance_bill(self):
        bill_30 = '131000510000202609091234567890'
        resp = self.post(
            'finance',
            'bank-records/',
            {
                'date': TODAY,
                'account': '622200018888',
                'reference': bill_30,
                'counterparty': self.customer.name,
                'amount': '34000.00',
                'reason': '货款',
            },
            status=400,
        )
        self.assertIn('承兑汇票', str(resp))

        resp2 = self.post(
            'finance',
            'bank-records/',
            {
                'date': TODAY,
                'account': '622200018888',
                'reference': 'REF-NORMAL-1',
                'counterparty': self.customer.name,
                'amount': '34000.00',
                'reason': '电子承兑汇票背书转让',
            },
            status=400,
        )
        self.assertIn('承兑汇票', str(resp2))

    def test_bank_triage_clusters_internal_offset_company_expense_non_op_and_learns(self):
        BankAccount.objects.create(alias='工行基本户', account='622200018888', is_active=True)
        BankAccount.objects.create(alias='招行一般户', account='755900029999', is_active=True)

        # 1) 公户互转一出一入
        b_out = self._bank(
            account='622200018888',
            counterparty='深圳市奥特迈智能装备有限公司',
            amount=Decimal('-50000.00'),
            reason='公户资金调拨',
        )
        b_in = self._bank(
            account='755900029999',
            counterparty='深圳市奥特迈智能装备有限公司',
            amount=Decimal('50000.00'),
            reason='公户资金调拨',
        )
        # 2) 银行手续费（非经营）与供电局电费（公司日常费用）
        b_fee = self._bank(counterparty='中国工商银行深圳分行', amount=Decimal('-25.00'), reason='短信服务手续费')
        b_elec = self._bank(counterparty='深圳供电局有限公司', amount=Decimal('-3200.00'), reason='厂房8月电费')
        # 3) 在办供应商流水必须被保护为 skip，绝不误归非经营
        self.purchase(self.project, price='100', qty='5')
        self._bank(counterparty=self.supplier.name, amount=Decimal('-500.00'), reason='采购款')

        # 非财务角色禁止访问
        self.post('purchaser', 'smart-reconcile/triage/', {}, status=403)

        report = self.post('finance', 'smart-reconcile/triage/', {'use_ai': False})
        by_action = {c['action']: c for c in report['clusters'] if c['executable']}
        self.assertIn('internal_offset', by_action)
        self.assertIn('non_operating', by_action)
        self.assertIn('company_expense', by_action)
        protected = [c for c in report['clusters'] if c['counterparty'] == self.supplier.name]
        self.assertTrue(protected and not protected[0]['executable'])

        apply_items = [
            {
                'action': c['action'],
                'category': c.get('category', ''),
                'counterparty': c['counterparty'],
                'reason': c['reason'],
                **({'pairs': c['pairs']} if c['action'] == 'internal_offset' else {'bank_ids': c['bank_ids']}),
            }
            for c in report['clusters']
            if c['executable']
        ]
        done = self.post('finance', 'smart-reconcile/triage-apply/', {'items': apply_items})
        self.assertEqual(done['applied_rows'], 4)
        self.assertTrue(BankMatch.objects.filter(bank=b_fee, non_operating_kind='bank_fee').exists())
        self.assertTrue(CompanyExpense.objects.filter(category='utilities', amount=Decimal('3200.00')).exists())
        self.assertTrue(BankOffset.objects.filter(source=b_in, returned=b_out, kind=BankOffset.Kind.TRANSFER).exists())
        # 闭环记忆已沉淀对手方
        recalled = ai_memory.recall_bank_dispositions()
        self.assertIn(ai_memory.norm_text('深圳供电局有限公司'), recalled)

    def _unlinked_output(self, number, amount='600.00', note=''):
        return Invoice.objects.create(
            direction='output',
            invoice_number=number,
            invoice_date=date.fromisoformat(TODAY),
            partner=self.customer,
            amount=Decimal(amount),
            note=note,
        )

    def test_bank_candidates_are_global_and_sign_sensitive_and_chat_never_posts(self):
        from apps.business.services import invoice_funds
        from apps.business.services.chat import reconcile

        inv = self._unlinked_output('OUT-001', '12345')
        bank = self._bank(counterparty=' ' + self.customer.name, amount=inv.amount)
        self._bank(counterparty=self.customer.name, amount=-inv.amount)
        self._bank(counterparty=self.customer.name, amount=inv.amount, needs_review=True)
        self._bank(counterparty=self.customer.name, amount=inv.amount, void_reason='录错')
        with patch.object(ai, 'ask') as model:
            self.get('warehouse', 'invoices/match/', status=403)
            result = self.get('finance', 'invoices/match/')['unmatched'][0]['funds']
            self.assertEqual(result['bank'], bank.pk)
            self.assertEqual(result['status'], '未核销')
            self.assertEqual(result['remaining'], '12345.00')
            self.assertNotIn(bank.account, str(result))
            text = reconcile.spoken_invoices(self.users['finance'], '发票查流水')
            self.assertIn('OUT-001', text)
            self.assertIn('未核销 1 张', text)
            self.assertNotIn(bank.reference, text)
            self.assertNotIn('OUT-001', reconcile.spoken_invoices(self.users['member'], '发票查流水'))
            other = self._unlinked_output('OUT-002', '12345')
            Invoice.objects.filter(pk=other.pk).update(sale=self.project.sale)
            multiple = invoice_funds.index(self.users['finance'], [inv])[inv.pk]
            self.assertEqual(multiple['invoices'], 2)
            self.assertNotIn('bank', multiple)
            self._bank(counterparty=self.customer.name, amount=inv.amount)
            multiple = invoice_funds.index(self.users['finance'], [inv])[inv.pk]
            self.assertEqual(multiple['banks'], 2)
            self.assertEqual(multiple['status'], '多笔待核')
            model.assert_not_called()
        self.assertFalse(BankMatch.objects.exists())

    def test_bank_expense_protection_tracks_remaining_and_reversals_even_without_preview(self):
        from apps.business.services import invoice_funds

        inv = Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            amount=Decimal('200'),
            invoice_date=date.fromisoformat(TODAY),
            invoice_number='TEST-RENT',
            note='房租',
        )
        bank = self._bank(counterparty=self.supplier.name, amount=-inv.amount)
        exp = CompanyExpense.objects.create(
            title='月租', amount=Decimal('120'), date=bank.date, payee=self.supplier.name
        )
        original = BankMatch.objects.create(bank=bank, company_expense=exp, amount=exp.amount, reason='原有分配')
        with patch.object(ai, 'ask') as model:
            row = self.post('finance', 'invoices/ai-match/', {})['unmatched'][0]
            self.assertEqual(row['funds']['status'], '部分核销')
            self.assertEqual(row['funds']['remaining'], '80.00')
            self.assertIn('关联费用', row['reason'])
            self.post(
                'finance',
                'invoices/ai-apply/',
                {
                    'items': [
                        {
                            'invoice': inv.pk,
                            'action': 'company_expense',
                            'expense_category': 'rent',
                        }
                    ]
                },
                status=409,
            )
            model.assert_not_called()
        self.assertEqual(CompanyExpense.objects.count(), 1)
        BankMatch.objects.create(
            bank=bank, company_expense=exp, amount=-exp.amount, reversal_of=original, reason='撤销'
        )
        hint = invoice_funds.index(self.users['finance'], [inv])[inv.pk]
        self.assertEqual(hint['status'], '未核销')
        self.assertFalse(hint['has_expense'])

    def test_partial_payment_trace_ignores_reversals_and_protects_existing_invoices_and_expenses(self):
        from io import BytesIO

        from openpyxl import load_workbook

        from apps.business.models import Payment
        from apps.business.services.chat import reconcile

        bank = self._bank(counterparty=self.supplier.name, amount=Decimal('-800'))
        first = self.purchase(self.project, '2', '100')
        second = self.purchase(self.active_project(), '3', '100')
        for order in (first, second):
            payment = Payment.objects.create(
                entry=order.entry, amount=order.entry.amount, reason='历史付款', date=bank.date
            )
            BankMatch.objects.create(bank=bank, payment=payment, amount=payment.amount, reason='历史分配')
        Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            invoice_date=bank.date,
            invoice_number='PREVIOUS',
            purchase=first,
            entry=first.entry,
            amount=first.entry.amount,
        )
        inv = Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            invoice_date=bank.date,
            invoice_number='00123456000099889988',
            amount=Decimal('800'),
        )
        with patch.object(ai, 'ask') as model:
            row = self.get('finance', 'invoices/match/')['unmatched'][0]
            self.assertEqual(row['category'], '流水分配待核')
            funds = row['funds']
            self.assertEqual((funds['applied'], funds['remaining']), ('500.00', '300.00'))
            self.assertEqual(
                [(p['order'], p['has_invoice']) for p in funds['distributions']],
                [(first.code, True), (second.code, False)],
            )
            self.assertIn(first.code, reconcile.spoken_invoices(self.users['finance'], '发票查流水'))
            self.assertNotIn(first.code, reconcile.spoken_invoices(self.users['manager'], '发票查流水'))
            res = self.clients['finance'].get('/api/business/invoices/match/', {'file_format': 'xlsx'})
            book = load_workbook(BytesIO(res.content), read_only=True)
            details = list(book['流水分配待核'].values)
            self.assertEqual(len(details), 3)
            self.assertEqual(details[1][2], inv.invoice_number)
            self.assertEqual(details[1][6:], (first.code, first.project.code, 200, '是'))
            book.close()
            report = self.post('finance', 'invoices/ai-match/', {})
            self.assertEqual(report['unmatched'][0]['category'], '流水分配待核')
            self.post(
                'finance',
                'invoices/ai-apply/',
                {
                    'items': [
                        {
                            'invoice': inv.pk,
                            'action': 'company_expense',
                            'expense_category': 'rent',
                        }
                    ]
                },
                status=409,
            )
            model.assert_not_called()
        original = BankMatch.objects.get(payment=payment)
        BankMatch.objects.create(
            bank=bank, payment=payment, reversal_of=original, amount=-payment.amount, reason='退回'
        )
        fresh = self.get('finance', 'invoices/match/')['unmatched'][0]['funds']
        self.assertEqual((fresh['applied'], fresh['remaining']), ('200.00', '600.00'))
        self.assertEqual(len(fresh['distributions']), 1)
        self.assertFalse(CompanyExpense.objects.exists())
        self.assertEqual(Payment.objects.count(), 2)
        inv.refresh_from_db()
        self.assertIsNone(inv.purchase_id)

    def test_verified_bank_number_resolves_two_sales_and_voiding_match_invalidates_finance_card(self):
        from apps.business.models import Payment
        from apps.business.services import invoice_ai

        project = self.active_project()
        self.active_project()
        inv = self._unlinked_output('00778899001122334455', '10000')
        bank = self._bank(counterparty=self.customer.name, amount=inv.amount, reason='发票号 ' + inv.invoice_number)
        entry = project.entries.get(kind='receivable')
        payment = Payment.objects.create(entry=entry, date=bank.date, amount=inv.amount, reason='原收款')
        link = BankMatch.objects.create(bank=bank, payment=payment, amount=payment.amount, reason='核销')
        self.post('warehouse', 'invoices/ai-match/', {}, status=403)
        with patch.object(ai, 'ask') as model:
            row = self.post('finance', 'invoices/ai-match/', {})['results'][0]
            self.assertEqual((row['source'], row['target'], row['entry']), ('payment', project.sale.pk, entry.pk))
            self.assertFalse(row['default_checked'])
            chosen = {**invoice_ai.confirm_item(row), 'preview': row['preview']}
            BankMatch.objects.create(
                bank=bank, payment=payment, amount=-payment.amount, reversal_of=link, reason='撤销'
            )
            self.post('finance', 'invoices/ai-apply/', {'items': [chosen]}, status=409)
            model.assert_not_called()
        inv.refresh_from_db()
        self.assertIsNone(inv.sale_id)
        self.assertEqual(Payment.objects.count(), 1)

    def test_multiple_equal_banks_do_not_hide_an_existing_expense_from_auto_link(self):
        from apps.business.services import invoices
        from apps.business.services.invoice_matching import Matcher

        po = self.purchase(self.active_project(), '2', '100')
        bank = self._bank(counterparty=self.supplier.name, amount=Decimal('-200'))
        self._bank(counterparty=self.supplier.name, amount=bank.amount)
        exp = CompanyExpense.objects.create(
            title='已有费用', amount=-bank.amount, date=bank.date, payee=self.supplier.name
        )
        BankMatch.objects.create(bank=bank, company_expense=exp, amount=exp.amount, reason='已入账')
        inv = Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            invoice_number='00111111222222333333',
            invoice_date=bank.date,
            amount=exp.amount,
            note=po.code,
        )
        report = self.post('finance', 'invoices/ai-match/', {})
        self.assertIn('关联费用', report['unmatched'][0]['reason'])
        matcher = Matcher()
        self.assertFalse(invoices._auto_link(self.users['purchaser'], inv, matcher))
        self.assertIn('请财务核对', matcher.blocked)
        inv.refresh_from_db()
        self.assertIsNone(inv.purchase_id)
        self.assertEqual(CompanyExpense.objects.count(), 1)
        from apps.core.api import Conflict

        with self.assertRaises(Conflict):
            invoices.create_invoice(
                self.users['finance'],
                'tax-invoice-conflict',
                {
                    'direction': 'input',
                    'purchase': po.pk,
                    'invoice_number': '00888888111111222222',
                    'invoice_date': TODAY,
                    'amount': '200.00',
                },
                imported=True,
            )
        self.assertFalse(Invoice.objects.filter(invoice_number='00888888111111222222').exists())

    def test_exact_historical_payment_proposes_original_contract_and_dies_on_reversal(self):
        from apps.business.models import Payment
        from apps.business.services import invoice_ai

        self.active_project()
        inv = self._unlinked_output('001234567891', '6500')
        bank = self._bank(counterparty=self.customer.name, amount=inv.amount)
        entry = self.project.entries.get(kind='receivable')
        payment = Payment.objects.create(entry=entry, date=bank.date, amount=inv.amount, reason='原票 001234567891')
        BankMatch.objects.create(bank=bank, payment=payment, amount=payment.amount, reason='原有收款')
        with patch.object(ai, 'ask') as model:
            row = self.post('finance', 'invoices/ai-match/', {})['results'][0]
            self.assertEqual(row['source'], 'payment')
            self.assertFalse(row['default_checked'])
            self.assertEqual(row['target'], self.project.sale.pk)
            self.assertEqual(row['funds']['status'], '余额已用完')
            chosen = {**invoice_ai.confirm_item(row), 'preview': row['preview']}
            Payment.objects.create(entry=entry, date=bank.date, amount=-inv.amount, reversal_of=payment, reason='冲销')
            self.post('finance', 'invoices/ai-apply/', {'items': [chosen]}, status=409)
            model.assert_not_called()
        inv.refresh_from_db()
        self.assertIsNone(inv.sale_id)
        self.assertEqual(BankMatch.objects.count(), 1)

    def test_original_payment_confirmation_links_only_without_creating_cash(self):
        from apps.business.models import Payment
        from apps.business.services import invoice_ai, invoice_funds

        self.active_project()
        inv = self._unlinked_output('001234567899', '6500')
        entry = self.project.entries.get(kind='receivable')
        payment = Payment.objects.create(
            entry=entry, date=inv.invoice_date, amount=inv.amount, reason='旧单', reference=inv.invoice_number
        )
        row = self.post('finance', 'invoices/ai-match/', {'use_ai': False})['results'][0]
        self.assertEqual(row['funds']['payment'], payment.pk)
        chosen = {**invoice_ai.confirm_item(row), 'preview': row['preview']}
        self.post('finance', 'invoices/ai-apply/', {'items': [chosen]})
        inv.refresh_from_db()
        self.assertEqual(inv.sale_id, self.project.sale.pk)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertFalse(BankMatch.objects.exists())
        another = self._unlinked_output('00123456', '3500')
        Payment.objects.create(entry=entry, date=inv.invoice_date, amount=another.amount, reason='原票 00123456789')
        self.assertNotIn(another.pk, invoice_funds.index(self.users['finance'], [another]))

    def test_missing_purchase_numbers_group_only_within_supplier_and_never_use_an_equal_amount(self):
        from io import BytesIO

        from openpyxl import load_workbook

        from apps.business.services import invoice_ai
        from apps.business.services.chat import reconcile

        order = self.purchase(self.project, '5', '100')
        other = Partner.objects.create(code='S-GAP', name='另一家供应商', kind='supplier')
        for n, (partner, note) in enumerate(
            [
                (self.supplier, 'ＰＯ２６０３０９１１，PO26030911'),
                (self.supplier, 'PO26030911、PO26030911-1'),
                (other, f'PO26030911、{order.code}'),
                (self.supplier, 'P026030911'),
                (self.supplier, f'{order.code}、PO26039001'),
            ]
        ):
            Invoice.objects.create(
                direction='input',
                partner=partner,
                invoice_number=f'0000000000000000000{n}',
                amount=Decimal('500'),
                invoice_date=date.fromisoformat(TODAY),
                note=note,
            )
        with patch.object(ai, 'ask') as model:
            report = self.get('finance', 'invoices/match/')
            self.assertFalse(report['results'])
            rows = report['unmatched']
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[0]['missing_pos'], ['PO26030911'])
            self.assertEqual((rows[0]['orders'], rows[0]['available'], rows[0]['gap']), (0, '0.00', '500.00'))
            self.assertEqual(rows[1]['missing_pos'], ['PO26030911', 'PO26030911-1'])
            self.assertEqual(rows[2]['po_status'][order.code], '未找到同供应商原单')
            self.assertEqual(rows[3]['missing_pos'], ['P026030911'])
            self.assertEqual(rows[4]['missing_pos'], ['PO26039001'])
            self.assertEqual(rows[4]['orders'], 1)
            analyzed = invoice_ai.analyze(self.users['finance'], {'use_ai': True})
            self.assertFalse(analyzed['results'])
            self.assertTrue(all(row['missing_pos'] for row in analyzed['unmatched']))
            text = reconcile.spoken_invoices(self.users['finance'], '发票查采购单')
            self.assertIn('5 张票涉及 6 组', text)
            self.assertIn('2 张票', text)
            self.assertNotIn('PO26030911', reconcile.spoken_invoices(self.users['manager'], '发票缺单'))
            res = self.clients['finance'].get('/api/business/invoices/match/', {'file_format': 'xlsx'})
            book = load_workbook(BytesIO(res.content), read_only=True)
            try:
                page = list(book['采购单号待查'].values)
                self.assertEqual(len(page), 7)
                self.assertEqual(
                    page[1][:4], (self.supplier.name, 'PO26030911', '00000000000000000000、00000000000000000001', 2)
                )
                self.assertEqual(len(list(book.active.values)), 6)
            finally:
                book.close()
            model.assert_not_called()
        self.assertFalse(Invoice.objects.filter(purchase__isnull=False).exists())
        self.assertFalse(CompanyExpense.objects.exists())

    def test_invoice_gap_review_finance_only_export_preserves_identifiers_and_no_business_writes(self):
        from io import BytesIO

        from openpyxl import load_workbook

        self.active_project()
        long_number = '00001234567890123456'
        large = self._unlinked_output(long_number, '12000')
        bank = self._bank(counterparty=self.customer.name, amount=large.amount)
        self._unlinked_output('CONFLICT', '100', 'PO-99999999')
        self._unlinked_output('AMBIGUOUS', '100')
        missing = Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            amount=Decimal('520'),
            invoice_date=date.fromisoformat(TODAY),
            invoice_number='MISSING',
        )
        with patch.object(ai, 'ask') as model:
            path = 'invoices/match/'
            self.get('warehouse', path, {'file_format': 'xlsx'}, status=403)
            rows = self.get('finance', path)['unmatched']
            report = {r['invoice_number']: r for r in rows}
            self.assertEqual(report[long_number]['category'], '额度不足')
            self.assertEqual(report[long_number]['available'], '10000.00')
            self.assertEqual(report[long_number]['gap'], '2000.00')
            self.assertEqual(report['MISSING']['category'], '缺少原单')
            self.assertEqual(report['CONFLICT']['category'], '单号或范围待核')
            self.assertEqual(report['AMBIGUOUS']['category'], '候选待复核')
            res = self.clients['finance'].get('/api/business/' + path, {'file_format': 'xlsx'})
            self.assertEqual(res.status_code, 200)
            book = load_workbook(BytesIO(res.content), read_only=True)
            data = list(book.active.values)
            self.assertEqual(len(data), 5)
            exported = next(r for r in data if r[2] == long_number)
            self.assertEqual(exported[8], 2000)
            self.assertEqual(str(exported[12]), str(bank.pk))
            self.assertEqual(exported[15], 12000)
            book.close()
            model.assert_not_called()
        missing.refresh_from_db()
        large.refresh_from_db()
        self.assertIsNone(missing.purchase_id)
        self.assertIsNone(large.sale_id)
        self.assertFalse(CompanyExpense.objects.exists())

    def test_review_distinguishes_monthly_hold_and_never_sends_impossible_sales_split(self):
        self.active_project()
        self._unlinked_output('TOO-LARGE', '12000')
        order = self.purchase(self.project, '10', '100.00')
        type(order).objects.filter(pk=order.pk).update(payment_term='month30')
        Invoice.objects.create(
            direction='input',
            partner=self.supplier,
            amount=Decimal('550'),
            invoice_date=date.fromisoformat(TODAY),
            invoice_number='MONTH',
            note=order.code,
        )
        with patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}), patch.object(ai, 'ask') as model:
            result = self.post('finance', 'invoices/ai-match/', {})
            rows = {r['invoice_number']: r for r in result['unmatched']}
            self.assertEqual(rows['MONTH']['category'], '待核对账或收货')
            self.assertEqual(rows['MONTH']['gap'], '550.00')
            self.assertIn('单份销售合同', rows['TOO-LARGE']['reason'])
            self.assertEqual(result['ai']['submitted'], [])
            model.assert_not_called()
        Company.objects.filter(pk=1).update(locked_through=date.fromisoformat(TODAY))
        self.assertEqual({r['category'] for r in self.get('finance', 'invoices/match/')['unmatched']}, {'已锁账'})

    def test_locked_originals_are_not_selected_or_sent_and_chat_explains_the_hold(self):
        from apps.business.services.chat import reconcile

        self._unlinked_output('LOCK-EXACT', '10000', self.project.sale.code)
        self.active_project()
        self._unlinked_output('LOCK-AI', '3700')
        Company.objects.filter(pk=1).update(locked_through=date.fromisoformat(TODAY))
        with patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}), patch.object(ai, 'ask') as model:
            self.assertFalse(self.get('finance', 'invoices/match/')['results'])
            result = self.post('finance', 'invoices/ai-match/', {})
            self.assertFalse(result['results'])
            self.assertFalse(result['ai']['submitted'])
            notice = reconcile.offer_invoices(self.users['finance'], result, use_ai=True)
            self.assertIn('已锁账 2 张', notice)
            self.assertIn('发票台账', notice)
            model.assert_not_called()
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())

    def test_invoice_rules_recheck_original_note_and_whole_selection_under_lock(self):
        from apps.business.services import invoices

        first = self._unlinked_output('OLD-1')
        second = self._unlinked_output('OLD-2')
        rows = self.get('finance', 'invoices/match/')['results']
        self.assertEqual(len(rows), 2)
        links = [invoices.suggested_link(row) for row in rows]
        Invoice.objects.filter(pk=second.pk).update(note='合同号：UNKNOWN-12345')
        self.post('finance', 'invoices/match/', {'links': links, 'only_unlinked': True}, status=409)
        first.refresh_from_db()
        self.assertIsNone(first.sale_id)
        with patch.object(ai, 'ask') as model:
            report = self.post('finance', 'invoices/ai-match/', {})
            model.assert_not_called()
        self.assertEqual([r['invoice'] for r in report['unmatched']], [second.pk])
        self.assertEqual(report['unmatched'][0]['state'], 'review')

    def test_invoice_model_only_receives_current_candidates_and_cannot_reserve_the_same_balance_twice(self):
        from apps.business.services import invoice_ai

        self.active_project()
        first = self._unlinked_output('OUTPUT-A', '6500')
        second = self._unlinked_output('OUTPUT-B', '6500')
        bank = self._bank(counterparty=self.customer.name, amount=first.amount)
        decision = {
            'action': 'link_sale',
            'target_id': self.project.sale.pk,
            'confidence': 'medium',
            'reason': '项目简称',
        }
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(
                ai, 'ask', return_value=[{'results': [{**decision, 'invoice_id': inv.pk} for inv in (first, second)]}]
            ) as model,
        ):
            report = self.post('finance', 'invoices/ai-match/', {})
        self.assertEqual(model.call_args.kwargs['purpose'], 'invoice-match')
        payload = str(model.call_args.args[1])
        self.assertNotIn(bank.reference, payload)
        self.assertNotIn(bank.account, payload)
        self.assertNotIn('funds', payload)
        self.assertEqual(report['results'][0]['funds']['status'], '多笔待核')
        self.assertEqual([row['invoice'] for row in report['results']], [first.pk])
        self.assertEqual(report['unmatched'][0]['invoice'], second.pk)
        row = report['results'][0]
        chosen = {**invoice_ai.confirm_item(row), 'preview': row['preview']}
        self.post('admin', 'invoices/ai-apply/', {'items': [chosen]}, status=409)
        Invoice.objects.filter(pk=first.pk).update(note='新证据')
        self.post('finance', 'invoices/ai-apply/', {'items': [chosen]}, status=409)
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())

    def test_ai_invoice_missing_results_or_recalled_role_do_not_link_anything(self):
        self.active_project()
        self._unlinked_output('OUTPUT-C')

        def revoke(*args, **kwargs):
            user = self.users['finance']
            type(user).objects.filter(pk=user.pk).update(is_active=False)
            return [{'results': []}]

        with patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}):
            with patch.object(ai, 'ask', return_value=[]):
                result = self.post('finance', 'invoices/ai-match/', {})
                self.assertEqual(result['ai']['retry'], 1)
            with patch.object(ai, 'ask', side_effect=revoke):
                self.post('finance', 'invoices/ai-match/', {}, status=403)
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())

    def test_ai_invoice_strict_targets_and_amounts_and_candidate_priority(self):
        from apps.business.services import invoice_ai

        inv = Invoice.objects.create(
            direction='input',
            invoice_number='PO-STRICT',
            amount=Decimal('500'),
            partner=self.supplier,
            invoice_date=date.fromisoformat(TODAY),
            note='项目 A2620',
        )
        options = [
            {'id': idx, 'code': f'P{idx:05}', 'project_code': f'A26{idx:02}', 'remaining': Decimal('300')}
            for idx in range(1, 21)
        ]
        shortlist = invoice_ai._rank_candidates(inv, options)
        self.assertEqual((len(shortlist), shortlist[0]['id']), (15, 20))
        for pk, amount in [(True, '200.00'), (1, '200.001'), (1, 'NaN')]:
            proposal = {
                'action': 'allocate_purchases',
                'allocations': [{'purchase': pk, 'amount': amount}, {'purchase': 2, 'amount': '300'}],
                'confidence': 'high',
                'reason': '合开',
            }
            self.assertIsNone(invoice_ai._validate_ai_hit(inv, {}, options, proposal))

    def test_chat_invoice_card_stale_evidence_and_expense_are_never_silently_applied(self):
        from apps.business.services.chat import items, reconcile

        user = self.users['finance']
        self.assertFalse(reconcile.spoken_invoices(user, '怎么匹配发票'))
        self.assertFalse(reconcile.spoken_invoices(user, '不要匹配发票'))
        self.assertIn('财务', reconcile.spoken_invoices(self.users['warehouse'], '用 AI 匹配发票'))
        first = self._unlinked_output('OUTPUT-D')
        Invoice.objects.create(
            direction='input',
            invoice_number='ENERGY-1',
            partner=self.supplier,
            note='电费',
            invoice_date=date.fromisoformat(TODAY),
            amount=Decimal('500'),
        )
        with patch.object(ai, 'ask') as model:
            reconcile.spoken_invoices(user, '匹配历史发票')
            model.assert_not_called()
        card = ChatItem.objects.get(kind='invoice_link', user=user)
        self.assertEqual([r['invoice'] for r in card.payload['items']], [first.pk])
        self.assertIn('OUTPUT-D', card.detail)
        Invoice.objects.filter(pk=first.pk).update(note='更正')
        self.assertIn('变更', items.press(user, card.pk, 'ok')[1])
        self.assertFalse(Invoice.objects.filter(sale__isnull=False).exists())
        self.assertFalse(CompanyExpense.objects.exists())

    def test_rule_card_continuation_never_enables_the_model_or_processes_the_skipped_batch(self):
        from apps.business.services.chat import inbound, items, reconcile

        user = self.users['finance']
        for n in range(11):
            self._unlinked_output(f'RULE-{n}', '100.00')
        Invoice.objects.create(
            partner=self.supplier,
            direction='input',
            invoice_number='UNKNOWN',
            invoice_date=TODAY,
            amount=Decimal('88.00'),
        )
        with patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}), patch.object(ai, 'ask') as model:
            reconcile.spoken_invoices(user, '匹配历史发票')
            first = ChatItem.objects.get(user=user, kind='invoice_link')
            self.assertEqual(len(first.payload['items']), 10)
            item, _, done = items.press(user, first.pk, 'next')
            self.assertTrue(done)
            inbound._after(user, item, 'next')
            second = ChatItem.objects.filter(user=user, kind='invoice_link').exclude(pk=first.pk).get()
            self.assertEqual(len(second.payload['items']), 1)
            _, result, done = items.press(user, second.pk, 'ok')
            self.assertTrue(done, result)
            model.assert_not_called()
        self.assertEqual(Invoice.objects.filter(sale__isnull=False).count(), 1)
        self.assertFalse(CompanyExpense.objects.exists())

    def test_invoice_batch_timeout_and_resume_do_not_hide_unsent_rows(self):
        from apps.core import ai

        for i in range(27):
            Invoice.objects.create(
                direction='input',
                invoice_type='vat_normal',
                invoice_number=f'BATCH-{i}',
                invoice_date=date.fromisoformat(TODAY),
                partner=self.supplier,
                amount=Decimal('15.00'),
            )
        path = 'invoices/ai-match/'
        self.post('warehouse', path, {}, status=403)
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': 'Test'}),
            patch.object(ai, 'ask', side_effect=ai.AIError('超时')),
        ):
            failed = self.post('finance', path, {})
        meta = failed['ai']
        self.assertEqual((meta['pending'], meta['retry'], meta['completed'], meta['error']), (22, 5, [], '超时'))
        self.assertEqual(sum(r['state'] == 'pending' for r in failed['unmatched']), 22)
        done = []

        def answer(*args, **kwargs):
            import ast

            batch = ast.literal_eval(args[1][0].splitlines()[1])
            return [
                {'results': [{'invoice_id': r['invoice_id'], 'action': 'none', 'reason': '历史票据'} for r in batch]}
            ]

        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': 'Test'}),
            patch.object(ai, 'ask', side_effect=answer),
        ):
            for _ in range(6):
                result = self.post('finance', path, {'completed': done})
                self.assertFalse(set(done) & set(result['ai']['submitted']))
                done.extend(result['ai']['completed'])
        self.assertEqual(len(set(done)), 27)
        self.assertEqual(result['ai']['pending'], 0)
        self.assertFalse(CompanyExpense.objects.exists())

    def test_explicit_foreign_po_is_not_sent_to_model_or_applied_as_an_expense(self):
        from apps.core import ai

        inv = Invoice.objects.create(
            direction='input',
            invoice_type='vat_normal',
            invoice_number='PO-CHECK',
            invoice_date=date.fromisoformat(TODAY),
            partner=self.supplier,
            amount=Decimal('99.00'),
            note='水电费 PO-987654321',
        )
        with patch.object(ai, 'ask') as ask:
            result = self.post('finance', 'invoices/ai-match/', {'use_ai': True})
            ask.assert_not_called()
        self.assertEqual(result['unmatched'][0]['state'], 'review')
        self.post(
            'finance',
            'invoices/ai-apply/',
            {'items': [{'invoice': inv.pk, 'action': 'company_expense', 'expense_category': 'utilities'}]},
            status=409,
        )
        self.assertFalse(CompanyExpense.objects.exists())

    def test_invoice_ai_splits_multi_purchase_and_converts_utility_invoice_to_expense(self):
        po1 = self.purchase(self.project, price='100', qty='2')  # 200
        po2 = self.purchase(self.project, price='150', qty='2')  # 300
        for po in (po1, po2):
            self.post(
                'warehouse',
                f'purchases/{po.pk}/receive/',
                {'lines': [{'line': po.lines.get().pk, 'quantity': '2'}], 'reason': '收货'},
            )
            rec = self.post(
                'purchase_manager',
                'reconciliations/',
                {
                    'entry': po.entry.pk,
                    'kind': 'settlement',
                    'counterparty_balance': str(po.entry.amount),
                    'approved_amount': str(po.entry.amount),
                    'basis': '对账',
                    'reason': '核对',
                },
                status=201,
            )
            self.post('finance', f'reconciliations/{rec["id"]}/confirm/', {'reason': '确认'})

        # 合开一张 500 元进项发票
        inv_combo = Invoice.objects.create(
            direction='input',
            invoice_type='vat_special',
            invoice_number='INV-COMBO-500',
            invoice_date=date.fromisoformat(TODAY),
            partner=self.supplier,
            amount=Decimal('500.00'),
            tax_amount=Decimal('57.52'),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        # 物业水电进项发票（无采购单）
        utility_partner = Partner.objects.create(code='S-ELEC', name='园区物业供电服务部', kind='supplier')
        inv_util = Invoice.objects.create(
            direction='input',
            invoice_type='vat_normal',
            invoice_number='INV-UTIL-880',
            invoice_date=date.fromisoformat(TODAY),
            partner=utility_partner,
            amount=Decimal('880.00'),
            tax_amount=Decimal('25.63'),
            note='8月园区物业电费',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )

        with (
            patch('apps.core.ai.status', return_value={'ready': True, 'name': 'FakeAI'}),
            patch(
                'apps.core.ai.ask',
                return_value=[
                    {
                        'results': [
                            {
                                'invoice_id': inv_combo.pk,
                                'action': 'allocate_purchases',
                                'target_id': None,
                                'entry_id': None,
                                'allocations': [
                                    {'purchase': po1.pk, 'amount': '200.00'},
                                    {'purchase': po2.pk, 'amount': '300.00'},
                                ],
                                'expense_category': '',
                                'confidence': 'high',
                                'reason': '两张已对账采购单合计 500 元',
                            }
                        ]
                    }
                ],
            ),
        ):
            analyzed = self.post('finance', 'invoices/ai-match/', {'use_ai': True})

        by_inv = {r['invoice']: r for r in analyzed['results']}
        self.assertEqual(by_inv[inv_util.pk]['action'], 'company_expense')
        self.assertEqual(by_inv[inv_combo.pk]['action'], 'allocate_purchases')

        applied = self.post(
            'finance',
            'invoices/ai-apply/',
            {
                'items': [
                    {
                        'invoice': r['invoice'],
                        'action': r['action'],
                        'target': r['target'],
                        'entry': r['entry'],
                        'allocations': r['allocations'],
                        'expense_category': r['expense_category'],
                    }
                    for r in analyzed['results']
                ]
            },
        )
        self.assertEqual((applied['linked_count'], applied['expense_count']), (1, 1))
        self.assertEqual(InvoiceAllocation.objects.filter(invoice=inv_combo).count(), 2)
        self.assertTrue(CompanyExpense.objects.filter(amount=Decimal('880.00')).exists())
        Invoice.objects.filter(pk=inv_util.pk).update(note='旧备注' * 160)
        self.post(
            'finance',
            'invoices/ai-apply/',
            {'items': [{'invoice': inv_util.pk, 'action': 'company_expense', 'expense_category': 'utilities'}]},
            status=409,
        )
        self.post('finance', 'invoices/match/', {'links': [{'invoice': inv_util.pk, 'purchase': po1.pk}]}, status=409)
        review = self.get('finance', 'invoices/match/')
        self.assertEqual(review['expense_review'][0]['invoice'], inv_util.pk)
        self.assertNotIn(inv_util.pk, [r['invoice'] for r in review['results'] + review['unmatched']])
        self.assertEqual(CompanyExpense.objects.filter(amount=Decimal('880.00')).count(), 1)

    def test_item_alias_memory_reference_prices_and_smart_bom_split(self):
        item_new = Item.objects.create(code='I-UNPRICED', name='非标夹爪固定块', part_type='custom')
        # 闭环记住别名后，material_match.find 直接 0 Token 命中
        self.post('purchaser', f'items/{self.item.pk}/learn-alias/', {'alias': '松下A6伺服马达400W'})
        found = material_match.find({'name': '松下A6伺服马达400W'})
        self.assertTrue(any(m['id'] == self.item.pk and m['verdict'] == 'same' for m in found))

        PriceAgreement.objects.create(
            supplier=self.supplier,
            item=self.item,
            unit_price=Decimal('680.00'),
            valid_from=date.fromisoformat(TODAY),
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        # 仓管无权查看参考单价，采购可读有效协议价与历史价
        self.get('warehouse', f'items/reference-prices/?ids={self.item.pk}', status=403)
        ref = self.get('purchaser', f'items/reference-prices/?ids={self.item.pk}')
        self.assertEqual(ref['prices'][str(self.item.pk)]['agreement_price'], '680.0000')

        b1 = BOMLine.objects.create(
            project=self.project,
            assembly_unit='上料单元',
            item=self.item,
            quantity=Decimal('3'),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        b2 = BOMLine.objects.create(
            project=self.project,
            assembly_unit='夹紧单元',
            item=item_new,
            quantity=Decimal('2'),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        plan = self.get('purchaser', f'projects/{self.project.pk}/smart-split/')
        self.assertEqual(len(plan['buckets']), 1)
        self.assertEqual(plan['buckets'][0]['supplier'], self.supplier.pk)
        self.assertEqual(len(plan['unassigned']), 1)

        created = self.post(
            'purchaser',
            f'projects/{self.project.pk}/smart-split/',
            {
                'buckets': [
                    {
                        'supplier': self.supplier.pk,
                        'due_date': TODAY,
                        'lines': [
                            {
                                'item': self.item.pk,
                                'bom_line': b1.pk,
                                'quantity': '3',
                                'unit_price': '680.00',
                            }
                        ],
                    }
                ],
                'inquiry': {
                    'title': '非标待询价件',
                    'lines': [{'item': item_new.pk, 'bom_line': b2.pk, 'quantity': '2'}],
                },
            },
        )
        self.assertEqual(created['purchase_count'], 1)
        self.assertIsNotNone(created['inquiry'])

    def test_multi_source_quote_ai_compare_and_batch_register(self):
        sup2 = Partner.objects.create(code='S2', name='华南精密机加厂', kind='supplier')
        inq = Inquiry.objects.create(
            project=self.project,
            title='伺服采购比价',
            kind='standard',
            status='open',
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )
        InquiryLine.objects.create(
            inquiry=inq,
            item=self.item,
            quantity=Decimal('4'),
            created_by=self.users['purchaser'],
            updated_by=self.users['purchaser'],
        )

        def fake_ask(system, contents, schema, **kwargs):
            text = contents[0]
            price = '520' if '华南' in text else '560'
            days = '3天' if '华南' in text else '7天'
            return [
                {
                    'supplier': '华南精密机加厂' if '华南' in text else self.supplier.name,
                    'currency': 'CNY',
                    'tax_text': '以上价格含13%增值税',
                    'price_header': '含税单价',
                    'tax_rate': '13%',
                    'valid_until': '',
                    'payment_terms': '',
                    'lead_time': days,
                    'lines': [
                        {
                            'code': self.item.code,
                            'name': self.item.name,
                            'specification': self.item.specification,
                            'brand': self.item.brand,
                            'unit': self.item.unit,
                            'quantity': '4',
                            'unit_price': price,
                            'tax_rate': '13%',
                            'lead_time': days,
                        }
                    ],
                }
            ]

        with (
            patch('apps.core.ai.status', return_value={'ready': True, 'name': 'FakeAI'}),
            patch('apps.core.ai.ask', side_effect=fake_ask),
        ):
            cmp_res = self.post(
                'purchaser',
                f'inquiries/{inq.pk}/ai-compare/',
                {
                    'text_quotes': [
                        {'supplier': self.supplier.pk, 'content': '伺服电机 4台 单价560含税 7天交货'},
                        {'supplier': sup2.pk, 'content': '华南报价：伺服电机 4台 520含13税 3天到'},
                    ]
                },
            )
        self.assertEqual(cmp_res['recommendation']['best_overall_supplier'], sup2.name)
        saved = self.post(
            'purchaser',
            f'inquiries/{inq.pk}/ai-register-quotes/',
            {
                'quotes': [
                    {'supplier': s['supplier'], 'lead_days': s['lead_days'], 'lines': s['lines']}
                    for s in cmp_res['suppliers']
                ]
            },
        )
        self.assertEqual(saved['saved_count'], 2)
        self.assertEqual(inq.quotes.count(), 2)

    def test_cross_po_delivery_fifo_split_and_atomic_multi_receive(self):
        po1 = self.purchase(self.project, price='100', qty='3')
        po2 = self.purchase(self.project, price='100', qty='4')
        fake_read = {
            'supplier': self.supplier.name,
            'number': 'DN-20260909',
            'date': TODAY,
            'order': '',
            'lines': [
                {
                    'code': self.item.code,
                    'name': self.item.name,
                    'specification': self.item.specification,
                    'unit': self.item.unit,
                    'quantity': '5',
                }
            ],
        }
        upload = SimpleUploadedFile('delivery.png', ai.VISION_SAMPLE, content_type='image/png')
        fake_page = ai_documents.Page(ai.VISION_SAMPLE, 'image/png', '')
        with patch('apps.business.services.ai_documents._ask', return_value=([fake_page], [fake_read])):
            parsed = paper_reading.read_delivery(self.users['warehouse'], upload)

        self.assertIsNotNone(parsed.get('combined'))
        orders = parsed['combined']['orders']
        self.assertEqual(len(orders), 2)
        self.assertEqual((orders[0]['lines'][0]['quantity'], orders[1]['lines'][0]['quantity']), ('3', '2'))

        # 采购员不能执行仓库跨单收货，仓管可以一次原子合并收货
        self.post(
            'purchaser',
            'purchases/receive-multi/',
            {
                'location': '主仓',
                'orders': [{'purchase': o['id'], 'lines': o['lines']} for o in orders],
            },
            status=403,
        )
        recv = self.post(
            'warehouse',
            'purchases/receive-multi/',
            {
                'location': '主仓',
                'orders': [{'purchase': o['id'], 'lines': o['lines']} for o in orders],
            },
        )
        self.assertEqual(recv['count'], 2)
        po1.refresh_from_db()
        po2.refresh_from_db()
        self.assertEqual((po1.status, po2.status), ('received', 'partial'))

    def test_drawing_omnidrop_fast_time_logging_and_budget_suggestion(self):
        # 1) 图纸万能投递识别标题栏并给出新建物料卡片
        engineer = self.users['mechanical_engineer']
        msg = ChatMessage.objects.create(
            msgid='web-dwg-1',
            user=engineer,
            filename='夹爪底座图纸.pdf',
            created_by=engineer,
            updated_by=engineer,
        )
        msg.file.save('dwg.pdf', SimpleUploadedFile('dwg.pdf', b'%PDF-1.4 fake', content_type='application/pdf'))
        with patch(
            'apps.business.services.title_block.read_upload',
            return_value={
                'fields': {
                    'drawing_number': 'ATM-2609-01',
                    'drawing_revision': 'A',
                    'name': '夹爪底座',
                    'material': '6061铝合金',
                    'surface_treatment': '本色阳极',
                },
                'suggested_unit': '件',
                'suggested_spec': '6061铝合金 / 本色阳极',
                'existing': None,
                'notices': [],
            },
        ):
            with items.capture():
                reply = papers.handle(engineer, msg.pk, papers.DRAWING)
        self.assertIn('标题栏', str(reply))
        card = ChatItem.objects.filter(user=engineer, kind='newitem').latest('id')
        self.assertIn('ATM-2609-01', card.detail)

        # 2) 0 Token 分段快捷报工（未启用 AI 也能直接生成确认卡并批量入账）
        proj2 = Project.objects.create(
            code='A2618',
            name='焊接工作站',
            customer=self.customer,
            manager=self.users['manager'],
            status='active',
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        member = self.users['member']
        self.project.members.add(member)
        proj2.members.add(member)
        t1 = Task.objects.create(
            project=self.project,
            kind='assembly',
            title='机架总装',
            assignee=member,
            status='open',
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        t2 = Task.objects.create(
            project=proj2,
            kind='test',
            title='视觉联调',
            assignee=member,
            status='open',
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        said = ChatMessage.objects.create(
            msgid='web-hrs-1',
            user=member,
            text=f'报工 {self.project.code} 装配 4h，A2618 调试 4h',
            created_by=member,
            updated_by=member,
        )
        with items.capture():
            ans = inbound.respond(member, said)
        self.assertIn('分段工时卡片', str(ans))
        batch_card = ChatItem.objects.filter(user=member, kind='hours_batch', status='open').latest('id')
        _, done_txt, finished = items.press(member, batch_card.pk, 'ok')
        self.assertTrue(finished)
        self.assertIn('8 小时', done_txt)
        self.assertEqual(TimeDraft.objects.filter(user=member, task__in=[t1, t2]).count(), 2)

        # 3) 历史对标预算草案自动检测 0 时薪干系人且不低于 BOM 底线
        BOMLine.objects.create(
            project=self.project,
            assembly_unit='主机构',
            item=self.item,
            quantity=Decimal('5'),
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        sug = self.get('manager', f'projects/{self.project.pk}/budget-suggestion/')
        self.assertGreater(Decimal(sug['suggested']['total']), Decimal('0'))
        self.assertTrue(len(sug['zero_rate_members']) >= 1)
        self.assertTrue(any('0 元/小时' in w for w in sug['warnings']))

    def test_ask_data_cross_datasets_privacy_insight_and_exceptions_radar_isolation(self):
        self.customer.name = '深圳星辰光电科技有限公司'
        self.customer.save(update_fields=['name'])
        # 制造四流、大额待认领进账（80,000）与零时薪工时记录
        self._bank(counterparty='某大客户打款', amount=Decimal('80000.00'), reason='设备款', project=None)
        task = Task.objects.create(
            project=self.project,
            kind='design',
            title='机构设计',
            assignee=self.users['manager'],
            status='open',
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        TimeEntry.objects.create(
            task=task,
            user=self.users['manager'],
            date=date.fromisoformat(TODAY),
            hours=Decimal('16.00'),
            hourly_cost=Decimal('0.00'),
            cost=Decimal('0.00'),
            reason='设计出图',
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )

        # 1) ask_data 权限隔离：仓管看不到 four_flow / budget_variances / price_changes；财务全可见
        wh_avail = ask_data._available(self.users['warehouse'])
        for secret_ds in ('four_flow', 'budget_variances', 'price_changes'):
            self.assertNotIn(secret_ds, wh_avail)
        fin_avail = ask_data._available(self.users['finance'])
        for ds in ('four_flow', 'budget_variances', 'price_changes'):
            self.assertIn(ds, fin_avail)

        # 验证 summarize=True 时发给 AI 的 top_rows 已把客户名称替换为脱敏代号，绝不外发真实客户名
        captured_prompts = []

        def fake_ai_ask(system, contents, schema, **kwargs):
            purpose = kwargs.get('purpose')
            if purpose == 'data-question':
                return [
                    {
                        'answerable': True,
                        'reason': '',
                        'title': '四流合一缺口',
                        'dataset': 'four_flow',
                        'filters': [],
                        'columns': ['project_code', 'customer_name', 'contract_amount', 'gap_total'],
                        'group_by': [],
                        'measures': [],
                        'sort_by': 'gap_total',
                        'descending': True,
                        'limit': 20,
                    }
                ]
            captured_prompts.append(contents[0])
            return [{'insight': '当前共 1 个在执行项目，建议及时跟进开票与回款闭环。'}]

        with (
            patch('apps.core.ai.status', return_value={'ready': True, 'name': 'FakeAI'}),
            patch('apps.core.ai.ask', side_effect=fake_ai_ask),
        ):
            res = self.post('finance', 'ask/', {'question': '查看各项目四流缺口', 'summarize': True})

        self.assertTrue(res['answered'])
        self.assertIn('闭环', res['insight'])
        self.assertEqual(len(captured_prompts), 1)
        self.assertNotIn(self.customer.name, captured_prompts[0])
        self.assertIn('客户名称#1', captured_prompts[0])

        # 2) exceptions_radar 新分类及每日早报非金额岗位隔离
        fin_radar = exceptions_radar.radar(self.users['finance'])
        fin_cats = {c['key'] for c in fin_radar['categories']}
        self.assertTrue({'unclaimed_bank_inflow', 'unbudgeted_project', 'zero_rate_labor'} <= fin_cats)

        pur_radar = exceptions_radar.radar(self.users['purchaser'])
        pur_cats = {c['key'] for c in pur_radar['categories']}
        self.assertFalse(pur_cats & {'unclaimed_bank_inflow', 'unbudgeted_project', 'zero_rate_labor'})
