from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ALL_ROLES, PermissionMixin

from ..services import approval_progress, boss_approval
from .common import key


class BossApprovalView(PermissionMixin, APIView):
    """总经理审批：查看、批准或不批准；财务补提、重新提交和申请其他支出；项目经理申请放行发货。"""

    read_roles = boss_approval.READERS
    write_roles = boss_approval.READERS | boss_approval.MANAGERS

    def get_permissions(self):
        from ..services import approval_flows

        if approval_flows.is_configured('boss_approval'):
            self.read_roles = boss_approval.READERS | boss_approval.MANAGERS | {'purchase_manager'}
            self.write_roles = boss_approval.READERS | boss_approval.MANAGERS | {'purchase_manager'}
        else:
            self.read_roles = boss_approval.READERS
            self.write_roles = boss_approval.READERS | boss_approval.MANAGERS
        return super().get_permissions()

    def get(self, request):
        return Response(boss_approval.listed(request.user, request.query_params))

    def post(self, request, pk=None, name=None):
        if pk is None:
            if request.data.get('kind') == 'shipment':
                return Response(boss_approval.request_shipment(request.user, key(request), request.data))
            if request.data.get('kind') == 'other':
                return Response(boss_approval.request_other(request.user, key(request), request.data))
            return Response(boss_approval.submit_missing(request.user, key(request), request.data))
        if name == 'resubmit':
            return Response(boss_approval.resubmit(request.user, key(request), pk, request.data))
        if name == 'revoke':
            return Response(boss_approval.revoke(request.user, key(request), pk, request.data))
        if name not in {'approve', 'reject'}:
            return Response({'detail': '不支持的操作。'}, status=404)
        return Response(boss_approval.decide(request.user, key(request), pk, name, request.data))


class ApprovalProgressView(PermissionMixin, APIView):
    """自己提交的、自己批过的单据走到哪一步、现在等谁；带 ?resource=model:id 时返回该单据的实时审批流。"""

    read_roles = ALL_ROLES
    write_roles = set()

    def get(self, request):
        resource = str(request.query_params.get('resource') or '').strip()
        if resource:
            return Response(approval_progress.for_record(request, resource))
        return Response(approval_progress.mine(request.user))
