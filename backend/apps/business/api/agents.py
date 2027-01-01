from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, ALL_ROLES, PermissionMixin

from ..services.agents import runner
from .common import key

ACTIONS = {'confirm': runner.confirm, 'done': runner.done, 'dismiss': runner.dismiss}


class AgentView(PermissionMixin, APIView):
    """任何岗位都可能当负责人；能看什么、能办什么由服务按负责人判断。"""

    read_roles = write_roles = ALL_ROLES
    parser_classes = [JSONParser]


class AgentSuggestionView(AgentView):
    def get(self, request):
        if request.query_params.get('review') == '1':
            return Response(runner.review(request.user))
        return Response(runner.mine(request.user))


class AgentCheckView(AgentView):
    def post(self, request):
        return Response(runner.check(request.user, key(request), request.data))


class AgentSuggestionActionView(AgentView):
    def post(self, request, pk, name):
        if name not in ACTIONS:
            return Response(status=404)
        return Response(ACTIONS[name](request.user, key(request), pk, request.data))


class AgentSettingsView(AgentView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        return Response(runner.settings_view(request.user))

    def post(self, request):
        return Response(runner.enable_all(request.user, key(request), request.data))


class AgentSettingView(AgentView):
    read_roles = write_roles = ADMIN

    def post(self, request, name):
        return Response(runner.save_setting(request.user, key(request), name, request.data))
