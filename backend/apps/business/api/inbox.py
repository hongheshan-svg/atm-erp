from django.http import FileResponse
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import ADMIN, PermissionMixin

from ..services import inbox
from .common import ImportThrottle, key


class InboxView(PermissionMixin, APIView):
    """具体目录能不能用由服务按目录设置判断，这里只挡住没有任何流程录入权限的岗位。"""

    read_roles = write_roles = inbox.ROLES
    parser_classes = [JSONParser]


class InboxFolderView(InboxView):
    """收件目录及各自待处理的数量；新建只归管理员。"""

    write_roles = ADMIN

    def get(self, request):
        return Response(inbox.overview(request.user))

    def post(self, request):
        return Response(inbox.save_folder(request.user, key(request), request.data), status=201)


class InboxFolderDetailView(InboxView):
    write_roles = ADMIN

    def patch(self, request, pk):
        return Response(inbox.save_folder(request.user, key(request), request.data, pk))

    def delete(self, request, pk):
        return Response(inbox.delete_folder(request.user, key(request), pk, request.data))


class InboxSortView(InboxView):
    parser_classes = [MultiPartParser]
    throttle_classes = [ImportThrottle]

    def post(self, request):
        from ..services import inbox_routing

        if (
            set(request.data) - {'file', 'use_ai'}
            or len(request.FILES.getlist('file')) != 1
            or request.data.getlist('use_ai') not in ([], ['0'], ['1'])
        ):
            raise ValidationError('一次分拣一份文件，请核对 AI 分拣选项。')
        return Response(
            inbox_routing.suggest(request.user, request.FILES['file'], use_ai=request.data.get('use_ai') == '1')
        )


class InboxUploadView(InboxView):
    parser_classes = [MultiPartParser]
    throttle_classes = [ImportThrottle]

    def post(self, request, pk):
        if 'trial' in request.data:
            if (
                set(request.data) != {'file', 'trial'}
                or request.data['trial'] != '1'
                or len(request.FILES.getlist('file')) != 1
            ):
                raise ValidationError({'file': '一次只试识别一个文件。'})
            return Response(inbox.trial_file(request.user, pk, request.FILES['file']))
        if (
            set(request.data) - {'file', 'account', 'revision'}
            or len(request.data.getlist('revision')) > 1
            or len(request.FILES.getlist('file')) != 1
        ):
            raise ValidationError({'file': '请一次上传一个文件。'})
        account = request.data.get('account', '')
        return Response(
            inbox.upload(
                request.user, key(request), pk, request.FILES['file'], account, revision=request.data.get('revision')
            ),
            status=201,
        )


class InboxClaimView(InboxView):
    def post(self, request):
        from ..services import inbox_claims

        return Response(inbox_claims.claim(request.user, key(request), request.data))


class InboxStatementView(InboxView):
    def get(self, request, pk):
        from ..services import inbox_papers

        return Response(inbox_papers.statement_preview(request.user, pk, request.query_params))


class InboxFileView(InboxView):
    def get(self, request):
        return Response(inbox.files_view(request.user, request.query_params))


class InboxFileActionView(InboxView):
    """process 读取、入账或接着做；revert 整份撤销；remove 移除没处理成的文件。"""

    def post(self, request, pk, name):
        if name == 'process':
            return Response(inbox.process(request.user, pk, request.data))
        if name == 'revert':
            return Response(inbox.revert(request.user, pk, request.data))
        if name == 'remove':
            return Response(inbox.remove(request.user, key(request), pk))
        return Response({'detail': '不支持的操作。'}, status=404)


class InboxDownloadView(InboxView):
    def get(self, request, pk):
        name, content = inbox.original(request.user, pk)
        response = FileResponse(content, as_attachment=True, filename=name, content_type='application/octet-stream')
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class InboxEntryView(InboxView):
    def get(self, request):
        return Response(inbox.entries_view(request.user, request.query_params))


class InboxDismissView(InboxView):
    def post(self, request):
        return Response(inbox.dismiss(request.user, key(request), request.data))
