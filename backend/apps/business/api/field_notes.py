from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import OPERATION_ROLES, PermissionMixin

from ..services import field_notes
from .common import ImportThrottle


class FieldNoteView(PermissionMixin, APIView):
    """现场速记：只整理出预填卡片，不写业务数据；保存仍走任务、整改项和工时草稿原接口。"""

    read_roles = write_roles = OPERATION_ROLES
    parser_classes = [JSONParser, MultiPartParser]

    def get_throttles(self):
        throttles = super().get_throttles()
        return [*throttles, ImportThrottle()] if self.request.method == 'POST' else throttles

    def get(self, request):
        project = request.query_params.get('project')
        if project:
            return Response(field_notes.options(request.user, project))
        return Response(field_notes.status(request.user))

    def post(self, request):
        return Response(field_notes.read(request.user, request.data, request.FILES.get('file')))
