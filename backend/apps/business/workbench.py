from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, FINANCE, MANAGERS, PermissionMixin

from .api.common import key
from .services.workbench import push_reminders, summary


class WorkbenchView(APIView):
    def get(self, request):
        return Response(summary(request))


class WorkbenchPushRemindersView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN | FINANCE | MANAGERS

    def post(self, request):
        return Response(push_reminders(request.user, key(request)))
