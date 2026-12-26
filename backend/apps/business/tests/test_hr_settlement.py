import io
import uuid
from datetime import date

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    HRAttendancePeriod,
    HRAttendanceRecord,
    HRCompensationProfile,
    HRCompOffAdjustment,
    HRLeaveQuota,
    HRPayrollItem,
    HRPayrollPeriod,
)
from apps.core.models import AuditLog

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


def make_xlsx(rows, filename='wecom.xlsx'):
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile(
        filename,
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


class HRSettlementTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))
        self.gm = User.objects.create_user(
            username='gm_payroll',
            display_name='总经理',
            password='Password123!',
            role='manager',
            management_reports=True,
        )
        self.users['gm_payroll'] = self.gm
        gm_client = APIClient()
        gm_client.force_authenticate(self.gm)
        self.clients['gm_payroll'] = gm_client
        self.dual_hr_fin = User.objects.create_user(
            username='dual_hr_fin',
            display_name='兼岗人事财务',
            password='Password123!',
            role='hr_admin',
            additional_roles=['finance'],
        )
        self.users['dual_hr_fin'] = self.dual_hr_fin
        dual_client = APIClient()
        dual_client.force_authenticate(self.dual_hr_fin)
        self.clients['dual_hr_fin'] = dual_client

    def upload_multipart(self, actor, path, data, status=200):
        client = self.clients[actor]
        resp = client.post(
            f'/api/business/{path}',
            data,
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(resp.status_code, status, resp.content.decode('utf-8', 'ignore'))
        return resp.json() if resp.content else None

    def _seed_locked_month(self, month='2026-08'):
        member = self.users['member']
        # 设置年假与期初调休
        self.post(
            'hr_admin',
            'hr-quotas/annual/',
            {'employee': member.pk, 'year': 2026, 'annual_days': '10.0', 'carryover_days': '2.0', 'note': '年度额度'},
            status=200,
        )
        self.post(
            'hr_admin',
            'hr-quotas/comp-off-adjust/',
            {'employee': member.pk, 'kind': 'opening', 'hours': '16.0', 'reason': '结转去年调休'},
            status=200,
        )
        # 模拟企业微信双行表头原生导出的月度考勤表
        file = make_xlsx(
            [
                ['上下班打卡_月报（2026-08-01~2026-08-31）'],
                [
                    '基本信息',
                    '',
                    '',
                    '出勤统计',
                    '',
                    '',
                    '',
                    '',
                    '',
                    '',
                    '',
                    '假勤统计',
                    '',
                    '',
                    '',
                    '',
                    '',
                    '',
                    '加班情况',
                    '',
                    '',
                    '',
                ],
                [
                    '帐号',
                    '姓名',
                    '部门',
                    '应打卡天数',
                    '正常天数',
                    '迟到次数',
                    '迟到时长(分钟)',
                    '早退次数',
                    '早退时长(分钟)',
                    '缺卡次数',
                    '旷工天数',
                    '年假(天)',
                    '事假(天)',
                    '病假(天)',
                    '调休(天)',
                    '婚假(天)',
                    '出差(天)',
                    '外勤天数',
                    '工作日加班(小时)',
                    '休息日加班(小时)',
                    '节假日加班(小时)',
                    '加班转调休(小时)',
                ],
                [
                    member.username,
                    member.display_name,
                    '自动化研发部',
                    '20',
                    '16.5',
                    '2次',
                    '15分钟',
                    '0',
                    '--',
                    '1次',
                    '0.5天',
                    '2.0',
                    '1.0',
                    '1.0',
                    '0.5',
                    '0',
                    '3.0',
                    '1.0',
                    '4小时',
                    '2小时30分钟',
                    '1.0',
                    '8.0',
                ],
                ['合计', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', ''],
            ],
            filename='企微月报-2026-08.xlsx',
        )
        preview = self.upload_multipart(
            'hr_admin', 'hr-attendance/preview/', {'month': month, 'file': file}, status=200
        )
        self.assertTrue(preview['can_confirm'])
        self.assertEqual(preview['source_format'], 'wecom_monthly')
        self.assertEqual(preview['matched_count'], 1)
        self.assertEqual(preview['pending_review_count'], 1)
        self.assertEqual(preview['rows'][0]['overtime_weekend_hours'], '2.5')
        self.assertFalse(HRAttendancePeriod.objects.filter(month=month).exists())

        confirmed = self.post(
            'hr_admin', 'hr-attendance/confirm/', {'preview_token': preview['preview_token']}, status=200
        )
        self.assertEqual(confirmed['totals']['employee_count'], 1)
        self.assertEqual(confirmed['totals']['pending_review_count'], 1)
        rec_id = confirmed['rows'][0]['id']

        # 存在待核销差异时禁止锁账
        self.post('hr_admin', 'hr-attendance/lock/', {'month': month}, status=409)

        # 人事核销：确认缺卡豁免（0次）、旷工核实保留 0.5 天、迟到保留 1 次
        resolved = self.post(
            'hr_admin',
            f'hr-attendance/{rec_id}/resolve/',
            {
                'effective_absent_days': '0.5',
                'effective_missing_cards': 0,
                'effective_late_count': 1,
                'resolution_note': '缺卡系外勤补卡豁免，一次迟到属实',
            },
            status=200,
        )
        self.assertEqual(resolved['review_status'], 'resolved')
        self.assertEqual(resolved['effective_missing_cards'], 0)
        self.assertEqual(resolved['effective_late_count'], 1)

        # 锁账成功
        locked = self.post('hr_admin', 'hr-attendance/lock/', {'month': month, 'note': '核对完毕锁账'}, status=200)
        self.assertEqual(locked['period']['status'], 'locked')
        return member, rec_id

    def test_wecom_import_errors_template_lock_and_unlock_guards(self):
        # 模板下载（XLSX + CSV）
        xlsx_resp = self.clients['hr_admin'].get('/api/business/hr-attendance/template/?file_format=xlsx')
        self.assertEqual(xlsx_resp.status_code, 200)
        self.assertGreater(len(xlsx_resp.content), 200)
        csv_resp = self.clients['hr_admin'].get('/api/business/hr-attendance/template/?file_format=csv')
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn('系统账号', csv_resp.content.decode('utf-8-sig'))

        # 未匹配账号、重复行、应出勤为 0 均在预览拦截，不落库
        bad_csv = SimpleUploadedFile(
            'bad.csv',
            (
                '系统账号,员工姓名,应出勤天数,实际出勤天数\n'
                'ghost_user,不存在,22,22\n'
                f'{self.users["member"].username},成员,0,0\n'
                f'{self.users["member"].username},成员,22,22\n'
            ).encode('utf-8-sig'),
            content_type='text/csv',
        )
        bad_preview = self.upload_multipart(
            'hr_admin', 'hr-attendance/preview/', {'month': '2026-09', 'file': bad_csv}, status=200
        )
        self.assertFalse(bad_preview['can_confirm'])
        self.assertEqual(bad_preview['error_count'], 3)
        self.assertEqual(bad_preview['preview_token'], '')

        # 锁账后拒绝重新导入或核销；解锁须填原因
        _, rec_id = self._seed_locked_month('2026-08')
        self.post(
            'hr_admin',
            f'hr-attendance/{rec_id}/resolve/',
            {'effective_absent_days': '0.0', 'resolution_note': '锁后尝试修改'},
            status=409,
        )
        self.post('hr_admin', 'hr-attendance/unlock/', {'month': '2026-08', 'reason': ''}, status=400)
        unlocked = self.post(
            'hr_admin', 'hr-attendance/unlock/', {'month': '2026-08', 'reason': '补录员工考勤'}, status=200
        )
        self.assertEqual(unlocked['period']['status'], 'open')
        self.assertTrue(AuditLog.objects.filter(operation='hrattendance.unlock').exists())

    def test_quotas_comp_off_strict_deduction_and_batch_init(self):
        member = self.users['member']
        # 批量初始化年度标准年假
        batch = self.post('hr_admin', 'hr-quotas/batch-init/', {'year': 2026, 'annual_days': '5.0'}, status=200)
        self.assertGreater(batch['created_count'], 0)
        # 重复批量初始化跳过已配置
        batch2 = self.post('hr_admin', 'hr-quotas/batch-init/', {'year': 2026, 'annual_days': '7.0'}, status=200)
        self.assertEqual(batch2['created_count'], 0)

        # 调休扣减不得扣至负数
        self.post(
            'hr_admin',
            'hr-quotas/comp-off-adjust/',
            {'employee': member.pk, 'kind': 'manual_deduct', 'hours': '4.0', 'reason': '测试超扣'},
            status=400,
        )
        # 先导入锁定 2026-08（期初 16h + 企微转调休 8h - 休调休 0.5天=4h -> 可用 20.0h；年假 10+2-2=10.0天）
        self._seed_locked_month('2026-08')
        mine = self.get('member', 'hr/my-overview/?year=2026')
        self.assertEqual(mine['quota']['annual_entitled_days'], '12.0')
        self.assertEqual(mine['quota']['annual_used_days'], '2.0')
        self.assertEqual(mine['quota']['annual_remaining_days'], '10.0')
        self.assertEqual(mine['quota']['comp_adjustment_hours'], '16.0')
        self.assertEqual(mine['quota']['comp_earned_hours'], '8.0')
        self.assertEqual(mine['quota']['comp_used_hours'], '4.0')
        self.assertEqual(mine['quota']['comp_available_hours'], '20.0')
        self.assertEqual(mine['quota']['comp_available_days'], '2.5')

        # 合法扣减 8h 后剩余 12h
        adj = self.post(
            'hr_admin',
            'hr-quotas/comp-off-adjust/',
            {'employee': member.pk, 'kind': 'manual_deduct', 'hours': '8.0', 'reason': '折现核销 1 天'},
            status=200,
        )
        self.assertEqual(adj['available_hours'], '12.0')

    def test_scheduled_days_payroll_calculation_tax_import_sod_and_payslip_visibility(self):
        member, _ = self._seed_locked_month('2026-08')

        # 未配置薪资方案时生成工资表被拦并提示员工姓名
        self.post('hr_admin', 'hr-payroll/generate/', {'month': '2026-08'}, status=400)

        # 配置员工薪资方案：
        # 基本 8000 + 岗位 2000 = 10000；当月应出勤 20 天 -> 日薪 = 10000 / 20 = 500.00
        # 加班基数留空取基本工资 8000 -> 时薪 = 8000 / 20 / 8 = 50.00
        # 固定补贴 500；绩效基数 1000；出差补贴 100/天；病假扣款比例 40%；迟到 50/次
        self.post(
            'hr_admin',
            'hr-compensation/',
            {
                'employee': member.pk,
                'base_salary': '8000.00',
                'position_allowance': '2000.00',
                'fixed_allowance': '500.00',
                'performance_base': '1000.00',
                'travel_allowance_per_day': '100.00',
                'sick_leave_deduction_rate': '40.00',
                'late_deduction_per_time': '50.00',
                'social_security_personal': '800.00',
                'housing_fund_personal': '500.00',
                'other_fixed_deduction': '0.00',
                'effective_date': '2026-08-01',
                'note': '初始定薪',
            },
            status=200,
        )

        # 1) 人事生成 2026-08 工资草稿并核验每一项数学计算：
        # 加班费：50 * (1.5*4 + 2.0*2.5 + 3.0*1.0) = 50 * (6 + 5 + 3) = 700.00
        # 出差补贴：3.0 * 100 = 300.00
        # 事假扣款：1.0 * 500 = 500.00
        # 病假扣款：1.0 * 500 * 40% = 200.00
        # 旷工扣款：0.5 * 500 = 250.00
        # 违纪扣款：迟到 1 次 * 50 = 50.00 -> 考勤总扣款 = 1000.00
        # 税前应发：(8000 + 2000 + 500 + 1000 + 700 + 300) - 1000 = 11500.00
        # 实发（个税暂 0）：11500 - 800 - 500 = 10200.00
        generated = self.post('hr_admin', 'hr-payroll/generate/', {'month': '2026-08'}, status=200)
        self.assertEqual(generated['period']['status'], 'draft')
        item = generated['rows'][0]
        self.assertEqual(item['daily_wage'], '500.00')
        self.assertEqual(item['overtime_hourly_wage'], '50.00')
        self.assertEqual(item['overtime_pay'], '700.00')
        self.assertEqual(item['travel_allowance'], '300.00')
        self.assertEqual(item['personal_leave_deduction'], '500.00')
        self.assertEqual(item['sick_leave_deduction'], '200.00')
        self.assertEqual(item['absent_deduction'], '250.00')
        self.assertEqual(item['violation_deduction'], '50.00')
        self.assertEqual(item['attendance_deduction'], '1000.00')
        self.assertEqual(item['gross_pay'], '11500.00')
        self.assertEqual(item['net_pay'], '10200.00')
        self.assertEqual(item['review_flags'], [])
        # 当月中旬入职：工资表提示人事核对折算，金额不自动改
        member.hire_date = date(2026, 8, 12)
        member.save(update_fields=['hire_date'])
        flags = self.get('hr_admin', 'hr-payroll/', {'month': '2026-08'})['rows'][0]['review_flags']
        self.assertEqual(len(flags), 1)
        self.assertIn('12 日入职', flags[0])
        member.hire_date = None
        member.save(update_fields=['hire_date'])

        # 未发放前员工看不到草稿工资条
        self.assertEqual(self.get('member', 'hr/my-overview/?year=2026')['payslips'], [])

        # 人事调整绩效至 1500（+500） -> 税前 12000.00，实发 10700.00
        edited = self.post(
            'hr_admin',
            f'hr-payroll/items/{item["id"]}/edit/',
            {'performance_pay': '1500.00', 'adjustment_note': '项目提前交付加发绩效'},
            status=200,
        )
        self.assertEqual(edited['gross_pay'], '12000.00')
        self.assertEqual(edited['net_pay'], '10700.00')

        # 人事兼财务提交后不可自审
        self.post('dual_hr_fin', 'hr-payroll/submit/', {'month': '2026-08'}, status=200)
        self.post('dual_hr_fin', 'hr-payroll/finance-confirm/', {'month': '2026-08'}, status=403)

        # 工资进入财务复核后禁止解锁考勤
        self.post('hr_admin', 'hr-attendance/unlock/', {'month': '2026-08', 'reason': '尝试解锁'}, status=409)

        # 工作台为财务展示待处理月度工资表
        fin_wb = self.get('finance', 'workbench/')
        self.assertEqual(fin_wb['hr_payroll_tasks']['count'], 1)
        self.assertEqual(fin_wb['hr_payroll_tasks']['results'][0]['status'], 'finance_review')

        # 2) 财务导出税前申报表并批量导入个税（300.00） -> 实发 10400.00
        pretax_resp = self.clients['finance'].get('/api/business/hr-payroll/?month=2026-08&file_format=csv&mode=pretax')
        self.assertEqual(pretax_resp.status_code, 200)
        self.assertIn('12000.00', pretax_resp.content.decode('utf-8-sig'))

        tax_csv = SimpleUploadedFile(
            'tax.csv',
            f'系统账号,员工姓名,当月个税\n{member.username},{member.display_name},300.00\n'.encode('utf-8-sig'),
            content_type='text/csv',
        )
        after_tax = self.upload_multipart(
            'finance', 'hr-payroll/import-tax/', {'month': '2026-08', 'file': tax_csv}, status=200
        )
        self.assertEqual(after_tax['rows'][0]['income_tax'], '300.00')
        self.assertEqual(after_tax['rows'][0]['net_pay'], '10400.00')

        # 财务复核确认 -> 进入待批准发放；普通项目经理无权批准，授权总经理可批准发放
        confirmed = self.post(
            'finance', 'hr-payroll/finance-confirm/', {'month': '2026-08', 'note': '个税核对无误'}, status=200
        )
        self.assertEqual(confirmed['period']['status'], 'pending_approval')
        self.post('manager', 'hr-payroll/approve-pay/', {'month': '2026-08'}, status=403)

        # 先测一次退回草稿再重新提交确认
        rejected = self.post(
            'gm_payroll', 'hr-payroll/reject/', {'month': '2026-08', 'reason': '核对绩效明细'}, status=200
        )
        self.assertEqual(rejected['period']['status'], 'draft')
        self.post('hr_admin', 'hr-payroll/submit/', {'month': '2026-08'}, status=200)
        self.post('finance', 'hr-payroll/finance-confirm/', {'month': '2026-08'}, status=200)

        # 3) 授权总经理批准发放
        paid = self.post(
            'gm_payroll', 'hr-payroll/approve-pay/', {'month': '2026-08', 'pay_date': '2026-09-10'}, status=200
        )
        self.assertEqual(paid['period']['status'], 'paid')
        self.assertEqual(paid['period']['pay_date'], '2026-09-10')

        # 已发放后永久锁定不可修改
        self.post('finance', f'hr-payroll/items/{item["id"]}/edit/', {'income_tax': '0.00'}, status=409)

        # 4) 员工立即在「我的假期与工资条」看到本人已发放工资条
        my_view = self.get('member', 'hr/my-overview/?year=2026')
        self.assertEqual(len(my_view['payslips']), 1)
        self.assertEqual(my_view['payslips'][0]['net_pay'], '10400.00')
        self.assertEqual(my_view['payslips'][0]['pay_date'], '2026-09-10')

        # 导出工资总表 XLSX
        export_resp = self.clients['finance'].get('/api/business/hr-payroll/?month=2026-08&file_format=xlsx')
        self.assertEqual(export_resp.status_code, 200)
        self.assertGreater(len(export_resp.content), 200)

        # 发放后发现算错：总经理撤回更正，工资条先收回，改完重新走复核和批准。
        self.assertTrue(self.get('gm_payroll', 'hr-payroll/?month=2026-08')['permissions']['can_reject'])
        self.post('finance', 'hr-payroll/reject/', {'month': '2026-08', 'reason': '个税错'}, status=403)
        back = self.post('gm_payroll', 'hr-payroll/reject/', {'month': '2026-08', 'reason': '个税错'}, status=200)
        self.assertEqual((back['period']['status'], back['period']['pay_date'] or None), ('draft', None))
        self.assertEqual(self.get('member', 'hr/my-overview/?year=2026')['payslips'], [])
        self.post('hr_admin', 'hr-payroll/submit/', {'month': '2026-08'}, status=200)

    def test_strict_rbac_isolation_across_roles(self):
        self._seed_locked_month('2026-08')
        # 普通非授权角色全部 403 拒绝访问全公司考勤、额度、薪资方案、工资表
        for forbidden_role in (
            'member',
            'sales_manager',
            'purchaser',
            'purchase_manager',
            'warehouse',
            'mechanical_engineer',
            'electrical_engineer',
            'production_manager',
            'manager',
        ):
            for endpoint in (
                'hr-attendance/?month=2026-08',
                'hr-quotas/?year=2026',
                'hr-compensation/',
                'hr-payroll/?month=2026-08',
            ):
                self.get(forbidden_role, endpoint, status=403)
            # 但全员均可查看本人自助接口
            self.get(forbidden_role, 'hr/my-overview/?year=2026', status=200)

        # 财务与授权总经理可读考勤/额度/工资表，但财务不可锁考勤、授权总经理不可改薪资方案
        for endpoint in (
            'hr-attendance/?month=2026-08',
            'hr-quotas/?year=2026',
            'hr-compensation/',
            'hr-payroll/?month=2026-08',
        ):
            self.get('finance', endpoint, status=200)
            self.get('gm_payroll', endpoint, status=200)
        self.post('finance', 'hr-attendance/unlock/', {'month': '2026-08', 'reason': '无权解锁'}, status=403)
        self.post(
            'gm_payroll',
            'hr-compensation/',
            {'employee': self.users['member'].pk, 'base_salary': '9000.00'},
            status=403,
        )

    def test_module_purge_hr_clears_all_attendance_quota_and_payroll_tables(self):
        self.users['admin'].set_password('Password123!')
        self.users['admin'].save(update_fields=['password'])
        member, _ = self._seed_locked_month('2026-08')
        self.post(
            'hr_admin',
            'hr-compensation/',
            {'employee': member.pk, 'base_salary': '8000.00', 'effective_date': '2026-08-01'},
            status=200,
        )
        self.post('hr_admin', 'hr-payroll/generate/', {'month': '2026-08'}, status=200)
        self.assertTrue(HRPayrollItem.objects.exists())
        self.assertTrue(HRAttendanceRecord.objects.exists())
        self.assertTrue(HRLeaveQuota.objects.exists())
        self.assertTrue(HRCompOffAdjustment.objects.exists())
        self.assertTrue(HRCompensationProfile.objects.exists())

        purged = self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['hr'],
                'confirmed_modules': ['hr'],
                'reason': '测试清空全部人力行政考勤与薪资数据',
                'confirm_text': '确认清空',
                'password': 'Password123!',
            },
            status=200,
        )
        self.assertIn('hr', purged['cleared_modules'])
        self.assertFalse(HRPayrollItem.all_objects.exists())
        self.assertFalse(HRPayrollPeriod.all_objects.exists())
        self.assertFalse(HRCompensationProfile.all_objects.exists())
        self.assertFalse(HRAttendanceRecord.all_objects.exists())
        self.assertFalse(HRAttendancePeriod.all_objects.exists())
        self.assertFalse(HRLeaveQuota.all_objects.exists())
        self.assertFalse(HRCompOffAdjustment.all_objects.exists())
        self.assertTrue(User.objects.filter(pk=member.pk).exists())

    def test_workbench_buckets_and_period_lock_cutoff(self):
        from datetime import date

        from apps.core.models import Company

        member = self.users['member']
        # 先导入一份未锁定的 2026-08 考勤，验证工作台 hr_attendance_pending 单桶查询
        xlsx_file = make_xlsx(
            [
                ['系统账号', '员工姓名', '应出勤天数', '实际出勤天数'],
                ['member', member.display_name or 'member', '22', '22'],
            ]
        )
        preview = self.upload_multipart('hr_admin', 'hr-attendance/preview/', {'month': '2026-08', 'file': xlsx_file})
        self.post('hr_admin', 'hr-attendance/confirm/', {'preview_token': preview['preview_token']}, status=200)
        resp_att = self.clients['hr_admin'].get('/api/business/workbench/', {'bucket': 'hr_attendance_pending'})
        self.assertEqual(resp_att.status_code, 200, resp_att.data)
        self.assertEqual(resp_att.data['hr_attendance_pending']['count'], 1)

        self.post('hr_admin', 'hr-attendance/lock/', {'month': '2026-08'}, status=200)
        self.post(
            'hr_admin',
            'hr-compensation/',
            {'employee': member.pk, 'base_salary': '8000.00', 'effective_date': '2026-08-01'},
            status=200,
        )
        self.post('hr_admin', 'hr-payroll/generate/', {'month': '2026-08'}, status=200)
        resp_pay = self.clients['hr_admin'].get('/api/business/workbench/', {'bucket': 'hr_payroll_tasks'})
        self.assertEqual(resp_pay.status_code, 200, resp_pay.data)
        self.assertEqual(resp_pay.data['hr_payroll_tasks']['count'], 1)

        # 公司业务锁账至 2026-08-31 后，2026-08 考勤解锁与工资提交均被 409 拦截，2026-09 不受影响
        company, _ = Company.objects.get_or_create(pk=1)
        company.locked_through = date(2026, 8, 31)
        company.save(update_fields=['locked_through'])

        self.post('hr_admin', 'hr-payroll/submit/', {'month': '2026-08'}, status=409)
        self.post('hr_admin', 'hr-attendance/unlock/', {'month': '2026-08', 'reason': '重算'}, status=409)
        xlsx_sep = make_xlsx(
            [
                ['系统账号', '员工姓名', '应出勤天数', '实际出勤天数'],
                ['member', member.display_name or 'member', '21', '21'],
            ]
        )
        preview_sep = self.upload_multipart(
            'hr_admin', 'hr-attendance/preview/', {'month': '2026-09', 'file': xlsx_sep}
        )
        self.post('hr_admin', 'hr-attendance/confirm/', {'preview_token': preview_sep['preview_token']}, status=200)
        self.post('hr_admin', 'hr-attendance/lock/', {'month': '2026-09'}, status=200)
