from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, ALL_ROLES, PermissionMixin

from ..services.autopilot import runner
from .common import key


class AutoRecordView(PermissionMixin, APIView):
    """以本人名义自动办的事；管理员看全部。"""

    read_roles = ALL_ROLES
    write_roles = ALL_ROLES
    parser_classes = [JSONParser]

    def get(self, request, pk=None):
        return Response(runner.records(request.user))

    def post(self, request, pk):
        return Response(runner.apply_record(request.user, key(request), pk))


class AutoRuleView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN
    parser_classes = [JSONParser]

    def get(self, request):
        if request.query_params.get('preview') == 'invoice_filing':
            return Response(
                runner.filing_preview(
                    request.user,
                    grouped=request.query_params.get('grouped') == '1',
                    settled=request.query_params.get('settled') == '1',
                    monthly=request.query_params.get('monthly') == '1',
                )
            )
        if request.query_params.get('preview') == 'invoice':
            return Response(runner.chase_preview(request.user))
        return Response(runner.settings_view(request.user))

    def post(self, request, name):
        return Response(runner.save_setting(request.user, key(request), name, request.data))
