from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, PermissionMixin

from ..services.chat import binding
from .common import key


class ChatBindingView(PermissionMixin, APIView):
    """等着绑定企业微信的人。"""

    read_roles = write_roles = ADMIN
    parser_classes = [JSONParser]

    def get(self, request):
        return Response(binding.listing(request.user))

    def post(self, request):
        return Response(binding.bind(request.user, key(request), request.data))
