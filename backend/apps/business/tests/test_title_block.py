"""图纸标题栏识别：只对照、只预填，版本不同走升版；不写任何业务数据。数据均为虚构。"""

import uuid

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.business.models import BOMLine, Document, Item

from .test_layouts import PNG, RecognitionFixtures, pdf


def block(**values):
    return {
        'drawing_number': 'ATM-100', 'name': '安装底板', 'material': 'Q235', 'drawing_revision': 'A', 'quantity': '2',
        'surface_treatment': '发黑', 'scale': '1:2', 'unit': 'mm', **values,
    }  # fmt: skip


class TitleBlockTests(RecognitionFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.part = Item.objects.create(code='DRAW-1', name='底板', drawing_number='ATM-100', drawing_revision='A')

    def attach(self, name='图.png', content=PNG, item=None):
        response = self.clients['mechanical_engineer'].post(
            '/api/business/documents/',
            {'item': (item or self.part).pk, 'category': 'drawing', 'file': SimpleUploadedFile(name, content)},
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def read(self, document, status=200, role='mechanical_engineer', item=None):
        url = f'items/{(item or self.part).pk}/read-title-block/'
        return self.post(role, url, {'document': document}, status=status)

    def test_compares_with_the_item_and_prefills_only_empty_fields(self):
        Item.objects.filter(pk=self.part.pk).update(drawing_revision='')
        self.answer = block()
        before = Item.objects.values().get(pk=self.part.pk)
        result = self.read(self.attach())
        status = {row['field']: row['status'] for row in result['rows']}
        self.assertEqual(
            (status['drawing_number'], status['name'], status['drawing_revision'], status['material'], status['unit']),
            ('same', 'differ', 'empty', 'only', 'only'),
        )
        self.assertEqual(result['fill'], {'drawing_revision': 'A'})
        self.assertIsNone(result['upgrade'])
        self.assertEqual(Item.objects.values().get(pk=self.part.pk), before)

    def test_new_revision_points_to_the_upgrade_flow(self):
        line = BOMLine.objects.create(project=self.project, item=self.part, quantity=1)
        self.project.members.add(self.users['mechanical_engineer'])
        self.answer = block(drawing_revision='B版')
        result = self.read(self.attach())
        self.assertEqual((result['upgrade']['revision'], result['upgrade']['lines'][0]['id']), ('B版', line.pk))
        self.assertEqual(result['fill'], {})
        self.assertIn('升版', '；'.join(result['notices']))
        self.assertEqual(Item.objects.get(pk=self.part.pk).drawing_revision, 'A')
        # 采购不能改 BOM，看得到提示但没有可操作的行。
        self.assertEqual(self.read(Document.objects.get().pk, role='purchaser')['upgrade']['lines'], [])

    def test_unclear_values_and_text_mismatches_are_left_empty(self):
        Item.objects.filter(pk=self.part.pk).update(drawing_revision='', drawing_number='')
        self.answer = block(drawing_revision='?', drawing_number='ATM-999')
        file = self.attach('图.pdf', pdf(['Mounting plate drawing ATM-100 REV A']))
        result = self.read(file)
        self.assertEqual(result['fill'], {})
        notices = '；'.join(result['notices'])
        self.assertIn('版本：有看不清的字', notices)
        self.assertIn('“ATM-999”在 PDF 文字里找不到', notices)

    def test_refusals(self):
        self.answer = block()
        drawing = self.attach()
        self.assertIn('DWG', str(self.read(self.attach('图.dwg', b'AC1032xxxx'), status=400)))
        self.answer = {name: '' for name in block()}
        self.assertIn('没有读出标题栏', str(self.read(self.attach('空.png', PNG + b'1'), status=400)))
        other = Item.objects.create(code='DRAW-2', name='别的')
        self.read(drawing, status=404, item=other)
        self.read('x', status=400)
        for role in ('warehouse', 'member', 'sales_manager', 'hr_admin'):
            self.read(drawing, role=role, status=403)
