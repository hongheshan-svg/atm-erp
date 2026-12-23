"""客户技术要求整理与类似项目查找。数据均为虚构。"""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.business.models import Entry, SalesOrder
from apps.core.tests.ai_server import configure

from .test_layouts import RecognitionFixtures, pdf
from .test_paper_reading import photo

TEXT = '节拍 12 秒每件。整机长度不超过 3500mm。PLC 指定西门子。节拍要求 8 秒每件。'


def answer(**values):
    return {
        'items': [
            {'category': 'takt', 'requirement': '节拍 12 秒/件', 'quote': '节拍 12 秒每件'},
            {'category': 'size', 'requirement': '整机长 ≤3600mm', 'quote': '整机长度不超过 3500mm'},
            {'category': 'brand', 'requirement': 'PLC 用西门子', 'quote': 'PLC 指定西门子'},
            {'category': 'payment', 'requirement': '预付 30%', 'quote': '预付三成'},
        ],
        'questions': [{'question': '节拍按 12 秒还是 8 秒？', 'reason': '前后矛盾', 'quotes': ['节拍要求 8 秒每件']}],
        'keywords': ['装配线', '装配线', '拧紧', '机'],
        **values,
    }


class RequirementTests(RecognitionFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.customer.name = '某某精机'
        self.customer.save()
        self.sale = self.post(
            'sales_manager',
            'sales/',
            {'name': '拧紧工作站', 'customer': self.customer.pk, 'manager': self.users['sales_manager'].pk},
            status=201,
        )['id']
        self.answer = answer()

    def read(self, data=None, *, role='sales_manager', status=200):
        return self.post(role, f'sales/{self.sale}/read-requirements/', data or {'text': TEXT}, status=status)

    def test_quotes_are_checked_and_missing_topics_are_asked(self):
        result = self.read()
        warnings = {row['category']: row['warning'] for row in result['items']}
        self.assertEqual(warnings['takt'], '')
        self.assertIn('3600', warnings['size'])
        self.assertIn('原文里没找到', warnings['payment'])
        questions = [row['question'] for row in result['questions']]
        self.assertEqual(questions[0], '节拍按 12 秒还是 8 秒？')
        self.assertIn('请问验收标准有什么要求？', questions)
        self.assertNotIn('请问节拍与产能有什么要求？', questions)
        self.assertEqual(result['keywords'], ['装配线', '拧紧'])
        self.assertEqual(SalesOrder.objects.get(pk=self.sale).requirements, '')
        self.assertNotIn(self.customer.name, self.sent())

    def test_text_pdf_is_checked_against_its_own_text_and_scans_cannot_be(self):
        self.answer = answer(items=[{'category': 'takt', 'requirement': '12 s', 'quote': 'takt time 12 s per part'}])
        url = f'sales/{self.sale}/read-requirements/'
        document = SimpleUploadedFile('要求.pdf', pdf(['takt time 12 s per part', 'customer technical requirement']))
        result = self.upload(url, document, role='sales_manager')
        self.assertEqual((result['items'][0]['warning'], result['notices']), ('', []))
        scanned = self.upload(url, photo(), role='sales_manager')
        self.assertIn('没有原文可核对', scanned['notices'][0])
        configure(self.ai.url, documents=False)
        self.upload(url, photo(), role='sales_manager', status=400)

    def test_only_the_responsible_sales_roles_and_bad_answers(self):
        for role in ('manager', 'finance', 'member'):
            self.read(role=role, status=403)
        other = self.post(
            'general_manager',
            'sales/',
            {'name': '别人的单', 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
            status=201,
        )['id']
        self.post('sales_manager', f'sales/{other}/read-requirements/', {'text': TEXT}, status=404)
        self.read(role='general_manager')
        self.read({'text': '   '}, status=400)
        self.answer = answer(items=[])
        self.read(status=400)
        self.answer = answer(items=[{'category': 'price', 'requirement': '报价 10 万', 'quote': ''}])
        self.read({'text': TEXT + '。'}, status=400)
        SalesOrder.objects.filter(pk=self.sale).update(status='cancelled')
        self.read(status=409)

    def similar(self, role, keywords='装配 拧紧', status=200):
        return self.get(role, f'sales/{self.sale}/similar-projects/', {'keywords': keywords}, status=status)

    def test_similar_projects_follow_sales_scope_and_money_permissions(self):
        calls = len(self.ai.requests)
        # self.project 由总经理负责销售：销售经理看不到它，总经理看得到金额和成本。
        self.assertEqual(self.similar('sales_manager')['results'], [])
        found = self.similar('general_manager')['results']
        self.assertEqual([row['id'] for row in found], [self.project.pk])
        self.assertEqual((found[0]['contract_amount'], found[0]['actual_cost']), ('10000.00', '0.00'))
        self.assertEqual(found[0]['keywords'], ['装配'])
        self.assertIsNone(found[0]['days'])
        # 销售经理自己签的单看得到合同额，看不到实际成本。
        SalesOrder.objects.filter(project=self.project).update(manager=self.users['sales_manager'])
        own = self.similar('sales_manager')['results'][0]
        self.assertEqual(own['contract_amount'], '10000.00')
        self.assertNotIn('actual_cost', own)
        self.assertEqual(len(self.ai.requests), calls)
        self.similar('manager', status=403)
        self.similar('sales_manager', keywords='a', status=400)
        self.assertTrue(Entry.objects.filter(project=self.project).exists())
