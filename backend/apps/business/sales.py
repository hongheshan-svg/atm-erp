from django.db.models import DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.core import ai
from apps.core.permissions import (
    SALES,
    SALES_ADMINS,
    SALES_READERS,
    has_role,
    project_read_allowed,
    require_role,
    sales_for,
)
from apps.core.views import company_header

from .api.common import ImportableMixin, ImportThrottle, ReadView, key
from .models import Project, SalesOrder
from .serializers import PersonNameField
from .services import (
    amendments,
    contract_reading,
    customer_reconciliation,
    finance,
    progress,
    requirement_reading,
    sales,
    similar_projects,
)

# 签约时合同额、原签约额均取自报价，三者都等于项目合同金额，按项目金额范围一起隐藏。
SALE_AMOUNTS = (
    'quote_amount',
    'contract_amount',
    'original_contract_amount',
    'estimate_materials',
    'estimate_labor',
    'estimate_expenses',
    'estimate_total',
    'estimated_margin',
    'estimate_bom',
)


def sale_amounts_visible(request, sale):
    """未签约（未关联项目）与本人负责的销售照常可见；关联项目后按该项目的金额读取范围（同项目合同额）。"""
    return (
        sale.project_id is None or sale.manager_id == request.user.pk or project_read_allowed(request, sale.project_id)
    )


class SalesSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    manager_name = PersonNameField(source='manager')
    project_code = serializers.CharField(source='project.code', read_only=True, default=None)
    pending_project = serializers.IntegerField(source='pending_project.pk', read_only=True, default=None)
    pending_project_code = serializers.CharField(source='pending_project.code', read_only=True, default=None)
    project_status = serializers.CharField(source='project.status', read_only=True, default=None)
    amounts_visible = serializers.SerializerMethodField()
    can_transfer = serializers.SerializerMethodField()
    can_unsign = serializers.SerializerMethodField()
    can_correct = serializers.SerializerMethodField()
    can_delay = serializers.SerializerMethodField()
    can_upload_documents = serializers.SerializerMethodField()
    estimate_total = serializers.SerializerMethodField()
    estimated_margin = serializers.SerializerMethodField()
    estimated_by_name = PersonNameField(source='estimated_by')

    def get_estimate_total(self, sale):
        total = sales.estimate_total(sale)
        return None if total is None else f'{total:.2f}'

    def get_estimated_margin(self, sale):
        """报价测算毛利率（%），按报价金额计；未测算或未报价为空。"""
        margin = sales.estimated_margin(sale)
        return None if margin is None else f'{margin:.1f}'

    class Meta:
        model = SalesOrder
        fields = [
            'id',
            'code',
            'name',
            'customer',
            'customer_name',
            'manager',
            'manager_name',
            'project',
            'project_code',
            'project_status',
            'pending_project',
            'pending_project_code',
            'status',
            'requirements',
            'due_date',
            'equipment_quantity',
            'warranty_months',
            'quote_amount',
            'contract_amount',
            'original_contract_amount',
            'contract_date',
            'contract_number',
            'estimate_materials',
            'estimate_labor',
            'estimate_expenses',
            'estimate_total',
            'estimated_margin',
            'estimate_bom',
            'estimated_by_name',
            'created_at',
            'updated_at',
            'amounts_visible',
            'can_transfer',
            'can_unsign',
            'can_correct',
            'can_delay',
            'can_upload_documents',
        ]

    def get_amounts_visible(self, sale):
        return sale_amounts_visible(self.context['request'], sale)

    def get_can_transfer(self, sale):
        return sale.status == 'signed' and sales.may_transfer(self.context['request'].user, sale)

    def get_can_correct(self, sale):
        return (
            sale.status == 'signed'
            and sale.project_id is not None
            and sale.project.status in sales.CORRECTABLE_PROJECT
            and project_read_allowed(self.context['request'], sale.project_id, SALES_ADMINS)
        )

    def get_can_delay(self, sale):
        user = self.context['request'].user
        if sale.status != 'signed' or sale.project_id is None or sale.project.status not in {'active', 'delivering'}:
            return False
        if has_role(user, {'sales_manager'}) and sale.manager_id == user.pk:
            return True
        return project_read_allowed(self.context['request'], sale.project_id, SALES_ADMINS)

    def get_can_unsign(self, sale):
        # 只按岗位和项目状态预判是否显示按钮；收款、发票、发货等拦截在提交时逐条说明。
        return (
            sale.status == 'signed'
            and sale.project_id is not None
            and sale.project.status == 'active'
            and project_read_allowed(self.context['request'], sale.project_id, SALES_ADMINS)
        )

    def get_can_upload_documents(self, sale):
        request = self.context['request']
        user = request.user
        if sale.status == 'cancelled' or not has_role(user, SALES):
            return False
        if not has_role(user, SALES_ADMINS) and sale.manager_id != user.pk:
            return False
        if sale.project_id is not None and sale.manager_id != user.pk:
            return project_read_allowed(request, sale.project_id, SALES_ADMINS)
        return True

    def to_representation(self, instance):
        result = super().to_representation(instance)
        if not result['amounts_visible']:
            for field in SALE_AMOUNTS:
                result.pop(field, None)
        return result


class SalesView(ImportableMixin, ReadView):
    queryset = SalesOrder.objects.select_related('customer', 'manager', 'project', 'estimated_by', 'pending_project')
    serializer_class = SalesSerializer
    read_roles = SALES_READERS
    write_roles = SALES
    search_fields = ['code', 'name', 'customer__name', 'contract_number']
    sortable = {
        'code': 'code',
        'name': 'name',
        'customer_name': 'customer__name',
        'status': 'status',
        'created_at': 'created_at',
    }
    filterset_fields = ['status', 'customer', 'manager', 'project']

    def get_queryset(self):
        return sales_for(self.request.user, super().get_queryset())

    @action(
        detail=False,
        methods=['get', 'post'],
        url_path='read-contract',
        parser_classes=[MultiPartParser],
        throttle_classes=[ImportThrottle],
    )
    def read_contract(self, request):
        """识别签署的合同，返回对应的销售单和建议的收款节点；不写入，仍由销售在签约表单里确认。"""
        if request.method == 'GET':
            return Response(ai.status())
        return Response(contract_reading.read_contract(request.user, request.FILES.get('file')))

    @action(
        detail=True,
        methods=['get', 'post'],
        url_path='read-requirements',
        parser_classes=[JSONParser, MultiPartParser],
        throttle_classes=[ImportThrottle],
    )
    def read_requirements(self, request, pk=None):
        """整理客户技术要求；不写入，确认后仍走编辑销售或修改需求说明。"""
        require_role(request.user, SALES)
        sale = self.get_object()
        if request.method == 'GET':
            requirement_reading.check_sale(request.user, sale)
            return Response(ai.status())
        return Response(requirement_reading.read(request.user, sale, request.data, request.FILES.get('file')))

    @action(detail=True, methods=['get'], url_path='similar-projects')
    def similar_projects_view(self, request, pk=None):
        require_role(request.user, SALES)
        sale = self.get_object()
        requirement_reading.check_sale(request.user, sale)
        return Response(similar_projects.search(request.user, sale, request.query_params.get('keywords')))

    @action(detail=False, methods=['get'], url_path='customer-reconciliation')
    def customer_reconciliation_view(self, request):
        file_format = request.query_params.get('file_format')
        if file_format:
            return customer_reconciliation.export(request.user, request.query_params, file_format)
        return Response(customer_reconciliation.listing(request.user, request.query_params))

    def _presale_choices(self, request, pk):
        # 搜索词只过滤候选项目，不参与销售单本身的查找。
        sale = get_object_or_404(self.get_queryset(), pk=pk)
        projects = sales.presale_candidates(request.user, sale)
        if sale.project_id or sale.status != 'quoted':
            return projects.none()
        return projects.order_by('-pk').values('id', 'code', 'name')

    @action(detail=True, methods=['get'], url_path='presale-projects')
    def presale_projects(self, request, pk=None):
        projects = self._presale_choices(request, pk)
        if term := request.query_params.get('search', '').strip():
            projects = projects.filter(Q(code__icontains=term) | Q(name__icontains=term))
        return self.get_paginated_response(self.paginate_queryset(projects))

    @action(detail=True, methods=['get'], url_path=r'presale-projects/(?P<project_id>[0-9]+)')
    def presale_project(self, request, pk=None, project_id=None):
        return Response(get_object_or_404(self._presale_choices(request, pk), pk=project_id))

    @action(detail=True, methods=['get'], url_path='quote-print')
    def quote_print(self, request, pk=None):
        """A4 客户正式报价单打印数据：含公司抬头/Logo、客户信息、需求与报价口径。"""
        sale = self.get_object()
        data = SalesSerializer(sale, context=self.get_serializer_context()).data
        return Response(
            {
                'company': company_header(),
                'sale': data,
                'customer': {
                    'id': sale.customer_id,
                    'code': sale.customer.code,
                    'name': sale.customer.name,
                    'contact': sale.customer.contact,
                    'phone': sale.customer.phone,
                    'address': sale.customer.address,
                    'tax_id': sale.customer.tax_id,
                },
            }
        )

    @action(detail=True, methods=['get'])
    def progress(self, request, pk=None):
        sale = self.get_object()
        if not sale.project_id:
            return Response({'project_status': None, 'deliveries': [], 'receivables': [], 'amounts_visible': True})
        # 无该项目金额权限时整体不返回应收节点：标题、到期日和结清状态同样会透露合同款安排与回款进度。
        visible = sale_amounts_visible(request, sale)
        # 净收款随款项一次汇总，finance.paid/balance 直接取注解，不再逐个应收节点各查一次流水。
        receivables = sale.project.entries.filter(kind='receivable').annotate(
            net_paid=Coalesce(
                Sum('payments__amount'), Value(finance.ZERO), output_field=DecimalField(max_digits=18, decimal_places=2)
            )
        )
        return Response(
            {
                'progress_project': sale.project_id
                if progress.readable_projects(request.user, Project.objects.filter(pk=sale.project_id)).exists()
                else None,
                'project_status': sale.project.status,
                'deliveries': list(sale.project.deliveries.values('code', 'quantity', 'shipped_date', 'accepted_date')),
                'receivables': [
                    {
                        'title': entry.title,
                        'due_date': entry.due_date,
                        'trigger_label': entry.get_trigger_display() if entry.trigger else '',
                        'trigger_days': entry.trigger_days,
                        'awaiting_trigger': entry.awaiting_trigger,
                        'amount': str(entry.amount),
                        'credit_amount': str(entry.credit_amount),
                        'paid': f'{finance.paid(entry):.2f}',
                        'balance': f'{finance.balance(entry):.2f}',
                    }
                    for entry in (receivables if visible else [])
                ],
                'amounts_visible': visible,
            }
        )

    def create(self, request):
        return Response(sales.create(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'])
    def quote(self, request, pk=None):
        return Response(sales.quote(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def edit(self, request, pk=None):
        return Response(sales.edit(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def sign(self, request, pk=None):
        return Response(sales.sign(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get', 'post'])
    def delay(self, request, pk=None):
        from .services import schedules

        if request.method == 'GET':
            return Response(schedules.history(request.user, self.get_object().pk))
        return Response(schedules.delay(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get', 'post'])
    def correct(self, request, pk=None):
        if request.method == 'GET':
            return Response(sales.correction(request.user, self.get_object().pk))
        return Response(sales.correct(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def unsign(self, request, pk=None):
        return Response(sales.unsign(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return Response(sales.cancel(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def transfer(self, request, pk=None):
        return Response(sales.transfer(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def amend(self, request, pk=None):
        return Response(amendments.amend(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def info(self, request, pk=None):
        return Response(sales.info(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'], url_path='change-history')
    def change_history(self, request, pk=None):
        from .services import sale_history

        sale = self.get_object()
        return Response(sale_history.history(sale, money=sale_amounts_visible(request, sale)))

    @action(detail=True, methods=['get'])
    def flow(self, request, pk=None):
        from .services import doc_flow

        sale = self.get_object()
        return Response(doc_flow.sale_flow(request.user, sale, amounts_visible=sale_amounts_visible(request, sale)))

    @action(detail=True, methods=['get'], url_path='amendments')
    def amendment_history(self, request, pk=None):
        sale = self.get_object()
        records = list(
            sale.amendments.order_by('pk').values(
                'id', 'date', 'reason', 'before', 'after', 'document', 'document__original_name', 'created_by'
            )
        )
        if not sale_amounts_visible(request, sale):
            # 补充协议金额与协议合同附件随项目合同额一起隐藏，设备数量、质保月数等非金额变更仍可追溯。
            for record in records:
                for side in ('before', 'after'):
                    record[side] = {name: value for name, value in record[side].items() if name != 'amount'}
                record['document'] = record['document__original_name'] = None
        return Response(records)
