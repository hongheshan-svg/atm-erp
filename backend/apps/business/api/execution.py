from django.db.models import Count, Q, Sum
from django_filters import rest_framework as filters
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.core.permissions import (
    MANAGERS,
    PRODUCTION_MANAGERS,
    projects_for,
)
from apps.core.views import company_header

from ..models import (
    Delivery,
    Item,
    Project,
    Task,
    TimeEntry,
)
from ..serializers import (
    DeliverySerializer,
    TaskSerializer,
    TimeSerializer,
)
from ..services import corrections, deletions, delivery_corrections, delivery_ledger, execution, milestones, time_drafts
from ..services.common import identity
from ..services.task_supervision import supervised_tasks
from ..task_milestones import PHASES, ordered_tasks
from .common import ImportableMixin, ReadView, key


class TaskFilter(filters.FilterSet):
    assignee = filters.NumberFilter(method='filter_assignee')
    supervisor = filters.NumberFilter(method='filter_supervisor')
    # 「进行中」只是未完成任务里已记录实际开始日期的那部分，不新增状态值。
    started = filters.BooleanFilter(method='filter_started')
    # 任务列表「全部」默认不显示已取消的任务；「已取消」页签用 status=cancelled 单独查看。
    hide_cancelled = filters.BooleanFilter(method='filter_hide_cancelled')
    # 项目处于执行中、交付中或已验收（与 TaskSerializer.can_confirm 的项目状态口径一致）：
    # 主管代录工时入口按它取任务，不会因草稿、报价项目的任务排在前面而误判没有可确认任务。
    project_open = filters.BooleanFilter(method='filter_project_open')

    def filter_hide_cancelled(self, queryset, name, value):
        return queryset.exclude(status='cancelled') if value else queryset

    def filter_started(self, queryset, name, value):
        return queryset.filter(status='open', started_date__isnull=not value)

    def filter_project_open(self, queryset, name, value):
        scope = Q(project__status__in=execution.OPEN_PROJECT)
        return queryset.filter(scope) if value else queryset.exclude(scope)

    def filter_supervisor(self, queryset, name, value):
        return supervised_tasks(
            identity(value, 'supervisor'), queryset.exclude(project__status__in=['closed', 'cancelled'])
        )

    def filter_assignee(self, queryset, name, value):
        person = identity(value, 'assignee')
        return queryset.filter(Q(assignee_id=person) | Q(co_assignees__pk=person)).distinct()

    class Meta:
        model = Task
        # kind__in：工作台「生产与售后派工」按装配、调试、安装、售后多类任务一起列出，与工作台计数同一口径。
        fields = {
            'project': ['exact'],
            'kind': ['exact', 'in'],
            'milestone': ['exact'],
            'status': ['exact'],
            'assignee': ['exact'],
            'delivery': ['exact'],
        }


class TaskView(ImportableMixin, ReadView):
    queryset = execution.with_task_flags(
        Task.objects.select_related('assignee', 'project', 'delivery', 'entry').prefetch_related(
            'project__members', 'co_assignees'
        )
    )
    serializer_class = TaskSerializer
    filterset_class = TaskFilter
    search_fields = [
        'title',
        'project__code',
        'project__name',
        'assignee__display_name',
        'assignee__username',
        'co_assignees__display_name',
        'co_assignees__username',
    ]
    sortable = {
        'title': 'title',
        'status': 'status',
        'due_date': 'due_date',
        'assignee_name': 'assignee__display_name',
        'project_name': 'project__name',
    }

    def get_queryset(self):
        queryset = super().get_queryset().filter(project__in=projects_for(self.request.user, Project.objects.all()))
        phase = self.request.query_params.get('phase')
        if phase:
            if phase not in dict(PHASES):
                raise ValidationError({'phase': '请选择有效的项目阶段。'})
            kinds = [phase, 'install', 'acceptance'] if phase == 'site' else [phase]
            queryset = queryset.filter(kind__in=kinds)
        return ordered_tasks(queryset)

    def create(self, request):
        return Response(execution.create_task(request.user, key(request), request.data), status=201)

    @action(detail=False, methods=['post'], url_path='remove-cancelled')
    def remove_cancelled(self, request):
        """项目经理或任务创建人删除本项目已取消的任务（管理员的批量删除仍走 deletions）。"""
        return Response(deletions.remove(request, key(request), request.data, task_owners=True))

    @action(detail=False, methods=['get'], url_path='milestone-template')
    def milestone_template(self, request):
        return Response(milestones.template(request.user, request.query_params.get('project')))

    @action(detail=False, methods=['get'], url_path='milestone-summary')
    def milestone_summary(self, request):
        return Response(milestones.summary(request.user, request.query_params.get('project')))

    @action(detail=False, methods=['post'], url_path='apply-milestones')
    def apply_milestones(self, request):
        return Response(milestones.apply_template(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'])
    def complete(self, request, pk=None):
        return Response(execution.complete_task(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def start(self, request, pk=None):
        return Response(execution.start_task(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='start-date')
    def start_date(self, request, pk=None):
        return Response(
            execution.start_task(request.user, key(request), self.get_object().pk, request.data, amend=True)
        )

    @action(detail=True, methods=['post'], url_path='completion-date')
    def completion_date(self, request, pk=None):
        return Response(execution.amend_task_completion(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def time(self, request, pk=None):
        return Response(execution.log_time(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'], url_path='time-records')
    def time_records(self, request, pk=None):
        task = self.get_object()
        # 已移出默认列表的流水仍是原始事实；任务核对需展示它们，才能解释净工时。
        records = (
            TimeEntry.objects.filter(task=task)
            .select_related('user', 'task__project', 'reversal')
            .prefetch_related('task__project__members')
            .annotate(archived=deletions.removed(TimeEntry))
        )
        totals = records.aggregate(total=Sum('hours'), mine=Sum('hours', filter=Q(user=request.user)))
        mine = request.query_params.get('mine', 'false')
        if mine not in {'true', 'false'}:
            raise ValidationError({'mine': '请选择是否只看本人工时。'})
        if mine == 'true':
            records = records.filter(user=request.user)
        page = self.paginate_queryset(records.order_by('-created_at', '-pk'))
        response = self.get_paginated_response(
            TimeSerializer(page, many=True, context=self.get_serializer_context()).data
        )
        response.data['summary'] = {
            'task_title': task.title,
            'logged_hours': str(totals['total'] or execution.ZERO),
            'my_hours': str(totals['mine'] or execution.ZERO),
        }
        return response

    @action(detail=True, methods=['post'])
    def edit(self, request, pk=None):
        return Response(execution.edit_task(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def reschedule(self, request, pk=None):
        return Response(execution.reschedule_task(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def assign(self, request, pk=None):
        return Response(
            corrections.change_task(request.user, key(request), self.get_object().pk, request.data, 'assign')
        )

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return Response(
            corrections.change_task(request.user, key(request), self.get_object().pk, request.data, 'cancel')
        )

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        return Response(
            corrections.change_task(request.user, key(request), self.get_object().pk, request.data, 'reopen')
        )


class DeliveryFilter(filters.FilterSet):
    accepted = filters.BooleanFilter(field_name='accepted_date', lookup_expr='isnull', exclude=True)

    class Meta:
        model = Delivery
        fields = ['project']


class TimeFilter(filters.FilterSet):
    date_from = filters.DateFilter(field_name='date', lookup_expr='gte')
    date_to = filters.DateFilter(field_name='date', lookup_expr='lte')

    class Meta:
        model = TimeEntry
        fields = ['task', 'task__project', 'user', 'date']


class DeliveryView(ImportableMixin, ReadView):
    # 批次状态、安装人和验收负责人取自本批的安装、验收任务，一次预取。
    queryset = (
        Delivery.objects.select_related('project__customer')
        .prefetch_related('tasks__assignee', 'tasks__co_assignees')
        .annotate(
            open_punch_count=Count(
                'punch_items', filter=Q(punch_items__status='open', punch_items__is_deleted=False), distinct=True
            ),
            total_punch_count=Count('punch_items', filter=Q(punch_items__is_deleted=False), distinct=True),
        )
        .order_by('-id')
    )
    serializer_class = DeliverySerializer
    filterset_class = DeliveryFilter
    search_fields = [
        'code',
        'project__code',
        'project__name',
        'project__customer__name',
        'serial_numbers',
        'logistics_info',
        'note',
    ]

    def get_permissions(self):
        if self.action == 'ledger':
            self.read_roles = delivery_ledger.LEDGER_READERS
        elif self.action in {'ship_date', 'undo'}:
            self.read_roles = self.write_roles = MANAGERS
        elif self.action in {'metadata', 'punch_items', 'punch_toggle', 'punch_edit', 'punch_remove'}:
            self.write_roles = PRODUCTION_MANAGERS
        return super().get_permissions()

    def get_queryset(self):
        return super().get_queryset().filter(project__in=projects_for(self.request.user, Project.objects.all()))

    @action(detail=False, methods=['get'])
    def ledger(self, request):
        """跨项目已交付设备与质保到期台账（按角色范围过滤，支持客户、质保状态与序列号检索）。"""
        return Response(delivery_ledger.ledger(request.user, request.query_params))

    @action(detail=True, methods=['post'])
    def accept(self, request, pk=None):
        return Response(execution.accept(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def metadata(self, request, pk=None):
        """维护设备序列号与物流信息。"""
        return Response(delivery_ledger.update_metadata(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get', 'post'], url_path='ship-date')
    def ship_date(self, request, pk=None):
        """更正登记错误的发货日期；GET 返回允许范围和受影响的收款节点。"""
        delivery = self.get_object()
        if request.method == 'POST':
            return Response(delivery_ledger.correct_ship_date(request.user, key(request), delivery.pk, request.data))
        return Response(delivery_ledger.ship_date_check(delivery))

    @action(detail=True, methods=['get'], url_path='corrections')
    def corrections(self, request, pk=None):
        """登记错了能怎么改：撤销验收、撤销发货、取消全部发完各自的拦截原因和影响。"""
        return Response(delivery_corrections.preview(self.get_object()))

    @action(detail=True, methods=['post'], url_path=r'undo-(?P<step>accept|ship|finish)')
    def undo(self, request, pk=None, step=None):
        action = {
            'accept': delivery_corrections.undo_accept,
            'ship': delivery_corrections.undo_ship,
            'finish': delivery_corrections.undo_finish,
        }[step]
        return Response(action(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path=r'punch-items/(?P<item_id>[0-9]+)/edit')
    def punch_edit(self, request, pk=None, item_id=None):
        return Response(
            delivery_corrections.edit_punch(request.user, key(request), self.get_object().pk, item_id, request.data)
        )

    @action(detail=True, methods=['post'], url_path=r'punch-items/(?P<item_id>[0-9]+)/remove')
    def punch_remove(self, request, pk=None, item_id=None):
        return Response(
            delivery_corrections.edit_punch(
                request.user, key(request), self.get_object().pk, item_id, request.data, remove=True
            )
        )

    @action(detail=True, methods=['get', 'post'], url_path='punch-items')
    def punch_items(self, request, pk=None):
        delivery = self.get_object()
        if request.method == 'POST':
            return Response(
                delivery_ledger.add_punch(request.user, key(request), delivery.pk, request.data), status=201
            )
        return Response({'results': delivery_ledger.punch_rows(delivery)})

    @action(detail=True, methods=['post'], url_path=r'punch-items/(?P<item_id>[0-9]+)/toggle')
    def punch_toggle(self, request, pk=None, item_id=None):
        return Response(
            delivery_ledger.toggle_punch(request.user, key(request), self.get_object().pk, item_id, request.data)
        )

    @action(detail=True, methods=['get'], url_path='print-sheet')
    def print_sheet(self, request, pk=None):
        """A4 设备发货/装箱及 FAT/SAT 验收单打印数据。"""
        delivery = self.get_object()
        raw_materials = delivery.material_requirements or []
        item_ids = [int(row['item']) for row in raw_materials if row.get('item')]
        items_map = Item.all_objects.in_bulk(item_ids)
        materials = []
        for row in raw_materials:
            item = items_map.get(int(row['item'])) if row.get('item') else None
            materials.append(
                {
                    'item': row.get('item'),
                    'item_code': item.code if item else '',
                    'item_name': item.name if item else '',
                    'specification': item.specification if item else '',
                    'brand': item.brand if item else '',
                    'drawing_number': item.drawing_number if item else '',
                    'drawing_revision': item.drawing_revision if item else '',
                    'unit': item.unit if item else '',
                    'quantity': str(row.get('quantity', '')),
                }
            )
        serialized = DeliverySerializer(delivery, context=self.get_serializer_context()).data
        return Response(
            {
                'company': company_header(),
                'delivery': serialized,
                'project': {
                    'id': delivery.project_id,
                    'code': delivery.project.code,
                    'name': delivery.project.name,
                    'warranty_months': delivery.project.warranty_months,
                    'equipment_quantity': delivery.project.equipment_quantity,
                },
                'customer': {
                    'id': delivery.project.customer_id,
                    'code': delivery.project.customer.code,
                    'name': delivery.project.customer.name,
                    'contact': delivery.project.customer.contact,
                    'phone': delivery.project.customer.phone,
                    'address': delivery.project.customer.address,
                },
                'materials': materials,
                'punch_items': delivery_ledger.punch_rows(delivery),
            }
        )


class TimeView(ImportableMixin, ReadView):
    queryset = TimeEntry.objects.select_related('user', 'task__project', 'reversal').prefetch_related(
        'task__project__members'
    )
    serializer_class = TimeSerializer
    filterset_class = TimeFilter
    search_fields = [
        'task__title',
        'task__project__code',
        'task__project__name',
        'user__display_name',
        'user__username',
        'reason',
    ]

    def get_permissions(self):
        if self.action == 'attendance_compare':
            self.read_roles = time_drafts.COMPARE_READERS
        return super().get_permissions()

    def get_queryset(self):
        return super().get_queryset().filter(task__project__in=projects_for(self.request.user, Project.objects.all()))

    @action(detail=False, methods=['get', 'post'], url_path='self-drafts')
    def self_drafts(self, request):
        if request.method == 'POST':
            return Response(time_drafts.submit_draft(request.user, key(request), request.data), status=201)
        return Response(time_drafts.list_drafts(request.user, request.query_params))

    @action(detail=False, methods=['post'], url_path='confirm-batch')
    def confirm_batch(self, request):
        return Response(time_drafts.confirm_batch(request.user, key(request), request.data))

    @action(detail=False, methods=['get'], url_path='attendance-compare')
    def attendance_compare(self, request):
        return Response(time_drafts.attendance_compare(request.user, request.query_params))

    @action(detail=True, methods=['post'])
    def amend(self, request, pk=None):
        return Response(execution.amend_time(request.user, key(request), self.get_object().pk, request.data))
