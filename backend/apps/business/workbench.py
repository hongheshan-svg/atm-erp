from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, ALL_ROLES, FINANCE, MANAGERS, PermissionMixin

from .api.common import key
from .services import exceptions_radar, global_search
from .services.workbench import push_reminders, summary


class WorkbenchView(APIView):
    def get(self, request):
        return Response(summary(request))


class WorkbenchExceptionsView(PermissionMixin, APIView):
    read_roles = write_roles = ALL_ROLES

    def get(self, request):
        return Response(exceptions_radar.radar(request.user))


class WorkbenchPushRemindersView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN | FINANCE | MANAGERS

    def post(self, request):
        return Response(push_reminders(request.user, key(request)))


class WorkbenchPushDailyBriefView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN | MANAGERS

    def post(self, request):
        return Response(exceptions_radar.push_daily_brief(request.user, key(request)))


class GlobalSearchView(PermissionMixin, APIView):
    read_roles = write_roles = ALL_ROLES

    def get(self, request):
        return Response(global_search.search(request.user, request.query_params.get('q', '')))
