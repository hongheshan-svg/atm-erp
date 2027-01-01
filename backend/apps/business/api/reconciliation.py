from django.db.models import Prefetch, Q
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import ai
from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_MANAGER,
    FINANCE,
    MANAGERS,
    MONEY_READERS,
    PURCHASE_MONEY_READERS,
    PURCHASE_ROLES,
    PermissionMixin,
    has_role,
    scope_by_project,
)

from ..bank_codes import BANKS, bank_label, masked
from ..models import BankAccount, BankMatch, BankOffset, BankRecord, Reconciliation
from ..serializers import person_name
from ..services import (
    bank_accounts,
    bank_import,
    bank_suggest,
    banking,
    buy_kinds,
    monthly_payment,
    payment_reading,
    reconciliation,
)
from ..services.common import identity
from .common import ImportableMixin, ImportThrottle, ReadView, key


class ReconciliationSerializer(serializers.ModelSerializer):
    original_po = serializers.CharField(source='entry.purchase.original_po', default='', read_only=True)
    supplier_name = serializers.CharField(source='entry.purchase.supplier.name', default='', read_only=True)
    is_supplier = serializers.SerializerMethodField()
    project = serializers.IntegerField(source='entry.project_id', read_only=True)
    project_name = serializers.CharField(source='entry.project.name', read_only=True)
    entry_title = serializers.CharField(source='entry.title', read_only=True)
    valid = serializers.SerializerMethodField()
    difference = serializers.SerializerMethodField()
    remaining_amount = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    pm_reviewed_name = serializers.SerializerMethodField()
    confirmed_name = serializers.SerializerMethodField()

    def get_is_supplier(self, obj):
        return bool(obj.entry.purchase_id)

    def get_created_by_name(self, obj):
        return person_name(obj.created_by, ())

    def get_pm_reviewed_name(self, obj):
        return person_name(obj.pm_reviewed_by, ())

    def get_confirmed_name(self, obj):
        return person_name(obj.confirmed_by, ())

    def get_valid(self, obj):
        return obj.status != 'void' and reconciliation.current(obj)

    def get_difference(self, obj):
        return str(reconciliation.difference(obj))

    def get_remaining_amount(self, obj):
        return str(obj.approved_amount - reconciliation.used(obj))

    class Meta:
        model = Reconciliation
        fields = [
            'id',
            'code',
            'entry',
            'entry_title',
            'is_supplier',
            'original_po',
            'supplier_name',
            'project',
            'project_name',
            'kind',
            'settlement_month',
            'status',
            'snapshot',
            'counterparty_balance',
            'difference',
            'approved_amount',
            'remaining_amount',
            'valid',
            'basis',
            'document',
            'reason',
            'created_by_name',
            'pm_reviewed_name',
            'pm_reviewed_at',
            'pm_review_note',
            'confirmed_name',
            'confirmed_at',
            'created_by',
            'void_reason',
            'created_at',
        ]


class ReconciliationListSerializer(ReconciliationSerializer):
    """列表不回传生成时的原业务快照：每行一大段 JSON，只有「查看对账明细」读详情时才用到。"""

    class Meta(ReconciliationSerializer.Meta):
        fields = [field for field in ReconciliationSerializer.Meta.fields if field != 'snapshot']


class ReconciliationView(ImportableMixin, ReadView):
    read_roles = MONEY_READERS | PURCHASE_ROLES
    write_roles = FINANCE | MANAGERS | PURCHASE_ROLES
    queryset = reconciliation.with_snapshot_sources(Reconciliation.objects.all()).order_by('-id')
    serializer_class = ReconciliationSerializer
    filterset_fields = ['entry', 'entry__project', 'status', 'kind']
    search_fields = ['code', 'entry__title', 'entry__project__name', 'entry__purchase__supplier__name']

    def get_queryset(self):
        queryset = viewsets.ReadOnlyModelViewSet.get_queryset(self)
        if self.action in {'list', 'export'}:
            from ..services.deletions import visible_rows

            queryset = visible_rows(queryset)
        user = self.request.user
        scope = Q(pk__in=[])
        if has_role(user, MONEY_READERS):
            money_qs = scope_by_project(user, queryset, 'entry__project', MONEY_READERS, stock_pool=True)
            scope |= Q(pk__in=money_qs.values('pk'))
        if has_role(user, PURCHASE_ROLES):
            purchase_qs = buy_kinds.scope(user, queryset.filter(entry__purchase__isnull=False), 'entry__purchase__')
            scope |= Q(pk__in=purchase_qs.values('pk'))
        queryset = queryset.filter(scope)
        if str(self.request.query_params.get('supplier_only') or '').lower() in {'true', '1', 'yes'}:
            queryset = queryset.filter(entry__purchase__isnull=False)
        return queryset

    def get_serializer_class(self):
        return ReconciliationListSerializer if self.action in {'list', 'export'} else ReconciliationSerializer

    def create(self, request):
        return Response(reconciliation.create(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'], url_path='pm-review')
    def pm_review(self, request, pk=None):
        return Response(reconciliation.pm_review(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def confirm(self, request, pk=None):
        return Response(reconciliation.action(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def void(self, request, pk=None):
        return Response(
            reconciliation.action(request.user, key(request), self.get_object().pk, request.data, void=True)
        )


class SupplierMonthlyView(PermissionMixin, APIView):
    """供应商月度对账：采购与金额可读岗位查询/导出，采购完成对账后，财务才能确认并生成付款授权。"""

    read_roles = PURCHASE_MONEY_READERS
    write_roles = BUSINESS_FINANCE

    def get(self, request):
        from ..services import monthly

        supplier = request.query_params.get('supplier')
        month = request.query_params.get('month')
        kind = request.query_params.get('kind') or ''
        file_format = request.query_params.get('file_format')
        detail = str(request.query_params.get('detail') or '').lower() in {'true', '1', 'yes'}
        purchases = monthly.output_purchases(request.query_params)
        if not supplier:
            if purchases is not None:
                raise ValidationError({'supplier': '请先选择供应商再勾选采购单。'})
            # 不选供应商：列出当月全部供应商及各自的对账状态。
            if file_format:
                return monthly.export_overview(request.user, month, file_format)
            return Response(monthly.overview(request.user, month))
        if file_format:
            return monthly.export(
                request.user, supplier, month, file_format, detail=detail, kind=kind, purchases=purchases
            )
        report = monthly.summary(request.user, supplier, month, kind, purchases=purchases)
        if detail:
            details = monthly.detail_rows(request.user, supplier, month, report['kind'], purchases=purchases)
            return Response({**report, 'details': details})
        if purchases is not None:
            return Response(report)
        visible = {row['purchase'] for row in report['rows']}
        state = monthly.statement_of(report['supplier'], month, report['kind'], visible=visible, viewer=request.user)
        pending = set(state.get('pending_review_purchases', []))
        if pending:
            from decimal import Decimal

            selected = [r for r in report['rows'] if r['purchase'] in pending]
            state['batch_closing'] = format(sum(Decimal(r['closing']) for r in selected), '.2f')
            state['batch_codes'] = [r['code'] for r in selected]
        return Response({**report, 'statement': state})

    def post(self, request):
        from ..services import monthly

        return Response(monthly.confirm(request.user, key(request), request.data))


class SupplierMonthlyCheckView(PermissionMixin, APIView):
    """采购核对收货、退货后提交当月对账：采购员提交后待采购经理复核，采购经理提交直接复核生效。"""

    read_roles = write_roles = PURCHASE_ROLES

    def post(self, request):
        from ..services import monthly

        return Response(monthly.check(request.user, key(request), request.data))


class SupplierMonthlyReviewView(PermissionMixin, APIView):
    """采购经理复核通过采购员提交的月度对账单，通过后才流转至财务确认。"""

    read_roles = write_roles = BUSINESS_PURCHASE_MANAGER

    def get_permissions(self):
        from ..services import approval_flows

        if approval_flows.is_configured('supplier_reconciliation'):
            self.write_roles = BUSINESS_PURCHASE_MANAGER | BUSINESS_MANAGERS | BUSINESS_FINANCE
        else:
            self.write_roles = BUSINESS_PURCHASE_MANAGER
        return super().get_permissions()

    def post(self, request):
        from ..services import monthly

        return Response(monthly.review(request.user, key(request), request.data))


class SupplierMonthlyRejectView(PermissionMixin, APIView):
    """采购经理退回待复核的供应商月度对账单，由采购重新核对后再次提交。"""

    read_roles = write_roles = BUSINESS_PURCHASE_MANAGER

    def get_permissions(self):
        from ..services import approval_flows

        if approval_flows.is_configured('supplier_reconciliation'):
            self.write_roles = BUSINESS_PURCHASE_MANAGER | BUSINESS_MANAGERS | BUSINESS_FINANCE
        else:
            self.write_roles = BUSINESS_PURCHASE_MANAGER
        return super().get_permissions()

    def post(self, request):
        from ..services import monthly

        return Response(monthly.reject(request.user, key(request), request.data))


class SupplierMonthlyUncheckView(PermissionMixin, APIView):
    """采购撤销当月对账；已由采购经理复核的须由采购经理撤销，财务已生成付款授权的须先作废。"""

    read_roles = write_roles = PURCHASE_ROLES

    def post(self, request):
        from ..services import monthly

        return Response(monthly.uncheck(request.user, key(request), request.data))


class SupplierMonthlyPaymentView(PermissionMixin, APIView):
    """财务按已确认的月度对账登记付款，一次可以有几种付款方式。"""

    read_roles = write_roles = FINANCE

    def get(self, request):
        params = request.query_params
        return Response(
            monthly_payment.options(
                request.user, params.get('supplier'), params.get('month') or '', params.get('kind') or ''
            )
        )

    def post(self, request):
        return Response(monthly_payment.pay(request.user, key(request), request.data))


class SupplierPaymentVoucherView(PermissionMixin, APIView):
    """识别银行回单、承兑票据，返回可以填进“登记付款”的内容；不写入。"""

    read_roles = write_roles = FINANCE
    parser_classes = [MultiPartParser]
    throttle_classes = [ImportThrottle]

    def get(self, request):
        return Response(ai.status())

    def post(self, request):
        return Response(payment_reading.read(request.user, request.data, request.FILES.get('file')))


class SupplierStatementCompareView(PermissionMixin, APIView):
    """供应商对账单与系统收退货逐行比对，只列差异；只读，不改对账、不确认。"""

    read_roles = write_roles = PURCHASE_MONEY_READERS
    parser_classes = [MultiPartParser]
    throttle_classes = [ImportThrottle]

    def get(self, request):
        return Response(ai.status())

    def post(self, request):
        from ..services import statement_reading

        return Response(statement_reading.compare(request.user, request.data, request.FILES.get('file')))


class BankSerializer(serializers.ModelSerializer):
    project_name = serializers.CharField(source='project.name', read_only=True, default='未指定')
    remaining_amount = serializers.SerializerMethodField()
    matches = serializers.SerializerMethodField()
    returns = serializers.SerializerMethodField()
    bank_label = serializers.SerializerMethodField()
    account_label = serializers.SerializerMethodField()

    def get_returns(self, obj):
        cached = getattr(obj, 'list_returns' if obj.amount > 0 else 'list_return_sources', None)
        rows = (
            cached
            if cached is not None
            else (
                (obj.returned_funds if obj.amount > 0 else obj.return_sources).select_related('reversal').order_by('pk')
            )
        )
        return [
            {
                'id': r.pk,
                'source_id': r.source_id,
                'returned_id': r.returned_id,
                'kind': r.kind,
                'kind_label': r.get_kind_display(),
                'amount': r.amount,
                'reason': r.reason,
                'reversal_of': r.reversal_of_id,
                'reversal__id': getattr(getattr(r, 'reversal', None), 'pk', None),
            }
            for r in rows
        ]

    def get_remaining_amount(self, obj):
        return str(banking.remaining(obj))

    def _accounts(self):
        # 一次请求只查一次账户表：列表每行按账号取开户行和简称。
        if '_bank_accounts' not in self.context:
            self.context['_bank_accounts'] = {a.account: a for a in BankAccount.objects.all()}
        return self.context['_bank_accounts']

    def get_bank_label(self, obj):
        known = self._accounts().get(obj.account)
        return bank_label(known.bank if known and known.bank else (obj.source or {}).get('bank', ''))

    def get_account_label(self, obj):
        known = self._accounts().get(obj.account)
        bank = known.bank if known and known.bank else (obj.source or {}).get('bank', '')
        return bank_accounts.describe(obj.account, bank, known.alias if known else '', registered=known is not None)

    def get_matches(self, obj):
        def _target_label(rec):
            if rec.payment_id:
                return rec.payment.entry.title
            if rec.payroll_period_id:
                return f'月度工资 · {rec.payroll_period.month}' + (
                    f' · {rec.get_payroll_part_display()}代缴' if rec.payroll_part else ''
                )
            if rec.company_expense_id:
                return f'公司费用 · {rec.company_expense.title}'
            if rec.bill_id:
                return f'承兑到期兑付 · {rec.bill.reference_code}'
            if rec.non_operating_kind:
                return f'非经营往来 · {rec.get_non_operating_kind_display()}'
            return ''

        rows = (
            obj.list_matches
            if hasattr(obj, 'list_matches')
            else obj.matches.select_related(
                'payment__entry', 'payroll_period', 'company_expense', 'bill', 'reversal'
            ).order_by('pk')
        )
        return [
            {
                'id': r.pk,
                'payment_id': r.payment_id,
                'payroll_period_id': r.payroll_period_id,
                'company_expense_id': r.company_expense_id,
                'non_operating_kind': r.non_operating_kind,
                'payment__entry__title': _target_label(r),
                'amount': r.amount,
                'reason': r.reason,
                'reversal_of': r.reversal_of_id,
                'reversal__id': getattr(getattr(r, 'reversal', None), 'pk', None),
            }
            for r in rows
        ]

    class Meta:
        model = BankRecord
        fields = [
            'id',
            'source',
            'needs_review',
            'project',
            'project_name',
            'amount',
            'remaining_amount',
            'date',
            'account',
            'account_label',
            'bank_label',
            'reference',
            'counterparty',
            'reason',
            'void_reason',
            'matches',
            'returns',
            'created_at',
        ]


def bank_list(queryset):
    returns = BankOffset.objects.select_related('reversal').order_by('pk')
    return queryset.prefetch_related(
        Prefetch(
            'matches',
            queryset=BankMatch.objects.select_related(
                'payment__entry', 'payroll_period', 'company_expense', 'bill', 'reversal'
            ).order_by('pk'),
            to_attr='list_matches',
        ),
        Prefetch('returned_funds', queryset=returns, to_attr='list_returns'),
        Prefetch('return_sources', queryset=returns, to_attr='list_return_sources'),
    )


class BankAccountSerializer(serializers.ModelSerializer):
    bank_label = serializers.SerializerMethodField()
    label = serializers.SerializerMethodField()
    masked = serializers.SerializerMethodField()

    def get_bank_label(self, obj):
        return bank_label(obj.bank) or '开户行待补'

    def get_label(self, obj):
        return bank_accounts.describe(obj.account, obj.bank, obj.alias)

    def get_masked(self, obj):
        return masked(obj.account)

    class Meta:
        model = BankAccount
        fields = [
            'id',
            'account',
            'bank',
            'bank_label',
            'alias',
            'is_active',
            'label',
            'masked',
            'opening_balance',
            'opening_date',
        ]


class BankAccountView(ReadView):
    """本公司银行账户：财务维护账号对应的开户行与简称。"""

    read_roles = write_roles = FINANCE
    queryset = BankAccount.objects.all()
    serializer_class = BankAccountSerializer
    filterset_fields = ['is_active', 'bank']
    search_fields = ['account', 'alias']

    def create(self, request):
        return Response(bank_accounts.save_account(request.user, key(request), request.data), status=201)

    def partial_update(self, request, pk=None):
        return Response(bank_accounts.save_account(request.user, key(request), request.data, self.get_object().pk))

    @action(detail=False, methods=['get'])
    def banks(self, request):
        """开户银行目录（下拉用）。"""
        return Response([{'value': code, 'label': label} for code, label in BANKS.items()])


class BankView(ReadView):
    read_roles = write_roles = FINANCE
    queryset = bank_list(banking.with_remaining(BankRecord.objects.select_related('project'))).order_by('-id')
    serializer_class = BankSerializer
    # 「关联未认领款退回」要在同账户、同户名里找对应的银行支出；不开出来前端只能拉全量再过滤。
    filterset_fields = ['project', 'needs_review', 'account', 'counterparty']
    search_fields = ['account', 'reference', 'counterparty']
    # 列表状态与前端「状态」列同一口径：作废 > 待核实户名 > 已核对（无未匹配金额）> 待认领。
    STATES = {
        'void': lambda q: q.exclude(void_reason=''),
        'review': lambda q: q.filter(void_reason='', needs_review=True),
        'done': lambda q: q.filter(void_reason='', needs_review=False, net_remaining=0),
        'open': lambda q: q.filter(void_reason='', needs_review=False, net_remaining__gt=0),
        'suggested': bank_suggest.with_suggestions,
    }

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        state = self.request.query_params.get('state', '')
        if state and state not in self.STATES:
            raise ValidationError({'state': '未知的流水状态。'})
        return self.STATES[state](queryset) if state else queryset

    @action(detail=True, methods=['post'], url_path='set-project')
    def set_project(self, request, pk=None):
        return Response(banking.set_project(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=False, methods=['get'])
    def suggestions(self, request):
        """本页待认领流水的匹配建议（列表本身不逐行计算，保持查询次数恒定）：?ids=1,2,3，最多 100 条。"""
        raw = [value for value in str(request.query_params.get('ids', '')).split(',') if value.strip()]
        if len(raw) > 100:
            raise ValidationError({'ids': '一次最多查询 100 条银行流水的建议。'})
        ids = [identity(value, 'bank') for value in raw]
        ctx = bank_suggest.Context()
        rows = self.get_queryset().filter(pk__in=ids, void_reason='', needs_review=False, net_remaining__gt=0)
        return Response({str(bank.pk): found for bank in rows if (found := bank_suggest.suggest(bank, ctx))})

    @action(detail=False, methods=['post'], url_path='confirm-suggestions')
    def confirm_suggestions(self, request):
        """财务确认系统匹配建议（可多条）；每条按服务端重新计算的建议走原有认领、匹配、核销。"""
        return Response(bank_suggest.confirm(request.user, key(request), request.data))

    @action(detail=False, methods=['get', 'post'], url_path='auto-apply')
    def auto_apply(self, request):
        """GET 预览可一键自动入账的确定流水；POST 立即对 sure=True 流水自动入账。"""
        if request.method == 'GET':
            project = request.query_params.get('project')
            project_id = identity(project, 'project') if project else None
            return Response(bank_suggest.auto_preview(project_id=project_id))
        return Response(bank_suggest.auto_apply(request.user, key(request), request.data))

    def create(self, request):
        return Response(banking.create(request.user, key(request), request.data), status=201)

    @action(detail=False, methods=['get'], url_path='accounts')
    def accounts(self, request):
        values = list(
            BankRecord.objects.filter(void_reason='')
            .exclude(account='')
            .values_list('account', flat=True)
            .distinct()
            .order_by('account')
        )
        return Response({'accounts': values, 'ai': ai.status()})

    @action(detail=False, methods=['post'], url_path='import-file', parser_classes=[MultiPartParser])
    def import_file(self, request):
        if (
            'file' not in request.FILES
            or not set(request.data).issubset({'file', 'account', 'mapping'})
            or len(request.FILES.getlist('file')) != 1
        ):
            raise ValidationError('请上传一个银行流水文件。')
        return Response(
            bank_import.preview(
                request.user,
                request.FILES['file'],
                manual_account=request.data.get('account', ''),
                mapping=request.data.get('mapping'),
            )
        )

    @action(detail=False, methods=['post'], url_path='import-confirm')
    def import_confirm(self, request):
        if set(request.data) != {'token'}:
            raise ValidationError('请提交预览凭据。')
        return Response(bank_import.confirm(request.user, request.data['token']))

    @action(detail=False, methods=['post'], url_path='batch-review')
    def batch_review(self, request):
        return Response(banking.batch_review(request.user, key(request), request.data))

    @action(detail=True, methods=['post'])
    def review(self, request, pk=None):
        return Response(banking.review(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def allocate(self, request, pk=None):
        return Response(banking.match(request.user, key(request), self.get_object().pk, request.data, allocate=True))

    @action(detail=True, methods=['post'], url_path='batch-match')
    def batch_match(self, request, pk=None):
        return Response(banking.batch_match(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def match(self, request, pk=None):
        return Response(banking.match(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='match-payroll')
    def match_payroll(self, request, pk=None):
        return Response(banking.match_payroll(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='match-company-expense')
    def match_company_expense(self, request, pk=None):
        return Response(banking.match_company_expense(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='match-non-operating')
    def match_non_operating(self, request, pk=None):
        return Response(banking.match_non_operating(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def unmatch(self, request, pk=None):
        from ..services.common import fields, lookup

        fields(request.data, {'match', 'reason'})
        source = lookup(BankMatch, request.data.get('match'), 'match', bank=self.get_object())
        return Response(banking.unmatch(request.user, key(request), source.pk, {'reason': request.data.get('reason')}))

    @action(detail=True, methods=['post'])
    def void(self, request, pk=None):
        return Response(banking.void(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='return-unclaimed')
    def return_unclaimed(self, request, pk=None):
        return Response(banking.return_unclaimed(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='reverse-return')
    def reverse_return(self, request, pk=None):
        return Response(
            banking.return_unclaimed(request.user, key(request), self.get_object().pk, request.data, reverse=True)
        )

    @action(detail=True, methods=['post'], url_path='internal-transfer')
    def internal_transfer(self, request, pk=None):
        return Response(banking.internal_transfer(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='reverse-transfer')
    def reverse_transfer(self, request, pk=None):
        return Response(
            banking.internal_transfer(request.user, key(request), self.get_object().pk, request.data, reverse=True)
        )


class BankMatchSerializer(serializers.ModelSerializer):
    class Meta:
        model = BankMatch
        fields = [
            'id',
            'bank',
            'payment',
            'bill',
            'payroll_period',
            'company_expense',
            'non_operating_kind',
            'amount',
            'reversal_of',
            'reason',
        ]


class BankMatchView(ReadView):
    read_roles = write_roles = FINANCE
    queryset = BankMatch.objects.all().order_by('-id')
    serializer_class = BankMatchSerializer
    filterset_fields = ['bank', 'payment', 'bill', 'payroll_period', 'company_expense']
