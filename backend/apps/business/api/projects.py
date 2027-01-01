from decimal import Decimal

from django.db.models import Case, Count, F, Q, When
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apps.core.permissions import (
    BOM_WRITERS,
    MANAGERS,
    MONEY_READERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    PURCHASERS,
    projects_for,
    require_project,
    require_role,
)

from ..models import (
    Project,
)
from ..serializers import (
    ProjectSerializer,
    person_name,
)
from ..services import (
    bom,
    bom_material_import,
    budgets,
    corrections,
    execution,
    finance,
    gantt,
    procurement_rules,
    progress,
    projects,
    revisions,
    task_supervision,
)
from .common import ImportableMixin, ReadView, key


def finance_summary(project):
    """项目内款项汇总：应收、应付、费用各自的应结、已结、未结与其中逾期。

    余额与逾期沿用收付款页的 split_balance，取消冲减的部分不计入应结金额；只读取，不改收付款规则。
    """
    from decimal import Decimal

    from django.db.models import DecimalField, Sum, Value
    from django.db.models.functions import Coalesce

    from ..services.finance import paid, split_balance
    from ..services.payment_terms import with_sources

    today = timezone.localdate()
    zero = Decimal('0')
    totals = {
        kind: {'total': zero, 'settled': zero, 'outstanding': zero, 'overdue': zero, 'refund': zero, 'count': 0}
        for kind in ('receivable', 'payable', 'expense')
    }
    # 一次带上净收付和到货来源，不再每笔款项各查已收付、采购明细和到货流水。
    entries = with_sources(project.entries.all()).annotate(
        net_paid=Coalesce(
            Sum('payments__amount'), Value(zero), output_field=DecimalField(max_digits=18, decimal_places=2)
        )
    )
    for entry in entries:
        row = totals[entry.kind]
        row['count'] += 1
        row['total'] += entry.amount - entry.credit_amount
        row['settled'] += paid(entry)
        part = split_balance(entry, today)
        key = 'receivable' if entry.kind == 'receivable' else 'payable'
        row['outstanding'] += part.get(key, zero)
        row['overdue'] += part.get('overdue_' + key, zero)
        row['refund'] += part.get('refund_out' if entry.kind == 'receivable' else 'refund_in', zero)
    return {
        kind: {name: value if name == 'count' else f'{value:.2f}' for name, value in row.items()}
        for kind, row in totals.items()
    }


class ProjectView(ImportableMixin, ReadView):
    queryset = Project.objects.select_related('customer', 'manager', 'sale', 'pending_sale').prefetch_related('members')
    serializer_class = ProjectSerializer
    write_roles = MANAGERS
    search_fields = ['code', 'name']
    filterset_fields = ['status', 'customer', 'manager', 'project_type']

    def get_permissions(self):
        if self.action == 'progress':
            self.read_roles = OPERATION_ROLES | {'sales_manager'}
        if self.action in {
            'bom_change_preview',
            'revise_bom',
            'clone_bom',
            'import_preview',
            'bom_import_confirm',
            'save_unit_template',
            'import_unit_template',
            'import_quote_bom',
        }:
            self.write_roles = BOM_WRITERS
        elif self.action == 'service':
            self.write_roles = PRODUCTION_MANAGERS
        elif self.action == 'unit_budgets':
            self.read_roles = MONEY_READERS | PURCHASERS
            self.write_roles = MANAGERS
        elif self.action == 'cost_reasons':
            self.read_roles = self.write_roles = PURCHASERS
        elif self.action == 'smart_split':
            self.read_roles = self.write_roles = PURCHASERS
        elif self.action == 'budget_suggestion':
            self.read_roles = self.write_roles = MANAGERS | MONEY_READERS
        return super().get_permissions()

    # BOM 项目入口在分页前分组，保留原始状态和项目读取范围。
    PHASES = {
        'ongoing': ('draft', 'quoted', 'active', 'delivering'),
        'completed': ('warranty', 'closed'),
        'cancelled': ('cancelled',),
    }
    # 列表排序只开放这几种；默认仍按创建倒序。交期为空的项目排在最后。
    ORDERINGS = {
        '-id': ('-id',),
        'phase': (
            Case(When(status__in=PHASES['ongoing'], then=0), When(status__in=PHASES['completed'], then=1), default=2),
            F('due_date').asc(nulls_last=True),
            '-id',
        ),
        'due_date': (F('due_date').asc(nulls_last=True), '-id'),
        '-due_date': (F('due_date').desc(nulls_last=True), '-id'),
        '-task_overdue': ('-task_overdue', F('due_date').asc(nulls_last=True), '-id'),
    }

    def get_queryset(self):
        if self.action == 'progress':
            return progress.readable_projects(self.request.user, super().get_queryset())
        # 列表直接给出任务完成进度和逾期任务数，不必逐个打开项目；已取消和已删除的任务不计入。
        today = timezone.localdate()
        from django.db.models import OuterRef, Subquery, Sum
        from django.db.models.functions import Coalesce

        from ..models import Delivery

        counted = Q(tasks__is_deleted=False, tasks__status__in=['open', 'done'])
        engineering = counted & Q(tasks__kind__in=execution.STAGES)
        batches = Delivery.objects.filter(project_id=OuterRef('pk')).values('project_id')

        def units(rows):
            return Coalesce(Subquery(rows.annotate(total=Sum('quantity')).values('total')), 0)

        queryset = projects_for(self.request.user, super().get_queryset()).annotate(
            shipped_units=units(batches),
            accepted_units=units(batches.filter(accepted_date__isnull=False)),
            engineering_total=Count('tasks', filter=engineering, distinct=True),
            engineering_done=Count('tasks', filter=engineering & Q(tasks__status='done'), distinct=True),
            service_open=Count('tasks', filter=counted & Q(tasks__kind='service', tasks__status='open'), distinct=True),
            task_total=Count('tasks', filter=counted, distinct=True),
            task_done=Count('tasks', filter=counted & Q(tasks__status='done'), distinct=True),
            task_overdue=Count(
                'tasks',
                filter=counted
                & Q(tasks__status='open', tasks__due_date__lt=today)
                & ~Q(status__in=['closed', 'cancelled']),
                distinct=True,
            ),
        )
        params = self.request.query_params
        if self.action == 'list' and str(params.get('include_stock_pool') or '').lower() not in {'true', '1'}:
            queryset = queryset.filter(is_stock_pool=False)
        if self.action == 'list' and (phase := params.get('phase')):
            if phase not in self.PHASES:
                raise ValidationError({'phase': '请选择有效的项目进度。'})
            queryset = queryset.filter(status__in=self.PHASES[phase])
        overdue = params.get('overdue', '')
        if overdue not in {'', 'true', 'false'}:
            raise ValidationError({'overdue': '请选择是否只看有逾期的项目。'})
        if overdue == 'true':
            # 与列表上的风险提示同一口径：有逾期任务，或执行中、交付中且计划交期已过。
            queryset = queryset.filter(
                Q(task_overdue__gt=0) | Q(status__in=['active', 'delivering'], due_date__lt=today)
            )
        ordering = params.get('ordering') or '-id'
        if ordering not in self.ORDERINGS:
            raise ValidationError({'ordering': '请选择有效的排序方式。'})
        # 聚合会丢掉模型默认排序，分页前显式恢复。
        return queryset.order_by(*self.ORDERINGS[ordering])

    @action(detail=False, methods=['get'])
    def gantt(self, request):
        """轻量只读项目排期甘特图与工程师任务负荷统计。"""
        return Response(gantt.timeline(request.user, request.query_params))

    @action(detail=True, methods=['get'])
    def readiness(self, request, pk=None):
        """发货、验收、结项前还差什么；只读，规则与对应动作共用。"""
        return Response(execution.readiness(request.user, self.get_object()))

    @action(detail=True, methods=['get'])
    def attention(self, request, pk=None):
        """项目待办摘要（只读）：一次聚合任务、缺料与按岗位授权的采购计数。"""
        return Response(execution.attention(request.user, self.get_object()))

    @action(detail=True, methods=['get'], url_path='finance-summary')
    def finance_summary(self, request, pk=None):
        project = self.get_object()
        require_project(request.user, project, MONEY_READERS)
        return Response(finance_summary(project))

    @action(detail=True, methods=['get'], url_path='four-flow')
    def four_flow(self, request, pk=None):
        """项目「四流合一」进度视图（只读）：合同/发货/开票/回款 与 采购/收货/收票/付款。"""
        from ..services.four_flow import project_four_flow

        return Response(project_four_flow(request.user, self.get_object()))

    @action(detail=True, methods=['get'])
    def progress(self, request, pk=None):
        return Response(progress.summary(request.user, self.get_object(), request.query_params))

    def create(self, request):
        return Response(projects.create_project(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'], url_path='task-supervisors')
    def task_supervisors(self, request, pk=None):
        return Response(task_supervision.configure(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'])
    def demand(self, request, pk=None):
        project = self.get_object()
        lines = bom.demand(project)
        if project.status in {'closed', 'cancelled'}:
            from ..models import BOMLine
            from ..services.deletions import visible_rows

            visible = set(visible_rows(BOMLine.objects.filter(project=project)).values_list('pk', flat=True))
            lines = [line for line in lines if line['bom_line'] in visible]
        from ..models import RevisionChange

        # 有换版记录时 BOM 页再读取「旧版待处理」，没有就不多发一次请求。
        changes = RevisionChange.objects.filter(project=project).count()
        sale = getattr(project, 'sale', None)
        has_quote_bom = bool(sale and not sale.is_deleted and sale.estimate_bom)
        return Response(
            {
                'revision': bom.revision(project),
                'lines': lines,
                'revision_changes': changes,
                'has_quote_bom': has_quote_bom,
                'kitting': bom.unit_kitting(lines),
            }
        )

    @action(detail=True, methods=['get'], url_path='obsolete-parts')
    def obsolete_parts(self, request, pk=None):
        """换版后的旧版待处理与换版记录：工程师、项目经理、仓管和采购按项目范围读取，不含金额。"""
        project = self.get_object()
        require_project(request.user, project, revisions.PARTS_READERS)
        return Response(
            {
                'parts': revisions.parts(project),
                'changes': revisions.history(project),
                'manager_scrap': procurement_rules.stock_reviewing(),
            }
        )

    @action(detail=True, methods=['get'], url_path='bom-impact')
    def bom_impact(self, request, pk=None):
        project = self.get_object()
        require_project(request.user, project, BOM_WRITERS)
        return Response(bom.impact(project, request.user))

    @action(detail=True, methods=['post'], url_path='bom-change-preview')
    def bom_change_preview(self, request, pk=None):
        require_role(request.user, BOM_WRITERS)
        return Response(bom.preview_revision(request.user, self.get_object(), request.data))

    @action(detail=True, methods=['post'], url_path='revise-bom')
    def revise_bom(self, request, pk=None):
        return Response(bom.revise_bom(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='clone-bom')
    def clone_bom(self, request, pk=None):
        from ..services import engineering

        return Response(engineering.clone_bom(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='save-unit-template')
    def save_unit_template(self, request, pk=None):
        from ..services import unit_templates

        result = unit_templates.save_from_project(request.user, key(request), self.get_object().pk, request.data)
        return Response(result, status=201)

    @action(detail=True, methods=['post'], url_path='import-unit-template')
    def import_unit_template(self, request, pk=None):
        from ..services import unit_templates

        return Response(
            unit_templates.import_to_project(request.user, key(request), self.get_object().pk, request.data)
        )

    @action(detail=True, methods=['post'], url_path='import-quote-bom')
    def import_quote_bom(self, request, pk=None):
        from ..services import unit_templates

        return Response(unit_templates.import_quote_bom(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'])
    def cost(self, request, pk=None):
        project = self.get_object()
        require_project(request.user, project, MONEY_READERS)
        return Response(finance.cost(project))

    @action(detail=True, methods=['get'], url_path='cost-sources')
    def cost_sources(self, request, pk=None):
        require_role(request.user, MONEY_READERS)
        from django.db.models import DecimalField, ExpressionWrapper, F

        from ..models import Entry, StockMove, TimeEntry
        from ..services.common import MATERIAL_KINDS

        project = self.get_object()
        require_project(request.user, project, MONEY_READERS)
        category = request.query_params.get('category', 'materials')
        if category == 'materials':
            records = (
                StockMove.objects.filter(project=project, kind__in=MATERIAL_KINDS)
                .select_related('stock__item')
                .annotate(contribution=-F('value'))
            )

            def describe(row):
                return f'{row.stock.item.name} · {row.reason}'
        elif category == 'purchase_return_variance':
            records = (
                StockMove.objects.filter(project=project, kind__in=['purchase_return', 'receipt_reversal'])
                .select_related('stock__item')
                .annotate(
                    contribution=ExpressionWrapper(-F('value') - F('supplier_credit'), output_field=DecimalField())
                )
            )

            def describe(row):
                return f'{row.stock.item.name} · {row.reason}'
        elif category == 'labor':
            records = (
                TimeEntry.objects.filter(task__project=project)
                .select_related('task', 'user')
                .annotate(contribution=F('cost'))
            )

            def describe(row):
                return f'{row.task.title} · {person_name(row.user, ())} · {row.hours}小时'
        elif category == 'expenses':
            records = Entry.objects.filter(project=project, kind='expense', cancelled=False).annotate(
                contribution=F('amount')
            )

            def describe(row):
                return row.title
        elif category == 'auxiliary':
            from ..services import auxiliary

            page = self.paginate_queryset(auxiliary.project_months(project))
            return self.get_paginated_response(page)
        else:
            raise ValidationError('请选择材料、辅料分摊、人工、费用或退货价差。')
        page = self.paginate_queryset(records.order_by('-contribution', '-pk'))
        return self.get_paginated_response(
            [
                {
                    'id': row.pk,
                    'description': describe(row),
                    'amount': str(row.contribution),
                    # 材料按出入库的业务日期显示，补录的领料不记成登记当天。
                    'date': getattr(row, 'received_date', None) or row.created_at,
                }
                for row in page
            ]
        )

    @action(detail=True, methods=['get', 'post'], url_path='unit-budgets')
    def unit_budgets(self, request, pk=None):
        from ..services import unit_budgets

        project = self.get_object()
        if request.method == 'POST':
            unit_budgets.revise(request.user, key(request), project.pk, request.data)
            project.refresh_from_db()
        return Response(unit_budgets.report(request.user, project))

    @action(detail=True, methods=['get'], url_path='cost-analysis')
    def cost_analysis(self, request, pk=None):
        require_role(request.user, MONEY_READERS)
        project = self.get_object()
        require_project(request.user, project, MONEY_READERS)
        report = budgets.analysis(project)
        if project.forecast_at and not report['forecast_stale']:
            from ..models import Entry, StockMove, TimeEntry

            report['forecast_stale'] = (
                project.purchases.filter(updated_at__gt=project.forecast_at).exists()
                or StockMove.objects.filter(project=project, created_at__gt=project.forecast_at).exists()
                or TimeEntry.objects.filter(task__project=project, created_at__gt=project.forecast_at).exists()
                or Entry.objects.filter(project=project, kind='expense', updated_at__gt=project.forecast_at).exists()
                or project.bom_lines.filter(updated_at__gt=project.forecast_at).exists()
            )
        from ..services import cost_reasons
        from ..services.performance import performance

        report['materials_split'] = cost_reasons.split(project, report['rows'][0], Decimal(report['auxiliary_total']))
        if cost_reasons.can_mark(request.user, project):
            report['materials_split']['suggested'] = cost_reasons.form(request.user, project, {})['count']
        report['performance'] = performance(project, report)
        return Response(report)

    @action(detail=True, methods=['get', 'post'], url_path='cost-reasons')
    def cost_reasons(self, request, pk=None):
        from ..services import cost_reasons

        project = self.get_object()
        if request.method == 'POST':
            return Response(cost_reasons.mark(request.user, key(request), project.pk, request.data))
        return Response(cost_reasons.form(request.user, project, request.query_params))

    @action(detail=True, methods=['get'], url_path='variance-analysis')
    def variance_analysis(self, request, pk=None):
        """项目超支归因与工程变更损失账（只读，限金额可读岗位）。"""
        from ..services import variance_borrowing

        return Response(variance_borrowing.project_variance(request.user, self.get_object()))

    @action(detail=True, methods=['get'], url_path='bom-borrowing')
    def bom_borrowing(self, request, pk=None):
        """跨项目同料借调与在库替代料视图（只读，不含成本金额）。"""
        from ..services import variance_borrowing

        return Response(variance_borrowing.bom_borrowing(request.user, self.get_object(), request.query_params))

    @action(detail=True, methods=['post'], url_path='budget')
    def budget(self, request, pk=None):
        return Response(budgets.revise(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get', 'post'], url_path='budget-suggestion')
    def budget_suggestion(self, request, pk=None):
        from ..services import budget_ai

        if request.method == 'POST':
            use_ai = bool(request.data.get('use_ai', True))
        else:
            use_ai = str(request.query_params.get('use_ai') or '').lower() in {'1', 'true'}
        return Response(budget_ai.suggest_budget(request.user, self.get_object().pk, use_ai=use_ai))

    @action(detail=True, methods=['get', 'post'], url_path='smart-split')
    def smart_split(self, request, pk=None):
        from ..services import smart_supply

        project_id = self.get_object().pk
        if request.method == 'POST':
            return Response(smart_supply.apply_smart_split(request.user, key(request), project_id, request.data))
        return Response(smart_supply.smart_split(request.user, project_id))

    @action(detail=True, methods=['post'])
    def forecast(self, request, pk=None):
        return Response(budgets.forecast(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='import-preview', parser_classes=[MultiPartParser])
    def import_preview(self, request, pk=None):
        if set(request.data) - {'file', 'mapping'} or len(request.FILES.getlist('file')) != 1:
            raise ValidationError({'file': '请提交一个表格文件。'})
        return Response(
            bom_material_import.preview(
                request.user, self.get_object(), request.FILES['file'], mapping=request.data.get('mapping')
            )
        )

    @action(detail=True, methods=['post'], url_path='bom-import-confirm')
    def bom_import_confirm(self, request, pk=None):
        return Response(bom_material_import.confirm(request.user, self.get_object(), request.data))

    @action(detail=False, methods=['get'], url_path='bom-template')
    def bom_template(self, request):
        require_role(request.user, BOM_WRITERS)
        from ..services.import_guides import BOM_COLUMNS, guide, template_document

        return template_document(
            'bom-template', guide('bom', BOM_COLUMNS), request.query_params.get('file_format', 'csv')
        )

    @action(detail=True, methods=['post'])
    def edit(self, request, pk=None):
        return Response(corrections.edit_project(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='pending-sale')
    def pending_sale(self, request, pk=None):
        return Response(corrections.pending_sale(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='change-code')
    def change_code(self, request, pk=None):
        return Response(corrections.change_code(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return Response(corrections.cancel_project(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        return Response(corrections.reopen_project(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        return Response(execution.close(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def carry_delivery(self, request, pk=None):
        return Response(execution.carry_delivery(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def ship(self, request, pk=None):
        return Response(execution.ship(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def service(self, request, pk=None):
        return Response(execution.service(request.user, key(request), self.get_object().pk, request.data))
