"""员工费用报销与公司级日常费用 API 视图。"""

from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ALL_ROLES, FINANCE, MANAGERS, PermissionMixin

from ..services import expenses, paper_reading
from .common import ImportThrottle, key


class CompanyExpenseView(PermissionMixin, APIView):
    """公司级非项目运营费用（房租/水电/软件/售后公共/售前等）查询、导出与登记。"""

    read_roles = FINANCE | MANAGERS
    write_roles = FINANCE

    def get(self, request):
        if request.query_params.get('file_format'):
            return expenses.list_company_expenses(request.user, request.query_params, export=True)
        return Response(expenses.list_company_expenses(request.user, request.query_params))

    def post(self, request):
        return Response(expenses.create_company_expense(request.user, key(request), request.data), status=201)


class CompanyExpenseCancelView(PermissionMixin, APIView):
    read_roles = FINANCE
    write_roles = FINANCE

    def post(self, request, expense_id):
        return Response(expenses.cancel_company_expense(request.user, key(request), expense_id, request.data))


class ExpenseClaimView(PermissionMixin, APIView):
    """员工费用报销单查询与创建。"""

    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def get(self, request):
        return Response(expenses.list_claims(request.user, request.query_params))

    def post(self, request):
        return Response(expenses.create_claim(request.user, key(request), request.data), status=201)


class ExpenseTicketView(PermissionMixin, APIView):
    """识别发票、车票等票据，返回可以填进报销单的内容；不写入。"""

    read_roles = write_roles = ALL_ROLES
    parser_classes = [MultiPartParser]
    throttle_classes = [ImportThrottle]

    def post(self, request):
        return Response(paper_reading.read_tickets(request.user, request.FILES.get('file')))


class ExpenseProjectSuggestionView(PermissionMixin, APIView):
    """按费用发生日期给本人报销单推荐归属项目（出差申请、当天工时、在办任务）。"""

    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def get(self, request):
        return Response(expenses.suggestion(request.user, request.query_params))


class ExpenseClaimSubmitView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def post(self, request, claim_id):
        return Response(expenses.submit_claim(request.user, key(request), claim_id, request.data))


class ExpenseClaimEditView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def post(self, request, claim_id):
        return Response(expenses.edit_claim(request.user, key(request), claim_id, request.data))


class ExpenseClaimApproveView(PermissionMixin, APIView):
    read_roles = expenses.CLAIM_APPROVERS
    write_roles = expenses.CLAIM_APPROVERS

    def get_permissions(self):
        from ..services import approval_flows

        if approval_flows.is_configured('expense_claim_project') or approval_flows.is_configured(
            'expense_claim_company'
        ):
            self.write_roles = expenses.CLAIM_APPROVERS | {'purchase_manager', 'production_manager'}
        else:
            self.write_roles = expenses.CLAIM_APPROVERS
        return super().get_permissions()

    def post(self, request, claim_id):
        return Response(expenses.approve_claim(request.user, key(request), claim_id, request.data))


class ExpenseClaimRejectView(PermissionMixin, APIView):
    read_roles = expenses.CLAIM_APPROVERS
    write_roles = expenses.CLAIM_APPROVERS

    def get_permissions(self):
        from ..services import approval_flows

        if approval_flows.is_configured('expense_claim_project') or approval_flows.is_configured(
            'expense_claim_company'
        ):
            self.write_roles = expenses.CLAIM_APPROVERS | {'purchase_manager', 'production_manager'}
        else:
            self.write_roles = expenses.CLAIM_APPROVERS
        return super().get_permissions()

    def post(self, request, claim_id):
        return Response(expenses.reject_claim(request.user, key(request), claim_id, request.data))


class ExpenseClaimCancelView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def post(self, request, claim_id):
        return Response(expenses.cancel_claim(request.user, key(request), claim_id, request.data))


class ExpenseClaimPayView(PermissionMixin, APIView):
    read_roles = FINANCE
    write_roles = FINANCE

    def post(self, request, claim_id):
        return Response(expenses.pay_claim(request.user, key(request), claim_id, request.data))


class ExpenseClaimUnpayView(PermissionMixin, APIView):
    read_roles = FINANCE
    write_roles = FINANCE

    def post(self, request, claim_id):
        return Response(expenses.unpay_claim(request.user, key(request), claim_id, request.data))
