from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, PermissionMixin

from ..services import module_purge
from .common import key


class ModulePurgeView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        raw = request.query_params.get('modules', '').strip()
        selected = [part.strip() for part in raw.split(',') if part.strip()] if raw else []
        return Response(module_purge.overview(request.user, selected))

    def post(self, request):
        return Response(module_purge.purge(request.user, key(request), request.data))
