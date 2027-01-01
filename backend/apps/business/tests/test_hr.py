import io
import tempfile
import uuid
from datetime import date
from decimal import Decimal

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from apps.business.models import Document, Entry, HRRequest
from apps.core.models import AuditLog, CodeRule

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


class HRAdminTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))
        self.tmpdir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=self.tmpdir))
        self.project = self.active_project()

    def test_leave_lifecycle_half_day_overlap_early_return_and_cancel(self):
        # 1) 普通成员新建请假草稿 -> 修改 -> 提交 -> 撤回 -> 再提交
        created = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'leave',
                'leave_type': 'annual',
                'start_date': '2026-07-01',
                'start_half': 'am',
                'end_date': '2026-07-03',
                'end_half': 'pm',
                'reason': '家庭事务休年假',
                'submit': False,
            },
            status=201,
        )
        req_id = created['id']
        req = HRRequest.objects.get(pk=req_id)
        self.assertTrue(req.code.startswith('HR'))
        self.assertEqual(req.status, 'draft')
        self.assertEqual(req.duration_days, Decimal('3.0'))
        self.assertEqual(req.duration_hours, Decimal('24.0'))

        # 请假不能关联执行项目
        self.post(
            'member',
            f'hr-requests/{req_id}/edit/',
            {
                'category': 'leave',
                'leave_type': 'annual',
                'project': self.project.pk,
                'start_date': '2026-07-01',
                'start_half': 'am',
                'end_date': '2026-07-03',
                'end_half': 'pm',
                'reason': '误填项目',
            },
            status=400,
        )

        # 草稿提交必须指定审批人
        self.post('member', f'hr-requests/{req_id}/submit/', {}, status=400)
        self.post('member', f'hr-requests/{req_id}/submit/', {'approver': self.users['manager'].pk})
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')

        # 撤回回草稿，再提交给人事行政
        self.post('member', f'hr-requests/{req_id}/withdraw/', {'reason': '调整休假时段'})
        req.refresh_from_db()
        self.assertEqual(req.status, 'draft')
        self.post(
            'member',
            f'hr-requests/{req_id}/edit/',
            {
                'category': 'leave',
                'leave_type': 'annual',
                'start_date': '2026-07-01',
                'start_half': 'pm',
                'end_date': '2026-07-03',
                'end_half': 'pm',
                'approver': self.users['manager'].pk,
                'reason': '下午开始休年假',
                'submit': True,
            },
        )
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')
        self.assertEqual(req.duration_days, Decimal('2.5'))

        # 重叠时间提交外出被拒绝（409）
        self.post(
            'member',
            'hr-requests/',
            {
                'category': 'outing',
                'start_date': '2026-07-02',
                'start_half': 'am',
                'end_date': '2026-07-02',
                'end_half': 'pm',
                'destination': '客户现场',
                'approver': self.users['manager'].pk,
                'reason': '与请假冲突的外出',
                'submit': True,
            },
            status=409,
        )

        # 指定审批人（项目经理）批准
        self.post('manager', f'hr-requests/{req_id}/approve/', {'reason': '同意休假'})
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertEqual(req.decided_by_id, self.users['manager'].pk)

        # 提前返岗销假：实际只休到 7 月 2 日上午（7/1 pm + 7/2 am = 1.0 天）
        self.post(
            'member',
            f'hr-requests/{req_id}/return-early/',
            {'actual_end_date': '2026-07-02', 'actual_end_half': 'am', 'reason': '工作提前交接完毕返岗'},
        )
        req.refresh_from_db()
        self.assertTrue(req.returned_early)
        self.assertEqual(req.duration_days, Decimal('2.5'))
        self.assertEqual(req.actual_days, Decimal('1.0'))
        self.assertEqual(req.actual_hours, Decimal('8.0'))

        # 销假释放了 7/2 pm ～ 7/3 pm，此时可正常申请 7/3 外出
        outing = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'outing',
                'start_date': '2026-07-03',
                'start_half': 'am',
                'end_date': '2026-07-03',
                'end_half': 'am',
                'destination': '苏州供应商',
                'approver': self.users['hr_admin'].pk,
                'reason': '返岗后公出验货',
                'submit': True,
            },
            status=201,
        )
        self.assertEqual(HRRequest.objects.get(pk=outing['id']).duration_days, Decimal('0.5'))

        # 整单销假取消已批准申请需要必填原因，取消后月度统计清零
        self.post('member', f'hr-requests/{req_id}/cancel/', {}, status=400)
        self.post('member', f'hr-requests/{req_id}/cancel/', {'reason': '行程取消全程正常出勤'})
        req.refresh_from_db()
        self.assertEqual(req.status, 'cancelled')
        summary = self.get('member', 'hr-requests/monthly-summary/?mine=true&month=2026-07')
        self.assertEqual(summary['totals']['leave_days'], '0.0')

    def test_permissions_isolation_and_no_self_approval(self):
        # 人事行政可在基础资料中维护供应商，仍不可读取纯客户、物料及其他业务单据。
        rows = self.get('hr_admin', 'partners/')['results']
        self.assertEqual([row['id'] for row in rows], [self.supplier.pk])
        self.get('hr_admin', f'partners/{self.customer.pk}/', status=404)
        for path in (
            'sales/',
            'projects/',
            'bom/',
            'purchases/',
            'stocks/',
            'entries/',
            'items/',
            'reports/',
        ):
            response = self.clients['hr_admin'].get(f'/api/business/{path}')
            self.assertEqual(response.status_code, 403, f'{path} -> {response.status_code}')

        # 普通成员不能查看他人请假单，也不能审批
        member_req = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'leave',
                'leave_type': 'sick',
                'start_date': '2026-08-05',
                'start_half': 'am',
                'end_date': '2026-08-05',
                'end_half': 'pm',
                'approver': self.users['manager'].pk,
                'reason': '感冒就医',
                'submit': True,
            },
            status=201,
        )['id']
        self.assertEqual(self.clients['warehouse'].get(f'/api/business/hr-requests/{member_req}/').status_code, 404)
        self.assertEqual(self.clients['finance'].get(f'/api/business/hr-requests/{member_req}/').status_code, 404)
        self.post('warehouse', f'hr-requests/{member_req}/approve/', {}, status=403)
        self.post('finance', f'hr-requests/{member_req}/approve/', {}, status=403)
        # 未被指定的其他业务经理（如采购经理）看不到也不得审批指定给项目经理的单据（404 防存在性泄露）
        self.post('purchase_manager', f'hr-requests/{member_req}/approve/', {}, status=404)
        # 人事行政可读并可跨部门代批他人申请
        self.assertEqual(self.clients['hr_admin'].get(f'/api/business/hr-requests/{member_req}/').status_code, 200)
        self.post('hr_admin', f'hr-requests/{member_req}/approve/', {'reason': '人事行政核准'})

        # 人事行政严禁自批本人申请（包括先提交给项目经理后自己去批）
        hr_own = self.post(
            'hr_admin',
            'hr-requests/',
            {
                'category': 'leave',
                'leave_type': 'personal',
                'start_date': '2026-08-10',
                'start_half': 'am',
                'end_date': '2026-08-10',
                'end_half': 'pm',
                'approver': self.users['manager'].pk,
                'reason': '个人事务',
                'submit': True,
            },
            status=201,
        )['id']
        self.post('hr_admin', f'hr-requests/{hr_own}/approve/', {'reason': '尝试自批'}, status=403)
        # 经理也不可将自己设为审批人
        self.post(
            'manager',
            'hr-requests/',
            {
                'category': 'outing',
                'start_date': '2026-08-11',
                'start_half': 'am',
                'end_date': '2026-08-11',
                'end_half': 'pm',
                'destination': '客户工厂',
                'approver': self.users['manager'].pk,
                'reason': '自选审批人测试',
                'submit': True,
            },
            status=400,
        )

        # 管理员不具备审批权限：不能被选为审批人，也不能审批任何申请
        self.post(
            'admin',
            'hr-requests/',
            {
                'category': 'business_trip',
                'start_date': '2026-08-12',
                'start_half': 'am',
                'end_date': '2026-08-13',
                'end_half': 'pm',
                'destination': '深圳客户交流',
                'transport': 'flight',
                'approver': self.users['admin'].pk,
                'reason': '商务洽谈',
                'submit': True,
            },
            status=400,
        )
        admin_own = self.post(
            'admin',
            'hr-requests/',
            {
                'category': 'business_trip',
                'start_date': '2026-08-12',
                'start_half': 'am',
                'end_date': '2026-08-13',
                'end_half': 'pm',
                'destination': '深圳客户交流',
                'transport': 'flight',
                'approver': self.users['general_manager'].pk,
                'reason': '商务洽谈',
                'submit': True,
            },
            status=201,
        )['id']
        self.post('admin', f'hr-requests/{admin_own}/approve/', {'reason': '紧急出差例外自批'}, status=403)
        self.post('general_manager', f'hr-requests/{admin_own}/approve/', {})
        log = AuditLog.objects.filter(operation='hrrequest.approve', resource=f'hrrequest:{admin_own}').latest('id')
        self.assertFalse(log.detail.get('self_approved'))

    def test_business_trip_project_linkage_attachments_expense_and_monthly_proration(self):
        # 1) 跨月出差（7/30 上午 ～ 8/2 下午 = 4.0 天，7 月 2.0 天 + 8 月 2.0 天），关联执行项目
        trip_id = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'business_trip',
                'start_date': '2026-07-30',
                'start_half': 'am',
                'end_date': '2026-08-02',
                'end_half': 'pm',
                'destination': '昆山自动化产线现场',
                'transport': 'train',
                'estimated_cost': '1800.00',
                'project': self.project.pk,
                'approver': self.users['manager'].pk,
                'reason': '现场设备调试交付',
                'submit': True,
            },
            status=201,
        )['id']

        # 上传附件（车票/证明）：本人可传，审批人与人事行政可见，无关同事不可见
        upload = self.clients['member'].post(
            '/api/business/documents/',
            {
                'hr_request': trip_id,
                'category': 'receipt',
                'file': SimpleUploadedFile('ticket.pdf', b'%PDF-1.4\n%ticket\n', content_type='application/pdf'),
            },
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(upload.status_code, 201, upload.data)
        doc_id = upload.data['id']
        download = self.clients['hr_admin'].get(f'/api/business/documents/{doc_id}/download/')
        self.assertEqual(download.status_code, 200)
        self.assertTrue(b''.join(download.streaming_content))
        self.assertEqual(self.clients['warehouse'].get(f'/api/business/documents/{doc_id}/download/').status_code, 404)

        # 工作台：指定审批人（manager）与 hr_admin 均可在 hr_approvals 看到该待审出差单
        self.assertEqual(self.get('manager', 'workbench/')['hr_approvals']['count'], 1)
        self.assertEqual(self.get('hr_admin', 'workbench/')['hr_approvals']['count'], 1)

        # 批准后，财务可按关联项目直接复用 /entries/expense/ 登记差旅费
        self.post('manager', f'hr-requests/{trip_id}/approve/', {'reason': '同意现场出差'})
        detail_fin = self.get('admin', f'hr-requests/{trip_id}/')
        self.assertTrue(detail_fin['can_log_expense'])
        expense = self.post(
            'finance',
            'entries/expense/',
            {
                'project': self.project.pk,
                'title': f'出差费 {detail_fin["code"]}',
                'amount': '1650.00',
                'due_date': TODAY,
            },
            status=201,
        )
        self.assertTrue(Entry.objects.filter(pk=expense['id'], project=self.project, kind='expense').exists())

        # 同时在 8 月加一笔加班（5.0 小时），并核销为 3.5 小时
        ot_id = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'overtime',
                'start_date': '2026-08-08',
                'end_date': '2026-08-08',
                'duration_hours': '5.0',
                'project': self.project.pk,
                'approver': self.users['hr_admin'].pk,
                'reason': '周末赶工联调',
                'submit': True,
            },
            status=201,
        )['id']
        self.post('hr_admin', f'hr-requests/{ot_id}/approve/', {'reason': '同意加班'})
        self.post('member', f'hr-requests/{ot_id}/return-early/', {'actual_hours': '3.5', 'reason': '提前完成联调'})

        # 月度汇总精确分摊：7 月出差 2.0 天，8 月出差 2.0 天 + 加班 3.5 小时
        july = self.get('hr_admin', 'hr-requests/monthly-summary/?month=2026-07')
        august = self.get('finance', 'hr-requests/monthly-summary/?month=2026-08')
        self.assertEqual(july['totals']['business_trip_days'], '2.0')
        self.assertEqual(august['totals']['business_trip_days'], '2.0')
        self.assertEqual(august['totals']['overtime_hours'], '3.5')

        # 普通员工不可查看全公司汇总（403），但可查 mine=true
        self.assertEqual(
            self.clients['member'].get('/api/business/hr-requests/monthly-summary/?month=2026-08').status_code, 403
        )
        self.assertEqual(
            self.get('member', 'hr-requests/monthly-summary/?mine=true&month=2026-08')['totals']['overtime_hours'],
            '3.5',
        )

        # Excel & CSV 导出可用且内容正确
        xlsx_resp = self.clients['hr_admin'].get(
            '/api/business/hr-requests/monthly-summary/?month=2026-08&file_format=xlsx'
        )
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
        rows = list(wb.active.iter_rows(values_only=True))
        self.assertEqual(rows[0][0], '月份')
        self.assertEqual(rows[1][10], '2.0')
        self.assertEqual(rows[1][12], '3.5')

        csv_resp = self.clients['hr_admin'].get('/api/business/hr-requests/?file_format=csv')
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn('昆山自动化产线现场', csv_resp.content.decode('utf-8-sig'))

        # 管理员删除：已批准不可删（409），草稿连同附件可删
        self.post(
            'admin',
            'record-deletions/',
            {'resource': 'hr-requests', 'ids': [trip_id], 'reason': '尝试删已批'},
            status=409,
        )
        draft_id = self.post(
            'member',
            'hr-requests/',
            {
                'category': 'leave',
                'leave_type': 'personal',
                'start_date': '2026-09-01',
                'end_date': '2026-09-01',
                'reason': '误建草稿',
                'submit': False,
            },
            status=201,
        )['id']
        draft_doc = (
            self.clients['member']
            .post(
                '/api/business/documents/',
                {
                    'hr_request': draft_id,
                    'category': 'other',
                    'file': SimpleUploadedFile('note.txt', b'draft note', content_type='text/plain'),
                },
                format='multipart',
                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            )
            .data['id']
        )
        self.post(
            'admin',
            'record-deletions/',
            {'resource': 'hr-requests', 'ids': [draft_id], 'reason': '清理误建草稿'},
        )
        self.assertFalse(HRRequest.objects.filter(pk=draft_id).exists())
        self.assertFalse(Document.objects.filter(pk=draft_doc).exists())
        # 幂等重放验证
        idem = str(uuid.uuid4())
        payload = {
            'category': 'outing',
            'start_date': '2026-09-10',
            'end_date': '2026-09-10',
            'destination': '工业园',
            'reason': '幂等校验',
            'submit': False,
        }
        first = self.post('member', 'hr-requests/', payload, status=201, key=idem)
        replay = self.post('member', 'hr-requests/', payload, status=201, key=idem)
        self.assertEqual(first['id'], replay['id'])
        self.assertGreaterEqual(CodeRule.objects.get(key='hr_request').counter, 1)
        self.assertEqual(date(2026, 9, 10), HRRequest.objects.get(pk=first['id']).start_date)


class SendBackForEditTests(BusinessFixtures, TestCase):
    """已批准的人事申请、已审核的报销填错时退回申请人修改，改完重新提交审批。"""

    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))

    def leave(self):
        payload = {
            'category': 'leave',
            'leave_type': 'annual',
            'start_date': '2026-07-01',
            'start_half': 'am',
            'end_date': '2026-07-02',
            'end_half': 'pm',
            'reason': '休年假',
            'approver': self.users['manager'].pk,
        }
        req = self.post('member', 'hr-requests/', payload, status=201)
        if HRRequest.objects.get(pk=req['id']).status == 'draft':
            self.post('member', f'hr-requests/{req["id"]}/submit/', {'approver': self.users['manager'].pk})
        self.post('manager', f'hr-requests/{req["id"]}/approve/', {})
        return HRRequest.objects.get(pk=req['id']), payload

    def test_hr_admin_sends_back_approved_request_and_applicant_resubmits(self):
        req, payload = self.leave()
        self.assertFalse(self.get('manager', f'hr-requests/{req.pk}/')['can_send_back'])
        self.assertTrue(self.get('hr_admin', f'hr-requests/{req.pk}/')['can_send_back'])
        self.post('member', f'hr-requests/{req.pk}/send-back/', {'reason': '日期填错'}, status=403)
        self.post('manager', f'hr-requests/{req.pk}/send-back/', {'reason': '日期填错'}, status=403)
        self.post('hr_admin', f'hr-requests/{req.pk}/send-back/', {'reason': '日期填错'})
        req.refresh_from_db()
        self.assertEqual((req.status, req.decision_note), ('draft', '退回修改：日期填错'))
        self.assertTrue(AuditLog.objects.filter(operation='hrrequest.send_back').exists())

        edited = {k: v for k, v in payload.items() if k != 'approver'}
        self.post('member', f'hr-requests/{req.pk}/edit/', {**edited, 'end_date': '2026-07-03'})
        self.post('member', f'hr-requests/{req.pk}/submit/', {'approver': self.users['manager'].pk})
        req.refresh_from_db()
        self.assertEqual((req.status, str(req.end_date)), ('pending', '2026-07-03'))

    def test_send_back_blocked_when_attendance_locked(self):
        from apps.business.models import HRAttendancePeriod

        req, _ = self.leave()
        HRAttendancePeriod.objects.create(month='2026-07', status=HRAttendancePeriod.Status.LOCKED)
        response = self.clients['admin'].post(
            f'/api/business/hr-requests/{req.pk}/send-back/',
            {'reason': '日期填错'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('2026-07 考勤已锁定', str(response.data))
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')

    def test_expense_claim_edit_after_finance_sends_back(self):
        claim = self.post(
            'member',
            'expense-claims/',
            {'category': 'office', 'expense_date': TODAY, 'amount': '150.00', 'title': '打印纸', 'submit': True},
            status=201,
        )
        cid = claim['id']
        edit = {'category': 'office', 'expense_date': TODAY, 'amount': '105.00', 'title': '打印纸'}
        # 待审核时不能直接修改。
        self.post('member', f'expense-claims/{cid}/edit/', edit, status=409)
        self.post('admin', f'expense-claims/{cid}/approve/', {}, status=403)
        self.post('hr_admin', f'expense-claims/{cid}/approve/', {})
        listed = self.get('finance', 'expense-claims/')['results']
        self.assertTrue(next(row for row in listed if row['id'] == cid)['can_send_back'])
        self.post('finance', f'expense-claims/{cid}/reject/', {'reason': '金额多填了'})

        mine = next(row for row in self.get('member', 'expense-claims/')['results'] if row['id'] == cid)
        self.assertTrue(mine['can_edit'])
        self.post('manager', f'expense-claims/{cid}/edit/', edit, status=403)
        self.post('member', f'expense-claims/{cid}/edit/', edit)
        log = AuditLog.objects.get(operation='expenseclaim.edit')
        self.assertEqual((log.detail['before']['amount'], log.detail['after']['amount']), ('150.00', '105.00'))
        self.post('member', f'expense-claims/{cid}/submit/', {})
        self.assertEqual(self.get('member', 'expense-claims/')['results'][0]['status'], 'submitted')
