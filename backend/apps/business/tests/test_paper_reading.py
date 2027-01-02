"""送货单和报销票据识别：只预填、不写入；对不上、读不清、重复的都要提示。数据均为虚构。"""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.business.models import Document, ExpenseClaim, PurchaseLine, StockMove
from apps.core.models import AuditLog, Company

from .test_layouts import PNG, RecognitionFixtures, book, pdf


def photo(name='照片.png', tail=b''):
    return SimpleUploadedFile(name, PNG + tail)


def ticket(**values):
    return {
        'kind': '铁路电子客票', 'number': '26319000000000000001', 'date': '2026-09-01', 'seller': '', 'buyer_name': '',
        'buyer_tax_id': '', 'amount': '39.50', 'amount_words': '', 'content': '上海—苏州', 'category': 'travel', **values,
    }  # fmt: skip


def row(**values):
    return {'code': '', 'name': '', 'specification': '', 'quantity': '1', 'unit': '', **values}


class TicketTests(RecognitionFixtures, TestCase):
    url = 'expense-claims/read-ticket/'

    def test_ticket_fills_the_form_and_writes_nothing(self):
        self.answer = {'tickets': [ticket(), ticket(number='', kind='出租车票', amount='26.00', content='打车')]}
        found = self.upload(self.url, photo(), role='member')['tickets']
        self.assertEqual([(t['amount'], t['date'], t['warnings']) for t in found], [
            ('39.50', '2026-09-01', []), ('26.00', '2026-09-01', []),
        ])  # fmt: skip
        self.assertTrue(found[0]['scanned'])
        self.assertFalse(ExpenseClaim.objects.exists())
        # 审计只记谁、哪个文件，不记票面内容。
        self.assertNotIn('苏州', str(AuditLog.objects.get(operation='ai.ask').detail))

    def test_unclear_conflicting_and_foreign_tickets_are_flagged(self):
        Company.objects.filter(pk=1).update(tax_id='91310000TEST00001X')
        self.answer = {
            'tickets': [
                ticket(number='1', amount='1?0.00'),
                ticket(number='2', amount='100.00', amount_words='壹佰贰拾元整'),
                ticket(number='3', buyer_tax_id='91310000OTHER0001X'),
                ticket(number='4', date='2999-01-01'),
            ]
        }
        found = self.upload(self.url, photo(), role='member')['tickets']
        self.assertEqual(found[0]['amount'], '')
        for item, text in zip(found, ('没有读出金额', '大写金额是 120.00', '不是本公司', '晚于今天'), strict=True):
            self.assertIn(text, '；'.join(item['warnings']))

    def test_text_pdf_is_checked_against_its_own_text(self):
        self.answer = {'tickets': [ticket(amount='93.50')]}
        file = SimpleUploadedFile('票.pdf', pdf(['Invoice 26319000000000000001', 'Total 39.50 yuan']))
        found = self.upload(self.url, file, role='member')['tickets'][0]
        self.assertIn('“93.50”在文件原文里找不到', found['warnings'])

    def test_same_invoice_in_two_claims_warns_applicant_and_approver(self):
        body = {
            'category': 'travel', 'expense_date': '2026-09-01', 'amount': '39.50', 'title': '高铁',
            'detail': '1. 铁路电子客票 发票号码 26319000000000000001',
        }  # fmt: skip
        first = self.post('member', 'expense-claims/', body, status=201)
        self.answer = {'tickets': [ticket()]}
        found = self.upload(self.url, photo(), role='purchaser')['tickets'][0]
        self.assertTrue(found['duplicate'])
        self.assertNotIn(first['code'], str(found))
        own = self.upload(self.url, photo(), role='member')['tickets'][0]
        self.assertEqual(own['duplicate'], first['code'])
        self.post('purchaser', 'expense-claims/', body, status=201)
        rows = self.get('finance', 'expense-claims/')['results']
        self.assertEqual({len(item['duplicate_tickets']) for item in rows}, {1})
        # 撤销后同一张票可以重新报。
        for claim in ExpenseClaim.objects.all():
            self.post('admin', f'expense-claims/{claim.pk}/cancel/', {})
        self.assertNotIn('duplicate', self.upload(self.url, photo(), role='member')['tickets'][0])

    def test_recognised_number_survives_when_the_detail_is_rewritten(self):
        self.answer = {'tickets': [ticket()]}
        token = self.upload(self.url, photo(), role='member')['token']
        body = {
            'category': 'travel',
            'expense_date': '2026-09-01',
            'amount': '39.50',
            'title': '高铁',
            'detail': '出差',
        }
        self.post('purchaser', 'expense-claims/', {**body, 'ticket_tokens': [token]}, status=400)
        self.post('member', 'expense-claims/', {**body, 'ticket_tokens': ['改过的']}, status=400)
        first = self.post('member', 'expense-claims/', {**body, 'ticket_tokens': [token]}, status=201)
        self.assertEqual(ExpenseClaim.objects.get().ticket_numbers, ['26319000000000000001'])
        found = self.upload(self.url, photo(), role='purchaser')['tickets'][0]
        self.assertTrue(found['duplicate'])
        self.assertNotIn(first['code'], str(found))

    def test_one_file_with_old_and_new_receipts_signs_only_the_new_number_and_amount(self):
        self.post(
            'member',
            'expense-claims/',
            {
                'category': 'travel',
                'expense_date': '2026-09-01',
                'amount': '39.50',
                'title': '高铁',
                'detail': '发票号码 26319000000000000001',
            },
            status=201,
        )
        self.answer = {'tickets': [ticket(), ticket(number='26319000000000000002', amount='8.80')]}
        result = self.upload(self.url, photo(), role='purchaser')
        self.assertTrue(result['tickets'][0]['duplicate'])
        saved = self.post(
            'purchaser',
            'expense-claims/',
            {
                'category': 'travel',
                'expense_date': '2026-09-01',
                'amount': '8.80',
                'title': '行程',
                'ticket_tokens': [result['token']],
            },
            status=201,
        )
        claim = ExpenseClaim.objects.get(pk=saved['id'])
        self.assertEqual(claim.ticket_numbers, ['26319000000000000002'])
        self.assertEqual(str(claim.ticket_total), '8.80')
        self.assertEqual(claim.ticket_items[0]['amount'], '8.80')
        self.assertFalse(claim.ticket_clean)
        self.assertNotIn('ticket_items', saved)

    def test_same_number_with_changed_amount_and_bad_date_warn_instead_of_silent_deduplication(self):
        self.answer = {
            'tickets': [ticket(), ticket(amount='42.10'), ticket(number='00000000000000000002', date='2026-02-30')]
        }
        found = self.upload(self.url, photo(), role='member')['tickets']
        self.assertEqual(len(found), 2)
        self.assertIn('不一致', ''.join(found[0]['warnings']))
        self.assertEqual(found[1]['date'], '')
        self.assertTrue(found[1]['warnings'])

    def test_tables_and_empty_answers_are_refused(self):
        self.upload(self.url, book([['a', 'b'], [1, 2]]), role='member', status=400)
        self.assertEqual(self.ai.requests, [])
        self.answer = {'tickets': []}
        self.upload(self.url, photo(), role='member', status=400)


class DeliveryTests(RecognitionFixtures, TestCase):
    url = 'purchases/read-delivery/'

    def setUp(self):
        super().setUp()
        self.item.name, self.item.specification, self.item.unit = '测试轴承', '6204-ZZ', '件'
        self.item.save()
        self.order = self.purchase(self.active_project(), over_bom_reason='测试')

    def note(self, *lines, **head):
        self.answer = {
            'supplier': self.supplier.name, 'number': 'SH-0901', 'date': '2026-09-01', 'order': '', 'lines': list(lines),
            **head,
        }  # fmt: skip
        return self.upload(self.url, photo(tail=str(len(self.ai.requests)).encode()), role='warehouse')

    def test_note_finds_the_order_and_receiving_still_goes_through_the_normal_form(self):
        result = self.note(
            row(name='轴承', specification='6204 zz', quantity='3', unit='件'), row(name='螺丝', quantity='9')
        )
        found = result['purchases'][0]
        line = PurchaseLine.objects.get(purchase=self.order)
        self.assertEqual(
            (found['id'], found['lines']), (self.order.pk, [{'line': line.pk, 'quantity': '3', 'note': ''}])
        )
        self.assertEqual(found['unmatched'][0]['label'], '螺丝')
        self.assertFalse(StockMove.objects.filter(kind='receipt').exists())
        # 仓库看不到采购价，识别结果里也不能带出来。
        self.assertNotIn('100.00', str(result))
        self.post(
            'warehouse',
            f'purchases/{self.order.pk}/receive/',
            {
                'location': '主仓',
                'new_location': True,
                'reason': '送货单号 SH-0901',
                'lines': [{'line': line.pk, 'quantity': '3'}],
            },
        )
        self.assertIn('SH-0901 在采购单', self.note(row(specification='6204-ZZ'))['notices'][0])

    def delivery_sheet(self, *items):
        return book(
            [
                [f'供应商：{self.supplier.name}'],
                ['日期', '送货单号', '采购单号', '品名', '规格型号', '单位', '送货数量', '含税单价'],
                *[['2026-09-20', 'DN-127', code, '测试轴承', '6204-ZZ', '件', qty, 9876.54] for code, qty in items],
            ]
        )

    def test_spreadsheet_allocates_same_part_by_stated_po_without_disclosing_prices(self):
        other = self.purchase(self.active_project())
        sheet = self.delivery_sheet((other.code, 2), (self.order.code, 3))
        found = self.upload(self.url, sheet, role='warehouse')
        self.assertEqual(found['number'], 'DN-127')
        self.assertEqual(
            {o['id']: o['lines'][0]['quantity'] for o in found['combined']['orders']},
            {other.pk: '2', self.order.pk: '3'},
        )
        self.assertEqual(len(self.ai.requests), 0)
        self.assertNotIn('9876', str(found))
        self.assertFalse(StockMove.objects.filter(kind='receipt').exists())
        self.upload(self.url, sheet, role='purchaser', status=403)

    def test_delivery_does_not_substitute_another_purchase_with_the_same_supplier(self):
        other = self.purchase(self.active_project())
        detail = row(specification='6204-ZZ', quantity='2')
        self.assertEqual([r['id'] for r in self.note(detail, order=other.code)['purchases']], [other.pk])
        self.assertEqual(self.note(detail, order='UNKNOWN')['purchases'], [])
        self.order.code = 'PO-X-1'
        self.order.save()
        self.assertFalse(self.note(detail, order='PO-X1')['purchases'])
        self.assertFalse(StockMove.objects.filter(kind='receipt').exists())

    def test_delivery_excess_or_unmatched_row_never_gets_one_click_multi_receipt(self):
        other = self.purchase(self.active_project())
        for inputs in (
            [(self.order.code, 6), (other.code, 2)],
            [(self.order.code, 1), (other.code, 2), ('NO-SUCH-PO', 1)],
        ):
            sheet = self.delivery_sheet(*inputs)
            result = self.upload(self.url, sheet, role='warehouse')
            self.assertIsNone(result['combined'])
            self.assertTrue(result['notices'])
        self.assertFalse(StockMove.objects.filter(kind='receipt').exists())

    def test_multi_receipt_rejects_repeated_order_and_malformed_sibling_atomically(self):
        part = {'purchase': self.order.pk, 'lines': [{'line': self.order.lines.get().pk, 'quantity': '1'}]}
        for second in (
            part,
            {'purchase': 'bad-id', 'lines': part['lines']},
            {'purchase': self.order.pk, 'lines': [None]},
        ):
            self.post(
                'warehouse', 'purchases/receive-multi/', {'location': '主仓', 'orders': [part, second]}, status=400
            )
            self.assertFalse(StockMove.objects.filter(kind='receipt').exists())

    def test_delivery_inbox_accepts_a_sheet_and_requires_an_explicit_po_on_every_row(self):
        folder = self.folder('delivery', roles=['warehouse'])
        info = self.put(folder, self.delivery_sheet((self.order.code, 2)), role='warehouse')
        self.assertIn(self.order.code, info['message'])
        self.upload(self.url, self.delivery_sheet((self.order.code, 2), ('', 1)), role='warehouse', status=400)
        self.assertFalse(StockMove.objects.filter(kind='receipt').exists())

    def test_quantities_that_need_a_person(self):
        cases = {
            '比待收多 3': (row(specification='6204-ZZ', quantity='8', unit='件'), '5'),
            '系统单位是件': (row(specification='6204-ZZ', quantity='1', unit='箱'), '0'),
            '没有读清': (row(specification='6204-ZZ', quantity='?'), '0'),
            '只按名称对上': (row(name='测试轴承', quantity='2'), '2'),
        }
        for text, (line, quantity) in cases.items():
            with self.subTest(text):
                found = self.note(line)['purchases'][0]['lines'][0]
                self.assertEqual(found['quantity'], quantity)
                self.assertIn(text, found['note'])

    def test_order_number_and_other_suppliers(self):
        line = row(specification='6204-ZZ')
        self.assertTrue(self.note(line, supplier='看不清', order=self.order.code)['purchases'][0]['by_order'])
        other = self.note(line, supplier='完全无关的公司')
        self.assertEqual(other['purchases'], [])
        self.assertIn('没有找到', other['notices'][-1])

    def test_only_the_warehouse_reads_notes_and_keeps_the_original(self):
        self.upload(self.url, photo(), role='purchaser', status=403)
        self.upload('documents/', photo(), role='warehouse', status=201, purchase=self.order.pk, category='other')
        self.upload('documents/', photo(), role='warehouse', status=403, purchase=self.order.pk, category='contract')
        contract = Document.objects.create(
            purchase=self.order, category='contract', original_name='合同.pdf', size=1, sha256='0' * 64,
            created_by=self.users['purchaser'],
        )  # fmt: skip
        seen = {item['id'] for item in self.get('warehouse', 'documents/')['results']}
        self.assertEqual(len(seen), 1)
        self.assertNotIn(contract.pk, seen)
