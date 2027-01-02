import hashlib

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apps.core import ai
from apps.core.actions import perform
from apps.core.models import AuditLog
from apps.core.permissions import (
    ENGINEERS,
    MANAGERS,
    MONEY_READERS,
    PURCHASE_APPROVERS,
    PURCHASE_MONEY_READERS,
    PURCHASE_READERS,
    PURCHASE_ROLES,
    PURCHASERS,
    WAREHOUSE,
    project_read_allowed,
    require_project,
    require_role,
)
from apps.core.views import company_header

from ..models import (
    PurchaseLine,
    PurchaseOrder,
)
from ..serializers import (
    PurchaseDetailSerializer,
    PurchaseSerializer,
    ambiguous_people,
    person_name,
)
from ..services import (
    budgets,
    document_reversal,
    paper_reading,
    purchase_amend,
    purchase_changes,
    purchase_reversals,
    supplier_reply,
    supply,
    unapprove,
)
from ..services.common import identity, live_receipts, price_text, rounded
from .common import ImportableMixin, ImportThrottle, ReadView, key


class PurchaseView(ImportableMixin, ReadView):
    read_roles = PURCHASE_READERS
    write_roles = PURCHASE_READERS
    queryset = PurchaseOrder.objects.select_related(
        'supplier', 'project', 'created_by', 'first_approved_by'
    ).prefetch_related('lines__item', 'lines__bom_line', 'lines__revision__old_item', 'project__members')
    serializer_class = PurchaseSerializer
    filterset_fields = ['project', 'supplier', 'status', 'kind']
    # 也可按物料名称、编码、图号或规格找单：仓库凭送货单上的零件查是哪张采购单。
    search_fields = [
        'code',
        'source_po',
        'supplier__name',
        'project__name',
        'project__code',
        'lines__item__name',
        'lines__item__code',
        'lines__item__drawing_number',
        'lines__item__specification',
        'note',
        'lines__remark',
    ]
    sortable = {
        'code': 'code',
        'supplier_name': 'supplier__name',
        'project_name': 'project__name',
        'status': 'status',
        'payment_due_date': 'payment_due_date',
        'order_date': 'order_date',
        'created_at': 'created_at',
    }

    def get_permissions(self):
        if self.action == 'drawing_bundle':
            self.read_roles = PURCHASERS | ENGINEERS | MANAGERS
        elif self.action == 'consolidated_demand':
            self.read_roles = PURCHASERS | PURCHASE_MONEY_READERS
        elif self.action == 'reconciliation_info':
            self.read_roles = PURCHASE_ROLES
        elif self.action in {'batch_create', 'expedite_note'}:
            self.write_roles = PURCHASERS
        elif self.action == 'receive_multi':
            self.write_roles = WAREHOUSE
        return super().get_permissions()

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {'list', 'export'} and self.request.query_params.get('pending_reversal') == 'true':
            queryset = purchase_reversals.pending_orders(queryset)
        if self.action in {'retrieve', 'receipt_print'}:
            # 详情及采购入库单打印逐行列出合格入库批次（入库日期、数量、库位），一次预取，不按行查询。
            receipts = live_receipts().select_related('stock', 'created_by')
            queryset = queryset.prefetch_related(Prefetch('lines__stockmove_set', receipts, to_attr='receipt_moves'))
        return queryset

    def get_serializer_class(self):
        return PurchaseDetailSerializer if self.action == 'retrieve' else PurchaseSerializer

    @action(detail=False, methods=['get', 'post'], url_path='original-po')
    def original_po(self, request):
        if request.method == 'POST':
            return Response(supply.link_po(request.user, key(request), request.data))
        return Response({'rows': supply.po_candidates(request.user)})

    @action(detail=True, methods=['get', 'post'], url_path='trace-links')
    def trace_links(self, request, pk=None):
        purchase = self.get_object()
        if request.method == 'GET':
            return Response(supply.trace_choices(request.user, purchase))
        return Response(supply.link_trace(request.user, key(request), purchase.pk, request.data))

    def export_size(self, queryset):
        # 导出按明细展开：每行明细一行，没有明细的采购单占一行。
        empty = queryset.exclude(Exists(PurchaseLine.objects.filter(purchase=OuterRef('pk'))))
        return PurchaseLine.objects.filter(purchase__in=queryset).count() + empty.count()

    @action(
        detail=False,
        methods=['get', 'post'],
        url_path='read-delivery',
        parser_classes=[MultiPartParser],
        throttle_classes=[ImportThrottle],
    )
    def read_delivery(self, request):
        """识别送货单，返回对应的采购单和建议数量；不写入，仍由仓库在收货表单里确认。"""
        require_role(request.user, WAREHOUSE)
        if request.method == 'GET':
            return Response({**ai.status(), 'tables': True})
        return Response(paper_reading.read_delivery(request.user, request.FILES.get('file')))

    @action(detail=False, methods=['get', 'post'], url_path='read-reply', throttle_classes=[ImportThrottle])
    def read_reply(self, request):
        """识别粘贴的供应商回复，返回对应明细和建议交期；不写入，仍由采购在跟进表单里保存。"""
        if request.method == 'GET':
            return Response(ai.status())
        return Response(supplier_reply.read_reply(request.user, request.data))

    @action(detail=True, methods=['get', 'post'])
    def warranty(self, request, pk=None):
        from ..services import purchase_warranty

        purchase = self.get_object()
        if request.method == 'POST':
            return Response(purchase_warranty.record(request.user, key(request), purchase.pk, request.data))
        return Response(purchase_warranty.listing(purchase))

    @action(detail=True, methods=['get'], url_path='contract-preview')
    def contract_preview(self, request, pk=None):
        from ..services.purchase_contract import contact_default, contract_changes, fingerprint, preview

        purchase = self.get_object()
        current = preview(request.user, purchase)
        versions = purchase.contract_versions.order_by('-version')
        selected = request.query_params.get('version')
        if selected and selected != 'current':
            from django.shortcuts import get_object_or_404
            from rest_framework.exceptions import ValidationError

            if not selected.isdecimal() or len(selected) > 9 or int(selected) < 1:
                raise ValidationError({'version': '请选择有效的合同版本。'})
            saved = get_object_or_404(versions, version=selected)
        else:
            saved = versions.first() if selected != 'current' else None
        return Response(
            {
                **(saved.snapshot if saved else current),
                'snapshot_hash': fingerprint(current),
                'archived_version': saved.version if saved else None,
                'signed_document': saved.document_id if saved else None,
                'versions': list(versions.values('version', 'created_at', 'document_id', 'reason')),
                # 最近一次归档之后合同实质内容的变化（如换版改单、改价、取消余量），提醒与供应商确认后归档新版本。
                'latest_archived_version': versions[0].version if versions else None,
                'changes_since_archive': contract_changes(versions[0].snapshot, current) if versions else [],
                'contact_default': contact_default(request.user),
            }
        )

    @action(detail=True, methods=['post'], url_path='contract-info')
    def contract_info(self, request, pk=None):
        from ..services.purchase_contract import update_info

        return Response(update_info(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='archive-contract')
    def archive_contract(self, request, pk=None):
        from ..services.purchase_contract import archive

        return Response(archive(request.user, key(request), self.get_object().pk, request.data), status=201)

    def create(self, request):
        return Response(supply.create_purchase(request.user, key(request), request.data), status=201)

    @action(detail=False, methods=['post'])
    def replenish(self, request):
        """标准件安全库存补货采购（自动归属公司公共安全库存备库，不占用客户项目预算）。"""
        data = {**(request.data if isinstance(request.data, dict) else {}), 'is_stock_replenishment': True}
        return Response(supply.create_purchase(request.user, key(request), data), status=201)

    @action(detail=False, methods=['get'])
    def expedite(self, request):
        """按供应商聚合未到齐采购明细的催货看板（只读，不含单价与金额）。"""
        from ..services import purchase_expedite

        return Response(purchase_expedite.expedite_board(request.user, request.query_params))

    @action(detail=True, methods=['post'], url_path='expedite')
    def expedite_note(self, request, pk=None):
        """登记供应商催货跟进记录（可选同步更新未到齐明细承诺交期）。"""
        from ..services import purchase_expedite

        result = purchase_expedite.record_expedite(request.user, key(request), self.get_object().pk, request.data)
        return Response(result)

    @action(detail=False, methods=['get'], url_path='consolidated-demand')
    def consolidated_demand(self, request):
        """跨项目 BOM 缺料汇总，供集中谈价与按项目批量生成采购单。"""
        from ..services import purchase_expedite

        return Response(purchase_expedite.consolidated_demand(request.user, request.query_params))

    @action(detail=False, methods=['post'], url_path='batch-create')
    def batch_create(self, request):
        """跨项目合单采购：同事务按项目原子生成采购草稿并输出合并发单清单。"""
        from ..services import purchase_expedite

        return Response(purchase_expedite.batch_create(request.user, key(request), request.data), status=201)

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        return Response(supply.submit(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        return Response(supply.reject(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='request-change')
    def request_change(self, request, pk=None):
        return Response(purchase_changes.request_change(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='review-change')
    def review_change(self, request, pk=None):
        return Response(purchase_changes.review_change(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def edit(self, request, pk=None):
        return Response(supply.edit(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='delivery-plan')
    def delivery_plan(self, request, pk=None):
        return Response(supply.delivery_plan(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'], url_path='quality-accept')
    def quality_accept(self, request, pk=None):
        return Response(
            supply.receive(request.user, key(request), self.get_object().pk, request.data, from_quarantine=True)
        )

    @action(detail=True, methods=['post'], url_path='quality-return')
    def quality_return(self, request, pk=None):
        return Response(supply.quality_return(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'], url_path='handling-history')
    def handling_history(self, request, pk=None):
        purchase = self.get_object()
        money_visible = project_read_allowed(request, purchase.project_id, PURCHASE_MONEY_READERS)
        money_keys = {'before_price', 'after_price'}
        logs = AuditLog.objects.filter(
            resource=f'purchaseorder:{purchase.pk}',
            operation__in=[
                'purchase.reject',
                'purchase.edit',
                'purchase.receive',
                'purchase.quality_accept',
                'purchase.quality_return',
                'purchase.delivery_plan',
                'purchase.request_change',
                'purchase.review_change',
                purchase_reversals.REQUEST,
                purchase_reversals.REJECT,
                'purchase.unapprove',
                'purchase.reverse_receipts',
                'purchase.cancel_remainder',
                'purchase.revision_convert',
                'purchase.revision_confirm',
                'purchase.revision_cancel',
                'purchase.amend',
                'purchase.note',
                'purchase.cost_reason',
                'purchase.expedite',
            ],
        ).select_related('actor')
        page = self.paginate_queryset(logs)
        ambiguous = ambiguous_people()
        return self.get_paginated_response(
            [
                {
                    'id': log.pk,
                    'date': log.created_at,
                    'actor': person_name(log.actor, ambiguous),
                    'operation': log.operation,
                    'reason': log.detail.get('reason', ''),
                    'decision': log.detail.get('decision', ''),
                    'supplier_change': log.detail.get('supplier_change'),
                    'request_id': log.detail.get('request_id'),
                    'item': log.detail.get('item', ''),
                    'old_item': log.detail.get('old_item', ''),
                    'new_item': log.detail.get('new_item', ''),
                    'quantity': log.detail.get('quantity', ''),
                    'before_price': log.detail.get('before_price', ''),
                    'after_price': log.detail.get('after_price', ''),
                    'credit': log.detail.get('credit', ''),
                    'concessions': log.detail.get('concessions', []),
                    'before_note': log.detail.get('before', '') if log.operation == 'purchase.note' else '',
                    'after_note': log.detail.get('after', '') if log.operation == 'purchase.note' else '',
                    'before_payable': log.detail.get('before_payable') if money_visible else None,
                    'after_payable': log.detail.get('after_payable') if money_visible else None,
                    'lines': [
                        {
                            key: value
                            for key, value in row.items()
                            if key
                            in {
                                'line',
                                'id',
                                'item',
                                'quantity',
                                'pending_quantity',
                                'due_date',
                                'remark',
                                'before_price',
                                'after_price',
                                'before_reason',
                                'after_reason',
                            }
                            and (money_visible or key not in money_keys)
                        }
                        for row in log.detail.get('lines', [])
                    ],
                    'next_step': '等待供应商补货；不再补货时由采购取消未收余量'
                    if log.operation == 'purchase.quality_return'
                    else '采购修改后重新提交审批；批准后仓库重新收货'
                    if log.operation == 'purchase.unapprove'
                    else '仓库核对后按实际数量重新收货'
                    if log.operation == 'purchase.reverse_receipts'
                    else '',
                }
                for log in page
            ]
        )

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        return Response(supply.approve(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'], url_path='budget-check')
    def budget_check(self, request, pk=None):
        purchase = self.get_object()
        require_project(request.user, purchase.project, MONEY_READERS | PURCHASE_APPROVERS)
        report = budgets.purchase_visibility(request.user, budgets.purchase_check(purchase), purchase.project)
        # BOM 复核与预算快照分开返回：不进入 snapshot，超 BOM 只提示审批人，不改变预算拦截口径。
        from ..services.boss_approval import is_boss, purchase_line, purchase_reason
        from ..services.procurement_rules import agreement_overruns, rules

        amount = supply.total(purchase)
        boss_line = purchase_line(purchase, amount)

        # 二级审批金额线与协议价超出明细一并返回，审批对话框只读这一个接口。
        return Response(
            {
                **report,
                **supply.bom_review(purchase),
                'second_approval_amount': rules()['second_approval_amount'],
                # 还要总经理批时的金额线；当前用户就是总经理时，批准即生效。
                'boss_line': None if boss_line is None else str(boss_line),
                'boss_reason': '' if boss_line is None else purchase_reason(purchase, amount, boss_line),
                'is_boss': is_boss(request.user),
                'agreement_overruns': agreement_overruns(purchase),
            }
        )

    @action(detail=True, methods=['post'], url_path='approve-over-budget')
    def approve_over_budget(self, request, pk=None):
        return Response(supply.approve(request.user, key(request), self.get_object().pk, request.data, override=True))

    @action(detail=True, methods=['post'])
    def receive(self, request, pk=None):
        return Response(supply.receive(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=False, methods=['post'], url_path='receive-multi')
    def receive_multi(self, request):
        """跨单送货单 FIFO 一次合并收货（同事务原子写入多张采购单收货）。"""
        data = request.data if isinstance(request.data, dict) else {}
        orders = data.get('orders')
        if not isinstance(orders, list) or not 1 <= len(orders) <= 20:
            raise ValidationError({'orders': '请提交 1 至 20 张待收货采购单明细。'})
        loc = str(data.get('location') or '').strip()
        if not loc:
            raise ValidationError({'location': '请填写收货库位。'})
        reason = str(data.get('reason') or '').strip()[:200] or '送货单跨单合并收货'
        received_date = data.get('received_date')
        act_key = key(request)

        def execute(user):
            results, seen = [], set()
            with transaction.atomic():
                for idx, item in enumerate(orders):
                    valid_row = (
                        isinstance(item, dict) and bool(item.get('purchase')) and isinstance(item.get('lines'), list)
                    )
                    if not valid_row:
                        raise ValidationError({'orders': {idx: '采购单收货项格式错误。'}})
                    po_id = identity(item['purchase'], 'purchase')
                    if po_id in seen or not item['lines'] or not all(isinstance(line, dict) for line in item['lines']):
                        raise ValidationError({'orders': {idx: '采购单重复或明细不完整，请重新核对。'}})
                    seen.add(po_id)
                    sub = hashlib.sha256(f'{act_key}:mrecv:{idx}:{po_id}'.encode()).hexdigest()
                    clean_lines = [
                        {
                            'line': ln.get('line'),
                            'quantity': ln.get('quantity'),
                            **({'remark': ln['remark']} if ln.get('remark') else {}),
                        }
                        for ln in item['lines']
                    ]
                    payload = {'location': loc, 'lines': clean_lines, 'reason': reason}
                    if received_date:
                        payload['received_date'] = received_date
                    res = supply.receive(user, f'multi-recv:{sub}', po_id, payload)
                    results.append({'purchase': po_id, **res})
            return {'count': len(results), 'results': results}

        return Response(
            perform(
                actor=request.user,
                key=act_key,
                operation='purchase.receive_multi',
                payload=data,
                authorize=lambda u: require_role(u, WAREHOUSE),
                execute=execute,
            )
        )

    @action(detail=True, methods=['post'], url_path='revision-review')
    def revision_review(self, request, pk=None):
        from ..services import revisions

        return Response(revisions.review(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get', 'post'])
    def amend(self, request, pk=None):
        if request.method == 'GET':
            return Response(purchase_amend.form(request.user, self.get_object().pk))
        return Response(purchase_amend.amend(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['post'])
    def note(self, request, pk=None):
        return Response(purchase_amend.note(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'])
    def flow(self, request, pk=None):
        from ..services import doc_flow

        return Response(doc_flow.purchase_flow(request.user, self.get_object()))

    @action(detail=True, methods=['post'], url_path='request-reversal')
    def request_reversal(self, request, pk=None):
        return Response(
            purchase_reversals.request_reversal(request.user, key(request), self.get_object().pk, request.data)
        )

    @action(detail=True, methods=['post'], url_path='reject-reversal')
    def reject_reversal(self, request, pk=None):
        return Response(
            purchase_reversals.reject_reversal(request.user, key(request), self.get_object().pk, request.data)
        )

    @action(detail=True, methods=['get'], url_path='unapprove-check')
    def unapprove_check(self, request, pk=None):
        return Response(unapprove.check(request.user, self.get_object()))

    @action(detail=True, methods=['post'])
    def unapprove(self, request, pk=None):
        return Response(unapprove.unapprove(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get', 'post'], url_path='reverse-receipts')
    def reverse_receipts(self, request, pk=None):
        """GET 列出可冲回的收货；POST 按次冲回，采购单保持已批准，可重新收货。"""
        purchase = self.get_object()
        if request.method == 'GET':
            return Response(document_reversal.check_receipts(request.user, purchase))
        return Response(document_reversal.reverse_receipts(request.user, key(request), purchase.pk, request.data))

    @action(detail=True, methods=['post'], url_path='cancel-remainder')
    def cancel_remainder(self, request, pk=None):
        return Response(supply.cancel_remainder(request.user, key(request), self.get_object().pk, request.data))

    @action(detail=True, methods=['get'], url_path='reconciliation-info')
    def reconciliation_info(self, request, pk=None):
        """采购发起单笔供应商对账/预付款核准前读取本单应付余额与可用合同附件（不暴露项目其他款项）。"""
        from django.db.models import Sum

        from ..models import Document
        from ..services import buy_kinds
        from ..services.common import ZERO

        require_role(request.user, PURCHASE_ROLES)
        purchase = self.get_object()
        buy_kinds.require_purchase(request.user, purchase)
        entry = getattr(purchase, 'entry', None)
        if entry is None or entry.is_deleted or entry.cancelled:
            raise ValidationError('该采购单尚未生成有效应付或已取消，不能发起对账。')
        paid = entry.payments.aggregate(total=Sum('amount'))['total'] or ZERO
        balance = entry.amount - entry.credit_amount - paid
        docs = list(Document.objects.filter(purchase=purchase).order_by('-id').values('id', 'original_name')[:50])
        return Response(
            {
                'id': entry.pk,
                'title': entry.title,
                'project': entry.project_id,
                'purchase': purchase.pk,
                'monthly_settled': purchase.monthly_settled,
                'balance': f'{balance:.2f}',
                'documents': docs,
            }
        )

    @action(detail=True, methods=['get'], url_path='drawing-bundle')
    def drawing_bundle(self, request, pk=None):
        from ..services import engineering

        return engineering.drawing_bundle(request.user, self.get_object())

    @action(detail=True, methods=['get'], url_path='receipt-print')
    def receipt_print(self, request, pk=None):
        """A4 采购入库单打印数据：仓管打印仅展示数量/库位/批号，按项目采购金额权限决定是否显示单价与金额。"""
        purchase = self.get_object()
        money_visible = project_read_allowed(request, purchase.project_id, PURCHASE_MONEY_READERS)
        ambiguous = ambiguous_people()
        receipts = []
        lines_out = []
        for line in purchase.lines.all():
            row = {
                'id': line.pk,
                'item_code': line.item.code,
                'item_name': line.item.name,
                'specification': line.item.specification,
                'brand': line.item.brand,
                'drawing_number': line.item.drawing_number,
                'drawing_revision': line.item.drawing_revision,
                'unit': line.item.unit,
                'quantity': str(line.quantity),
                'received_quantity': str(line.received_quantity),
                'returned_quantity': str(line.returned_quantity),
                'pending_quantity': str(line.pending_quantity),
            }
            if money_visible:
                row['unit_price'] = price_text(line.unit_price)
                row['amount'] = str(rounded(line.quantity * line.unit_price))
            lines_out.append(row)
            for move in getattr(line, 'receipt_moves', ()):
                r_row = {
                    'id': move.pk,
                    'item_code': line.item.code,
                    'item_name': line.item.name,
                    'specification': line.item.specification,
                    'brand': line.item.brand,
                    'drawing_number': line.item.drawing_number,
                    'drawing_revision': line.item.drawing_revision,
                    'unit': line.item.unit,
                    'location': move.stock.location,
                    'quantity': str(move.quantity),
                    'received_date': (move.received_date or timezone.localdate(move.created_at)).isoformat(),
                    'remark': move.remark or move.reason or '',
                    'receiver': person_name(move.created_by, ambiguous) if move.created_by else '',
                }
                if money_visible:
                    r_row['value'] = str(move.value)
                receipts.append(r_row)
        receipts.sort(key=lambda r: (r['received_date'], r['id']))
        return Response(
            {
                'company': company_header(),
                'money_visible': money_visible,
                'purchase': {
                    'id': purchase.pk,
                    'code': purchase.code,
                    'status': purchase.status,
                    'status_label': purchase.get_status_display(),
                    'due_date': purchase.due_date.isoformat() if purchase.due_date else '',
                    'created_by_name': person_name(purchase.created_by, ambiguous) if purchase.created_by else '',
                },
                'supplier': {
                    'id': purchase.supplier_id,
                    'code': purchase.supplier.code,
                    'name': purchase.supplier.name,
                    'contact': purchase.supplier.contact,
                    'phone': purchase.supplier.phone,
                },
                'project': {
                    'id': purchase.project_id,
                    'code': purchase.project.code,
                    'name': purchase.project.name,
                },
                'lines': lines_out,
                'receipts': receipts,
            }
        )
