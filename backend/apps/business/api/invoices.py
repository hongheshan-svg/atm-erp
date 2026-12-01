"""进项/销项发票台账 API 视图。"""

from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import FINANCE, PermissionMixin

from ..services import invoices
from .common import key


class InvoiceView(PermissionMixin, APIView):
    """发票台账查询、导出与登记。"""

    read_roles = invoices.INVOICE_READERS
    write_roles = FINANCE

    def get(self, request):
        if request.query_params.get('file_format'):
            return invoices.list_invoices(request.user, request.query_params, export=True)
        return Response(invoices.list_invoices(request.user, request.query_params))

    def post(self, request):
        return Response(invoices.create_invoice(request.user, key(request), request.data), status=201)


class InvoiceVoidView(PermissionMixin, APIView):
    read_roles = FINANCE
    write_roles = FINANCE

    def post(self, request, invoice_id):
        return Response(invoices.void_invoice(request.user, key(request), invoice_id, request.data))
