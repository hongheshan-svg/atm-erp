"""库存：库存行、出入库流水、领料单、盘点与预留挪用。"""

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q

from apps.core.models import BaseModel, ImmutableLedger, LedgerModel
from apps.core.workflow import StatusFlow

from .fields import money, quantity


class Stock(LedgerModel):
    item = models.ForeignKey('Item', models.PROTECT)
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


class IssueSlip(ImmutableLedger):
    """领料单：每次领料提交（单行领料、库存勾选批量领料、按 BOM 领料）生成一张，明细即挂在它下面的领料流水。

    单头记项目、任务、领料人和领料说明；经办仓管与时间取 created_by/created_at，数量、库位和成本仍以流水为准。
    """

    code = models.CharField(max_length=30, unique=True)
    project = models.ForeignKey('Project', models.PROTECT, related_name='issue_slips')
    task = models.ForeignKey('Task', models.PROTECT, null=True, blank=True, related_name='issue_slips')
    reason = models.CharField(max_length=500)
    # 实际来仓库领料的人（班组、装配人员等，不一定是系统用户）；经办仓管另记在 created_by。历史领料单为空。
    recipient = models.CharField(max_length=80, blank=True, default='')
    # 原单反审或红冲后重新领料的新单指回原单；一张原单只能重开一次。
    replaces = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='replacement')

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
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='stock_moves')
    partner = models.ForeignKey('Partner', models.PROTECT, null=True, blank=True, related_name='outsource_moves')
    task = models.ForeignKey('Task', models.PROTECT, null=True, blank=True)
    purchase_line = models.ForeignKey('PurchaseLine', models.PROTECT, null=True, blank=True)
    source = models.ForeignKey('self', models.PROTECT, null=True, blank=True, related_name='returns')
    # 采购退货登记错了：撤销时追加一条方向相反的流水，指向被撤销的那条。
    undoes = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='undone_by')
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


class StockReversal(ImmutableLedger):
    """单据冲回登记：一张领料单或一次采购收货只能冲回一次，原单与反向流水都保留。

    反审用于当月、没有后续业务的单据；跨月、已锁账或已有后续业务的按红冲，见 services/document_reversal.py。
    """

    class Mode(models.TextChoices):
        REVERSE = 'reverse', '反审'
        RED = 'red', '红冲'

    project = models.ForeignKey('Project', models.PROTECT, related_name='stock_reversals')
    slip = models.OneToOneField(IssueSlip, models.PROTECT, null=True, blank=True, related_name='reversal')
    receipt = models.OneToOneField(StockMove, models.PROTECT, null=True, blank=True, related_name='reversal')
    mode = models.CharField(max_length=10, choices=Mode.choices)
    reason = models.CharField(max_length=500)

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_stock_reversal'
        constraints = [
            models.CheckConstraint(
                condition=Q(slip__isnull=False, receipt__isnull=True) | Q(slip__isnull=True, receipt__isnull=False),
                name='lean_stock_reversal_target',
            )
        ]


class StocktakeBatch(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '盘点单'
    STATUS_FLOW = {
        'draft': {'cancelled', 'submitted'},
        'submitted': {'approved', 'cancelled'},
        'approved': set(),
        'cancelled': set(),
    }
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


class ReservationRelease(BaseModel):
    """长周期件挪用批准：采购经理或经理批准某项目挪用其他项目已到货的预留物料，仓管凭批准领料并逐次扣减额度。"""

    item = models.ForeignKey('Item', models.PROTECT, related_name='reservation_releases')
    project = models.ForeignKey('Project', models.PROTECT, related_name='reservation_releases')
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
