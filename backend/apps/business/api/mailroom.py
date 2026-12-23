from django.http import FileResponse
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import PermissionMixin

from ..services import mailroom
from .common import ImportThrottle, key


class MailAccess(PermissionMixin, APIView):
    """客户和供应商来信；看得到哪些由服务按岗位和单据判断。"""

    read_roles = write_roles = mailroom.READERS


class MailView(MailAccess):
    def get(self, request):
        handled = request.query_params.get('handled') == '1'
        return Response(mailroom.view(request.user, handled=handled, pk=request.query_params.get('id')))


class MailFetchView(MailAccess):
    """现在收信。"""

    throttle_classes = [ImportThrottle]

    def post(self, request):
        mailroom.fetch_now(request.user)
        return Response(mailroom.view(request.user))


class MailActionView(MailAccess):
    """done 标为已处理；file 把附件放进收件目录。"""

    def post(self, request, pk, name):
        if name == 'done':
            return Response(mailroom.finish(request.user, key(request), pk))
        if name == 'file':
            return Response(mailroom.to_folder(request.user, key(request), pk, request.data))
        return Response({'detail': '不支持的操作。'}, status=404)


class MailAttachmentView(MailAccess):
    def get(self, request, pk, index):
        name, content = mailroom.attachment(request.user, pk, index)
        response = FileResponse(content, as_attachment=True, filename=name, content_type='application/octet-stream')
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response
