"""税务系统「全量发票查询导出结果」直接导入发票台账，以及台账导出的税务格式附页。数据均为虚构。"""

import csv
import io
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

from apps.business.models import Entry, Invoice, Partner, Project, SalesOrder
from apps.business.services import tax_invoices
from apps.core.models import Company

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today

OWN = ('91110000TESTOWN01X', '测试设备（北京）有限公司')
BUYER = ('91110000TESTBUY01X', '示例客户有限公司')
SELLER = ('91110000TESTSEL01X', '示例供应商有限公司')
DETAIL_HEADERS = [
    '序号', '数电发票号码', '销方识别号', '销方名称', '购方识别号', '购买方名称', '开票日期', '税收分类编码',
    '货物或应税劳务名称', '规格型号', '单位', '数量', '单价', '金额', '税率', '税额', '价税合计', '发票来源',
    '发票票种', '发票状态', '是否正数发票', '发票风险等级', '开票人', '备注',
]  # fmt: skip


def number(tail):
    return f'2611200000000000{tail:04d}'


def invoice(tail, seller=OWN, buyer=BUYER, net=1000, tax=130, **extra):
    return {
        '数电发票号码': number(tail),
        '发票代码': '',
        '发票号码': '',
        '销方识别号': seller[0],
        '销方名称': seller[1],
        '购方识别号': buyer[0],
        '购买方名称': buyer[1],
        '开票日期': '2026-11-16 10:20:30',
        '金额': net,
        '税额': tax,
        '价税合计': round(net + tax, 2),
        '发票来源': '电子发票服务平台',
        '发票票种': '数电发票（增值税专用发票）',
        '发票状态': '正常',
        '是否正数发票': '是',
        '发票风险等级': '正常',
        '开票人': '张三',
        '备注': '',
        **extra,
    }


def workbook(invoices, details=(), *, base=True):
    book = Workbook()
    book.remove(book.active)
    pages = [('信息汇总表', DETAIL_HEADERS, details)] if details else []
    if base:
        total = {'序号': '合计行', '金额': sum(row['金额'] for row in invoices)}
        pages.append(('发票基础信息', tax_invoices.HEADERS, [*invoices, total]))
    for title, headers, rows in pages:
        sheet = book.create_sheet(title)
        sheet.append(headers)
        for index, row in enumerate(rows, 1):
            sheet.append([{'序号': str(index), **row}.get(name) for name in headers])
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


class TaxInvoiceImportTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))
        Company.objects.update_or_create(pk=1, defaults={'name': OWN[1], 'tax_id': OWN[0]})
        self.buyer = Partner.objects.create(code='TAX-C', name=BUYER[1], kind='customer', tax_id=BUYER[0])
        self.seller = Partner.objects.create(code='TAX-S', name=SELLER[1], kind='supplier')

    def preview(self, content, name='全量发票查询导出结果.xlsx', status=200, role='finance'):
        response = self.clients[role].post(
            '/api/business/invoices/import-file/', {'file': SimpleUploadedFile(name, content)}, format='multipart'
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def confirm(self, preview, status=200, **extra):
        return self.post('finance', 'invoices/import-confirm/', {'token': preview['token'], **extra}, status=status)

    def reasons(self, preview):
        return {row['row']: row['message'] for row in preview['duplicate_rows']}

    def test_original_file_imports_both_directions_and_reupload_skips(self):
        rows = [
            invoice(1, net=1601769.92, tax=208230.08, 备注='第一行\n第二行'),
            invoice(2, seller=SELLER, buyer=OWN, net=100, tax=6, 发票票种='数电发票（普通发票）'),
        ]
        details = [
            {**invoice(1, net=1600000, tax=208000), '税率': '13%', '货物或应税劳务名称': '*设备*甲'},
            {**invoice(1, net=1769.92, tax=230.08), '税率': '13%', '货物或应税劳务名称': '*设备*乙'},
            {**invoice(2, seller=SELLER, buyer=OWN, net=100, tax=6), '税率': '6%', '货物或应税劳务名称': '*服务*丙'},
        ]
        content = workbook(rows, details)
        preview = self.preview(content)
        self.assertEqual(preview['errors'], [])
        self.assertEqual(preview['count'], 2)  # 合计行不算发票
        self.assertIn('销项 1 张、进项 1 张', preview['source_notice'])
        self.assertIn('1810106.00', preview['source_notice'])
        self.assertEqual(preview['rows'][0]['matches']['partner'], BUYER[1])
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(self.confirm(preview)['count'], 2)

        sold = Invoice.objects.get(invoice_number=number(1))
        self.assertEqual((sold.direction, sold.invoice_type, sold.partner), ('output', 'vat_special', self.buyer))
        self.assertEqual(
            (sold.amount, sold.tax_amount, sold.tax_rate), (Decimal('1810000'), Decimal('208230.08'), Decimal('13'))
        )
        self.assertEqual((str(sold.invoice_date), sold.note), ('2026-11-16', '第一行；第二行'))
        # 进项普票的税额不从销项税额里减。
        summary = self.get('finance', 'invoices/')['summary']
        self.assertEqual((summary['input_special_tax'], summary['input_other_tax']), ('0.00', '6.00'))
        self.assertEqual(summary['vat_net_estimate'], '208230.08')
        bought = Invoice.objects.get(invoice_number=number(2))
        # 供应商档案没有税号时按名称匹配。
        self.assertEqual((bought.direction, bought.invoice_type, bought.partner), ('input', 'vat_normal', self.seller))

        again = self.preview(content)
        self.assertFalse(again['can_import'])
        self.assertEqual([row['kind'] for row in again['duplicate_rows']], ['skip', 'skip'])
        # 下次导出的文件与上次重叠：只导入新的一张。
        overlap = self.preview(workbook([*rows, invoice(3)]))
        done = self.confirm(overlap)
        self.assertEqual((done['count'], done['skipped']), (1, 2))

    def test_detail_sheet_only_and_csv_merge_lines_into_one_invoice(self):
        details = [
            {**invoice(1, net=100, tax=13), '税率': '13%', '货物或应税劳务名称': '甲'},
            {**invoice(1, net=200, tax=12), '税率': '6%', '货物或应税劳务名称': '乙'},
        ]
        preview = self.preview(workbook([], details, base=False))
        self.assertEqual(preview['count'], 1)
        self.assertEqual(preview['rows'][0]['data']['amount'], '325.00')
        self.assertEqual(preview['rows'][0]['data']['tax_rate'], '8.33')  # 一票多税率记综合税率

        stream = io.StringIO()
        writer = csv.DictWriter(stream, tax_invoices.HEADERS, extrasaction='ignore')
        writer.writeheader()
        writer.writerow(invoice(5))
        for encoding in ('utf-8-sig', 'gb18030'):
            data = self.preview(stream.getvalue().encode(encoding), name='发票.csv')
            self.assertEqual((data['count'], data['rows'][0]['data']['tax_rate']), (1, '13'))

    def test_unregistrable_rows_are_explained_and_do_not_block_others(self):
        self.confirm(self.preview(workbook([invoice(1)])))
        stranger = ('91110000TESTNEW01X', '未建档客户')
        preview = self.preview(
            workbook(
                [
                    invoice(2),
                    invoice(3, 发票状态='已作废'),
                    invoice(
                        4, net=-1000, tax=-130, 是否正数发票='否', 备注=f'被红冲蓝字数电票号码：{number(1)} 红字发票'
                    ),
                    invoice(1, 发票状态='已红冲-全额'),
                    invoice(5, buyer=stranger),
                    invoice(6, buyer=SELLER),
                    invoice(7, seller=stranger),
                    invoice(8, 数电发票号码=2.6112e19),
                    invoice(9, buyer=('91110000TESTBAD01X', BUYER[1])),
                    invoice(10, 价税合计=999),
                ]
            )
        )
        self.assertEqual(preview['errors'], [])
        self.assertTrue(preview['can_import'])
        reasons = self.reasons(preview)
        self.assertEqual(sorted(reasons), list(range(3, 12)))
        for row, words in {
            3: '已作废',
            4: f'对应蓝字发票 {number(1)}）；台账中该蓝字发票仍有效',
            5: '台账中该发票仍有效',
            6: '往来单位中没有客户「未建档客户」',
            7: '不是客户',
            8: '都不是本公司',
            9: '改写成数值',
            10: '同名但税号不同',
            11: '不等于价税合计',
        }.items():
            self.assertIn(words, reasons[row])
        done = self.confirm(preview)
        self.assertEqual((done['count'], done['skipped']), (1, 9))
        self.assertEqual(Invoice.objects.count(), 2)

    def test_voided_in_ledger_needs_explicit_tick_and_amount_mismatch_is_reported(self):
        self.confirm(self.preview(workbook([invoice(1), invoice(2)])))
        voided = Invoice.objects.get(invoice_number=number(1))
        self.post('finance', f'invoices/{voided.pk}/void/', {'reason': '录错'})
        preview = self.preview(workbook([invoice(1), invoice(2, net=2000, tax=260)]))
        self.assertEqual([row['kind'] for row in preview['duplicate_rows']], ['suspect', 'skip'])
        self.assertIn('不一致', self.reasons(preview)[3])
        self.confirm(preview, status=409)
        self.assertEqual(self.confirm(self.preview(workbook([invoice(1)])), confirm_rows=[2])['count'], 1)

    def test_contract_number_in_remark_links_the_sale(self):
        def sale(code, contract, customer=self.buyer):
            return SalesOrder.objects.create(
                code=code,
                contract_number=contract,
                name=code,
                customer=customer,
                manager=self.users['sales_manager'],
                status='signed',
            )

        from apps.business.services.invoice_matching import Matcher

        wanted = sale('SO-T1', '7000000001')
        self.assertIsNone(Matcher().suggest('output', self.buyer, 'PO：7000000001', 1130))
        sale('SO-T2', '70000000012')
        sale('SO-T4', '7000000004')
        sale('SO-T3', 'OTHER-9', customer=self.customer)
        preview = self.preview(
            workbook(
                [
                    invoice(1, 备注='PO：7000000001  30%\n收款账号：123'),
                    invoice(2, 备注='OTHER-9'),
                    invoice(3, 备注='SO-T1 与 SO-T2'),
                ]
            )
        )
        self.assertEqual([row['data']['sale'] for row in preview['rows']], ['SO-T1', '', ''])
        self.confirm(preview)
        self.assertEqual(Invoice.objects.get(invoice_number=number(1)).sale, wanted)

    def signed(self, code, amount, nodes=(), contract=None):
        project = Project.objects.create(
            code=f'PJ-{code}', name=f'项目{code}', customer=self.buyer, manager=self.users['manager'], status='active'
        )
        for title, value in nodes:
            Entry.objects.create(project=project, kind='receivable', title=title, amount=value, due_date=TODAY)
        return SalesOrder.objects.create(
            code=code,
            contract_number=contract,
            name=code,
            customer=self.buyer,
            manager=self.users['sales_manager'],
            status='signed',
            project=project,
            contract_amount=amount,
        )

    def linked(self, preview):
        return [row['data']['sale'] for row in preview['rows']]

    def test_amount_matches_node_then_balance_and_batch_does_not_reuse_them(self):
        self.signed('SO-A', 10000, [('预付款', 1130), ('验收款', 8870)])
        self.signed('SO-B', 2260)
        preview = self.preview(workbook([invoice(1), invoice(2, net=2000, tax=260), invoice(3)]))
        self.assertEqual(self.linked(preview), ['SO-A', 'SO-B', 'SO-A'])
        self.assertIn('预付款', preview['rows'][0]['matches']['entry'])
        self.assertIn('金额与未开票', preview['rows'][0]['matches']['sale'])
        # SO-B 已开满，只剩 SO-A 一份未开完，第三张按此依据匹配且不再占用节点。
        self.assertIn('仅有这一张', preview['rows'][2]['matches']['sale'])
        self.assertEqual(preview['rows'][2]['data']['entry'], '')
        self.confirm(preview)
        first = Invoice.objects.get(invoice_number=number(1))
        self.assertEqual((first.sale.code, first.entry.title, first.project.code), ('SO-A', '预付款', 'PJ-SO-A'))

    def test_ambiguous_or_foreign_reference_stays_unlinked(self):
        self.signed('SO-A', 10000, contract='7000000001')
        self.assertEqual(self.linked(self.preview(workbook([invoice(1, 备注='PO：7999999999 30%')]))), [''])
        self.assertEqual(self.linked(self.preview(workbook([invoice(1, net=20000, tax=2600)]))), [''])
        self.signed('SO-B', 20000)
        self.assertEqual(self.linked(self.preview(workbook([invoice(1)]))), [''])

    def test_explicit_contract_with_exhausted_balance_is_not_legacy(self):
        self.signed('SO-A', 1130, contract='7000000001')
        rows = [invoice(n, 备注='PO：7000000001') for n in (1, 2)]
        self.assertEqual(self.linked(self.preview(workbook(rows))), ['SO-A', ''])

    def test_existing_invoices_can_be_matched_and_relinked(self):
        self.confirm(self.preview(workbook([invoice(1), invoice(2, net=50000, tax=6500)])))
        sale = self.signed('SO-A', 10000, [('预付款', 1130)])
        self.get('purchaser', 'invoices/match/', status=403)
        found = self.get('finance', 'invoices/match/')
        [row] = found['results']
        self.assertEqual((row['target'], row['entry_title'], len(found['unmatched'])), (sale.pk, '预付款', 1))
        link = {'invoice': row['invoice'], 'sale': row['target'], 'entry': row['entry']}
        self.post('purchaser', 'invoices/match/', {'links': [link]}, status=403)
        self.assertEqual(self.post('finance', 'invoices/match/', {'links': [link]})['count'], 1)
        inv = Invoice.objects.get(pk=row['invoice'])
        self.assertEqual((inv.sale, inv.entry_id, inv.project), (sale, row['entry'], sale.project))
        self.assertEqual(self.get('finance', 'invoices/match/')['results'], [])

        other = self.signed('SO-B', 5000)
        self.post('finance', 'invoices/match/', {'links': [{'invoice': inv.pk, 'sale': other.pk}]})
        inv.refresh_from_db()
        self.assertEqual((inv.sale, inv.entry, inv.project), (other, None, other.project))
        # 别的客户的销售单、缺少目标、已作废的发票都不能关联。
        SalesOrder.objects.filter(pk=sale.pk).update(customer=self.customer)
        self.post('finance', 'invoices/match/', {'links': [{'invoice': inv.pk, 'sale': sale.pk}]}, status=400)
        self.post('finance', 'invoices/match/', {'links': [{'invoice': inv.pk}]}, status=400)
        self.post('finance', f'invoices/{inv.pk}/void/', {'reason': '录错'})
        self.post('finance', 'invoices/match/', {'links': [{'invoice': inv.pk, 'sale': other.pk}]}, status=409)

    def test_company_must_be_identifiable_and_only_finance_imports(self):
        content = workbook([invoice(1)])
        self.preview(content, status=403, role='purchaser')
        Company.objects.filter(pk=1).update(name='别的公司', tax_id='')
        self.assertIn('公司资料', str(self.preview(content, status=400)))
        Company.objects.filter(pk=1).update(name=OWN[1].replace('（', '(').replace('）', ')'))
        self.assertEqual(self.preview(content)['errors'], [])

    def test_export_carries_tax_sheet_that_can_be_imported_again(self):
        self.confirm(self.preview(workbook([invoice(1), invoice(2, seller=SELLER, buyer=OWN)])))
        response = self.clients['finance'].get('/api/business/invoices/', {'file_format': 'xlsx'})
        book = load_workbook(io.BytesIO(response.content))
        self.assertEqual(book.sheetnames, ['发票台账', '发票基础信息'])
        sheet = book['发票基础信息']
        self.assertEqual([cell.value for cell in sheet[1]], tax_invoices.HEADERS)
        rows = {row[3]: row for row in sheet.iter_rows(min_row=2, values_only=True)}
        self.assertEqual(rows[number(1)][4:12], (*OWN, *BUYER, '2026-11-16', 1000, 130, 1130))
        self.assertEqual(rows[number(2)][5:8], (SELLER[1], *OWN))
        again = self.preview(response.content)
        self.assertEqual([row['kind'] for row in again['duplicate_rows']], ['skip', 'skip'])

    def test_edits_on_the_ledger_page_of_an_export_are_not_silently_ignored(self):
        self.confirm(self.preview(workbook([invoice(1), invoice(2)])))
        response = self.clients['finance'].get('/api/business/invoices/', {'file_format': 'xlsx'})
        book = load_workbook(io.BytesIO(response.content))
        sheet = book['发票台账']
        column = [cell.value for cell in sheet[1]].index('发票号码') + 1
        row = next(cell.row for cell in sheet[get_column_letter(column)] if cell.value == number(1))
        sheet.cell(row=row, column=column).value = number(9)
        output = io.BytesIO()
        book.save(output)
        detail = str(self.preview(output.getvalue(), status=400))
        self.assertIn(f'「发票台账」有而「发票基础信息」没有：{number(9)}', detail)
        self.assertIn(f'「发票基础信息」有而「发票台账」没有：{number(1)}', detail)
        self.assertIn('下载模板', detail)

    def test_original_file_names_the_page_it_reads_when_pages_differ(self):
        details = [{**invoice(1), '税率': '13%', '货物或应税劳务名称': '*设备*甲'}]
        preview = self.preview(workbook([invoice(1), invoice(2)], details))
        self.assertEqual(preview['count'], 2)
        self.assertIn('两页的发票不一致，本次以「发票基础信息」为准', preview['source_notice'])
        same = self.preview(workbook([invoice(1)], details))
        self.assertNotIn('不一致', same['source_notice'])
