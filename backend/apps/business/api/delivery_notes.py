from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.api import Pagination
from apps.core.permissions import PermissionMixin

from ..services import delivery_notes
from .common import key


class DeliveryNoteListView(PermissionMixin, APIView):
    """客户送货单列表：每个已登记的发货批次一张，不含金额。"""

    read_roles = delivery_notes.NOTE_ROLES

    def get(self, request):
        paginator = Pagination()
        page = paginator.paginate_queryset(delivery_notes.notes(request.user, request.query_params), request, view=self)
        return paginator.get_paginated_response([delivery_notes.row(delivery) for delivery in page])


class DeliveryNoteView(PermissionMixin, APIView):
    """送货单打印数据；POST 保存收货单位、收货人、电话和地址。"""

    read_roles = write_roles = delivery_notes.NOTE_ROLES

    def get(self, request, delivery_id):
        return Response(delivery_notes.detail(request.user, delivery_id))

    def post(self, request, delivery_id):
        return Response(delivery_notes.save_receiver(request.user, key(request), delivery_id, request.data))
