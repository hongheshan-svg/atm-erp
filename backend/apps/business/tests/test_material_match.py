"""同一物料不同写法：能认出的提示“可能已有”，不同物料不能混在一起；只提示、不拦截、不合并。数据均为虚构。"""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase

from apps.business.models import Item
from apps.business.services.material_match import compare, features
from apps.core.models import AuditLog
from apps.core.tests.ai_server import configure

from .test_layouts import RecognitionFixtures


def verdict(first, second):
    result = compare(features(first), features(second))
    return result[0] if result else None


def material(name, specification='', **values):
    return {'name': name, 'specification': specification, **values}


class RuleTests(SimpleTestCase):
    def test_writing_differences_are_the_same_material(self):
        base = material('气缸', 'SC50×100', unit='个')
        for other in (
            material('标准气缸', 'SC-50-100', unit='件'),
            material('气缸 ＳＣ５０＊１００', unit='PCS'),
            material('气缸', 'sc 50 x 100mm', unit='只'),
            material('SC-50-100 标准气缸'),
        ):
            self.assertEqual(verdict(base, other), 'same', other)
        self.assertEqual(verdict(material('螺钉', 'Ø8*20'), material('螺钉', '直径8×20毫米')), 'same')
        self.assertEqual(
            verdict(material('AirTAC气缸', 'SC50x100', brand='AirTAC'), material('气缸', 'SC50-100', brand='airtac')),
            'same',
        )

    def test_different_materials_are_never_suggested(self):
        for first, second in (
            (material('气缸', 'SC50x100'), material('气缸', 'SC50x150')),
            (material('气缸', 'SC50x100'), material('气缸', 'SC50x100-S')),
            (material('轴承', '6204-ZZ'), material('轴承', '6204-2RS')),
            (material('内六角螺钉', 'M8x20'), material('内六角螺钉', 'M8x25')),
            (material('内六角螺钉', 'M8x20'), material('外六角螺钉', 'M8x20')),
            (material('左支架', 'ZJ-100-20'), material('右支架', 'ZJ-100-20')),
            (material('电磁阀 常开', '2W-160-15'), material('电磁阀 常闭', '2W-160-15')),
            (material('气缸', 'SC50x100', brand='亚德客'), material('气缸', 'SC50x100', brand='SMC')),
            (
                material('底板', '200x100', drawing_number='A-1', drawing_revision='A'),
                material('底板', '200x100', drawing_number='A-1', drawing_revision='B'),
            ),
            (
                material('底板', '200x100', drawing_number='A-1'),
                material('底板', '200x100', drawing_number='A-2'),
            ),
            (material('螺母', '304'), material('垫片', '304')),
            (material('开关电源', 'S-100-24'), material('开关电源', 'S-100-12')),
        ):
            self.assertIsNone(verdict(first, second), (first, second))

    def test_cases_the_program_cannot_settle_are_marked_unsure(self):
        base = material('气缸', 'SC50x100', brand='亚德客')
        for other in (
            material('气缸', 'SC50x100'),
            material('气缸支架', 'SC50x100', brand='亚德客'),
            material('气缸', 'SC50x100', brand='亚德客', unit='套'),
        ):
            self.assertEqual(verdict(base, other), 'unsure', other)


class MatchApiTests(RecognitionFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.cylinder = self.new_item('气缸', 'SC50×100', brand='亚德客')
        self.other = self.new_item('气缸', 'SC50×150', brand='亚德客')

    def new_item(self, name, specification, **values):
        return Item.objects.create(
            code=f'T{Item.all_objects.count():05d}', name=name, specification=specification, **values
        )

    def buy(self, price):
        self.item = self.cylinder
        self.purchase(self.project, qty='2', price=price, approve=False, over_bom_reason='测试')

    def test_new_material_form_shows_the_existing_one_without_blocking(self):
        data = self.get(
            'purchaser', 'items/similar/', {'name': '标准气缸', 'specification': 'SC-50-100', 'brand': '亚德客'}
        )
        self.assertEqual(
            [(row['id'], row.get('match', {}).get('verdict')) for row in data], [(self.cylinder.pk, 'same')]
        )
        # 编辑自己时不提示自己。
        again = self.get('purchaser', 'items/similar/', {'specification': 'SC-50-100', 'exclude': self.cylinder.pk})
        self.assertFalse([row for row in again if row.get('match')])
        created = self.post(
            'purchaser', 'items/', {'name': '标准气缸', 'specification': 'SC-50-100', 'brand': '亚德客'}, status=201
        )
        self.assertNotEqual(created['id'], self.cylinder.pk)

    def test_duplicate_list_groups_by_model_and_shows_usage_by_role(self):
        twin = self.new_item('SC-50-100 标准气缸', '', brand='亚德客')
        self.new_item('气缸', 'SC50x100', brand='SMC')
        self.new_item('气缸', 'SC50x100', brand='亚德客', is_active=False)
        self.buy('1')
        found = self.get('purchaser', 'items/duplicates/')
        self.assertEqual((found['count'], found['results'][0]['verdict']), (1, 'same'))
        rows = {row['id']: row for row in found['results'][0]['items']}
        self.assertEqual(set(rows), {self.cylinder.pk, twin.pk})
        self.assertEqual((rows[self.cylinder.pk]['purchase_lines'], rows[self.cylinder.pk]['stock']), (1, '0'))
        self.assertNotIn('price', str(found))
        member = self.get('member', 'items/duplicates/')['results'][0]['items'][0]
        self.assertEqual((member['stock'], member['purchase_lines'], member['bom_lines']), (None, None, 0))
        for role in ('hr_admin', 'sales_manager'):
            self.get(role, 'items/duplicates/', status=403)

    def test_duplicate_list_pages_and_queries_do_not_grow_with_items(self):
        for number in range(3):
            self.new_item('接头', f'PC8-0{number}A', brand='x')
            self.new_item('接头', f'PC8 0{number}A', brand='x')
        first = self.get('purchaser', 'items/duplicates/', {'page_size': 2})
        second = self.get('purchaser', 'items/duplicates/', {'page_size': 2, 'page': 2})
        self.assertEqual((first['count'], len(first['results']), len(second['results'])), (3, 2, 1))
        self.get('purchaser', 'items/duplicates/', {'page': 'x'}, status=400)

    def test_item_import_preview_hints_and_still_imports(self):
        schema = self.get('purchaser', 'items/import-schema/')
        headers = [column['label'] for column in schema['columns']]
        row = {'物料名称': '标准气缸', '规格': 'SC-50-100', '单位': '件', '品牌': '亚德客'}
        text = ','.join(headers) + '\n' + ','.join(row.get(label, '') for label in headers) + '\n'
        response = self.clients['purchaser'].post(
            '/api/business/items/import-file/',
            {'file': SimpleUploadedFile('items.csv', text.encode())},
            format='multipart',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['can_import'], response.data['errors'])
        hint = response.data['similar_hints'][0]
        self.assertEqual(
            (hint['row'], hint['candidates'][0]['id'], hint['candidates'][0]['verdict']), (2, self.cylinder.pk, 'same')
        )

    def test_bom_import_preview_hints_only_new_materials(self):
        from apps.business.services.bom_material_import import HEADERS

        row = {
            '需求数量': '1', '物料名称': '气缸支架', '规格': 'SC50-100', '单位': '件', '品牌': '亚德客',
            '产品编码类别': '无图·标准件',
        }  # fmt: skip
        row = {label: value for label, value in row.items() if label in HEADERS}
        text = ','.join(HEADERS) + '\n' + ','.join(row.get(label, '') for label in HEADERS) + '\n'
        response = self.clients['manager'].post(
            f'/api/business/projects/{self.project.pk}/import-preview/',
            {'file': SimpleUploadedFile('bom.csv', text.encode())},
            format='multipart',
            HTTP_IDEMPOTENCY_KEY='preview',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['lines'][0].get('new_material'), response.data)
        self.assertEqual(response.data['similar_hints'][0]['candidates'][0]['id'], self.cylinder.pk)

    def judge(self, ids, status=200, role='purchaser', **target):
        data = {'target': material('气缸支架', 'SC50-100', brand='亚德客', **target), 'candidates': ids}
        return self.post(role, 'items/judge-similar/', data, status=status)

    def test_ai_sees_only_unsure_candidates_and_only_three_fields(self):
        configure(self.ai.url)
        self.buy('987.65')
        self.answer = {
            'results': [
                {'index': 1, 'verdict': 'different', 'reason': '一个是支架'},
                {'index': 9, 'verdict': 'same', 'reason': ''},
            ]
        }
        result = self.judge([self.cylinder.pk, self.other.pk], drawing_number='DWG-SECRET')
        self.assertEqual(result['results'], [{'id': self.cylinder.pk, 'verdict': 'different', 'reason': '一个是支架'}])
        sent = self.sent()
        for private in ('987.65', 'DWG-SECRET', self.cylinder.code, self.project.name, self.supplier.name, 'SC50×150'):
            self.assertNotIn(private, sent)
        self.assertTrue(AuditLog.objects.filter(operation='ai.ask', resource='ai:material-match').exists())
        self.assertTrue(Item.objects.get(pk=self.cylinder.pk).is_active)

    def test_bad_ai_answers_and_forbidden_requests(self):
        self.answer = {'results': [{'index': 1, 'verdict': 'merge', 'reason': ''}]}
        self.assertIn('格式', str(self.judge([self.cylinder.pk], status=400)))
        self.answer = {'results': []}
        self.assertEqual(self.judge([self.cylinder.pk])['results'][0]['verdict'], 'unsure')
        self.judge([self.other.pk], status=400)
        self.judge([self.cylinder.pk] * 6, status=400)
        self.judge(['1'], status=400)
        self.judge([self.cylinder.pk], status=403, role='member')
        configure(self.ai.url, enabled=False)
        self.assertIn('启用', str(self.judge([self.cylinder.pk], status=400)))
        # AI 没启用时程序提示照常。
        self.assertTrue(self.get('purchaser', 'items/similar/', {'specification': 'SC-50-100'})[0]['match'])
