"""供应商报价单识别和对账单比对：只预填、只列差异，不写任何业务记录。数据均为虚构。"""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase

from apps.business.models import (
    Inquiry,
    InquiryQuote,
    Item,
    Partner,
    Reconciliation,
    StockMove,
    SupplierStatement,
)
from apps.business.services import supplier_documents as documents

from .test_layouts import PNG, RecognitionFixtures, book, columns


def quote_line(**values):
    return {
        'code': '', 'name': '', 'specification': '', 'brand': '', 'unit': '', 'quantity': '', 'unit_price': '',
        'tax_rate': '', 'lead_time': '', **values,
    }  # fmt: skip


def quote_answer(lines, **head):
    values = {
        'supplier': '供应商', 'currency': '', 'tax_text': '以上价格含13%增值税', 'price_header': '单价',
        'tax_rate': '', 'valid_until': '', 'payment_terms': '', 'lead_time': '', **head,
    }  # fmt: skip
    return {**values, 'lines': lines}


class TaxWordingTests(SimpleTestCase):
    def test_tax_wording_is_judged_by_the_program(self):
        cases = {
            '含税单价': 'included',
            '以上价格含13%增值税专用发票': 'included',
            '单价(未税)': 'excluded',
            '不含税单价': 'excluded',
            '以上报价不包含税': 'excluded',
            '以上价格未税，如需含税另加13%': 'conflict',
            '不含运费，含税': 'included',
            '税率 13%': '',
            '单价': '',
        }
        self.assertEqual({text: documents.basis(text) for text in cases}, cases)
        self.assertEqual(str(documents.rate('含13%增值税，预付30%')), '13')
        self.assertIsNone(documents.rate('普票3%，专票13%增值税'))

    def test_decimal_point_keeps_specifications_apart(self):
        self.assertNotEqual(documents.spec_key('Φ1.5'), documents.spec_key('Φ15'))
        self.assertEqual(documents.spec_key('sc50 × 100'), documents.spec_key('SC50*100'))


class QuoteReadingTests(RecognitionFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.cylinder = Item.objects.create(code='A1', name='气缸', specification='SC50x100', brand='亚德客', unit='只')
        self.rail = Item.objects.create(code='A2', name='导轨', specification='HGR20', brand='上银', unit='米')
        created = self.post(
            'purchaser',
            'inquiries/',
            {
                'project': self.project.pk,
                'title': '询价',
                'lines': [{'item': self.cylinder.pk, 'quantity': '4'}, {'item': self.rail.pk, 'quantity': '2'}],
            },
            status=201,
        )
        self.inquiry = Inquiry.objects.get(pk=created['id'])
        self.url = f'inquiries/{self.inquiry.pk}/read-quote/'
        self.first, self.second = self.inquiry.lines.order_by('pk').values_list('pk', flat=True)

    def read(self, file=None, status=200, role='purchaser', supplier=None):
        file = file or SimpleUploadedFile('报价.png', PNG)
        return self.upload(self.url, file, status=status, role=role, supplier=(supplier or self.supplier).pk)

    def by_line(self, result):
        return {row['line']: row for row in result['lines']}

    def test_table_is_read_by_the_program_and_prefills_only_the_form(self):
        file = book(
            [
                ['深圳某某五金有限公司报价单'],
                ['供应商：供应商'],
                ['品名', '规格型号', '品牌', '单位', '数量', '含税单价（元）', '交期(天)'],
                ['气缸', 'SC50×100', '亚德客', '只', 4, 120.5, 7],
                ['导轨', 'HGR20', '上银', '米', 2, 88, 15],
                ['合计', None, None, None, None, 658],
                ['付款方式：月结 30 天'],
                ['报价有效期：2026-10-31'],
            ]
        )
        result = self.read(file)
        rows = self.by_line(result)
        self.assertEqual([rows[self.first]['price'], rows[self.second]['price']], ['120.50', '88.00'])
        self.assertEqual((result['by'], result['basis'], result['lead_days']), ('program', 'included', 15))
        self.assertIn('付款条件 月结 30 天', result['note'])
        self.assertIn('有效期 2026-10-31', result['note'])
        self.assertEqual(
            (result['notices'][0].startswith('各行交期不同'), result['unmatched'], result['missing']), (True, [], [])
        )
        self.assertEqual(self.ai.requests, [])
        self.assertFalse(InquiryQuote.objects.exists())
        # 预填的内容交给原来的报价接口保存。
        self.post(
            'purchaser',
            f'inquiries/{self.inquiry.pk}/quote/',
            {
                'supplier': self.supplier.pk,
                'lead_days': result['lead_days'],
                'note': result['note'],
                'lines': [{'line': row['line'], 'unit_price': row['price']} for row in result['lines']],
            },
        )
        self.assertEqual(InquiryQuote.objects.count(), 2)
        self.assertIn('整单替换', '；'.join(self.read(file)['notices']))

    def test_untaxed_price_is_never_converted_silently(self):
        self.answer = quote_answer(
            [quote_line(name='气缸', specification='SC50x100', unit='只', quantity='4', unit_price='100')],
            tax_text='以上价格未税，税率13%',
        )
        row = self.by_line(self.read())[self.first]
        self.assertEqual((row['price'], row['original'], row['converted']), ('', '100', '113.00'))
        self.assertEqual(row['formula'], '未税 100.00 ×（1＋13%）＝ 含税 113.00')
        self.answer = quote_answer(
            [quote_line(name='气缸', specification='SC50x100', unit_price='100')], tax_text='价格未税'
        )
        row = self.by_line(self.read(SimpleUploadedFile('b.png', PNG + b'1')))[self.first]
        self.assertEqual((row['price'], row['converted']), ('', ''))
        self.assertIn('没有写明唯一的税率', '；'.join(row['warnings']))

    def test_unstated_tax_unit_and_currency_leave_the_price_empty(self):
        line = quote_line(name='气缸', specification='SC50x100', unit='只', quantity='4', unit_price='100')
        self.answer = quote_answer([line], tax_text='')
        result = self.read()
        row = self.by_line(result)[self.first]
        self.assertEqual((result['basis'], row['price'], row['assume']), ('', '', '100.00'))
        self.assertEqual(result['missing'], ['A2 · 导轨 HGR20'])
        self.answer = quote_answer([{**line, 'unit': '套'}], tax_text='')
        row = self.by_line(self.read(SimpleUploadedFile('b.png', PNG + b'1')))[self.first]
        self.assertEqual((row['price'], row['assume']), ('', ''))
        self.assertIn('单位不同', '；'.join(row['warnings']))
        self.answer = quote_answer([{**line, 'unit_price': 'US$100'}])
        result = self.read(SimpleUploadedFile('c.png', PNG + b'2'))
        row = self.by_line(result)[self.first]
        self.assertEqual((row['price'], row['original']), ('', 'US$100'))
        self.assertIn('币种不是人民币', '；'.join(result['notices']))

    def test_mismatches_are_listed_and_ambiguous_rows_are_not_guessed(self):
        self.answer = quote_answer(
            [
                quote_line(name='气缸', specification='SC50x125', unit_price='10'),
                quote_line(name='导轨', specification='HGR20', brand='杂牌', quantity='9', unit_price='20'),
                quote_line(name='轴承', unit_price='30'),
            ],
            supplier='另一家机械有限公司',
        )
        result = self.read()
        rows = self.by_line(result)
        self.assertEqual([rows[self.first]['price'], rows[self.second]['price']], ['', ''])
        self.assertIn('规格不同', rows[self.first]['warnings'][0])
        self.assertIn('品牌不同', rows[self.second]['warnings'][0])
        self.assertIn('数量不同', '；'.join(rows[self.second]['warnings']))
        self.assertEqual([item['reason'] for item in result['unmatched']], ['询价明细里没有找到'])
        self.assertIn('你选的是“供应商”', result['notices'][0])
        self.answer = quote_answer([quote_line(name='气缸', unit_price='10'), quote_line(name='气缸', unit_price='12')])
        row = self.by_line(self.read(SimpleUploadedFile('b.png', PNG + b'1')))[self.first]
        self.assertEqual(row['price'], '')
        self.assertIn('有 2 行都对得上', '；'.join(row['warnings']))

    def test_unclear_and_hostile_ai_output_is_not_trusted(self):
        self.answer = quote_answer(
            [
                quote_line(name='气缸', specification='SC50x100', unit_price='1?0'),
                quote_line(name='导轨', specification='HGR20', unit_price='-5'),
            ]
        )
        rows = self.by_line(self.read())
        self.assertEqual({row['price'] for row in rows.values()}, {''})
        self.answer = quote_answer([])
        self.assertIn('没有在文件里找到明细行', str(self.read(SimpleUploadedFile('b.png', PNG + b'1'), status=400)))

    def test_unknown_headers_only_let_the_ai_name_columns(self):
        self.answer = columns('明细', 1, name=0, specification=1, unit_price=2)
        file = book([['东西', '尺寸', '一个多少钱（含税）'], ['气缸', 'SC50x100', 66]])
        result = self.read(file)
        self.assertEqual((result['by'], self.by_line(result)[self.first]['price']), ('columns', '66.00'))
        self.assertEqual(len(self.ai.requests), 1)

    def test_only_purchasing_reads_quotes_of_open_inquiries(self):
        self.read(status=403, role='finance')
        self.read(status=403, role='warehouse')
        self.read(status=404, supplier=Partner.objects.get(code='C1'))
        Inquiry.objects.filter(pk=self.inquiry.pk).update(status='cancelled')
        self.read(status=409)
        self.assertEqual(self.ai.requests, [])


class StatementCompareTests(RecognitionFixtures, TestCase):
    url = 'reconciliations/supplier-monthly/compare/'
    header = ['日期', '送货单号', '采购单号', '品名', '单位', '数量', '含税单价', '金额']

    def setUp(self):
        super().setUp()
        self.item.unit = '台'
        self.item.save()
        self.order = self.purchase(self.project, '10', '100.00')
        for quantity in ('4', '6'):
            self.post(
                'warehouse',
                f'purchases/{self.order.pk}/receive/',
                {'lines': [{'line': self.order.lines.get().pk, 'quantity': quantity}]},
            )

    def row(self, quantity, price='100', amount=None, name='伺服电机', day='2026-09-30'):
        return [day, 'SH', self.order.code, name, '台', quantity, price, amount]

    def compare(self, rows, status=200, role='finance', header=None, month='2026-09', extra=(), **params):
        file = book([['供应商：供应商'], header or self.header, *rows, *extra])
        return self.upload(self.url, file, status=status, role=role, supplier=self.supplier.pk, month=month, **params)

    def test_selected_orders_exclude_other_rows_and_never_swap_same_item_between_orders(self):
        rows = [self.row(4, amount=400), self.row(6, amount=600)]
        for qty in (2, 3):
            order = self.purchase(self.project, str(qty), '100.00', over_bom_reason='备件')
            self.post(
                'warehouse',
                f'purchases/{order.pk}/receive/',
                {'lines': [{'line': order.lines.get().pk, 'quantity': str(qty)}]},
            )
            line = self.row(qty, amount=qty * 100)
            line[2] = order.code
            rows.append(line)
        ids = f'{self.order.pk},{order.pk}'
        result = self.compare(rows, purchases=ids)
        self.assertEqual(
            (result['matched'], result['differences'], result['their_rows'], result['our_rows']), (3, [], 3, 3)
        )
        self.assertEqual((result['ours_total'], result['theirs_total']), ('1300.00', '1300.00'))
        self.assertIn('未勾选', ''.join(result['skipped']))
        rows[0][2], rows[-1][2] = rows[-1][2], rows[0][2]
        self.assertTrue(self.compare(rows)['differences'])
        result = self.compare(rows, purchases=ids)
        self.assertEqual(result['difference'], '0.00')
        self.assertTrue(result['differences'])
        self.assertFalse(SupplierStatement.objects.exists() or Reconciliation.objects.exists())

    def test_combined_receipts_must_match_unit_and_price(self):
        line = self.row(10, amount=1000)
        self.assertFalse(self.compare([line])['differences'])
        for column, value in [(4, '箱'), (6, 200)]:
            changed = line.copy()
            changed[column] = value
            self.assertTrue(self.compare([changed], purchases=self.order.pk)['differences'])

    def test_selected_statement_reads_original_po_and_explicit_export_amount(self):
        header = list(self.header)
        header[2], header[-1] = '原 PO 号', '对账金额'
        result = self.compare(
            [self.row(4, amount=401), self.row(6, amount=600)], header=header, purchases=self.order.pk
        )
        self.assertEqual(result['theirs_total'], '1001.00')
        self.assertEqual(result['difference'], '1.00')
        self.assertEqual(result['differences'][0]['kind'], 'amount')

    def test_selected_original_po_must_not_silently_include_other_projects(self):
        other = self.purchase(self.project, '2', '100.00', over_bom_reason='备件')
        self.post(
            'warehouse', f'purchases/{other.pk}/receive/', {'lines': [{'line': other.lines.get().pk, 'quantity': '2'}]}
        )
        type(other).objects.filter(pk=other.pk).update(source_po=self.order.code)
        row = self.row(12, amount=1200)
        result = self.compare([row], purchases=f'{self.order.pk},{other.pk}')
        self.assertEqual((result['differences'], result['theirs_total']), ([], '1200.00'))
        missing = self.row(1, amount=100)
        missing[2] = ''
        result = self.compare([row, missing], purchases=self.order.pk)
        self.assertEqual((result['unresolved'], result['their_rows']), (2, 0))
        self.assertFalse(result['complete'])
        self.assertIn('分单', ''.join(result['skipped']))
        self.compare([row], purchases='bad', status=400)
        self.compare([row], purchases='99999999', status=409)
        self.assertEqual(self.ai.requests, [])

    def test_matching_statement_has_no_differences_and_changes_nothing(self):
        result = self.compare([self.row(4, amount=400), self.row(6, amount=600)])
        self.assertEqual((result['differences'], result['matched']), ([], 2))
        self.assertEqual(
            (result['ours_total'], result['theirs_total'], result['difference']), ('1000.00', '1000.00', '0.00')
        )
        self.assertFalse(SupplierStatement.objects.exists() or Reconciliation.objects.exists())
        self.assertEqual(self.ai.requests, [])
        # 对方合并成一行写，数量金额合计一致也算对上。
        self.assertEqual(self.compare([self.row(10, amount=1000)])['differences'], [])

    def test_identical_receipts_are_paired_one_to_one(self):
        self.post(
            'warehouse',
            f'purchases/{self.purchase(self.project, "8", "100.00", over_bom_reason="备件").pk}/receive/',
            {'lines': [{'line': self.order.lines.model.objects.order_by('-pk').first().pk, 'quantity': '4'}]},
        )
        second = self.order.lines.model.objects.order_by('-pk').first().purchase
        row = self.row(4, amount=400)
        row[2] = ''
        result = self.compare([row, self.row(6, amount=600)])
        # 缺少单号且两张 PO 同料同量，不能任意挑一张匹配。
        self.assertEqual([item['kind'] for item in result['differences']], ['unsure', 'only_ours', 'only_ours'])
        self.assertEqual((result['matched'], result['our_rows']), (1, 3))
        row[2] = second.code
        exact = self.compare([row, self.row(6, amount=600)])
        self.assertEqual([item['kind'] for item in exact['differences']], ['only_ours'])
        self.assertEqual((exact['matched'], exact['our_rows']), (2, 3))
        self.assertIsNotNone(second)

    def test_photo_statement_is_transcribed_and_checked_by_the_program(self):
        line = {
            'date': '2026-09-30', 'number': '', 'order': '', 'kind': '', 'code': '', 'name': '伺服电机',
            'specification': '', 'unit': '台', 'quantity': '4', 'unit_price': '100', 'amount': '4?0',
        }  # fmt: skip
        self.answer = {
            'supplier': '别家机械有限公司', 'currency': '', 'tax_text': '含税', 'price_header': '单价', 'total': '',
            'lines': [line, {**line, 'quantity': '6', 'amount': '600'}],
        }  # fmt: skip
        result = self.upload(self.url, SimpleUploadedFile('对账.png', PNG), supplier=self.supplier.pk, month='2026-09')
        self.assertEqual(result['theirs_total'], None)
        self.assertIn('对方金额没有读出来', str(result['differences']))
        self.assertIn('你选的是“供应商”', '；'.join(result['notices']))
        self.assertIn('对照原件', '；'.join(result['notices']))

    def test_each_kind_of_difference_is_listed(self):
        result = self.compare(
            [
                self.row(4, price='101', amount=404),
                self.row(7, amount=700),
                self.row(1, amount=50, name='电缆'),
            ],
            extra=[
                ['合计', None, None, None, None, None, None, 9999],
                ['本月付款', None, None, None, None, None, None, 100],
            ],
        )
        kinds = [(row['kind'], row.get('kinds')) for row in result['differences']]
        self.assertEqual(
            kinds,
            [('only_theirs', None), ('unit_price', ['unit_price', 'amount']), ('quantity', ['quantity', 'amount'])],
        )
        self.assertEqual(result['difference'], '154.00')
        self.assertIn('对账单写的合计是 9999.00', '；'.join(result['notices']))
        result = self.compare([self.row(4, amount=400)])
        self.assertEqual([row['kind'] for row in result['differences']], ['only_ours'])
        self.assertEqual(result['difference'], '-600.00')

    def test_returns_use_the_same_figures_as_the_monthly_report(self):
        move = StockMove.objects.filter(kind='receipt').order_by('pk').first()
        self.post('warehouse', f'moves/{move.pk}/return-purchase/', {'quantity': '1', 'reason': '不良'})
        rows = [self.row(4, amount=400), self.row(6, amount=600)]
        result = self.compare(rows)
        self.assertEqual([row['kind'] for row in result['differences']], ['only_ours'])
        self.assertEqual(result['ours_total'], '900.00')
        result = self.compare([*rows, self.row(-1, amount=-100)])
        self.assertEqual((result['differences'], result['difference']), ([], '0.00'))
        totals = self.get(
            'finance', 'reconciliations/supplier-monthly/', {'supplier': self.supplier.pk, 'month': '2026-09'}
        )
        self.assertEqual(totals['totals']['closing'], result['ours_total'])

    def test_untaxed_statement_compares_quantities_only(self):
        header = ['日期', '送货单号', '采购单号', '品名', '单位', '数量', '未税单价', '金额']
        result = self.compare([self.row(4, '88.5', 354), self.row(5, '88.5', 442.5)], header=header)
        self.assertEqual([row['kind'] for row in result['differences']], ['quantity'])
        self.assertEqual((result['theirs_total'], result['difference']), (None, None))
        self.assertIn('只比了数量', '；'.join(result['notices']))

    def test_permission_month_and_project_scope(self):
        rows = [self.row(4, amount=400)]
        self.compare(rows, status=403, role='warehouse')
        self.compare(rows, status=200, role='purchaser')
        self.compare(rows, status=400, month='2999-01')
        outside = self.compare([self.row(4, amount=400, day='2026-08-30')])
        self.assertIn('不在 2026-09 内', outside['differences'][0]['details'][0])
        # 只看得到自己项目的项目经理：别的项目不参与比对，并写明。
        self.project.manager = self.users['admin']
        self.project.save(update_fields=['manager'])
        self.project.members.clear()
        scoped = self.compare(rows, role='manager')
        self.assertEqual(scoped['our_rows'], 0)
        self.assertIn('只比对了你能看到的项目', '；'.join(scoped['notices']))
