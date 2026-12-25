from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.permissions import PURCHASE_MONEY_READERS, PURCHASERS, PermissionMixin

from ..services import auxiliary
from .common import ExportThrottle, ImportableMixin, key


class AuxiliaryPurchaseView(ImportableMixin, PermissionMixin, viewsets.ViewSet):
    """生产辅料：明细、按月分摊、登记、作废和表格导入。"""

    read_roles = PURCHASE_MONEY_READERS
    write_roles = PURCHASERS

    def list(self, request):
        return Response(auxiliary.listing(request.user, request.query_params))

    def create(self, request):
        return Response(auxiliary.create(request.user, key(request), request.data), status=201)

    @action(detail=False, methods=['get'])
    def allocation(self, request):
        return Response(auxiliary.allocation(request.user, request.query_params))

    @action(detail=False, methods=['get'], throttle_classes=[ExportThrottle])
    def export(self, request):
        return auxiliary.export(request.user, request.query_params)

    @action(detail=False, methods=['post'])
    def cancel(self, request):
        return Response(auxiliary.cancel(request.user, key(request), request.data))
