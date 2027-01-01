from collections import Counter

from django.utils import timezone
from rest_framework import serializers

from apps.accounts.models import User
from apps.core.permissions import (
    BOM_WRITERS,
    MANAGERS,
    MONEY_READERS,
    PRODUCTION_MANAGERS,
    PURCHASERS,
    can_manage_task,
    can_read_stock_value,
    has_role,
    project_allowed,
    project_read_allowed,
)

from .models import (
    BOMLine,
    Delivery,
    Entry,
    IssueSlip,
    Item,
    Partner,
    Payment,
    Project,
    PurchaseLine,
    PurchaseOrder,
    Stock,
    StockMove,
    Task,
    TimeEntry,
)
from .services import buy_kinds, payment_terms
from .services.common import ZERO, live_receipts, move_day, price_text, rounded
from .services.execution import stage_cancel_block
from .services.finance import balance, paid
from .services.procurement_rules import stock_reviewing
from .services.task_supervision import can_confirm_task, supervisor_id
from .task_milestones import AUTOMATIC, PRE_SHIPMENT, node_label, stage_label


def ambiguous_people():
    """姓名或账号能对应多名人员的称呼；与导入人员时的匹配口径一致，停用人员也计入。"""
    matches = Counter()
    for username, display_name in User.objects.values_list('username', 'display_name'):
        matches.update({username, display_name} - {''})
    return {name for name, count in matches.items() if count > 1}


def person_name(user, ambiguous):
    """人员统一显示：姓名为空回落账号；重名或与他人账号相同时附上账号，导出后仍可原样导回。"""
    if user is None:
        return ''
    name = user.display_name or user.username
    return f'{name}（账号：{user.username}）' if name in ambiguous else name


class PersonNameField(serializers.Field):
    """一次序列化（含整页列表）只统计一次重名，查询数不随行数增长。"""

    def __init__(self, **kwargs):
        super().__init__(read_only=True, **kwargs)

    def to_representation(self, user):
        root = self.root
        if not hasattr(root, '_ambiguous_people'):
            root._ambiguous_people = ambiguous_people()
        return person_name(user, root._ambiguous_people)


def buy_viewer(serializer):
    """整页共用一个采购分工判断，不逐行查项目。"""
    root = serializer.root
    if not hasattr(root, '_buy_viewer'):
        root._buy_viewer = buy_kinds.Viewer(serializer.context['request'].user)
    return root._buy_viewer


class MoneyFilter:
    sensitive_fields = ()
    money_roles = MONEY_READERS
    # 没有项目归属的行不受项目范围约束；设置后这类行改按它判断（如库存金额 can_read_stock_value），
    # 否则沿用 money_roles。
    unscoped_money = None

    def money_visible(self, instance):
        if isinstance(instance, Project):
            project_id = instance.pk
        elif isinstance(instance, PurchaseLine):
            project_id = instance.purchase.project_id
        elif isinstance(instance, TimeEntry):
            project_id = instance.task.project_id
        else:
            project_id = getattr(instance, 'project_id', None)
        request = self.context['request']
        if project_id is None and self.unscoped_money is not None:
            return self.unscoped_money(request.user)
        return project_read_allowed(request, project_id, self.money_roles)

    def exports_money(self, user):
        """导出是否保留金额列：有任一类行可见即保留表头，逐行仍由 to_representation 过滤。"""
        return has_role(user, self.money_roles) or bool(self.unscoped_money and self.unscoped_money(user))

    def to_representation(self, instance):
        result = super().to_representation(instance)
        if not self.money_visible(instance):
            for field in self.sensitive_fields:
                result.pop(field, None)
        return result


class ItemListSerializer(serializers.ListSerializer):
    """整页一起查版本链，不随行数逐条查询。"""

    def to_representation(self, data):
        items = list(data.all() if hasattr(data, 'all') else data)
        if 'newer_revision' in self.child.fields:
            from .services.revision_chain import newer

            self.child.context['newer_revisions'] = newer([item.pk for item in items])
        return super().to_representation(items)


class ItemSerializer(serializers.ModelSerializer):
    # 「该图已有新版」：只在物料列表、详情和查重候选里返回，导出与删除快照不带这一列。
    newer_revision = serializers.SerializerMethodField()

    class Meta:
        model = Item
        list_serializer_class = ItemListSerializer
        fields = [
            'id',
            'code',
            'name',
            'specification',
            'drawing_number',
            'drawing_revision',
            'product_category',
            'brand',
            'part_type',
            'unit',
            'purchase_url',
            'safety_stock',
            'lead_days',
            'is_active',
            'updated_at',
            'newer_revision',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.context.get('revision_hints'):
            self.fields.pop('newer_revision', None)

    def get_newer_revision(self, obj):
        known = self.context.get('newer_revisions')
        if known is None:
            from .services.revision_chain import newer

            known = newer([obj.pk])
        return known.get(obj.pk)


class PartnerSerializer(serializers.ModelSerializer):
    # 收款账号有改动在等人核实；档案里显示的仍是原账号。
    bank_change_pending = serializers.SerializerMethodField()

    def get_bank_change_pending(self, obj):
        return getattr(obj, 'bank_change_pending', False)

    class Meta:
        model = Partner
        fields = [
            'id',
            'code',
            'name',
            'kind',
            'contact',
            'phone',
            'email',
            'address',
            'tax_id',
            'bank_name',
            'bank_account',
            'invoice_type',
            'payment_term',
            'payment_days',
            'bank_change_pending',
            'is_active',
            'updated_at',
        ]


class ProjectSerializer(MoneyFilter, serializers.ModelSerializer):
    can_manage = serializers.SerializerMethodField()
    can_edit_bom = serializers.SerializerMethodField()
    can_manage_production = serializers.SerializerMethodField()
    can_register_service = serializers.SerializerMethodField()
    can_read_money = serializers.SerializerMethodField()
    can_edit_purchase = serializers.SerializerMethodField()

    def get_can_manage_production(self, obj):
        return project_allowed(self.context['request'].user, obj, PRODUCTION_MANAGERS)

    def get_can_register_service(self, obj):
        if not obj.requires_delivery:
            return False
        if obj.status == 'closed':
            return self.get_can_manage(obj)
        return self.get_can_manage_production(obj) and obj.status in {'delivering', 'warranty'}

    def get_can_manage(self, obj):
        return project_allowed(self.context['request'].user, obj, MANAGERS)

    def get_can_edit_bom(self, obj):
        return project_allowed(self.context['request'].user, obj, BOM_WRITERS)

    def get_can_read_money(self, obj):
        return project_allowed(self.context['request'].user, obj, MONEY_READERS)

    def get_can_edit_purchase(self, obj):
        return project_allowed(self.context['request'].user, obj, PURCHASERS)

    quote_amount = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)
    contract_amount = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)
    contract_date = serializers.DateField(read_only=True)
    contract_due_date = serializers.SerializerMethodField()

    def get_contract_due_date(self, obj):
        if obj.contract_date and self.get_can_manage(obj) and obj.sale.due_date:
            return obj.sale.due_date.isoformat()
        return None

    sensitive_fields = ('quote_amount', 'contract_amount')
    customer_name = serializers.CharField(read_only=True)
    manager_name = PersonNameField(source='manager')
    # 仅项目列表、详情的查询带这些统计；其他入口（如删除快照）没有统计时返回空。
    shipped_units = serializers.IntegerField(read_only=True)
    accepted_units = serializers.IntegerField(read_only=True)
    engineering_total = serializers.IntegerField(read_only=True)
    engineering_done = serializers.IntegerField(read_only=True)
    service_open = serializers.IntegerField(read_only=True)
    task_total = serializers.SerializerMethodField()
    task_done = serializers.SerializerMethodField()
    task_overdue = serializers.SerializerMethodField()

    def get_task_total(self, obj):
        return getattr(obj, 'task_total', None)

    def get_task_done(self, obj):
        return getattr(obj, 'task_done', None)

    def get_task_overdue(self, obj):
        return getattr(obj, 'task_overdue', None)

    # 概览直接列出成员姓名；同名规则与负责人一致。成员已随项目查询预取，不逐行查库。
    member_names = serializers.SerializerMethodField()
    # 区分「没有销售合同」与「有销售单但尚未签约」，页头不再把两者都显示成合同 ¥ 0.00。
    has_sale = serializers.SerializerMethodField()
    pending_sale_code = serializers.SerializerMethodField()

    def get_pending_sale_code(self, obj):
        if obj.pending_sale_id and self.get_can_manage(obj):
            return obj.pending_sale.code
        return None

    def get_member_names(self, obj):
        root = self.root
        if not hasattr(root, '_ambiguous_people'):
            root._ambiguous_people = ambiguous_people()
        return [person_name(user, root._ambiguous_people) for user in sorted(obj.members.all(), key=lambda u: u.pk)]

    def get_has_sale(self, obj):
        return hasattr(obj, 'sale')

    class Meta:
        model = Project
        fields = [
            'can_manage',
            'can_edit_bom',
            'can_manage_production',
            'can_register_service',
            'can_read_money',
            'can_edit_purchase',
            'id',
            'code',
            'name',
            'customer',
            'customer_name',
            'manager',
            'manager_name',
            'members',
            'member_names',
            'has_sale',
            'pending_sale_code',
            'project_type',
            'requires_delivery',
            'task_supervisors',
            'supervisor_revision',
            'kickoff_date',
            'status',
            'requirements',
            'due_date',
            'quote_amount',
            'contract_amount',
            'contract_date',
            'contract_due_date',
            'equipment_quantity',
            'warranty_months',
            'shipped_units',
            'accepted_units',
            'engineering_total',
            'engineering_done',
            'service_open',
            'task_total',
            'task_done',
            'task_overdue',
            'is_stock_pool',
            'close_reason',
            'created_at',
            'updated_at',
        ]


class BOMSerializer(serializers.ModelSerializer):
    can_edit_bom = serializers.SerializerMethodField()

    def get_can_edit_bom(self, obj):
        return project_allowed(self.context['request'].user, obj.project, BOM_WRITERS)

    specification = serializers.CharField(source='item.specification', read_only=True)
    drawing_number = serializers.CharField(source='item.drawing_number', read_only=True)
    drawing_revision = serializers.CharField(source='item.drawing_revision', read_only=True)
    product_category = serializers.CharField(source='item.product_category', read_only=True)
    brand = serializers.CharField(source='item.brand', read_only=True)
    part_type = serializers.CharField(source='item.part_type', read_only=True)
    item_code = serializers.CharField(source='item.code', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    unit = serializers.CharField(source='item.unit', read_only=True)
    purchase_url = serializers.CharField(source='item.purchase_url', read_only=True)

    class Meta:
        model = BOMLine
        fields = [
            'can_edit_bom',
            'specification',
            'drawing_number',
            'drawing_revision',
            'product_category',
            'required_date',
            'application_date',
            'applicant',
            'id',
            'project',
            'item',
            'item_code',
            'item_name',
            'brand',
            'part_type',
            'assembly_unit',
            'unit',
            'purchase_url',
            'quantity',
            'change_note',
            'remark',
            'updated_at',
        ]


class PurchaseLineSerializer(MoneyFilter, serializers.ModelSerializer):
    assembly_unit = serializers.CharField(source='bom_line.assembly_unit', read_only=True, default='')
    unit_price = serializers.SerializerMethodField()
    sensitive_fields = ('unit_price',)
    money_roles = MONEY_READERS | PURCHASERS
    item_code = serializers.CharField(source='item.code', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)

    specification = serializers.CharField(source='item.specification', read_only=True)
    drawing_number = serializers.CharField(source='item.drawing_number', read_only=True)
    drawing_revision = serializers.CharField(source='item.drawing_revision', read_only=True)
    brand = serializers.CharField(source='item.brand', read_only=True)
    product_category = serializers.CharField(source='item.product_category', read_only=True)
    part_type = serializers.CharField(source='item.part_type', read_only=True)
    unit = serializers.CharField(source='item.unit', read_only=True)
    purchase_url = serializers.CharField(source='item.purchase_url', read_only=True)
    bom_quantity = serializers.DecimalField(
        source='bom_line.quantity', max_digits=18, decimal_places=3, read_only=True, allow_null=True, default=None
    )
    # 换版产生的明细：由哪个旧版物料转来或返修改制而来。
    revision_from = serializers.CharField(source='revision.old_item.code', read_only=True, default='')
    revision_from_name = serializers.CharField(source='revision.old_item.name', read_only=True, default='')

    def get_unit_price(self, obj):
        return price_text(obj.unit_price)

    class Meta:
        model = PurchaseLine
        fields = [
            'id',
            'item',
            'item_code',
            'item_name',
            'specification',
            'drawing_number',
            'drawing_revision',
            'brand',
            'product_category',
            'part_type',
            'unit',
            'purchase_url',
            'bom_quantity',
            'bom_line',
            'service_task',
            'assembly_unit',
            'due_date',
            'remark',
            'cost_reason',
            'pending_quantity',
            'quantity',
            'unit_price',
            'received_quantity',
            'cancelled_quantity',
            'returned_quantity',
            'replace_quantity',
            'revision_role',
            'revision_pending',
            'revision_from',
            'revision_from_name',
        ]


class PurchaseLineDetailSerializer(PurchaseLineSerializer):
    """采购详情里的明细另带逐批合格入库记录，便于追溯每批到货日期；列表和导出不带，避免多读流水。"""

    receipts = serializers.SerializerMethodField()
    last_received_date = serializers.SerializerMethodField()

    def _receipts(self, obj):
        moves = getattr(obj, 'receipt_moves', None)
        if moves is None:
            moves = list(live_receipts(StockMove.objects.filter(purchase_line=obj)).select_related('stock'))
        # 历史流水没有填写实际收货日时按登记当天计，与账期、质保起算口径一致。
        dated = [(move.received_date or timezone.localdate(move.created_at), move) for move in moves]
        return sorted(dated, key=lambda pair: (pair[0], pair[1].pk))

    def get_receipts(self, obj):
        return [
            {
                'id': move.pk,
                'received_date': day.isoformat(),
                'quantity': str(move.quantity),
                'location': move.stock.location,
            }
            for day, move in self._receipts(obj)
        ]

    def get_last_received_date(self, obj):
        receipts = self._receipts(obj)
        return receipts[-1][0].isoformat() if receipts else None

    class Meta(PurchaseLineSerializer.Meta):
        fields = [*PurchaseLineSerializer.Meta.fields, 'receipts', 'last_received_date']


class PurchaseSerializer(serializers.ModelSerializer):
    original_po = serializers.CharField(read_only=True)
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    can_manage = serializers.SerializerMethodField()
    can_approve = serializers.SerializerMethodField()
    can_edit_purchase = serializers.SerializerMethodField()
    # 未批准采购单的修改、提交、整单作废：建单人或采购审批岗位，见 supply.draft_owner_allowed。
    can_edit_draft = serializers.SerializerMethodField()
    can_read_contract = serializers.SerializerMethodField()
    can_read_money = serializers.SerializerMethodField()
    reversal_request = serializers.SerializerMethodField()
    change_request = serializers.SerializerMethodField()
    can_review_change = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(read_only=True)
    # 谁建的、谁提交的；回到草稿的单子另写明是退回、同意修改申请还是反审，谁、何时、为什么。
    created_by_name = PersonNameField(source='created_by')
    first_approved_by_name = PersonNameField(source='first_approved_by')
    submitted_by_name = serializers.SerializerMethodField()
    returned_action = serializers.SerializerMethodField()
    returned_note = serializers.SerializerMethodField()
    returned_reason = serializers.SerializerMethodField()

    def _trail(self, obj):
        from .services.supply import purchase_trail

        if not hasattr(self, '_purchase_trail'):
            page = self.parent.instance if isinstance(self.parent, serializers.ListSerializer) else [obj]
            self._purchase_trail = purchase_trail(page)
            ids = {row['submitted_by'] for row in self._purchase_trail.values()} | {
                row['returned']['actor'] for row in self._purchase_trail.values() if row['returned']
            }
            self._trail_people = {user.pk: user for user in User.objects.filter(pk__in=ids - {None})}
            root = self.root
            if not hasattr(root, '_ambiguous_people'):
                root._ambiguous_people = ambiguous_people()
        if obj.pk not in self._purchase_trail:
            del self._purchase_trail
            return self._trail(obj)
        return self._purchase_trail[obj.pk]

    def _person(self, user_id):
        return person_name(self._trail_people.get(user_id), self.root._ambiguous_people)

    def get_submitted_by_name(self, obj):
        return self._person(self._trail(obj)['submitted_by'])

    def get_returned_action(self, obj):
        returned = self._trail(obj)['returned']
        return returned['action'] if returned else ''

    def get_returned_reason(self, obj):
        returned = self._trail(obj)['returned']
        return returned['reason'] if returned else ''

    def get_returned_note(self, obj):
        returned = self._trail(obj)['returned']
        if not returned:
            return ''
        when = timezone.localtime(returned['at']).strftime('%m-%d %H:%M')
        note = f'{self._person(returned["actor"])} {when} {returned["action"]}'
        return f'{note}：{returned["reason"]}' if returned['reason'] else note

    def get_reversal_request(self, obj):
        from .services.purchase_reversals import pending_by_order

        if not hasattr(self, '_pending_reversals'):
            page = self.parent.instance if isinstance(self.parent, serializers.ListSerializer) else [obj]
            self._pending_reversals = pending_by_order(page, self.context['request'].user)
        return self._pending_reversals.get(obj.pk)

    def get_change_request(self, obj):
        from .services.purchase_changes import pending_requests

        if not hasattr(self, '_pending_changes'):
            page = self.parent.instance if isinstance(self.parent, serializers.ListSerializer) else [obj]
            self._pending_changes = pending_requests(page)
        return self._pending_changes.get(obj.pk)

    def get_can_review_change(self, obj):
        from .services.supply import applicants_by_purchase

        if not self.get_change_request(obj) or not self.get_can_approve(obj):
            return False
        user = self.context['request'].user
        if not hasattr(self, '_change_applicants'):
            page = self.parent.instance if isinstance(self.parent, serializers.ListSerializer) else [obj]
            self._change_applicants = applicants_by_purchase(page)
        return user.pk not in self._change_applicants[obj.pk]

    def get_can_manage(self, obj):
        # 采购单上的经理动作属于采购业务，公共备库的补库采购同样由经理处理。
        return project_allowed(self.context['request'].user, obj.project, MANAGERS, stock_pool=True)

    def get_can_approve(self, obj):
        from apps.core.permissions import BUSINESS_MANAGERS, BUSINESS_PURCHASE_APPROVERS

        user = self.context['request'].user
        if obj.first_approved_by_id:
            # 已过一级审批、待终审：仅限项目经理或总经理，且不能与一级审批人为同一人。
            from .services import boss_approval, supply

            if not has_role(user, boss_approval.DECIDERS) and boss_approval.purchase_line(obj, supply.total(obj)):
                return False
            return project_allowed(user, obj.project, BUSINESS_MANAGERS, stock_pool=True) and (
                user.pk != obj.first_approved_by_id
            )
        return project_allowed(user, obj.project, BUSINESS_PURCHASE_APPROVERS)

    def get_can_edit_purchase(self, obj):
        return project_allowed(self.context['request'].user, obj.project, PURCHASERS)

    def get_can_edit_draft(self, obj):
        from .services.supply import draft_owner_allowed

        user = self.context['request'].user
        return self.get_can_edit_purchase(obj) and draft_owner_allowed(user, obj)

    def get_can_read_contract(self, obj):
        return project_allowed(self.context['request'].user, obj.project, MONEY_READERS | PURCHASERS)

    def get_can_read_money(self, obj):
        return project_allowed(self.context['request'].user, obj.project, MONEY_READERS)

    lines = PurchaseLineSerializer(many=True, read_only=True)
    project_code = serializers.CharField(source='project.code', read_only=True)
    project_name = serializers.CharField(source='project.name', read_only=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)
    next_delivery_date = serializers.SerializerMethodField()

    def get_next_delivery_date(self, obj):
        dates = [
            line.due_date or obj.due_date
            for line in obj.lines.all()
            # 已到货待检（隔离）的数量算已到货，与流程进度同一口径，不误报未交货逾期；退货待补发纳入剩余待交货。
            if line.quantity + line.replace_quantity
            > line.received_quantity + line.cancelled_quantity + line.pending_quantity
        ]
        return min(dates) if dates else None

    class Meta:
        model = PurchaseOrder
        fields = [
            'kind',
            'kind_label',
            'first_approved_by_name',
            'first_approved_at',
            'can_manage',
            'can_approve',
            'can_edit_purchase',
            'can_edit_draft',
            'can_read_contract',
            'can_read_money',
            'reversal_request',
            'change_request',
            'can_review_change',
            'id',
            'code',
            'original_po',
            'project',
            'project_name',
            'project_code',
            'supplier',
            'supplier_name',
            'payment_due_date',
            'payment_term',
            'payment_days',
            'warranty_months',
            'next_delivery_date',
            'status',
            'order_date',
            'due_date',
            'note',
            'lines',
            'created_at',
            'updated_at',
            'created_by_name',
            'submitted_by_name',
            'returned_action',
            'returned_note',
            'returned_reason',
        ]


class PurchaseDetailSerializer(PurchaseSerializer):
    lines = PurchaseLineDetailSerializer(many=True, read_only=True)
    supplier_editable = serializers.SerializerMethodField()

    def get_supplier_editable(self, obj):
        from .services.supply import supplier_editable

        return self.get_can_edit_purchase(obj) and supplier_editable(obj)

    class Meta(PurchaseSerializer.Meta):
        fields = [*PurchaseSerializer.Meta.fields, 'supplier_editable']


class StockSerializer(MoneyFilter, serializers.ModelSerializer):
    sensitive_fields = ('value',)
    # 库存行没有项目归属，结存金额汇总了各项目的采购成本：只按库存金额口径授权，不因经理身份可见。
    money_roles = frozenset()
    unscoped_money = staticmethod(can_read_stock_value)
    item_code = serializers.CharField(source='item.code', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    specification = serializers.CharField(source='item.specification', read_only=True)
    brand = serializers.CharField(source='item.brand', read_only=True)
    part_type = serializers.CharField(source='item.part_type', read_only=True)
    unit = serializers.CharField(source='item.unit', read_only=True)

    drawing_number = serializers.CharField(source='item.drawing_number', read_only=True)
    drawing_revision = serializers.CharField(source='item.drawing_revision', read_only=True)
    product_category = serializers.CharField(source='item.product_category', read_only=True)
    # 库存列表按库位行附带最近一次采购合格入库日期（列表查询注解，不另存字段）。
    last_received_date = serializers.DateField(read_only=True, default=None)
    # 启用库存差异审核后经理也能盘点；列表各行相同，只读一次设置。
    manager_count = serializers.SerializerMethodField()

    def money_visible(self, instance):
        return super().money_visible(instance) and buy_viewer(self).sees_item(instance.item)

    def get_manager_count(self, stock) -> bool:
        if not hasattr(self, '_manager_count'):
            self._manager_count = stock_reviewing()
        return self._manager_count

    class Meta:
        model = Stock
        fields = [
            'id',
            'item',
            'item_code',
            'item_name',
            'specification',
            'drawing_number',
            'drawing_revision',
            'product_category',
            'brand',
            'part_type',
            'unit',
            'location',
            'quantity',
            'value',
            'last_received_date',
            'manager_count',
            'updated_at',
        ]


class MoveSerializer(MoneyFilter, serializers.ModelSerializer):
    sensitive_fields = ('value', 'supplier_credit')
    # 关联项目的流水沿用项目金额范围；期初、盘点等无项目流水与库存结存同一口径。
    unscoped_money = staticmethod(can_read_stock_value)
    item_name = serializers.CharField(source='stock.item.name', read_only=True)
    item_code = serializers.CharField(source='stock.item.code', read_only=True)
    unit = serializers.CharField(source='stock.item.unit', read_only=True)
    item = serializers.IntegerField(source='stock.item_id', read_only=True)
    location = serializers.CharField(source='stock.location', read_only=True)
    # 流水能追到领给哪个项目、来自哪张采购单、谁办理的，便于从流水跳回原单据。
    project_code = serializers.CharField(source='project.code', read_only=True, default='')
    project_name = serializers.CharField(source='project.name', read_only=True, default='')
    partner_name = serializers.CharField(source='partner.name', read_only=True, default='')
    purchase = serializers.IntegerField(source='purchase_line.purchase_id', read_only=True, default=None)
    purchase_code = serializers.CharField(source='purchase_line.purchase.code', read_only=True, default='')
    slip_code = serializers.CharField(source='slip.code', read_only=True, default='')
    recipient = serializers.CharField(source='slip.recipient', read_only=True, default='')
    created_by_name = PersonNameField(source='created_by')
    # 业务日期：收货、领料、退料等实际发生的日期，补录时与登记时间（created_at）不同。
    business_date = serializers.SerializerMethodField()
    received_date = serializers.SerializerMethodField()
    # 采购收货已在反审时冲回（列表查询带注解；其他读取默认未冲回）。
    reversed = serializers.BooleanField(read_only=True, default=False)

    def to_representation(self, instance):
        result = super().to_representation(instance)
        line = instance.purchase_line
        kind = line.purchase.kind if line else buy_kinds.item_kind(instance.stock.item)
        if not buy_viewer(self).sees(kind, instance.project_id):
            # 另一类采购的流水只看数量。
            for field in ('value', 'supplier_credit', 'partner', 'partner_name', 'purchase', 'purchase_code'):
                result.pop(field, None)
        return result

    def get_business_date(self, obj):
        return move_day(obj).isoformat()

    def get_received_date(self, obj):
        # 只有采购收货才有实际收货日期；其他出入库补录的日期看 business_date。
        return obj.received_date.isoformat() if obj.received_date and obj.kind == 'receipt' else None

    class Meta:
        model = StockMove
        fields = [
            'id',
            'stock',
            'item',
            'item_code',
            'item_name',
            'unit',
            'location',
            'project',
            'project_code',
            'project_name',
            'partner',
            'partner_name',
            'task',
            'purchase',
            'purchase_code',
            'purchase_line',
            'slip',
            'slip_code',
            'recipient',
            'source',
            'undoes',
            'kind',
            'quantity',
            'value',
            'supplier_credit',
            'business_date',
            'received_date',
            'reason',
            'remark',
            'created_at',
            'created_by',
            'created_by_name',
            'reversed',
        ]


class IssueSlipSerializer(serializers.ModelSerializer):
    """领料单列表：单头加物料摘要；明细行在详情里给出（列表按页预取流水，查询数不随行数增长）。"""

    project_code = serializers.CharField(source='project.code', read_only=True)
    project_name = serializers.CharField(source='project.name', read_only=True)
    task_title = serializers.CharField(source='task.title', read_only=True, default='')
    created_by_name = PersonNameField(source='created_by')
    issued_on = serializers.DateField(read_only=True, default=None)
    line_count = serializers.SerializerMethodField()
    items_summary = serializers.SerializerMethodField()
    # 冲回状态：reverse 反审、red 红冲，未冲回为空；原单与重新领料的新单互相指向。
    reversal_mode = serializers.SerializerMethodField()
    reversal_label = serializers.SerializerMethodField()
    reversal_reason = serializers.SerializerMethodField()
    reversed_at = serializers.SerializerMethodField()
    reversed_by_name = PersonNameField(source='reversal.created_by', default='')
    replaces_code = serializers.CharField(source='replaces.code', read_only=True, default='')
    replacement = serializers.SerializerMethodField()
    replacement_code = serializers.SerializerMethodField()

    def get_reversal_mode(self, obj):
        return obj.reversal.mode if hasattr(obj, 'reversal') else ''

    def get_reversal_label(self, obj):
        return f'已{obj.reversal.get_mode_display()}' if hasattr(obj, 'reversal') else ''

    def get_reversal_reason(self, obj):
        return obj.reversal.reason if hasattr(obj, 'reversal') else ''

    def get_reversed_at(self, obj):
        return timezone.localtime(obj.reversal.created_at).isoformat() if hasattr(obj, 'reversal') else None

    def get_replacement(self, obj):
        return obj.replacement.pk if hasattr(obj, 'replacement') else None

    def get_replacement_code(self, obj):
        return obj.replacement.code if hasattr(obj, 'replacement') else ''

    def get_line_count(self, obj):
        return len(obj.moves.all())

    def get_items_summary(self, obj):
        names = list(dict.fromkeys(move.stock.item.name for move in obj.moves.all()))
        return '、'.join(names[:3]) + (f' 等 {len(names)} 种' if len(names) > 3 else '')

    class Meta:
        model = IssueSlip
        fields = [
            'id',
            'code',
            'project',
            'project_code',
            'project_name',
            'task',
            'task_title',
            'reason',
            'recipient',
            'issued_on',
            'line_count',
            'items_summary',
            'reversal_mode',
            'reversal_label',
            'reversal_reason',
            'reversed_at',
            'reversed_by_name',
            'replaces',
            'replaces_code',
            'replacement',
            'replacement_code',
            'created_at',
            'created_by',
            'created_by_name',
        ]


class IssueSlipDetailSerializer(IssueSlipSerializer):
    """领料单详情（打印）：逐条领料流水，数量取正数；不含成本金额。"""

    lines = serializers.SerializerMethodField()

    def get_lines(self, obj):
        return [
            {
                'id': move.pk,
                'stock': move.stock_id,
                'item': move.stock.item_id,
                'item_code': move.stock.item.code,
                'item_name': move.stock.item.name,
                'specification': move.stock.item.specification,
                'brand': move.stock.item.brand,
                'drawing_number': move.stock.item.drawing_number,
                'drawing_revision': move.stock.item.drawing_revision,
                'unit': move.stock.item.unit,
                'location': move.stock.location,
                'quantity': str(-move.quantity),
                'remark': move.remark,
            }
            for move in sorted(obj.moves.all(), key=lambda move: move.pk)
        ]

    class Meta(IssueSlipSerializer.Meta):
        fields = [*IssueSlipSerializer.Meta.fields, 'lines']


class EntrySerializer(serializers.ModelSerializer):
    paid_amount = serializers.SerializerMethodField()
    balance = serializers.SerializerMethodField()
    project_name = serializers.CharField(source='project.name', read_only=True)
    purchase_code = serializers.CharField(source='purchase.code', read_only=True, default=None)
    due_date = serializers.SerializerMethodField()
    agreed_payment_date = serializers.SerializerMethodField()
    payment_schedule = serializers.SerializerMethodField()
    due_amount = serializers.SerializerMethodField()
    partner_name = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    prepaid_excess = serializers.SerializerMethodField()
    monthly_settled = serializers.BooleanField(source='purchase.monthly_settled', read_only=True, default=False)
    trigger_label = serializers.CharField(source='get_trigger_display', read_only=True)
    awaiting_trigger = serializers.BooleanField(read_only=True)

    def get_prepaid_excess(self, obj):
        value = payment_terms.prepaid_excess(obj)
        return str(rounded(value)) if value > 0 else None

    def get_partner_name(self, obj):
        if obj.purchase_id:
            return obj.purchase.supplier.name
        # 费用没有固定往来单位，应收的对方就是项目客户。
        return obj.project.customer_name if obj.kind == 'receivable' else ''

    def schedule(self, obj):
        """状态、到期日、当前到期金额和到期明细都出自同一份账期拆分，每行只算一次。"""
        if not hasattr(obj, '_payment_schedule'):
            obj._payment_schedule = payment_terms.schedule(obj)
        return obj._payment_schedule

    def get_status(self, obj):
        remaining = balance(obj)
        # 取消只冲减原金额，已收已付仍需退回：余额小于零优先显示待退款，退完才显示已取消。
        if remaining < 0:
            return 'refund'
        if obj.cancelled:
            return 'cancelled'
        if remaining == 0:
            return 'closed'
        # 与到期明细同一口径：只有已经起算的批次逾期才算逾期，未到货的采购不算。
        today = timezone.localdate()
        if any(row['due_date'] < today and not row.get('pending') for row in self.schedule(obj)):
            return 'overdue'
        # 起算事件未发生的收款节点只有预计日期，单列状态，不算逾期。
        return 'awaiting' if obj.kind == 'receivable' and obj.awaiting_trigger else 'open'

    def get_due_date(self, obj):
        if not obj.purchase_id:
            return obj.due_date
        rows = self.schedule(obj)
        return rows[0]['due_date'] if rows else None

    def get_agreed_payment_date(self, obj):
        if obj.purchase_id and obj.purchase.payment_term == 'manual':
            return obj.purchase.payment_due_date or obj.due_date
        return None

    def get_payment_schedule(self, obj):
        return [{'due_date': row['due_date'], 'amount': str(row['amount'])} for row in self.schedule(obj)]

    def get_due_amount(self, obj):
        today = timezone.localdate()
        return str(
            rounded(
                sum(
                    (
                        row['amount']
                        for row in self.schedule(obj)
                        if row['due_date'] <= today and not row.get('pending')
                    ),
                    ZERO,
                )
            )
        )

    def get_paid_amount(self, obj):
        return str(paid(obj))

    def get_balance(self, obj):
        return str(balance(obj))

    class Meta:
        model = Entry
        fields = [
            'id',
            'project',
            'project_name',
            'partner_name',
            'purchase',
            'purchase_code',
            'task',
            'kind',
            'title',
            'status',
            'amount',
            'credit_amount',
            'paid_amount',
            'payment_schedule',
            'due_amount',
            'balance',
            'prepaid_excess',
            'monthly_settled',
            'due_date',
            'agreed_payment_date',
            'trigger',
            'trigger_label',
            'trigger_days',
            'planned_date',
            'triggered_on',
            'awaiting_trigger',
            'cancelled',
            'updated_at',
        ]


class TaskSerializer(serializers.ModelSerializer):
    discipline_label = serializers.CharField(source='get_discipline_display', read_only=True)
    supervisor = serializers.SerializerMethodField()
    supervisor_name = serializers.SerializerMethodField()
    can_confirm = serializers.SerializerMethodField()
    can_record_time = serializers.SerializerMethodField()

    def get_supervisor(self, obj):
        return supervisor_id(obj)

    def get_supervisor_name(self, obj):
        if not hasattr(self.root, '_supervisor_people'):
            self.root._supervisor_people = {
                person.pk: person for person in User.objects.only('id', 'username', 'display_name', 'is_active')
            }
            self.root._supervisor_ambiguous = ambiguous_people()
        person = self.root._supervisor_people.get(supervisor_id(obj))
        name = person_name(person, self.root._supervisor_ambiguous) if person else '主管不存在'
        return name + ('（已停用，请调整）' if person and not person.is_active else '')

    def get_can_confirm(self, obj):
        allowed = {'active', 'delivering', 'warranty'} | ({'closed'} if obj.kind == 'service' else set())
        return obj.project.status in allowed and can_confirm_task(self.context['request'].user, obj)

    def get_can_record_time(self, obj):
        return self.get_can_confirm(obj) and obj.status in {'open', 'done'} and obj.milestone not in AUTOMATIC

    logged_hours = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    time_entry_count = serializers.IntegerField(read_only=True)
    elapsed_days = serializers.SerializerMethodField()
    schedule_variance_days = serializers.SerializerMethodField()

    def get_elapsed_days(self, obj):
        if obj.status == 'cancelled' or not obj.started_date:
            return None
        end = obj.completed_date if obj.status == 'done' else timezone.localdate()
        return (end - obj.started_date).days + 1 if end and end >= obj.started_date else None

    def get_schedule_variance_days(self, obj):
        if obj.status == 'cancelled' or not obj.due_date:
            return None
        if obj.status == 'done':
            return (obj.completed_date - obj.due_date).days if obj.completed_date else None
        return max(0, (timezone.localdate() - obj.due_date).days)

    milestone_label = serializers.SerializerMethodField()
    stage_label = serializers.SerializerMethodField()
    system_managed = serializers.SerializerMethodField()

    def get_milestone_label(self, obj):
        return node_label(obj)

    def get_stage_label(self, obj):
        return stage_label(obj)

    def get_system_managed(self, obj):
        return obj.milestone in AUTOMATIC

    can_manage = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    can_remove = serializers.SerializerMethodField()
    can_reopen = serializers.SerializerMethodField()
    assignee_name = serializers.SerializerMethodField()
    assignees = serializers.SerializerMethodField()
    project_name = serializers.CharField(source='project.name', read_only=True)

    def get_assignees(self, obj):
        return [person.pk for person in obj.assigned_people()]

    def get_assignee_name(self, obj):
        if not hasattr(self.root, '_ambiguous_people'):
            self.root._ambiguous_people = ambiguous_people()
        return '；'.join(person_name(person, self.root._ambiguous_people) for person in obj.assigned_people())

    def get_can_manage(self, obj):
        allowed = {'active', 'delivering', 'warranty'} | ({'closed'} if obj.kind == 'service' else set())
        return obj.project.status in allowed and can_manage_task(self.context['request'].user, obj)

    def can_change_service(self, obj):
        return (
            obj.kind != 'service'
            or not getattr(obj, 'entry', None)
            or project_allowed(self.context['request'].user, obj.project, MANAGERS)
        )

    def shipped(self, obj):
        # 列表由 with_task_flags 注解好；单个实例（如动作返回值）没有注解时再退回查询。
        if hasattr(obj, 'project_first_shipped_at'):
            return obj.project_first_shipped_at is not None
        return obj.project.deliveries.exists()

    def get_can_cancel(self, obj):
        return (
            self.get_can_manage(obj)
            and obj.status in {'open', 'done'}
            and obj.kind not in {'install', 'acceptance'}
            and self.can_change_service(obj)
            and not (obj.milestone in AUTOMATIC and obj.status == 'done')
            and (obj.kind not in PRE_SHIPMENT or obj.milestone in AUTOMATIC or self.can_cancel_stage(obj))
        )

    def can_cancel_stage(self, obj):
        # 已发货后只有首批发货后新建、未开工的阶段任务可取消，且由项目经理确认（与 change_task 一致）。
        if not self.shipped(obj):
            return True
        return stage_cancel_block(obj) is None and project_allowed(self.context['request'].user, obj.project, MANAGERS)

    def delivery_count(self, obj):
        if hasattr(obj, 'project_delivery_count'):
            return obj.project_delivery_count
        return obj.project.deliveries.count()

    def get_can_remove(self, obj):
        from .services.deletions import task_owner

        return obj.status == 'cancelled' and task_owner(self.context['request'].user, obj)

    def get_can_reopen(self, obj):
        if not (self.get_can_manage(obj) and obj.status in {'done', 'cancelled'} and self.can_change_service(obj)):
            return False
        if obj.kind == 'acceptance' or (obj.kind == 'install' and obj.delivery.accepted_date):
            return False
        if obj.milestone in AUTOMATIC:
            return obj.status == 'cancelled'
        if obj.kind not in PRE_SHIPMENT:
            return True
        if not self.shipped(obj):
            return True
        return obj.batch_no is not None and obj.batch_no > self.delivery_count(obj)

    class Meta:
        model = Task
        fields = [
            'can_manage',
            'can_cancel',
            'can_remove',
            'can_reopen',
            'id',
            'project',
            'project_name',
            'delivery',
            'kind',
            'batch_no',
            'milestone',
            'milestone_label',
            'stage_label',
            'discipline',
            'discipline_label',
            'supervisor',
            'supervisor_name',
            'can_confirm',
            'can_record_time',
            'system_managed',
            'title',
            'description',
            'assignee',
            'assignees',
            'assignee_name',
            'status',
            'due_date',
            'completed_date',
            'completed_at',
            'started_date',
            'started_at',
            'elapsed_days',
            'schedule_variance_days',
            'logged_hours',
            'time_entry_count',
            'service_date',
            'created_at',
            'updated_at',
        ]


class DeliverySerializer(serializers.ModelSerializer):
    """批次进度由本批的安装、验收任务推导：待安装 → 待验收 → 已验收（含质保状态）。"""

    can_accept = serializers.SerializerMethodField()
    can_edit_metadata = serializers.SerializerMethodField()
    can_correct_ship_date = serializers.SerializerMethodField()
    stage = serializers.SerializerMethodField()
    installer_name = serializers.SerializerMethodField()
    acceptor_name = serializers.SerializerMethodField()
    is_trade = serializers.BooleanField(source='project.is_trade', read_only=True)
    open_punch = serializers.SerializerMethodField()
    punch_count = serializers.SerializerMethodField()

    def get_can_accept(self, obj):
        return project_read_allowed(self.context['request'], obj.project_id, MANAGERS)

    def get_can_edit_metadata(self, obj):
        return obj.project.status != 'cancelled' and project_read_allowed(
            self.context['request'], obj.project_id, PRODUCTION_MANAGERS
        )

    def get_can_correct_ship_date(self, obj):
        return obj.project.status in {'delivering', 'warranty'} and self.get_can_accept(obj)

    def get_open_punch(self, obj):
        if hasattr(obj, 'open_punch_count'):
            return obj.open_punch_count
        return obj.punch_items.filter(status='open').count()

    def get_punch_count(self, obj):
        if hasattr(obj, 'total_punch_count'):
            return obj.total_punch_count
        return obj.punch_items.count()

    def batch_tasks(self, obj, kind):
        return [task for task in obj.tasks.all() if task.kind == kind and task.status != 'cancelled']

    def people(self, obj, kind):
        if not hasattr(self.root, '_ambiguous_people'):
            self.root._ambiguous_people = ambiguous_people()
        names = []
        for task in self.batch_tasks(obj, kind):
            names += [person_name(person, self.root._ambiguous_people) for person in task.assigned_people()]
        return '；'.join(dict.fromkeys(names))

    def get_stage(self, obj):
        if obj.accepted_date:
            return 'accepted'
        if obj.project.is_trade:
            return 'awaiting_acceptance'
        installs = self.batch_tasks(obj, 'install')
        return 'awaiting_acceptance' if installs and all(task.status == 'done' for task in installs) else 'installing'

    def get_installer_name(self, obj):
        return self.people(obj, 'install')

    def get_acceptor_name(self, obj):
        return self.people(obj, 'acceptance')

    class Meta:
        model = Delivery
        fields = [
            'can_accept',
            'can_edit_metadata',
            'can_correct_ship_date',
            'id',
            'code',
            'project',
            'quantity',
            'shipped_date',
            'stage',
            'installer_name',
            'acceptor_name',
            'material_requirements',
            'accepted_date',
            'warranty_until',
            'historical_reference',
            'serial_numbers',
            'logistics_info',
            'open_punch',
            'punch_count',
            'direct',
            'signed_by',
            'sign_document',
            'is_trade',
            'note',
            'updated_at',
        ]


class TimeSerializer(MoneyFilter, serializers.ModelSerializer):
    archived = serializers.BooleanField(read_only=True, default=False)
    can_amend = serializers.SerializerMethodField()
    reversed_by = serializers.IntegerField(source='reversal.pk', read_only=True, default=None)
    sensitive_fields = ('hourly_cost', 'cost')
    user_name = PersonNameField(source='user')
    project = serializers.IntegerField(source='task.project_id', read_only=True)
    project_name = serializers.CharField(source='task.project.name', read_only=True)
    task_title = serializers.CharField(source='task.title', read_only=True)

    def get_can_amend(self, obj):
        user = self.context['request'].user
        allowed = {'active', 'delivering', 'warranty'} | ({'closed'} if obj.task.kind == 'service' else set())
        return (
            obj.task.project.status in allowed
            and can_confirm_task(user, obj.task)
            and obj.hours > 0
            and not obj.reversal_of_id
            and not getattr(obj, 'reversal', None)
        )

    class Meta:
        model = TimeEntry
        fields = [
            'can_amend',
            'id',
            'task',
            'task_title',
            'project',
            'project_name',
            'user',
            'user_name',
            'date',
            'hours',
            'hourly_cost',
            'cost',
            'reason',
            'reversal_of',
            'correction_of',
            'reversed_by',
            'created_at',
            'archived',
        ]


class PaymentSerializer(serializers.ModelSerializer):
    evidence = serializers.SerializerMethodField()
    bank_matched = serializers.BooleanField(read_only=True, default=False)
    bill_matched = serializers.BooleanField(read_only=True, default=False)
    cash_amount = serializers.SerializerMethodField()

    def get_cash_amount(self, obj):
        return str(obj.amount if obj.entry.kind == 'receivable' else -obj.amount)

    def get_evidence(self, obj):
        records = (
            [{'document': obj.document_id, 'name': obj.document.original_name, 'reason': '登记时关联'}]
            if obj.document_id
            else []
        )
        records.extend(
            {
                'document': row.document_id,
                'name': row.document.original_name,
                'reason': row.reason,
                'date': row.created_at,
                'actor': person_name(row.created_by, ()),
            }
            for row in obj.evidence.all()
        )
        return records

    reversed_by = serializers.IntegerField(source='reversal.pk', read_only=True, default=None)
    entry_title = serializers.CharField(source='entry.title', read_only=True)
    project = serializers.IntegerField(source='entry.project_id', read_only=True)
    # 流水列表看得出是哪个项目、哪家往来单位、收还是付，对账单显示编号而不是内部 ID。
    project_code = serializers.CharField(source='entry.project.code', read_only=True)
    project_name = serializers.CharField(source='entry.project.name', read_only=True)
    kind = serializers.CharField(source='entry.kind', read_only=True)
    purchase = serializers.IntegerField(source='entry.purchase_id', read_only=True, default=None)
    partner_name = serializers.SerializerMethodField()
    reconciliation_code = serializers.CharField(source='reconciliation.code', read_only=True, default='')

    def get_partner_name(self, obj):
        if obj.entry.purchase_id:
            return obj.entry.purchase.supplier.name
        return obj.entry.project.customer_name if obj.entry.kind == 'receivable' else ''

    class Meta:
        model = Payment
        fields = [
            'id',
            'entry',
            'entry_title',
            'kind',
            'project_code',
            'project_name',
            'partner_name',
            'purchase',
            'reconciliation_code',
            'evidence',
            'method',
            'account',
            'reference',
            'reconciliation',
            'bank_matched',
            'bill_matched',
            'cash_amount',
            'document',
            'project',
            'amount',
            'date',
            'reason',
            'reversal_of',
            'created_at',
            'created_by',
            'reversed_by',
        ]
