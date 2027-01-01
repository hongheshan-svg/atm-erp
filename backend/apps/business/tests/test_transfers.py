import csv
import io
import zipfile
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import Workbook, load_workbook

from apps.accounts.models import User
from apps.business.models import (
    BOMLine,
    Item,
    Partner,
    Payment,
    Project,
    PurchaseOrder,
    SalesOrder,
    Stock,
    Task,
    TimeEntry,
)
from apps.business.services import transfers
from apps.business.services.import_guides import GUIDE_MARKER, GUIDE_SHEET
from apps.core.models import ActionReceipt, AuditLog, CodeRule

from .test_commercial_chain import TODAY, BusinessFixtures


class TransferTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()

    def preview(self, resource, rows, role='admin', xlsx=False):
        headers = [label for label, _ in transfers.LEGACY_SCHEMAS[resource][1]]
        if xlsx:
            output = io.BytesIO()
            book = Workbook()
            book.active.append(headers)
            for row in rows:
                book.active.append(row)
            book.save(output)
            content = output.getvalue()
        else:
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(headers)
            writer.writerows(rows)
            content = output.getvalue().encode()
        return self.clients[role].post(
            f'/api/business/{resource}/import-file/',
            {'file': SimpleUploadedFile('rows.xlsx' if xlsx else 'rows.csv', content)},
            format='multipart',
        )

    def commit(self, resource, preview, role='admin', status=200):
        return self.post(role, resource + '/import-confirm/', {'token': preview.data['token']}, status=status)

    def test_partner_templates_downloaded_before_the_email_column_still_import(self):
        # 表头逐字写出：客户手里已下载的模板不会跟着代码变。
        old = ['名称', '类型', '联系人', '电话', '地址']
        current = ['往来单位', '类型', '联系人', '电话', '采购账期', '自定义月结天数', '地址', '往来单位编码']
        for number, (headers, extra) in enumerate(
            (
                (old, {}),
                ([*old, '采购账期', '自定义月结天数'], {}),
                (current[:-1], {}),
                (current, {}),
                ([*current, '邮箱'], {'邮箱': 'sales@example.com'}),
            )
        ):
            with self.subTest(headers=headers):
                name = f'旧模板单位{number}'
                values = {'名称': name, '往来单位': name, '类型': '客户', **extra}
                content = ','.join(headers) + '\n' + ','.join(values.get(label, '') for label in headers) + '\n'
                preview = self.clients['admin'].post(
                    '/api/business/partners/import-file/',
                    {'file': SimpleUploadedFile('rows.csv', content.encode())},
                    format='multipart',
                )
                self.assertEqual(preview.status_code, 200, preview.data)
                self.assertIsNone(preview.data['recognized'])
                self.commit('partners', preview)
                self.assertEqual(Partner.objects.get(name=name).email, extra.get('邮箱', ''))

    def test_keyed_confirm_locks_once_and_still_authorizes_each_row(self):
        from datetime import date, timedelta

        from apps.business.services import task_supervision

        engineer = self.users['mechanical_engineer']
        project = self.active_project()
        project.members.add(engineer)
        Project.objects.filter(pk=project.pk).update(task_supervisors={'mechanical': engineer.pk})
        task = Task.objects.create(
            project=project, title='结构设计', kind='design', discipline='mechanical', assignee=engineer
        )
        today = date.fromisoformat(TODAY)
        rows = [[str(task.pk), engineer.username, str(today - timedelta(days=i)), '1', '设计'] for i in range(3)]
        preview = self.preview('time', rows, role='mechanical_engineer')
        self.assertTrue(preview.data['can_import'], preview.data)
        with (
            patch.object(transfers, 'lock_batch', wraps=transfers.lock_batch) as locks,
            patch.object(
                task_supervision, 'require_confirmation', wraps=task_supervision.require_confirmation
            ) as checks,
        ):
            result = self.commit('time', preview, role='mechanical_engineer')
        self.assertEqual(result['count'], 3)
        # 请求键与预览凭据两层回执嵌套在同一事务里：整批只加一次锁、每行只授权一次（原来 3 次加锁、每行 2 次）。
        self.assertEqual(locks.call_count, 1)
        self.assertEqual(checks.call_count, 3)
        # 逐行授权仍在确认时按当前事实执行：预览后专业主管变更，确认被拒且整批不写入。
        later = self.preview(
            'time',
            [[str(task.pk), engineer.username, str(today + timedelta(days=5)), '1', '设计']],
            role='mechanical_engineer',
        )
        self.assertTrue(later.data['can_import'], later.data)
        Project.objects.filter(pk=project.pk).update(task_supervisors={'mechanical': self.users['manager'].pk})
        self.commit('time', later, role='mechanical_engineer', status=403)
        self.assertEqual(TimeEntry.objects.filter(task=task).count(), 3)

    def test_preview_rollback_confirmation_idempotency_and_changed_data(self):
        counter = CodeRule.objects.get(key='item').counter
        receipts = ActionReceipt.objects.count()
        preview = self.preview('items', [['NEW', '新物料', '规格', '件'], ['', '自动编码', '', '台']], xlsx=True)
        self.assertTrue(preview.data['can_import'], preview.data)
        self.assertEqual(Item.objects.count(), 1)
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.assertEqual(CodeRule.objects.get(key='item').counter, counter)
        result = self.commit('items', preview)
        self.assertEqual(result['count'], 2)
        self.assertEqual(self.commit('items', preview), result)
        self.assertEqual(Item.objects.count(), 3)
        later = self.preview('items', [['A', '一', '', '件'], ['B', '二', '', '件']])
        Item.objects.create(code='B', name='被其他操作占用')
        self.commit('items', later, status=400)
        self.assertFalse(Item.objects.filter(code='A').exists())

    def test_invalid_duplicate_token_permission_and_expiry(self):
        preview = self.preview('items', [['X', '一', '', '件'], ['X', '二', '', '件']])
        self.assertFalse(preview.data['can_import'])
        self.assertEqual(preview.data['errors'][0]['row'], 3)
        self.assertFalse(Item.objects.filter(code='X').exists())
        self.assertEqual(self.preview('items', [['X', '一', '', '件']], role='member').status_code, 403)
        valid = self.preview('items', [['X', '一', '', '件']])
        self.commit('items', valid, role='manager', status=400)
        self.post('admin', 'items/import-confirm/', {'token': valid.data['token'] + 'bad'}, status=400)
        with patch('django.core.signing.time.time', return_value=9999999999):
            self.commit('items', valid, status=400)
        self.users['admin'].role = 'member'
        self.users['admin'].save()
        self.commit('items', valid, status=403)

    def test_project_template_lists_types_beside_name(self):
        response = self.clients['manager'].get('/api/business/projects/import-template/', {'file_format': 'xlsx'})
        book = load_workbook(io.BytesIO(response.content))
        sheet = book['数据']
        self.assertEqual([cell.value for cell in sheet[1][:3]], ['项目名称', '项目类型', '客户编码'])
        dropdown = next(rule for rule in sheet.data_validations.dataValidation if 'B2' in rule)
        self.assertEqual(dropdown.formula1.strip('"').split(','), list(Project.Type.labels))
        self.assertIn('条件必填', sheet['C1'].comment.text)
        self.assertIn('销售项目', sheet['C1'].comment.text)
        book.close()

    def test_project_type_import_and_old_template(self):
        for columns, code in [
            (transfers.SCHEMAS['projects'][1], 'INTERNAL-1'),
            (transfers.PREVIOUS_PROJECT_COLUMNS, 'OLD-1'),
        ]:
            data = {
                'name': '样机' + code,
                'manager': 'manager',
                'code': code,
                'project_type': '内部研发',
                'customer': 'C1' if code == 'OLD-1' else '',
            }
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow([label for label, _ in columns])
            writer.writerow([data.get(key, '') for _, key in columns])
            preview = self.clients['manager'].post(
                '/api/business/projects/import-file/',
                {'file': SimpleUploadedFile('rows.csv', output.getvalue().encode())},
                format='multipart',
            )
            self.assertEqual(preview.status_code, 200, preview.data)
            self.commit('projects', preview, role='manager')
        internal = Project.objects.get(code='INTERNAL-1')
        self.assertEqual((internal.customer_id, internal.project_type), (None, 'research'))
        self.assertEqual(Project.objects.get(code='OLD-1').project_type, 'sales')
        export = self.clients['manager'].get('/api/business/projects/export/', {'project_type': 'research'})
        self.assertIn('INTERNAL-1', export.content.decode())
        rows = list(csv.DictReader(io.StringIO(export.content.decode('utf-8-sig'))))
        self.assertEqual([row['项目类型'] for row in rows], ['内部研发'])
        xlsx = self.clients['manager'].get('/api/business/projects/export/', {'file_format': 'xlsx'})
        book = load_workbook(io.BytesIO(xlsx.content))
        header, *values = book.active.values
        self.assertEqual({row[header.index('项目类型')] for row in values}, {'销售项目', '内部研发'})
        book.close()
        self.assertNotIn('OLD-1', export.content.decode())

    def test_masterdata_sales_projects_and_grouped_purchase_import(self):
        self.users['manager'].display_name = '刘经理'
        self.users['manager'].save()
        self.users['member'].display_name = '吴兴广'
        self.users['member'].save()
        partners = self.preview('partners', [['往来', 'customer', '联系人', '001234', '地址']])
        self.commit('partners', partners)
        self.assertEqual(Partner.objects.get(name='往来').phone, '001234')
        detail = ['导入需求', 'C1', '刘经理', '说明', TODAY, '2', '12']
        # 项目经理不能做销售负责人：销售单由总经理负责，项目仍由项目经理负责。
        self.commit('sales', self.preview('sales', [['导入需求', 'C1', 'general_manager', *detail[3:]]]))
        self.assertEqual(SalesOrder.objects.get(name='导入需求').status, 'draft')
        self.commit('projects', self.preview('projects', [detail + ['吴兴广；mechanical_engineer']]))
        project = Project.objects.get(name='导入需求')
        self.assertEqual(project.manager_id, self.users['manager'].pk)
        self.assertEqual(SalesOrder.objects.get(name='导入需求').manager_id, self.users['general_manager'].pk)
        self.assertTrue(project.members.filter(username='member').exists())
        self.assertTrue(project.members.filter(username='mechanical_engineer').exists())
        other = Item.objects.create(code='I2', name='第二物料')
        rows = [
            ['P1', project.code, 'S1', TODAY, '', 'I1', '2', '10'],
            ['P1', project.code, 'S1', TODAY, '', other.code, '3', '20'],
        ]
        preview = self.preview('purchases', rows, role='purchaser')
        self.assertTrue(preview.data['can_import'], preview.data)
        self.commit('purchases', preview, role='purchaser')
        purchase = PurchaseOrder.objects.get()
        self.assertEqual(purchase.status, 'draft')
        self.assertEqual(purchase.lines.count(), 2)
        self.assertFalse(project.entries.exists())
        exported = self.clients['purchaser'].get('/api/business/purchases/export/')
        exported_rows = list(csv.reader(io.StringIO(exported.content.decode('utf-8-sig'))))
        self.assertEqual(len(exported_rows), 3)
        self.assertIn('物料编码', exported_rows[0])
        # 上限按展开后的明细行计，序列化前就拒绝：1 张采购单 2 行明细超过 1 行上限。
        with (
            patch('apps.business.services.tabular.MAX_EXPORT', 1),
            patch('apps.business.services.tabular.export_rows') as export,
        ):
            denied = self.clients['purchaser'].get('/api/business/purchases/export/')
        self.assertEqual(denied.status_code, 400)
        self.assertIn('一次最多导出 1 行', str(denied.data))
        export.assert_not_called()

    def test_operational_imports_reuse_finance_inventory_and_execution(self):
        self.users['member'].display_name = '吴兴广'
        self.users['member'].save()
        self.users['manager'].display_name = '刘经理'
        self.users['manager'].save()
        project = self.active_project()
        self.commit('tasks', self.preview('tasks', [[project.code, 'design', '设计任务', '', '吴兴广', TODAY]]))
        task = Task.objects.get(title='设计任务')
        self.assertEqual(task.assignee_id, self.users['member'].pk)
        timed = self.preview('time', [[str(task.pk), '吴兴广', TODAY, '2', '设计']], role='manager')
        self.assertTrue(timed.data['can_import'], timed.data)
        self.commit('time', timed, role='manager')
        self.assertEqual(TimeEntry.objects.get(task=task).user_id, self.users['member'].pk)
        bad = self.preview('time', [[str(task.pk), '刘经理', TODAY, '2', '越权']], role='member')
        self.assertFalse(bad.data['can_import'])
        self.commit(
            'entries', self.preview('entries', [[project.code, '差旅', '100', TODAY]], role='finance'), role='finance'
        )
        entry = project.entries.get(kind='expense')
        payment = self.preview('payments', [[str(entry.pk), '30', TODAY, '支付', '', 'A', 'R1']], role='finance')
        # 结算方式留空按银行转账，没有账户和流水号就识别不了同一笔，不能导入。
        missing = self.preview('payments', [[str(entry.pk), '30', TODAY, '支付']], role='finance')
        self.assertIn('银行流水号', str(missing.data['errors']))
        self.commit('payments', payment, role='finance')
        self.assertEqual(Payment.objects.get(entry=entry).amount, 30)
        self.assertEqual(Payment.objects.get(entry=entry).method, 'bank')
        excessive = self.preview('payments', [[str(entry.pk), '80', TODAY, '超付', '', 'A', 'R2']], role='finance')
        self.assertFalse(excessive.data['can_import'])
        self.commit('stocks', self.preview('stocks', [['I1', '主仓', '2', '10', '期初']]))
        stock = Stock.objects.get(item=self.item)
        BOMLine.objects.create(project=project, item=self.item, quantity=1)
        self.commit(
            'moves',
            self.preview('moves', [[project.code, str(stock.pk), '', '1', '领料']], role='warehouse'),
            role='warehouse',
        )
        for stage in ['design', 'assembly', 'test']:
            Task.objects.update_or_create(
                project=project,
                kind=stage,
                defaults={'title': stage, 'assignee': self.users['member'], 'status': 'done'},
            )
        delivery = self.preview('deliveries', [[project.code, '1', TODAY, '吴兴广（member）', '刘经理', '发货']])
        self.assertTrue(delivery.data['can_import'], delivery.data)
        self.commit('deliveries', delivery)
        self.assertEqual(project.deliveries.count(), 1)
        self.assertEqual(project.tasks.get(kind='install').assignee_id, self.users['member'].pk)
        self.assertEqual(project.tasks.get(kind='acceptance').assignee_id, self.users['manager'].pk)

    def test_task_import_accepts_name_username_and_explicit_identity(self):
        user = self.users['member']
        user.username = 'wuxingguang'
        user.display_name = '吴兴广'
        user.save()
        project = self.active_project()
        receipts = ActionReceipt.objects.count()
        audits = AuditLog.objects.count()
        rows = [
            [project.code, 'design', '按账号指派', '', user.username, TODAY],
            [project.code, 'design', '按姓名指派', '', '  吴兴广  ', TODAY],
            [project.code, 'design', '明确同名人员', '', '吴兴广（wuxingguang）', TODAY],
            [project.code, 'design', '英文括号', '', '吴兴广(wuxingguang)', TODAY],
            # 列表和导出对重名人员显示“姓名（账号：xxx）”，原样导回必须仍能匹配本人。
            [project.code, 'design', '导出格式', '', '吴兴广（账号：wuxingguang）', TODAY],
        ]
        preview = self.preview('tasks', rows, xlsx=True)
        self.assertTrue(preview.data['can_import'], preview.data)
        self.assertFalse(project.tasks.exists())
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.assertEqual(AuditLog.objects.count(), audits)
        result = self.commit('tasks', preview)
        self.assertEqual(result['count'], 5)
        self.assertEqual(set(project.tasks.values_list('assignee_id', flat=True)), {user.pk})
        self.assertEqual(self.commit('tasks', preview), result)
        self.assertEqual(project.tasks.count(), 5)

    def test_duplicate_names_and_account_name_collisions_require_explicit_identity(self):
        project = self.active_project()
        user = self.users['member']
        user.display_name = '吴兴广'
        user.save()
        other = User.objects.create_user(username='other-wu', display_name=user.display_name, role='member')
        for active in (True, False):
            other.is_active = active
            other.save()
            ambiguous = self.preview('tasks', [[project.code, 'design', '不能猜测', '', '吴兴广', TODAY]])
            self.assertFalse(ambiguous.data['can_import'], ambiguous.data)
            self.assertIsNone(ambiguous.data['token'])
            self.assertIn('对应多名人员', ambiguous.data['errors'][0]['message'])
        # The same string can be one person's account and another person's name.
        other.display_name = user.username
        other.save()
        collision = self.preview('tasks', [[project.code, 'design', '账号姓名冲突', '', user.username, TODAY]])
        self.assertFalse(collision.data['can_import'], collision.data)
        explicit = self.preview('tasks', [[project.code, 'design', '明确本人', '', '吴兴广（member）', TODAY]])
        self.assertTrue(explicit.data['can_import'], explicit.data)
        self.commit('tasks', explicit)
        self.assertEqual(project.tasks.get().assignee_id, user.pk)

    def test_missing_partial_and_mismatched_person_references_are_rejected(self):
        project = self.active_project()
        self.users['member'].display_name = '吴兴广'
        self.users['member'].save()
        receipts = ActionReceipt.objects.count()
        audits = AuditLog.objects.count()
        for value in ('吴兴', '不存在', '错误姓名（member）', '吴兴广（missing）'):
            with self.subTest(value=value):
                preview = self.preview('tasks', [[project.code, 'design', '错误人员', '', value, TODAY]])
                self.assertFalse(preview.data['can_import'], preview.data)
                self.assertIn('未找到人员', preview.data['errors'][0]['message'])
        self.assertFalse(project.tasks.exists())
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.assertEqual(AuditLog.objects.count(), audits)

    def test_confirmation_rejects_identity_reassignment_and_rolls_back_whole_batch(self):
        project = self.active_project()
        user = self.users['member']
        user.display_name = '吴兴广'
        user.save()
        preview = self.preview(
            'tasks',
            [
                [project.code, 'design', '前行也要回滚', '', 'manager', TODAY],
                [project.code, 'design', '不得换人', '', '吴兴广', TODAY],
            ],
        )
        self.assertTrue(preview.data['can_import'], preview.data)
        user.display_name = '更名后的员工'
        user.save()
        other = User.objects.create_user(username='replacement', display_name='吴兴广', role='member')
        project.members.add(other)
        receipts = ActionReceipt.objects.count()
        audits = AuditLog.objects.count()
        rejected = self.commit('tasks', preview, status=400)
        self.assertIn('人员对应关系已变化', str(rejected))
        self.assertFalse(project.tasks.exists())
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.assertEqual(AuditLog.objects.count(), audits)

    def test_names_do_not_bypass_project_manager_role_or_sales_ownership(self):
        user = self.users['member']
        user.display_name = '吴兴广'
        user.save()
        invalid = self.preview('projects', [['无经理权限', 'C1', '吴兴广', '', TODAY, '1', '12', '']])
        self.assertFalse(invalid.data['can_import'], invalid.data)
        salesperson = self.users['sales_manager']
        salesperson.display_name = '销售张经理'
        salesperson.save()
        own = self.preview('sales', [['本人销售', 'C1', '销售张经理', '', TODAY, '1', '12']], role='sales_manager')
        self.assertTrue(own.data['can_import'], own.data)
        self.commit('sales', own, role='sales_manager')
        self.assertEqual(SalesOrder.objects.get(name='本人销售').manager_id, salesperson.pk)
        denied = self.preview('sales', [['他人销售', 'C1', 'manager', '', TODAY, '1', '12']], role='sales_manager')
        self.assertFalse(denied.data['can_import'], denied.data)
        self.assertFalse(SalesOrder.objects.filter(name='他人销售').exists())

    def test_task_import_accepts_exact_chinese_username(self):
        user = self.users['member']
        user.username = '中文登录账号'
        user.display_name = '不同的显示姓名'
        user.save()
        project = self.active_project()
        preview = self.preview('tasks', [[project.code, 'design', '中文账号指派', '', user.username, TODAY]])
        self.assertTrue(preview.data['can_import'], preview.data)
        self.assertFalse(project.tasks.exists())
        self.commit('tasks', preview)
        self.assertEqual(project.tasks.get().assignee_id, user.pk)

    def test_task_import_distinguishes_inactive_and_nonparticipant_accounts(self):
        project = self.active_project()
        user = self.users['member']
        user.display_name = '吴兴广'
        user.save()
        rows = [[project.code, 'design', '指派任务', '', user.display_name, TODAY]]
        receipts = ActionReceipt.objects.count()
        audits = AuditLog.objects.count()
        valid = self.preview('tasks', rows)
        self.assertTrue(valid.data['can_import'], valid.data)
        user.is_active = False
        user.save()
        inactive = self.preview('tasks', rows)
        self.assertFalse(inactive.data['can_import'], inactive.data)
        self.assertIsNone(inactive.data['token'])
        self.assertEqual(inactive.data['errors'][0]['row'], 2)
        self.assertIn('人员“吴兴广（member）”已停用', inactive.data['errors'][0]['message'])
        rejected = self.commit('tasks', valid, status=400)
        self.assertIn('已停用', str(rejected))
        self.assertEqual(str(rejected['rows'][0]['row']), '2')
        user.is_active = True
        user.save()
        project.members.remove(user)
        outside = self.preview('tasks', rows)
        self.assertFalse(outside.data['can_import'], outside.data)
        self.assertIsNone(outside.data['token'])
        self.assertIn('不是该项目的负责人或成员', outside.data['errors'][0]['message'])
        self.assertFalse(project.tasks.exists())
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.assertEqual(AuditLog.objects.count(), audits)

    def test_exports_all_filtered_rows_sensitive_scope_and_formulas(self):
        for index in range(25):
            Item.objects.create(code=f'E{index}', name='=HYPERLINK("bad")')
        response = self.clients['member'].get('/api/business/items/export/', {'search': 'E', 'page_size': 1})
        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 26)
        self.assertTrue(rows[1][2].startswith("'="))
        xlsx = self.clients['admin'].get('/api/business/items/export/', {'file_format': 'xlsx'})
        book = load_workbook(io.BytesIO(xlsx.content))
        self.assertFalse(any(cell.data_type == 'f' for row in book.active for cell in row))
        project = self.active_project()
        project.members.clear()
        response = self.clients['member'].get('/api/business/projects/export/')
        self.assertNotIn(project.code, response.content.decode())
        project.members.add(self.users['member'])
        response = self.clients['member'].get('/api/business/projects/export/')
        self.assertIn(project.code, response.content.decode())
        self.assertNotIn('合同金额', response.content.decode())
        self.assertEqual(self.clients['member'].get('/api/business/payments/export/').status_code, 403)
        self.assertEqual(
            self.clients['manager'].get('/api/business/reports/', {'file_format': 'xlsx'}).status_code, 403
        )
        report = self.clients['admin'].get('/api/business/reports/', {'file_format': 'csv', 'search': project.code})
        self.assertIn(project.code, report.content.decode())
        self.assertIn('当前筛选全部项目', report.content.decode())
        with patch('apps.business.services.tabular.MAX_EXPORT', 1):
            self.assertEqual(self.clients['admin'].get('/api/business/items/export/').status_code, 400)
        # 导出排除仅用于前端按钮显隐和原始 JSON 快照的列，且不裸露未翻译的英文字段名。
        for path, forbidden in (
            ('/api/business/projects/export/', ('can_manage', 'can_edit_bom', 'has_sale', 'kickoff_date')),
            ('/api/business/purchases/export/', ('can_approve', 'change_request', 'revision_role', 'revision_pending')),
            ('/api/business/reconciliations/export/', ('snapshot', 'valid')),
            ('/api/business/documents/export/', ('download_url', 'original_name')),
        ):
            header = self.clients['admin'].get(path).content.decode('utf-8-sig').splitlines()[0]
            if path == '/api/business/projects/export/':
                self.assertIn('项目启动日期', header)
            for name in forbidden:
                self.assertNotIn(name, header, (path, header))

    def test_templates_and_malformed_files(self):
        for resource in transfers.SCHEMAS:
            for fmt in ['csv', 'xlsx']:
                response = self.clients['admin'].get(f'/api/business/{resource}/import-template/', {'file_format': fmt})
                self.assertEqual(response.status_code, 200, resource)
        formula = self.preview('items', [['X', '=1+1', '', '件']], xlsx=True)
        self.assertEqual(formula.status_code, 400)
        missing = self.preview('payments', [['999999', '1', TODAY, '不存在']])
        self.assertEqual(missing.status_code, 200)
        self.assertFalse(missing.data['can_import'])

    def test_model_validation_errors_keep_file_rows_and_roll_back_preview(self):
        counter = CodeRule.objects.get(key='partner').counter
        receipts = ActionReceipt.objects.count()
        audits = AuditLog.objects.count()
        template = self.clients['admin'].get('/api/business/partners/import-template/')
        headers = next(csv.reader(io.StringIO(template.content.decode('utf-8-sig'))))
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=headers)
        writer.writeheader()
        writer.writerows(
            [
                {'往来单位': '错误类型一', '类型': 'unknown'},
                {'往来单位': '有效但只预览', '类型': '客户'},
                {'往来单位': '错误类型二', '类型': 'client'},
            ]
        )
        preview = self.clients['admin'].post(
            '/api/business/partners/import-file/',
            {'file': SimpleUploadedFile('partners.csv', stream.getvalue().encode())},
            format='multipart',
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertFalse(preview.data['can_import'])
        self.assertIsNone(preview.data['token'])
        self.assertEqual([error['row'] for error in preview.data['errors']], [2, 4])
        self.assertTrue(all('类型' in error['message'] for error in preview.data['errors']))
        self.assertTrue(all('kind' not in error['message'] for error in preview.data['errors']))
        self.assertFalse(Partner.objects.filter(name__in=['错误类型一', '有效但只预览', '错误类型二']).exists())
        self.assertEqual(CodeRule.objects.get(key='partner').counter, counter)
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        self.assertEqual(AuditLog.objects.count(), audits)

    def test_import_reference_and_field_errors_use_chinese_names(self):
        project = self.active_project()
        cases = [
            ('stocks', [['MISSING', '主仓', '1', '1', '']], '物料'),
            ('projects', [['项目', 'MISSING', 'manager', '', TODAY, '1', '12', '']], '往来单位'),
            ('tasks', [['MISSING', 'design', '设计', '', 'member', TODAY]], '项目'),
            ('tasks', [[project.code, 'design', '设计', '', 'member', '20']], '期限'),
            ('stocks', [['I1', '主仓', 'bad', '1', '']], '数量'),
        ]
        for resource, rows, label in cases:
            with self.subTest(resource=resource, label=label):
                preview = self.preview(resource, rows)
                self.assertFalse(preview.data['can_import'], preview.data)
                error = preview.data['errors'][0]
                self.assertEqual(error['row'], 2)
                self.assertIn(label, error['message'])
                for internal in ['item：', 'partner：', 'project：', 'due_date：', 'quantity：']:
                    self.assertNotIn(internal, error['message'])
        self.assertFalse(project.tasks.exists())
        self.assertFalse(Stock.objects.exists())

    def test_import_does_not_reveal_which_outside_project_codes_exist(self):
        outside = self.active_project()
        stranger = User.objects.create_user(username='manager2', role='manager')
        Project.objects.filter(pk=outside.pk).update(manager=stranger)
        outside.members.clear()
        own = self.active_project()
        cases = [
            ('tasks', lambda code: [code, 'design', '设计', '', 'member', TODAY]),
            ('purchases', lambda code: ['P1', code, 'S1', TODAY, '', 'I1', '2', '10']),
        ]
        for resource, row in cases:
            with self.subTest(resource=resource):
                messages = []
                for code in (outside.code, 'PRJ-MISSING'):
                    preview = self.preview(resource, [row(code)], role='manager')
                    self.assertFalse(preview.data['can_import'], preview.data)
                    messages.append(preview.data['errors'][0]['message'])
                # 越权项目与不存在的编号给同一提示，不能借导入预览试出别的项目编号。
                self.assertEqual(messages[0], messages[1])
                self.assertIn('权限范围', messages[0])
                self.assertTrue(self.preview(resource, [row(own.code)], role='manager').data['can_import'])
        self.assertFalse(outside.tasks.exists())
        self.assertFalse(PurchaseOrder.objects.exists())

    def downloaded_preview(self, resource, rows, fmt='csv', *, previous=False):
        # 旧模板的列序可能与当前不同（项目类型插在项目名称后），按字段键恢复旧版行数据。
        def values(row):
            if previous:
                labels = {key: label for label, key in transfers.SCHEMAS[resource][1]}
                return [row.get(labels[key], '') for _, key in transfers.PREVIOUS_SCHEMAS[resource]]
            return [row.get(label, '') for label in headers]

        response = self.clients['admin'].get(f'/api/business/{resource}/import-template/', {'file_format': fmt})
        self.assertEqual(response.status_code, 200)
        if fmt == 'csv':
            headers = next(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow([label for label, _ in transfers.PREVIOUS_SCHEMAS[resource]] if previous else headers)
            writer.writerows(values(row) for row in rows)
            content = stream.getvalue().encode()
        else:
            book = load_workbook(io.BytesIO(response.content))
            headers = [cell.value for cell in book['数据'][1]]
            for row in rows:
                book['数据'].append(values(row))
            if previous:
                previous_width = len(transfers.PREVIOUS_SCHEMAS[resource])
                if book['数据'].max_column > previous_width:
                    book['数据'].delete_cols(previous_width + 1, book['数据'].max_column - previous_width)
                for column, (label, _) in enumerate(transfers.PREVIOUS_SCHEMAS[resource], 1):
                    book['数据'].cell(1, column).value = label
            stream = io.BytesIO()
            book.save(stream)
            book.close()
            content = stream.getvalue()
        response = self.clients['admin'].post(
            f'/api/business/{resource}/import-file/',
            {'file': SimpleUploadedFile('filled.' + fmt, content)},
            format='multipart',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['can_import'], response.data)
        self.assertEqual([column['label'] for column in response.data['columns']], headers)
        return response

    def test_downloaded_templates_match_schema_and_preview_for_every_resource(self):
        project = self.active_project(equipment=2)
        task = Task.objects.create(project=project, title='模板工时任务', kind='design', assignee=self.users['admin'])
        self.commit('entries', self.preview('entries', [[project.code, '待付费用', '100', TODAY]]))
        entry = project.entries.get(kind='expense')
        self.commit('stocks', self.preview('stocks', [['I1', '领料仓', '5', '2', '期初']]))
        stock = Stock.objects.get(location='领料仓')
        BOMLine.objects.create(project=project, item=self.item, quantity=2)
        for stage in ['design', 'assembly', 'test']:
            Task.objects.create(project=project, title=stage, kind=stage, assignee=self.users['admin'], status='done')
        task.status = 'done'
        task.save()
        self.commit('moves', self.preview('moves', [[project.code, str(stock.pk), '', '1', '发货准备']]))
        samples = {
            'items': {
                '物料编码': 'NEW-TEMPLATE',
                '物料名称': '模板物料',
                '规格': '规格A',
                '品牌': '品牌B',
                '物料类别': '标准件',
                '单位': '台',
            },
            'partners': {
                '往来单位': '模板供应商',
                '类型': '供应商',
                '采购账期': '月结30天',
                '电话': '00123',
                '邮箱': 'orders@example.com',
                '税号': '001234567890123456',
            },
            'sales': {'销售名称': '模板销售', '客户编码': 'C1', '负责人姓名或账号': 'general_manager', '设备数量': '1'},
            'projects': {'项目名称': '模板项目', '客户编码': 'C1', '负责人姓名或账号': 'manager', '设备数量': '1'},
            'purchases': {
                '分组号': 'G1',
                '项目编号': project.code,
                '供应商编码': 'S1',
                '交期': TODAY,
                '物料编码': 'I1',
                '数量': '1',
                '含税单价': '12.34',
                '采购账期': '现付',
            },
            'tasks': {'任务名称': '新设计', '阶段': '设计', '执行人姓名或账号': 'member', '项目编号': project.code},
            'stocks': {'物料编码': 'I1', '库位': '新期初仓', '库存数量': '2', '单位成本': '3.45', '原因': '期初'},
            'entries': {'项目编号': project.code, '款项': '模板差旅', '原金额': '10.25', '最近待付期限': TODAY},
            'payments': {
                '款项ID': str(entry.pk),
                '金额': '10',
                '日期': TODAY,
                '说明': '实际支付',
                '结算方式': '银行转账',
                '账户标识': 'A',
                '银行流水号': 'R1',
            },
            'time': {'任务ID': str(task.pk), '人员姓名或账号': 'admin', '日期': TODAY, '工时': '1.25', '说明': '设计'},
            'deliveries': {
                '项目编号': project.code,
                '设备数量': '1',
                '发货日': TODAY,
                '安装人姓名或账号': 'member',
                '验收人姓名或账号': 'manager',
            },
            'moves': {'库存ID': str(stock.pk), '数量': '1', '说明': '生产领料', '项目编号': project.code},
        }
        samples['reconciliations'] = {
            '款项ID': str(entry.pk),
            '对方确认余额': '100',
            '核准金额': '100',
            '核对说明': '核对费用',
        }
        samples['invoices'] = {
            '方向': '销项开票',
            '发票类型': '增值税普票',
            '发票号码': '00012345',
            '开票日期': TODAY,
            '含税金额': '100',
            '往来单位编码': 'C1',
        }
        samples['auxiliary-purchases'] = {'购买日期': TODAY, '辅料名称': '尼龙扎带', '含税金额': '80'}
        samples['logistics-expenses'] = {
            '寄件日期': TODAY,
            '费用类型': '快递费',
            '快递/物流公司': '顺丰速运',
            '运单号': 'SF-TPL-001',
            '项目编号': project.code,
            '含税金额': '38.50',
            '事由': '加急件寄送',
        }
        self.assertEqual(set(samples), set(transfers.SCHEMAS))
        for resource, row in samples.items():
            for fmt in ['csv', 'xlsx']:
                with self.subTest(resource=resource, fmt=fmt):
                    layout = self.clients['admin'].get(f'/api/business/{resource}/import-schema/')
                    self.assertEqual(layout.status_code, 200)
                    preview = self.downloaded_preview(resource, [row], fmt)
                    self.assertEqual(preview.data['columns'], layout.data['columns'])
                    self.assertEqual(preview.data['row_count'], 1)
                    self.assertEqual(preview.data['rows'][0]['row'], 2)
                    if any(key in transfers.PERSON_LABELS for _, key in transfers.SCHEMAS[resource][1]):
                        old = self.downloaded_preview(resource, [row], fmt, previous=True)
                        self.assertEqual(old.data['rows'], preview.data['rows'])
        # Confirm the new order does not swap brand/category/unit, including Chinese enums.
        result = self.commit('items', self.downloaded_preview('items', [samples['items']], 'xlsx'))
        item = Item.objects.get(pk=result['results'][0]['id'])
        self.assertEqual((item.brand, item.part_type, item.unit), ('品牌B', 'standard', '台'))
        self.assertEqual(self.clients['member'].get('/api/business/items/import-schema/').status_code, 403)

    def test_every_template_includes_downloadable_field_guidance_without_example_records(self):
        for resource in transfers.SCHEMAS:
            with self.subTest(resource=resource):
                layout = self.clients['admin'].get(f'/api/business/{resource}/import-schema/').data
                html = self.clients['admin'].get(f'/api/business/{resource}/import-template/', {'file_format': 'html'})
                self.assertEqual(html.status_code, 200)
                self.assertContains(html, layout['title'] + '导入模板填写说明')
                self.assertContains(html, '第一次填写，照这三步做')
                has_options = any(column['options'] for column in layout['columns'])
                self.assertContains(html, '表头不显示下拉箭头' if has_options else '本模板没有固定选项')
                for key in ('prepare', 'minimum', 'example'):
                    self.assertTrue(layout['quick_start'][key], resource)
                    self.assertContains(html, layout['quick_start'][key])
                self.assertContains(html, layout['entry'])
                self.assertIn('attachment;', html['Content-Disposition'])
                response = self.clients['admin'].get(
                    f'/api/business/{resource}/import-template/', {'file_format': 'xlsx'}
                )
                with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                    root = ElementTree.fromstring(archive.read('xl/worksheets/sheet1.xml'))
                    stored_validations = root.findall('.//{*}dataValidation')
                with io.BytesIO(response.content) as stream:
                    book = load_workbook(stream)
                    self.assertEqual(book.sheetnames, ['数据', GUIDE_SHEET])
                    self.assertEqual(book['数据'].max_row, 1)
                    self.assertEqual(book[GUIDE_SHEET]['A1'].value, GUIDE_MARKER)
                    self.assertEqual(book.active.title, GUIDE_SHEET)
                    self.assertEqual(book[GUIDE_SHEET]['B6'].hyperlink.location, "'数据'!A2")
                    self.assertEqual(book[GUIDE_SHEET]['B4'].value, layout['quick_start']['prepare'])
                    self.assertEqual(book[GUIDE_SHEET]['B5'].value, layout['quick_start']['minimum'])
                    self.assertIn(
                        '再点右侧▼' if has_options else '本模板没有固定下拉选项', book[GUIDE_SHEET]['B7'].value
                    )
                    validations = list(book['数据'].data_validations.dataValidation)
                    self.assertEqual(len(validations), len(layout['columns']))
                    for index, column in enumerate(layout['columns'], 1):
                        for key in ('required', 'hint', 'example'):
                            if key == 'example' and (resource, column['key']) in {
                                ('partners', 'payment_days'),
                                ('purchases', 'payment_days'),
                                ('purchases', 'payment_due_date'),
                            }:
                                self.assertEqual(column[key], '')
                                self.assertIn('此列留空', column['hint'])
                                continue
                            self.assertTrue(column[key], (resource, column))
                            self.assertIn(column[key], book['数据'].cell(1, index).comment.text)
                        self.assertContains(html, column['label'])
                        if column['key'] in transfers.PERSON_LABELS:
                            self.assertIn('姓名或账号', column['label'])
                            self.assertIn('可填姓名或登录账号', column['hint'])
                            self.assertIn('姓名（用户名）', column['hint'])
                            letter = book['数据'].cell(1, index).column_letter
                            self.assertEqual(book['数据'].column_dimensions[letter].number_format, '@')
                        validation = validations[index - 1]
                        letter = book['数据'].cell(1, index).column_letter
                        self.assertEqual(column['cell'], f'{letter}2')
                        self.assertTrue(column['source'])
                        self.assertEqual(book[GUIDE_SHEET].cell(13 + index, 1).hyperlink.location, f"'数据'!{letter}2")
                        self.assertIn(column['source'], book[GUIDE_SHEET].cell(13 + index, 2).value)
                        if column['key'] in ('code', 'customer', 'supplier', 'item', 'project', 'phone', 'reference'):
                            self.assertEqual(book['数据'].column_dimensions[letter].number_format, '@')
                        self.assertEqual(str(validation.sqref), f'{letter}2:{letter}1001')
                        self.assertTrue(validation.showInputMessage)
                        self.assertIn(column['required'], validation.prompt)
                        self.assertLessEqual(len(validation.prompt), 255)
                        # openpyxl's alias default overwrites allowBlank on reload; verify the native file flag.
                        self.assertEqual(stored_validations[index - 1].get('allowBlank'), '1')
                        if column['options']:
                            self.assertEqual(validation.type, 'list')
                            self.assertFalse(validation.showDropDown)  # False keeps the Excel arrow visible.
                            self.assertEqual(validation.formula1, '"' + ','.join(column['options']) + '"')
                            self.assertLessEqual(len(validation.formula1), 255)
                            self.assertEqual(validation.showErrorMessage, not column['allow_custom'])
                            self.assertEqual(validation.errorStyle, 'stop')
                        else:
                            self.assertEqual(validation.type, 'custom')
                            self.assertFalse(validation.showErrorMessage)
                    self.assertTrue(book['数据'].conditional_formatting)
                    book.close()
        for fmt in ('html', 'xlsx', 'csv'):
            self.assertEqual(
                self.clients['member'].get('/api/business/projects/import-template/', {'file_format': fmt}).status_code,
                403,
            )

    def test_fixed_dropdown_choices_are_importable_and_custom_units_remain_allowed(self):
        expected = {
            ('items', 'product_category'): list(Item.ProductCategory.labels),
            ('items', 'part_type'): ['标准件', '非标件'],
            ('partners', 'kind'): ['客户', '供应商', '客户及供应商'],
            ('partners', 'payment_term'): [
                '指定日期',
                '现付',
                '月结30天',
                '月结60天',
                '月结90天',
                '月结120天',
                '自定义月结',
            ],
            ('purchases', 'payment_term'): [
                '指定日期',
                '现付',
                '月结30天',
                '月结60天',
                '月结90天',
                '月结120天',
                '自定义月结',
            ],
            ('tasks', 'kind'): ['设计阶段', '采购阶段', '装配阶段', '调试阶段', '发货阶段', '客户终验收阶段'],
            ('payments', 'method'): ['银行转账', '银行承兑', '商业承兑', '现金', '其他'],
        }
        for (resource, key), options in expected.items():
            with self.subTest(resource=resource, key=key):
                layout = self.clients['admin'].get(f'/api/business/{resource}/import-schema/').data
                column = next(column for column in layout['columns'] if column['key'] == key)
                self.assertEqual(column['options'], options)
                self.assertFalse(column['allow_custom'])
        samples = [
            {
                '物料名称': f'下拉选项验证{code}',
                '规格': '实际型号规格',
                '产品编码类别': label,
                '图号': f'TEST-{code}' if code.startswith('1') else '',
                '物料类别': '非标件' if code.startswith('1') else '标准件',
                '单位': '托盘',
            }
            for code, label in Item.ProductCategory.choices
        ]
        initial = Item.objects.count()
        preview = self.downloaded_preview('items', samples, 'xlsx')
        self.assertEqual(preview.data['row_count'], 8)
        self.assertEqual(Item.objects.count(), initial)
        result = self.commit('items', preview)
        items = Item.objects.filter(pk__in=[row['id'] for row in result['results']])
        self.assertEqual(set(items.values_list('product_category', flat=True)), set(Item.ProductCategory.values))
        self.assertEqual(set(items.values_list('unit', flat=True)), {'托盘'})

    def test_purchase_preview_retains_file_rows_and_grouped_confirmation(self):
        project = self.active_project()
        row = {
            '分组号': 'GROUP',
            '项目编号': project.code,
            '供应商编码': 'S1',
            '交期': TODAY,
            '物料编码': 'I1',
            '数量': '2',
            '含税单价': '10',
        }
        other = Item.objects.create(code='SECOND', name='第二物料')
        preview = self.downloaded_preview(
            'purchases', [row, {**row, '物料编码': other.code, '数量': '3', '含税单价': '20.123456'}]
        )
        self.assertEqual((preview.data['count'], preview.data['row_count']), (1, 2))
        self.assertEqual([r['row'] for r in preview.data['rows']], [2, 3])
        self.assertNotIn('lines', preview.data['rows'][0]['data'])
        self.assertEqual(preview.data['rows'][1]['data']['item'], 'SECOND')
        self.commit('purchases', preview)
        purchase = PurchaseOrder.objects.get()
        self.assertEqual(purchase.status, 'draft')
        self.assertEqual(
            list(purchase.lines.order_by('id').values_list('quantity', 'unit_price')),
            [(2, 10), (3, Decimal('20.123456'))],
        )

    def test_purchase_import_over_bom_reason_from_any_group_row_and_keeps_previous_template(self):
        project = self.active_project()
        BOMLine.objects.create(project=project, item=self.item, quantity=1, assembly_unit='上料')

        def upload(rows, columns=None):
            columns = columns or transfers.SCHEMAS['purchases'][1]
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow([label for label, _ in columns])
            writer.writerows([[row.get(key, '') for _, key in columns] for row in rows])
            return self.clients['admin'].post(
                '/api/business/purchases/import-file/',
                {'file': SimpleUploadedFile('rows.csv', stream.getvalue().encode())},
                format='multipart',
            )

        row = {
            'group': 'G1',
            'project': project.code,
            'supplier': 'S1',
            'due_date': TODAY,
            'item': 'I1',
            'quantity': '3',
            'unit_price': '10',
        }
        self.assertEqual(transfers.PREVIOUS_OVER_BOM_COLUMNS[-1], ('超 BOM 采购原因', 'over_bom_reason'))
        self.assertEqual(transfers.PREVIOUS_ORDER_DATE_COLUMNS[-1], ('下单日期', 'order_date'))
        self.assertEqual(transfers.PREVIOUS_REMARK_COLUMNS[-1], ('备注', 'remark'))
        self.assertEqual(transfers.SCHEMAS['purchases'][1][-1], ('变更原因', 'cost_reason'))
        # 不填原因：超出缺口的行被拒绝，错误落在原因列并写明超出数量。
        rejected = upload([row])
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.assertFalse(rejected.data['can_import'])
        error = rejected.data['errors'][0]
        self.assertEqual((error['row'], error['fields']), (2, ['over_bom_reason']))
        self.assertIn('超 BOM 采购原因', error['message'])
        self.assertIn('超出 2', error['message'])
        # 上一版模板（没有原因列）仍可识别，超出缺口时同样提示填写原因。
        previous = upload([row], transfers.PREVIOUS_PURCHASE_COLUMNS)
        self.assertEqual(previous.status_code, 200, previous.data)
        self.assertFalse(previous.data['can_import'])
        # 原因只写在超出的那一行：同组其他行留空不算单据信息不一致，整单沿用这条原因。
        other = Item.objects.create(code='SPARE', name='备件')
        third = Item.objects.create(code='SPARE2', name='备件二')
        accepted = upload(
            [
                {**row, 'item': other.code, 'quantity': '1'},
                {**row, 'over_bom_reason': '备件随设备发运'},
            ]
        )
        self.assertTrue(accepted.data['can_import'], accepted.data)
        self.commit('purchases', accepted)
        purchase = PurchaseOrder.objects.get()
        log = AuditLog.objects.get(resource=f'purchaseorder:{purchase.pk}', operation='purchase.create')
        self.assertEqual(log.detail['over_bom_reason'], '备件随设备发运')
        self.assertEqual(log.detail['over_bom'][0]['excess'], '2.000')
        # 同组各行写了不同原因：去重后按顺序合并，整单一起保存。
        merged = upload(
            [
                {**row, 'group': 'G2', 'over_bom_reason': '备件随设备发运'},
                {**row, 'group': 'G2', 'item': other.code, 'quantity': '1', 'over_bom_reason': '损耗补买'},
                {**row, 'group': 'G2', 'item': third.code, 'quantity': '1', 'over_bom_reason': '备件随设备发运'},
            ]
        )
        self.assertTrue(merged.data['can_import'], merged.data)
        self.commit('purchases', merged)
        latest = PurchaseOrder.objects.latest('pk')
        log = AuditLog.objects.get(resource=f'purchaseorder:{latest.pk}', operation='purchase.create')
        self.assertEqual(log.detail['over_bom_reason'], '备件随设备发运；损耗补买')
        # 合并后超过长度上限时错误落在原因列。
        too_long = upload(
            [
                {**row, 'group': 'G3', 'over_bom_reason': '甲' * 300},
                {**row, 'group': 'G3', 'item': other.code, 'quantity': '1', 'over_bom_reason': '乙' * 300},
            ]
        )
        self.assertFalse(too_long.data['can_import'])
        self.assertEqual({error['fields'][0] for error in too_long.data['errors']}, {'over_bom_reason'})
        # 单头其他信息不一致仍整组拒绝，并明确指出行号、首行号与差异内容。
        mismatch = upload([{**row, 'group': 'G4'}, {**row, 'group': 'G4', 'item': other.code, 'note': '另写说明'}])
        self.assertEqual(mismatch.status_code, 400, mismatch.data)
        self.assertIn(
            '第3行分组号G4的单据信息不一致（说明与第2行不同（首行为「空」，本行为「另写说明」））', str(mismatch.data)
        )

    def test_purchase_template_and_export_use_the_four_change_reasons(self):
        labels = ['采购物料', '设计更改', '客户更改', '生产丢失/损坏']
        client = self.clients['purchaser']
        template = client.get('/api/business/purchases/import-template/', {'file_format': 'xlsx'})
        sheet = load_workbook(io.BytesIO(template.content))['数据']
        column = next(cell.column_letter for cell in sheet[1] if cell.value == '变更原因')
        lists = [v.formula1 for v in sheet.data_validations.dataValidation if f'{column}2' in v.sqref]
        self.assertEqual(lists, ['"' + ','.join(labels) + '"'])

        project = self.active_project()
        items = ['I1', *(Item.objects.create(code=f'R{n}', name=f'物料{n}').code for n in range(5))]

        def upload(reasons, columns):
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow([label for label, _ in columns])
            for code, (reason, remark) in zip(items, reasons, strict=False):
                row = {
                    'group': 'G1',
                    'project': project.code,
                    'supplier': 'S1',
                    'due_date': TODAY,
                    'item': code,
                    'quantity': '1',
                    'unit_price': '10',
                    'over_bom_reason': '补买',
                    'remark': remark,
                    'cost_reason': reason,
                }
                writer.writerow([row.get(key, '') for _, key in columns])
            return client.post(
                '/api/business/purchases/import-file/',
                {'file': SimpleUploadedFile('purchases.csv', stream.getvalue().encode())},
                format='multipart',
            )

        current = transfers.SCHEMAS['purchases'][1]
        wrong = upload([('随便填', '')], current)
        self.assertFalse(wrong.data['can_import'])
        self.assertEqual(wrong.data['errors'][0]['fields'], ['cost_reason'])
        done = upload([*((label, '') for label in labels), ('设计变更', ''), ('', '装配时损坏')], current)
        self.assertTrue(done.data['can_import'], done.data)
        self.commit('purchases', done, role='purchaser')
        purchase = PurchaseOrder.objects.get()
        self.assertEqual(
            list(purchase.lines.order_by('id').values_list('cost_reason', flat=True)),
            ['normal', 'design', 'customer', 'loss', 'design', 'loss'],
        )
        exported = client.get('/api/business/purchases/export/').content.decode('utf-8-sig')
        rows = list(csv.DictReader(io.StringIO(exported)))
        self.assertCountEqual([row['变更原因'] for row in rows], [*labels, '设计更改', '生产丢失/损坏'])
        # 上一版 16 列模板没有这一列，照常导入。
        old = upload([('', '设计变更')], transfers.PREVIOUS_REMARK_COLUMNS)
        self.assertTrue(old.data['can_import'], old.data)

    def test_purchase_import_line_remarks_and_accurate_line_errors(self):
        from apps.business.services.bom_import import message as format_message

        # 嵌套明细字典含整数行下标时，格式化错误文案不再触发 TypeError。
        self.assertEqual(
            format_message({'lines': {0: {'unit_price': ['请输入不小于 0 的数字']}}}, {'unit_price': '含税单价'}),
            '含税单价：请输入不小于 0 的数字',
        )

        project = self.active_project()
        other = Item.objects.create(code='I2', name='物料二')
        inactive = Item.objects.create(code='I-OFF', name='停用物料', is_active=False)

        def upload(rows, columns=None):
            columns = columns or transfers.SCHEMAS['purchases'][1]
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow([label for label, _ in columns])
            writer.writerows([[row.get(key, '') for _, key in columns] for row in rows])
            return self.clients['purchaser'].post(
                '/api/business/purchases/import-file/',
                {'file': SimpleUploadedFile('purchases.csv', stream.getvalue().encode())},
                format='multipart',
            )

        base = {
            'group': 'G1',
            'project': project.code,
            'supplier': 'S1',
            'due_date': TODAY,
            'note': '整单说明',
            'item': 'I1',
            'quantity': '2',
            'unit_price': '10',
            'line_due_date': TODAY,
        }

        # 同组不同行可填写各自明细备注，不触发单头不一致；提交后明细、查询、导出与草稿编辑均保留。
        ok = upload(
            [
                {**base, 'remark': '加急件'},
                {**base, 'item': other.code, 'unit_price': '0', 'remark': '供应商赠送，单价按0计'},
            ]
        )
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertTrue(ok.data['can_import'], ok.data)
        self.commit('purchases', ok, role='purchaser')
        purchase = PurchaseOrder.objects.get()
        self.assertEqual(purchase.note, '整单说明')
        self.assertEqual(
            list(purchase.lines.order_by('id').values_list('item__code', 'unit_price', 'remark')),
            [('I1', Decimal('10'), '加急件'), ('I2', Decimal('0'), '供应商赠送，单价按0计')],
        )
        listed = self.clients['purchaser'].get('/api/business/purchases/', {'search': '供应商赠送'})
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([row['id'] for row in listed.data['results']], [purchase.pk])
        exported = self.clients['purchaser'].get('/api/business/purchases/export/').content.decode('utf-8-sig')
        self.assertIn('备注', exported)
        self.assertIn('供应商赠送，单价按0计', exported)

        # 草稿编辑可更新明细备注；未传 remark 的已有明细保留原备注。
        lines = list(purchase.lines.order_by('id'))
        edited = self.clients['purchaser'].post(
            f'/api/business/purchases/{purchase.pk}/edit/',
            {
                'expected_updated_at': purchase.updated_at.isoformat(),
                'due_date': TODAY,
                'note': '整单说明',
                'reason': '调整明细备注',
                'lines': [
                    {'id': lines[0].pk, 'quantity': '2', 'unit_price': '10', 'due_date': TODAY},
                    {'id': lines[1].pk, 'quantity': '2', 'unit_price': '0', 'due_date': TODAY, 'remark': '已确认赠品'},
                ],
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid4()),
        )
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(
            list(purchase.lines.order_by('id').values_list('remark', flat=True)),
            ['加急件', '已确认赠品'],
        )

        # 旧版 15 列模板（含下单日期、不含备注）仍可正常导入，明细备注为空。
        legacy = upload([{**base, 'group': 'G-OLD'}], transfers.PREVIOUS_ORDER_DATE_COLUMNS)
        self.assertEqual(legacy.status_code, 200, legacy.data)
        self.assertTrue(legacy.data['can_import'], legacy.data)

        # 多行分组里单行缺含税单价：返回 200 预览错误而非 500，且只标出错的那一行与单价列。
        blank_price = upload(
            [
                {**base, 'group': 'G-ERR1'},
                {**base, 'group': 'G-ERR1', 'item': other.code, 'unit_price': ''},
            ]
        )
        self.assertEqual(blank_price.status_code, 200, blank_price.data)
        self.assertFalse(blank_price.data['can_import'])
        self.assertEqual(len(blank_price.data['errors']), 1)
        self.assertEqual(
            (blank_price.data['errors'][0]['row'], blank_price.data['errors'][0]['fields']), (3, ['unit_price'])
        )
        self.assertIn('含税单价', blank_price.data['errors'][0]['message'])
        self.assertIn('赠品请填 0', blank_price.data['errors'][0]['message'])
        self.assertIn('error_file', blank_price.data)

        # 单行含税单价非数字（走到 supply.build_purchase 整数键 lines 校验）：同样返回 200 并精确定位到第 3 行。
        bad_price = upload(
            [
                {**base, 'group': 'G-ERR2'},
                {**base, 'group': 'G-ERR2', 'item': other.code, 'unit_price': 'abc'},
            ]
        )
        self.assertEqual(bad_price.status_code, 200, bad_price.data)
        self.assertFalse(bad_price.data['can_import'])
        self.assertEqual([(e['row'], e['fields']) for e in bad_price.data['errors']], [(3, ['unit_price'])])
        self.assertIn('含税单价', bad_price.data['errors'][0]['message'])

        # 单行明细交期非法、停用物料、同单重复物料、备注超长、未知物料、空物料均精确定位到实际行与列。
        cases = [
            (
                {**base, 'group': 'G-DUE', 'item': other.code, 'line_due_date': '2026-02-30'},
                3,
                ['line_due_date'],
                '明细交期',
            ),
            ({**base, 'group': 'G-OFF', 'item': inactive.code}, 3, ['item'], '已停用，不能新建采购'),
            ({**base, 'group': 'G-DUP', 'item': 'I1'}, 3, ['item'], '不能重复添加'),
            ({**base, 'group': 'G-REM', 'item': other.code, 'remark': '备' * 501}, 3, ['remark'], '备注'),
            ({**base, 'group': 'G-MISS', 'item': 'NO-SUCH-ITEM'}, 3, ['item'], '找不到物料：NO-SUCH-ITEM'),
            ({**base, 'group': 'G-BLANK', 'item': ''}, 3, ['item'], '请填写已启用物料的系统编码'),
        ]
        for bad_row, expected_row, expected_fields, expected_text in cases:
            first_row = {**base, 'group': bad_row['group']}
            res = upload([first_row, bad_row])
            self.assertEqual(res.status_code, 200, (bad_row, res.data))
            self.assertFalse(res.data['can_import'])
            self.assertEqual([(e['row'], e['fields']) for e in res.data['errors']], [(expected_row, expected_fields)])
            self.assertIn(expected_text, res.data['errors'][0]['message'])

        # 同文件内不同分组重复使用同一采购单号：区分同项目同供应商、同项目不同供应商、跨项目不同供应商。
        other_supplier = Partner.objects.create(code='S2', name='供应商二', kind=Partner.Kind.SUPPLIER)
        other_project = self.active_project()
        dup_po = upload(
            [
                {**base, 'group': 'G-PO1', 'code': 'PO-DUP-001'},
                {**base, 'group': 'G-PO2', 'item': other.code, 'code': 'PO-DUP-001'},
                {**base, 'group': 'G-PO3', 'code': 'PO-DUP-002'},
                {**base, 'group': 'G-PO4', 'supplier': other_supplier.code, 'item': other.code, 'code': 'PO-DUP-002'},
                {
                    **base,
                    'group': 'G-PO5',
                    'project': other_project.code,
                    'supplier': other_supplier.code,
                    'item': other.code,
                    'code': 'PO-DUP-001',
                },
            ]
        )
        self.assertEqual(dup_po.status_code, 200, dup_po.data)
        self.assertFalse(dup_po.data['can_import'])
        self.assertEqual(
            [(e['row'], e['fields']) for e in dup_po.data['errors']],
            [(3, ['code']), (5, ['code']), (6, ['code'])],
        )
        self.assertIn('本文件第 2 行（分组 G-PO1）', dup_po.data['errors'][0]['message'])
        self.assertIn('统一改为 G-PO1', dup_po.data['errors'][0]['message'])
        self.assertIn('本文件第 4 行（分组 G-PO3，供应商 S1）', dup_po.data['errors'][1]['message'])
        self.assertIn('供应商不一致', dup_po.data['errors'][1]['message'])
        self.assertIn('不同供应商不能共用同一采购单号', dup_po.data['errors'][2]['message'])

        # 供应商停用 / 填成纯客户、项目状态不可采购、单头账期/日期/单号错误均精准指出列与原因。
        inactive_supplier = Partner.objects.create(
            code='S-OFF', name='停用供应商', kind=Partner.Kind.SUPPLIER, is_active=False
        )
        customer_only = Partner.objects.create(code='C-ONLY', name='纯客户', kind=Partner.Kind.CUSTOMER)
        closed_project = self.active_project()
        Project.objects.filter(pk=closed_project.pk).update(status=Project.Status.CLOSED)
        header_cases = [
            ({**base, 'group': 'G-H1', 'supplier': inactive_supplier.code}, ['supplier'], '已停用'),
            ({**base, 'group': 'G-H2', 'supplier': customer_only.code}, ['supplier'], '不能作为采购供应商'),
            (
                {**base, 'group': 'G-H3', 'project': closed_project.code},
                ['project'],
                '仅执行中、交付中或已验收项目允许新建采购',
            ),
            ({**base, 'group': 'G-H4', 'due_date': '', 'line_due_date': ''}, ['due_date'], '请填写采购单交期'),
            ({**base, 'group': 'G-H5', 'payment_term': '月结45天'}, ['payment_term'], '不是有效的采购账期'),
            ({**base, 'group': 'G-H6', 'payment_days': '999'}, ['payment_days'], '0 至 365'),
            (
                {**base, 'group': 'G-H7', 'payment_term': '月结30天', 'payment_due_date': TODAY},
                ['payment_due_date'],
                '请清空付款到期日',
            ),
            ({**base, 'group': 'G-H8', 'order_date': '2099-01-01'}, ['order_date'], '不能晚于今天'),
            ({**base, 'group': 'G-H9', 'code': 'P' * 31}, ['code'], '最多 30 个字符'),
        ]
        for bad_header, expected_fields, expected_text in header_cases:
            res = upload([bad_header])
            self.assertEqual(res.status_code, 200, (bad_header, res.data))
            self.assertFalse(res.data['can_import'])
            self.assertEqual([(e['row'], e['fields']) for e in res.data['errors']], [(2, expected_fields)])
            self.assertIn(expected_text, res.data['errors'][0]['message'])

        # 同一分组内多行同时存在多个错误：一次预览全部返回，按行号与列拆清，不需逐条修完重传。
        multi = upload(
            [
                {**base, 'group': 'G-MULTI'},
                {**base, 'group': 'G-MULTI', 'item': other.code, 'quantity': '0', 'unit_price': ''},
                {
                    **base,
                    'group': 'G-MULTI',
                    'item': 'I1',
                    'line_due_date': '2026-02-30',
                    'remark': '长' * 501,
                },
            ]
        )
        self.assertEqual(multi.status_code, 200, multi.data)
        self.assertFalse(multi.data['can_import'])
        self.assertEqual(
            [(e['row'], e['fields']) for e in multi.data['errors']],
            [
                (3, ['quantity']),
                (3, ['unit_price']),
                (4, ['item']),
                (4, ['line_due_date']),
                (4, ['remark']),
            ],
        )
        self.assertIn('与本组第 2 行重复', multi.data['errors'][2]['message'])
