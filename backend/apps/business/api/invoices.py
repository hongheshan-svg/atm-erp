"""进项/销项发票台账 API 视图。"""

from rest_framework import viewsets
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import FINANCE, PermissionMixin

from ..services import invoice_ai, invoices
from .common import ImportableMixin, key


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


class InvoiceMatchView(PermissionMixin, APIView):
    """未关联发票的自动匹配建议（GET）与确认关联（POST）。"""

    read_roles = FINANCE
    write_roles = FINANCE

    def get(self, request):
        if fmt := request.query_params.get('file_format'):
            return invoices.review_sheet(request.user, fmt)
        return Response(invoices.match_suggestions(request.user))

    def post(self, request):
        return Response(invoices.link_invoices(request.user, key(request), request.data))


class InvoicePurchaseOptionsView(PermissionMixin, APIView):
    """进项发票可以关联的采购单，合开的可以选几张。"""

    read_roles = FINANCE

    def get(self, request, invoice_id):
        return Response(invoices.purchase_options(request.user, invoice_id))


class InvoiceAttachView(PermissionMixin, APIView):
    read_roles = FINANCE
    write_roles = FINANCE

    def post(self, request, invoice_id):
        return Response(invoices.attach_document(request.user, key(request), invoice_id, request.data))


class InvoiceImportView(PermissionMixin, ImportableMixin, viewsets.GenericViewSet):
    """发票批量导入：模板、填写说明、预览与确认沿用通用导入流程，逐行走 create_invoice。"""

    parser_classes = [JSONParser]
    read_roles = FINANCE
    write_roles = FINANCE


class InvoiceAIMatchView(PermissionMixin, APIView):
    """进销项发票规则+记忆+AI 智能归属、拆单分摊与转公司费用分析（POST）。"""

    read_roles = write_roles = FINANCE

    def post(self, request):
        return Response(invoice_ai.analyze(request.user, request.data))


class InvoiceAIApplyView(PermissionMixin, APIView):
    """确认发票智能关联或转公司费用（POST）。"""

    read_roles = write_roles = FINANCE

    def post(self, request):
        return Response(invoice_ai.apply(request.user, key(request), request.data))
