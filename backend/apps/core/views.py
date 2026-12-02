import csv
import io
import json
import os
import uuid
from datetime import datetime
from datetime import timezone as dt_timezone
from pathlib import Path

import django_filters
from django.apps import apps
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from openpyxl import Workbook
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .actions import perform, receipt_data
from .models import AuditLog, CodeRule, Company, UpgradeJob
from .permissions import (
    ADMIN,
    ALL_ROLES,
    ENGINEERS,
    FINANCE,
    HR_APPROVERS,
    MANAGERS,
    MONEY_READERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    SALES_READERS,
    PermissionMixin,
    has_role,
    projects_for,
    require_role,
    sales_for,
)

LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_TYPES = {
    '.png': ('image/png', lambda c: c.startswith(b'\x89PNG\r\n\x1a\n')),
    '.jpg': ('image/jpeg', lambda c: c.startswith(b'\xff\xd8\xff')),
    '.jpeg': ('image/jpeg', lambda c: c.startswith(b'\xff\xd8\xff')),
    '.webp': ('image/webp', lambda c: c.startswith(b'RIFF') and c[8:12] == b'WEBP'),
}


def company_header():
    company = Company.objects.filter(pk=1).first()
    if not company:
        return {
            'name': '',
            'address': '',
            'phone': '',
            'tax_id': '',
            'bank_name': '',
            'bank_account': '',
            'has_logo': False,
            'logo_url': '',
        }
    has_logo = bool(company.logo)
    return {
        'name': company.name or '',
        'address': company.address or '',
        'phone': company.phone or '',
        'tax_id': company.tax_id or '',
        'bank_name': company.bank_name or '',
        'bank_account': company.bank_account or '',
        'has_logo': has_logo,
        'logo_url': '/api/core/company/logo/' if has_logo else '',
    }


def _logo_content_type(content):
    for content_type, check in LOGO_TYPES.values():
        if check(content):
            return content_type
    return 'application/octet-stream'


@api_view(['GET'])
@permission_classes([AllowAny])
def health(request):
    from .version import VERSION

    return Response({'status': 'ok', 'schema': 'lean-erp-v1', 'version': VERSION})


class CompanySerializer(serializers.ModelSerializer):
    has_logo = serializers.SerializerMethodField()
    logo_url = serializers.SerializerMethodField()

    def get_has_logo(self, obj):
        return bool(obj.logo)

    def get_logo_url(self, obj):
        return '/api/core/company/logo/' if obj.logo else ''

    class Meta:
        model = Company
        fields = [
            'id',
            'name',
            'address',
            'phone',
            'tax_id',
            'bank_name',
            'bank_account',
            'has_logo',
            'logo_url',
            'locked_through',
            'period_revision',
        ]
        read_only_fields = ['id', 'has_logo', 'logo_url', 'locked_through', 'period_revision']


class CompanyLogoView(PermissionMixin, APIView):
    """公司 Logo 鉴权读取与管理员上传/清除；只接受 PNG/JPG/WEBP 位图并核对文件头。"""

    read_roles = ALL_ROLES
    write_roles = ADMIN
    parser_classes = [MultiPartParser]

    def get(self, request):
        company = Company.objects.filter(pk=1).first()
        if request.query_params.get('meta') == '1':
            has_logo = bool(company and company.logo)
            return Response({'has_logo': has_logo, 'logo_url': '/api/core/company/logo/' if has_logo else ''})
        if not company or not company.logo:
            raise NotFound('尚未上传公司 Logo。')
        try:
            with company.logo.open('rb') as handle:
                content = handle.read(LOGO_MAX_BYTES + 1)
        except (OSError, ValueError) as exc:
            raise NotFound('公司 Logo 文件暂不可用，请管理员重新上传。') from exc
        response = HttpResponse(content, content_type=_logo_content_type(content))
        response['Cache-Control'] = 'private, max-age=300'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    def post(self, request):
        upload = request.FILES.get('file')
        if upload is None or not hasattr(upload, 'read'):
            raise ValidationError({'file': '请选择 Logo 图片文件（支持 PNG、JPG、WEBP，不超过 2 MB）。'})
        ext = Path(str(upload.name or '').replace('\\', '/')).suffix.lower()
        if ext not in LOGO_TYPES:
            raise ValidationError({'file': '公司 Logo 仅支持 PNG、JPG、JPEG 或 WEBP 格式，不支持 SVG/HTML。'})
        content = upload.read(LOGO_MAX_BYTES + 1)
        if not content or len(content) > LOGO_MAX_BYTES:
            raise ValidationError({'file': 'Logo 图片不能为空且不能超过 2 MB。'})
        _, check = LOGO_TYPES[ext]
        if not check(content):
            raise ValidationError({'file': '文件内容与图片格式不匹配，请重新选择有效的 PNG/JPG/WEBP 图片。'})

        def execute(actor):
            with transaction.atomic():
                company, _ = Company.objects.select_for_update().get_or_create(pk=1)
                old_storage = company.logo.storage if company.logo else None
                old_name = company.logo.name if company.logo else ''
                new_name = f'{uuid.uuid4().hex}{ext}'
                company.logo.save(new_name, ContentFile(content), save=False)
                company.save(update_fields=['logo'])
                AuditLog.objects.create(
                    actor=actor,
                    operation='company.logo.update',
                    resource=f'company:{company.pk}',
                    detail={'size': len(content), 'ext': ext},
                )
                if old_storage and old_name:
                    transaction.on_commit(lambda: old_storage.delete(old_name))
            return {'has_logo': True, 'logo_url': '/api/core/company/logo/'}

        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='company.logo.update',
                payload={'size': len(content), 'ext': ext},
                authorize=lambda actor: require_role(actor, ADMIN),
                execute=execute,
            )
        )

    def delete(self, request):
        def execute(actor):
            with transaction.atomic():
                company = Company.objects.select_for_update().filter(pk=1).first()
                if company and company.logo:
                    old_storage, old_name = company.logo.storage, company.logo.name
                    company.logo = ''
                    company.save(update_fields=['logo'])
                    AuditLog.objects.create(
                        actor=actor,
                        operation='company.logo.delete',
                        resource=f'company:{company.pk}',
                        detail={},
                    )
                    transaction.on_commit(lambda: old_storage.delete(old_name))
            return {'has_logo': False, 'logo_url': ''}

        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='company.logo.delete',
                payload={},
                authorize=lambda actor: require_role(actor, ADMIN),
                execute=execute,
            )
        )


class CompanyView(PermissionMixin, mixins.ListModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    read_roles = ALL_ROLES
    queryset = Company.objects.filter(pk=1).order_by('pk')
    serializer_class = CompanySerializer
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    @action(detail=True, methods=['post'], url_path='period-lock')
    def period_lock(self, request, pk=None):
        from rest_framework.exceptions import ValidationError

        from .periods import configure

        # 公司资料行还没建时，get_object() 只会给一个 404，看不出该去哪里补。
        if not Company.objects.filter(pk=1).exists():
            raise ValidationError('公司资料尚未初始化，请先在设置中完成公司资料后再锁账。')
        self.get_object()
        return Response(configure(request.user, request.headers.get('Idempotency-Key'), request.data))

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)

        def execute(actor):
            # 校验放在回执之后：同一操作标识的重试直接回放首次结果，不再按当时数据重新校验。
            serializer = self.get_serializer(self.get_object(), data=request.data, partial=partial)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            return serializer.data

        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='company.update',
                payload={'company': self.kwargs.get('pk'), 'data': receipt_data(request.data)},
                authorize=lambda actor: require_role(actor, ADMIN),
                execute=execute,
            )
        )

    def perform_update(self, serializer):
        from django.db import transaction

        with transaction.atomic():
            # A company edit opened before setup/period changes must not restore stale state.
            serializer.instance = Company.objects.select_for_update().get(pk=serializer.instance.pk)
            company = serializer.save()
            AuditLog.objects.create(
                actor=self.request.user,
                operation='company.update',
                resource=f'company:{company.pk}',
                detail={'fields': sorted(serializer.validated_data)},
            )


class CodeSerializer(serializers.ModelSerializer):
    class Meta:
        model = CodeRule
        fields = ['id', 'key', 'prefix', 'counter', 'date_format', 'padding', 'reset_cycle', 'period', 'revision']


class CodeView(PermissionMixin, viewsets.ReadOnlyModelViewSet):
    read_roles = ADMIN
    queryset = CodeRule.objects.order_by('id')
    serializer_class = CodeSerializer

    @action(detail=True, methods=['post'])
    def configure(self, request, pk=None):
        from .codes import configure

        return Response(configure(request.user, request.headers.get('Idempotency-Key'), pk, request.data))


def resource_key(resource):
    name, _, pk = resource.partition(':')
    return (name, int(pk)) if pk.isdigit() else None


def resource_codes(rows):
    models = {
        model._meta.model_name: model
        for model in apps.get_app_config('business').get_models()
        if any(field.name == 'code' for field in model._meta.fields)
    }
    wanted = {}
    for row in rows:
        key = resource_key(row.resource)
        if key and key[0] in models:
            wanted.setdefault(key[0], set()).add(key[1])
    return {
        (name, pk): code or ''
        for name, pks in wanted.items()
        for pk, code in models[name].all_objects.filter(pk__in=pks).values_list('pk', 'code')
    }


class AuditSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()
    resource_label = serializers.SerializerMethodField()

    def get_actor_name(self, obj):
        return obj.actor.display_name or obj.actor.username

    def get_resource_label(self, obj):
        # 有业务编号的对象显示编号（如 PO000049），找不到或已彻底删除时留空，前端回退为 resource 原文。
        # 整页按模型各查一次编号，不再每行一条查询。
        root = self.root
        if not hasattr(root, '_resource_codes'):
            rows = root.instance if isinstance(root, serializers.ListSerializer) else [obj]
            root._resource_codes = resource_codes(rows)
        return root._resource_codes.get(resource_key(obj.resource), '')

    class Meta:
        model = AuditLog
        fields = ['id', 'actor', 'actor_name', 'operation', 'resource', 'resource_label', 'detail', 'created_at']


class AuditFilter(django_filters.FilterSet):
    # 按本地日期筛选；created_at__date 在 USE_TZ 下按 Asia/Shanghai 取日期。
    date_from = django_filters.DateFilter(field_name='created_at', lookup_expr='date__gte')
    date_to = django_filters.DateFilter(field_name='created_at', lookup_expr='date__lte')

    class Meta:
        model = AuditLog
        fields = ['actor', 'operation', 'resource']


def _code_models():
    return {
        model._meta.model_name: model
        for model in apps.get_app_config('business').get_models()
        if any(field.name == 'code' for field in model._meta.fields)
    }


def _matching_resources_by_code(term):
    if not term:
        return []
    matched = []
    for name, model in _code_models().items():
        pks = list(model.all_objects.filter(code__icontains=term).values_list('pk', flat=True)[:200])
        matched.extend(f'{name}:{pk}' for pk in pks)
    return matched


def _safe_cell(value):
    text_val = '' if value is None else str(value)
    if text_val and text_val[0] in {'=', '+', '-', '@', '\t', '\r'}:
        return f"'{text_val}"
    return text_val


def _export_audit_table(rows, codes, file_format):
    fmt = str(file_format or 'xlsx').lower()
    if fmt not in {'xlsx', 'csv'}:
        raise ValidationError({'file_format': '仅支持 xlsx 或 csv 格式导出。'})
    headers = ['ID', '时间', '操作人', '操作类型', '对象标识', '业务编号', '明细']
    data_rows = [
        [
            r.pk,
            r.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            r.actor.display_name or r.actor.username,
            r.operation,
            r.resource,
            codes.get(resource_key(r.resource), ''),
            json.dumps(r.detail or {}, ensure_ascii=False),
        ]
        for r in rows
    ]
    if fmt == 'csv':
        buf = io.StringIO()
        buf.write('\ufeff')
        writer = csv.writer(buf)
        writer.writerow(headers)
        for row in data_rows:
            writer.writerow([_safe_cell(v) for v in row])
        resp = HttpResponse(buf.getvalue().encode('utf-8'), content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = 'attachment; filename="audit-logs.csv"'
        return resp
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title='审计日志')
    ws.append(headers)
    for row in data_rows:
        ws.append([_safe_cell(v) for v in row])
    out = io.BytesIO()
    wb.save(out)
    resp = HttpResponse(
        out.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = 'attachment; filename="audit-logs.xlsx"'
    return resp


class AuditView(PermissionMixin, viewsets.ReadOnlyModelViewSet):
    read_roles = ADMIN
    queryset = AuditLog.objects.select_related('actor')
    serializer_class = AuditSerializer
    filterset_class = AuditFilter
    search_fields = ['operation', 'resource', 'actor__username', 'actor__display_name']

    def filter_queryset(self, queryset):
        # 先走 django-filter 过滤，再手工做包含业务编号（如 PO000049）的检索。
        for backend in self.filter_backends:
            if getattr(backend, 'search_param', None) == 'search':
                continue
            queryset = backend().filter_queryset(self.request, queryset, self)
        term = str(self.request.query_params.get('search') or '').strip()
        if term:
            cond = (
                Q(operation__icontains=term)
                | Q(resource__icontains=term)
                | Q(actor__username__icontains=term)
                | Q(actor__display_name__icontains=term)
            )
            matched_resources = _matching_resources_by_code(term)
            if matched_resources:
                cond |= Q(resource__in=matched_resources)
            queryset = queryset.filter(cond)
        return queryset

    @action(detail=False, methods=['get'])
    def export(self, request):
        rows = list(self.filter_queryset(self.get_queryset())[:5000])
        codes = resource_codes(rows)
        return _export_audit_table(rows, codes, request.query_params.get('file_format', 'xlsx'))


SENSITIVE_DETAIL_KEYS = ('amount', 'price', 'cost', 'salary', 'pay', 'tax', 'money', 'budget', 'value', 'credit')


def _can_read_resource(user, model_name, pk):
    if has_role(user, ADMIN):
        return True
    try:
        biz = apps.get_app_config('business')
        model = biz.get_model(model_name)
    except LookupError:
        return False
    Project = biz.get_model('Project')
    if model_name == 'project':
        return has_role(user, OPERATION_ROLES) and projects_for(user, Project.objects.filter(pk=pk)).exists()
    if model_name == 'salesorder':
        return has_role(user, SALES_READERS) and sales_for(user, model.objects.filter(pk=pk)).exists()
    if model_name == 'purchaseorder':
        return (
            has_role(user, PURCHASE_READERS)
            and model.objects.filter(
                pk=pk, project__in=projects_for(user, Project.objects.all(), PURCHASE_READERS)
            ).exists()
        )
    if model_name in {'task', 'delivery', 'bomline'}:
        return (
            has_role(user, OPERATION_ROLES)
            and model.objects.filter(pk=pk, project__in=projects_for(user, Project.objects.all())).exists()
        )
    if model_name == 'entry':
        return (
            has_role(user, MONEY_READERS)
            and model.objects.filter(
                pk=pk, project__in=projects_for(user, Project.objects.all(), MONEY_READERS)
            ).exists()
        )
    if model_name == 'reconciliation':
        return (
            has_role(user, FINANCE | MANAGERS)
            and model.objects.filter(pk=pk, entry__project__in=projects_for(user, Project.objects.all())).exists()
        )
    if model_name in {'bankrecord', 'invoice', 'companyexpense'}:
        return has_role(user, FINANCE)
    if model_name in {'stock', 'stockmove', 'issueslip', 'stocktakebatch'}:
        return has_role(user, PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS)
    if model_name in {'item', 'partner'}:
        return has_role(user, OPERATION_ROLES | {'sales_manager'})
    if model_name == 'expenseclaim':
        obj = model.objects.filter(pk=pk).first()
        return bool(obj and (obj.applicant_id == user.pk or has_role(user, FINANCE | MANAGERS)))
    if model_name == 'hrrequest':
        obj = model.objects.filter(pk=pk).first()
        return bool(obj and (obj.applicant_id == user.pk or has_role(user, HR_APPROVERS)))
    return False


def _sanitize_detail(detail, can_see_money):
    if not isinstance(detail, dict) or can_see_money:
        return detail or {}
    return {k: v for k, v in detail.items() if not any(word in k.lower() for word in SENSITIVE_DETAIL_KEYS)}


class AuditTimelineView(PermissionMixin, APIView):
    """单据审批与变更时间线：严格按目标对象的岗位与项目数据范围鉴权，金额敏感字段按岗位脱敏。"""

    read_roles = ALL_ROLES
    write_roles = ADMIN

    def get(self, request):
        resource = str(request.query_params.get('resource') or '').strip()
        parsed = resource_key(resource)
        if not parsed:
            raise ValidationError({'resource': '请提供有效的对象标识（例如 purchaseorder:12）。'})
        model_name, pk = parsed
        if not _can_read_resource(request.user, model_name, pk):
            raise PermissionDenied('无权查看该单据的操作时间线。')
        can_money = has_role(request.user, MONEY_READERS)
        logs = list(
            AuditLog.objects.filter(resource=resource).select_related('actor').order_by('-created_at', '-id')[:50]
        )
        return Response(
            {
                'resource': resource,
                'count': len(logs),
                'results': [
                    {
                        'id': log.pk,
                        'actor_name': log.actor.display_name or log.actor.username,
                        'operation': log.operation,
                        'detail': _sanitize_detail(log.detail, can_money),
                        'created_at': log.created_at,
                    }
                    for log in logs
                ],
            }
        )


BACKUP_EXTENSIONS = {'.sql', '.dump', '.gz', '.tar', '.tgz', '.zip', '.json', '.bak'}


class BackupStatusView(PermissionMixin, APIView):
    """管理员只读备份状态面板：展示数据库/升级备份目录与清空前快照文件状态。"""

    read_roles = ADMIN
    write_roles = ADMIN

    def get(self, request):
        candidates = [Path(settings.MEDIA_ROOT) / 'backups']
        env_dir = os.environ.get('LEAN_BACKUP_DIR', '').strip()
        if env_dir:
            candidates.append(Path(env_dir))
        seen_dirs = []
        files = []
        for directory in candidates:
            resolved = str(directory.resolve()) if directory.exists() else str(directory)
            if resolved in seen_dirs:
                continue
            seen_dirs.append(resolved)
            if not directory.is_dir():
                continue
            try:
                for item in directory.iterdir():
                    if not item.is_file():
                        continue
                    if item.suffix.lower() not in BACKUP_EXTENSIONS and not item.name.endswith('.tar.gz'):
                        continue
                    stat = item.stat()
                    kind = 'pre_purge' if item.name.startswith('pre-purge-') else 'backup'
                    files.append(
                        {
                            'name': item.name,
                            'directory': resolved,
                            'kind': kind,
                            'kind_label': '清空前快照' if kind == 'pre_purge' else '系统/数据库备份',
                            'size_bytes': stat.st_size,
                            'modified_at': datetime.fromtimestamp(stat.st_mtime, tz=dt_timezone.utc).isoformat(),
                        }
                    )
            except OSError:
                continue
        files.sort(key=lambda f: f['modified_at'], reverse=True)
        total_bytes = sum(f['size_bytes'] for f in files)
        upgrade_backups = [
            {
                'id': job.pk,
                'target_version': job.target,
                'status': job.status,
                'backup_path': job.backup,
                'created_at': job.created_at,
            }
            for job in UpgradeJob.objects.exclude(backup='').order_by('-id')[:10]
        ]
        return Response(
            {
                'backup_dirs': seen_dirs,
                'file_count': len(files),
                'total_bytes': total_bytes,
                'latest_at': files[0]['modified_at'] if files else None,
                'files': files[:50],
                'upgrade_backups': upgrade_backups,
            }
        )
