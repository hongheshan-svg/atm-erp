from django.db.models import Exists, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce, TruncDate
from django_filters import rest_framework as filters
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import Company
from apps.core.permissions import (
    ENGINEERS,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    WAREHOUSE,
    PermissionMixin,
    require_project,
    require_role,
)
from apps.core.views import company_header

from ..models import (
    IssueSlip,
    Stock,
    StockMove,
    StockReversal,
)
from ..serializers import (
    IssueSlipDetailSerializer,
    IssueSlipSerializer,
    MoveSerializer,
    StockSerializer,
)
from ..services import document_reversal, inventory, outsourcing, procurement_rules, scan_ops, warehouse_ops
from ..services.common import live_receipts
from ..services.stock_summary import with_issued_on
from .common import ImportableMixin, ReadView, key

# 每个库位行最近一次采购合格入库的日期（历史流水无实际收货日时按登记当天），列表一条子查询带出。
LAST_RECEIPT = (
    live_receipts(StockMove.objects.filter(stock=OuterRef('pk')))
    .annotate(day=Coalesce('received_date', TruncDate('created_at')))
    .order_by('-day', '-id')
    .values('day')[:1]
)


class StockView(ImportableMixin, ReadView):
    # 开放给机械/电气工程师与生产主管只读查现存与呆滞料，避免画图/装配重复下单；库存成本金额仍由 StockSerializer 按 can_read_stock_value 屏蔽。
    read_roles = PURCHASE_READERS | ENGINEERS | PRODUCTION_MANAGERS
    queryset = Stock.objects.select_related('item').annotate(last_received_date=Subquery(LAST_RECEIPT))
    serializer_class = StockSerializer
    # 库位和品牌按关键词匹配；精确匹配要求把完整值输对，实际用起来只会得到空列表。
    # id__in：库存页勾选批量领料时一次重读所选库存行的当前数量。
    filterset_fields = {
        'id': ['in'],
        'item': ['exact'],
        'location': ['exact', 'icontains'],
        'item__brand': ['exact', 'icontains'],
        'item__part_type': ['exact'],
    }
    search_fields = ['item__code', 'item__name', 'item__specification', 'item__brand']
    sortable = {
        'item_code': 'item__code',
        'item_name': 'item__name',
        'specification': 'item__specification',
        'brand': 'item__brand',
        'location': 'location',
        'quantity': 'quantity',
        'last_received_date': 'last_received_date',
    }

    @action(detail=False, methods=['get'])
    def locations(self, request):
        """已使用的库位，供收货和期初选择，避免同一库位手工录成多种写法。"""
        return Response(sorted(set(Stock.objects.values_list('location', flat=True))))

    @action(detail=False, methods=['post'])
    def opening(self, request):
        return Response(inventory.opening(request.user, key(request), request.data))

    @action(detail=False, methods=['post'])
    def register(self, request):
        """从 BOM 行登记库房已有、系统未录的实物库存。"""
        return Response(inventory.register(request.user, key(request), request.data))

    @action(detail=False, methods=['post'])
    def issue(self, request):
        return Response(inventory.issue(request.user, key(request), request.data))

    @action(detail=False, methods=['get', 'post'], url_path='bom-issue')
    def bom_issue(self, request):
        """按项目 BOM 批量领料：GET 列出本项目未领完且有库存的物料与预填数量，POST 一次出库多行。"""
        if request.method == 'POST':
            return Response(inventory.issue_batch(request.user, key(request), request.data))
        from django.shortcuts import get_object_or_404

        from ..models import Project
        from ..services.common import identity

        require_role(request.user, WAREHOUSE)
        project = get_object_or_404(Project.objects, pk=identity(request.query_params.get('project'), 'project'))
        require_project(request.user, project, WAREHOUSE)
        return Response(inventory.bom_issue_lines(project))

    @action(detail=False, methods=['get'])
    def stale(self, request):
        """呆滞料复用池（默认 90 天无出入库记录，金额按库存金额权限自动屏蔽）。"""
        return Response(inventory.stale_stocks(request.user, request.query_params))

    @action(detail=False, methods=['get'], url_path='low-stock')
    def low_stock(self, request):
        """标准件安全库存低库存预警池。"""
        return Response(inventory.low_stocks(request.user, request.query_params))

    @action(detail=False, methods=['post'], url_path='return-batch')
    def return_batch(self, request):
        """同一项目多条领料余料一次原子退料，可选退回目标库位。"""
        return Response(inventory.return_batch(request.user, key(request), request.data))

    @action(detail=False, methods=['post'], url_path='outsource-issue')
    def outsource_issue(self, request):
        """通用委外发料（喷涂、电镀、热处理、外协机加等）。"""
        return Response(outsourcing.issue(request.user, key(request), request.data), status=201)

    @action(detail=False, methods=['post'], url_path='outsource-return')
    def outsource_return(self, request):
        """通用委外回料入库（按原委外成本比例回冲）。"""
        return Response(outsourcing.return_material(request.user, key(request), request.data), status=201)

    @action(detail=False, methods=['get'], url_path='outsource-balance')
    def outsource_balance(self, request):
        """外协厂商代管物料结存余额。"""
        return Response(outsourcing.balance(request.user, request.query_params))

    @action(detail=False, methods=['get'], url_path='scan-resolve')
    def scan_resolve(self, request):
        """扫码作业台统一解析接口：支持系统二维码、物料/图号、采购单号、项目号与库位。"""
        return Response(scan_ops.resolve_scan(request.user, request.query_params.get('code', '')))

    @action(detail=False, methods=['post'])
    def transfer(self, request):
        """同物料库位间调拨（保持加权平均成本与全仓总量不变）。"""
        return Response(warehouse_ops.transfer(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'])
    def count(self, request, pk=None):
        return Response(inventory.count(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def release(self, request, pk=None):
        """长周期件批准挪用：采购经理或经理给项目批准挪用额度，仓管凭额度领用。"""
        return Response(
            procurement_rules.grant_release(request.user, key(request), self.get_object().pk, request.data), status=201
        )


class StocktakeListView(PermissionMixin, APIView):
    read_roles = warehouse_ops.STOCKTAKE_READERS
    write_roles = WAREHOUSE

    def get(self, request):
        return Response(warehouse_ops.list_stocktakes(request.user, request.query_params))

    def post(self, request):
        return Response(warehouse_ops.create_stocktake(request.user, key(request), request.data), status=201)


class StocktakeDetailView(PermissionMixin, APIView):
    read_roles = warehouse_ops.STOCKTAKE_READERS
    write_roles = WAREHOUSE

    def get(self, request, batch_id):
        return Response(warehouse_ops.stocktake_detail(request.user, batch_id))


class StocktakeSubmitView(PermissionMixin, APIView):
    read_roles = write_roles = WAREHOUSE

    def post(self, request, batch_id):
        return Response(warehouse_ops.submit_stocktake(request.user, key(request), batch_id, request.data))


class StocktakeApproveView(PermissionMixin, APIView):
    read_roles = write_roles = warehouse_ops.STOCKTAKE_APPROVERS

    def post(self, request, batch_id):
        return Response(warehouse_ops.approve_stocktake(request.user, key(request), batch_id, request.data))


class StocktakeCancelView(PermissionMixin, APIView):
    read_roles = write_roles = WAREHOUSE

    def post(self, request, batch_id):
        return Response(warehouse_ops.cancel_stocktake(request.user, key(request), batch_id, request.data))


class MoveFilter(filters.FilterSet):
    # 按业务日期筛选：补录的按填写的日期，其余按登记当天（本地日期）。
    date_from = filters.DateFilter(field_name='day', lookup_expr='gte')
    date_to = filters.DateFilter(field_name='day', lookup_expr='lte')

    class Meta:
        model = StockMove
        fields = ['project', 'partner', 'stock', 'kind', 'slip']


class MoveView(ImportableMixin, ReadView):
    read_roles = PURCHASE_READERS
    # reversed：采购收货已冲回，或领料单已整单冲回，前端不再提供「采购退货」「退料」。
    queryset = StockMove.objects.select_related(
        'stock__item', 'project', 'partner', 'purchase_line__purchase', 'slip', 'created_by'
    ).annotate(
        day=Coalesce('received_date', TruncDate('created_at')),
        reversed=Exists(StockMove.objects.filter(source=OuterRef('pk'), kind='receipt_reversal'))
        | Exists(StockMove.objects.filter(undoes=OuterRef('pk')))
        | (Q(kind='issue') & Exists(StockReversal.objects.filter(slip=OuterRef('slip')))),
    )
    serializer_class = MoveSerializer
    filterset_class = MoveFilter
    search_fields = [
        'stock__item__code',
        'stock__item__name',
        'stock__item__drawing_number',
        'project__code',
        'project__name',
        'partner__name',
        'slip__code',
        'reason',
        'remark',
    ]

    @action(detail=True, methods=['post'], url_path='return-material')
    def return_material(self, request, pk=None):
        return Response(inventory.return_material(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='return-purchase')
    def return_purchase(self, request, pk=None):
        return Response(inventory.return_purchase(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='undo-return-purchase')
    def undo_return_purchase(self, request, pk=None):
        return Response(inventory.undo_return_purchase(request.user, key(request), self.get_object().pk, request.data))


class IssueSlipFilter(filters.FilterSet):
    # 按领料日期筛选：补录的按填写的日期，其余按登记当天（本地日期）。
    date_from = filters.DateFilter(field_name='issued_on', lookup_expr='gte')
    date_to = filters.DateFilter(field_name='issued_on', lookup_expr='lte')

    class Meta:
        model = IssueSlip
        fields = ['project', 'task']


class IssueSlipView(ReadView):
    """领料单：读取范围与库存流水相同（采购、仓库、财务等岗位；按项目范围过滤）；填错时整单反审或红冲。"""

    read_roles = PURCHASE_READERS
    write_roles = document_reversal.ROLES
    queryset = (
        with_issued_on(IssueSlip.objects)
        .select_related('project', 'task', 'created_by', 'reversal__created_by', 'replaces', 'replacement')
        .prefetch_related(Prefetch('moves', queryset=StockMove.objects.select_related('stock__item').order_by('pk')))
    )
    serializer_class = IssueSlipSerializer
    filterset_class = IssueSlipFilter
    search_fields = [
        'code',
        'recipient',
        'project__code',
        'project__name',
        'moves__stock__item__code',
        'moves__stock__item__name',
    ]
    sortable = {'code': 'code', 'project_name': 'project__name', 'issued_on': 'issued_on', 'recipient': 'recipient'}

    def get_serializer_class(self):
        return IssueSlipDetailSerializer if self.action == 'retrieve' else IssueSlipSerializer

    @action(detail=True, methods=['get'], url_path='reverse-check')
    def reverse_check(self, request, pk=None):
        return Response(document_reversal.check_slip(request.user, self.get_object()))

    @action(detail=True, methods=['post'])
    def reverse(self, request, pk=None):
        return Response(document_reversal.reverse_slip(request.user, key(request), self.get_object().pk, request.data))

    def retrieve(self, request, *args, **kwargs):
        data = self.get_serializer(self.get_object()).data
        # 打印抬头用公司名称与 Logo；未完成公司资料时留空。
        header = company_header()
        data['company_name'] = (
            header['name'] or Company.objects.filter(pk=1).values_list('name', flat=True).first() or ''
        )
        data['company'] = header
        return Response(data)
