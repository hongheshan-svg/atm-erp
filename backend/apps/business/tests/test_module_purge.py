import tempfile
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django.apps import apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business import models
from apps.business.services import module_purge
from apps.core.models import ActionReceipt, AuditLog, CodeRule, Company

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today

ADMIN_PASSWORD = 'Purge-Admin-Password-2026!'


class ModulePurgeTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))
        self.tmpdir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=self.tmpdir))
        self.users['admin'].set_password(ADMIN_PASSWORD)
        self.users['admin'].save(update_fields=['password'])

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def upload_doc(self, role, owner_field, owner_id, category, filename):
        file = SimpleUploadedFile(filename, b'%PDF-1.4\n%test-doc\n', content_type='application/pdf')
        response = self.clients[role].post(
            '/api/business/documents/',
            {owner_field: owner_id, 'category': category, 'file': file},
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 201, response.data)
        return models.Document.objects.get(pk=response.data['id'])

    def seed_full_dataset(self):
        """构造覆盖 business 全部 27 张模型（含软删除、自引用冲销、M2M 与真实上传附件）的关联数据。"""
        extra_user = User.objects.create_user(
            username='purge_eng', password='x', display_name='清空验证工程师', role='mechanical_engineer'
        )
        custom_item = models.Item.objects.create(
            code='IT-CUSTOM-A',
            name='非标安装板',
            part_type='custom',
            specification='AL6061',
            drawing_number='DWG-PURGE-1',
            drawing_revision='A',
            unit='件',
        )
        soft_deleted_item = models.Item.objects.create(
            code='IT-SOFT-DEL',
            name='误建旧物料',
            part_type='custom',
            drawing_number='DWG-SOFT-1',
            drawing_revision='A',
            unit='件',
        )
        soft_deleted_item.soft_delete(self.users['admin'])

        # 销售 + 附件 + 签约 -> 项目 + 应收 + 补充协议
        sale_id = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '全链路清空专机',
                'customer': self.customer.pk,
                'manager': self.users['sales_manager'].pk,
                'equipment_quantity': 2,
                'warranty_months': 12,
                'due_date': TODAY,
            },
            status=201,
        )['id']
        sale_doc = self.upload_doc('sales_manager', 'sale', sale_id, 'contract', 'sale-contract.pdf')
        self.post('sales_manager', f'sales/{sale_id}/quote/', {'amount': '20000', 'reason': '报价'})
        signed = self.post(
            'sales_manager',
            f'sales/{sale_id}/sign/',
            {
                'date': TODAY,
                'manager': self.users['manager'].pk,
                'members': [self.users['member'].pk, extra_user.pk],
                'milestones': [
                    {'title': '预付款', 'amount': '8000', 'due_date': TODAY},
                    {'title': '验收款', 'amount': '12000', 'due_date': TODAY},
                ],
            },
        )
        project = models.Project.objects.get(pk=signed['project'])
        sale_obj = models.SalesOrder.objects.get(pk=sale_id)
        self.post(
            'general_manager',
            f'sales/{sale_id}/amend/',
            {
                'expected_updated_at': sale_obj.updated_at.isoformat(),
                'date': TODAY,
                'amount': '21000',
                'equipment_quantity': 2,
                'warranty_months': 12,
                'document': sale_doc.pk,
                'milestones': [{'title': '增补款', 'amount': '1000', 'due_date': TODAY}],
                'reason': '客户加选工位',
            },
        )
        project_doc = self.upload_doc('finance', 'project', project.pk, 'receipt', 'proj-receipt.pdf')
        project_doc2 = self.upload_doc('finance', 'project', project.pk, 'receipt', 'proj-receipt-2.pdf')

        # 任务（含协办人 + 任务提醒 + 工时 + 冲销工时）
        task_id = self.post(
            'manager',
            'tasks/',
            {
                'project': project.pk,
                'kind': 'design',
                'title': '主框架设计',
                'assignee': self.users['member'].pk,
                'due_date': TODAY,
            },
            status=201,
        )['id']
        models.Task.objects.get(pk=task_id).co_assignees.add(extra_user)
        time_id = self.post(
            'manager',
            f'tasks/{task_id}/time/',
            {'user': self.users['member'].pk, 'hours': '2', 'date': TODAY, 'reason': '出图工时'},
        )['id']
        self.post('manager', f'time/{time_id}/amend/', {'hours': '3', 'date': TODAY, 'reason': '更正工时'})

        # 两种物料归同一类，才在一张采购单里。
        models.Item.objects.filter(pk=self.item.pk).update(part_type='custom')
        # BOM + 换版 + 采购 + 采购合同归档 + 采购收货/退货/领料/领料单 + 换版处置 + 质保（关联维修费用）
        demand = self.clients['manager'].get(f'/api/business/projects/{project.pk}/demand/').data
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {
                'expected_revision': demand['revision'],
                'lines': [
                    {'item': self.item.pk, 'assembly_unit': 'U1', 'quantity': '5'},
                    {'item': custom_item.pk, 'assembly_unit': 'U1', 'quantity': '3'},
                ],
            },
        )
        bom_std = models.BOMLine.objects.get(project=project, item=self.item)
        bom_custom = models.BOMLine.objects.get(project=project, item=custom_item)

        po_id = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [
                    {'item': self.item.pk, 'bom_line': bom_std.pk, 'quantity': '5', 'unit_price': '100'},
                    {'item': custom_item.pk, 'bom_line': bom_custom.pk, 'quantity': '3', 'unit_price': '200'},
                ],
            },
            status=201,
        )['id']
        po_doc = self.upload_doc('purchaser', 'purchase', po_id, 'contract', 'po-signed.pdf')
        company, _ = Company.objects.get_or_create(pk=1)
        company.address, company.phone = '上海市浦东新区', '021-55550000'
        company.save(update_fields=['address', 'phone'])
        self.supplier.address, self.supplier.phone = '苏州市工业园区', '0512-66660000'
        self.supplier.save(update_fields=['address', 'phone'])
        self.post('purchaser', f'purchases/{po_id}/submit/', {})
        self.post('manager', f'purchases/{po_id}/approve/', {'reason': '核准采购'})
        preview_snap = (
            self.clients['purchaser'].get(f'/api/business/purchases/{po_id}/contract-preview/').data['snapshot_hash']
        )
        self.post(
            'purchaser',
            f'purchases/{po_id}/archive-contract/',
            {
                'expected_snapshot': preview_snap,
                'document': po_doc.pk,
                'delivery_address': '上海市浦东新区厂区',
                'confirmed': True,
                'reason': '归档合同',
            },
            status=201,
        )

        po_lines = list(models.PurchaseLine.objects.filter(purchase_id=po_id).order_by('pk'))
        self.post(
            'warehouse',
            f'purchases/{po_id}/receive/',
            {
                'received_date': TODAY,
                'lines': [
                    {'line': po_lines[0].pk, 'quantity': '5'},
                    {'line': po_lines[1].pk, 'quantity': '3'},
                ],
            },
        )
        std_receipt = models.StockMove.objects.get(kind='receipt', purchase_line=po_lines[0])
        self.post(
            'warehouse',
            f'moves/{std_receipt.pk}/return-purchase/',
            {'quantity': '1', 'reason': '外观瑕疵退货'},
        )
        stock_std = models.Stock.objects.get(item=self.item)
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock_std.pk, 'quantity': '2', 'reason': '产线领料'},
        )
        # 换版 + 旧版在库报废处置（关联 StockMove）
        self.post(
            'manager',
            f'bom/{bom_custom.pk}/upgrade/',
            {'drawing_revision': 'B', 'change_note': '孔距优化'},
        )
        rev = models.RevisionChange.objects.get(project=project)
        self.post(
            'warehouse',
            f'revision-changes/{rev.pk}/dispose/',
            {'source': 'stock', 'kind': 'scrap', 'quantity': '1', 'reason': '旧版报废'},
        )
        # 费用 + 采购质保（关联维修费用 Entry）
        expense_id = self.post(
            'finance',
            'entries/expense/',
            {'project': project.pk, 'title': '质保维修费', 'amount': '50', 'due_date': TODAY},
            status=201,
        )['id']
        warranty_case = self.post(
            'purchaser',
            f'purchases/{po_id}/warranty/',
            {'receipt': std_receipt.pk, 'date': TODAY, 'quantity': '1', 'description': '传感器漂移'},
        )
        warranty = models.PurchaseWarranty.objects.get(pk=warranty_case['id'])
        self.post(
            'admin',
            f'purchases/{po_id}/warranty/',
            {
                'case': warranty.pk,
                'expected_updated_at': warranty.updated_at.isoformat().replace('+00:00', 'Z'),
                'status': 'closed',
                'response': '供应商承担外协维修费',
                'expense': expense_id,
            },
        )

        # 补足首台发货所需领料与三阶段任务并完成发货
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock_std.pk, 'quantity': '1', 'reason': '补足标准件领料'},
        )
        self.post(
            'admin',
            'stocks/opening/',
            {
                'item': rev.new_item_id,
                'location': '主仓',
                'quantity': '3',
                'unit_cost': '200',
                'reason': '新版样件期初',
            },
        )
        stock_new = models.Stock.objects.get(item_id=rev.new_item_id)
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock_new.pk, 'quantity': '2', 'reason': '领用新版非标件'},
        )
        self.post('manager', f'tasks/{task_id}/complete/', {'reason': '完成设计'})
        for kind, title in (('assembly', '装配'), ('test', '调试')):
            t_id = self.post(
                'manager',
                'tasks/',
                {
                    'project': project.pk,
                    'kind': kind,
                    'title': title,
                    'assignee': self.users['member'].pk,
                    'due_date': TODAY,
                },
                status=201,
            )['id']
            self.post('manager', f'tasks/{t_id}/complete/', {'reason': '完成'})
        self.post(
            'manager',
            f'projects/{project.pk}/ship/',
            {
                'quantity': 1,
                'date': TODAY,
                'installer': self.users['member'].pk,
                'acceptor': self.users['member'].pk,
                'note': '首批发货',
            },
        )

        # 财务对账（分别关联销售附件与项目附件）+ 收款 + 冲销 + 补录凭证 + 银行流水/匹配/撤销/退回/撤销退回
        receivable = project.entries.filter(kind='receivable').order_by('pk').first()
        rec_sale_doc = self.post(
            'finance',
            'reconciliations/',
            {
                'entry': receivable.pk,
                'kind': 'settlement',
                'counterparty_balance': '8000',
                'approved_amount': '3000',
                'document': sale_doc.pk,
                'reason': '核对销售合同首付款',
            },
            status=201,
        )
        self.post('finance', f'reconciliations/{rec_sale_doc["id"]}/confirm/', {'reason': '确认对账'})
        pay1 = self.post(
            'finance',
            f'entries/{receivable.pk}/pay/',
            {
                'amount': '3000',
                'date': TODAY,
                'method': 'bank',
                'account': '对公基本户',
                'reference': 'BNK-IN-001',
                'reconciliation': rec_sale_doc['id'],
                'document': project_doc.pk,
                'reason': '收到预付款',
            },
        )
        self.post(
            'finance',
            f'payments/{pay1["id"]}/attach-evidence/',
            {'document': project_doc2.pk, 'reason': '补充电子回单'},
        )
        pay2 = self.post(
            'finance',
            f'entries/{receivable.pk}/pay/',
            {'amount': '500', 'date': TODAY, 'method': 'cash', 'reason': '现金误录'},
        )
        self.post('finance', f'payments/{pay2["id"]}/reverse/', {'date': TODAY, 'reason': '冲销现金误录'})

        bank_in = self.post(
            'finance',
            'bank-records/',
            {
                'project': project.pk,
                'amount': '4000',
                'date': TODAY,
                'account': '对公基本户',
                'reference': 'BNK-IN-001',
                'counterparty': self.customer.name,
                'reason': '客户汇入',
            },
            status=201,
        )
        match = self.post(
            'finance',
            f'bank-records/{bank_in["id"]}/match/',
            {'payment': pay1['id'], 'reason': '匹配收款'},
        )
        self.post('finance', f'bank-records/{bank_in["id"]}/unmatch/', {'match': match['id'], 'reason': '测试撤销匹配'})
        self.post('finance', f'bank-records/{bank_in["id"]}/match/', {'payment': pay1['id'], 'reason': '重新匹配'})
        bank_out = self.post(
            'finance',
            'bank-records/',
            {
                'project': project.pk,
                'amount': '-1000',
                'date': TODAY,
                'account': '对公基本户',
                'reference': 'BNK-OUT-001',
                'counterparty': self.customer.name,
                'reason': '退回多汇',
            },
            status=201,
        )
        offset = self.post(
            'finance',
            f'bank-records/{bank_in["id"]}/return-unclaimed/',
            {'returned': bank_out['id'], 'amount': '500', 'reason': '退回未认领'},
        )
        self.post(
            'finance',
            f'bank-records/{bank_in["id"]}/reverse-return/',
            {'offset': offset['id'], 'reason': '测试撤销退回'},
        )

        # 人力行政申请（关联项目）+ 凭据附件
        hr_req_id = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'business_trip',
                'start_date': TODAY,
                'start_half': 'am',
                'end_date': TODAY,
                'end_half': 'pm',
                'destination': '客户现场',
                'transport': 'train',
                'project': project.pk,
                'approver': self.users['manager'].pk,
                'reason': '清空验证出差',
                'submit': True,
            },
            status=201,
        )['id']
        hr_doc = self.upload_doc('member', 'hr_request', hr_req_id, 'other', 'hr-trip.pdf')

        # 保留项：锁账日期
        company, _ = Company.objects.get_or_create(pk=1)
        company.locked_through = date.fromisoformat(TODAY) - timedelta(days=30)
        company.save(update_fields=['locked_through'])
        return {
            'project': project,
            'sale_doc_path': Path(self.tmpdir) / sale_doc.file.name,
            'po_doc_path': Path(self.tmpdir) / po_doc.file.name,
            'proj_doc_path': Path(self.tmpdir) / project_doc.file.name,
            'hr_doc_path': Path(self.tmpdir) / hr_doc.file.name,
        }

    def test_every_business_model_covered_by_module_purge(self):
        registered = {model for module in module_purge.MODULES for _, _, model in module['tables']}
        registered.add(models.Document)
        registered.update(module_purge.DERIVED_MODELS, module_purge.PRESERVED_MODELS)
        actual = {model for model in apps.get_app_config('business').get_models() if not model._meta.auto_created}
        self.assertEqual(registered, actual)

    def test_non_admin_and_invalid_inputs_rejected(self):
        self.seed_full_dataset()
        before_entries = models.Entry.all_objects.count()
        self.assertGreater(before_entries, 0)

        # 所有非管理员角色（含兼岗）读写均返回 403
        for role in ('general_manager', 'manager', 'sales_manager', 'purchaser', 'warehouse', 'finance', 'member'):
            self.assertEqual(self.clients[role].get('/api/business/module-purge/').status_code, 403)
            self.post(
                role,
                'module-purge/',
                {
                    'modules': ['finance'],
                    'confirmed_modules': ['finance'],
                    'reason': '越权尝试',
                    'confirm_text': '确认清空',
                    'password': ADMIN_PASSWORD,
                },
                status=403,
            )
        dual = User.objects.create_user(
            username='dual_nonadmin', password='x', role='manager', additional_roles=['finance', 'purchase_manager']
        )
        self.assertEqual(self.client_for(dual).get('/api/business/module-purge/').status_code, 403)

        # 缺少确认级联下游模块 -> 409 Conflict
        self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['purchases'],
                'confirmed_modules': ['purchases'],
                'reason': '漏确认级联',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
            status=409,
        )
        # 错误口令、空原因、未知模块、未知字段均被拒
        for bad_payload in (
            {
                'modules': [],
                'confirmed_modules': [],
                'reason': '空模块',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
            {
                'modules': ['unknown'],
                'confirmed_modules': ['unknown'],
                'reason': '非法模块',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '口令错误',
                'confirm_text': '清空',
                'password': ADMIN_PASSWORD,
            },
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '多字段',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
                'extra': 1,
            },
        ):
            self.post('admin', 'module-purge/', bad_payload, status=400)

        # 管理员密码错误 -> 400，不消耗 Idempotency-Key，不删除数据
        retry_key = str(uuid.uuid4())
        self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '密码输错重试',
                'confirm_text': '确认清空',
                'password': 'wrong-password',
            },
            key=retry_key,
            status=400,
        )
        self.assertEqual(models.Entry.all_objects.count(), before_entries)
        self.assertFalse(ActionReceipt.objects.filter(key=retry_key).exists())

        # 用同一个 Idempotency-Key 填对密码后可顺利执行，且回执与审计均不含明文密码
        result = self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '密码输错重试',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
            key=retry_key,
            status=200,
        )
        self.assertEqual(models.Entry.all_objects.count(), 0)
        audit_entry = AuditLog.objects.get(pk=result['audit_id'])
        self.assertNotIn(ADMIN_PASSWORD, str(audit_entry.detail))
        receipt = ActionReceipt.objects.get(key=retry_key)
        self.assertNotIn(ADMIN_PASSWORD, str(receipt.result))

    def test_partial_and_full_purges_cascade_cleanly_and_preserve_system_state(self):
        seeded = self.seed_full_dataset()
        receipt = models.StockMove.objects.filter(kind='receipt').first()
        models.StockReversal.objects.create(project=receipt.project, receipt=receipt, mode='red', reason='测试冲回')
        payment = models.Payment.objects.filter(amount__gt=0).first()
        bill = models.AcceptanceBill.objects.create(
            project=receipt.project,
            bill_type='bank_acceptance',
            direction='in',
            bill_no='TEST-01',
            trade_date=TODAY,
            amount=payment.amount,
            counterparty='测试',
        )
        models.BillMatch.objects.create(bill=bill, payment=payment, amount=payment.amount, reason='测试核销')
        self.assertTrue(seeded['sale_doc_path'].exists())
        self.assertTrue(seeded['po_doc_path'].exists())
        self.assertTrue(seeded['proj_doc_path'].exists())

        # 预览接口：查询 purchases 自动展开 inventory + finance，且包含锁账警告
        preview_resp = self.clients['admin'].get('/api/business/module-purge/', {'modules': 'purchases'})
        self.assertEqual(preview_resp.status_code, 200)
        self.assertEqual(preview_resp.data['confirm_phrase'], '确认清空')
        self.assertEqual(preview_resp.data['preview']['expanded'], ['purchases', 'inventory', 'finance'])
        self.assertEqual(preview_resp.data['preview']['cascaded'], ['inventory', 'finance'])
        self.assertTrue(any('已锁账' in w for w in preview_resp.data['preview']['warnings']))

        # 1) 单独清空 sales：解除对账单对销售附件的引用、删除销售与销售附件磁盘文件，保留项目与财务
        sale_preview = self.clients['admin'].get('/api/business/module-purge/', {'modules': 'sales'}).data
        self.assertTrue(any('对账单引用了销售附件' in w for w in sale_preview['preview']['warnings']))
        with self.captureOnCommitCallbacks(execute=True):
            sale_res = self.post(
                'admin',
                'module-purge/',
                {
                    'modules': ['sales'],
                    'confirmed_modules': ['sales'],
                    'reason': '清空测试销售单',
                    'confirm_text': '确认清空',
                    'password': ADMIN_PASSWORD,
                },
            )
        self.assertEqual(sale_res['cleared_modules'], ['sales'])
        self.assertEqual(sale_res['unlinked'].get('reconciliation_documents'), 1)
        self.assertEqual(models.SalesOrder.all_objects.count(), 0)
        self.assertEqual(models.ContractAmendment.all_objects.count(), 0)
        self.assertEqual(models.Document.all_objects.filter(sale_id__isnull=False).count(), 0)
        self.assertFalse(seeded['sale_doc_path'].exists())
        self.assertTrue(seeded['proj_doc_path'].exists())
        self.assertGreater(models.Project.all_objects.count(), 0)
        self.assertGreater(models.Reconciliation.all_objects.count(), 0)

        # 2) 单独清空 finance：解除质保单对维修费用的引用；幂等重放不误删之后新增的款项
        fin_key = str(uuid.uuid4())
        fin_res = self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '清空测试收付款',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
            key=fin_key,
        )
        self.assertEqual(fin_res['unlinked'].get('warranty_expenses'), 1)
        self.assertEqual(models.Entry.all_objects.count(), 0)
        self.assertEqual(models.Payment.all_objects.count(), 0)
        self.assertEqual(models.BankRecord.all_objects.count(), 0)
        self.assertIsNone(models.PurchaseWarranty.objects.get().expense_id)
        # 幂等重放保护：新增一条费用后重放旧 key，新费用保持完好
        new_entry = self.post(
            'finance',
            'entries/expense/',
            {
                'project': seeded['project'].pk,
                'title': '清空后新费用',
                'amount': '88',
                'due_date': TODAY,
            },
            status=201,
        )
        replay = self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '清空测试收付款',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
            key=fin_key,
        )
        self.assertEqual(replay['audit_id'], fin_res['audit_id'])
        self.assertTrue(models.Entry.objects.filter(pk=new_entry['id']).exists())

        # 3) 单独清空 inventory：解除换版处置对库存流水的引用，保留 BOM 与采购
        inv_res = self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['inventory'],
                'confirmed_modules': ['inventory'],
                'reason': '清空测试库存',
                'confirm_text': '确认清空',
                'password': ADMIN_PASSWORD,
            },
        )
        self.assertEqual(inv_res['unlinked'].get('revision_disposition_moves'), 1)
        self.assertEqual(models.Stock.all_objects.count(), 0)
        self.assertFalse(models.StockReversal.all_objects.exists())
        self.assertFalse(models.BillMatch.all_objects.exists())
        self.assertFalse(models.AcceptanceBill.all_objects.exists())
        self.assertEqual(models.StockMove.all_objects.count(), 0)
        self.assertEqual(models.PurchaseWarranty.all_objects.count(), 0)
        self.assertIsNone(models.RevisionDisposition.objects.get().move_id)
        self.assertGreater(models.BOMLine.all_objects.count(), 0)

        # 4) 清空全部主数据 + 人力行政（自动级联全部 9 个业务模块）
        counters_before = dict(CodeRule.objects.values_list('key', 'counter'))
        user_count_before = User.objects.count()
        with self.captureOnCommitCallbacks(execute=True):
            full_res = self.post(
                'admin',
                'module-purge/',
                {
                    'modules': ['hr', 'items', 'partners'],
                    'confirmed_modules': list(module_purge.MODULE_ORDER),
                    'reason': '上线前全部业务数据清零',
                    'confirm_text': '确认清空',
                    'password': ADMIN_PASSWORD,
                },
            )
        self.assertEqual(full_res['cleared_modules'], list(module_purge.MODULE_ORDER))
        self.assertFalse(seeded['po_doc_path'].exists())
        self.assertFalse(seeded['proj_doc_path'].exists())
        self.assertFalse(seeded['hr_doc_path'].exists())

        # 全部 27 张业务模型表 + 2 张 M2M 关联表全部归零
        for model in apps.get_app_config('business').get_models():
            self.assertEqual(model.all_objects.count() if hasattr(model, 'all_objects') else model.objects.count(), 0)
        with connection.cursor() as cursor:
            for join_model in (models.Project.members.through, models.Task.co_assignees.through):
                cursor.execute(f'SELECT COUNT(*) FROM {connection.ops.quote_name(join_model._meta.db_table)}')
                self.assertEqual(cursor.fetchone()[0], 0)

        # 系统保留数据毫发无损
        self.assertEqual(User.objects.count(), user_count_before)
        self.assertEqual(dict(CodeRule.objects.values_list('key', 'counter')), counters_before)
        self.assertTrue(Company.objects.filter(pk=1).exists())
        audit_log = AuditLog.objects.get(pk=full_res['audit_id'])
        self.assertEqual(audit_log.operation, 'module.purge')
        self.assertEqual(audit_log.resource, 'module:all')
        self.assertEqual(audit_log.detail['reason'], '上线前全部业务数据清零')

        # 历史软删除物料已物理清除，原编码和图号可直接重新新建，报表统计全部归零
        recreated = self.post(
            'admin',
            'items/',
            {
                'code': 'IT-SOFT-DEL',
                'name': '正式新建物料',
                'part_type': 'custom',
                'drawing_number': 'DWG-SOFT-1',
                'drawing_revision': 'A',
                'unit': '件',
            },
            status=201,
        )
        self.assertEqual(models.Item.objects.get(pk=recreated['id']).code, 'IT-SOFT-DEL')
        report = self.clients['admin'].get('/api/business/reports/').data
        self.assertEqual(report['count'], 0)
        self.assertEqual(Decimal(report['summary']['contract_amount']), Decimal('0'))
        self.assertEqual(Decimal(report['summary']['actual_cost']), Decimal('0'))
