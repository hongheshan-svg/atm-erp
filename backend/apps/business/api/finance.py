from django.db.models import Case, DecimalField, Exists, F, OuterRef, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django_filters import rest_framework as filters
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.permissions import (
    FINANCE,
    MONEY_READERS,
)

from ..models import (
    BankMatch,
    BillMatch,
    Entry,
    Payment,
)
from ..serializers import (
    EntrySerializer,
    PaymentSerializer,
)
from ..services import finance, finance_history
from ..services.payment_terms import with_sources
from .common import ImportableMixin, ReadView, key


class EntryView(ImportableMixin, ReadView):
    read_roles = MONEY_READERS
    write_roles = FINANCE
    queryset = (
        with_sources(Entry.objects.select_related('project__customer', 'purchase__supplier'))
        .annotate(
            net_paid=Coalesce(
                Sum('payments__amount'), Value(0), output_field=DecimalField(max_digits=18, decimal_places=2)
            )
        )
        # 未结在前、按到期日先后：同一合同的预付款、发货款、验收款按节点顺序排列，逾期项排在最上面；已结清的排后。
        .annotate(
            settled=Case(When(amount=F('credit_amount') + F('net_paid'), then=Value(1)), default=Value(0)),
        )
        .order_by('settled', 'due_date', 'id')
    )
    serializer_class = EntrySerializer
    filterset_fields = ['project', 'kind', 'cancelled']
    search_fields = ['title', 'project__name', 'project__code']
    sortable = {
        'title': 'title',
        'project_name': 'project__name',
        'due_date': 'due_date',
        'kind': 'kind',
    }

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.query_params.get('unsettled') == 'true':
            queryset = queryset.exclude(amount=F('credit_amount') + F('net_paid'))
        return queryset

    @action(detail=False, methods=['get'])
    def summary(self, request):
        # 与列表同一套筛选和项目边界，页头卡片显示的就是当前这批款项的余额。
        # 已结清的款项不计入任何余额，先在数据库里筛掉，免得把全部历史款项连同到货明细拉进内存。
        queryset = self.filter_queryset(self.get_queryset())
        return Response(finance.balances(queryset.exclude(amount=F('credit_amount') + F('net_paid'))))

    @action(detail=False, methods=['get'], url_path='four-flow')
    def four_flow(self, request):
        """跨项目「四流合一」进度汇总与欠票/欠款差异项目清单。"""
        from ..services.four_flow import portfolio_four_flow

        return Response(portfolio_four_flow(request.user, request.query_params))

    @action(detail=False, methods=['get'], url_path='cashflow-forecast')
    def cashflow_forecast(self, request):
        """未来 30/60/90 天公司级资金滚动预测（限管理员、财务及获授权总经理）。"""
        from ..services.cashflow_forecast import forecast

        return Response(forecast(request.user, request.query_params))

    @action(detail=False, methods=['get'], url_path='history-review')
    def history_review(self, request):
        return Response(finance_history.review(request.user, request.query_params))

    @action(detail=False, methods=['post'], url_path='history-preview')
    def history_preview(self, request):
        return Response(finance_history.reconcile(request.user, None, request.data))

    @action(detail=False, methods=['post'], url_path='history-confirm')
    def history_confirm(self, request):
        return Response(finance_history.reconcile(request.user, key(request), request.data, confirm=True))

    @action(detail=False, methods=['post'])
    def expense(self, request):
        return Response(finance.expense(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'])
    def pay(self, request, pk=None):
        return Response(finance.pay(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def refund(self, request, pk=None):
        return Response(finance.pay(request.user, key(request), self.get_object().pk, request.data, refund=True))

    @action(detail=True, methods=['post'], url_path='adjust-due-date')
    def adjust_due_date(self, request, pk=None):
        return Response(finance.adjust_due_date(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='cancel-expense')
    def cancel_expense(self, request, pk=None):
        return Response(finance.cancel_expense(request.user, key(request), self.get_object().pk, request.data))


class PaymentFilter(filters.FilterSet):
    # 与列表「收 / 付金额」同一口径（banking.cash_amount）：应收为正、应付与费用取反，按实际现金方向区分；
    # 退款、冲销是负数金额，会落到相反方向。
    direction = filters.ChoiceFilter(choices=[('in', '收款'), ('out', '付款')], method='by_direction')
    date_from = filters.DateFilter(field_name='date', lookup_expr='gte')
    date_to = filters.DateFilter(field_name='date', lookup_expr='lte')

    class Meta:
        model = Payment
        fields = ['entry', 'entry__project', 'method', 'account']

    def by_direction(self, queryset, name, value):
        receivable = Q(entry__kind='receivable')
        incoming = (receivable & Q(amount__gt=0)) | (~receivable & Q(amount__lt=0))
        return queryset.filter(incoming) if value == 'in' else queryset.exclude(incoming)


class PaymentView(ImportableMixin, ReadView):
    read_roles = MONEY_READERS
    write_roles = FINANCE
    queryset = (
        Payment.objects.select_related(
            'entry__project__customer', 'entry__purchase__supplier', 'reversal', 'document', 'reconciliation'
        )
        .annotate(
            bank_matched=Exists(
                BankMatch.objects.filter(payment=OuterRef('pk'), reversal_of__isnull=True, reversal__isnull=True)
            ),
            bill_matched=Exists(
                BillMatch.objects.filter(payment=OuterRef('pk'), reversal_of__isnull=True, reversal__isnull=True)
            ),
        )
        .prefetch_related('evidence__document', 'evidence__created_by')
    )
    serializer_class = PaymentSerializer
    # 银行匹配按结算方式和账户找候选流水；不开出来前端只能拉全量再过滤。
    filterset_class = PaymentFilter
    search_fields = [
        'entry__title',
        'entry__project__code',
        'entry__project__name',
        'entry__project__customer__name',
        'entry__purchase__supplier__name',
        'account',
        'reference',
        'reason',
    ]

    @action(detail=True, methods=['post'], url_path='attach-evidence')
    def attach_evidence(self, request, pk=None):
        return Response(finance.attach_evidence(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def reverse(self, request, pk=None):
        return Response(finance.reverse(request.user, key(request), self.get_object().pk, request.data))
