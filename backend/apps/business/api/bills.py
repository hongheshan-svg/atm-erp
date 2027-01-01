"""商业承兑 / 银行承兑汇票台账 API 视图。"""

from django.db.models import Prefetch
from django_filters import rest_framework as filters
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apps.core import ai
from apps.core.permissions import FINANCE

from ..models import AcceptanceBill, BankMatch, BillMatch
from ..services import bank_suggest, bill_suggest, bills, bills_import
from ..services.common import fields, identity, lookup
from .common import ImportThrottle, ReadView, key


class AcceptanceBillSerializer(serializers.ModelSerializer):
    bill_type_label = serializers.CharField(source='get_bill_type_display', read_only=True)
    direction_label = serializers.CharField(source='get_direction_display', read_only=True)
    reference_code = serializers.CharField(read_only=True)
    project_name = serializers.CharField(source='project.name', read_only=True, default='未指定')
    remaining_amount = serializers.SerializerMethodField()
    matches = serializers.SerializerMethodField()
    redemptions = serializers.SerializerMethodField()

    def get_redemptions(self, obj):
        return [
            {
                'match': r.pk,
                'bank': r.bank_id,
                'reference': r.bank.reference,
                'date': r.bank.date,
                'amount': str(r.amount),
            }
            for r in obj.bank_redemptions.all()
            if not r.reversal_of_id and not hasattr(r, 'reversal')
        ]

    def get_remaining_amount(self, obj):
        return str(bills.remaining(obj))

    def get_matches(self, obj):
        rows = (
            obj.list_matches
            if hasattr(obj, 'list_matches')
            else obj.matches.select_related('payment__entry', 'reversal').order_by('pk')
        )
        return [
            {
                'id': r.pk,
                'payment_id': r.payment_id,
                'payment__entry__title': r.payment.entry.title if r.payment_id else '',
                'amount': r.amount,
                'reason': r.reason,
                'reversal_of': r.reversal_of_id,
                'reversal__id': getattr(getattr(r, 'reversal', None), 'pk', None),
            }
            for r in rows
        ]

    class Meta:
        model = AcceptanceBill
        fields = [
            'id',
            'bill_type',
            'bill_type_label',
            'endorsed_from',
            'direction',
            'direction_label',
            'bill_no',
            'sub_range',
            'reference_code',
            'amount',
            'remaining_amount',
            'trade_date',
            'issue_date',
            'maturity_date',
            'counterparty',
            'drawer',
            'acceptor',
            'payee',
            'account',
            'business_type',
            'project',
            'project_name',
            'note',
            'source',
            'void_reason',
            'matches',
            'redemptions',
            'created_at',
        ]


def bill_list(queryset):
    return queryset.prefetch_related(
        Prefetch('bank_redemptions', queryset=BankMatch.objects.select_related('bank', 'reversal')),
        Prefetch(
            'matches',
            queryset=BillMatch.objects.select_related('payment__entry', 'reversal').order_by('pk'),
            to_attr='list_matches',
        ),
    )


class AcceptanceBillFilter(filters.FilterSet):
    date_from = filters.DateFilter(field_name='trade_date', lookup_expr='gte')
    date_to = filters.DateFilter(field_name='trade_date', lookup_expr='lte')

    class Meta:
        model = AcceptanceBill
        fields = ['project', 'bill_type', 'direction']


class AcceptanceBillView(ReadView):
    read_roles = write_roles = FINANCE
    queryset = bill_list(bills.with_remaining(AcceptanceBill.objects.select_related('project'))).order_by(
        '-trade_date', '-id'
    )
    serializer_class = AcceptanceBillSerializer
    filterset_class = AcceptanceBillFilter
    search_fields = ['bill_no', 'sub_range', 'counterparty', 'drawer', 'acceptor', 'account', 'note']
    STATES = {
        'void': lambda q: q.exclude(void_reason=''),
        'done': lambda q: q.filter(void_reason='', net_remaining=0),
        'open': lambda q: q.filter(void_reason='', net_remaining__gt=0),
        'suggested': bill_suggest.with_suggestions,
    }

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        state = self.request.query_params.get('state', '')
        if state and state not in self.STATES:
            raise ValidationError({'state': '未知的票据核销状态。'})
        return self.STATES[state](queryset) if state else queryset

    @action(detail=True, methods=['get', 'post'])
    def redeem(self, request, pk=None):
        if request.method == 'GET':
            bill = self.get_object()
            return Response(
                {'available': str(bills.available(bill)) if not bill.void_reason and bill.direction == 'in' else '0.00'}
            )
        return Response(bills.redeem(request.user, key(request), pk, request.data))

    @action(detail=True, methods=['get', 'post'])
    def endorse(self, request, pk=None):
        if request.method == 'GET':
            bill = self.get_object()
            return Response(
                {
                    'rows': list(bills.unlinked(bill).values('id', 'trade_date', 'sub_range', 'counterparty', 'amount'))
                    if bill.direction == 'in' and not bill.void_reason
                    else []
                }
            )
        return Response(bills.endorse(request.user, key(request), pk, request.data))

    def create(self, request):
        return Response(bills.create(request.user, key(request), request.data), status=201)

    @action(detail=False, methods=['get'])
    def suggestions(self, request):
        """本页待核销票据的匹配建议：?ids=1,2,3，最多 100 张。"""
        raw = [value for value in str(request.query_params.get('ids', '')).split(',') if value.strip()]
        if len(raw) > 100:
            raise ValidationError({'ids': '一次最多查询 100 张承兑汇票的建议。'})
        ids = [identity(value, 'bill') for value in raw]
        ctx = bank_suggest.Context()
        rows = self.get_queryset().filter(pk__in=ids, void_reason='', net_remaining__gt=0)
        return Response({str(bill.pk): found for bill in rows if (found := bill_suggest.suggest(bill, ctx))})

    @action(detail=False, methods=['post'], url_path='confirm-suggestions')
    def confirm_suggestions(self, request):
        return Response(bill_suggest.confirm(request.user, key(request), request.data))

    @action(detail=False, methods=['get', 'post'], url_path='auto-apply')
    def auto_apply(self, request):
        """GET 预览可一键自动核销的确定承兑汇票；POST 立即对 sure=True 票据自动核销。"""
        if request.method == 'GET':
            project = request.query_params.get('project')
            project_id = identity(project, 'project') if project else None
            return Response(bill_suggest.auto_preview(project_id=project_id))
        return Response(bill_suggest.auto_apply(request.user, key(request), request.data))

    @action(detail=False, methods=['get'])
    def summary(self, request):
        return Response(bills.pool_summary())

    @action(detail=False, methods=['get'], url_path='import-template')
    def import_template(self, request):
        return bills_import.template(request.user, request.query_params.get('file_format', 'csv'))

    @action(detail=False, methods=['get'], url_path='import-schema')
    def import_schema(self, request):
        return Response({**bills_import.layout(request.user), 'ai': ai.status()})

    @action(
        detail=False,
        methods=['post'],
        url_path='import-file',
        parser_classes=[MultiPartParser],
        throttle_classes=[ImportThrottle],
    )
    def import_file(self, request):
        if set(request.data) - {'file', 'mapping'} or len(request.FILES.getlist('file')) != 1:
            raise ValidationError('请上传一个承兑汇票表格文件。')
        return Response(bills_import.preview(request.user, request.FILES['file'], mapping=request.data.get('mapping')))

    @action(detail=False, methods=['post'], url_path='import-confirm', throttle_classes=[ImportThrottle])
    def import_confirm(self, request):
        if 'token' not in request.data or set(request.data) - {'token'}:
            raise ValidationError('请提交预览凭据。')
        return Response(
            bills_import.confirm(request.user, request.data['token'], key=request.headers.get('Idempotency-Key'))
        )

    @action(detail=True, methods=['post'], url_path='set-project')
    def set_project(self, request, pk=None):
        return Response(bills.set_project(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def allocate(self, request, pk=None):
        return Response(bills.match(request.user, key(request), self.get_object().pk, request.data, allocate=True))

    @action(detail=True, methods=['post'], url_path='batch-match')
    def batch_match(self, request, pk=None):
        return Response(bills.batch_match(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def match(self, request, pk=None):
        return Response(bills.match(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def unmatch(self, request, pk=None):
        fields(request.data, {'match', 'reason'})
        source = lookup(BillMatch, request.data.get('match'), 'match', bill=self.get_object())
        return Response(bills.unmatch(request.user, key(request), source.pk, {'reason': request.data.get('reason')}))

    @action(detail=True, methods=['post'])
    def void(self, request, pk=None):
        return Response(bills.void(request.user, key(request), self.get_object().pk, request.data))
