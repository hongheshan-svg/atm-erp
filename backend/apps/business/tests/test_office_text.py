"""Word 和 OFD：直接读文字，表格保留行列，只发文字不发图片。数据均为虚构。"""

import io
import zipfile
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from rest_framework.exceptions import ValidationError

from apps.business.models import Invoice, Partner
from apps.business.services import ai_documents, office_text, sheets, supplier_documents
from apps.core.models import Company

from .test_inbox import InboxFixtures
from .test_layouts import RecognitionFixtures
from .test_tax_invoices import BUYER, OWN, number

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
O = 'xmlns:ofd="http://www.ofdspec.org/2016"'


def packed(files, name):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path, text in files.items():
            archive.writestr(path, text)
    return SimpleUploadedFile(name, stream.getvalue())


def paragraph(text):
    return f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>'


def cell(text, **merge):
    marks = ''.join(f'<w:{key} w:val="{value}"/>' for key, value in merge.items())
    return f'<w:tc><w:tcPr>{marks}</w:tcPr>{paragraph(text)}</w:tc>'


def word(*blocks, name='报价.docx'):
    return packed({'word/document.xml': f'<w:document {W}><w:body>{"".join(blocks)}</w:body></w:document>'}, name)


def table(*rows):
    return '<w:tbl>' + ''.join('<w:tr>' + ''.join(row) + '</w:tr>' for row in rows) + '</w:tbl>'


def ofd(lines, *, label='发票号码：', name='发票.ofd'):
    """每行文字拆成两段，栏目名称放在模板页里，和真实电子发票的结构一样。"""

    def text(value, x, y):
        return (
            f'<ofd:TextObject Boundary="{x} {y} 80 5"><ofd:TextCode X="0" Y="4">{value}</ofd:TextCode></ofd:TextObject>'
        )

    body = ''.join(text(value, 60, 10 + 8 * index) for index, value in reversed(list(enumerate(lines))))
    page = '<ofd:Content><ofd:Layer>{}</ofd:Layer></ofd:Content>'
    return packed(
        {
            'OFD.xml': f'<ofd:OFD {O}><ofd:DocBody><ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot></ofd:DocBody></ofd:OFD>',
            'Doc_0/Document.xml': f'<ofd:Document {O}><ofd:CommonData><ofd:TemplatePage ID="2" BaseLoc="Tpls/T.xml"/>'
            '</ofd:CommonData><ofd:Pages><ofd:Page ID="1" BaseLoc="Pages/P.xml"/></ofd:Pages></ofd:Document>',
            'Doc_0/Tpls/T.xml': f'<ofd:Page {O}>{page.format(text(label, 10, 10.4))}</ofd:Page>',
            'Doc_0/Pages/P.xml': f'<ofd:Page {O}><ofd:Template TemplateID="2"/>{page.format(body)}</ofd:Page>',
        },
        name,
    )


class OfficeTextTests(SimpleTestCase):
    def test_word_table_keeps_rows_and_marks_merged_cells(self):
        source = sheets.read(
            word(
                paragraph('供应商：甲厂'),
                table(
                    [cell('单号'), cell('名称'), cell('规格'), cell('金额')],
                    [cell('A1', vMerge='restart'), cell('夹爪', gridSpan='2'), cell('300.00', vMerge='restart')],
                    [cell('', vMerge='continue'), cell('底板'), cell('200x100'), cell('', vMerge='continue')],
                ),
                paragraph('付款条件：月结 30 天'),
            )
        )
        self.assertEqual(source.kind, sheets.TABLE)
        self.assertEqual(
            source.sheets['表1'][1:], [['A1', '夹爪', '夹爪', '300.00'], ['A1', '底板', '200x100', '300.00']]
        )
        self.assertEqual(source.copies['表1'], {(2, 0), (2, 3)})
        self.assertEqual(source.sheets['正文'], [['供应商：甲厂'], ['付款条件：月结 30 天']])
        self.assertIn('A1 | 底板 | 200x100', source.pages[0])

    def test_word_without_a_table_is_text_and_pictures_are_mentioned(self):
        picture = '<w:p><w:r><w:t>见下图</w:t></w:r><w:r><w:drawing/></w:r></w:p>'
        source = sheets.read(word(paragraph('节拍 12 秒'), picture))
        self.assertEqual((source.kind, source.pages), (sheets.TEXT, [f'节拍 12 秒\n见下图{office_text.PICTURE}']))
        page = ai_documents.pages(source)[0]
        self.assertEqual((page.shown, page.scanned), ([], False))
        with self.assertRaisesMessage(ValidationError, '只有图片'):
            sheets.read(word('<w:p><w:r><w:drawing/></w:r></w:p>'))

    def test_ofd_text_is_put_back_into_lines(self):
        source = sheets.read(ofd(['24110000', '1000.00']))
        self.assertEqual((source.kind, source.pages), (sheets.TEXT, ['发票号码：  24110000\n1000.00']))

    def test_dangerous_or_old_files_are_refused(self):
        entity = '<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]>'
        body = f'{entity}<w:document {W}><w:body>{paragraph("&a;")}</w:body></w:document>'
        with self.assertRaisesMessage(ValidationError, '打不开'):
            sheets.read(packed({'word/document.xml': body}, 'a.docx'))
        huge = f'<w:document {W}><w:body>{" " * office_text.MAX_EXPANDED}</w:body></w:document>'
        with self.assertRaisesMessage(ValidationError, '太大'):
            sheets.read(packed({'word/document.xml': huge}, 'a.docx'))
        with self.assertRaisesMessage(ValidationError, '另存为 .docx'):
            sheets.read(SimpleUploadedFile('a.doc', b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'0' * 600))
        outside = packed({'OFD.xml': f'<ofd:OFD {O}><ofd:DocRoot>../../etc/passwd</ofd:DocRoot></ofd:OFD>'}, 'a.ofd')
        with self.assertRaisesMessage(ValidationError, '打不开'):
            sheets.read(outside)


class OfficeImportTests(RecognitionFixtures, InboxFixtures, TestCase):
    def test_ofd_invoice_is_checked_against_its_own_text_and_no_picture_is_sent(self):
        row = dict.fromkeys(ai_documents.INVOICE_FIELDS, '') | {
            'number': number(7), 'date': '2026-09-01', 'type': '电子发票（增值税专用发票）',
            'seller_name': OWN[1], 'seller_tax_id': OWN[0], 'buyer_name': BUYER[1], 'buyer_tax_id': BUYER[0],
            'net': '1000.00', 'tax': '130.00', 'total': '1130.00', 'total_words': '壹仟壹佰叁拾圆整', 'rate': '13%',
        }  # fmt: skip
        self.answer = {'invoices': [row]}
        Company.objects.filter(pk=1).update(name=OWN[1], tax_id=OWN[0])
        Partner.objects.create(code='TAX-C', name=BUYER[1], kind='customer', tax_id=BUYER[0])
        folder = self.folder('invoice', auto=True)
        result = self.put(folder, ofd([number(7), OWN[0], BUYER[0], '1000.00 130.00', '1130.00']))
        self.assertEqual((result['status'], result['posted'], result['review']), ('done', 1, False), result['message'])
        self.assertEqual(Invoice.objects.get().amount, Decimal('1130'))
        self.assertIn(number(7), self.sent())
        self.assertNotIn('image_url', self.sent())
        self.answer = {'invoices': [{**row, 'number': number(8), 'net': '900.00', 'tax': '230.00'}]}
        wrong = self.put(folder, ofd([number(8), OWN[0], BUYER[0], '1000.00 130.00', '1130.00']))
        self.assertIn('“900.00”在文件原文里找不到', wrong['message'])

    def test_word_quote_is_read_by_the_program(self):
        upload = word(
            paragraph('供应商：甲厂'),
            table(
                [cell('名称'), cell('规格'), cell('数量'), cell('含税单价')],
                [cell('夹爪'), cell('J-20'), cell('2'), cell('150.5')],
            ),
            paragraph('付款条件：月结 30 天'),
        )
        columns = {
            'name': {'label': '名称', 'names': ('名称',)}, 'specification': {'label': '规格', 'names': ('规格',)},
            'quantity': {'label': '数量', 'names': ('数量',)}, 'unit_price': {'label': '单价', 'names': ('含税单价',)},
        }  # fmt: skip
        found = supplier_documents.read(
            upload, columns=columns, title='报价', rules='', head_fields={}, line_fields={}, purpose='x',
            actor=self.users['purchaser'], limit=10,
        )  # fmt: skip
        self.assertEqual((found.by, found.rows[0]['unit_price']), ('program', '150.5'))
        self.assertEqual((found.head['supplier'], found.head['payment_terms']), ('甲厂', '月结 30 天'))
