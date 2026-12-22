from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ALL_ROLES, PermissionMixin

from ..services import ask_data
from .common import ExportThrottle


class AskDataView(PermissionMixin, APIView):
    """用一句话查数据；只读，结果按提问人的岗位和项目范围。"""

    read_roles = write_roles = ALL_ROLES

    def get_throttles(self):
        # 一次提问最多读一万行，和导出共用限流。
        throttles = super().get_throttles()
        return [*throttles, ExportThrottle()] if self.request.method == 'POST' else throttles

    def get(self, request):
        return Response(ask_data.status(request.user))

    def post(self, request):
        return Response(ask_data.ask(request.user, request.data))
