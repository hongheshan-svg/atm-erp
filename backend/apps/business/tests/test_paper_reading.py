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
        self.assertIn('“93.50”在 PDF 文字里找不到', found['warnings'])

    def test_same_invoice_in_two_claims_warns_applicant_and_approver(self):
        body = {
            'category': 'travel', 'expense_date': '2026-09-01', 'amount': '39.50', 'title': '高铁',
            'detail': '1. 铁路电子客票 发票号码 26319000000000000001',
        }  # fmt: skip
        first = self.post('member', 'expense-claims/', body, status=201)
        self.answer = {'tickets': [ticket()]}
        found = self.upload(self.url, photo(), role='purchaser')['tickets'][0]
        self.assertEqual(found['duplicate'], first['code'])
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
        self.assertEqual(found['duplicate'], first['code'])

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
