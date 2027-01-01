"""项目执行：项目、任务、工时、交付与附件。"""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel, ImmutableLedger
from apps.core.workflow import StatusFlow, StatusFlowError

from .fields import money


class Project(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '项目'
    STATUS_FLOW = {
        'draft': {'active', 'cancelled', 'quoted'},
        'quoted': {'active', 'cancelled', 'draft'},
        'active': {'cancelled', 'delivering', 'draft', 'quoted', 'closed'},
        # 发货、验收登记错了可以撤销，退回上一步重新登记。
        'delivering': {'warranty', 'active'},
        'warranty': {'closed', 'delivering', 'active'},
        'closed': {'warranty', 'active'},
        'cancelled': {'active', 'draft', 'quoted'},
    }

    class Status(models.TextChoices):
        DRAFT = 'draft', '需求中'
        QUOTED = 'quoted', '已报价'
        ACTIVE = 'active', '执行中'
        DELIVERING = 'delivering', '交付中'
        WARRANTY = 'warranty', '已验收'
        CLOSED = 'closed', '已结项'
        CANCELLED = 'cancelled', '已取消'

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=150)

    class Type(models.TextChoices):
        SALES = 'sales', '销售项目'
        TRADE = 'trade', '代采购项目'
        RESEARCH = 'research', '内部研发'
        TRIAL = 'trial', '试制项目'
        SELF_USE = 'self_use', '自用项目'
        PRESALE = 'presale', '售前项目'

    # 有客户合同、须发货签收的类型；其余类型内部结项。
    DELIVERY_TYPES = (Type.SALES, Type.TRADE)

    # 签约前只在项目侧记下销售单，不授予销售详情访问权，也不参与已签合同和应收计算。
    pending_sale = models.OneToOneField(
        'SalesOrder', models.PROTECT, related_name='pending_project', null=True, blank=True
    )
    project_type = models.CharField(max_length=16, choices=Type.choices, default=Type.SALES)
    customer = models.ForeignKey('Partner', models.PROTECT, related_name='projects', null=True, blank=True)

    @property
    def requires_delivery(self):
        return self.project_type in self.DELIVERY_TYPES

    @property
    def is_trade(self):
        """代采购：只买来交给客户，不做设计、装配和调试，也没有 BOM。"""
        return self.project_type == self.Type.TRADE

    @property
    def customer_name(self):
        return self.customer.name if self.customer_id else ''

    def save(self, *args, **kwargs):
        # 直接结项和重开执行仅用于非交付项目，销售项目仍须经过交付和验收。
        before = getattr(self, '_status_loaded', None)
        after = self.__dict__.get('status')
        if before and after and before != after:
            direct = {before, after} == {'active', 'closed'}
            delivery = bool({before, after} & {'delivering', 'warranty'})
            if (direct and self.requires_delivery) or (delivery and not self.requires_delivery):
                raise StatusFlowError(self.status_flow_message(before, after))
        return super().save(*args, **kwargs)

    manager = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='managed_projects')
    members = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name='projects', db_table='lean_project_member')
    kickoff_date = models.DateField(null=True, blank=True)
    task_supervisors = models.JSONField(default=dict, blank=True)
    supervisor_revision = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    requirements = models.TextField(blank=True)
    due_date = models.DateField(null=True, blank=True)
    equipment_quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    warranty_months = models.PositiveIntegerField(default=12)
    close_reason = models.TextField(blank=True)
    budget_materials = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    budget_labor = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    budget_expenses = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    budget_revision = models.PositiveIntegerField(default=0)
    budget_changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+'
    )
    remaining_labor = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    remaining_expenses = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    forecast_revision = models.PositiveIntegerField(default=0)
    remaining_materials = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    forecast_at = models.DateTimeField(null=True, blank=True)
    forecast_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    # BOM 单元预算 {单元名: 金额字符串}；只用于按单元对照采购占用，不参与采购审批拦截。
    unit_budgets = models.JSONField(default=dict, blank=True)
    # 公共安全库存备库虚拟项目：用于承接标准件安全库存补货采购，不参与客户项目利润表。
    is_stock_pool = models.BooleanField(default=False)

    class Meta(BaseModel.Meta):
        db_table = 'lean_project'
        constraints = [
            models.CheckConstraint(
                condition=Q(project_type__in=['sales', 'trade'], customer__isnull=False)
                | Q(
                    project_type__in=['research', 'trial', 'self_use', 'presale'],
                    is_stock_pool=False,
                    status__in=['active', 'closed', 'cancelled'],
                ),
                name='lean_project_delivery_type',
            ),
            models.CheckConstraint(condition=Q(equipment_quantity__gt=0), name='lean_equipment_positive'),
            models.UniqueConstraint(
                fields=['is_stock_pool'],
                condition=Q(is_stock_pool=True, is_deleted=False),
                name='lean_single_stock_pool',
            ),
            models.CheckConstraint(
                condition=Q(budget_materials__isnull=True, budget_labor__isnull=True, budget_expenses__isnull=True)
                | Q(
                    budget_materials__isnull=False,
                    budget_materials__gte=0,
                    budget_labor__isnull=False,
                    budget_labor__gte=0,
                    budget_expenses__isnull=False,
                    budget_expenses__gte=0,
                ),
                name='lean_project_budget_valid',
            ),
        ]

    # Read-only projections: commercial facts belong to the sales order.
    @property
    def quote_amount(self):
        return self.sale.quote_amount if hasattr(self, 'sale') else Decimal('0.00')

    @property
    def contract_amount(self):
        return self.sale.contract_amount if hasattr(self, 'sale') else Decimal('0.00')

    @property
    def contract_date(self):
        return self.sale.contract_date if hasattr(self, 'sale') else None


class Delivery(BaseModel):
    historical_reference = models.CharField(max_length=120, blank=True, default='')
    material_requirements = models.JSONField(null=True, blank=True)
    code = models.CharField(max_length=30, unique=True)
    project = models.ForeignKey(Project, models.PROTECT, related_name='deliveries')
    # 设备项目为本批台数；代采购项目按货物发货，最后一批记合同数量，之前各批记 0，「全部发完」的判断因此通用。
    quantity = models.PositiveIntegerField()
    # 供应商直发客户：没有经过仓库，登记客户签收时同时完成采购收货和出库。
    direct = models.BooleanField(default=False)
    signed_by = models.CharField(max_length=80, blank=True, default='')
    sign_document = models.OneToOneField(
        'Document', models.PROTECT, null=True, blank=True, related_name='signed_delivery'
    )
    # 直发时生成的出库单和收货流水 {slip, receipts}，登记错了据此一起冲回。
    direct_source = models.JSONField(null=True, blank=True)
    shipped_date = models.DateField()
    accepted_date = models.DateField(null=True, blank=True)
    warranty_until = models.DateField(null=True, blank=True)
    serial_numbers = models.TextField(blank=True, default='')
    logistics_info = models.CharField(max_length=500, blank=True, default='')
    # 送货单上的收货信息：未填时送货单先带出同项目上一批或客户档案的，保存后以这里为准，不回写客户档案。
    receiver_company = models.CharField(max_length=150, blank=True, default='')
    receiver_name = models.CharField(max_length=80, blank=True, default='')
    receiver_phone = models.CharField(max_length=50, blank=True, default='')
    receiver_address = models.CharField(max_length=250, blank=True, default='')
    note = models.CharField(max_length=500, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_delivery'
        constraints = [models.CheckConstraint(condition=Q(quantity__gte=0), name='lean_delivery_positive')]


class DeliveryPunchItem(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '整改项'
    STATUS_FLOW = {
        'open': {'closed'},
        'closed': {'open'},
    }
    """出厂预验收 (FAT) 与现场终验收 (SAT) 整改清单。"""

    class Stage(models.TextChoices):
        FAT = 'fat', '出厂预验收 (FAT)'
        SAT = 'sat', '现场终验收 (SAT)'

    class Status(models.TextChoices):
        OPEN = 'open', '待整改'
        CLOSED = 'closed', '已关闭'

    delivery = models.ForeignKey(Delivery, models.PROTECT, related_name='punch_items')
    stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.FAT)
    title = models.CharField(max_length=200)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    closed_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')
    due_date = models.DateField(null=True, blank=True)
    # 带遗留发货时生成：来自未完成的任务或没发齐的物料；任务完成、补领到位后自动关闭。
    task = models.ForeignKey('Task', models.PROTECT, null=True, blank=True, related_name='punch_items')
    item = models.ForeignKey('Item', models.PROTECT, null=True, blank=True, related_name='+')
    # 发货时缺的数量；累计领料达到 required_quantity 即补齐，补齐的数量记入 supplied_quantity，视同已随批次交付。
    quantity = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    required_quantity = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    supplied_quantity = models.DecimalField(max_digits=14, decimal_places=3, default=0)

    class Meta(BaseModel.Meta):
        db_table = 'lean_delivery_punch_item'
        indexes = [models.Index(fields=['delivery', 'status'], name='lean_punch_deliv_status')]


class Task(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '任务'
    STATUS_FLOW = {
        'open': {'cancelled', 'done'},
        'done': {'cancelled', 'open'},
        'cancelled': {'open'},
    }

    class Discipline(models.TextChoices):
        MECHANICAL = 'mechanical', '机械'
        ELECTRICAL = 'electrical', '电气'
        PURCHASING = 'purchasing', '采购'
        PRODUCTION = 'production', '生产'
        DELIVERY = 'delivery', '交付与验收'

    class Kind(models.TextChoices):
        DESIGN = 'design', '设计'
        PURCHASE = 'purchase', '采购'
        SHIPPING = 'shipping', '发货'
        SITE = 'site', '客户终验收'
        ASSEMBLY = 'assembly', '装配'
        TEST = 'test', '调试'
        INSTALL = 'install', '安装'
        ACCEPTANCE = 'acceptance', '验收'
        SERVICE = 'service', '售后'

    class Status(models.TextChoices):
        OPEN = 'open', '待完成'
        DONE = 'done', '已完成'
        CANCELLED = 'cancelled', '已取消'

    project = models.ForeignKey(Project, models.PROTECT, related_name='tasks')
    delivery = models.ForeignKey(Delivery, models.PROTECT, null=True, blank=True, related_name='tasks')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    milestone = models.CharField(max_length=40, blank=True, default='')
    discipline = models.CharField(max_length=20, choices=Discipline.choices, default='mechanical')
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    # 旧接口的单执行人作为首个成员保留，其余成员不重复存储。
    co_assignees = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name='coassigned_tasks')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    due_date = models.DateField(null=True, blank=True)
    # 可选计划交付批次号（1..99）：多台套分批交付项目可把二批及后续装配/调试任务标为 2/3...，
    # 不再阻塞第 1 批发货；留空表示全项目通用任务（与既有规则完全一致）。
    batch_no = models.PositiveSmallIntegerField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_date = models.DateField(null=True, blank=True)
    started_date = models.DateField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    service_date = models.DateField(null=True, blank=True)

    def assigned_people(self):
        return [self.assignee, *self.co_assignees.all()]

    def is_assigned_to(self, user):
        return self.assignee_id == user.pk or any(person.pk == user.pk for person in self.co_assignees.all())

    class Meta(BaseModel.Meta):
        db_table = 'lean_task'
        constraints = [
            models.UniqueConstraint(
                fields=['project', 'milestone'],
                # 已取消的任务不再占用节点：项目经理取消填错的节点后可以重新创建。
                condition=Q(is_deleted=False) & ~Q(milestone='') & ~Q(status='cancelled'),
                name='lean_task_project_milestone',
            ),
            models.CheckConstraint(
                condition=Q(batch_no__isnull=True) | Q(batch_no__gte=1, batch_no__lte=99),
                name='lean_task_batch_no_range',
            ),
        ]
        indexes = [
            # 工作台按「我参与的项目 + 我 + 待完成」取待办；阶段完工判定按项目 + 阶段取。
            models.Index(
                fields=['project', 'assignee', 'status'], condition=Q(is_deleted=False), name='lean_task_todo'
            ),
            models.Index(fields=['project', 'kind', 'status'], condition=Q(is_deleted=False), name='lean_task_stage'),
        ]


class TaskNotice(BaseModel):
    task = models.ForeignKey(Task, models.PROTECT, related_name='notices')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='+')
    message = models.CharField(max_length=1000)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_task_notice'
        indexes = [models.Index(fields=['recipient', 'read_at'], name='lean_task_notice_unread')]


class TimeEntry(ImmutableLedger):
    task = models.ForeignKey(Task, models.PROTECT, related_name='time_entries')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    date = models.DateField()
    hours = models.DecimalField(max_digits=6, decimal_places=2)
    hourly_cost = money()
    cost = money()
    reason = models.CharField(max_length=500)
    reversal_of = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='reversal')
    correction_of = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='correction')

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_time_entry'
        # 每次登记或更正工时都要汇总此人当天的净工时。
        indexes = [models.Index(fields=['user', 'date'], condition=Q(is_deleted=False), name='lean_time_user_date')]
        constraints = [
            models.CheckConstraint(
                condition=~Q(hours=0) & Q(hours__gte=-24, hours__lte=24, hourly_cost__gte=0),
                name='lean_time_hours_range',
            )
        ]


class TimeDraft(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '工时草稿'
    STATUS_FLOW = {
        'pending': {'confirmed', 'rejected'},
        'confirmed': set(),
        'rejected': set(),
    }
    """员工自助工时填报草稿：经对应专业主管或项目经理批量确认后原子落为不可变 TimeEntry，不影响工时账本不可变性。"""

    class Status(models.TextChoices):
        PENDING = 'pending', '待确认'
        CONFIRMED = 'confirmed', '已确认入账'
        REJECTED = 'rejected', '已驳回'

    task = models.ForeignKey(Task, models.PROTECT, related_name='time_drafts')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='time_drafts')
    date = models.DateField()
    hours = models.DecimalField(max_digits=6, decimal_places=2)
    reason = models.CharField(max_length=500, blank=True, default='')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=300, blank=True, default='')
    time_entry = models.OneToOneField(TimeEntry, models.PROTECT, null=True, blank=True, related_name='draft')

    class Meta(BaseModel.Meta):
        db_table = 'lean_time_draft'
        indexes = [models.Index(fields=['status', 'date'], name='lean_time_draft_status_date')]
        constraints = [
            models.CheckConstraint(
                condition=Q(hours__gt=0, hours__lte=24),
                name='lean_time_draft_hours_range',
            )
        ]


class Document(BaseModel):
    class Category(models.TextChoices):
        DRAWING = 'drawing', '图纸'
        CONTRACT = 'contract', '合同'
        RECEIPT = 'receipt', '结算凭证'
        DELIVERY = 'delivery', '交付验收'
        OTHER = 'other', '其他'

    project = models.ForeignKey(Project, models.PROTECT, related_name='documents', null=True, blank=True)
    sale = models.ForeignKey('SalesOrder', models.PROTECT, related_name='documents', null=True, blank=True)
    purchase = models.ForeignKey('PurchaseOrder', models.PROTECT, related_name='documents', null=True, blank=True)
    hr_request = models.ForeignKey('HRRequest', models.PROTECT, related_name='documents', null=True, blank=True)
    expense_claim = models.ForeignKey('ExpenseClaim', models.PROTECT, related_name='documents', null=True, blank=True)
    item = models.ForeignKey('Item', models.PROTECT, related_name='documents', null=True, blank=True)
    category = models.CharField(max_length=20, choices=Category.choices)
    file = models.FileField(upload_to='protected/%Y/%m/')
    original_name = models.CharField(max_length=250)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField()

    class Meta(BaseModel.Meta):
        db_table = 'lean_document'
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(
                        project__isnull=False,
                        sale__isnull=True,
                        purchase__isnull=True,
                        hr_request__isnull=True,
                        expense_claim__isnull=True,
                        item__isnull=True,
                    )
                    | Q(
                        project__isnull=True,
                        sale__isnull=False,
                        purchase__isnull=True,
                        hr_request__isnull=True,
                        expense_claim__isnull=True,
                        item__isnull=True,
                    )
                    | Q(
                        project__isnull=True,
                        sale__isnull=True,
                        purchase__isnull=False,
                        hr_request__isnull=True,
                        expense_claim__isnull=True,
                        item__isnull=True,
                    )
                    | Q(
                        project__isnull=True,
                        sale__isnull=True,
                        purchase__isnull=True,
                        hr_request__isnull=False,
                        expense_claim__isnull=True,
                        item__isnull=True,
                    )
                    | Q(
                        project__isnull=True,
                        sale__isnull=True,
                        purchase__isnull=True,
                        hr_request__isnull=True,
                        expense_claim__isnull=False,
                        item__isnull=True,
                    )
                    | Q(
                        project__isnull=True,
                        sale__isnull=True,
                        purchase__isnull=True,
                        hr_request__isnull=True,
                        expense_claim__isnull=True,
                        item__isnull=False,
                    )
                ),
                name='lean_document_one_owner',
            )
        ]
