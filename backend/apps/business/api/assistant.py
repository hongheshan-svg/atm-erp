from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, ALL_ROLES, PermissionMixin

from ..services.chat import forms, skills, terms, web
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


class AssistantFillView(AssistantSayView):
    """从一句话里摘出表单各栏的内容；只返回给本人看，不保存。"""

    def post(self, request):
        return Response(forms.fill(request.user, request.data))


class AssistantPressView(AssistantView):
    http_method_names = ['post', 'options']

    def post(self, request):
        return Response(web.press(request.user, request.data))


class AssistantSkillView(AssistantView):
    """技能人人能看（只列本岗位能用的），由管理员维护。"""

    write_roles = ADMIN

    def get(self, request, pk=None):
        if pk is not None:
            return self.http_method_not_allowed(request)
        return Response(skills.listing(request.user))

    def post(self, request, pk=None):
        return Response(skills.store(request.user, key(request), pk, request.data), status=200 if pk else 201)


class AssistantSkillDeleteView(AssistantView):
    read_roles = write_roles = ADMIN
    http_method_names = ['post', 'options']

    def post(self, request, pk):
        return Response(skills.remove(request.user, key(request), pk))


class AssistantTermView(AssistantView):
    """记住公司自己的叫法：本人选定的那一条，之后大家说同样的话就认得。"""

    http_method_names = ['post', 'options']

    def post(self, request):
        return Response(terms.learn(request.user, key(request), request.data))


class AssistantTermDeleteView(AssistantView):
    read_roles = write_roles = ADMIN
    http_method_names = ['post', 'options']

    def post(self, request, pk):
        return Response(terms.forget(request.user, key(request), pk))


class AssistantSkillDraftView(AssistantSayView):
    """粘贴公司制度，AI 拆成几条技能草稿；不保存，由管理员核对后逐条存。"""

    read_roles = write_roles = ADMIN

    def post(self, request):
        return Response(skills.draft(request.user, request.data, request.FILES.get('file')))
