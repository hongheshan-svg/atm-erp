import io

from django.http import FileResponse
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.core.permissions import ALL_ROLES

from . import document_preview
from .api.common import ReadView, key
from .models import Document
from .services import documents
from .services.common import identity


class DocumentSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()
    project = serializers.SerializerMethodField()
    source = serializers.SerializerMethodField()

    def get_project(self, obj):
        return obj.sale.project_id if obj.sale_id else obj.purchase.project_id if obj.purchase_id else obj.project_id

    def get_source(self, obj):
        return (
            f'销售单 {obj.sale.code}'
            if obj.sale_id
            else f'采购单 {obj.purchase.code}'
            if obj.purchase_id
            else f'人力行政 {obj.hr_request.code}'
            if obj.hr_request_id
            else f'报销单 {obj.expense_claim.code}'
            if obj.expense_claim_id
            else f'物料 {obj.item.code}'
            if obj.item_id
            else '项目附件'
        )

    def get_download_url(self, obj):
        return f'/api/business/documents/{obj.pk}/download/'

    class Meta:
        model = Document
        fields = [
            'id',
            'project',
            'sale',
            'purchase',
            'hr_request',
            'expense_claim',
            'item',
            'source',
            'category',
            'original_name',
            'size',
            'sha256',
            'created_at',
            'created_by',
            'download_url',
        ]

    def to_representation(self, obj):
        result = super().to_representation(obj)
        user = self.context['request'].user
        owner = (
            obj.sale
            if obj.sale_id
            else obj.purchase
            if obj.purchase_id
            else obj.hr_request
            if obj.hr_request_id
            else obj.expense_claim
            if obj.expense_claim_id
            else obj.item
            if obj.item_id
            else None
        )
        project = obj.project or (
            owner.project if owner and not obj.hr_request_id and not obj.expense_claim_id and not obj.item_id else None
        )
        # 已结项项目谁都不能删附件（先重新打开），按钮与后端口径一致。
        result['can_remove'] = not (project and project.status == 'closed') and documents.removal_allowed(
            user, obj, owner, project
        )
        return result


class DocumentView(ReadView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES
    queryset = Document.objects.select_related(
        'project', 'sale__project', 'purchase__project', 'hr_request', 'expense_claim', 'item'
    ).prefetch_related('project__members', 'sale__project__members', 'purchase__project__members')
    serializer_class = DocumentSerializer
    parser_classes = [MultiPartParser]
    filterset_fields = ['sale', 'purchase', 'hr_request', 'expense_claim', 'item', 'category']
    search_fields = ['original_name']

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if self.action in {'preview', 'preview_file'}:
            response['Cache-Control'] = 'private, no-store'
            response['X-Content-Type-Options'] = 'nosniff'
        if self.action == 'preview_file':
            response['Content-Security-Policy'] = "default-src 'none'; frame-ancestors 'none'; sandbox"
        return response

    def get_queryset(self):
        scoped = documents.visible_documents(self.request.user, super().get_queryset())
        if self.request.query_params.get('project'):
            scoped = documents.for_project(scoped, identity(self.request.query_params['project'], 'project'))
        return scoped

    def create(self, request):
        owners = set(request.data) & {'project', 'sale', 'purchase', 'hr_request', 'expense_claim', 'item'}
        if (
            len(owners) != 1
            or set(request.data) != owners | {'category', 'file'}
            or any(len(request.data.getlist(field)) != 1 for field in request.data)
        ):
            raise ValidationError('请提交一个项目、销售单、采购单、人力行政申请、报销单或物料，附件分类和一个文件。')
        return Response(
            documents.upload(
                request.user,
                key(request),
                request.data.get('project'),
                request.data['category'],
                request.FILES.get('file'),
                sale_id=request.data.get('sale'),
                purchase_id=request.data.get('purchase'),
                hr_request_id=request.data.get('hr_request'),
                expense_claim_id=request.data.get('expense_claim'),
                item_id=request.data.get('item'),
            ),
            status=201,
        )

    @action(detail=True, methods=['post'], parser_classes=[JSONParser])
    def remove(self, request, pk=None):
        return Response(documents.remove(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=False, methods=['post'], url_path='remove-batch', parser_classes=[JSONParser])
    def remove_batch(self, request):
        return Response(documents.remove_many(request.user, key(request), request.data))

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        document = self.get_object()
        try:
            stream = document.file.open('rb')
        except (OSError, ValueError) as exc:
            raise NotFound('附件文件暂不可用，请联系管理员检查或恢复备份。') from exc
        response = FileResponse(
            stream, as_attachment=True, filename=document.original_name, content_type='application/octet-stream'
        )
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @action(detail=True, methods=['get'])
    def preview(self, request, pk=None):
        return Response(document_preview.preview(self.get_object(), request.query_params))

    @action(detail=True, methods=['get'], url_path='preview-file')
    def preview_file(self, request, pk=None):
        document = self.get_object()
        content = document_preview.read_content(document)
        return FileResponse(
            io.BytesIO(content),
            as_attachment=False,
            filename=document.original_name,
            content_type=document_preview.inline_type(document.original_name, content),
        )
