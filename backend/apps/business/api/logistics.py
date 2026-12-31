from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    PURCHASE_MONEY_READERS,
    SUPPLIER_CHECKERS,
    PermissionMixin,
)

from ..services import approval_flows, logistics
from .common import ExportThrottle, ImportableMixin, key


class LogisticsExpenseView(ImportableMixin, PermissionMixin, viewsets.ViewSet):
    """快递与物流费：采购登记与批量导入、采购经理复核/退回、财务对公合并付款核销与导出。"""

    read_roles = PURCHASE_MONEY_READERS
    write_roles = SUPPLIER_CHECKERS | BUSINESS_FINANCE

    def get_permissions(self):
        if self.action in {'review', 'reject'} and approval_flows.is_configured('logistics_expense'):
            self.write_roles = SUPPLIER_CHECKERS | BUSINESS_FINANCE | BUSINESS_MANAGERS
        else:
            self.write_roles = SUPPLIER_CHECKERS | BUSINESS_FINANCE
        return super().get_permissions()

    def list(self, request):
        return Response(logistics.listing(request.user, request.query_params))

    def create(self, request):
        return Response(logistics.create(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'])
    def edit(self, request, pk=None):
        return Response(logistics.edit(request.user, key(request), pk, request.data))

    @action(detail=False, methods=['get'])
    def summary(self, request):
        return Response(logistics.carrier_summary(request.user, request.query_params))

    @action(detail=False, methods=['get'], url_path='bank-options')
    def bank_options(self, request):
        return Response(logistics.bank_options(request.user, request.query_params))

    @action(detail=False, methods=['get'], throttle_classes=[ExportThrottle])
    def export(self, request):
        return logistics.export(request.user, request.query_params)

    @action(detail=False, methods=['post'])
    def review(self, request):
        return Response(logistics.review(request.user, key(request), request.data))

    @action(detail=False, methods=['post'])
    def reject(self, request):
        return Response(logistics.reject(request.user, key(request), request.data))

    @action(detail=False, methods=['post'])
    def pay(self, request):
        return Response(logistics.pay(request.user, key(request), request.data))

    @action(detail=False, methods=['post'], url_path='match-bank')
    def match_bank(self, request):
        return Response(logistics.match_bank(request.user, key(request), request.data))

    @action(detail=False, methods=['post'])
    def cancel(self, request):
        return Response(logistics.cancel(request.user, key(request), request.data))
