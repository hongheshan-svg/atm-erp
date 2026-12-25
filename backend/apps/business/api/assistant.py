from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ALL_ROLES, PermissionMixin

from ..services.chat import web
from .common import ImportThrottle, key


class AssistantView(PermissionMixin, APIView):
    """网页上的助手；只看得到、点得到本人的卡片，办理时由各业务服务按本人权限判断。"""

    read_roles = write_roles = ALL_ROLES
    parser_classes = [JSONParser, MultiPartParser]

    def get(self, request):
        return Response(web.count(request.user))


class AssistantOpenView(AssistantView):
    http_method_names = ['post', 'options']

    def post(self, request):
        return Response(web.open_panel(request.user))


class AssistantSayView(AssistantView):
    http_method_names = ['post', 'options']

    def get_throttles(self):
        # 每句话都可能调用 AI 或查一遍数据，和上传文件共用限流。
        return [*super().get_throttles(), ImportThrottle()]

    def post(self, request):
        return Response(web.say(request.user, key(request), request.data, request.FILES.get('file')))


class AssistantPressView(AssistantView):
    http_method_names = ['post', 'options']

    def post(self, request):
        return Response(web.press(request.user, request.data))
