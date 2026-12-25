"""主数据：物料、往来单位、价格协议与单元模板。"""

from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.indexes import HashIndex
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower

from apps.core.models import BaseModel
from apps.core.workflow import StatusFlow

from .fields import PaymentTerm, comparison_expression, money, purchase_price, quantity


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
    email = models.EmailField(max_length=150, blank=True, default='')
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


class PartnerBankChange(StatusFlow, BaseModel):
    """供应商收款账号改动：先登记，由另一位财务或管理员打电话核实后确认才写进档案，确认前仍用原账号。"""

    class Status(models.TextChoices):
        PENDING = 'pending', '待核实'
        CONFIRMED = 'confirmed', '已生效'
        REJECTED = 'rejected', '已驳回'
        CANCELLED = 'cancelled', '已撤回'

    STATUS_FLOW_LABEL = '收款账号改动'
    STATUS_FLOW = {
        'pending': {'confirmed', 'rejected', 'cancelled'},
        'confirmed': set(),
        'rejected': set(),
        'cancelled': set(),
    }

    partner = models.ForeignKey(Partner, models.PROTECT, related_name='bank_changes')
    old_bank_name = models.CharField(max_length=150, blank=True, default='')
    old_bank_account = models.CharField(max_length=80, blank=True, default='')
    new_bank_name = models.CharField(max_length=150, blank=True, default='')
    new_bank_account = models.CharField(max_length=80, blank=True, default='')
    # 登记改动时档案里的联系人和电话：核实要打这个号码，不能打通知上写的号码。
    contact = models.CharField(max_length=80, blank=True, default='')
    phone = models.CharField(max_length=50, blank=True, default='')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    # 怎么核实的（打给谁、什么时候），或驳回、撤回的原因。
    note = models.CharField(max_length=500, blank=True, default='')
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_partner_bank_change'
        constraints = [
            models.UniqueConstraint(
                fields=['partner'],
                condition=Q(status='pending', is_deleted=False),
                name='lean_partner_bank_change_open',
            )
        ]


class PriceAgreement(BaseModel):
    """供应商协议价（框架协议 / 年度价格）：有效期内下单时提示，审批时高于协议价须写明原因。"""

    supplier = models.ForeignKey(Partner, models.PROTECT, related_name='price_agreements')
    item = models.ForeignKey(Item, models.PROTECT, related_name='price_agreements')
    unit_price = purchase_price(validators=[MinValueValidator(0)])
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


class AuxiliaryPurchase(BaseModel):
    """采购自行购买的生产辅料。只作为项目成本按月分摊，不产生应付和库存；分摊规则见 services/auxiliary.py。"""

    date = models.DateField()
    name = models.CharField(max_length=150)
    specification = models.CharField(max_length=200, blank=True, default='')
    quantity = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    unit = models.CharField(max_length=20, blank=True, default='')
    amount = money()
    vendor = models.CharField(max_length=150, blank=True, default='')
    note = models.CharField(max_length=500, blank=True, default='')
    cancelled = models.BooleanField(default=False)
    cancel_reason = models.CharField(max_length=500, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_auxiliary_purchase'
        indexes = [models.Index(fields=['date', 'cancelled'], name='lean_auxiliary_date')]
        constraints = [models.CheckConstraint(condition=Q(amount__gt=0), name='lean_auxiliary_positive')]


class UnitTemplate(BaseModel):
    """标准装配单元（模组）BOM 积木库：沉淀成熟功能单元，供新项目按套数一键导入与售前报价成本卷算。"""

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=120)
    category = models.CharField(max_length=60, blank=True, default='')
    description = models.CharField(max_length=500, blank=True, default='')
    source_project = models.ForeignKey('Project', models.SET_NULL, null=True, blank=True, related_name='+')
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
