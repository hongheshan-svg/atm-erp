"""人力行政结算与自助 API：个人假期工资条、企微考勤导入核销锁账、年假调休额度、薪资方案与月度算薪。"""

from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import (
    ALL_ROLES,
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    FINANCE,
    HR_ADMINS,
    HR_SUMMARY_READERS,
    MANAGERS,
    PermissionMixin,
)

from ..services import hr_attendance, hr_checkin, hr_payroll, hr_quota
from .common import key

SUMMARY_OR_GM = HR_SUMMARY_READERS | MANAGERS


class HRMyOverviewView(PermissionMixin, APIView):
    read_roles = write_roles = ALL_ROLES

    def get(self, request):
        return Response(hr_payroll.my_overview(request.user, request.query_params))


class HRQuotaView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = HR_ADMINS

    def get(self, request):
        file_format = request.query_params.get('file_format')
        if file_format:
            return hr_quota.export_quotas(request.user, request.query_params, file_format)
        return Response(hr_quota.quota_overview(request.user, request.query_params))


class HRAnnualQuotaUpsertView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_quota.upsert_annual_quota(request.user, key(request), request.data))


class HRAnnualQuotaBatchInitView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_quota.batch_init_annual_quota(request.user, key(request), request.data))


class HRCompOffAdjustView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_quota.adjust_comp_off(request.user, key(request), request.data))


class HRAttendanceView(PermissionMixin, APIView):
    read_roles = SUMMARY_OR_GM
    write_roles = HR_ADMINS

    def get(self, request):
        file_format = request.query_params.get('file_format')
        if file_format:
            return hr_attendance.export_attendance(request.user, request.query_params, file_format)
        return Response(hr_attendance.attendance_report(request.user, request.query_params))


class HRAttendanceTemplateView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def get(self, request):
        file_format = request.query_params.get('file_format', 'xlsx')
        return hr_attendance.download_template(request.user, file_format)


class HRAttendancePreviewView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        return Response(
            hr_attendance.preview_import(
                request.user, request.data.get('month'), request.FILES.get('file'), request.data.get('mapping')
            )
        )


class HRAttendanceFetchView(PermissionMixin, APIView):
    """从企业微信打卡月报取数并预览；确认仍走 confirm。"""

    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_checkin.preview(request.user, request.data.get('month')))


class HRAttendanceConfirmView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_attendance.confirm_import(request.user, key(request), request.data))


class HRAttendanceResolveView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request, record_id):
        return Response(hr_attendance.resolve_record(request.user, key(request), record_id, request.data))


class HRAttendanceLockView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_attendance.lock_period(request.user, key(request), request.data))


class HRAttendanceUnlockView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_attendance.unlock_period(request.user, key(request), request.data))


class HRCompensationView(PermissionMixin, APIView):
    read_roles = SUMMARY_OR_GM
    write_roles = HR_ADMINS | FINANCE

    def get(self, request):
        return Response(hr_payroll.list_profiles(request.user, request.query_params))

    def post(self, request):
        return Response(hr_payroll.upsert_profile(request.user, key(request), request.data))


class HRPayrollView(PermissionMixin, APIView):
    read_roles = SUMMARY_OR_GM
    write_roles = HR_ADMINS

    def get(self, request):
        file_format = request.query_params.get('file_format')
        if file_format:
            mode = request.query_params.get('mode', 'summary')
            return hr_payroll.export_payroll(request.user, request.query_params, file_format, mode=mode)
        return Response(hr_payroll.payroll_report(request.user, request.query_params))


class HRPayrollGenerateView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_payroll.generate_payroll(request.user, key(request), request.data))


class HRPayrollItemEditView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS | FINANCE

    def post(self, request, item_id):
        return Response(hr_payroll.update_payroll_item(request.user, key(request), item_id, request.data))


class HRPayrollImportTaxView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        return Response(
            hr_payroll.import_income_tax(
                request.user,
                key(request),
                request.data.get('month'),
                request.FILES.get('file'),
                run_type_raw=request.data.get('run_type'),
                token=request.data.get('token'),
            )
        )


class HRPayrollPreviewTaxView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE
    parser_classes = [MultiPartParser]

    def post(self, request):
        return Response(
            hr_payroll.preview_income_tax(
                request.user,
                request.data.get('month'),
                request.FILES.get('file'),
                request.data.get('run_type'),
                request.data.get('mapping'),
            )
        )


class HRPayrollSubmitView(PermissionMixin, APIView):
    read_roles = write_roles = HR_ADMINS

    def post(self, request):
        return Response(hr_payroll.submit_payroll(request.user, key(request), request.data))


class HRPayrollFinanceConfirmView(PermissionMixin, APIView):
    read_roles = write_roles = BUSINESS_FINANCE

    def post(self, request):
        return Response(hr_payroll.finance_confirm_payroll(request.user, key(request), request.data))


class HRPayrollApprovePayView(PermissionMixin, APIView):
    read_roles = write_roles = BUSINESS_MANAGERS

    def post(self, request):
        return Response(hr_payroll.approve_and_pay_payroll(request.user, key(request), request.data))


class HRPayrollRejectView(PermissionMixin, APIView):
    read_roles = write_roles = BUSINESS_FINANCE | BUSINESS_MANAGERS

    def post(self, request):
        return Response(hr_payroll.reject_payroll(request.user, key(request), request.data))
