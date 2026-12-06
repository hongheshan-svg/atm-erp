from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.indexes import HashIndex
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import CharField, F, Func, Q, Value
from django.db.models.functions import Lower

from apps.core.models import BaseModel, ImmutableLedger, LedgerModel


def comparison_expression(field):
    """物料查重用的规范化文本：全角 ASCII 转半角、去掉全部空白、转小写。

    查重查询（services.masterdata）与下方函数索引共用这一表达式，数据库才能按索引精确匹配；
    TRANSLATE、REGEXP_REPLACE 和 LOWER 都是不可变函数，可以建函数索引。最终身份核对仍使用完整字段。
    """
    translated = Func(
        field,
        Value(''.join(chr(i) for i in range(0xFF01, 0xFF5F)) + '\u3000'),
        Value(''.join(chr(i) for i in range(0x21, 0x7F)) + ' '),
        function='TRANSLATE',
        output_field=CharField(),
    )
    return Lower(
        Func(
            translated,
            Value('[[:space:]]+'),
            Value(''),
            Value('g'),
            function='REGEXP_REPLACE',
            output_field=CharField(),
        )
    )


def money(**kwargs):
    return models.DecimalField(max_digits=18, decimal_places=2, default=0, **kwargs)


def quantity(**kwargs):
    return models.DecimalField(max_digits=18, decimal_places=3, default=0, **kwargs)


class PurchaseContractVersion(ImmutableLedger):
    purchase = models.ForeignKey('PurchaseOrder', models.PROTECT, related_name='contract_versions')
    version = models.PositiveIntegerField()
    snapshot = models.JSONField()
    document = models.ForeignKey('Document', models.PROTECT, related_name='purchase_contract_versions')
    reason = models.CharField(max_length=500)

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_purchase_contract_version'
        constraints = [
            models.UniqueConstraint(fields=['purchase', 'version'], name='lean_purchase_contract_version_unique')
        ]


class PurchaseWarranty(BaseModel):
    receipt = models.ForeignKey('StockMove', models.PROTECT, related_name='warranty_cases')
    date = models.DateField()
    quantity = quantity()
    description = models.CharField(max_length=500)
    status = models.CharField(
        max_length=20,
        default='open',
        choices=[('open', '待响应'), ('repairing', '维修中'), ('replaced', '已更换'), ('closed', '已关闭')],
    )
    response = models.CharField(max_length=500, blank=True)
    replacement = models.ForeignKey('StockMove', models.PROTECT, null=True, blank=True, related_name='+')
    returned = models.ForeignKey('StockMove', models.PROTECT, null=True, blank=True, related_name='+')
    expense = models.ForeignKey('Entry', models.PROTECT, null=True, blank=True, related_name='+')

    class Meta(BaseModel.Meta):
        db_table = 'lean_purchase_warranty'


class PaymentTerm(models.TextChoices):
    MANUAL = 'manual', '指定付款日期'
    CASH = 'cash', '现付（合格收货日）'
    MONTH30 = 'month30', '月结30天'
    MONTH60 = 'month60', '月结60天'
    MONTH90 = 'month90', '月结90天'
    MONTH120 = 'month120', '月结120天'
    CUSTOM = 'custom', '月结自定义天数'


class Item(BaseModel):
    class ProductCategory(models.TextChoices):
        MACHINED = '11', '有图·机加'
        SHEET_METAL = '12', '有图·钣金'
        SPECIAL = '13', '有图·特殊工艺'
        DRAWING_OTHER = '19', '有图·其它'
        STANDARD = '21', '无图·标准件'
        CONSUMABLE = '22', '无图·耗材辅料'
        OFFICE = '23', '无图·办公用品'
        OTHER = '29', '无图·其它'

    class PartType(models.TextChoices):
        STANDARD = 'standard', '标准件'
        CUSTOM = 'custom', '非标件'

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=150)
    specification = models.CharField(max_length=2000, blank=True)
    product_category = models.CharField(max_length=2, choices=ProductCategory.choices, blank=True, default='')
    drawing_number = models.CharField(max_length=100, blank=True, default='')
    drawing_revision = models.CharField(max_length=30, blank=True, default='')
    brand = models.CharField(max_length=80, blank=True)
    part_type = models.CharField(max_length=20, choices=PartType.choices, blank=True, default='')
    unit = models.CharField(max_length=20, default='件')
    # 网购件（淘宝、京东等）的商品页链接：采购按链接下单。不参与查重和物料身份，可随时改。
    purchase_url = models.CharField(max_length=1000, blank=True, default='')
    # 标准件/常用耗材安全库存下限；大于 0 且全仓现存 + 补库在途低于该值时进入低库存预警池。
    safety_stock = quantity(validators=[MinValueValidator(0)])
    # 采购周期（天）：从下单到到货通常要多少天，缺料时用「需求日期 − 采购周期」提示最晚下单日；0 表示未设置。
    lead_days = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_item'
        constraints = [
            models.CheckConstraint(condition=Q(safety_stock__gte=0), name='lean_item_safety_stock_nonnegative'),
        ]
        indexes = [
            # 建料、改料和 BOM 物料导入的每一行都要按规范化名称、规格、图号查重；
            # 没有函数索引时这三处都是整表顺序扫描，导入 1000 行就扫 1000 次。
            models.Index(comparison_expression('name'), name='lean_item_name_match'),
            # 规格最长 2000 字，中文可超过 B 树单条索引上限（约 2.7 KB），且查重只做等值比较，用哈希索引。
            HashIndex(comparison_expression('specification'), name='lean_item_spec_match'),
            models.Index(Lower('drawing_number'), Lower('drawing_revision'), name='lean_item_drawing_key'),
        ]


class Partner(BaseModel):
    class Kind(models.TextChoices):
        CUSTOMER = 'customer', '客户'
        SUPPLIER = 'supplier', '供应商'
        BOTH = 'both', '客户及供应商'

    class InvoiceType(models.TextChoices):
        UNSPECIFIED = '', '未指定'
        VAT_SPECIAL = 'vat_special', '增值税专票'
        VAT_NORMAL = 'vat_normal', '增值税普票'
        NONE = 'none', '无需开票'

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    contact = models.CharField(max_length=80, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    address = models.CharField(max_length=250, blank=True)
    tax_id = models.CharField(max_length=50, blank=True, default='')
    bank_name = models.CharField(max_length=150, blank=True, default='')
    bank_account = models.CharField(max_length=80, blank=True, default='')
    invoice_type = models.CharField(max_length=20, choices=InvoiceType.choices, blank=True, default='')
    payment_term = models.CharField(max_length=20, choices=PaymentTerm.choices, default=PaymentTerm.MANUAL)
    payment_days = models.PositiveSmallIntegerField(default=30)
    is_active = models.BooleanField(default=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_partner'


class Project(BaseModel):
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
    customer = models.ForeignKey(Partner, models.PROTECT, related_name='projects')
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


class SalesOrder(BaseModel):
    original_contract_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    code = models.CharField(max_length=30, unique=True)
    contract_number = models.CharField(max_length=80, unique=True, null=True, blank=True)
    name = models.CharField(max_length=150)
    customer = models.ForeignKey(Partner, models.PROTECT, related_name='sales')
    manager = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='managed_sales')
    project = models.OneToOneField(Project, models.PROTECT, related_name='sale', null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=[('draft', '需求中'), ('quoted', '已报价'), ('signed', '已签约'), ('cancelled', '已取消')],
        default='draft',
    )
    requirements = models.TextField(blank=True)
    due_date = models.DateField(null=True, blank=True)
    equipment_quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    warranty_months = models.PositiveIntegerField(default=12)
    quote_amount = money()
    contract_amount = money()
    contract_date = models.DateField(null=True, blank=True)
    # 报价测算：报价时预估的材料、人工、费用成本（未测算为空）；签约时带入尚未设预算项目的首版预算。
    estimate_materials = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    estimate_labor = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    estimate_expenses = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    estimated_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    # 售前报价 BOM 成本卷算快照（[{item, item_code, item_name, assembly_unit, quantity, unit_price, price_source}]），签约后可一键导入项目首版 BOM。
    estimate_bom = models.JSONField(default=list, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_sales_order'
        constraints = [
            models.CheckConstraint(condition=Q(quote_amount__gte=0, contract_amount__gte=0), name='lean_sales_amounts'),
            models.CheckConstraint(condition=Q(equipment_quantity__gt=0), name='lean_sales_equipment_positive'),
        ]


class ContractAmendment(ImmutableLedger):
    sale = models.ForeignKey(SalesOrder, models.PROTECT, related_name='amendments')
    document = models.ForeignKey('Document', models.PROTECT, related_name='+')
    reason = models.CharField(max_length=500)
    before = models.JSONField()
    after = models.JSONField()
    date = models.DateField()

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_contract_amendment'


class BOMLine(BaseModel):
    required_date = models.DateField(null=True, blank=True)
    application_date = models.DateField(null=True, blank=True)
    applicant = models.CharField(max_length=80, blank=True, default='')
    project = models.ForeignKey(Project, models.PROTECT, related_name='bom_lines')
    item = models.ForeignKey(Item, models.PROTECT)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])
    change_note = models.CharField(max_length=500, blank=True)
    assembly_unit = models.CharField(max_length=100, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_bom_line'
        constraints = [
            models.UniqueConstraint(
                fields=['project', 'item', 'assembly_unit'], condition=Q(is_deleted=False), name='lean_live_bom_unit'
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_bom_positive'),
        ]


class RevisionChange(ImmutableLedger):
    """换版记录：项目 BOM 某单元把旧版（或旧型号）物料换成新物料的一次变更。

    旧版的在途采购在换版时转为新版（已批准的待采购确认），已到货和已领用的旧版留作待处理，
    由仓管报废或留作备件、采购下返修单改制成新版；待处理数量按项目实时口径计算，不另记余额。
    """

    project = models.ForeignKey(Project, models.PROTECT, related_name='revision_changes')
    old_item = models.ForeignKey(Item, models.PROTECT, related_name='+')
    new_item = models.ForeignKey(Item, models.PROTECT, related_name='+')
    old_line = models.ForeignKey(BOMLine, models.PROTECT, related_name='+')
    new_line = models.ForeignKey(BOMLine, models.PROTECT, related_name='+')
    assembly_unit = models.CharField(max_length=100, blank=True)
    old_quantity = quantity()
    new_quantity = quantity()
    # 换版时由旧版转为新版的未到货采购数量（快照，只用于展示）。
    converted_quantity = quantity()
    reason = models.CharField(max_length=500)

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_revision_change'
        indexes = [models.Index(fields=['project', 'old_item'], name='lean_revision_project_item')]


class PurchaseOrder(BaseModel):
    class Status(models.TextChoices):
        DRAFT = 'draft', '草稿'
        SUBMITTED = 'submitted', '待批准'
        APPROVED = 'approved', '待收货'
        PARTIAL = 'partial', '部分收货'
        RECEIVED = 'received', '已收货'
        CANCELLED = 'cancelled', '已取消'

    code = models.CharField(max_length=30, unique=True)
    project = models.ForeignKey(Project, models.PROTECT, related_name='purchases')
    supplier = models.ForeignKey(Partner, models.PROTECT)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    due_date = models.DateField()
    payment_due_date = models.DateField(null=True, blank=True)
    payment_term = models.CharField(max_length=20, choices=PaymentTerm.choices, default=PaymentTerm.MANUAL)
    payment_days = models.PositiveSmallIntegerField(default=30)
    # 供应商质保月数，按每批合格收货日起算；默认一年，与采购合同质保条款同一来源。
    warranty_months = models.PositiveSmallIntegerField(default=12)
    note = models.CharField(max_length=500, blank=True)
    # 金额达到二级审批线时，第一位审批人先批，经理终审后才转为待收货；重新提交时清空。
    first_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+'
    )
    first_approved_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_purchase'
        constraints = [
            models.CheckConstraint(
                condition=Q(warranty_months__gte=1, warranty_months__lte=120), name='lean_purchase_warranty_months'
            )
        ]
        indexes = [
            models.Index(
                fields=['project', 'status'], condition=Q(is_deleted=False), name='lean_purchase_project_status'
            )
        ]


class PurchaseLine(BaseModel):
    purchase = models.ForeignKey(PurchaseOrder, models.PROTECT, related_name='lines')
    item = models.ForeignKey(Item, models.PROTECT)
    bom_line = models.ForeignKey(BOMLine, models.PROTECT, null=True, blank=True)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])
    unit_price = money(validators=[MinValueValidator(0)])
    received_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    cancelled_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    returned_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    # 采购退货后约定供应商免费补发的数量：允许原采购单重新收货该数量并在补发收货时回冲退货贷项。
    replace_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    pending_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    due_date = models.DateField(null=True, blank=True)

    class RevisionRole(models.TextChoices):
        NONE = '', ''
        CONVERTED = 'converted', '换版改单'
        REWORK_STOCK = 'rework_stock', '在库旧版返修'
        REWORK_ISSUED = 'rework_issued', '已领旧版返修'

    # 换版产生的明细：旧版在途转成的新版明细，或把旧版返修改制成新版的返修明细。
    revision = models.ForeignKey(RevisionChange, models.PROTECT, null=True, blank=True, related_name='purchase_lines')
    revision_role = models.CharField(max_length=20, choices=RevisionRole.choices, blank=True, default='')
    # 已批准采购的旧版在途转为新版后，须采购向供应商确认（可调价）或取消余量，确认前不能收货。
    revision_pending = models.BooleanField(default=False)

    class Meta(BaseModel.Meta):
        db_table = 'lean_purchase_line'
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    pending_quantity__gte=0,
                    quantity__gte=F('received_quantity')
                    + F('cancelled_quantity')
                    + F('pending_quantity')
                    - F('replace_quantity'),
                ),
                name='lean_purchase_pending_limit',
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0, unit_price__gte=0), name='lean_purchase_positive'),
            models.CheckConstraint(
                condition=Q(
                    received_quantity__gte=0,
                    cancelled_quantity__gte=0,
                    returned_quantity__gte=0,
                    replace_quantity__gte=0,
                ),
                name='lean_purchase_progress_nonnegative',
            ),
            models.CheckConstraint(
                condition=Q(quantity__gte=F('received_quantity') + F('cancelled_quantity') - F('replace_quantity')),
                name='lean_purchase_no_overreceive',
            ),
            models.CheckConstraint(
                condition=Q(returned_quantity__lte=F('received_quantity')), name='lean_purchase_no_overreturn'
            ),
            models.CheckConstraint(
                condition=Q(replace_quantity__lte=F('returned_quantity')), name='lean_purchase_replace_limit'
            ),
        ]


class Stock(LedgerModel):
    item = models.ForeignKey(Item, models.PROTECT)
    location = models.CharField(max_length=80, default='主仓')
    quantity = quantity()
    value = money()

    class Meta(LedgerModel.Meta):
        db_table = 'lean_stock'
        constraints = [
            models.UniqueConstraint(fields=['item', 'location'], name='lean_stock_location'),
            models.CheckConstraint(condition=Q(quantity__gte=0, value__gte=0), name='lean_stock_nonnegative'),
            models.CheckConstraint(condition=Q(quantity__gt=0) | Q(value=0), name='lean_empty_stock_zero_value'),
        ]


class Delivery(BaseModel):
    material_requirements = models.JSONField(null=True, blank=True)
    code = models.CharField(max_length=30, unique=True)
    project = models.ForeignKey(Project, models.PROTECT, related_name='deliveries')
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    shipped_date = models.DateField()
    accepted_date = models.DateField(null=True, blank=True)
    warranty_until = models.DateField(null=True, blank=True)
    serial_numbers = models.TextField(blank=True, default='')
    logistics_info = models.CharField(max_length=500, blank=True, default='')
    note = models.CharField(max_length=500, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_delivery'
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_delivery_positive')]


class DeliveryPunchItem(BaseModel):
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

    class Meta(BaseModel.Meta):
        db_table = 'lean_delivery_punch_item'
        indexes = [models.Index(fields=['delivery', 'status'], name='lean_punch_deliv_status')]


class Task(BaseModel):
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


class IssueSlip(ImmutableLedger):
    """领料单：每次领料提交（单行领料、库存勾选批量领料、按 BOM 领料）生成一张，明细即挂在它下面的领料流水。

    单头记项目、任务、领料人和领料说明；经办仓管与时间取 created_by/created_at，数量、库位和成本仍以流水为准。
    """

    code = models.CharField(max_length=30, unique=True)
    project = models.ForeignKey(Project, models.PROTECT, related_name='issue_slips')
    task = models.ForeignKey(Task, models.PROTECT, null=True, blank=True, related_name='issue_slips')
    reason = models.CharField(max_length=500)
    # 实际来仓库领料的人（班组、装配人员等，不一定是系统用户）；经办仓管另记在 created_by。历史领料单为空。
    recipient = models.CharField(max_length=80, blank=True, default='')

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_issue_slip'


class StockMove(ImmutableLedger):
    class Kind(models.TextChoices):
        OPENING = 'opening', '期初'
        RECEIPT = 'receipt', '采购收货'
        ISSUE = 'issue', '项目领料'
        RETURN = 'return', '项目退料'
        PURCHASE_RETURN = 'purchase_return', '采购退货'
        COUNT = 'count', '盘点'
        SCRAP = 'scrap', '旧版报废'
        REWORK = 'rework', '送修改制'
        OUTSOURCE_ISSUE = 'outsource_issue', '委外发料'
        OUTSOURCE_RETURN = 'outsource_return', '委外回料'
        TRANSFER = 'transfer', '库位调拨'
        # 采购反审时冲回原收货（source 指向原收货）：数量、库存金额为负，supplier_credit 为原收货金额。
        RECEIPT_REVERSAL = 'receipt_reversal', '反审冲回'

    stock = models.ForeignKey(Stock, models.PROTECT, related_name='moves')
    project = models.ForeignKey(Project, models.PROTECT, null=True, blank=True, related_name='stock_moves')
    partner = models.ForeignKey(Partner, models.PROTECT, null=True, blank=True, related_name='outsource_moves')
    task = models.ForeignKey(Task, models.PROTECT, null=True, blank=True)
    purchase_line = models.ForeignKey(PurchaseLine, models.PROTECT, null=True, blank=True)
    source = models.ForeignKey('self', models.PROTECT, null=True, blank=True, related_name='returns')
    # 领料流水所属领料单；领料单上线前的历史领料和其他类型流水为空。
    slip = models.ForeignKey(IssueSlip, models.PROTECT, null=True, blank=True, related_name='moves')
    kind = models.CharField(max_length=30, choices=Kind.choices)
    quantity = quantity()
    value = money()
    supplier_credit = money()
    received_date = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=500)
    remark = models.CharField(max_length=500, blank=True, default='')

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_stock_move'
        indexes = [
            # 项目成本、已领量和缺料计算都按项目或库存加流水类型过滤。
            models.Index(fields=['project', 'kind'], condition=Q(is_deleted=False), name='lean_move_project_kind'),
            models.Index(fields=['stock', 'kind'], condition=Q(is_deleted=False), name='lean_move_stock_kind'),
            models.Index(fields=['partner', 'kind'], condition=Q(is_deleted=False), name='lean_move_partner_kind'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~Q(kind__in=['outsource_issue', 'outsource_return']) | Q(partner__isnull=False),
                name='lean_move_outsource_partner',
            )
        ]


class RevisionDisposition(ImmutableLedger):
    """旧版处理：换版后项目里多出的旧版，报废（在库的出库、已装机的只登记）或留作公用备件。

    返修改制不在这里登记，以返修采购明细为准（见 PurchaseLine.revision_role）。
    """

    class Source(models.TextChoices):
        STOCK = 'stock', '在库'
        ISSUED = 'issued', '已领用'

    class Kind(models.TextChoices):
        SCRAP = 'scrap', '报废'
        KEEP = 'keep', '留作备件'

    change = models.ForeignKey(RevisionChange, models.PROTECT, related_name='dispositions')
    source = models.CharField(max_length=10, choices=Source.choices)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])
    move = models.OneToOneField(StockMove, models.PROTECT, null=True, blank=True, related_name='disposition')
    reason = models.CharField(max_length=500)

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_revision_disposition'
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_disposition_positive'),
            models.CheckConstraint(
                condition=~Q(source='issued', kind='keep'), name='lean_disposition_issued_scrap_only'
            ),
        ]


class Entry(LedgerModel):
    class Kind(models.TextChoices):
        RECEIVABLE = 'receivable', '应收'
        PAYABLE = 'payable', '应付'
        EXPENSE = 'expense', '费用'

    class Trigger(models.TextChoices):
        # 收款节点的起算事件：事件发生后到期日 = 事件日期 + trigger_days；发生前 due_date 是签约时填的预计日期。
        SIGNED = 'signed', '签约'
        FIRST_SHIPMENT = 'first_shipment', '首批发货'
        ALL_SHIPPED = 'all_shipped', '全部发货'
        ALL_ACCEPTED = 'all_accepted', '全部终验收'
        WARRANTY_END = 'warranty_end', '质保期满'

    project = models.ForeignKey(Project, models.PROTECT, related_name='entries')
    purchase = models.OneToOneField(PurchaseOrder, models.PROTECT, null=True, blank=True, related_name='entry')
    task = models.OneToOneField(Task, models.PROTECT, null=True, blank=True, related_name='entry')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    title = models.CharField(max_length=150)
    amount = money()
    credit_amount = money()
    cancellation_credit = models.DecimalField(max_digits=18, decimal_places=2, null=True, editable=False)
    due_date = models.DateField()
    cancelled = models.BooleanField(default=False)
    trigger = models.CharField(max_length=20, choices=Trigger.choices, blank=True, default='')
    trigger_days = models.PositiveSmallIntegerField(default=0)
    # 签约时填的预计收款日（起算前可由财务调整），起算后保留作预计与实际的对照。
    planned_date = models.DateField(null=True, blank=True)
    triggered_on = models.DateField(null=True, blank=True)

    @property
    def awaiting_trigger(self):
        return bool(self.trigger) and self.triggered_on is None

    class Meta(LedgerModel.Meta):
        db_table = 'lean_entry'
        indexes = [
            models.Index(
                fields=['project', 'kind', 'cancelled'], condition=Q(is_deleted=False), name='lean_entry_project_kind'
            )
        ]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gte=0, credit_amount__gte=0), name='lean_entry_nonnegative'),
            models.CheckConstraint(condition=Q(credit_amount__lte=F('amount')), name='lean_entry_credit_limit'),
            models.CheckConstraint(condition=Q(trigger_days__lte=365), name='lean_entry_trigger_days'),
        ]


class Payment(ImmutableLedger):
    entry = models.ForeignKey(Entry, models.PROTECT, related_name='payments')
    reconciliation = models.ForeignKey('Reconciliation', models.PROTECT, null=True, blank=True, related_name='payments')
    amount = money()
    date = models.DateField()
    reason = models.CharField(max_length=500)
    method = models.CharField(max_length=20, blank=True)
    account = models.CharField(max_length=100, blank=True)
    reference = models.CharField(max_length=100, blank=True)
    document = models.ForeignKey('Document', models.PROTECT, null=True, blank=True, related_name='payments')
    reversal_of = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='reversal')

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_payment'
        constraints = [models.CheckConstraint(condition=~Q(amount=0), name='lean_payment_nonzero')]


class PaymentEvidence(ImmutableLedger):
    payment = models.ForeignKey(Payment, models.PROTECT, related_name='evidence')
    document = models.ForeignKey('Document', models.PROTECT, related_name='+')
    reason = models.CharField(max_length=500)

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_payment_evidence'
        constraints = [models.UniqueConstraint(fields=['payment', 'document'], name='lean_payment_evidence_unique')]


class Reconciliation(LedgerModel):
    settlement_month = models.CharField(max_length=7, blank=True)
    code = models.CharField(max_length=30, unique=True)
    entry = models.ForeignKey(Entry, models.PROTECT, related_name='reconciliations')
    kind = models.CharField(
        max_length=20, choices=[('settlement', '业务对账'), ('prepayment', '预付款核准'), ('refund', '退款对账')]
    )
    status = models.CharField(
        max_length=20, default='draft', choices=[('draft', '待确认'), ('confirmed', '已确认'), ('void', '已作废')]
    )
    snapshot = models.JSONField(default=dict, blank=True)
    counterparty_balance = money()
    approved_amount = money()
    basis = models.CharField(max_length=500, blank=True)
    document = models.ForeignKey('Document', models.PROTECT, null=True, blank=True, related_name='reconciliations')
    reason = models.CharField(max_length=500)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.CharField(max_length=500, blank=True)

    class Meta(LedgerModel.Meta):
        db_table = 'lean_reconciliation'
        constraints = [models.CheckConstraint(condition=Q(approved_amount__gt=0), name='lean_reconcile_positive')]


class BankAccount(BaseModel):
    """本公司的银行账户：账号对应开户行与简称，银行流水按账号显示「中国工商银行 基本户 ****0379」。"""

    account = models.CharField(max_length=40, unique=True)
    bank = models.CharField(max_length=20, blank=True, default='')
    alias = models.CharField(max_length=50, blank=True, default='')
    is_active = models.BooleanField(default=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_bank_account'
        ordering = ['account']


class BankRecord(LedgerModel):
    import_fingerprint = models.CharField(max_length=64, null=True, blank=True, unique=True)
    source = models.JSONField(default=dict, blank=True)
    needs_review = models.BooleanField(default=False)
    project = models.ForeignKey(Project, models.PROTECT, null=True, blank=True, related_name='bank_records')
    amount = money()
    date = models.DateField()
    account = models.CharField(max_length=100)
    reference = models.CharField(max_length=100)
    counterparty = models.CharField(max_length=150)
    reason = models.CharField(max_length=500)
    void_reason = models.CharField(max_length=500, blank=True)

    class Meta(LedgerModel.Meta):
        db_table = 'lean_bank_record'
        constraints = [
            models.CheckConstraint(condition=~Q(amount=0), name='lean_bank_nonzero'),
            models.UniqueConstraint(
                fields=['account', 'reference'], condition=Q(void_reason=''), name='lean_bank_reference_unique'
            ),
        ]


class BankMatch(ImmutableLedger):
    class NonOperatingKind(models.TextChoices):
        INTEREST = 'interest', '银行结息 / 利息收入'
        LOAN = 'loan', '银行贷款本息 / 融资往来'
        PETTY_CASH = 'petty_cash', '现金备用金存取'
        STAFF_ADVANCE = 'staff_advance', '员工借款 / 还款 / 代扣往来'
        BANK_FEE = 'bank_fee', '银行手续费 / 工本费'
        OTHER_MISC = 'other_misc', '其他非经营往来（认证/押金等）'

    bank = models.ForeignKey(BankRecord, models.PROTECT, related_name='matches')
    payment = models.ForeignKey(Payment, models.PROTECT, null=True, blank=True, related_name='bank_matches')
    payroll_period = models.ForeignKey(
        'HRPayrollPeriod', models.PROTECT, null=True, blank=True, related_name='bank_matches'
    )
    company_expense = models.ForeignKey(
        'CompanyExpense', models.PROTECT, null=True, blank=True, related_name='bank_matches'
    )
    non_operating_kind = models.CharField(max_length=30, choices=NonOperatingKind.choices, blank=True, default='')
    amount = money()
    reason = models.CharField(max_length=500)
    reversal_of = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='reversal')

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_bank_match'
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0, reversal_of__isnull=True) | Q(amount__lt=0, reversal_of__isnull=False),
                name='lean_bank_match_direction',
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        payment__isnull=False,
                        payroll_period__isnull=True,
                        company_expense__isnull=True,
                        non_operating_kind='',
                    )
                    | Q(
                        payment__isnull=True,
                        payroll_period__isnull=False,
                        company_expense__isnull=True,
                        non_operating_kind='',
                    )
                    | Q(
                        payment__isnull=True,
                        payroll_period__isnull=True,
                        company_expense__isnull=False,
                        non_operating_kind='',
                    )
                    | (
                        Q(payment__isnull=True, payroll_period__isnull=True, company_expense__isnull=True)
                        & ~Q(non_operating_kind='')
                    )
                ),
                name='lean_bank_match_one_target',
            ),
        ]


class BankOffset(ImmutableLedger):
    class Kind(models.TextChoices):
        RETURN = 'return', '未认领款退回 / 冲正'
        TRANSFER = 'transfer', '内部账户互转'

    source = models.ForeignKey(BankRecord, models.PROTECT, related_name='returned_funds')
    returned = models.ForeignKey(BankRecord, models.PROTECT, related_name='return_sources')
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.RETURN)
    amount = money()
    reason = models.CharField(max_length=500)
    reversal_of = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='reversal')

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_bank_offset'
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0, reversal_of__isnull=True) | Q(amount__lt=0, reversal_of__isnull=False),
                name='lean_bank_offset_direction',
            )
        ]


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


class TimeDraft(BaseModel):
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


class StocktakeBatch(BaseModel):
    """批量库位盘点单：锁定账面快照、录入实盘数、审核后一次性原子生成盘点流水。"""

    class Status(models.TextChoices):
        DRAFT = 'draft', '草稿盘点中'
        SUBMITTED = 'submitted', '待审核过账'
        APPROVED = 'approved', '已审核过账'
        CANCELLED = 'cancelled', '已取消'

    code = models.CharField(max_length=30, unique=True)
    location = models.CharField(max_length=80, blank=True, default='')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    note = models.CharField(max_length=500, blank=True, default='')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_stocktake_batch'


class StocktakeLine(BaseModel):
    batch = models.ForeignKey(StocktakeBatch, models.PROTECT, related_name='lines')
    stock = models.ForeignKey(Stock, models.PROTECT, related_name='stocktake_lines')
    book_quantity = quantity()
    counted_quantity = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    variance_quantity = quantity()
    note = models.CharField(max_length=300, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_stocktake_line'
        constraints = [
            models.UniqueConstraint(
                fields=['batch', 'stock'], condition=Q(is_deleted=False), name='lean_stocktake_batch_stock'
            ),
            models.CheckConstraint(
                condition=Q(counted_quantity__isnull=True) | Q(counted_quantity__gte=0),
                name='lean_stocktake_counted_nonneg',
            ),
        ]


class HRRequest(BaseModel):
    class Category(models.TextChoices):
        LEAVE = 'leave', '请假'
        BUSINESS_TRIP = 'business_trip', '出差'
        OUTING = 'outing', '外出'
        OVERTIME = 'overtime', '加班'

    class LeaveType(models.TextChoices):
        ANNUAL = 'annual', '年假'
        PERSONAL = 'personal', '事假'
        SICK = 'sick', '病假'
        COMP = 'comp', '调休'
        MARRIAGE = 'marriage', '婚假'
        MATERNITY = 'maternity', '产假/陪产假'
        BEREAVEMENT = 'bereavement', '丧假'
        OTHER = 'other', '其他假期'

    class Status(models.TextChoices):
        DRAFT = 'draft', '草稿'
        PENDING = 'pending', '待审批'
        APPROVED = 'approved', '已批准'
        REJECTED = 'rejected', '已驳回'
        CANCELLED = 'cancelled', '已取消'

    class Half(models.TextChoices):
        AM = 'am', '上午'
        PM = 'pm', '下午'

    class Transport(models.TextChoices):
        TRAIN = 'train', '高铁/火车'
        FLIGHT = 'flight', '飞机'
        CAR = 'car', '自驾/公车'
        OTHER = 'other', '其他'

    code = models.CharField(max_length=30, unique=True)
    category = models.CharField(max_length=20, choices=Category.choices)
    leave_type = models.CharField(max_length=20, choices=LeaveType.choices, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_requests')
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='hr_approvals'
    )
    project = models.ForeignKey(Project, models.PROTECT, null=True, blank=True, related_name='hr_requests')
    start_date = models.DateField()
    start_half = models.CharField(max_length=2, choices=Half.choices, default=Half.AM)
    end_date = models.DateField()
    end_half = models.CharField(max_length=2, choices=Half.choices, default=Half.PM)
    duration_days = models.DecimalField(max_digits=6, decimal_places=1, default=0)
    duration_hours = models.DecimalField(max_digits=6, decimal_places=1, default=0)
    destination = models.CharField(max_length=150, blank=True)
    transport = models.CharField(max_length=20, choices=Transport.choices, blank=True)
    estimated_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    reason = models.CharField(max_length=500)
    handover_note = models.CharField(max_length=300, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=500, blank=True)
    returned_early = models.BooleanField(default=False)
    actual_end_date = models.DateField(null=True, blank=True)
    actual_end_half = models.CharField(max_length=2, choices=Half.choices, blank=True)
    actual_days = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True)
    actual_hours = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True)
    return_note = models.CharField(max_length=500, blank=True)
    returned_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    returned_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=500, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_request'
        indexes = [
            models.Index(fields=['applicant', 'status', 'start_date'], name='lean_hr_applicant_status'),
            models.Index(fields=['approver', 'status'], name='lean_hr_approver_status'),
            models.Index(fields=['start_date', 'end_date'], name='lean_hr_date_range'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gt=F('start_date'))
                | (Q(end_date=F('start_date')) & (Q(start_half='am') | Q(end_half='pm'))),
                name='lean_hr_date_order',
            ),
            models.CheckConstraint(
                condition=Q(duration_days__gt=0) | Q(duration_hours__gt=0),
                name='lean_hr_positive_duration',
            ),
            models.CheckConstraint(
                condition=Q(estimated_cost__isnull=True) | Q(estimated_cost__gte=0),
                name='lean_hr_nonneg_cost',
            ),
        ]


class HRLeaveQuota(BaseModel):
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_leave_quotas')
    year = models.PositiveSmallIntegerField()
    annual_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('5.0'))
    carryover_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    note = models.CharField(max_length=300, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_leave_quota'
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'year'],
                condition=Q(is_deleted=False),
                name='lean_hr_quota_emp_year',
            ),
            models.CheckConstraint(
                condition=Q(year__gte=2000, year__lte=2100, annual_days__gte=0, carryover_days__gte=0),
                name='lean_hr_quota_nonneg',
            ),
        ]


class HRCompOffAdjustment(BaseModel):
    class Kind(models.TextChoices):
        OPENING = 'opening', '期初结余'
        MANUAL_ADD = 'manual_add', '手工增调'
        MANUAL_DEDUCT = 'manual_deduct', '手工扣减'

    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_comp_off_adjustments')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    hours = models.DecimalField(max_digits=7, decimal_places=1)
    effective_date = models.DateField()
    reason = models.CharField(max_length=500)

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_comp_off_adjustment'
        indexes = [models.Index(fields=['employee', 'effective_date'], name='lean_hr_compoff_emp_date')]
        constraints = [
            models.CheckConstraint(condition=~Q(hours=0), name='lean_hr_compoff_nonzero'),
        ]


class HRAttendancePeriod(BaseModel):
    class Status(models.TextChoices):
        OPEN = 'open', '核对中'
        LOCKED = 'locked', '已锁定'

    month = models.CharField(max_length=7, unique=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    source_format = models.CharField(max_length=30, blank=True, default='')
    source_filename = models.CharField(max_length=250, blank=True, default='')
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    imported_at = models.DateTimeField(null=True, blank=True)
    locked_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    locked_at = models.DateTimeField(null=True, blank=True)
    lock_note = models.CharField(max_length=500, blank=True, default='')
    unlocked_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    unlocked_at = models.DateTimeField(null=True, blank=True)
    unlock_reason = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_attendance_period'
        indexes = [models.Index(fields=['month', 'status'], name='lean_hr_att_period_month')]


class HRAttendanceRecord(BaseModel):
    class ReviewStatus(models.TextChoices):
        MATCHED = 'matched', '核对无异常'
        PENDING_REVIEW = 'pending_review', '待人事核销'
        RESOLVED = 'resolved', '已核销确认'

    period = models.ForeignKey(HRAttendancePeriod, models.PROTECT, related_name='records')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_attendance_records')
    source_name = models.CharField(max_length=120, blank=True, default='')
    source_account = models.CharField(max_length=120, blank=True, default='')
    department = models.CharField(max_length=120, blank=True, default='')
    scheduled_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    actual_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    late_count = models.PositiveIntegerField(default=0)
    late_minutes = models.PositiveIntegerField(default=0)
    early_leave_count = models.PositiveIntegerField(default=0)
    early_leave_minutes = models.PositiveIntegerField(default=0)
    missing_card_count = models.PositiveIntegerField(default=0)
    absent_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    annual_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    personal_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    sick_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    comp_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    other_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    business_trip_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    outing_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    overtime_workday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_weekend_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_holiday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_comp_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    raw_remark = models.CharField(max_length=500, blank=True, default='')
    review_status = models.CharField(max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.MATCHED)
    effective_absent_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    effective_missing_cards = models.PositiveIntegerField(default=0)
    effective_late_count = models.PositiveIntegerField(default=0)
    effective_early_leave_count = models.PositiveIntegerField(default=0)
    auto_findings = models.JSONField(default=list, blank=True)
    resolution_note = models.CharField(max_length=500, blank=True, default='')
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_attendance_record'
        indexes = [models.Index(fields=['period', 'review_status'], name='lean_hr_att_rec_status')]
        constraints = [
            models.UniqueConstraint(
                fields=['period', 'employee'],
                condition=Q(is_deleted=False),
                name='lean_hr_att_rec_uniq_emp',
            ),
            models.CheckConstraint(
                condition=(
                    Q(scheduled_days__gte=0)
                    & Q(actual_days__gte=0)
                    & Q(absent_days__gte=0)
                    & Q(annual_leave_days__gte=0)
                    & Q(personal_leave_days__gte=0)
                    & Q(sick_leave_days__gte=0)
                    & Q(comp_leave_days__gte=0)
                    & Q(other_leave_days__gte=0)
                    & Q(business_trip_days__gte=0)
                    & Q(outing_days__gte=0)
                    & Q(overtime_workday_hours__gte=0)
                    & Q(overtime_weekend_hours__gte=0)
                    & Q(overtime_holiday_hours__gte=0)
                    & Q(overtime_comp_hours__gte=0)
                    & Q(effective_absent_days__gte=0)
                ),
                name='lean_hr_att_rec_nonneg',
            ),
        ]


class HRCompensationProfile(BaseModel):
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_compensation_profiles')
    base_salary = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    position_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    fixed_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    performance_base = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_base = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    travel_allowance_per_day = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    sick_leave_deduction_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('40.00'))
    late_deduction_per_time = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    early_leave_deduction_per_time = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    missing_card_deduction_per_time = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    social_security_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    social_security_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_fixed_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    effective_date = models.DateField()
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_compensation_profile'
        constraints = [
            models.UniqueConstraint(
                fields=['employee'],
                condition=Q(is_deleted=False),
                name='lean_hr_comp_prof_emp',
            ),
            models.CheckConstraint(
                condition=(
                    Q(base_salary__gte=0)
                    & Q(position_allowance__gte=0)
                    & Q(fixed_allowance__gte=0)
                    & Q(performance_base__gte=0)
                    & (Q(overtime_base__isnull=True) | Q(overtime_base__gte=0))
                    & Q(travel_allowance_per_day__gte=0)
                    & Q(sick_leave_deduction_rate__gte=0, sick_leave_deduction_rate__lte=100)
                    & Q(late_deduction_per_time__gte=0)
                    & Q(early_leave_deduction_per_time__gte=0)
                    & Q(missing_card_deduction_per_time__gte=0)
                    & Q(social_security_personal__gte=0)
                    & Q(housing_fund_personal__gte=0)
                    & Q(social_security_company__gte=0)
                    & Q(housing_fund_company__gte=0)
                    & Q(other_fixed_deduction__gte=0)
                ),
                name='lean_hr_comp_prof_nonneg',
            ),
        ]


class HRPayrollPeriod(BaseModel):
    class RunType(models.TextChoices):
        MONTHLY = 'monthly', '月度薪资'
        BONUS = 'bonus', '年终奖 / 专项奖金'

    class Status(models.TextChoices):
        DRAFT = 'draft', '人事核算草稿'
        FINANCE_REVIEW = 'finance_review', '待财务复核'
        PENDING_APPROVAL = 'pending_approval', '待批准发放'
        PAID = 'paid', '已批准发放'

    month = models.CharField(max_length=7)
    run_type = models.CharField(max_length=20, choices=RunType.choices, default=RunType.MONTHLY)
    attendance_period = models.ForeignKey(
        HRAttendancePeriod, models.PROTECT, null=True, blank=True, related_name='payroll_periods'
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    submitted_at = models.DateTimeField(null=True, blank=True)
    finance_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+'
    )
    finance_confirmed_at = models.DateTimeField(null=True, blank=True)
    finance_note = models.CharField(max_length=500, blank=True, default='')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    approval_note = models.CharField(max_length=500, blank=True, default='')
    pay_date = models.DateField(null=True, blank=True)
    rejected_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    rejected_at = models.DateTimeField(null=True, blank=True)
    reject_reason = models.CharField(max_length=500, blank=True, default='')
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_payroll_period'
        indexes = [models.Index(fields=['month', 'status'], name='lean_hr_pay_period_month')]
        constraints = [
            models.UniqueConstraint(
                fields=['month', 'run_type'],
                condition=Q(is_deleted=False),
                name='lean_hr_payroll_month_type',
            )
        ]


class HRPayrollItem(BaseModel):
    period = models.ForeignKey(HRPayrollPeriod, models.PROTECT, related_name='items')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='hr_payroll_items')
    attendance_record = models.ForeignKey(
        HRAttendanceRecord, models.PROTECT, null=True, blank=True, related_name='payroll_items'
    )
    scheduled_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    actual_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    daily_wage = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_hourly_wage = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    annual_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    personal_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    sick_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    comp_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    other_leave_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    business_trip_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    outing_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    effective_absent_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal('0.0'))
    effective_late_count = models.PositiveIntegerField(default=0)
    effective_early_leave_count = models.PositiveIntegerField(default=0)
    effective_missing_cards = models.PositiveIntegerField(default=0)
    overtime_workday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_weekend_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_holiday_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    overtime_comp_hours = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal('0.0'))
    base_salary = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    position_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    fixed_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    performance_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    travel_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_addition = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    personal_leave_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    sick_leave_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    absent_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    violation_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    attendance_adjustment = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    attendance_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    gross_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    social_security_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_personal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    social_security_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_fund_company = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    income_tax = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    net_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    employer_cost = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    adjustment_note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_hr_payroll_item'
        constraints = [
            models.UniqueConstraint(
                fields=['period', 'employee'],
                condition=Q(is_deleted=False),
                name='lean_hr_pay_item_uniq_emp',
            ),
            models.CheckConstraint(
                condition=(
                    Q(base_salary__gte=0)
                    & Q(position_allowance__gte=0)
                    & Q(fixed_allowance__gte=0)
                    & Q(performance_pay__gte=0)
                    & Q(overtime_pay__gte=0)
                    & Q(travel_allowance__gte=0)
                    & Q(other_addition__gte=0)
                    & Q(attendance_deduction__gte=0)
                    & Q(gross_pay__gte=0)
                    & Q(social_security_personal__gte=0)
                    & Q(housing_fund_personal__gte=0)
                    & Q(social_security_company__gte=0)
                    & Q(housing_fund_company__gte=0)
                    & Q(income_tax__gte=0)
                    & Q(other_deduction__gte=0)
                    & Q(net_pay__gte=0)
                    & Q(employer_cost__gte=0)
                ),
                name='lean_hr_pay_item_nonneg',
            ),
        ]


class Invoice(LedgerModel):
    """进项/销项发票台账：与合同应收、采购应付关联，补齐货—票—款闭环，支持作废留痕。"""

    class Direction(models.TextChoices):
        OUTPUT = 'output', '销项开票'
        INPUT = 'input', '进项收票'

    class InvoiceType(models.TextChoices):
        VAT_SPECIAL = 'vat_special', '增值税专票'
        VAT_NORMAL = 'vat_normal', '增值税普票'
        OTHER = 'other', '其他票据'

    direction = models.CharField(max_length=10, choices=Direction.choices)
    invoice_type = models.CharField(max_length=20, choices=InvoiceType.choices, default=InvoiceType.VAT_SPECIAL)
    invoice_number = models.CharField(max_length=64)
    invoice_date = models.DateField()
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('13.00'))
    amount = money()
    tax_amount = money()
    partner = models.ForeignKey(Partner, models.PROTECT, related_name='invoices')
    project = models.ForeignKey(Project, models.PROTECT, null=True, blank=True, related_name='invoices')
    sale = models.ForeignKey(SalesOrder, models.PROTECT, null=True, blank=True, related_name='invoices')
    purchase = models.ForeignKey(PurchaseOrder, models.PROTECT, null=True, blank=True, related_name='invoices')
    entry = models.ForeignKey(Entry, models.PROTECT, null=True, blank=True, related_name='invoices')
    document = models.ForeignKey('Document', models.PROTECT, null=True, blank=True, related_name='invoices')
    note = models.CharField(max_length=500, blank=True, default='')
    void_reason = models.CharField(max_length=500, blank=True, default='')
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')

    class Meta(LedgerModel.Meta):
        db_table = 'lean_invoice'
        indexes = [
            models.Index(fields=['direction', 'invoice_date'], name='lean_inv_dir_date'),
            models.Index(fields=['partner', 'direction'], name='lean_inv_partner_dir'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['direction', 'partner', 'invoice_number'],
                condition=Q(void_reason=''),
                name='lean_invoice_unique_active_no',
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0, tax_amount__gte=0, tax_rate__gte=0, tax_rate__lte=100),
                name='lean_invoice_valid_amounts',
            ),
        ]


class CompanyExpense(LedgerModel):
    """公司级非项目运营费用（房租、水电、办公、税费社保、售前差旅等），可与银行流水匹配核销并计入经营驾驶舱。"""

    class Category(models.TextChoices):
        RENT = 'rent', '房租物业'
        UTILITIES = 'utilities', '水电网络'
        OFFICE = 'office', '办公行政'
        TAX_SOCIAL = 'tax_social', '税费社保'
        PRESALES = 'presales', '售前差旅'
        OTHER = 'other', '其他公司费用'

    category = models.CharField(max_length=20, choices=Category.choices, default=Category.OTHER)
    title = models.CharField(max_length=150)
    amount = money()
    date = models.DateField()
    payee = models.CharField(max_length=150, blank=True, default='')
    note = models.CharField(max_length=500, blank=True, default='')
    cancelled = models.BooleanField(default=False)
    cancel_reason = models.CharField(max_length=500, blank=True, default='')

    class Meta(LedgerModel.Meta):
        db_table = 'lean_company_expense'
        indexes = [models.Index(fields=['date', 'cancelled'], name='lean_comp_exp_date')]
        constraints = [models.CheckConstraint(condition=Q(amount__gt=0), name='lean_comp_exp_positive')]


class ExpenseClaim(BaseModel):
    """轻量员工费用报销单（差旅/现场零采/运费/售后维保/日常办公）：核付时自动落入项目费用 Entry 或公司费用 CompanyExpense。"""

    class Category(models.TextChoices):
        TRAVEL = 'travel', '差旅住宿'
        SITE_PURCHASE = 'site_purchase', '现场零采'
        FREIGHT = 'freight', '加急运费'
        SERVICE = 'service', '售后维保费用'
        OFFICE = 'office', '办公日常'
        OTHER = 'other', '其他'

    class Status(models.TextChoices):
        DRAFT = 'draft', '草稿'
        SUBMITTED = 'submitted', '待审核'
        APPROVED = 'approved', '待财务核付'
        PAID = 'paid', '已报销入账'
        REJECTED = 'rejected', '已驳回'
        CANCELLED = 'cancelled', '已取消'

    code = models.CharField(max_length=30, unique=True)
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='expense_claims')
    category = models.CharField(max_length=20, choices=Category.choices, default=Category.TRAVEL)
    project = models.ForeignKey(Project, models.PROTECT, null=True, blank=True, related_name='expense_claims')
    task = models.ForeignKey(Task, models.PROTECT, null=True, blank=True, related_name='expense_claims')
    # 归属项目的来源：按出差申请、当天工时或在办任务自动带出（写明依据），或「本人选择」；未关联项目时为空。
    project_basis = models.CharField(max_length=120, blank=True, default='')
    expense_date = models.DateField()
    amount = money()
    title = models.CharField(max_length=150)
    detail = models.TextField(blank=True, default='')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    approval_note = models.CharField(max_length=500, blank=True, default='')
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    paid_at = models.DateTimeField(null=True, blank=True)
    pay_date = models.DateField(null=True, blank=True)
    finance_note = models.CharField(max_length=500, blank=True, default='')
    entry = models.OneToOneField(Entry, models.PROTECT, null=True, blank=True, related_name='expense_claim')
    company_expense = models.OneToOneField(
        CompanyExpense, models.PROTECT, null=True, blank=True, related_name='expense_claim'
    )

    class Meta(BaseModel.Meta):
        db_table = 'lean_expense_claim'
        indexes = [
            models.Index(fields=['applicant', 'status'], name='lean_exp_claim_app_st'),
            models.Index(fields=['project', 'status'], name='lean_exp_claim_prj_st'),
        ]
        constraints = [models.CheckConstraint(condition=Q(amount__gt=0), name='lean_exp_claim_positive')]


class Document(BaseModel):
    class Category(models.TextChoices):
        DRAWING = 'drawing', '图纸'
        CONTRACT = 'contract', '合同'
        RECEIPT = 'receipt', '结算凭证'
        DELIVERY = 'delivery', '交付验收'
        OTHER = 'other', '其他'

    project = models.ForeignKey(Project, models.PROTECT, related_name='documents', null=True, blank=True)
    sale = models.ForeignKey(SalesOrder, models.PROTECT, related_name='documents', null=True, blank=True)
    purchase = models.ForeignKey(PurchaseOrder, models.PROTECT, related_name='documents', null=True, blank=True)
    hr_request = models.ForeignKey(HRRequest, models.PROTECT, related_name='documents', null=True, blank=True)
    expense_claim = models.ForeignKey(ExpenseClaim, models.PROTECT, related_name='documents', null=True, blank=True)
    item = models.ForeignKey(Item, models.PROTECT, related_name='documents', null=True, blank=True)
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


class PriceAgreement(BaseModel):
    """供应商协议价（框架协议 / 年度价格）：有效期内下单时提示，审批时高于协议价须写明原因。"""

    supplier = models.ForeignKey(Partner, models.PROTECT, related_name='price_agreements')
    item = models.ForeignKey(Item, models.PROTECT, related_name='price_agreements')
    unit_price = money(validators=[MinValueValidator(0)])
    valid_from = models.DateField()
    valid_to = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_price_agreement'
        constraints = [
            models.CheckConstraint(
                condition=Q(valid_to__isnull=True) | Q(valid_to__gte=F('valid_from')),
                name='lean_price_agreement_dates',
            ),
            models.CheckConstraint(condition=Q(unit_price__gte=0), name='lean_price_agreement_price'),
        ]


class ReservationRelease(BaseModel):
    """长周期件挪用批准：采购经理或经理批准某项目挪用其他项目已到货的预留物料，仓管凭批准领料并逐次扣减额度。"""

    item = models.ForeignKey(Item, models.PROTECT, related_name='reservation_releases')
    project = models.ForeignKey(Project, models.PROTECT, related_name='reservation_releases')
    quantity = models.DecimalField(max_digits=14, decimal_places=3, validators=[MinValueValidator(0)])
    used_quantity = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    reason = models.CharField(max_length=500)

    class Meta(BaseModel.Meta):
        db_table = 'lean_reservation_release'
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_reservation_release_quantity'),
            models.CheckConstraint(
                condition=Q(used_quantity__gte=0) & Q(used_quantity__lte=F('quantity')),
                name='lean_reservation_release_used',
            ),
        ]


class Inquiry(BaseModel):
    """询价比价单：同一批需求向多家供应商询价，比价后选定一家生成采购草稿，比价依据留档。"""

    class Status(models.TextChoices):
        OPEN = 'open', '询价中'
        AWARDED = 'awarded', '已定标'
        CANCELLED = 'cancelled', '已取消'

    project = models.ForeignKey(Project, models.PROTECT, related_name='inquiries')
    title = models.CharField(max_length=150)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    due_date = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')
    supplier = models.ForeignKey(Partner, models.PROTECT, null=True, blank=True, related_name='+')
    purchase = models.ForeignKey(PurchaseOrder, models.PROTECT, null=True, blank=True, related_name='inquiries')
    award_reason = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_inquiry'


class InquiryLine(BaseModel):
    inquiry = models.ForeignKey(Inquiry, models.PROTECT, related_name='lines')
    item = models.ForeignKey(Item, models.PROTECT)
    bom_line = models.ForeignKey(BOMLine, models.PROTECT, null=True, blank=True)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])

    class Meta(BaseModel.Meta):
        db_table = 'lean_inquiry_line'
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_inquiry_line_quantity')]


class InquiryQuote(BaseModel):
    inquiry = models.ForeignKey(Inquiry, models.PROTECT, related_name='quotes')
    line = models.ForeignKey(InquiryLine, models.PROTECT, related_name='quotes')
    supplier = models.ForeignKey(Partner, models.PROTECT, related_name='+')
    unit_price = money(validators=[MinValueValidator(0)])
    lead_days = models.PositiveSmallIntegerField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_inquiry_quote'
        constraints = [models.CheckConstraint(condition=Q(unit_price__gte=0), name='lean_inquiry_quote_price')]


class UnitTemplate(BaseModel):
    """标准装配单元（模组）BOM 积木库：沉淀成熟功能单元，供新项目按套数一键导入与售前报价成本卷算。"""

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=120)
    category = models.CharField(max_length=60, blank=True, default='')
    description = models.CharField(max_length=500, blank=True, default='')
    source_project = models.ForeignKey(Project, models.SET_NULL, null=True, blank=True, related_name='+')
    source_unit = models.CharField(max_length=100, blank=True, default='')
    is_active = models.BooleanField(default=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_unit_template'


class UnitTemplateLine(BaseModel):
    template = models.ForeignKey(UnitTemplate, models.PROTECT, related_name='lines')
    item = models.ForeignKey(Item, models.PROTECT)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])
    note = models.CharField(max_length=300, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_unit_template_line'
        constraints = [
            models.UniqueConstraint(
                fields=['template', 'item'],
                condition=Q(is_deleted=False),
                name='lean_live_unit_template_item',
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_unit_template_qty_pos'),
        ]
