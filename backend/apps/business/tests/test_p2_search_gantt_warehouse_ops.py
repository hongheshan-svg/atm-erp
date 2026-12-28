"""P2 综合回归测试：全局检索、甘特图与负荷、自助工时草稿与考勤核对、库位调拨与批量盘点、四家新银行流水导入、人事档案/奖金/银行代发、备份状态/清空快照/审计导出与时间线。"""

import io
from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from apps.business.models import (
    BankRecord,
    HRAttendancePeriod,
    HRAttendanceRecord,
    HRPayrollItem,
    HRPayrollPeriod,
    Stock,
    StockMove,
    StocktakeBatch,
    TimeDraft,
    TimeEntry,
)
from apps.business.services import bank_import
from apps.core.models import AuditLog, Company

from .test_commercial_chain import BusinessFixtures


def _xlsx(rows, name='bank.xlsx'):
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    buf = io.BytesIO()
    book.save(buf)
    return SimpleUploadedFile(name, buf.getvalue())


class P2SearchGanttWarehouseOpsTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        Company.objects.get_or_create(pk=1, defaults={'name': '测试自动化设备公司'})

    def _create_approved_po(self, project):
        from apps.business.models import PurchaseOrder

        due = (timezone.localdate() + timedelta(days=10)).isoformat()
        created = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': due,
                'lines': [{'item': self.item.pk, 'quantity': '5', 'unit_price': '100', 'due_date': due}],
            },
            status=201,
        )
        po_id = created['id']
        self.post('purchaser', f'purchases/{po_id}/submit/', {})
        self.post('manager', f'purchases/{po_id}/approve/', {})
        return PurchaseOrder.objects.get(pk=po_id)

    def _create_design_task(self, project, due_date=None):
        from apps.business.models import Task

        res = self.post(
            'manager',
            'tasks/',
            {
                'project': project.pk,
                'title': '非标主机机械设计',
                'kind': 'design',
                'assignee': self.users['member'].pk,
                'due_date': (due_date or timezone.localdate() + timedelta(days=7)).isoformat(),
            },
            status=201,
        )
        return Task.objects.get(pk=res['id'])

    def test_global_search_respects_role_scopes(self):
        project = self.active_project()
        po = self._create_approved_po(project)
        self.item.drawing_number = 'DWG-P2-9001'
        self.item.save(update_fields=['drawing_number'])

        # 管理员搜项目号、采购号、图号都能命中
        res = self.get('admin', 'search/', {'q': project.code})
        keys = {g['key'] for g in res['groups']}
        self.assertIn('projects', keys)

        po_res = self.get('admin', 'search/', {'q': po.code})
        self.assertEqual([g['key'] for g in po_res['groups']], ['purchases'])

        dwg_res = self.get('admin', 'search/', {'q': 'DWG-P2-9001'})
        self.assertEqual([g['key'] for g in dwg_res['groups']], ['items'])

        # 销售经理仅可见客户/自己销售单，不可见项目/采购/物料/供应商
        sales_res = self.get('sales_manager', 'search/', {'q': 'DWG-P2-9001'})
        self.assertEqual(sales_res['groups'], [])
        sup_res = self.get('sales_manager', 'search/', {'q': self.supplier.name})
        self.assertEqual(sup_res['groups'], [])

        # 人事行政可查供应商，不获得客户和业务单据权限。仓管同样不可从全局检索读纯客户。
        for role in ('hr_admin', 'warehouse'):
            groups = self.get(role, 'search/', {'q': self.supplier.name})['groups']
            suppliers = next(group['items'] for group in groups if group['key'] == 'partners')
            self.assertEqual([row['id'] for row in suppliers], [self.supplier.pk])
            groups = self.get(role, 'search/', {'q': self.customer.name})['groups']
            self.assertNotIn('partners', [group['key'] for group in groups])
        hr_res = self.get('hr_admin', 'search/', {'q': project.code})
        self.assertEqual(hr_res['groups'], [])

    def test_project_gantt_and_engineer_workload(self):
        project = self.active_project()
        self._create_design_task(project, due_date=timezone.localdate() - timedelta(days=2))

        kickoff = (project.contract_date - timedelta(days=14)).isoformat()
        self.post('manager', f'projects/{project.pk}/edit/', {'kickoff_date': kickoff, 'reason': '提前启动设计'})
        data = self.get('manager', 'projects/gantt/')
        self.assertTrue(any(p['id'] == project.pk for p in data['projects']))
        proj_row = next(p for p in data['projects'] if p['id'] == project.pk)
        self.assertEqual(proj_row['start'], kickoff)
        self.assertGreaterEqual(proj_row['task_overdue'], 1)
        self.assertTrue(len(proj_row['phases']) >= 1)
        self.assertTrue(any(w['open_tasks'] >= 1 for w in data['workload']))

        # 销售经理与人事无权看项目甘特图
        self.get('sales_manager', 'projects/gantt/', status=403)
        self.get('hr_admin', 'projects/gantt/', status=403)

    def test_time_self_drafts_batch_confirm_reject_and_attendance_compare(self):
        project = self.active_project()
        task = self._create_design_task(project)
        today = project.contract_date - timedelta(days=1)
        self.users['member'].hourly_cost = Decimal('150.00')
        self.users['member'].save(update_fields=['hourly_cost'])

        # 1. 成员自助提交两笔工时草稿（不直接生成 TimeEntry）
        d1 = self.post(
            'member',
            'time/self-drafts/',
            {'task': task.pk, 'date': today.isoformat(), 'hours': '6', 'reason': '绘制非标机构图'},
            status=201,
        )
        d2 = self.post(
            'member',
            'time/self-drafts/',
            {'task': task.pk, 'date': today.isoformat(), 'hours': '2', 'reason': '修改评审意见'},
            status=201,
        )
        self.assertEqual(TimeEntry.objects.filter(user=self.users['member']).count(), 0)

        # 成员不能自审确认
        self.post('member', 'time/confirm-batch/', {'ids': [d1['id']], 'action': 'confirm'}, status=403)

        # 2. 项目经理批量确认，原子入账不可变 TimeEntry
        res = self.post('manager', 'time/confirm-batch/', {'ids': [d1['id'], d2['id']], 'action': 'confirm'})
        self.assertEqual(res['count'], 2)
        self.assertEqual(TimeEntry.objects.filter(user=self.users['member']).count(), 2)
        self.assertEqual(TimeDraft.objects.filter(status='confirmed').count(), 2)
        total_cost = sum(e.cost for e in TimeEntry.objects.filter(user=self.users['member']))
        self.assertEqual(total_cost, Decimal('1200.00'))

        # 3. 超过 24 小时整批拒绝回滚
        d3 = self.post(
            'member',
            'time/self-drafts/',
            {'task': task.pk, 'date': today.isoformat(), 'hours': '20', 'reason': '误填工时'},
            status=201,
        )
        self.post('manager', 'time/confirm-batch/', {'ids': [d3['id']], 'action': 'confirm'}, status=409)
        self.assertEqual(TimeDraft.objects.get(pk=d3['id']).status, 'pending')

        # 4. 主管驳回
        rej = self.post('manager', 'time/confirm-batch/', {'ids': [d3['id']], 'action': 'reject', 'note': '请核实工时'})
        self.assertEqual(rej['count'], 1)
        self.assertEqual(TimeDraft.objects.get(pk=d3['id']).status, 'rejected')

        # 5. 企微考勤工时 vs 项目工时核对视图
        month_str = today.strftime('%Y-%m')
        att_period = HRAttendancePeriod.objects.create(month=month_str, status='locked')
        HRAttendanceRecord.objects.create(
            period=att_period,
            employee=self.users['member'],
            scheduled_days=Decimal('22.0'),
            actual_days=Decimal('20.0'),
            overtime_workday_hours=Decimal('4.0'),
        )
        compare = self.get('hr_admin', 'time/attendance-compare/', {'month': month_str})
        self.assertTrue(compare['attendance_imported'])
        row = next(r for r in compare['results'] if r['employee'] == self.users['member'].pk)
        self.assertEqual(row['attendance_hours'], '164.0')
        self.assertEqual(row['project_hours'], '8.0')
        self.assertEqual(row['unallocated_hours'], '156.0')
        self.get('member', 'time/attendance-compare/', {'month': month_str}, status=403)

    def test_warehouse_bin_transfer_and_batch_stocktake(self):
        # 准备期初库存：A-01 库位 10 件，单位成本 50 元（总值 500 元）
        self.post(
            'admin',
            'stocks/opening/',
            {'item': self.item.pk, 'location': 'A-01', 'quantity': '10', 'unit_cost': '50'},
        )
        src = Stock.objects.get(item=self.item, location='A-01')

        # 1. 库位间调拨：A-01 -> B-02 调出 4 件，成本精确按 200 元转移，全仓总量与总值守恒
        self.post(
            'warehouse',
            'stocks/transfer/',
            {'stock': src.pk, 'quantity': '4', 'target_location': 'B-02', 'new_location': True, 'reason': '理货移库'},
            status=201,
        )
        src.refresh_from_db()
        dst = Stock.objects.get(item=self.item, location='B-02')
        self.assertEqual((src.quantity, src.value), (Decimal('6.000'), Decimal('300.00')))
        self.assertEqual((dst.quantity, dst.value), (Decimal('4.000'), Decimal('200.00')))
        self.assertEqual(StockMove.objects.filter(kind='transfer').count(), 2)

        # 同库位拒绝 & 非仓管拒绝
        self.post(
            'warehouse',
            'stocks/transfer/',
            {'stock': src.pk, 'quantity': '1', 'target_location': 'A-01', 'new_location': False},
            status=400,
        )
        self.post(
            'mechanical_engineer',
            'stocks/transfer/',
            {'stock': src.pk, 'quantity': '1', 'target_location': 'B-02', 'new_location': False},
            status=403,
        )

        # 2. 批量库位盘点单：针对 B-02 生成快照 -> 实盘 5 件（盘盈 1 件）-> 审核过账
        batch = self.post('warehouse', 'stocks/stocktakes/', {'location': 'B-02', 'note': '抽盘 B-02'}, status=201)
        detail = self.get('mechanical_engineer', f'stocks/stocktakes/{batch["id"]}/')
        self.assertEqual(len(detail['lines']), 1)
        line_id = detail['lines'][0]['id']

        self.post(
            'warehouse',
            f'stocks/stocktakes/{batch["id"]}/submit/',
            {'lines': [{'line': line_id, 'counted_quantity': '5', 'note': '实盘多1件'}]},
        )
        approved = self.post('warehouse', f'stocks/stocktakes/{batch["id"]}/approve/', {'reason': '月度盘点过账'})
        self.assertEqual(approved['adjusted'], 1)
        dst.refresh_from_db()
        self.assertEqual((dst.quantity, dst.value), (Decimal('5.000'), Decimal('250.00')))
        self.assertEqual(StocktakeBatch.objects.get(pk=batch['id']).status, 'approved')
        self.assertEqual(StockMove.objects.filter(stock=dst, kind='count').count(), 1)

        # 3. 盘点期间库存若发生变化，审核过账必须 409 拦截并防覆盖
        batch2 = self.post('warehouse', 'stocks/stocktakes/', {'location': 'A-01'}, status=201)
        d2 = self.get('warehouse', f'stocks/stocktakes/{batch2["id"]}/')
        self.post(
            'warehouse',
            f'stocks/stocktakes/{batch2["id"]}/submit/',
            {'lines': [{'line': d2['lines'][0]['id'], 'counted_quantity': '5'}]},
        )
        # 盘点中途发生调拨改变 A-01 库存
        self.post(
            'warehouse',
            'stocks/transfer/',
            {'stock': src.pk, 'quantity': '1', 'target_location': 'B-02', 'new_location': False},
            status=201,
        )
        self.post('warehouse', f'stocks/stocktakes/{batch2["id"]}/approve/', {}, status=409)
        self.post('warehouse', f'stocks/stocktakes/{batch2["id"]}/cancel/', {'reason': '期间库存变动，取消重开'})
        self.assertEqual(StocktakeBatch.objects.get(pk=batch2['id']).status, 'cancelled')

    def test_expanded_bank_imports_cmb_ccb_abc_nbcb(self):
        cases = [
            (
                'CMB',
                [
                    ['招商银行企业网银交易明细'],
                    ['账号：755912345610801', '币种：人民币'],
                    bank_import.CMB,
                    [
                        '2026-03-01',
                        '10:15:00',
                        '',
                        '5000.00',
                        '15000.00',
                        '货款',
                        'CMB20260301001',
                        '深圳客户',
                        '622588001',
                        '设备款',
                    ],
                    ['合计', '', '0.00', '5000.00'],
                ],
                '755912345610801',
                Decimal('5000.00'),
                'CMB20260301001',
            ),
            (
                'CCB',
                [
                    ['中国建设银行对公账户明细'],
                    ['本方账号：', '44201501100052509988'],
                    bank_import.CCB,
                    [
                        '2026/03/02 14:20:05',
                        '1200.50',
                        '',
                        '13799.50',
                        '东莞供应商',
                        '4420999888',
                        '采购货款',
                        'CCB-TX-8899',
                        '备注',
                    ],
                ],
                '44201501100052509988',
                Decimal('-1200.50'),
                'CCB-TX-8899',
            ),
            (
                'ABC',
                [
                    ['中国农业银行明细对账单'],
                    ['账号：41010104001234567'],
                    bank_import.ABC,
                    [
                        '20260303',
                        '093000',
                        '8800.00',
                        '',
                        '22599.50',
                        '苏州客户',
                        '4101999111',
                        'ABC990011',
                        '回款',
                        '项目尾款',
                    ],
                ],
                '41010104001234567',
                Decimal('8800.00'),
                'ABC990011',
            ),
            (
                'NBCB',
                [
                    ['宁波银行网银交易流水'],
                    ['账户：', '71010122000123456', '币种：', '人民币'],
                    bank_import.NBCB,
                    [
                        '2026-03-04 16:45:00',
                        '',
                        '600.00',
                        '21999.50',
                        '顺丰速运',
                        '7101888999',
                        'NB2026030499',
                        '运费',
                        '发货物流',
                    ],
                ],
                '71010122000123456',
                Decimal('-600.00'),
                'NB2026030499',
            ),
        ]
        for bank_code, rows, acct, expected_amt, ref in cases:
            with self.subTest(bank=bank_code):
                upload = _xlsx(rows, name=f'{bank_code}.xlsx')
                prev = self.clients['finance'].post(
                    '/api/business/bank-records/import-file/', {'file': upload}, format='multipart'
                )
                self.assertEqual(prev.status_code, 200, prev.data)
                self.assertTrue(prev.data['can_import'], prev.data['errors'])
                self.assertEqual(prev.data['count'], 1)
                self.assertEqual(prev.data['rows'][0]['source']['bank'], bank_code)
                self.assertEqual(prev.data['rows'][0]['data']['account'], acct)
                res = self.post('finance', 'bank-records/import-confirm/', {'token': prev.data['token']})
                self.assertEqual(res, {'count': 1, 'skipped': 0})
                rec = BankRecord.objects.get(account=acct)
                self.assertEqual(rec.amount, expected_amt)
                self.assertEqual(rec.source['original_reference'], ref)

                # 重复导入自动跳过
                again = self.clients['finance'].post(
                    '/api/business/bank-records/import-file/',
                    {'file': _xlsx(rows, name=f'{bank_code}2.xlsx')},
                    format='multipart',
                )
                self.assertEqual(again.data['rows'][0]['status'], '已导入（跳过）')
                self.assertEqual(
                    self.post('finance', 'bank-records/import-confirm/', {'token': again.data['token']}),
                    {'count': 0, 'skipped': 1},
                )

        # 外币流水拒绝
        usd_rows = [
            ['账号：755912345610801', '币种：美元'],
            bank_import.CMB,
            ['2026-03-01', '10:15:00', '', '100.00', '100.00', '货款', 'CMB-USD-1', '客户', '622588', '货款'],
        ]
        bad = self.clients['finance'].post(
            '/api/business/bank-records/import-file/', {'file': _xlsx(usd_rows, name='usd.xlsx')}, format='multipart'
        )
        self.assertEqual(bad.status_code, 400)

    def test_hr_lifecycle_alerts_bonus_payroll_and_bank_export(self):
        today = timezone.localdate()
        # 1. 维护员工部门、入职、试用期与合同到期日，并验证空串可清空日期
        u = self.users['member']
        patched = self.clients['admin'].patch(
            f'/api/auth/users/{u.pk}/',
            {
                'department': '机械设计部',
                'hire_date': (today - timedelta(days=150)).isoformat(),
                'probation_end_date': (today + timedelta(days=10)).isoformat(),
                'contract_end_date': '',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY='hr-lifecycle-1',
        )
        self.assertEqual(patched.status_code, 200, patched.data)
        self.assertEqual(patched.data['department'], '机械设计部')
        self.assertIsNone(patched.data['contract_end_date'])

        # 工作台 hr_lifecycle 提醒对 HR 可见、对普通成员不可见
        wb_hr = self.get('hr_admin', 'workbench/')
        self.assertIn('hr_lifecycle', wb_hr)
        self.assertTrue(any(r['user'] == u.pk and r['kind'] == 'probation' for r in wb_hr['hr_lifecycle']['results']))
        wb_mem = self.get('member', 'workbench/')
        self.assertNotIn('hr_lifecycle', wb_mem)

        # 2. 独立年终/专项奖金发放批次（不依赖当月考勤锁账，与月度工资并存）
        month_str = '2026-12'
        bonus = self.post(
            'hr_admin', 'hr-payroll/generate/', {'month': month_str, 'run_type': 'bonus', 'note': '年终奖'}
        )
        self.assertEqual(bonus['run_type'], 'bonus')
        self.assertGreaterEqual(len(bonus['rows']), 1)
        target_item = next(r for r in bonus['rows'] if r['employee'] == u.pk)

        # 人事录入奖金，提交 -> 财务填个税并复核 -> 管理员批准发放
        self.post(
            'hr_admin',
            f'hr-payroll/items/{target_item["id"]}/edit/',
            {'performance_pay': '12000.00', 'adjustment_note': '年度优秀奖金'},
        )
        self.post('hr_admin', 'hr-payroll/submit/', {'month': month_str, 'run_type': 'bonus'})
        self.post('finance', f'hr-payroll/items/{target_item["id"]}/edit/', {'income_tax': '360.00'})
        self.post('finance', 'hr-payroll/finance-confirm/', {'month': month_str, 'run_type': 'bonus'})
        self.post(
            'admin',
            'hr-payroll/approve-pay/',
            {'month': month_str, 'run_type': 'bonus', 'pay_date': '2026-12-28'},
            status=403,
        )
        paid = self.post(
            'general_manager',
            'hr-payroll/approve-pay/',
            {'month': month_str, 'run_type': 'bonus', 'pay_date': '2026-12-28'},
        )
        self.assertEqual(paid['period']['status'], 'paid')
        self.assertEqual(HRPayrollItem.objects.get(pk=target_item['id']).net_pay, Decimal('11640.00'))

        # 验证同月月度工资仍是独立批次（未创建），不冲突
        monthly = self.get('hr_admin', 'hr-payroll/', {'month': month_str, 'run_type': 'monthly'})
        self.assertEqual(monthly['period']['status'], 'uncreated')
        self.assertEqual(HRPayrollPeriod.objects.filter(month=month_str).count(), 1)

        # 3. 导出银行代发单 XLSX
        exp = self.clients['finance'].get(
            '/api/business/hr-payroll/',
            {'month': month_str, 'run_type': 'bonus', 'file_format': 'xlsx', 'mode': 'bank'},
        )
        self.assertEqual(exp.status_code, 200)
        wb = load_workbook(io.BytesIO(exp.content))
        sheet = wb.active
        headers = [c.value for c in sheet[1]]
        self.assertEqual(headers[:6], ['发薪月份', '发薪类型', '员工姓名', '系统账号', '部门', '实发金额（元）'])
        vals = [list(r) for r in sheet.iter_rows(min_row=2, values_only=True)]
        self.assertTrue(any(row[3] == u.username and str(row[5]) == '11640.00' for row in vals))

    def test_backup_status_pre_purge_snapshot_audit_code_search_export_and_timeline(self):
        project = self.active_project()
        po = self._create_approved_po(project)

        # 1. 审计日志支持按业务单号（PO 编号）检索 + 导出 CSV/XLSX
        by_code = self.clients['admin'].get('/api/core/audit/', {'search': po.code})
        self.assertEqual(by_code.status_code, 200)
        self.assertGreaterEqual(by_code.data['count'], 1)
        self.assertTrue(any(r['resource'] == f'purchaseorder:{po.pk}' for r in by_code.data['results']))

        csv_exp = self.clients['admin'].get('/api/core/audit/export/', {'search': po.code, 'file_format': 'csv'})
        self.assertEqual(csv_exp.status_code, 200)
        self.assertIn(po.code, csv_exp.content.decode('utf-8'))

        xlsx_exp = self.clients['admin'].get('/api/core/audit/export/', {'search': po.code, 'file_format': 'xlsx'})
        self.assertEqual(xlsx_exp.status_code, 200)
        wb = load_workbook(io.BytesIO(xlsx_exp.content))
        self.assertGreaterEqual(wb.active.max_row, 2)

        # 2. 单据审批与操作时间线：权限隔离 + 敏感金额字段脱敏
        tl_admin = self.clients['admin'].get('/api/core/audit/timeline/', {'resource': f'purchaseorder:{po.pk}'})
        self.assertEqual(tl_admin.status_code, 200)
        self.assertGreaterEqual(tl_admin.data['count'], 1)

        tl_wh = self.clients['warehouse'].get('/api/core/audit/timeline/', {'resource': f'purchaseorder:{po.pk}'})
        self.assertEqual(tl_wh.status_code, 200)
        for row in tl_wh.data['results']:
            for k in row['detail']:
                self.assertFalse(any(w in k.lower() for w in ('amount', 'price', 'cost')))

        # 销售经理无权看采购单时间线
        self.assertEqual(
            self.clients['sales_manager']
            .get('/api/core/audit/timeline/', {'resource': f'purchaseorder:{po.pk}'})
            .status_code,
            403,
        )

        # 3. 备份状态面板权限与清空前自动快照
        self.assertEqual(self.clients['finance'].get('/api/core/backup-status/').status_code, 403)
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(MEDIA_ROOT=tmpdir):
                self.users['admin'].set_password('PurgeTestPass123!')
                self.users['admin'].save(update_fields=['password'])
                # 清空 hr 模块前自动写入 pre-purge JSON 快照
                HRAttendancePeriod.objects.create(month='2026-01')
                from apps.business.services.module_purge import CONFIRM_PHRASE

                purge = self.post(
                    'admin',
                    'module-purge/',
                    {
                        'modules': ['hr'],
                        'confirmed_modules': ['hr'],
                        'password': 'PurgeTestPass123!',
                        'reason': '测试清空前自动快照',
                        'confirm_text': CONFIRM_PHRASE,
                    },
                )
                self.assertTrue(purge.get('snapshot_file', '').startswith('pre-purge-'))
                status = self.clients['admin'].get('/api/core/backup-status/')
                self.assertEqual(status.status_code, 200)
                self.assertGreaterEqual(status.data['file_count'], 1)
                self.assertTrue(any(f['name'] == purge['snapshot_file'] for f in status.data['files']))
                self.assertTrue(AuditLog.objects.filter(operation='module.purge').exists())
