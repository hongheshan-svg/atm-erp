"""付款凭证识别：只填表、不入账；户名不符、重复、失败的凭证都要说清楚。数据均为虚构。"""

from django.test import TestCase

from apps.business.models import BankAccount, Payment
from apps.core.models import AuditLog, Company

from .test_layouts import RecognitionFixtures
from .test_monthly_payment import PAY, ConfirmedMonth
from .test_paper_reading import photo

OWN = '6222000011110379'


class VoucherTests(ConfirmedMonth, RecognitionFixtures, TestCase):
    url = PAY + 'read/'

    def setUp(self):
        super().setUp()
        self.confirmed_month()
        Company.objects.filter(pk=1).update(name='示例自动化有限公司')
        BankAccount.objects.create(account=OWN, alias='基本户')

    def voucher(self, **values):
        return {
            'kind': 'bank', 'number': 'FLOW-001', 'receipt_number': 'R-9', 'sub_range': '', 'date': self.today,
            'amount': '300.00', 'amount_words': '叁佰元整', 'payer_name': '示例自动化有限公司', 'payer_account': OWN,
            'payee_name': self.supplier.name, 'payee_account': '', 'status': '交易成功', **values,
        }  # fmt: skip

    def note(self, **values):
        bill = {'kind': 'bank_acceptance', 'number': '5' * 30, 'receipt_number': '', 'amount': '200.00'}
        return self.voucher(**{**bill, 'amount_words': '', **values})

    def read(self, *vouchers, role='finance', status=200, tail=b''):
        self.answer = {'vouchers': list(vouchers)}
        return self.upload(
            self.url, photo(tail=tail), role=role, status=status, supplier=self.supplier.pk, month=self.month
        )

    def warnings(self, tail, **values):
        return '；'.join(self.read(self.voucher(**values), tail=tail)['lines'][0]['warnings'])

    def test_vouchers_fill_the_form_and_the_filled_form_can_be_saved(self):
        found = self.read(self.voucher(payer_account='6222****0379'), self.note())
        self.assertEqual(found['skipped'], [])
        rows = [(row['method'], row['amount'], row['account'], row['reference']) for row in found['lines']]
        self.assertEqual(rows, [('bank', '300.00', OWN, 'FLOW-001'), ('bank_acceptance', '200.00', '', '5' * 30)])
        self.assertEqual(found['lines'][0]['warnings'], ['图片识别，请对照原件核对号码和金额'])
        self.assertFalse(Payment.objects.exists())
        self.assertNotIn('FLOW-001', str(AuditLog.objects.get(operation='ai.ask').detail))
        self.pay(
            [{key: row[key] for key in ('method', 'amount', 'date', 'account', 'reference')} for row in found['lines']]
        )
        # 登记后再传同一份凭证，不再填入。
        again = self.read(self.voucher(), self.note(), tail=b'2')
        self.assertEqual(again['lines'], [])
        self.assertTrue(all('请勿重复登记' in text for text in again['skipped']))

    def test_records_already_in_the_system_are_selected(self):
        bank, bill = self.bank(account=OWN), self.bill()
        # 回单流水号和银行流水写法不同，靠同账户、同日、同金额认出来。
        found = self.read(self.voucher(), self.note(number=bill.bill_no))['lines']
        self.assertEqual([row.get('source') for row in found], [bank, bill.pk])
        self.assertIn('流水号对不上', '；'.join(found[0]['warnings']))
        self.pay(
            [
                {'method': 'bank', 'amount': '300', 'bank': bank},
                {'method': 'bank_acceptance', 'amount': '200', 'bill': bill.pk},
            ]
        )
        again = self.read(self.voucher(number='BANK-1'), self.note(number=bill.bill_no), tail=b'2')
        self.assertEqual((again['lines'], len(again['skipped'])), ([], 2))
        self.assertIn('已经全部核销过', again['skipped'][0])

    def test_record_of_another_supplier_is_not_filled(self):
        self.bank(account=OWN, counterparty='别的供应商', reference='FLOW-001')
        found = self.read(self.voucher())
        self.assertEqual(found['lines'], [])
        self.assertIn('对不上', found['skipped'][0])

    def test_wrong_payee_and_changed_account_are_flagged(self):
        self.supplier.bank_account = '1111 2222 3333'
        self.supplier.save()
        self.assertIn('和供应商名称不一致', self.warnings(b'1', payee_name='陌生公司'))
        self.assertIn('没有读出收款户名', self.warnings(b'2', payee_name=''))
        self.assertIn('按档案里的电话核实', self.warnings(b'3', payee_account='999922223333'))
        self.assertIn('按档案里的电话核实', self.warnings(b'4', payee_account='1111****9999'))
        self.assertNotIn('核实', self.warnings(b'5', payee_account='1111-2222-3333'))
        self.assertNotIn('核实', self.warnings(b'6', payee_account='****3333'))
        self.assertIn('不是本公司', self.warnings(b'7', payer_name='某某个人'))

    def test_unclear_values_stay_empty(self):
        row = self.read(
            self.voucher(number='FLOW-?1', receipt_number='', amount='3?0', amount_words='', date='', payer_account='')
        )['lines'][0]
        self.assertEqual((row['reference'], row['amount'], row['date'], row['account']), ('', '', '', ''))
        text = '；'.join(row['warnings'])
        for words in ('看不清', '没有读出金额', '没有读出流水号', '没有读出日期', '付款账号没有对上'):
            self.assertIn(words, text)
        self.assertIn('大写金额是 500.00', self.warnings(b'1', amount_words='伍佰元整'))
        self.assertIn('只有回单编号', self.warnings(b'2', number=''))
        self.assertIn('晚于今天', self.warnings(b'3', date='2999-01-01'))
        self.assertIn('处理中', self.warnings(b'4', status='处理中'))

    def test_failed_incoming_and_other_papers_are_left_out(self):
        found = self.read(
            self.voucher(status='交易失败'),
            self.voucher(number='IN-1', payer_name=self.supplier.name, payee_name='示例自动化有限公司'),
            self.voucher(kind='none'),
        )
        self.assertEqual((found['lines'], len(found['skipped'])), ([], 2))
        self.assertIn('不是付款', found['skipped'][1])
        self.read(self.voucher(kind='none'), status=400, tail=b'2')

    def test_only_finance_reads_and_other_suppliers_are_not_sent(self):
        for role in ('purchaser', 'general_manager'):
            self.read(self.voucher(), role=role, status=403)
        self.assertEqual(self.ai.requests, [])
        self.read(self.voucher())
        # 供应商资料和可付金额只在程序里比对，不发给 AI。
        self.assertNotIn(self.supplier.name, self.sent())
