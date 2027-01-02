"""财务：款项、收付款、对账、银行流水、发票、公司费用与报销。"""

from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import F, Q

from apps.core.models import BaseModel, ImmutableLedger, LedgerModel
from apps.core.workflow import StatusFlow

from .fields import money
from .procurement import BuyKind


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

    project = models.ForeignKey('Project', models.PROTECT, related_name='entries')
    purchase = models.OneToOneField('PurchaseOrder', models.PROTECT, null=True, blank=True, related_name='entry')
    task = models.OneToOneField('Task', models.PROTECT, null=True, blank=True, related_name='entry')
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
    method = models.CharField(max_length=30, blank=True)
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


class Reconciliation(StatusFlow, LedgerModel):
    STATUS_FLOW_LABEL = '对账单'
    STATUS_FLOW = {
        'pm_review': {'draft', 'void'},
        'draft': {'confirmed', 'void'},
        'confirmed': {'void'},
        'void': set(),
    }
    settlement_month = models.CharField(max_length=7, blank=True)
    code = models.CharField(max_length=30, unique=True)
    entry = models.ForeignKey(Entry, models.PROTECT, related_name='reconciliations')
    kind = models.CharField(
        max_length=20, choices=[('settlement', '业务对账'), ('prepayment', '预付款核准'), ('refund', '退款对账')]
    )
    status = models.CharField(
        max_length=20,
        default='draft',
        choices=[
            ('pm_review', '待采购经理复核'),
            ('draft', '待确认'),
            ('confirmed', '已确认'),
            ('void', '已作废'),
        ],
    )
    snapshot = models.JSONField(default=dict, blank=True)
    counterparty_balance = money()
    approved_amount = money()
    basis = models.CharField(max_length=500, blank=True)
    document = models.ForeignKey('Document', models.PROTECT, null=True, blank=True, related_name='reconciliations')
    reason = models.CharField(max_length=500)
    pm_reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+'
    )
    pm_reviewed_at = models.DateTimeField(null=True, blank=True)
    pm_review_note = models.CharField(max_length=500, blank=True, default='')
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.CharField(max_length=500, blank=True)

    class Meta(LedgerModel.Meta):
        db_table = 'lean_reconciliation'
        constraints = [models.CheckConstraint(condition=Q(approved_amount__gt=0), name='lean_reconcile_positive')]


class SupplierStatement(LedgerModel):
    """供应商某月「已对账」标记：采购核对收货、退货与对方账单后提交，经采购经理复核通过后生效。
    供应商按确认的金额开票，财务据此确认月结；本身不是付款依据（付款依据见 Reconciliation）。

    金额是核对当时的口径，之后收退货或付款有变化时据此提示重新核对。
    """

    class ReviewStatus(models.TextChoices):
        PENDING_REVIEW = 'pending_review', '待采购经理复核'
        APPROVED = 'approved', '已复核'
        REJECTED = 'rejected', '已退回'

    supplier = models.ForeignKey('Partner', models.PROTECT, related_name='monthly_statements')
    # 标准件、非标件由各自的采购员分别对账；为空是分类以前两类合在一起对的账。
    kind = models.CharField(max_length=10, choices=BuyKind.choices, blank=True, default='')
    month = models.CharField(max_length=7)
    opening = money()
    received = money()
    returned = money()
    paid = money()
    closing = money()
    # 当月净付款中不是按本月对账单支付的部分：按本月对账单付款是对账的正常结果，不算对账后有变动。
    paid_outside = money()
    # 分批对账按采购单保存收退货和外部付款快照。空字典沿用旧版整月核对。
    order_checks = models.JSONField(default=dict, blank=True)
    # 前批已复核的 PO → [原始快照、批准该行的月结单 ID]。本批退回不撤销前批。
    prior_checks = models.JSONField(default=dict, blank=True)
    # 对账确认、当时还没开票的金额，即供应商应开票金额；为空表示旧版本登记。
    uninvoiced = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    reason = models.CharField(max_length=500)
    review_status = models.CharField(max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.APPROVED)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=500, blank=True, default='')
    void_reason = models.CharField(max_length=500, blank=True)

    class Meta(LedgerModel.Meta):
        db_table = 'lean_supplier_statement'
        verbose_name = '供应商月度对账'
        constraints = [
            models.UniqueConstraint(
                fields=['supplier', 'month', 'kind'], condition=Q(void_reason=''), name='lean_supplier_statement_unique'
            )
        ]


class BankAccount(BaseModel):
    """本公司的银行账户：账号对应开户行与简称，银行流水按账号显示「中国工商银行 基本户 ****0379」。"""

    account = models.CharField(max_length=40, unique=True)
    bank = models.CharField(max_length=20, blank=True, default='')
    alias = models.CharField(max_length=50, blank=True, default='')
    is_active = models.BooleanField(default=True)
    # 期初余额：opening_date 当日日终的账户余额；之后导入的流水在此基础上推算当前余额，供现金流预测带入。
    opening_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    opening_date = models.DateField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_bank_account'
        ordering = ['account']


class BankRecord(LedgerModel):
    import_fingerprint = models.CharField(max_length=64, null=True, blank=True, unique=True)
    source = models.JSONField(default=dict, blank=True)
    needs_review = models.BooleanField(default=False)
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='bank_records')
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

    class PayrollPart(models.TextChoices):
        NET = '', '实发工资'
        SOCIAL_SECURITY = 'social_security', '社保'
        HOUSING_FUND = 'housing_fund', '公积金'
        INCOME_TAX = 'income_tax', '个税'

    bank = models.ForeignKey(BankRecord, models.PROTECT, related_name='matches')
    payment = models.ForeignKey(Payment, models.PROTECT, null=True, blank=True, related_name='bank_matches')
    payroll_period = models.ForeignKey(
        'HRPayrollPeriod', models.PROTECT, null=True, blank=True, related_name='bank_matches'
    )
    company_expense = models.ForeignKey(
        'CompanyExpense', models.PROTECT, null=True, blank=True, related_name='bank_matches'
    )
    bill = models.ForeignKey('AcceptanceBill', models.PROTECT, null=True, blank=True, related_name='bank_redemptions')
    non_operating_kind = models.CharField(max_length=30, choices=NonOperatingKind.choices, blank=True, default='')
    # 工资表的哪一部分：空为实发工资代发；社保、公积金、个税按单位加个人合计代缴。
    payroll_part = models.CharField(max_length=20, choices=PayrollPart.choices, blank=True, default='')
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
                        bill__isnull=True,
                        payment__isnull=False,
                        payroll_period__isnull=True,
                        company_expense__isnull=True,
                        non_operating_kind='',
                    )
                    | Q(
                        bill__isnull=True,
                        payment__isnull=True,
                        payroll_period__isnull=False,
                        company_expense__isnull=True,
                        non_operating_kind='',
                    )
                    | Q(
                        bill__isnull=True,
                        payment__isnull=True,
                        payroll_period__isnull=True,
                        company_expense__isnull=False,
                        non_operating_kind='',
                    )
                    | (
                        Q(
                            bill__isnull=True,
                            payment__isnull=True,
                            payroll_period__isnull=True,
                            company_expense__isnull=True,
                        )
                        & ~Q(non_operating_kind='')
                    )
                    | Q(
                        bill__isnull=False,
                        payment__isnull=True,
                        payroll_period__isnull=True,
                        company_expense__isnull=True,
                        non_operating_kind='',
                    )
                ),
                name='lean_bank_match_one_target',
            ),
            models.CheckConstraint(
                condition=Q(payroll_part='') | Q(payroll_period__isnull=False), name='lean_bank_match_payroll_part'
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


class AcceptanceBill(LedgerModel):
    """商业承兑 / 银行承兑汇票台账：记录收票与付票（背书/开票），支持核销到应收应付并保留原始导入凭据。"""

    class BillType(models.TextChoices):
        BANK = 'bank_acceptance', '银行承兑'
        COMMERCIAL = 'commercial_acceptance', '商业承兑'

    class Direction(models.TextChoices):
        IN = 'in', '收票'
        OUT = 'out', '付票'

    bill_type = models.CharField(max_length=30, choices=BillType.choices)
    direction = models.CharField(max_length=10, choices=Direction.choices)
    endorsed_from = models.ForeignKey('self', models.PROTECT, null=True, blank=True, related_name='endorsements')
    bill_no = models.CharField(max_length=64)
    sub_range = models.CharField(max_length=35, blank=True, default='')
    amount = money()
    trade_date = models.DateField()
    issue_date = models.DateField(null=True, blank=True)
    maturity_date = models.DateField(null=True, blank=True)
    counterparty = models.CharField(max_length=150)
    drawer = models.CharField(max_length=150, blank=True, default='')
    acceptor = models.CharField(max_length=150, blank=True, default='')
    payee = models.CharField(max_length=150, blank=True, default='')
    account = models.CharField(max_length=100, blank=True, default='')
    business_type = models.CharField(max_length=40, blank=True, default='')
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='acceptance_bills')
    note = models.CharField(max_length=500, blank=True, default='')
    source = models.JSONField(default=dict, blank=True)
    import_fingerprint = models.CharField(max_length=64, null=True, blank=True, unique=True)
    void_reason = models.CharField(max_length=500, blank=True, default='')

    @property
    def reference_code(self):
        return f'{self.bill_no}:{self.sub_range}' if self.sub_range else self.bill_no

    class Meta(LedgerModel.Meta):
        db_table = 'lean_acceptance_bill'
        indexes = [
            models.Index(fields=['direction', 'trade_date'], name='lean_bill_dir_date'),
            models.Index(fields=['bill_type', 'maturity_date'], name='lean_bill_type_mat'),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name='lean_bill_positive'),
            models.UniqueConstraint(
                fields=['direction', 'bill_no', 'sub_range', 'trade_date'],
                condition=Q(void_reason=''),
                name='lean_bill_unique_active',
            ),
        ]


class BillMatch(ImmutableLedger):
    """承兑汇票与收付款流水的核销记录（不可变，撤销通过冲销行保留历史）。"""

    bill = models.ForeignKey(AcceptanceBill, models.PROTECT, related_name='matches')
    payment = models.ForeignKey(Payment, models.PROTECT, related_name='bill_matches')
    amount = money()
    reason = models.CharField(max_length=500)
    reversal_of = models.OneToOneField('self', models.PROTECT, null=True, blank=True, related_name='reversal')

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_bill_match'
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0, reversal_of__isnull=True) | Q(amount__lt=0, reversal_of__isnull=False),
                name='lean_bill_match_direction',
            )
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
    partner = models.ForeignKey('Partner', models.PROTECT, related_name='invoices')
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='invoices')
    sale = models.ForeignKey('SalesOrder', models.PROTECT, null=True, blank=True, related_name='invoices')
    purchase = models.ForeignKey('PurchaseOrder', models.PROTECT, null=True, blank=True, related_name='invoices')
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


class InvoiceAllocation(ImmutableLedger):
    """跨项目收票保留一张发票，按原应付记录含税分配额。作废状态跟随发票。"""

    invoice = models.ForeignKey(Invoice, models.PROTECT, related_name='allocations')
    entry = models.ForeignKey(Entry, models.PROTECT, related_name='invoice_allocations')
    amount = money()

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_invoice_allocation'
        constraints = [
            models.UniqueConstraint(fields=['invoice', 'entry'], name='lean_invoice_allocation_entry'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='lean_invoice_allocation_positive'),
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


class ExpenseClaim(StatusFlow, BaseModel):
    STATUS_FLOW_LABEL = '报销单'
    STATUS_FLOW = {
        'draft': {'cancelled', 'submitted'},
        'submitted': {'approved', 'cancelled', 'rejected'},
        'approved': {'paid', 'rejected'},
        'rejected': {'cancelled', 'submitted'},
        # 核付登记错了可以撤销，退回待核付。
        'paid': {'approved'},
        'cancelled': set(),
    }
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
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='expense_claims')
    task = models.ForeignKey('Task', models.PROTECT, null=True, blank=True, related_name='expense_claims')
    # 归属项目的来源：按出差申请、当天工时或在办任务自动带出（写明依据），或「本人选择」；未关联项目时为空。
    project_basis = models.CharField(max_length=120, blank=True, default='')
    expense_date = models.DateField()
    amount = money()
    title = models.CharField(max_length=150)
    detail = models.TextField(blank=True, default='')
    # 拍票识别时读出的发票号码，由服务端签名带回；报销人改明细也不会丢，查重复报销用。
    ticket_numbers = ArrayField(models.CharField(max_length=20), default=list, blank=True)
    # 识别出的票面合计，以及是否每张都核对无误；自动审核用，同样由服务端签名带回。
    ticket_total = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    ticket_clean = models.BooleanField(default=False)
    # 仅保存服务端签过名的逐票原始依据。旧单无逐票信息，不能用合计倒推各票金额。
    ticket_items = models.JSONField(default=list, blank=True)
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


class BossApproval(StatusFlow, LedgerModel):
    """总经理审批：付款（货款、退款、费用、报销、其他支出）、低毛利或大额签约、有逾期款时发货。

    只记录批没批、批到多少，不是第二套账；实际付款仍看 Payment、报销单和银行核销。
    """

    class Kind(models.TextChoices):
        SUPPLIER = 'supplier', '供应商付款'
        REFUND = 'refund', '退客户款'
        PROJECT = 'project', '项目费用'
        CLAIM = 'claim', '员工报销'
        COMPANY = 'company', '公司日常费用'
        OTHER = 'other', '借款、押金等其他支出'
        SALE = 'sale', '签约'
        SHIPMENT = 'shipment', '有逾期款时发货'
        CHANGE = 'change', '重要改动'

    class Status(models.TextChoices):
        PENDING = 'pending', '待总经理审批'
        APPROVED = 'approved', '已批准'
        REJECTED = 'rejected', '未批准'
        VOID = 'void', '已失效'

    STATUS_FLOW_LABEL = '总经理审批'
    STATUS_FLOW = {
        'pending': {'approved', 'rejected', 'void'},
        # 批错了、事情还没办的可以撤回，回到待审批。
        'approved': {'void', 'pending'},
        'rejected': {'void'},
        'void': set(),
    }

    kind = models.CharField(max_length=20, choices=Kind.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    title = models.CharField(max_length=200)
    payee = models.CharField(max_length=150, blank=True, default='')
    amount = money()
    claim = models.ForeignKey('ExpenseClaim', models.PROTECT, null=True, blank=True, related_name='boss_approvals')
    company_expense = models.ForeignKey(
        'CompanyExpense', models.PROTECT, null=True, blank=True, related_name='boss_approvals'
    )
    sale = models.ForeignKey('SalesOrder', models.PROTECT, null=True, blank=True, related_name='boss_approvals')
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='boss_approvals')
    # 其他支出核销到的银行流水；先批后付的在核销时填上，先付的在补批时就有。
    bank_match = models.ForeignKey('BankMatch', models.PROTECT, null=True, blank=True, related_name='boss_approvals')
    # 放行一次发货就用掉，下一批有逾期款要重新批。
    used_at = models.DateTimeField(null=True, blank=True)
    detail = models.CharField(max_length=500, blank=True, default='')
    # 重要改动：批准后按这里存的原申请办理，见 services/change_approval.py。
    operation = models.CharField(max_length=60, blank=True, default='')
    payload = models.JSONField(default=dict, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')

    class Meta(LedgerModel.Meta):
        db_table = 'lean_boss_approval'
        indexes = [models.Index(fields=['status', 'id'], name='lean_boss_apr_status')]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0) | Q(kind='change', amount=0), name='lean_boss_apr_positive'
            )
        ]


class BossApprovalLine(ImmutableLedger):
    """批到哪笔款项、累计可以付到多少（limit 含审批前已付的），分次付款不用逐次扣减。"""

    approval = models.ForeignKey(BossApproval, models.PROTECT, related_name='lines')
    entry = models.ForeignKey(Entry, models.PROTECT, related_name='approval_lines')
    amount = money()
    limit = money()

    class Meta(ImmutableLedger.Meta):
        db_table = 'lean_boss_approval_line'
        constraints = [
            models.UniqueConstraint(fields=['approval', 'entry'], name='lean_boss_apr_line_entry'),
            models.CheckConstraint(
                condition=Q(amount__gt=0, limit__gte=F('amount')), name='lean_boss_apr_line_positive'
            ),
        ]


class LogisticsExpense(StatusFlow, BaseModel):
    """采购登记的快递费与物流费：支持单笔挂项目或月结账单批量导入（留空项目归入公司公共物流费）。

    流程：采购员录入（待采购经理复核）→ 采购经理复核通过（自动生成唯一的项目费用 Entry 或公司日常费用 CompanyExpense）
    → 财务对公付款并核销银行流水（绝不重复计入项目成本或公司费用）。
    采购经理本人录入视为已过采购经理节点，直接生效进入待财务付款。
    """

    STATUS_FLOW_LABEL = '快递与物流费'
    STATUS_FLOW = {
        'pm_review': {'approved', 'rejected', 'cancelled'},
        'rejected': {'pm_review', 'approved', 'cancelled'},
        'approved': {'paid', 'cancelled'},
        'paid': set(),
        'cancelled': set(),
    }

    class Kind(models.TextChoices):
        COURIER = 'courier', '快递费'
        FREIGHT = 'freight', '物流货运'

    class Status(models.TextChoices):
        PM_REVIEW = 'pm_review', '待采购经理复核'
        APPROVED = 'approved', '待财务付款'
        PAID = 'paid', '已付款入账'
        REJECTED = 'rejected', '采购经理已退回'
        CANCELLED = 'cancelled', '已作废'

    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.COURIER)
    ship_date = models.DateField()
    billing_month = models.CharField(max_length=7)
    carrier = models.CharField(max_length=120)
    waybill_no = models.CharField(max_length=80, blank=True, default='')
    project = models.ForeignKey('Project', models.PROTECT, null=True, blank=True, related_name='logistics_expenses')
    amount = money()
    description = models.CharField(max_length=200)
    note = models.CharField(max_length=500, blank=True, default='')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PM_REVIEW)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=500, blank=True, default='')
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    paid_at = models.DateTimeField(null=True, blank=True)
    pay_note = models.CharField(max_length=500, blank=True, default='')
    cancel_reason = models.CharField(max_length=500, blank=True, default='')
    entry = models.OneToOneField(Entry, models.PROTECT, null=True, blank=True, related_name='logistics_expense')
    company_expense = models.OneToOneField(
        CompanyExpense, models.PROTECT, null=True, blank=True, related_name='logistics_expense'
    )
    payment = models.ForeignKey(Payment, models.PROTECT, null=True, blank=True, related_name='logistics_expenses')
    bank_record = models.ForeignKey(
        BankRecord, models.PROTECT, null=True, blank=True, related_name='logistics_expenses'
    )

    class Meta(BaseModel.Meta):
        db_table = 'lean_logistics_expense'
        indexes = [
            models.Index(fields=['billing_month', 'status'], name='lean_logexp_month_status'),
            models.Index(fields=['carrier', 'billing_month'], name='lean_logexp_carrier_month'),
            models.Index(fields=['waybill_no'], name='lean_logexp_waybill'),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name='lean_logexp_positive'),
        ]


class ApprovalInstance(BaseModel):
    """单据提交时固化的审批流程快照与逐级审批进度。

    在「设置 → 审批与管控」修改自定义审批流后，仅对后续新提交的单据生效；
    在途待审单据严格按本表保存的 steps 快照走完，避免中途改规则导致流程错乱。
    """

    class Status(models.TextChoices):
        PENDING = 'pending', '审批中'
        APPROVED = 'approved', '已通过'
        REJECTED = 'rejected', '已驳回'
        CANCELLED = 'cancelled', '已取消'

    flow_key = models.CharField(max_length=40)
    resource = models.CharField(max_length=80)
    revision = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=True)
    strict_order = models.BooleanField(default=True)
    steps = models.JSONField(default=list, blank=True)
    current_index = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)

    class Meta(BaseModel.Meta):
        db_table = 'lean_approval_instance'
        indexes = [
            models.Index(fields=['resource', 'active'], name='lean_apr_inst_res_act'),
            models.Index(fields=['flow_key', 'status'], name='lean_apr_inst_flow_st'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['resource'],
                condition=Q(active=True, is_deleted=False),
                name='lean_apr_inst_active_resource',
            ),
        ]
