"""智能自动对账 API：三层总览、银行流水+承兑汇票联合结算核销、AI 辅助分析与财务批量确认。"""

from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import FINANCE, PermissionMixin

from ..services import bank_triage, smart_reconcile
from ..services.common import identity
from .common import key


class SmartReconcileOverviewView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE

    def get(self, request):
        project = request.query_params.get('project')
        project_id = identity(project, 'project') if project else None
        return Response(smart_reconcile.overview(project_id=project_id))


class SmartReconcileComboApplyView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE

    def post(self, request):
        return Response(smart_reconcile.apply_combos(request.user, key(request), request.data))


class SmartReconcileAIAnalyzeView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE

    def post(self, request):
        return Response(smart_reconcile.ai_analyze(request.user, request.data))


class SmartReconcileAIApplyView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE

    def post(self, request):
        return Response(smart_reconcile.apply_ai(request.user, key(request), request.data))


class BankTriageAnalyzeView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE

    def get(self, request):
        return Response(bank_triage.analyze(request.user, {'use_ai': False}))

    def post(self, request):
        return Response(bank_triage.analyze(request.user, request.data))


class BankTriageApplyView(PermissionMixin, APIView):
    read_roles = write_roles = FINANCE

    def post(self, request):
        return Response(bank_triage.apply(request.user, key(request), request.data))
