from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import MANAGERS, PermissionMixin

from ..services import weekly_report
from .common import ExportThrottle


class WeeklyReportView(PermissionMixin, APIView):
    """GET 返回程序生成的周报；POST 请 AI 润色措辞。两者都不改业务数据，范围在服务层按周报种类核对。"""

    read_roles = write_roles = MANAGERS

    def get_throttles(self):
        # 润色要调用 AI 服务商，和导出共用限流。
        throttles = super().get_throttles()
        return [*throttles, ExportThrottle()] if self.request.method == 'POST' else throttles

    def get(self, request):
        return Response(weekly_report.report(request.user, request.query_params))

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        return Response(weekly_report.polish(request.user, data))
