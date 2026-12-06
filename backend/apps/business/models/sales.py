"""销售：销售合同与补充协议。"""

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel, ImmutableLedger
from apps.core.workflow import StatusFlow

from .fields import money


class SalesOrder(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '销售单'
    STATUS_FLOW = {
        'draft': {'cancelled', 'quoted'},
        'quoted': {'cancelled', 'draft', 'signed'},
        'signed': {'quoted'},
        'cancelled': set(),
    }
    original_contract_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    code = models.CharField(max_length=30, unique=True)
    contract_number = models.CharField(max_length=80, unique=True, null=True, blank=True)
    name = models.CharField(max_length=150)
    customer = models.ForeignKey('Partner', models.PROTECT, related_name='sales')
    manager = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='managed_sales')
    project = models.OneToOneField('Project', models.PROTECT, related_name='sale', null=True, blank=True)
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
