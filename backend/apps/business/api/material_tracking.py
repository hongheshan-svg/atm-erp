from rest_framework.views import APIView

from apps.core.api import Pagination

from ..services import material_tracking
from .common import ExportThrottle


class MaterialTrackingView(APIView):
    """物料跟踪总表：跨项目「项目×物料」一行，分页列出；能看 BOM 的人都能看，项目范围与 BOM 相同。"""

    def get(self, request):
        rows = material_tracking.tracked(request.user, request.query_params)
        paginator = Pagination()
        page = paginator.paginate_queryset(rows, request, view=self)
        return paginator.get_paginated_response(material_tracking.visible(request.user, page))


class MaterialTrackingExportView(APIView):
    """按当前筛选导出全部跟踪行（Excel 或 CSV），列按岗位与列表相同的规则取舍。"""

    throttle_classes = [ExportThrottle]

    def get(self, request):
        return material_tracking.export(
            request.user, request.query_params, request.query_params.get('file_format', 'csv')
        )


class StockSummaryView(APIView):
    """库存收发存汇总：期初、本期收入（按来源）、本期发出（按去向）、期末；file_format 时导出。"""

    def get_throttles(self):
        throttles = super().get_throttles()
        return [*throttles, ExportThrottle()] if self.request.query_params.get('file_format') else throttles

    def get(self, request):
        from rest_framework.response import Response

        from ..services import stock_summary

        if request.query_params.get('file_format'):
            return stock_summary.export(request.user, request.query_params, request.query_params['file_format'])
        return Response(stock_summary.summary(request.user, request.query_params))
