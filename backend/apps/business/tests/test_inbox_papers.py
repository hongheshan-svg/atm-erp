"""收件目录里的单据：读出内容、找到对应单据、交给人核对；不自动写业务记录。数据均为虚构。"""

from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.business.models import (
    Document,
    ExpenseClaim,
    InboxFile,
    InboxFolder,
    Inquiry,
    InquiryQuote,
    Item,
    PurchaseOrder,
    SalesOrder,
    StockMove,
)
from apps.core.models import Company

from .test_contract_reading import payment
from .test_layouts import RecognitionFixtures, book, pdf
from .test_paper_reading import photo, row, ticket


class PaperTests(RecognitionFixtures, TestCase):
    def test_ticket_is_private_and_waits_for_the_claim(self):
        folder = self.folder('ticket', roles=['member', 'purchaser'])
        self.answer = {'tickets': [ticket(), ticket(number='', kind='出租车票', amount='26.00')]}
        file = self.put(folder, photo(), role='member')
        self.assertEqual((file['status'], file['link']), ('pending', f'/hr?section=claims&inbox={file["id"]}'))
        self.assertIn('2 张票据，合计 65.50 元', file['message'])
        self.assertFalse(ExpenseClaim.objects.exists())
        self.assertEqual(self.get('purchaser', 'inbox/files/')['results'], [])
        self.assertEqual(self.get('purchaser', 'inbox/folders/')['folders'][0]['files'], 0)
        again = self.put(folder, photo(), role='purchaser', status=409)
        self.assertNotIn(self.users['member'].username, str(again))
        self.act(file['id'], role='purchaser', status=403)
        self.assertEqual(
            self.clients['purchaser'].get(f'/api/business/inbox/files/{file["id"]}/download/').status_code, 403
        )
        done = self.act(file['id'], data={'post': True}, role='member')
        self.assertEqual((done['status'], done['link']), ('done', ''))
        self.act(file['id'], data={'post': True}, role='member', status=409)

    def test_contract_points_to_the_sale_and_does_not_sign(self):
        folder = self.folder('contract', roles=['sales_manager', 'general_manager'])
        sale = self.post(
            'general_manager',
            'sales/',
            {
                'name': '测试线', 'customer': self.customer.pk, 'manager': self.users['sales_manager'].pk,
                'equipment_quantity': 1, 'warranty_months': 12, 'quote_amount': '100000.00',
            },
            status=201,
        )  # fmt: skip
        self.answer = {
            'contract_number': 'HT-1', 'buyer': self.customer.name, 'seller': '本公司', 'subject': '测试线',
            'sign_date': '2026-09-01', 'total': '100000.00', 'total_words': '', 'equipment_quantity': '1',
            'warranty_months': '12', 'payments': [payment('全款', '100')],
        }  # fmt: skip
        file = self.put(folder, photo(), role='sales_manager')
        self.assertIn(f'/sales?section=orders&inbox={file["id"]}', file['link'])
        self.assertIn(SalesOrder.objects.get(pk=sale['id']).code, file['message'])
        self.assertEqual(SalesOrder.objects.get(pk=sale['id']).status, 'quoted')
        # 合同按销售经理各管各的单：别的销售经理看不到，总经理能看。
        self.assertEqual(len(self.get('general_manager', 'inbox/files/')['results']), 1)
        InboxFile.objects.update(created_by=self.users['general_manager'])
        self.assertEqual(self.get('sales_manager', 'inbox/files/')['results'], [])

    def test_delivery_note_names_the_order_and_receives_nothing(self):
        self.item.name, self.item.specification = '测试轴承', '6204-ZZ'
        self.item.save()
        order = self.purchase(self.project)
        folder = self.folder('delivery', roles=['warehouse'])
        self.answer = {
            'supplier': self.supplier.name, 'number': 'SH-1', 'date': '2026-09-01', 'order': '',
            'lines': [row(name='测试轴承', specification='6204-ZZ')],
        }  # fmt: skip
        file = self.put(folder, photo(), role='warehouse')
        self.assertIn(order.code, file['message'])
        self.assertFalse(StockMove.objects.exists())

    def test_without_ai_the_file_says_what_to_do(self):
        Company.objects.filter(pk=1).update(ai_settings={})
        file = self.put(self.folder('ticket', roles=['member']), photo(), role='member')
        self.assertEqual(file['status'], 'rejected')
        self.assertIn('AI 识别', file['message'])

    def test_only_roles_that_can_do_the_work_are_offered(self):
        self.folder('contract', roles=['purchaser'], status=400)
        self.folder('delivery', roles=['finance'], status=400)
        self.folder('quote', roles=['warehouse'], status=400)


class InboxClaimTests(RecognitionFixtures, TestCase):
    url = 'inbox/claims/'
    tax = '91310000TEST00001X'

    def setUp(self):
        super().setUp()
        Company.objects.filter(pk=1).update(tax_id=self.tax)
        self.directory = self.folder('ticket', roles=['member', 'purchaser'])

    def receipt(self, suffix, note=''):
        number = '2631900000000000000' + suffix
        self.answer = {'tickets': [ticket(number=number, buyer_tax_id=self.tax, seller='铁路')]}
        raw = pdf([f'Invoice {number}', 'Total 39.50 yuan', f'Buyer {self.tax}', f'Ref {note}'])
        row = self.put(self.directory, SimpleUploadedFile(f'{suffix}.pdf', raw), role='member')
        self.assertTrue(row['claim_ready'], row)
        self.assertNotIn('claim_token', str(row))
        return row['id']

    def review(self, ids):
        preview = self.post('member', self.url, {'files': ids})
        self.assertEqual(preview['amount'], f'{39.5 * len(ids):.2f}')
        self.assertNotIn('claim_token', str(preview))
        self.assertFalse(ExpenseClaim.objects.exists())
        return {'files': ids, 'review_id': preview['review_id'], 'title': '出差', 'project': None}

    def test_merge_reuses_reading_attaches_each_original_and_replays_only_once(self):
        ids = [self.receipt('1'), self.receipt('2')]
        calls = len(self.ai.requests)
        body = self.review(ids)
        self.post('member', self.url, {**body, 'amount': '12'}, status=400)
        self.post('member', self.url, {**body, 'review_id': 'other'}, status=409)
        result = self.post('member', self.url, body, key='one')
        self.assertEqual(result, self.post('member', self.url, body, key='one'))
        self.post('member', self.url, body, status=409)
        claim = ExpenseClaim.objects.get()
        self.assertEqual(
            (claim.applicant, claim.status, str(claim.amount)), (self.users['member'], 'submitted', '79.00')
        )
        self.assertEqual(len(claim.ticket_items), 2)
        self.assertTrue(claim.ticket_clean)
        self.assertEqual(
            set(Document.objects.filter(expense_claim=claim, category='receipt').values_list('sha256', flat=True)),
            set(InboxFile.objects.filter(pk__in=ids, status='done').values_list('sha256', flat=True)),
        )
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(len(self.ai.requests), calls)
        InboxFolder.objects.filter(pk=self.directory).update(roles=['purchaser'])
        self.post('member', self.url, body, key='one', status=403)

    def test_folder_owner_and_buyer_are_checked_again(self):
        ids = [self.receipt('1')]
        body = self.review(ids)
        from apps.business.services import inbox

        row = self.get('admin', 'inbox/files/')['results'][0]
        self.assertFalse(row['claim_ready'] or row['link'])
        self.assertTrue(row['ticket_readonly'])
        self.assertFalse(inbox.pending_files(self.users['admin']).exists())
        self.assertTrue(inbox.pending_files(self.users['member']).exists())
        self.act(ids[0], role='admin', status=403)
        self.act(ids[0], name='remove', role='admin', status=403)
        self.act(ids[0], role='admin', data={'post': True}, status=403)
        for role in ('admin', 'purchaser'):
            self.post(role, self.url, {'files': ids}, status=403)
            self.post(role, self.url, body, status=403)
        Company.objects.filter(pk=1).update(tax_id='')
        self.post('member', self.url, body, status=400)
        InboxFolder.objects.filter(pk=self.directory).update(is_active=False)
        self.post('member', self.url, body, status=409)
        self.assertFalse(ExpenseClaim.objects.exists())

    def test_duplicate_in_batch_or_after_preview_is_not_submitted(self):
        ids = [self.receipt('1'), self.receipt('1', 'copy')]
        self.post('member', self.url, {'files': ids}, status=409)
        first, second = [self.review([pk]) for pk in ids]
        self.post('member', self.url, first)
        self.post('member', self.url, second, status=409)
        self.assertEqual(ExpenseClaim.objects.count(), 1)
        self.assertEqual(InboxFile.objects.get(pk=ids[1]).status, 'pending')

    def test_changed_second_original_rolls_back_both_and_cleans_attachment_copy(self):
        ids = [self.receipt('1'), self.receipt('2')]
        body = self.review(ids)

        def originals():
            return {p for p in Path(self.media).rglob('*') if p.is_file()}

        before = originals()
        Path(InboxFile.objects.get(pk=ids[1]).file.path).write_bytes(b'changed')
        self.post('member', self.url, body, status=409)
        self.assertFalse(ExpenseClaim.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertEqual(InboxFile.objects.filter(status='pending').count(), 2)
        self.assertEqual(originals(), before)


class QuotePaperTests(RecognitionFixtures, TestCase):
    def setUp(self):
        super().setUp()
        cylinder = Item.objects.create(code='A1', name='气缸', specification='SC50x100', unit='只')
        rail = Item.objects.create(code='A2', name='导轨', specification='HGR20', unit='米')
        lines = [{'item': cylinder.pk, 'quantity': '4'}, {'item': rail.pk, 'quantity': '2'}]
        body = {'project': self.project.pk, 'title': '询价', 'lines': lines}
        self.inquiry = Inquiry.objects.get(pk=self.post('purchaser', 'inquiries/', body, status=201)['id'])

    def quote(self, *lines, supplier='供应商'):
        return book([[f'供应商：{supplier}'], ['品名', '规格型号', '单位', '数量', '含税单价（元）'], *lines])

    def test_quote_finds_its_inquiry_without_ai(self):
        folder = self.folder('quote', roles=['purchaser'])
        file = self.put(folder, self.quote(['气缸', 'SC50×100', '只', 4, 120.5]), role='purchaser')
        self.assertIn(f'inquiry={self.inquiry.pk}&supplier={self.supplier.pk}&inbox={file["id"]}', file['link'])
        self.assertIn('2 行里对上 1 行', file['message'])
        self.assertFalse(InquiryQuote.objects.exists())
        self.assertEqual(self.ai.requests, [])

    def test_quote_for_nothing_we_asked_is_refused(self):
        folder = self.folder('quote', roles=['purchaser'])
        file = self.put(folder, self.quote(['水泵', 'X9', '台', 1, 10]), role='purchaser')
        self.assertEqual(file['status'], 'rejected')
        self.assertIn('没有对应的询价单', file['message'])


class StatementPaperTests(RecognitionFixtures, TestCase):
    header = ['日期', '送货单号', '采购单号', '品名', '单位', '数量', '含税单价', '金额']

    def setUp(self):
        super().setUp()
        self.item.unit = '台'
        self.item.save()
        self.order = self.purchase(self.project, '10', '100.00')
        for quantity in ('4', '6'):
            lines = [{'line': self.order.lines.get().pk, 'quantity': quantity}]
            self.post('warehouse', f'purchases/{self.order.pk}/receive/', {'lines': lines})

    def row(self, quantity, price='100', amount=None):
        return ['2026-09-30', 'SH', self.order.code, '伺服电机', '台', quantity, price, amount]

    def statement(self, *rows, supplier='供应商'):
        file = book([[f'供应商：{supplier}'], self.header, *rows])
        return self.put(self.folder('statement', roles=['purchaser']), file, role='purchaser')

    def test_identical_statement_is_finished_without_a_person(self):
        file = self.statement(self.row(4, amount=400), self.row(6, amount=600))
        self.assertEqual((file['status'], file['link']), ('done', ''))
        self.assertIn('完全一致：2 笔，合计 1000.00 元', file['message'])

    def test_differences_and_unknown_suppliers_wait_for_a_person(self):
        file = self.statement(self.row(4, price='110', amount=440), self.row(6, amount=600))
        self.assertEqual(file['status'], 'pending')
        self.assertIn(f'supplier={self.supplier.pk}&month=2026-09', file['link'])
        self.assertIn('不一致', file['message'])
        other = self.statement(self.row(10, amount=1000), supplier='别家公司')
        self.assertIn('没有认出供应商', other['message'])
        self.assertNotIn('supplier=', other['link'])
        self.assertEqual(InboxFile.objects.filter(status='pending').count(), 2)
        self.assertEqual(PurchaseOrder.objects.count(), 1)
