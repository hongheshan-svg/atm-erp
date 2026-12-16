"""工程：BOM 与设计变更。"""

from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel, ImmutableLedger

from .fields import quantity


class BOMLine(BaseModel):
    required_date = models.DateField(null=True, blank=True)
    application_date = models.DateField(null=True, blank=True)
    applicant = models.CharField(max_length=80, blank=True, default='')
    project = models.ForeignKey('Project', models.PROTECT, related_name='bom_lines')
    item = models.ForeignKey('Item', models.PROTECT)
    quantity = quantity(validators=[MinValueValidator(Decimal('0.001'))])
    change_note = models.CharField(max_length=500, blank=True)
    # 行备注：采购、仓管、工程师随时可写，与每次修订都要重填的变更说明分开，不影响数量、缺料和 BOM 版本。
    remark = models.CharField(max_length=500, blank=True, default='')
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

    project = models.ForeignKey('Project', models.PROTECT, related_name='revision_changes')
    old_item = models.ForeignKey('Item', models.PROTECT, related_name='+')
    new_item = models.ForeignKey('Item', models.PROTECT, related_name='+')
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
    move = models.OneToOneField('StockMove', models.PROTECT, null=True, blank=True, related_name='disposition')
    reason = models.CharField(max_length=500)

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_revision_disposition'
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name='lean_disposition_positive'),
            models.CheckConstraint(
                condition=~Q(source='issued', kind='keep'), name='lean_disposition_issued_scrap_only'
            ),
        ]
