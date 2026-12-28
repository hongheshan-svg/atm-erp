from django.db.models import Count, Q
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.core.permissions import ALL_ROLES, BUSINESS_HR_APPROVERS

from ..models import HRRequest
from ..services import hr
from .common import ReadView, key


class HRRequestSerializer(serializers.ModelSerializer):
    applicant_name = serializers.SerializerMethodField()
    approver_name = serializers.SerializerMethodField()
    decided_by_name = serializers.SerializerMethodField()
    returned_by_name = serializers.SerializerMethodField()
    cancelled_by_name = serializers.SerializerMethodField()
    project_code = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()
    category_label = serializers.CharField(source='get_category_display', read_only=True)
    leave_type_label = serializers.CharField(source='get_leave_type_display', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    transport_label = serializers.CharField(source='get_transport_display', read_only=True)
    effective_days = serializers.SerializerMethodField()
    effective_hours = serializers.SerializerMethodField()
    effective_end_date = serializers.SerializerMethodField()
    effective_end_half = serializers.SerializerMethodField()
    document_count = serializers.SerializerMethodField()

    def get_applicant_name(self, obj):
        return hr.person_label(obj.applicant)

    def get_approver_name(self, obj):
        return hr.person_label(obj.approver)

    def get_decided_by_name(self, obj):
        return hr.person_label(obj.decided_by)

    def get_returned_by_name(self, obj):
        return hr.person_label(obj.returned_by)

    def get_cancelled_by_name(self, obj):
        return hr.person_label(obj.cancelled_by)

    def get_project_code(self, obj):
        return obj.project.code if obj.project_id else ''

    def get_project_name(self, obj):
        return obj.project.name if obj.project_id else ''

    def get_effective_days(self, obj):
        return f'{hr.effective_days(obj):.1f}'

    def get_effective_hours(self, obj):
        return f'{hr.effective_hours(obj):.1f}'

    def get_effective_end_date(self, obj):
        end_date, _ = hr.effective_end(obj)
        return str(end_date)

    def get_effective_end_half(self, obj):
        _, end_half = hr.effective_end(obj)
        return end_half

    def get_document_count(self, obj):
        if hasattr(obj, 'doc_count'):
            return obj.doc_count
        return obj.documents.count()

    class Meta:
        model = HRRequest
        fields = [
            'id',
            'code',
            'category',
            'category_label',
            'leave_type',
            'leave_type_label',
            'status',
            'status_label',
            'applicant',
            'applicant_name',
            'approver',
            'approver_name',
            'project',
            'project_code',
            'project_name',
            'start_date',
            'start_half',
            'end_date',
            'end_half',
            'duration_days',
            'duration_hours',
            'effective_days',
            'effective_hours',
            'effective_end_date',
            'effective_end_half',
            'destination',
            'transport',
            'transport_label',
            'estimated_cost',
            'reason',
            'handover_note',
            'submitted_at',
            'decided_by',
            'decided_by_name',
            'decided_at',
            'decision_note',
            'returned_early',
            'actual_end_date',
            'actual_end_half',
            'actual_days',
            'actual_hours',
            'return_note',
            'returned_by',
            'returned_by_name',
            'returned_at',
            'cancel_reason',
            'cancelled_by',
            'cancelled_by_name',
            'cancelled_at',
            'document_count',
            'created_at',
            'updated_at',
        ]

    def to_representation(self, obj):
        result = super().to_representation(obj)
        user = self.context['request'].user
        result['can_edit'] = obj.applicant_id == user.pk and obj.status in {
            HRRequest.Status.DRAFT,
            HRRequest.Status.REJECTED,
        }
        result['can_submit'] = result['can_edit']
        result['can_withdraw'] = obj.applicant_id == user.pk and obj.status == HRRequest.Status.PENDING
        result['can_approve'] = hr.can_approve_request(user, obj)
        result['can_reject'] = result['can_approve']
        result['self_requested'] = obj.applicant_id == user.pk
        result['can_return_early'] = hr.can_return_early(user, obj)
        result['can_cancel'] = hr.can_cancel_request(user, obj)
        result['can_send_back'] = hr.can_send_back(user, obj)
        result['can_upload_documents'] = hr.can_upload_documents(user, obj)
        result['can_log_expense'] = hr.can_log_expense(user, obj)
        return result


class HRRequestView(ReadView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES
    queryset = (
        HRRequest.objects.select_related(
            'applicant', 'approver', 'project', 'decided_by', 'returned_by', 'cancelled_by'
        )
        .annotate(doc_count=Count('documents', filter=Q(documents__is_deleted=False)))
        .order_by('-id')
    )
    serializer_class = HRRequestSerializer
    filterset_fields = ['category', 'leave_type', 'status', 'applicant', 'approver', 'project']
    search_fields = [
        'code',
        'applicant__display_name',
        'applicant__username',
        'destination',
        'reason',
        'project__code',
        'project__name',
    ]

    def get_permissions(self):
        if self.action in {'approve', 'reject'}:
            self.write_roles = BUSINESS_HR_APPROVERS
        else:
            self.write_roles = ALL_ROLES
        return super().get_permissions()

    def get_queryset(self):
        queryset = hr.visible_requests(self.request.user, super().get_queryset())
        scope = self.request.query_params.get('scope', '')
        if scope:
            if scope not in {'mine', 'to_approve', 'all'}:
                raise ValidationError({'scope': '无效的查询视图范围。'})
            if scope == 'mine':
                queryset = queryset.filter(applicant=self.request.user)
            elif scope == 'to_approve':
                queryset = hr.pending_approvals_for(self.request.user, queryset)
        month = self.request.query_params.get('month', '')
        if month:
            _, month_start, month_end = hr._parse_month(month)
            queryset = queryset.filter(start_date__lte=month_end, end_date__gte=month_start)
        return queryset

    def list(self, request, *args, **kwargs):
        file_format = request.query_params.get('file_format')
        if file_format:
            queryset = self.filter_queryset(self.get_queryset())
            return hr.export_requests(queryset, file_format)
        return super().list(request, *args, **kwargs)

    def create(self, request):
        return Response(hr.create_request(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'])
    def edit(self, request, pk=None):
        return Response(hr.edit_request(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        return Response(hr.submit_request(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def withdraw(self, request, pk=None):
        return Response(hr.withdraw_request(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        return Response(hr.decide_request(request.user, key(request), self.get_object().pk, request.data, approve=True))

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        return Response(
            hr.decide_request(request.user, key(request), self.get_object().pk, request.data, approve=False)
        )

    @action(detail=True, methods=['post'], url_path='return-early')
    def return_early(self, request, pk=None):
        return Response(hr.return_early(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='send-back')
    def send_back(self, request, pk=None):
        return Response(hr.send_back_request(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return Response(hr.cancel_request(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=False, methods=['get'])
    def approvers(self, request):
        return Response(hr.eligible_approvers(request.user))

    @action(detail=False, methods=['get'], url_path='monthly-summary')
    def monthly_summary(self, request):
        file_format = request.query_params.get('file_format')
        if file_format:
            return hr.export_monthly_summary(request.user, request.query_params, file_format)
        return Response(hr.monthly_summary(request.user, request.query_params))
