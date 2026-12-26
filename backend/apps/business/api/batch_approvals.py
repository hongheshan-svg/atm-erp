from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import PermissionMixin

from ..services import batch_approval
from .common import key


class BatchApprovalView(PermissionMixin, APIView):
    """等我审批的日常单据：一处列全，勾选后逐单批准。能不能批仍由各单据原有的审批规则决定。"""

    read_roles = write_roles = batch_approval.APPROVERS

    def get(self, request):
        return Response(batch_approval.listed(request.user))

    def post(self, request):
        return Response(batch_approval.approve(request.user, key(request), request.data))
