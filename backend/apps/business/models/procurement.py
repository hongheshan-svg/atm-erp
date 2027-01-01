"""采购：询价、采购单、采购合同版本与质保。"""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from apps.core.models import BaseModel, ImmutableLedger
from apps.core.workflow import StatusFlow

from .fields import PaymentTerm, purchase_price, quantity


def today():
    return timezone.localdate()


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


class PurchaseWarranty(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '质保单'
    STATUS_FLOW = {
        'open': {'closed', 'repairing', 'replaced'},
        'repairing': {'closed', 'replaced'},
        'replaced': set(),
        'closed': set(),
    }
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


class BuyKind(models.TextChoices):
    """采购类别：一张采购单、询价单只属于一类，由对应的采购员办理。分类规则见 services/buy_kinds.py。"""

    STANDARD = 'standard', '标准件'
    CUSTOM = 'custom', '非标件'


class PurchaseOrder(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '采购单'
    STATUS_FLOW = {
        'draft': {'cancelled', 'submitted'},
        'submitted': {'approved', 'cancelled', 'draft'},
        'approved': {'cancelled', 'draft', 'partial', 'received'},
        'partial': {'approved', 'cancelled', 'draft', 'received'},
        'received': {'approved', 'cancelled', 'draft', 'partial'},
        'cancelled': set(),
    }

    class Status(models.TextChoices):
        DRAFT = 'draft', '草稿'
        SUBMITTED = 'submitted', '待批准'
        APPROVED = 'approved', '待收货'
        PARTIAL = 'partial', '部分收货'
        RECEIVED = 'received', '已收货'
        CANCELLED = 'cancelled', '已取消'

    code = models.CharField(max_length=30, unique=True)
    # 独立单据沿用 code。跨项目后每个项目仍有唯一的内部编号，包括历史手工后缀。
    source_po = models.CharField(max_length=30, blank=True, default='')

    @property
    def original_po(self):
        return self.source_po or self.code

    project = models.ForeignKey('Project', models.PROTECT, related_name='purchases')
    supplier = models.ForeignKey('Partner', models.PROTECT)
    kind = models.CharField(max_length=10, choices=BuyKind.choices, default=BuyKind.STANDARD)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    # 实际下单日期：缺省为建单当天；补录以前签的采购时填原日期，历史采购价、协议价和补录收货判断都按它计算。
    order_date = models.DateField(default=today)
    due_date = models.DateField()
    payment_due_date = models.DateField(null=True, blank=True)
    payment_term = models.CharField(max_length=20, choices=PaymentTerm.choices, default=PaymentTerm.MANUAL)
    payment_days = models.PositiveSmallIntegerField(default=30)
    # 供应商质保月数，按每批合格收货日起算；默认一年，与采购合同质保条款同一来源。
    warranty_months = models.PositiveSmallIntegerField(default=12)
    note = models.CharField(max_length=500, blank=True)
    # 本单合同上的项目号、甲方信息与乙方联系方式（键见 services/purchase_contract.py 的 CONTRACT_FIELDS）；没写的项沿用项目、公司和供应商资料。
    contract_info = models.JSONField(default=dict, blank=True)
    # 金额达到二级审批线时，第一位审批人先批，经理终审后才转为待收货；重新提交时清空。
    first_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+'
    )
    first_approved_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_purchase'
        constraints = [
            models.UniqueConstraint(
                fields=['source_po', 'project', 'kind'], condition=~Q(source_po=''), name='lean_original_po_project'
            ),
            models.CheckConstraint(
                condition=Q(warranty_months__gte=1, warranty_months__lte=120), name='lean_purchase_warranty_months'
            ),
        ]
        indexes = [
            models.Index(
                fields=['project', 'status'], condition=Q(is_deleted=False), name='lean_purchase_project_status'
            )
        ]

    @property
    def monthly_settled(self):
        """账期为月结（含自定义天数）：结算付款须先由采购完成供应商月度对账。"""
        return self.payment_term not in (PaymentTerm.MANUAL, PaymentTerm.CASH)


class PurchaseLine(BaseModel):
    service_task = models.ForeignKey('Task', models.PROTECT, null=True, blank=True, related_name='service_purchases')
    purchase = models.ForeignKey(PurchaseOrder, models.PROTECT, related_name='lines')
    item = models.ForeignKey('Item', models.PROTECT)
    bom_line = models.ForeignKey('BOMLine', models.PROTECT, null=True, blank=True)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])
    unit_price = purchase_price(validators=[MinValueValidator(0)])
    received_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    cancelled_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    returned_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    # 采购退货后约定供应商免费补发的数量：允许原采购单重新收货该数量并在补发收货时回冲退货贷项。
    replace_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    pending_quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    due_date = models.DateField(null=True, blank=True)
    remark = models.CharField(max_length=500, blank=True, default='')

    class RevisionRole(models.TextChoices):
        NONE = '', ''
        CONVERTED = 'converted', '换版改单'
        REWORK_STOCK = 'rework_stock', '在库旧版返修'
        REWORK_ISSUED = 'rework_issued', '已领旧版返修'

    # 换版产生的明细：旧版在途转成的新版明细，或把旧版返修改制成新版的返修明细。
    revision = models.ForeignKey('RevisionChange', models.PROTECT, null=True, blank=True, related_name='purchase_lines')
    revision_role = models.CharField(max_length=20, choices=RevisionRole.choices, blank=True, default='')

    class CostReason(models.TextChoices):
        UNMARKED = '', '未归类'
        NORMAL = 'normal', '采购物料'
        DESIGN = 'design', '设计更改'
        CUSTOMER = 'customer', '客户更改'
        LOSS = 'loss', '生产丢失/损坏'

    # 为什么买：只用于把项目材料成本按原因拆开，不影响数量、金额和应付；未归类按采购物料计。
    cost_reason = models.CharField(max_length=10, choices=CostReason.choices, blank=True, default='')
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


class Inquiry(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '询价单'
    STATUS_FLOW = {
        'open': {'awarded', 'cancelled'},
        'awarded': set(),
        'cancelled': set(),
    }
    """询价比价单：同一批需求向多家供应商询价，比价后选定一家生成采购草稿，比价依据留档。"""

    class Status(models.TextChoices):
        OPEN = 'open', '询价中'
        AWARDED = 'awarded', '已定标'
        CANCELLED = 'cancelled', '已取消'

    project = models.ForeignKey('Project', models.PROTECT, related_name='inquiries')
    kind = models.CharField(max_length=10, choices=BuyKind.choices, default=BuyKind.STANDARD)
    title = models.CharField(max_length=150)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    due_date = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')
    supplier = models.ForeignKey('Partner', models.PROTECT, null=True, blank=True, related_name='+')
    purchase = models.ForeignKey(PurchaseOrder, models.PROTECT, null=True, blank=True, related_name='inquiries')
    award_reason = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_inquiry'


class InquiryLine(BaseModel):
    inquiry = models.ForeignKey(Inquiry, models.PROTECT, related_name='lines')
    item = models.ForeignKey('Item', models.PROTECT)
    bom_line = models.ForeignKey('BOMLine', models.PROTECT, null=True, blank=True)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])

    class Meta(BaseModel.Meta):
        db_table = 'lean_inquiry_line'
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_inquiry_line_quantity')]


class InquiryQuote(BaseModel):
    inquiry = models.ForeignKey(Inquiry, models.PROTECT, related_name='quotes')
    line = models.ForeignKey(InquiryLine, models.PROTECT, related_name='quotes')
    supplier = models.ForeignKey('Partner', models.PROTECT, related_name='+')
    unit_price = purchase_price(validators=[MinValueValidator(0)])
    lead_days = models.PositiveSmallIntegerField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_inquiry_quote'
        constraints = [models.CheckConstraint(condition=Q(unit_price__gte=0), name='lean_inquiry_quote_price')]
