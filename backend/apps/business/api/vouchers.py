from rest_framework.response import Response
from rest_framework.views import APIView

from ..services import vouchers
from .common import ExportThrottle


class VoucherView(APIView):
    """凭证草稿：GET 预览所选期间的凭证；带 file_format 时导出财务软件导入用的明细表。"""

    def get_throttles(self):
        throttles = super().get_throttles()
        return [*throttles, ExportThrottle()] if self.request.query_params.get('file_format') else throttles

    def get(self, request):
        if request.query_params.get('file_format'):
            return vouchers.export(request.user, request.query_params, request.query_params['file_format'])
        return Response(vouchers.preview(request.user, request.query_params))


class VoucherAccountView(APIView):
    """凭证科目对照：财务、管理员和获授权的总经理可查看（与凭证同一范围），财务和管理员可修改。"""

    def get(self, request):
        return Response(vouchers.account_settings(request.user))

    def post(self, request):
        return Response(vouchers.save_accounts(request.user, request.data))
