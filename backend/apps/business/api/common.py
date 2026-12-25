from django.db.models import F
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from apps.core import ai
from apps.core.permissions import (
    OPERATION_ROLES,
    PermissionMixin,
    scope_by_project,
)

from ..services import buy_kinds, tabular, transfers

# 按项目归属限定范围的单据：{模型: (项目路径, 公共备库是否按采购业务开放)}。
# 对账单含补库采购预付款核准，经理凭 MANAGERS 办理，显式开放备库；款项与流水随岗位默认规则。
PROJECT_PATHS = {
    'purchaseorder': ('project', None),
    'entry': ('project', None),
    'payment': ('entry__project', None),
    'reconciliation': ('entry__project', True),
    'stockmove': ('project', None),
    'issueslip': ('project', None),
}


def key(request):
    return request.headers.get('Idempotency-Key')


class ExportThrottle(UserRateThrottle):
    """导出一次最多序列化两万行，是这里最贵的接口。"""

    scope = 'export'


class ImportThrottle(UserRateThrottle):
    """解析上传表格和落库。放得比导出宽，因为「传错→改文件→重传」是正常节奏。"""

    scope = 'import'


# 仅用于前端按钮显隐或接口内部结构的字段，不导出到业务表格。
EXPORT_EXCLUDED = {
    'can_manage',
    'can_edit_bom',
    'can_manage_production',
    'can_register_service',
    'can_approve',
    'can_review_change',
    'can_cancel',
    'can_reopen',
    'can_amend',
    'can_confirm',
    'can_record_time',
    'can_transfer',
    'can_edit_metadata',
    'amounts_visible',
    # 收款起算事件只导出中文名称（trigger_label）。
    'trigger',
    'has_sale',
    'reversal_request',
    'change_request',
    'newer_revision',
    'snapshot',
    # 领料单导出用中文冲回状态（reversal_label）和单号。
    'reversal_mode',
    'replaces',
    'replacement',
    'download_url',
}


class ReadView(PermissionMixin, viewsets.ReadOnlyModelViewSet):
    parser_classes = [JSONParser]
    write_roles = OPERATION_ROLES
    # 列表点表头排序：{前端列名: ORM 路径}。只认登记过的列，空值排最后，同值按编号倒序保持分页稳定。
    sortable = {}

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        ordering = str(self.request.query_params.get('ordering') or '')
        if not ordering or not self.sortable or self.action not in {'list', 'export'}:
            return queryset
        column = ordering.removeprefix('-')
        if column not in self.sortable:
            raise ValidationError({'ordering': '这一列不支持排序。'})
        expression = F(self.sortable[column])
        expression = expression.desc(nulls_last=True) if ordering.startswith('-') else expression.asc(nulls_last=True)
        return queryset.order_by(expression, '-pk')

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {'list', 'export'}:
            from ..services.deletions import visible_rows

            queryset = visible_rows(queryset)
        # List, detail, export and action lookup share the same project boundary (also used by the audit timeline).
        model_name = queryset.model._meta.model_name
        if model_name in PROJECT_PATHS:
            path, stock_pool = PROJECT_PATHS[model_name]
            queryset = scope_by_project(self.request.user, queryset, path, self.read_roles, stock_pool=stock_pool)
        if model_name == 'purchaseorder':
            queryset = buy_kinds.scope(self.request.user, queryset)
        return queryset

    def export_size(self, queryset):
        """导出的表格行数；按明细展开的资源覆盖此方法，超限在序列化前就拒绝。"""
        return queryset.count()

    @action(detail=False, methods=['get'], url_path='export', throttle_classes=[ExportThrottle])
    def export(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        tabular.check_export_size(self.export_size(queryset))
        serializer = self.get_serializer()
        fields = [field for field in serializer.fields if field not in EXPORT_EXCLUDED]
        if hasattr(serializer, 'exports_money') and not serializer.exports_money(request.user):
            fields = [field for field in fields if field not in serializer.sensitive_fields]
        return tabular.export_rows(
            self.basename,
            self.get_serializer(queryset, many=True).data,
            request.query_params.get('file_format', 'csv'),
            fields,
            exclude=EXPORT_EXCLUDED,
        )

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in {'POST', 'PATCH'} and not isinstance(request.data, dict):
            raise ValidationError('请提交 JSON 对象。')


class ImportableMixin:
    """表格导入的四个步骤。只混入 transfers 真正登记了字段表的资源。

    以前这些 action 挂在 ReadView 上，附件、银行匹配、对账这些用不上表格导入的资源
    也各自多出四条路由，除了返回 400 没有别的作用。
    """

    @action(detail=False, methods=['get'], url_path='import-template')
    def import_template(self, request):
        return transfers.template(
            request.user, self.request.path.split('/')[-3], request.query_params.get('file_format', 'csv')
        )

    @action(detail=False, methods=['get'], url_path='import-schema')
    def import_schema(self, request):
        return Response({**transfers.layout(request.user, request.path.split('/')[-3]), 'ai': ai.status()})

    @action(
        detail=False,
        methods=['post'],
        url_path='import-file',
        parser_classes=[MultiPartParser],
        throttle_classes=[ImportThrottle],
    )
    def import_file(self, request):
        if set(request.data) - {'file', 'mapping'} or len(request.FILES.getlist('file')) != 1:
            raise ValidationError('请上传一个表格文件。')
        return Response(
            transfers.preview(
                request.user,
                request.path.split('/')[-3],
                request.FILES['file'],
                mapping=request.data.get('mapping'),
            )
        )

    @action(detail=False, methods=['post'], url_path='import-confirm', throttle_classes=[ImportThrottle])
    def import_confirm(self, request):
        if 'token' not in request.data or set(request.data) - {'token', 'allow_duplicate', 'confirm_rows'}:
            raise ValidationError('请提交预览凭据。')
        return Response(
            transfers.confirm(
                request.user,
                request.path.split('/')[-3],
                request.data['token'],
                allow_duplicate=request.data.get('allow_duplicate', False),
                confirm_rows=request.data.get('confirm_rows', []),
                key=request.headers.get('Idempotency-Key'),
            )
        )
