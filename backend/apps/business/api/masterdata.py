from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import ai
from apps.core.permissions import (
    BUSINESS_FINANCE,
    CUSTOMER_READERS,
    ITEM_WRITERS,
    PARTNER_WRITERS,
    PURCHASE_MONEY_READERS,
    PURCHASERS,
    SUPPLIER_READERS,
    PermissionMixin,
    partners_for,
    require_role,
)

from ..models import (
    Item,
    Partner,
)
from ..serializers import (
    ItemSerializer,
    PartnerSerializer,
)
from ..services import ai_memory, buy_kinds, masterdata, material_match, partner_bank_changes, title_block
from .common import ImportableMixin, ImportThrottle, ReadView, key


class MasterView(ImportableMixin, ReadView):
    write_roles = PURCHASERS
    filterset_fields = ['is_active']
    search_fields = ['code', 'name']

    def create(self, request):
        return Response(
            masterdata.masterdata(request.user, key(request), self.queryset.model, request.data), status=201
        )

    def partial_update(self, request, pk=None):
        obj = self.get_object()
        return Response(masterdata.masterdata(request.user, key(request), self.queryset.model, request.data, obj.pk))


class ItemView(MasterView):
    write_roles = ITEM_WRITERS
    queryset = Item.objects.all()
    serializer_class = ItemSerializer
    # 品牌按关键词匹配：精确匹配要求输对完整品牌名，换个写法就只剩空列表。
    filterset_fields = {
        'is_active': ['exact'],
        'brand': ['exact', 'icontains'],
        'part_type': ['exact'],
        'product_category': ['exact'],
    }
    search_fields = ['code', 'name', 'specification', 'brand', 'drawing_number']
    sortable = {
        'code': 'code',
        'name': 'name',
        'specification': 'specification',
        'brand': 'brand',
        'drawing_number': 'drawing_number',
        'unit': 'unit',
        'is_active': 'is_active',
    }

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'revision_hints': self.action in {'list', 'retrieve', 'similar'}}

    def get_permissions(self):
        if self.action == 'reference_prices':
            self.read_roles = PURCHASE_MONEY_READERS
        elif self.action == 'learn_alias':
            self.write_roles = ITEM_WRITERS
        return super().get_permissions()

    @action(detail=True, methods=['get'])
    def revisions(self, request, pk=None):
        """同图号的全部版本与可见项目里的换版记录。"""
        from ..services.revision_chain import history

        return Response(history(request.user, self.get_object()))

    @action(detail=True, methods=['get'], url_path='price-history')
    def price_history(self, request, pk=None):
        """历史采购单价参考（按已批准/收货采购单倒序，供采购员核价与审批人对照）。"""
        from decimal import Decimal

        from ..models import PurchaseLine
        from ..services.bom import stale_stock_by_item
        from ..services.common import ZERO, average_price, price_text
        from ..services.procurement_rules import active_agreements

        require_role(request.user, PURCHASE_MONEY_READERS)
        item = self.get_object()
        if not buy_kinds.sees_item(request.user, item):
            raise PermissionDenied('这是另一类采购的物料，不能查看价格。')
        stale_stock = stale_stock_by_item([item.pk]).get(item.pk)
        raw_limit = request.query_params.get('limit', '5')
        try:
            limit = max(1, min(20, int(raw_limit)))
        except (TypeError, ValueError):
            limit = 5
        lines = list(
            PurchaseLine.objects.filter(
                item=item,
                purchase__is_deleted=False,
                purchase__status__in=['approved', 'partial', 'received'],
            )
            .select_related('purchase__supplier', 'purchase__project')
            .order_by('-purchase__order_date', '-purchase__created_at', '-pk')[:limit]
        )
        prices = [line.unit_price for line in lines]
        return Response(
            {
                'item': item.pk,
                'item_code': item.code,
                'item_name': item.name,
                'count': len(lines),
                'last_price': price_text(prices[0]) if prices else None,
                'min_price': price_text(min(prices)) if prices else None,
                'max_price': price_text(max(prices)) if prices else None,
                'avg_price': price_text(average_price(sum(prices, ZERO) / Decimal(len(prices)))) if prices else None,
                'stale_stock': stale_stock,
                'agreements': [
                    {
                        'supplier': row.supplier_id,
                        'supplier_name': row.supplier.name,
                        'unit_price': price_text(row.unit_price),
                        'valid_to': row.valid_to.isoformat() if row.valid_to else None,
                    }
                    for row in active_agreements([item.pk]).values()
                ],
                'records': [
                    {
                        'id': line.pk,
                        'purchase': line.purchase_id,
                        'po_code': line.purchase.code,
                        'date': line.purchase.order_date.isoformat(),
                        'supplier': line.purchase.supplier_id,
                        'supplier_name': line.purchase.supplier.name,
                        'project': line.purchase.project_id,
                        'project_code': line.purchase.project.code,
                        'project_name': line.purchase.project.name,
                        'quantity': str(line.quantity),
                        'unit_price': price_text(line.unit_price),
                        'status': line.purchase.status,
                    }
                    for line in lines
                ],
            }
        )

    @action(detail=False, methods=['get'])
    def similar(self, request):
        data = {key: request.query_params.get(key, '')[:2000] for key in material_match.FIELDS}
        items = masterdata.similar(data)
        # 写法不同但型号一致的排在前面，并标明理由；原有的名称、规格相似结果照旧列出。
        exclude = request.query_params.get('exclude', '')
        matches = material_match.find(data, int(exclude) if exclude.isdecimal() else None)
        matched = {row['id'] for row in matches}
        others = [item for item in items if item.pk not in matched]
        rows = {
            row['id']: row
            for row in self.get_serializer([*Item.objects.filter(pk__in=matched), *others], many=True).data
        }
        return Response(
            [{**rows[m['id']], 'match': {'verdict': m['verdict'], 'reason': m['reason']}} for m in matches]
            + [rows[item.pk] for item in others]
        )

    @action(detail=False, methods=['get'])
    def duplicates(self, request):
        """疑似重复物料清单；库存和引用数按岗位显示。"""
        return Response(material_match.duplicate_list(request.user, request.query_params))

    @action(
        detail=False,
        methods=['get', 'post'],
        url_path='judge-similar',
        throttle_classes=[ImportThrottle],
    )
    def judge_similar(self, request):
        """GET：AI 是否可用；POST：请 AI 看程序拿不准的候选。"""
        if request.method == 'GET':
            return Response(ai.status())
        return Response(material_match.judge(request.user, request.data))

    @action(
        detail=True,
        methods=['post'],
        url_path='read-title-block',
        throttle_classes=[ImportThrottle],
    )
    def read_title_block(self, request, pk=None):
        return Response(title_block.read(request.user, self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='learn-alias')
    def learn_alias(self, request, pk=None):
        item = self.get_object()
        alias_name = str(request.data.get('alias') or request.data.get('name') or '').strip()
        if len(alias_name) < 2:
            raise ValidationError({'alias': '请提供至少 2 个字符的物料别名。'})
        spec = str(request.data.get('specification') or '').strip()
        saved = ai_memory.remember_item_alias(alias_name, item.pk, spec=spec)
        return Response({'item': item.pk, 'code': item.code, 'saved': saved})

    @action(detail=False, methods=['get'], url_path='reference-prices')
    def reference_prices(self, request):
        raw = str(request.query_params.get('ids') or '').strip()
        if not raw:
            return Response({'prices': {}})
        ids = []
        for token in raw.split(',')[:200]:
            token = token.strip()
            if not token:
                continue
            if not token.isdecimal():
                raise ValidationError({'ids': '物料 ID 必须为正整数。'})
            ids.append(int(token))
        prices = material_match.reference_prices(request.user, ids)
        return Response({'prices': {str(k): v for k, v in prices.items()}})


class PartnerView(MasterView):
    read_roles = CUSTOMER_READERS | SUPPLIER_READERS
    write_roles = PARTNER_WRITERS
    queryset = Partner.objects.all()
    serializer_class = PartnerSerializer
    filterset_fields = ['is_active', 'kind']
    sortable = {'code': 'code', 'name': 'name', 'kind': 'kind', 'contact': 'contact', 'is_active': 'is_active'}

    def get_queryset(self):
        return partner_bank_changes.with_pending(partners_for(self.request.user, super().get_queryset()))

    @action(detail=False, methods=['get'], url_path='supplement-template')
    def supplement_template(self, request):
        return masterdata.supplement_template(request.user, request.query_params.get('file_format', 'xlsx'))

    @action(
        detail=False,
        methods=['post'],
        url_path='supplement-preview',
        parser_classes=[MultiPartParser],
        throttle_classes=[ImportThrottle],
    )
    def supplement_preview(self, request):
        if set(request.data) != {'file'} or len(request.FILES.getlist('file')) != 1:
            raise ValidationError({'file': '请一次上传一份供应商补齐表。'})
        return Response(masterdata.preview_supplement(request.user, request.FILES.get('file')))

    @action(detail=False, methods=['post'], url_path='supplement-confirm')
    def supplement_confirm(self, request):
        return Response(masterdata.confirm_supplement(request.user, key(request), request.data))

    @action(detail=False, methods=['post'], url_path='emails')
    def emails(self, request):
        """批量填写往来单位邮箱。"""
        return Response(masterdata.fill_emails(request.user, key(request), request.data))


class PartnerBankChangeView(PermissionMixin, APIView):
    """供应商收款账号改动：查看待核实的，确认、驳回或撤回。"""

    read_roles = write_roles = partner_bank_changes.READERS

    def get(self, request):
        return Response({'results': partner_bank_changes.listed(request.user, request.query_params)})

    def post(self, request, pk, name):
        if name not in {'confirm', 'reject', 'cancel'}:
            return Response({'detail': '不支持的操作。'}, status=404)
        return Response(partner_bank_changes.decide(request.user, key(request), pk, name, request.data))


class PartnerBankChangeBatchView(PermissionMixin, APIView):
    """供应商收款账号改动批量核实：限财务角色批量确认或驳回。"""

    read_roles = write_roles = BUSINESS_FINANCE

    def post(self, request, name):
        if name not in {'confirm', 'reject'}:
            return Response({'detail': '不支持的操作。'}, status=404)
        return Response(partner_bank_changes.batch_decide(request.user, key(request), name, request.data))
