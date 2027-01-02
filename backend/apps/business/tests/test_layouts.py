"""AI 认列与 PDF、图片识别：外来格式的表格、对账单和发票怎么读进来，哪些情况必须由人核对。数据均为虚构。"""

import io
import json
import uuid
from decimal import Decimal

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import Workbook
from rest_framework.exceptions import ValidationError

from apps.business.models import (
    AcceptanceBill,
    BankRecord,
    BOMLine,
    HRAttendanceRecord,
    HRPayrollItem,
    HRPayrollPeriod,
    Invoice,
    Item,
    Partner,
    Payment,
)
from apps.business.services import sheets
from apps.business.services.ai_documents import capital_amount
from apps.core.models import AuditLog, Company, ImportLayout
from apps.core.tests.ai_server import FakeAI, configure

from .test_commercial_chain import freeze_today
from .test_inbox import ACCOUNT, InboxFixtures, bank_file
from .test_tax_invoices import BUYER, OWN, number

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 40


def book(rows, name='外来.xlsx', title='明细', extra=None, merge=()):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    for area in merge:
        sheet.merge_cells(area)
    if extra:
        workbook.create_sheet('封面').append(extra)
    stream = io.BytesIO()
    workbook.save(stream)
    return SimpleUploadedFile(name, stream.getvalue())


def pdf(lines):
    """只有英文数字的一页 PDF，带可以提取的文字。"""
    text = 'BT /F1 11 Tf 40 780 Td 16 TL ' + ' '.join(f'({line}) Tj T*' for line in lines) + ' ET'
    parts = [
        '<< /Type /Catalog /Pages 2 0 R >>',
        '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R '
        '/Resources << /Font << /F1 5 0 R >> >> >>',
        f'<< /Length {len(text)} >>\nstream\n{text}\nendstream',
        '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    body, offsets = '%PDF-1.4\n', []
    for index, part in enumerate(parts, 1):
        offsets.append(len(body))
        body += f'{index} 0 obj\n{part}\nendobj\n'
    start = len(body)
    body += f'xref\n0 {len(parts) + 1}\n0000000000 65535 f \n' + ''.join(
        f'{offset:010d} 00000 n \n' for offset in offsets
    )
    body += f'trailer\n<< /Size {len(parts) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF'
    return body.encode()


def columns(sheet, row, **mapping):
    return {
        'sheet': sheet,
        'row': row,
        'columns': [
            {'field': field, 'columns': value if isinstance(value, list) else [value]}
            for field, value in mapping.items()
        ],
    }


class RecognitionFixtures(InboxFixtures):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.answer = None
        self.ai = self.enterContext(
            FakeAI(lambda body, path: self.answer(body) if callable(self.answer) else self.answer)
        )
        configure(self.ai.url)

    def upload(self, url, file, status=200, role='finance', **extra):
        file.seek(0)
        response = self.clients[role].post(
            f'/api/business/{url}', {'file': file, **extra}, format='multipart', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def sent(self):
        return json.dumps([request['body'] for request in self.ai.requests], ensure_ascii=False)


class ColumnRecognitionTests(RecognitionFixtures, TestCase):
    rows = [
        ['供应商报价明细表'],
        ['品名', '型号规格', '厂家', '计量'],
        ['测试气缸', 'SC50x100', '亚德客', '件'],
        ['合计', None, None, 2],
    ]
    mapping = columns('明细', 2, name=0, specification=1, brand=2, unit=3)

    def test_foreign_table_is_read_by_the_program_and_remembered_after_confirmation(self):
        self.answer = self.mapping
        file = book(self.rows)
        result = self.upload('items/import-file/', file, role='admin')
        seen = result['recognized']
        self.assertEqual((seen['by'], seen['confirmed'], seen['header_row']), ('ai', False, 2))
        self.assertEqual(result['errors'], [])
        self.assertEqual([row['row'] for row in result['rows']], [3])
        self.assertIn('第 4 行是“合计”', seen['notices'][0]['message'])
        self.post('admin', 'items/import-confirm/', {'token': result['token']})
        item = Item.objects.get(name='测试气缸')
        self.assertEqual((item.specification, item.brand), ('SC50x100', '亚德客'))
        layout = ImportLayout.objects.get()
        self.assertEqual((layout.confirmed, layout.confirmed_by), (True, self.users['admin']))
        # 只记表头，不记业务数据。
        self.assertNotIn('测试气缸', json.dumps([layout.headers, layout.columns], ensure_ascii=False))
        again = self.upload('items/import-file/', book([*self.rows[:2], ['另一个', 'X1', '厂', '件']]), role='admin')
        self.assertEqual((again['recognized']['by'], again['recognized']['confirmed']), ('memory', True))
        self.assertEqual(len(self.ai.requests), 1)
        # 关掉 AI，确认过的格式照样能用；没见过的格式回到原来的提示。
        configure(self.ai.url, enabled=False)
        self.upload('items/import-file/', book(self.rows), role='admin')
        other = self.upload('items/import-file/', book([['甲', '乙', '丙'], [1, 2, 3]]), status=400, role='admin')
        self.assertIn('表头与当前导入入口不一致', str(other))

    def test_person_can_correct_the_columns_and_fill_missing_fields(self):
        self.answer = columns('明细', 2, name=1, specification=0, brand=2)
        file = book(self.rows)
        wrong = self.upload('items/import-file/', file, role='admin')['recognized']
        self.assertEqual({c['key']: c['source'] for c in wrong['columns']}['name'], [1])
        fixed = {
            'sheet': '明细',
            'header_row': 2,
            'columns': {'name': [0], 'specification': [1]},
            'defaults': {'unit': '套'},
        }
        result = self.upload('items/import-file/', file, role='admin', mapping=json.dumps(fixed))
        self.assertEqual((result['recognized']['by'], result['rows'][0]['data']['unit']), ('user', '套'))
        self.assertEqual(result['rows'][0]['data']['name'], '测试气缸')
        for bad in (
            {**fixed, 'columns': {'name': [99]}},
            {**fixed, 'columns': {'nope': [0]}},
            {**fixed, 'columns': {'name': [0], 'brand': [0]}},
            {**fixed, 'sheet': '没有'},
            'not json',
        ):
            text = bad if isinstance(bad, str) else json.dumps(bad)
            self.upload('items/import-file/', file, status=400, role='admin', mapping=text)
        # 预览之后别人改了对应关系，旧预览确认时不能把新的对应关系标成“已确认”。
        self.upload('items/import-file/', file, role='admin', mapping=json.dumps({**fixed, 'columns': {'name': [1]}}))
        self.post('admin', 'items/import-confirm/', {'token': result['token']})
        self.assertFalse(ImportLayout.objects.get().confirmed)

    def test_unusable_answers_never_import_anything(self):
        file = book(self.rows)
        for answer in (
            columns('明细', 0),
            columns('不存在', 2, name=0) | {'row': 99},
            columns('明细', 2, name=50),
            columns('明细', 2),
        ):
            self.answer = answer
            self.assertIn('核对文件和导入入口', str(self.upload('items/import-file/', file, status=400, role='admin')))
        self.answer = (500, 'down')
        self.assertIn('暂时不可用', str(self.upload('items/import-file/', file, status=400, role='admin')))
        self.assertEqual(ImportLayout.objects.count(), 0)

    def test_system_template_and_wrong_entry_never_ask_ai(self):
        head = ['往来单位', '类型', '联系人', '电话', '采购账期', '自定义月结天数', '地址', '往来单位编码']
        result = self.upload('partners/import-file/', book([head, ['新客户', '客户']]), role='admin')
        self.assertIsNone(result['recognized'])
        self.assertIn('模板，请到', str(self.upload('items/import-file/', book([head]), status=400, role='admin')))
        self.assertEqual(self.ai.requests, [])

    def test_names_become_codes_only_when_unique(self):
        Item.objects.create(code='M-1', name='唯一件', unit='件')
        for code in ('M-2', 'M-3'):
            Item.objects.create(code=code, name='重名件', unit='件')
        self.answer = columns('明细', 1, item=0, quantity=1, unit_cost=2)
        rows = [['货品', '实盘', '单价(元)'], ['唯一件', '1,200', '￥3.5'], ['重名件', 5, 1]]
        result = self.upload('stocks/import-file/', book(rows), role='admin')
        first, second = (row['data'] for row in result['rows'])
        self.assertEqual((first['item'], first['quantity'], first['unit_cost']), ('M-1', '1200', '3.5'))
        self.assertEqual(second['item'], '重名件')
        self.assertEqual([error['row'] for error in result['errors']], [3])

    def test_ten_thousand_yuan_and_damaged_numbers_are_refused(self):
        self.answer = columns('明细', 1, item=0, quantity=1, unit_cost=2)
        text = str(self.upload('stocks/import-file/', book([['货', '数', '成本（万元）'], ['a', 1, 2]]), 400, 'admin'))
        self.assertIn('单位是万元', text)
        text = str(self.upload('stocks/import-file/', book([['货', '数', '成本'], [1.23e18, 1, 2]]), 400, 'admin'))
        self.assertIn('末位不准确', text)

    def test_bom_from_a_design_tool(self):
        self.answer = columns('明细', 1, name=1, specification=2, quantity=3, unit=4)
        rows = [['序', '零件', '型号', '件数', '单'], [1, '直线导轨', 'HGR20', 4, '根']]
        result = self.upload(f'projects/{self.project.pk}/import-preview/', book(rows), role='admin')
        # 外来文件没有产品编码类别，由人给整份文件统一填一个。
        self.assertIn('产品编码类别', result['errors'][0]['message'])
        seen = result['recognized']
        chosen = {
            'sheet': seen['sheet'],
            'header_row': seen['header_row'],
            'columns': {column['key']: column['source'] for column in seen['columns']},
            'defaults': {
                'product_category': next(
                    label for value, label in Item.ProductCategory.choices if value.startswith('2')
                )
            },
        }
        url = f'projects/{self.project.pk}/import-preview/'
        result = self.upload(url, book(rows), role='admin', mapping=json.dumps(chosen))
        self.assertTrue(result['can_import'], result['errors'])
        self.post('admin', f'projects/{self.project.pk}/bom-import-confirm/', {'token': result['token']})
        self.assertEqual(BOMLine.objects.get(item__name='直线导轨').quantity, 4)
        self.assertTrue(ImportLayout.objects.get(target='bom').confirmed)

    def test_only_headers_and_first_rows_are_sent_and_the_call_is_audited(self):
        self.answer = self.mapping
        rows = [*self.rows[:3], *([f'零件{n}', 'S', 'B', '件'] for n in range(40))]
        self.upload('items/import-file/', book(rows), role='admin')
        self.assertIn('零件5', self.sent())
        self.assertNotIn('零件30', self.sent())
        log = AuditLog.objects.get(operation='ai.ask').detail
        self.assertEqual((log['file'], log['provider']), ('外来.xlsx', 'custom'))
        self.assertNotIn('测试气缸', json.dumps(log, ensure_ascii=False))


class ForeignBankTests(RecognitionFixtures, TestCase):
    head = ['日期', '摘要', '借方', '贷方', '结余', '对手方']
    answer_columns = columns('明细', 2, date=0, details=1, outgoing=2, incoming=3, balance=4, counterparty=5)

    def statement(self, *rows, name='农商行.xlsx'):
        return book([[f'账号：{ACCOUNT}'], self.head, *rows], name=name)

    def test_trial_foreign_bank_calls_recognizer_without_saving_or_posting(self):
        self.answer = self.answer_columns
        folder = self.folder(auto=True)
        url = f'inbox/folders/{folder}/upload/'
        sample = self.statement(['2026/9/1', '货款', None, 10000, 11000, '客户'])
        self.upload(url, sample, role='purchaser', status=403, trial='1')
        preview = self.upload(url, sample, trial='1')
        self.assertIn('2026-09-01 · 客户 · 10000', preview['sample'][0])
        self.assertIn('可导入', preview['sample'][0])
        self.assertNotIn('token', preview)
        self.assertFalse(BankRecord.objects.exists())
        self.assertFalse(Payment.objects.exists())

    def test_new_format_waits_for_one_check_then_runs_by_itself(self):
        self.answer = self.answer_columns
        folder = self.folder(auto=True)
        first = self.put(folder, self.statement(['2026/9/1', '货款', None, 10000, 11000, '客户']))
        self.assertEqual((first['status'], BankRecord.objects.count()), ('rejected', 0))
        self.assertIn('第一次收到这种格式', first['message'])
        seen = first['recognized']
        chosen = {
            'sheet': seen['sheet'],
            'header_row': seen['header_row'],
            'columns': {column['key']: column['source'] for column in seen['columns']},
        }
        done = self.act(first['id'], data={'mapping': chosen})
        self.assertEqual((done['status'], done['posted'], done['waiting']), ('done', 1, 0))
        self.assertEqual(Payment.objects.get().amount, 10000)
        # 同样表头的下一份不再问人，也不再问 AI。
        second = self.put(folder, self.statement(['2026/9/2', '手续费', 5, None, 10995, '银行']))
        self.assertEqual((second['status'], second['balance']), ('done', 'ok'))
        self.assertEqual(len(self.ai.requests), 1)
        self.assertEqual(BankRecord.objects.get(amount=-5).account, ACCOUNT)

    def test_same_transaction_from_two_formats_is_registered_once(self):
        folder = self.folder()
        self.put(folder, bank_file([('2026-09-01', '10000', '客户')]))
        self.answer = self.answer_columns
        file = self.statement(
            ['2026-09-01', '货款', None, 10000, 11000, '客户'], ['2026-09-02', '费', 5, None, 10995, '银']
        )
        result = self.upload('bank-records/import-file/', file)
        self.assertEqual([row['status'] for row in result['rows']], ['已导入（跳过）', '可导入'])
        # 同一天同样金额、余额不同的是另一笔。
        other = self.statement(['2026-09-01', '货款', None, 10000, 21000, '客户'])
        self.assertEqual(self.upload('bank-records/import-file/', other)['rows'][0]['status'], '可导入')

    def test_single_amount_column_needs_a_sign_or_direction(self):
        head = ['日期', '金额', '标志', '结余']
        self.answer = columns('明细', 1, date=0, amount=1, direction=2, balance=3)
        rows = [head, ['20260901', 100, '贷', 1100], ['20260902', 20, '借', 1080]]
        result = self.upload('bank-records/import-file/', book(rows), account=ACCOUNT)
        self.assertEqual([Decimal(row['data']['amount']) for row in result['rows']], [100, -20])
        odd = self.upload('bank-records/import-file/', book([head, ['20260901', 1, '冲', 1]]), account=ACCOUNT)
        self.assertIn('看不懂收支方向', str(odd['errors']))
        ImportLayout.objects.all().delete()
        self.answer = columns('明细', 1, date=0, amount=1, balance=3)
        text = self.upload('bank-records/import-file/', book(rows), 400, account=ACCOUNT)
        self.assertIn('分不清收入和支出', str(text))

    def test_missing_own_account_asks_for_it(self):
        self.answer = columns('明细', 1, date=0, outgoing=1, incoming=2, balance=3)
        file = book([['日期', '支', '收', '余'], ['2026-09-01', None, 1, 2]])
        self.assertIn('account_required', self.upload('bank-records/import-file/', file, 400))

    def test_scanned_statement_is_registered_but_never_posted_by_itself(self):
        table = [self.head, ['2026-09-01', '货款', '', '10000.00', '11000.00', '客户']]

        def answer(body):
            if 'image_url' in json.dumps(body):
                return {'lines': [f'账号：{ACCOUNT}'], 'tables': [{'rows': table}]}
            return {**self.answer_columns, 'sheet': '表1'}

        self.answer = answer
        folder = self.folder(auto=True)
        first = self.put(folder, SimpleUploadedFile('照片.png', PNG))
        seen = first['recognized']
        self.assertTrue(seen['scanned'])
        chosen = {'sheet': seen['sheet'], 'header_row': seen['header_row']}
        chosen['columns'] = {column['key']: column['source'] for column in seen['columns']}
        done = self.act(first['id'], data={'mapping': chosen})
        self.assertEqual((done['status'], done['posted'], done['ready']), ('done', 0, 1))
        self.assertEqual(self.act(first['id'], data={'post': True})['posted'], 1)

    def test_pictures_are_not_sent_until_the_admin_allows_it(self):
        configure(self.ai.url, documents=False)
        result = self.put(self.folder(), SimpleUploadedFile('照片.png', PNG))
        self.assertIn('管理员还没有允许', result['message'])
        self.assertEqual(self.ai.requests, [])


class InvoiceDocumentTests(RecognitionFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(freeze_today('2026-12-01'))
        Company.objects.filter(pk=1).update(name=OWN[1], tax_id=OWN[0])
        Partner.objects.create(code='TAX-C', name=BUYER[1], kind='customer', tax_id=BUYER[0])

    def invoice(self, **changes):
        row = {
            'number': number(7), 'code': '', 'date': '2026-09-01', 'type': '电子发票（增值税专用发票）',
            'seller_name': OWN[1], 'seller_tax_id': OWN[0], 'buyer_name': BUYER[1], 'buyer_tax_id': BUYER[0],
            'net': '1000.00', 'tax': '130.00', 'total': '1130.00', 'total_words': '壹仟壹佰叁拾圆整',
            'rate': '13%', 'note': '',
        }  # fmt: skip
        return {'invoices': [{**row, **changes}]}

    def text_pdf(self, total='1130.00'):
        return SimpleUploadedFile(
            '发票.pdf', pdf([number(7), OWN[0], BUYER[0], '1000.00 130.00', f'TOTAL {total}', 'electronic invoice'])
        )

    def test_scanned_invoice_trial_cannot_book_even_with_auto_post_on(self):
        self.answer = self.invoice()
        folder = self.folder('invoice', auto=True)
        result = self.upload(f'inbox/folders/{folder}/upload/', SimpleUploadedFile('发票.png', PNG), trial='1')
        self.assertTrue(result['notes'])
        self.assertFalse(Invoice.objects.exists())

    def test_text_pdf_is_checked_digit_by_digit_then_registered(self):
        self.answer = self.invoice()
        result = self.put(self.folder('invoice', auto=True), self.text_pdf())
        self.assertEqual((result['status'], result['posted'], result['review']), ('done', 1, False), result['message'])
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.amount, invoice.tax_amount, invoice.invoice_number), (1130, 130, number(7)))

    def test_misread_or_scanned_invoice_waits_for_a_person(self):
        folder = self.folder('invoice', auto=True)
        self.answer = self.invoice(net='1000.00', tax='130.00', total='1130.00')
        misread = self.put(folder, self.text_pdf(total='1180.00'))
        self.assertEqual((misread['posted'], misread['ready']), (0, 1))
        self.assertIn('“1130.00”在文件原文里找不到', misread['message'])
        self.answer = self.invoice(number=number(8), total_words='壹仟壹佰捌拾圆整')
        words = self.put(folder, SimpleUploadedFile('照片.png', PNG))
        self.assertIn('大写金额是 1180.00，小写是 1130.00', words['message'])
        self.assertEqual(Invoice.objects.count(), 0)

    def test_foreign_invoice_list_uses_the_same_tax_rules(self):
        names = {'发票号码': 0, '开票日期': 1, '销方名称': 2, '购买方名称': 3, '金额': 4, '税额': 5, '发票状态': 6}
        self.answer = columns('明细', 1, **names)
        rows = [
            ['票号', '日期', '卖方', '买方', '未税', '税', '情况'],
            [number(1), '2026-09-01', OWN[1], BUYER[1], 1000, 130, '正常'],
            [number(2), '2026-09-01', OWN[1], BUYER[1], 1000, 130, '已作废'],
        ]
        result = self.upload('invoices/import-file/', book(rows))
        self.assertEqual([row['row'] for row in result['duplicate_rows']], [3])
        self.post('finance', 'invoices/import-confirm/', {'token': result['token']})
        self.assertEqual(Invoice.objects.get().invoice_number, number(1))
        self.assertTrue(ImportLayout.objects.get().confirmed)


class BillRecognitionTests(RecognitionFixtures, TestCase):
    header = ['票号', '票种', '收付', '票面', '日期', '对方单位', '状态']
    good = ['1' * 30, '银行承兑汇票', '收票', 50000, '2026-09-01', '甲公司', '背书已签收']
    mapping = dict(bill_no=0, bill_type=1, direction=2, amount=3, trade_date=4, counterparty=5)

    def test_bill_inbox_ai_columns_must_be_checked_and_do_not_trigger_automatic_booking(self):
        folder = self.folder('bills', auto=True)
        self.answer = columns('明细', 1, **self.mapping, process_result=6)
        file = book([self.header, self.good])
        result = self.put(folder, file)
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(result['recognized']['by'], 'ai')
        self.assertFalse(AcceptanceBill.objects.exists())
        mapping = {
            'sheet': '明细',
            'header_row': 1,
            'columns': {k: [v] for k, v in {**self.mapping, 'process_result': 6}.items()},
            'defaults': {},
        }
        waiting = self.act(result['id'], data={'mapping': mapping})
        self.assertEqual(waiting['ready'], 1)
        self.assertFalse(AcceptanceBill.objects.exists())
        done = self.act(result['id'], data={'post': True, 'review_id': waiting['review_id']})
        self.assertEqual(done['posted'], 1)
        self.assertEqual(AcceptanceBill.objects.get().bill_no, self.good[0])
        self.assertTrue(ImportLayout.objects.get(target='bills').confirmed)
        next_file = book([self.header, ['5' * 30, *self.good[1:]]])
        more = self.put(folder, next_file)
        self.assertEqual((more['status'], more['ready']), ('pending', 1))
        self.assertEqual(AcceptanceBill.objects.count(), 1)

    def test_only_signed_bills_are_registered(self):
        self.answer = columns('明细', 1, **self.mapping, process_result=6)
        file = book(
            [
                self.header,
                self.good,
                ['2' * 30, *self.good[1:6], '拒绝签收'],
                ['3' * 30, *self.good[1:6], '未成功'],
                ['4' * 30, *self.good[1:6], '待签收'],
            ]
        )
        result = self.upload('acceptance-bills/import-file/', file)
        self.assertEqual((result['errors'], result['summary']['skipped_invalid']), ([], 3))
        self.assertFalse(result['recognized']['confirmed'])
        self.post('finance', 'acceptance-bills/import-confirm/', {'token': result['token']}, status=200)
        self.assertEqual(AcceptanceBill.objects.get().bill_no, '1' * 30)
        self.assertTrue(ImportLayout.objects.get(target='bills').confirmed)

    def test_missing_result_needs_a_persons_statement_every_time(self):
        self.answer = columns('明细', 1, **self.mapping)
        file = book([self.header[:6], self.good[:6]])
        result = self.upload('acceptance-bills/import-file/', file)
        self.assertFalse(result['can_import'])
        self.assertIn('没有处理结果', result['errors'][0]['message'])
        checked = {
            'sheet': '明细',
            'header_row': 1,
            'columns': {key: [value] for key, value in self.mapping.items()},
            'defaults': {'process_result': '签收成功'},
        }
        result = self.upload('acceptance-bills/import-file/', file, mapping=json.dumps(checked))
        self.post('finance', 'acceptance-bills/import-confirm/', {'token': result['token']}, status=200)
        again = self.upload('acceptance-bills/import-file/', book([self.header[:6], ['5' * 30, *self.good[1:6]]]))
        self.assertEqual((again['recognized']['by'], again['can_import']), ('memory', False))


class StaffRecognitionTests(RecognitionFixtures, TestCase):
    """考勤和个税：样例遮掉姓名和数字再发给 AI。"""

    def setUp(self):
        super().setUp()
        self.member = self.users['member']
        self.member.display_name = '测试员工甲'
        self.member.save(update_fields=['display_name'])

    def test_attendance_from_another_system(self):
        self.answer = columns('明细', 1, source_name=0, actual_days=1, other_leave_days=[2, 3])
        file = book([['人员', '到岗', '婚', '丧', '计薪1.5倍'], ['测试员工甲', 19, 1, 1, 7654.32]])
        result = self.upload('hr-attendance/preview/', file, role='hr_admin', month='2026-08')
        self.assertIn('应出勤天数必须大于 0', result['errors'][0]['message'])
        sent = self.sent()
        self.assertIn('计薪1.5倍', sent)
        self.assertIn('某员工', sent)
        for secret in ('测试员工甲', '7654', '19'):
            self.assertNotIn(f']{secret}', sent)
        checked = {
            'sheet': '明细',
            'header_row': 1,
            'columns': {'source_name': [0], 'actual_days': [1], 'other_leave_days': [2, 3]},
            'defaults': {'scheduled_days': '21'},
        }
        result = self.upload(
            'hr-attendance/preview/', file, role='hr_admin', month='2026-08', mapping=json.dumps(checked)
        )
        self.assertEqual(result['errors'], [])
        self.post('hr_admin', 'hr-attendance/confirm/', {'preview_token': result['preview_token']}, status=200)
        record = HRAttendanceRecord.objects.get(employee=self.member)
        # 两列都是 1 天，要相加，不能当成重复值合并。
        self.assertEqual(
            (record.scheduled_days, record.actual_days, record.other_leave_days), (Decimal(21), Decimal(19), Decimal(2))
        )
        self.assertTrue(ImportLayout.objects.get(target='attendance').confirmed)

    def test_income_tax_is_shown_before_it_is_written(self):
        period = HRPayrollPeriod.objects.create(month='2026-08', status=HRPayrollPeriod.Status.FINANCE_REVIEW)
        item = HRPayrollItem.objects.create(period=period, employee=self.member)
        self.answer = columns('明细', 1, name=0, income_tax=3)
        file = book(
            [['纳税人', '证照号码', '累计税额', '本月应补退'], ['测试员工甲', '110101199001011234', 900, 123.45]]
        )
        self.upload('hr-payroll/import-tax/', file, status=400, month='2026-08')
        self.assertEqual(self.ai.requests, [])
        result = self.upload('hr-payroll/import-tax/preview/', file, month='2026-08')
        self.assertEqual((result['count'], result['total'], result['recognized']['confirmed']), (1, '123.45', False))
        self.assertNotIn('1101011990', self.sent())
        item.refresh_from_db()
        self.assertEqual(item.income_tax, 0)
        payload = {'month': '2026-08', 'token': result['token']}
        self.post('finance', 'hr-payroll/import-tax/', {**payload, 'month': '2026-07'}, status=400)
        self.post('admin', 'hr-payroll/import-tax/', payload, status=400)
        self.post('finance', 'hr-payroll/import-tax/', payload, status=200)
        item.refresh_from_db()
        self.assertEqual(item.income_tax, Decimal('123.45'))
        self.upload('hr-payroll/import-tax/preview/', file, status=403, role='hr_admin', month='2026-08')


class ReaderTests(TestCase):
    def read(self, content, name='x'):
        return sheets.read(SimpleUploadedFile(name, content))

    def test_format_is_judged_by_content(self):
        page = '<table><tr><th colspan=2>名</th><th>数</th></tr><tr><td>a</td><td>b</td><td>1</td></tr></table>'
        self.assertEqual(
            self.read(page.encode('gb18030'), '网银.xls').sheets['网页表格'], [['名', '名', '数'], ['a', 'b', '1']]
        )
        self.assertEqual(
            self.read('名\t号\n甲\t="001"'.encode('gb18030')).sheets['文本'], [['名', '号'], ['甲', '001']]
        )
        merged = book([['抬头', None], ['a', 'b']], merge=['A1:B1']).read()
        self.assertEqual(self.read(merged).sheets['明细'][0], ['抬头', '抬头'])
        for content, text in (
            (b'', '空的'),
            (b'GIF89a', '图片格式'),
            (b'\xd0\xcf\x11\xe0bad', '打不开'),
            (b'PK\x03\x04', '打不开'),
        ):
            with self.assertRaisesRegex(Exception, text):
                self.read(content)

    def test_huge_merged_areas_are_refused_before_they_are_expanded(self):
        import io
        import zipfile

        book, packed = io.BytesIO(), io.BytesIO()
        Workbook().save(book)
        with zipfile.ZipFile(book) as old, zipfile.ZipFile(packed, 'w') as new:
            for name in old.namelist():
                data = old.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    data = data.replace(
                        b'<sheetData/>', b'<sheetData/><mergeCells><mergeCell ref="A1:XFD1048576"/></mergeCells>'
                    )
                    data = data.replace(
                        b'<sheetData></sheetData>',
                        b'<sheetData/><mergeCells><mergeCell ref="A1:XFD1048576"/></mergeCells>',
                    )
                    self.assertIn(b'mergeCell', data)
                new.writestr(name, data)
        page = '<table><tr>' + '<td rowspan=500 colspan=60>x</td>' * 200 + '</tr></table>'
        for name, content in (('a.xlsx', packed.getvalue()), ('a.xls', page.encode())):
            with self.subTest(name), self.assertRaisesMessage(ValidationError, '合并单元格范围过大'):
                sheets.read(SimpleUploadedFile(name, content))

    def test_merged_amounts_are_not_counted_for_every_row(self):
        from apps.business.services import layouts

        book = Workbook()
        page = book.active
        for row in (['单号', '品名', '税率', '金额'], [1001, '甲', 0.13, 300], [None, '乙', None, None]):
            page.append(row)
        for area in ('A2:A3', 'C2:C3', 'D2:D3'):
            page.merge_cells(area)
        packed = io.BytesIO()
        book.save(packed)
        html = (
            '<table><tr><td>单号</td><td>品名</td><td>税率</td><td>金额</td></tr><tr><td rowspan=2>1001</td><td>甲</td>'
            '<td rowspan=2>0.13</td><td rowspan=2>300</td></tr><tr><td>乙</td></tr></table>'
        )
        columns = [
            {'key': key, 'label': key, 'repeat': False, 'options': []} for key in ('code', 'name', 'tax_rate', 'amount')
        ]
        for name, content in (('a.xlsx', packed.getvalue()), ('a.xls', html.encode())):
            with self.subTest(name):
                source = sheets.read(SimpleUploadedFile(name, content))
                title, rows = next(iter(source.sheets.items()))
                self.assertEqual([str(rows[2][0]), rows[2][1]], ['1001', '乙'])
                mapping = {'code': [0], 'name': [1], 'tax_rate': [2]}
                found, _ = layouts._extract(columns, rows, 0, mapping, {}, source.copies[title])
                self.assertEqual(found[1][1]['tax_rate'], '0.13')
                with self.assertRaisesMessage(ValidationError, '第 3 行的amount和上一行合并成了一格'):
                    layouts._extract(columns, rows, 0, {**mapping, 'amount': [3]}, {}, source.copies[title])

    def test_a_number_inside_a_longer_number_is_not_a_match(self):
        from apps.business.services.ai_documents import Page, _doubt

        page = Page(
            b'',
            '',
            '合计 5,100.00 元  数量 3 200.00\n单号 HT-2024-08 账号 6222 0210 0111 日期2026年11月05日 共１２３件',
        )
        for value in ('5100.00', '5,100.00', '200.00', 'HT-2024-08', '622202100111', '2026年11月05日', '123'):
            self.assertEqual(_doubt(page, [value]), '', value)
        for value in ('100.00', '5100.0', '5100', '00.00', '2024-0', '62220210011', '510'):
            self.assertIn('找不到', _doubt(page, [value]), value)

    def test_names_mixed_with_other_words_are_masked(self):
        from apps.business.services.layouts import _hidden

        people = {'张三', '张三丰', 'lisi', 'name'}
        self.assertEqual(_hidden('张三（装配）', people), '某员工（装配）')
        self.assertEqual(_hidden('张三丰、张三 11月', people), '某员工、某员工 11月')
        self.assertEqual(_hidden('lisi', people), '某员工')
        self.assertEqual(_hidden('username', people), 'username')

    def test_capital_amounts(self):
        for text, value in (
            ('壹仟壹佰叁拾圆整', '1130'), ('叁万零伍元贰角壹分', '30005.21'), ('负壹佰元整', '-100'),
            ('壹亿贰仟万元整', '120000000'), ('伍角整', '0.5'), ('拾万元整', '100000'), ('乱写', None), ('', None),
        ):  # fmt: skip
            self.assertEqual(capital_amount(text), None if value is None else Decimal(value), text)
