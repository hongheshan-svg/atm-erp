import uuid
from datetime import date
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.business.models import BOMLine, Item
from apps.business.services import bom_import
from apps.core.models import ActionReceipt, AuditLog, CodeRule

from .test_commercial_chain import BusinessFixtures, freeze_today


class ProductCodingTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()

    def auto_preview(self, project, records):
        import csv
        import io

        from apps.business.services.bom_material_import import HEADERS

        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(HEADERS)
        writer.writerows(records)
        response = self.clients['manager'].post(
            f'/api/business/projects/{project.pk}/import-preview/',
            {'file': SimpleUploadedFile('bom.csv', stream.getvalue().encode())},
            format='multipart',
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_bom_auto_creation_preview_rollback_and_idempotent_confirmation(self):
        project = self.active_project()
        row = ['', '上料', '2', '新增', '', '', '', '新导入气缸', 'ABC-10', '', '', '21', 'SMC', 'standard', '件']
        preview = self.auto_preview(project, [row, [*row[:1], '下料', *row[2:]]])
        self.assertTrue(preview['can_import'], preview)
        self.assertEqual(preview['lines'][0]['item_code'], '确认时自动生成')
        self.assertFalse(Item.objects.filter(name='新导入气缸').exists())
        self.assertEqual(CodeRule.objects.get(key='item').product_counters, {})
        saved = self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        item = Item.objects.get(name='新导入气缸')
        self.assertEqual(item.code, '2199000001')
        self.assertEqual(BOMLine.objects.filter(project=project, item=item).count(), 2)
        self.assertEqual(
            self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']}), saved
        )
        other = self.active_project()
        reuse = self.auto_preview(other, [row])
        self.assertEqual(reuse['lines'][0]['material_action'], '复用相同物料')
        self.post('manager', f'projects/{other.pk}/bom-import-confirm/', {'token': reuse['token']})
        self.assertEqual(Item.objects.filter(name='新导入气缸').count(), 1)

    def test_bom_import_backfills_blank_brand_only_and_saves_without_bom_change(self):
        project = self.active_project()
        blank = Item.objects.create(code='BF-001', name='侧出上壳', specification='H24B-SE', unit='件')
        branded = Item.objects.create(code='BF-002', name='公插芯', specification='HE-024-M', unit='件', brand='哈丁')
        for item in (blank, branded):
            BOMLine.objects.create(project=project, item=item, quantity=2, assembly_unit='上料')

        def demand():
            response = self.clients['manager'].get(f'/api/business/projects/{project.pk}/demand/')
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

        revision = demand()['revision']
        # 「可回导模板」原样导回，只在品牌列补上空缺：BOM 用量不变，也照样可以导入。
        row = ['BF-001', '上料', '2', '', '', '', '', '侧出上壳', 'H24B-SE', '', '', '', '哈丁', '', '件']
        same = ['BF-002', '上料', '2', '', '', '', '', '公插芯', 'HE-024-M', '', '', '', '哈丁', '', '件']
        preview = self.auto_preview(project, [row, same])
        self.assertTrue(preview['can_import'], preview)
        self.assertEqual(
            [line['material_action'] for line in preview['lines']], ['沿用已有物料，补填品牌', '使用已有编码']
        )
        self.assertEqual({line['bom_action'] for line in preview['lines']}, {'unchanged'})
        blank.refresh_from_db()
        self.assertEqual(blank.brand, '')
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        blank.refresh_from_db()
        self.assertEqual(blank.brand, '哈丁')
        self.assertTrue(
            AuditLog.objects.filter(
                operation='item.save', resource=f'item:{blank.pk}', detail__fields=['brand']
            ).exists()
        )
        current = demand()
        self.assertEqual(current['revision'], revision)
        self.assertEqual(
            {line['item_code']: line['brand'] for line in current['lines']}, {'BF-001': '哈丁', 'BF-002': '哈丁'}
        )
        # 规格不同多半是编码填错，仍然拒绝；已有品牌不同只提示并按系统资料为准。都不覆盖主数据。
        rejected = self.auto_preview(
            project, [['BF-001', '上料', '2', '', '', '', '', '侧出上壳', 'H24B-SE-X', '', '', '', '', '', '件']]
        )
        self.assertFalse(rejected['can_import'])
        self.assertIn('请核对编码是否填错', str(rejected['errors']))
        self.assertIn('只会补填原来为空的品牌', str(rejected['errors']))
        tolerated = self.auto_preview(
            project, [['BF-002', '上料', '3', '补料', '', '', '', '公插芯', 'HE-024-M', '', '', '', '浩亭', '', '件']]
        )
        self.assertTrue(tolerated['can_import'], tolerated)
        self.assertEqual(tolerated['lines'][0]['material_action'], '使用已有编码')
        self.assertIn('品牌「哈丁」', tolerated['lines'][0]['material_hint'])
        branded.refresh_from_db()
        self.assertEqual(branded.brand, '哈丁')
        # 补品牌与改用量同一张表：两样都保存。
        third = Item.objects.create(code='BF-003', name='航插上壳', specification='H3A-TE', unit='件')
        BOMLine.objects.create(project=project, item=third, quantity=1, assembly_unit='上料')
        mixed = self.auto_preview(
            project, [['BF-003', '上料', '3', '补料', '', '', '', '航插上壳', 'H3A-TE', '', '', '', '浩亭', '', '件']]
        )
        self.assertTrue(mixed['can_import'], mixed)
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': mixed['token']})
        third.refresh_from_db()
        self.assertEqual(third.brand, '浩亭')
        self.assertEqual(BOMLine.objects.get(project=project, item=third).quantity, 3)

    def test_bom_import_merges_repeated_rows_and_reuses_same_model(self):
        project = self.active_project()
        handle = Item.objects.create(
            code='RM-001', name='把手', specification='XAG66-L132', brand='怡和达', unit='PCS', product_category='21'
        )
        washer = Item.objects.create(
            code='RM-002', name='垫片', specification='M6', brand='淘宝', unit='PCS', product_category='21'
        )

        def row(name, specification, brand, quantity, unit='', code=''):
            return [code, unit, quantity, '', '', '', '', name, specification, '', '', '21', brand, 'standard', 'PCS']

        valve = row('调速阀', 'PTL601A', '亚德客', '10')
        preview = self.auto_preview(
            project,
            [
                valve,
                row('拉手', 'XAG66-L132', '怡和达', '4'),
                row('调速阀', 'PTL601A', '亚德客', '2.5'),
                row('调速阀', 'PTL601A', '亚德客', '3', unit='1工位'),
                row('调速阀', 'PTL601A', '亚德客', '1'),
                row('提手', 'XAG66-L132', '怡和达', '6', code='RM-001'),
            ],
        )
        self.assertTrue(preview['can_import'], preview)
        lines = {line['row']: line for line in preview['lines']}
        # 同物料同单元（空单元也算）的重复行并入首次出现的行；不同单元仍是独立行。
        self.assertEqual(lines[2]['quantity'], '13.500')
        self.assertEqual(lines[2]['merged_rows'], [4, 6])
        self.assertEqual((lines[4]['bom_action'], lines[4]['merged_into']), ('merged', 2))
        self.assertEqual((lines[5]['bom_action'], lines[5]['quantity']), ('create', '3.000'))
        # 规格、品牌、单位相同而名称不同：按型号复用并提示系统名称；填了编码而名称不同同样只提示。
        self.assertEqual(lines[3]['material_action'], '按型号复用已有物料')
        self.assertIn('物料名称「把手」', lines[3]['material_hint'])
        self.assertEqual((lines[7]['material_action'], lines[7]['merged_into']), ('使用已有编码', 3))
        self.assertIn('物料名称「把手」', lines[7]['material_hint'])
        self.assertEqual(lines[3]['quantity'], '10.000')
        self.assertEqual(
            preview['summary'],
            {'create': 3, 'update': 0, 'unchanged': 0, 'merged': 3, 'replace': 0, 'untouched': 0, 'new_materials': 1},
        )
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        created = Item.objects.get(specification='PTL601A')
        self.assertEqual(
            sorted(
                (line.item_id, line.assembly_unit, str(line.quantity))
                for line in BOMLine.objects.filter(project=project)
            ),
            sorted([(handle.pk, '', '10.000'), (created.pk, '', '13.500'), (created.pk, '1工位', '3.000')]),
        )
        self.assertEqual(Item.objects.filter(specification='XAG66-L132').count(), 1)
        handle.refresh_from_db()
        self.assertEqual(handle.name, '把手')

        # 品牌栏是购买渠道时，同规格可能是不同零件：名称不同就另建物料并提示，不拦下整批导入。
        other = self.active_project()
        nut = self.auto_preview(other, [row('螺母', 'M6', '淘宝', '2')])
        self.assertTrue(nut['can_import'], nut['errors'])
        self.assertEqual(nut['lines'][0]['material_action'], '自动新建物料')
        self.assertIn('物料 RM-002「垫片」相同但名称不同', nut['lines'][0]['material_hint'])
        same_name = self.auto_preview(other, [row('垫片', 'M6', '淘宝', '2')])
        self.assertEqual(same_name['lines'][0]['material_action'], '按型号复用已有物料')
        self.assertEqual(same_name['lines'][0]['material_hint'], '')
        # 同一文件内先后两行：预览时前一行的编号还没生成，提示指向行号。
        in_file = self.auto_preview(other, [row('开口销', 'M3*16', '淘宝', '1'), row('定位销', 'M3*16', '淘宝', '1')])
        self.assertTrue(in_file['can_import'], in_file['errors'])
        self.assertEqual(in_file['summary']['new_materials'], 2)
        self.assertIn('与第 2 行「开口销」相同但名称不同', in_file['lines'][1]['material_hint'])
        self.assertEqual(washer.pk, Item.objects.get(specification='M6').pk)

    def test_bom_import_merged_total_decides_update_and_requires_note_once(self):
        project = self.active_project()
        item = Item.objects.create(code='MG-001', name='合并件', specification='MG-1', unit='件')
        BOMLine.objects.create(project=project, item=item, quantity=5, assembly_unit='上料')
        blank = ['MG-001', '上料', '2', '', '', '', '', '', '', '', '', '', '', '', '']
        # 两行合计仍等于现有用量：视为不变。
        unchanged = self.auto_preview(project, [blank, ['MG-001', '上料', '3', *blank[3:]]])
        self.assertEqual(unchanged['summary']['unchanged'], 1)
        self.assertTrue(any(error.get('unchanged') for error in unchanged['errors']))
        # 合计变了就是修改：任一行写了变更说明即可，都没写则报在首次出现的行。
        missing = self.auto_preview(project, [blank, ['MG-001', '上料', '4', *blank[3:]]])
        self.assertEqual([error['row'] for error in missing['errors']], [2])
        self.assertIn('变更说明', missing['errors'][0]['message'])
        noted = self.auto_preview(project, [blank, ['MG-001', '上料', '4', '增加备件', *blank[4:]]])
        self.assertTrue(noted['can_import'], noted)
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': noted['token']})
        line = BOMLine.objects.get(project=project, item=item)
        self.assertEqual((str(line.quantity), line.change_note), ('6.000', '增加备件'))

    def test_bom_import_locks_existing_items_in_key_order_before_backfilling(self):
        import re

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        project = self.active_project()
        low = Item.objects.create(code='LK-001', name='锁序甲', specification='A-1', unit='件')
        high = Item.objects.create(code='LK-002', name='锁序乙', specification='B-1', unit='件')
        # 文件先写主键大的物料：逐行补填品牌会先锁它，与按主键顺序加锁的其他单据交错时死锁。
        rows = [
            [item.code, '上料', '1', '新增', '', '', '', item.name, item.specification, '', '', '', '哈丁', '', '件']
            for item in (high, low)
        ]
        preview = self.auto_preview(project, rows)
        self.assertTrue(preview['can_import'], preview)
        with CaptureQueriesContext(connection) as queries:
            self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        locks = [
            query['sql']
            for query in queries.captured_queries
            if 'FOR UPDATE' in query['sql'] and re.search(r'FROM "lean_item" WHERE', query['sql'])
        ]
        self.assertTrue(locks)
        locked = re.search(r'"lean_item"\."id" IN \(([^)]*)\)', locks[0])
        self.assertIsNotNone(locked, locks[0])
        self.assertEqual({int(value) for value in locked.group(1).split(',')}, {low.pk, high.pk})
        self.assertEqual(set(Item.objects.filter(pk__in=[low.pk, high.pk]).values_list('brand', flat=True)), {'哈丁'})

    def test_bom_import_without_code_backfills_unbranded_same_item_instead_of_duplicating(self):
        project = self.active_project()
        row = ['', '上料', '2', '新增', '', '', '', '长方形接头', 'KDM10P-08', '', '', '21', '', 'standard', '件']
        first = self.auto_preview(project, [row])
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': first['token']})
        item = Item.objects.get(name='长方形接头')
        self.assertEqual(item.brand, '')
        # 原始表补上品牌、编码仍留空再导入：补到原物料上，不新建物料、不新增 BOM 行。
        again = self.auto_preview(project, [[*row[:3], '', *row[4:12], '哈丁', *row[13:]]])
        self.assertTrue(again['can_import'], again)
        self.assertEqual(again['lines'][0]['material_action'], '沿用已有物料，补填品牌')
        self.assertEqual(again['lines'][0]['bom_action'], 'unchanged')
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': again['token']})
        self.assertEqual(Item.objects.filter(name='长方形接头').count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.brand, '哈丁')
        self.assertEqual(BOMLine.objects.filter(project=project).count(), 1)
        # 两个除品牌外相同的无品牌物料：用最早建的那个，预览写明还有哪些。
        Item.objects.create(code='DUP-A', name='直通接头', specification='PC6-01', unit='件', product_category='21')
        Item.objects.create(code='DUP-B', name='直通接头', specification='PC6-01', unit='件', product_category='21')
        ambiguous = self.auto_preview(
            project, [['', '上料', '1', '新增', '', '', '', '直通接头', 'PC6-01', '', '', '21', 'SMC', '', '件']]
        )
        self.assertTrue(ambiguous['can_import'], ambiguous['errors'])
        self.assertEqual(ambiguous['lines'][0]['item_code'], 'DUP-A')
        self.assertIn('2 个相同物料（DUP-A、DUP-B），已使用 DUP-A', ambiguous['lines'][0]['material_hint'])

    def test_bom_import_reuses_materials_other_projects_already_use(self):
        def row(code, name, specification, brand, category='21', drawing=''):
            revision = 'A' if drawing else ''
            return [code, '', '2', '', '', '', '', name, specification, drawing, revision, category, brand, '', '件']

        valve = row('V-01', '电磁阀', '4V210-08', '亚德客')
        plate = row('P-01', '底板', '6061', '', '11', 'A26-01')
        first = self.active_project()
        preview = self.auto_preview(first, [valve, plate])
        self.post('manager', f'projects/{first.pk}/bom-import-confirm/', {'token': preview['token']})
        count = Item.objects.count()
        # 另一个项目也用到：编码写法不同、编码留空、名称写法不同或图纸件规格写法不同，都沿用已有物料。
        second = self.active_project()
        again = self.auto_preview(
            second,
            [
                ['Z-99', *valve[1:]],
                row('Z-98', '电磁换向阀', '4V210-08', '亚德客'),
                row('', '底板', '6061-T6', '', '11', 'A26-01'),
            ],
        )
        self.assertTrue(again['can_import'], again['errors'])
        self.assertEqual([line['item_code'] for line in again['lines']], ['V-01', 'V-01', 'P-01'])
        self.assertIn('表中编码 Z-99 系统里没有，相同物料是 V-01', again['lines'][0]['material_hint'])
        self.assertEqual(again['summary']['new_materials'], 0)
        self.post('manager', f'projects/{second.pk}/bom-import-confirm/', {'token': again['token']})
        self.assertEqual(Item.objects.count(), count)
        self.assertEqual(
            sorted(BOMLine.objects.filter(project=second).values_list('item__code', 'quantity')),
            [('P-01', Decimal('2')), ('V-01', Decimal('4'))],
        )
        # 第一个项目的需求不受影响。
        self.assertEqual(BOMLine.objects.get(project=first, item__code='V-01').quantity, 2)
        # 停用的物料仍须先处理，不悄悄换用或重复建码。
        Item.objects.filter(code='V-01').update(is_active=False)
        stopped = self.auto_preview(self.active_project(), [['', *valve[1:]]])
        self.assertIn('V-01 已停用', str(stopped['errors']))

    def test_bom_auto_creation_validation_failure_and_stale_token_are_atomic(self):
        project = self.active_project()
        row = ['', '上料', '2', '新增', '', '', '', '失败不得落库', 'ABC', '', '', '21', '', 'standard', '件']
        bad = self.auto_preview(project, [row, ['', '下料', '-1', *row[3:]]])
        self.assertFalse(bad['can_import'])
        self.assertFalse(Item.objects.filter(name='失败不得落库').exists())
        preview = self.auto_preview(project, [row])
        BOMLine.objects.create(project=project, item=self.item, quantity=1)
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']}, status=409)
        self.assertFalse(Item.objects.filter(name='失败不得落库').exists())
        self.assertEqual(CodeRule.objects.get(key='item').product_counters, {})
        self.post('member', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']}, status=403)

    def test_invalid_material_preview_keeps_all_rows_and_collects_errors_without_writes(self):
        project = self.active_project()
        row = ['', '上料', '2', '', '', '', '吴兴广', '预览气缸', 'ABC', '', '', '21', '', '标准件', '件']
        bad_material = ['', '', '1', '', '', '', '', '预览机架', '', '图001', 'A', '有图钣金件', '', '钣金', 'PCS']
        counts = [model.objects.count() for model in (Item, BOMLine, ActionReceipt, AuditLog)]
        preview = self.auto_preview(
            project, [row, bad_material, [''] * 15, ['', '下料', '-1', *row[3:]], ['', '装配', '3', *row[3:]]]
        )
        self.assertFalse(preview['can_import'])
        self.assertNotIn('token', preview)
        self.assertEqual([line['row'] for line in preview['lines']], [2, 3, 5, 6])
        self.assertEqual([issue['row'] for issue in preview['errors']], [3, 5])
        problem = preview['lines'][1]
        self.assertEqual(problem['item_name'], '预览机架')
        self.assertEqual(problem['product_category'], '有图钣金件')
        for field in ('规格', '产品编码类别', '物料类别'):
            self.assertIn(field, problem['validation_error'])
        self.assertIn('数量', preview['lines'][2]['validation_error'])
        self.assertEqual(preview['lines'][0]['item_code'], '确认时自动生成')
        self.assertNotIn('item', preview['lines'][0])
        self.assertEqual(preview['lines'][3]['validation_error'], '')
        self.assertEqual([model.objects.count() for model in (Item, BOMLine, ActionReceipt, AuditLog)], counts)
        self.assertEqual(CodeRule.objects.get(key='item').product_counters, {})

    def test_xlsx_invalid_materials_are_visible_with_dates_and_empty_extra_column(self):
        import io

        from openpyxl import Workbook

        from apps.business.services.bom_material_import import HEADERS

        project = self.active_project()
        book = Workbook()
        sheet = book.active
        sheet.title = '数据'
        sheet.append([*HEADERS, None])
        sheet.append(
            [
                '',
                '机械手',
                4,
                '',
                date(2026, 9, 25),
                date(2026, 9, 10),
                '吴兴广',
                '滑块',
                'HGW20CC',
                '',
                'PCS',
                '无图标准件',
                '上银',
                '标准件',
                'PCS',
            ]
        )
        sheet.append(['', '', 1, '', '', '', '', '防锈润滑剂', '24瓶装', '', '', '', '', '无图其它', ''])
        stream = io.BytesIO()
        book.save(stream)
        response = self.clients['manager'].post(
            f'/api/business/projects/{project.pk}/import-preview/',
            {'file': SimpleUploadedFile('bom.xlsx', stream.getvalue())},
            format='multipart',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['can_import'])
        self.assertEqual(len(response.data['lines']), 2)
        self.assertEqual(response.data['lines'][0]['required_date'], '2026-09-25')
        self.assertEqual([issue['row'] for issue in response.data['errors']], [2, 3])
        self.assertIn('单位', response.data['errors'][1]['message'])
        self.assertNotIn('token', response.data)
        self.assertFalse(Item.objects.filter(name__in=['滑块', '防锈润滑剂']).exists())
        self.assertEqual(CodeRule.objects.get(key='item').product_counters, {})

    def test_bom_confirmation_rechecks_purchase_floor_and_rolls_back_material(self):
        project = self.active_project()
        BOMLine.objects.create(project=project, item=self.item, quantity=3)
        row = ['', '上料', '2', '新增', '', '', '', '确认失败不得落库', 'ABC', '', '', '21', '', 'standard', '件']
        preview = self.auto_preview(project, [row, [self.item.code, '', '2', '减少', '', '', '', *([''] * 8)]])
        self.assertTrue(preview['can_import'], preview)
        self.purchase(project, qty='3.000')
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']}, status=400)
        self.assertFalse(Item.objects.filter(name='确认失败不得落库').exists())
        self.assertEqual(CodeRule.objects.get(key='item').product_counters, {})
        self.assertEqual(BOMLine.objects.get(project=project).quantity, 3)

    def test_category_sequences_years_and_no_reuse(self):
        with freeze_today(date(2026, 9, 11)):
            self.assertEqual(CodeRule.generate_code('item', product_category='11'), '1126000001')
            self.assertEqual(CodeRule.generate_code('item', product_category='12'), '1226000001')
            self.assertEqual(CodeRule.generate_code('item', product_category='21'), '2199000001')
        with freeze_today(date(2027, 1, 1)):
            self.assertEqual(CodeRule.generate_code('item', product_category='11'), '1127000001')
            self.assertEqual(CodeRule.generate_code('item', product_category='21'), '2199000002')
        Item.all_objects.create(code='2299000001', name='已删编码', is_deleted=True)
        self.assertEqual(CodeRule.generate_code('item', product_category='22'), '2299000002')

    def test_api_requires_drawing_and_preserves_version_identity(self):
        data = {'name': '台板', 'specification': '6061 300×200', 'product_category': '11'}
        self.post('purchaser', 'items/', data, status=400)
        self.assertEqual(CodeRule.objects.get(key='item').product_counters, {})
        result = self.post(
            'purchaser', 'items/', {**data, 'drawing_number': 'a2605-01-0002', 'drawing_revision': 'A'}, status=201
        )
        item = Item.objects.get(pk=result['id'])
        self.assertRegex(item.code, r'^11\d{8}$')
        response = self.clients['purchaser'].patch(
            f'/api/business/items/{item.pk}/',
            {'drawing_revision': 'B'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='version-change',
        )
        self.assertEqual(response.status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.drawing_revision, 'A')
        self.post(
            'purchaser',
            'items/',
            {**data, 'name': '另一台板', 'drawing_number': 'A2605-01-0002', 'drawing_revision': 'a'},
            status=400,
        )
        self.post(
            'purchaser',
            'items/',
            {**data, 'drawing_number': 'a2605-01-0002', 'drawing_revision': 'B'},
            status=201,
        )
        self.post('member', 'items/', {**data, 'drawing_number': 'new'}, status=403)
        self.post('purchaser', 'items/', {'name': '旧自定义', 'code': '000123'}, status=201)
        self.assertTrue(Item.objects.filter(code='000123').exists())

    def test_deleted_unreferenced_item_releases_drawing_but_keeps_code(self):
        # 管理员删除的误建物料不可见也不能恢复，不应继续占用图号版本；物料编码仍全局唯一（含软删除）。
        data = {
            'name': '安装支架',
            'specification': 'Q235 5mm',
            'product_category': '12',
            'drawing_number': 'DN-PA-1',
            'drawing_revision': 'A',
        }
        created = self.post('purchaser', 'items/', data, status=201)
        self.post('admin', 'record-deletions/', {'resource': 'items', 'ids': [created['id']], 'reason': '误建'})
        self.assertTrue(Item.all_objects.get(pk=created['id']).is_deleted)
        recreated = self.post(
            'purchaser', 'items/', {**data, 'drawing_number': 'dn-pa-1', 'drawing_revision': 'a'}, status=201
        )
        deleted_code = Item.all_objects.get(pk=created['id']).code
        self.assertNotEqual(Item.objects.get(pk=recreated['id']).code, deleted_code)
        # 停用但未删除的物料仍占用图号，提示复用。
        Item.objects.filter(pk=recreated['id']).update(is_active=False)
        rejected = self.post('purchaser', 'items/', {**data, 'name': '另一支架'}, status=400)
        self.assertIn('drawing_number', rejected)
        rejected = self.post('purchaser', 'items/', {'name': '误建编码', 'code': deleted_code}, status=400)
        self.assertIn('code', rejected)
        # 物料导入与 BOM 物料导入沿用同一判重：再删除后可按同一图号版本重建。
        self.post('admin', 'record-deletions/', {'resource': 'items', 'ids': [recreated['id']], 'reason': '误建'})
        content = (
            '物料编码,物料名称,规格,图号,图档版本,产品编码类别,品牌,物料类别,单位,独立建码原因\n'
            ',安装支架,Q235 5mm,DN-PA-1,A,有图·钣金,,,件,\n'
        )
        response = self.clients['purchaser'].post(
            '/api/business/items/import-file/',
            {'file': SimpleUploadedFile('items.csv', content.encode())},
            format='multipart',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['can_import'], response.data)
        project = self.active_project()
        row = ['', '', '1', '新增', '', '', '', '安装支架', 'Q235 5mm', 'DN-PA-1', 'A', '12', '', '', '件']
        preview = self.auto_preview(project, [row])
        self.assertTrue(preview['can_import'], preview)
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        imported = Item.objects.get(drawing_number='DN-PA-1')
        self.assertEqual(BOMLine.objects.get(project=project).item, imported)
        self.assertEqual(Item.all_objects.filter(drawing_number__iexact='DN-PA-1').count(), 3)

    def test_new_bom_template_dates_and_legacy_preservation(self):
        project = self.active_project()
        raw = ','.join(bom_import.HEADERS) + f'\n{self.item.code},上料,2,新增,2026-10-01,2026-09-11,设计员\n'
        preview = bom_import.preview(project, SimpleUploadedFile('bom.csv', raw.encode()))
        self.assertTrue(preview['can_import'], preview)
        line = preview['lines'][0]
        keys = ('item', 'quantity', 'change_note', 'assembly_unit', 'required_date', 'application_date', 'applicant')
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': preview['expected_revision'], 'lines': [{key: line[key] for key in keys}]},
        )
        saved = BOMLine.objects.get(project=project)
        self.assertEqual(saved.required_date, date(2026, 10, 1))
        old = bom_import.preview(
            project,
            SimpleUploadedFile('old.csv', f'物料编码,单元,需求数量,变更说明\n{self.item.code},上料,3,调整\n'.encode()),
        )
        self.assertTrue(old['can_import'])
        old_line = old['lines'][0]
        self.assertNotIn('required_date', old_line)
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': old['expected_revision'], 'lines': [{key: old_line[key] for key in keys[:4]}]},
        )
        saved.refresh_from_db()
        self.assertEqual(saved.required_date, date(2026, 10, 1))
        bad = bom_import.preview(
            project, SimpleUploadedFile('bad.csv', raw.replace('2026-10-01', '2026-02-30').encode())
        )
        self.assertFalse(bad['can_import'])

    def test_previous_item_template_and_new_category_template(self):
        for content in (
            '物料编码,物料名称,规格,品牌,物料类别,单位,独立建码原因\nOLD001,旧模板件,ABC,SMC,标准件,件,\n',
            '物料编码,物料名称,规格,图号,图档版本,产品编码类别,品牌,物料类别,单位,独立建码原因\n,新模板件,DEF,,,无图·标准件,SMC,标准件,件,\n',
        ):
            response = self.clients['purchaser'].post(
                '/api/business/items/import-file/',
                {'file': SimpleUploadedFile('items.csv', content.encode())},
                format='multipart',
            )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data['can_import'], response.data)
        self.assertFalse(Item.objects.filter(name='新模板件').exists())
        self.assertEqual(CodeRule.objects.get(key='item').product_counters, {})


class PurchaseLinkTests(BusinessFixtures, TestCase):
    """网购件的购买链接：物料资料可填，BOM 导入可带入或补填，BOM 缺料、采购明细和导出都能看到。"""

    SHARE = '【淘宝】假一赔四 https://m.tb.cn/h.TzQ9AbC?tk=Ab12CdEf CZ0001 「M6膨胀螺栓 304不锈钢」\n点击链接直接打开'

    def setUp(self):
        self.setup_business()

    def link_preview(self, project, rows, headers=None):
        import csv
        import io

        from apps.business.services.bom_material_import import HEADERS

        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(headers or HEADERS)
        writer.writerows(rows)
        response = self.clients['manager'].post(
            f'/api/business/projects/{project.pk}/import-preview/',
            {'file': SimpleUploadedFile('bom.csv', stream.getvalue().encode())},
            format='multipart',
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    @staticmethod
    def row(code, name, spec, link, quantity='2', note='', remark=''):
        # 列顺序见 BOM_COLUMNS：编码…单位（15 列）、替换原编码、购买链接、备注。
        category = '' if code else '无图·标准件'
        return [
            code,
            '上料',
            quantity,
            note,
            '',
            '',
            '',
            name,
            spec,
            '',
            '',
            category,
            '淘宝',
            '',
            'PCS',
            '',
            link,
            remark,
        ]

    def test_item_link_keeps_only_the_url_from_share_text_and_rejects_non_links(self):
        created = self.post(
            'purchaser',
            'items/',
            {'name': '膨胀螺栓', 'specification': 'M6*60', 'unit': 'PCS', 'purchase_url': self.SHARE},
            status=201,
        )
        item = Item.objects.get(pk=created['id'])
        self.assertEqual(item.purchase_url, 'https://m.tb.cn/h.TzQ9AbC?tk=Ab12CdEf')
        for value, message in (
            ('淘宝搜 M6 膨胀螺栓', 'http:// 或 https://'),
            ('javascript:alert(1)', 'http:// 或 https://'),
            ('https://item.taobao.com/item.htm?id=' + '9' * 1000, '最长1000字符'),
        ):
            with self.subTest(value=value[:30]):
                response = self.clients['purchaser'].patch(
                    f'/api/business/items/{item.pk}/',
                    {'purchase_url': value},
                    format='json',
                    HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
                )
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(message, str(response.data['purchase_url']))
        # 链接不是物料身份：已被 BOM 引用、已按类别编码的物料照样可以改链接或清空。
        coded = Item.objects.create(
            code='2199000777', name='接头', specification='PC6-01', unit='PCS', product_category='21'
        )
        BOMLine.objects.create(project=self.active_project(), item=coded, quantity=1)
        response = self.clients['mechanical_engineer'].patch(
            f'/api/business/items/{coded.pk}/',
            {'purchase_url': 'https://item.jd.com/100012.html'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 200, response.data)
        coded.refresh_from_db()
        self.assertEqual(coded.purchase_url, 'https://item.jd.com/100012.html')
        self.clients['mechanical_engineer'].patch(
            f'/api/business/items/{coded.pk}/',
            {'purchase_url': ''},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        coded.refresh_from_db()
        self.assertEqual(coded.purchase_url, '')
        listed = self.clients['purchaser'].get('/api/business/items/', {'search': '膨胀螺栓'}).data
        rows = listed['results'] if isinstance(listed, dict) else listed
        self.assertEqual(rows[0]['purchase_url'], 'https://m.tb.cn/h.TzQ9AbC?tk=Ab12CdEf')

    def test_bom_import_brings_links_in_without_overwriting_and_never_blocks_the_row(self):
        project = self.active_project()
        blank = Item.objects.create(code='PL-001', name='垫片', specification='M6平垫', unit='PCS', brand='淘宝')
        linked = Item.objects.create(
            code='PL-002',
            name='弹簧',
            specification='0.8*6*20',
            unit='PCS',
            brand='淘宝',
            purchase_url='https://item.taobao.com/item.htm?id=1',
        )
        for item in (blank, linked):
            BOMLine.objects.create(project=project, item=item, quantity=2, assembly_unit='上料')
        revision = self.clients['manager'].get(f'/api/business/projects/{project.pk}/demand/').data['revision']
        # 「可回导模板」只补了链接列：用量都没变，也能导入，原来没有链接的补上，已有的不覆盖。
        preview = self.link_preview(
            project,
            [
                self.row('PL-001', '垫片', 'M6平垫', self.SHARE),
                self.row('PL-002', '弹簧', '0.8*6*20', 'https://item.taobao.com/item.htm?id=2'),
                self.row('', '定位销', 'Φ6*20', 'https://detail.tmall.com/item.htm?id=3', quantity='4', note='新增'),
                self.row('', '膨胀螺栓', 'M8*80', '见淘宝收藏夹', quantity='12', note='新增'),
            ],
        )
        self.assertTrue(preview['can_import'], preview)
        hints = [line['material_hint'] for line in preview['lines']]
        self.assertEqual(hints[0], '已补填购买链接。')
        self.assertIn('购买链接与系统不同，已按系统为准', hints[1])
        self.assertEqual(hints[2], '')
        self.assertIn('不是以 http:// 或 https:// 开头的网址，未保存', hints[3])
        blank.refresh_from_db()
        self.assertEqual(blank.purchase_url, '', '预览整体回滚，不改主数据')
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        blank.refresh_from_db()
        linked.refresh_from_db()
        self.assertEqual(blank.purchase_url, 'https://m.tb.cn/h.TzQ9AbC?tk=Ab12CdEf')
        self.assertEqual(linked.purchase_url, 'https://item.taobao.com/item.htm?id=1')
        self.assertEqual(Item.objects.get(name='定位销').purchase_url, 'https://detail.tmall.com/item.htm?id=3')
        self.assertEqual(Item.objects.get(name='膨胀螺栓').purchase_url, '')
        self.assertTrue(
            AuditLog.objects.filter(
                operation='item.save', resource=f'item:{blank.pk}', detail__fields=['purchase_url']
            ).exists()
        )
        demand = self.clients['manager'].get(f'/api/business/projects/{project.pk}/demand/').data
        self.assertNotEqual(demand['revision'], revision)
        links = {line['item_code']: line['purchase_url'] for line in demand['lines']}
        self.assertEqual(links['PL-001'], 'https://m.tb.cn/h.TzQ9AbC?tk=Ab12CdEf')
        # 只补链接、用量不变的回导文件：同样可以导入（否则「与当前 BOM 一致」会挡住）。
        third = Item.objects.create(code='PL-003', name='挡圈', specification='Φ10', unit='PCS', brand='淘宝')
        BOMLine.objects.create(project=project, item=third, quantity=1, assembly_unit='上料')
        only_link = self.link_preview(
            project, [self.row('PL-003', '挡圈', 'Φ10', 'https://item.taobao.com/item.htm?id=4', quantity='1')]
        )
        self.assertTrue(only_link['can_import'], only_link)
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': only_link['token']})
        third.refresh_from_db()
        self.assertEqual(third.purchase_url, 'https://item.taobao.com/item.htm?id=4')

    def test_bom_import_saves_remarks_without_requiring_a_change_note(self):
        project = self.active_project()
        kept, changed = (
            Item.objects.create(
                code=f'RM-{tail}', name=f'垫片{tail}', specification=f'M{tail}', unit='PCS', brand='淘宝'
            )
            for tail in (1, 2)
        )
        for item in (kept, changed):
            BOMLine.objects.create(project=project, item=item, quantity=2, assembly_unit='上料', remark='原备注')
        rows = [
            self.row('RM-1', '垫片1', 'M1', ''),
            self.row('RM-2', '垫片2', 'M2', '', remark='急件'),
            self.row('', '定位销', 'Φ6*20', '', note='新增', remark='一号工位'),
            self.row('', '定位销', 'Φ6*20', '', note='新增', remark='二号工位'),
        ]
        preview = self.link_preview(project, rows)
        self.assertTrue(preview['can_import'], preview)
        self.assertEqual(preview['lines'][0]['material_hint'], '')
        self.assertEqual(preview['lines'][1]['material_hint'], '备注由「原备注」改为「急件」。')
        self.assertEqual(preview['lines'][1]['bom_action'], 'unchanged')
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        remarks = dict(BOMLine.objects.filter(project=project).values_list('item__name', 'remark'))
        self.assertEqual(remarks, {'垫片1': '原备注', '垫片2': '急件', '定位销': '一号工位；二号工位'})
        # 只改备注的文件也能导入；与现有备注相同则没有变化。
        only = self.link_preview(project, [self.row('RM-1', '垫片1', 'M1', '', remark='新备注')])
        self.assertTrue(only['can_import'], only)
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': only['token']})
        self.assertEqual(BOMLine.objects.get(project=project, item=kept).remark, '新备注')
        self.assertFalse(self.link_preview(project, rows[:1])['can_import'])
        too_long = self.link_preview(project, [self.row('RM-1', '垫片1', 'M1', '', remark='x' * 501)])
        self.assertFalse(too_long['can_import'])
        self.assertIn('备注', str(too_long['errors']))

    def test_previous_bom_templates_without_link_column_still_import(self):
        from apps.business.services.bom_material_import import HEADERS

        project = self.active_project()
        for headers in (HEADERS[:-1], HEADERS[:-2], HEADERS[:-3]):
            with self.subTest(columns=len(headers)):
                row = self.row('', f'旧模板物料{len(headers)}', f'OLD-{len(headers)}', '', note='新增')[: len(headers)]
                preview = self.link_preview(project, [row], headers=headers)
                self.assertTrue(preview['can_import'], preview)
                self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
                self.assertEqual(Item.objects.get(name=f'旧模板物料{len(headers)}').purchase_url, '')

    def test_link_shows_in_purchase_lines_bom_template_export_and_item_import(self):
        import csv
        import io

        from openpyxl import load_workbook

        project = self.active_project()
        item = Item.objects.create(
            code='PL-010',
            name='气缸',
            specification='TCL32X50S',
            unit='PCS',
            brand='淘宝',
            purchase_url='https://item.taobao.com/item.htm?id=10',
        )
        line = BOMLine.objects.create(project=project, item=item, quantity=1, assembly_unit='上料', remark='一号工位')
        lines = self.clients['manager'].get('/api/business/bom/', {'project': project.pk}).data
        lines = lines['results'] if isinstance(lines, dict) else lines
        self.assertEqual(lines[0]['purchase_url'], 'https://item.taobao.com/item.htm?id=10')
        response = self.clients['manager'].post(
            '/api/business/bom/export/',
            {'project': project.pk, 'ids': [line.pk], 'file_format': 'xlsx', 'layout': 'import'},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(io.BytesIO(response.content)).active
        header = [cell.value for cell in sheet[1]]
        self.assertEqual(header[-2:], ['购买链接', '备注'])
        self.assertEqual(sheet.cell(row=2, column=len(header) - 1).value, 'https://item.taobao.com/item.htm?id=10')
        self.assertEqual(sheet.cell(row=2, column=len(header)).value, '一号工位')
        # 物料导入模板末尾多一列「购买链接」，带分享文字导入时只存链接；旧模板照常接受。
        from apps.business.services.transfers import SCHEMAS

        labels = [label for label, _ in SCHEMAS['items'][1]]
        self.assertEqual(labels[-1], '购买链接')
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(labels)
        writer.writerow(['', '导入螺母', 'M6', '', '', '', '淘宝', '', 'PCS', '', self.SHARE])
        preview = self.clients['purchaser'].post(
            '/api/business/items/import-file/',
            {'file': SimpleUploadedFile('items.csv', stream.getvalue().encode())},
            format='multipart',
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        self.post('purchaser', 'items/import-confirm/', {'token': preview.data['token']})
        self.assertEqual(Item.objects.get(name='导入螺母').purchase_url, 'https://m.tb.cn/h.TzQ9AbC?tk=Ab12CdEf')


class DrawingOwnerImportTests(BusinessFixtures, TestCase):
    """表里的编码系统里没有、同图号同版本的物料已在系统里：名称一致按系统编码沿用，不一致拦下并写出系统编码。"""

    def setUp(self):
        self.setup_business()
        self.owner = Item.objects.create(
            code='1126000123',
            name='气缸安装板',
            specification='A2608-01-000030',
            drawing_number='A2608-01-000030',
            drawing_revision='A',
            unit='PCS',
            product_category='11',
            part_type='custom',
        )

    def preview(self, project, rows):
        return PurchaseLinkTests.link_preview(self, project, rows)

    @staticmethod
    def row(code, name, drawing='a2608-01-000030', revision='a'):
        return [
            code,
            '模具',
            '1',
            '',
            '',
            '',
            '',
            name,
            drawing.upper(),
            drawing,
            revision,
            '有图·机加',
            '',
            '非标件',
            'PCS',
            '',
            '',
        ]

    def test_unknown_code_with_existing_drawing_uses_the_system_item(self):
        project = self.active_project()
        preview = self.preview(project, [self.row('1326000056', '气缸安装板')])
        self.assertTrue(preview['can_import'], preview['errors'])
        line = preview['lines'][0]
        self.assertEqual(line['material_action'], '按图号使用已有物料')
        self.assertIn('表中编码 1326000056 系统里没有；同图号同版本的物料是 1126000123', line['material_hint'])
        self.post('manager', f'projects/{project.pk}/bom-import-confirm/', {'token': preview['token']})
        self.assertEqual(
            list(BOMLine.objects.filter(project=project).values_list('item__code', flat=True)), ['1126000123']
        )
        self.assertFalse(Item.all_objects.filter(code='1326000056').exists())

    def test_different_name_or_stopped_owner_is_rejected_with_the_system_code(self):
        project = self.active_project()
        rejected = self.preview(project, [self.row('1326000056', '定位底模')])
        self.assertFalse(rejected['can_import'])
        self.assertIn('图号 A2608-01-000030 A版已是物料 1126000123「气缸安装板」', str(rejected['errors']))
        self.assertIn('把编码改成 1126000123', str(rejected['errors']))
        self.owner.is_active = False
        self.owner.save()
        stopped = self.preview(project, [self.row('1326000056', '气缸安装板')])
        self.assertIn('该物料已停用', str(stopped['errors']))
        response = self.clients['purchaser'].post(
            '/api/business/items/',
            {
                'name': '气缸安装板',
                'specification': 'X',
                'unit': 'PCS',
                'product_category': '11',
                'drawing_number': 'A2608-01-000030',
                'drawing_revision': 'A',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('物料 1126000123「气缸安装板」（已停用）', str(response.data['drawing_number']))
