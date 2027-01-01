"""补齐企业微信审批与核对卡片：采购修改申请、反审申请、BOM 换版确认、供应商月度对账、账号核实、隔离品判定。

全部直接调用现有业务服务，以点击人本人账号与权限执行；纯系统管理员不接收也不办理任何业务审批。
"""

from decimal import Decimal

from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_PURCHASE_APPROVERS,
    BUSINESS_PURCHASE_MANAGER,
    PURCHASERS,
    WAREHOUSE,
    has_role,
    project_allowed,
    projects_for,
)

from ...models import (
    LogisticsExpense,
    PartnerBankChange,
    Project,
    PurchaseLine,
    PurchaseOrder,
    Reconciliation,
    SupplierStatement,
)
from .. import (
    approval_flows,
    buy_kinds,
    document_reversal,
    logistics,
    monthly,
    partner_bank_changes,
    purchase_changes,
    purchase_reversals,
    reconciliation,
    revisions,
    supply,
    unapprove,
)
from ..common import ZERO
from .items import offer, register

WHY = '请回复原因。'
KINDS = (
    'pochange',
    'poreversal',
    'bomrev',
    'pm_monthly',
    'pm_reconcile',
    'pm_logistics',
    'monthly',
    'bankverify',
    'quarantine',
)


def _default_location(order):
    """隔离品合格入库默认沿用该物料最近一次入库库位，没有则取主仓。"""
    from ...models import Stock

    item_ids = list(order.lines.values_list('item_id', flat=True))
    existing = Stock.objects.filter(item_id__in=item_ids).order_by('-quantity', 'pk').first()
    if existing:
        return existing.location
    any_stock = Stock.objects.order_by('-quantity', 'pk').first()
    return any_stock.location if any_stock else '主仓'


# ---- 1. 采购修改申请审批 ----


def _pending_pochange(user, item):
    if not has_role(user, BUSINESS_PURCHASE_APPROVERS):
        return False
    order = (
        buy_kinds.scope(user, PurchaseOrder.objects.select_related('project'))
        .filter(pk=item.payload['id'], status='submitted')
        .first()
    )
    if not order or not project_allowed(user, order.project, BUSINESS_PURCHASE_APPROVERS):
        return False
    if user.pk in supply.purchase_applicants(order):
        return False
    req = purchase_changes.pending_requests([order]).get(order.pk)
    return bool(req and req['id'] == item.payload['request_id'])


@register('pochange', waiting=_pending_pochange, asks={'no': WHY})
def _pochange(user, item, button, words, key):
    decision = 'approve' if button == 'ok' else 'reject'
    reason = words[:300] if words else '企业微信同意退回修改'
    purchase_changes.review_change(
        user,
        key,
        item.payload['id'],
        {'request_id': item.payload['request_id'], 'decision': decision, 'reason': reason},
    )
    order = PurchaseOrder.objects.filter(pk=item.payload['id']).first()
    code = (order.original_po or order.code) if order else str(item.payload['id'])
    return f'已{"同意退回修改" if decision == "approve" else "驳回修改申请"}：{code}。'


def _offer_pochange(user):
    if not has_role(user, BUSINESS_PURCHASE_APPROVERS):
        return
    visible = projects_for(
        user, Project.objects.filter(status__in=['active', 'delivering', 'warranty']), BUSINESS_PURCHASE_APPROVERS
    )
    orders = list(
        buy_kinds.scope(user, PurchaseOrder.objects.filter(status='submitted', project__in=visible))
        .select_related('project', 'supplier', 'created_by')
        .order_by('-updated_at')[:30]
    )
    reqs = purchase_changes.pending_requests(orders)
    if not reqs:
        return
    applicants = supply.applicants_by_purchase([o for o in orders if o.pk in reqs])
    for order in orders:
        req = reqs.get(order.pk)
        if not req or user.pk in applicants.get(order.pk, set()):
            continue
        code = order.original_po or order.code
        facts = [
            f'项目：{order.project.code} {order.project.name}',
            f'供应商：{order.supplier.name}',
            f'申请人：{req["requested_by"]}',
            f'申请原因：{req["reason"][:200]}',
        ]
        offer(
            user,
            'pochange',
            f'pochange:{order.pk}:{req["id"]}',
            f'采购修改申请：{code}',
            '\n'.join(facts),
            buttons=[['ok', '同意退回修改', 1], ['no', '驳回申请', 2]],
            payload={'id': order.pk, 'request_id': req['id']},
            link=f'/purchases/{order.pk}',
        )


# ---- 2. 仓库收货 / 采购反审申请审批 ----


def _pending_poreversal(user, item):
    if not has_role(user, BUSINESS_PURCHASE_APPROVERS):
        return False
    order = (
        buy_kinds.scope(user, PurchaseOrder.objects.select_related('project'))
        .filter(pk=item.payload['id'], status__in=unapprove.STATUSES)
        .first()
    )
    if not order:
        return False
    req = purchase_reversals.pending_by_order([order], user).get(order.pk)
    return bool(req and req['id'] == item.payload['request_id'] and req['can_review'])


@register('poreversal', waiting=_pending_poreversal, asks={'no': WHY})
def _poreversal(user, item, button, words, key):
    po_id = item.payload['id']
    req_id = item.payload['request_id']
    if button == 'no':
        purchase_reversals.reject_reversal(user, key, po_id, {'request_id': req_id, 'reason': words[:300]})
        return f'已驳回采购单 {item.payload["code"]} 的反审申请。'
    if item.payload['kind'] == 'receipt':
        order = get_object_or_404(PurchaseOrder.objects.select_related('project'), pk=po_id)
        moves = [m for m in unapprove.receipts(order) if m.pk in set(item.payload['receipts'])]
        modes, _ = document_reversal.receipt_review(user, order, moves)
        receipts_payload = [{'id': m.pk, 'mode': modes[m.pk][0]} for m in moves]
        document_reversal.reverse_receipts(
            user,
            key,
            po_id,
            {'request_id': req_id, 'receipts': receipts_payload, 'reason': '企业微信同意冲回入库'},
        )
        return f'已同意冲回采购单 {item.payload["code"]} 的指定入库记录。'
    unapprove.unapprove(user, key, po_id, {'request_id': req_id, 'reason': '企业微信同意整单反审'})
    return f'已同意整单反审采购单 {item.payload["code"]}，单据已退回草稿。'


def _offer_poreversal(user):
    if not has_role(user, BUSINESS_PURCHASE_APPROVERS):
        return
    visible = projects_for(
        user, Project.objects.filter(status__in=unapprove.PROJECT_STATES), BUSINESS_PURCHASE_APPROVERS
    )
    orders = list(
        purchase_reversals.pending_orders(buy_kinds.scope(user, PurchaseOrder.objects.filter(project__in=visible)))
        .select_related('project', 'supplier')
        .order_by('-updated_at')[:30]
    )
    reqs = purchase_reversals.pending_by_order(orders, user)
    for order in orders:
        req = reqs.get(order.pk)
        if not req or not req['can_review']:
            continue
        code = order.original_po or order.code
        label = f'冲回 {len(req["receipts"])} 笔入库' if req['kind'] == 'receipt' else '整单反审退回草稿'
        facts = [
            f'项目：{order.project.code} {order.project.name}',
            f'供应商：{order.supplier.name}',
            f'申请类型：{label}',
            f'申请人：{req["requested_by"]}',
            f'申请原因：{req["reason"][:200]}',
        ]
        offer(
            user,
            'poreversal',
            f'poreversal:{order.pk}:{req["id"]}',
            f'反审申请：{code}',
            '\n'.join(facts),
            buttons=[['ok', '同意反审', 1], ['no', '驳回申请', 2]],
            payload={
                'id': order.pk,
                'code': code,
                'request_id': req['id'],
                'kind': req['kind'],
                'receipts': req['receipts'],
            },
            link=f'/purchases/{order.pk}',
        )


# ---- 3. BOM 换版改单确认 ----


def _pending_bomrev(user, item):
    if not has_role(user, PURCHASERS):
        return False
    line = (
        PurchaseLine.objects.select_related('purchase__project')
        .filter(pk=item.payload['line_id'], revision_pending=True, purchase__status__in=['approved', 'partial'])
        .first()
    )
    if not line:
        return False
    return (
        project_allowed(user, line.purchase.project, PURCHASERS)
        and buy_kinds.scope(user, PurchaseOrder.objects.filter(pk=line.purchase_id)).exists()
    )


@register('bomrev', waiting=_pending_bomrev, asks={'cancel': '请回复取消余量的原因。'})
def _bomrev(user, item, button, words, key):
    line = get_object_or_404(PurchaseLine.objects.select_related('purchase', 'item'), pk=item.payload['line_id'])
    if button == 'cancel':
        revisions.review(
            user,
            key,
            line.purchase_id,
            {'line': line.pk, 'decision': 'cancel', 'reason': words[:300]},
        )
        return f'已取消换版明细 {line.item.name} 的未收余量。'
    revisions.review(
        user,
        key,
        line.purchase_id,
        {'line': line.pk, 'decision': 'confirm', 'reason': '企业微信按原价确认新图'},
    )
    return f'已按原单价确认 {line.item.name} 换版新图，仓库可继续收货。'


def _offer_bomrev(user):
    if not has_role(user, PURCHASERS):
        return
    visible = projects_for(user, Project.objects.filter(status__in=['active', 'delivering', 'warranty']), PURCHASERS)
    orders = buy_kinds.scope(
        user, PurchaseOrder.objects.filter(project__in=visible, status__in=['approved', 'partial'])
    )
    lines = (
        PurchaseLine.objects.filter(purchase__in=orders, revision_pending=True)
        .select_related('purchase__project', 'purchase__supplier', 'item')
        .order_by('-updated_at')[:20]
    )
    for line in lines:
        order = line.purchase
        code = order.original_po or order.code
        remaining = line.quantity - line.received_quantity - line.cancelled_quantity
        facts = [
            f'采购单：{code}（{order.supplier.name}）',
            f'项目：{order.project.code} {order.project.name}',
            f'新版物料：{line.item.code} {line.item.name} {line.item.specification}'.strip(),
            f'未收余量：{remaining.normalize():f} {line.item.unit}　原单价：{line.unit_price.normalize():f}',
            '如供应商需调价，请到网页端填写新单价并提交审批。',
        ]
        offer(
            user,
            'bomrev',
            f'bomrev:{line.pk}:{line.updated_at.isoformat()}',
            f'BOM 换版待确认：{line.item.name}',
            '\n'.join(facts),
            buttons=[['ok', '原价确认新图', 1], ['cancel', '取消余量', 2]],
            payload={'line_id': line.pk, 'purchase_id': order.pk},
            link=f'/purchases/{order.pk}',
        )


# ---- 4a. 采购经理复核供应商月度对账单 ----


def _pending_pm_monthly(user, item):
    if not has_role(user, BUSINESS_PURCHASE_MANAGER):
        return False
    stmt = SupplierStatement.objects.filter(
        pk=item.payload['id'],
        void_reason='',
        review_status=SupplierStatement.ReviewStatus.PENDING_REVIEW,
    ).first()
    return bool(
        stmt
        and item.payload.get('review_token') == monthly.review_token(stmt)
        and monthly.may_review(user, stmt, approval_flows.active_instance(f'supplierstatement:{stmt.pk}'))
    )


@register('pm_monthly', waiting=_pending_pm_monthly, asks={'no': '请回复退回重对的原因。'})
def _pm_monthly(user, item, button, words, key):
    if button == 'no':
        monthly.reject(
            user,
            key,
            {
                'review_token': item.payload.get('review_token'),
                'supplier': item.payload['supplier'],
                'month': item.payload['month'],
                'kind': item.payload['kind'],
                'reason': words[:300],
            },
        )
        return f'已退回 {item.payload["supplier_name"]} {item.payload["month"]} 月度对账单，由采购重新核对。'
    result = monthly.review(
        user,
        key,
        {
            'review_token': item.payload.get('review_token'),
            'supplier': item.payload['supplier'],
            'month': item.payload['month'],
            'kind': item.payload['kind'],
            'reason': '企业微信采购经理复核通过',
        },
    )
    if result.get('review_status') == 'pending_review':
        return f'已完成 {item.payload["supplier_name"]} 本节点复核，仍待后续复核。'
    linked = result.get('linked') or 0
    extra = f'，已自动关联 {linked} 张先到发票' if linked else ''
    return f'已复核通过 {item.payload["supplier_name"]} {item.payload["month"]} 月度对账单{extra}，已流转至财务确认。'


def _offer_pm_monthly(user):
    if not has_role(user, BUSINESS_PURCHASE_MANAGER):
        return
    statements = (
        SupplierStatement.objects.filter(
            void_reason='',
            review_status=SupplierStatement.ReviewStatus.PENDING_REVIEW,
        )
        .select_related('supplier', 'created_by')
        .exclude(created_by=user)
        .order_by('month', 'id')
    )
    statements = list(statements)
    instances = approval_flows.active_instances(f'supplierstatement:{stmt.pk}' for stmt in statements)
    codes = dict(
        PurchaseOrder.objects.filter(pk__in={int(pk) for stmt in statements for pk in stmt.order_checks}).values_list(
            'pk', 'code'
        )
    )
    for stmt in statements:
        if not monthly.may_review(user, stmt, instances.get(f'supplierstatement:{stmt.pk}')):
            continue
        kind = stmt.kind or 'standard'
        kind_label = buy_kinds.LABELS.get(stmt.kind, '全部') if stmt.kind else '全部'
        submitter = (stmt.created_by.display_name or stmt.created_by.username) if stmt.created_by else '采购'
        facts = [
            f'供应商：{stmt.supplier.name}（{kind_label}）',
            f'账期：{stmt.month}　提交人：{submitter}',
            f'期初：{stmt.opening:.2f}　收货：{stmt.received:.2f}　退货：{stmt.returned:.2f}',
            f'期末应付：{stmt.closing:.2f} 元　说明：{stmt.reason or "无"}',
        ]
        if stmt.order_checks:
            facts.append('本批采购单 ' + '、'.join(codes.get(int(pk), '已变更') for pk in stmt.order_checks))
        link = f'/purchases?section=monthly&supplier={stmt.supplier_id}&month={stmt.month}'
        if stmt.kind:
            link += f'&kind={stmt.kind}'
        offer(
            user,
            'pm_monthly',
            f'pm_monthly:{stmt.pk}:{monthly.review_token(stmt)[:12]}',
            f'月度对账待采购经理复核：{stmt.supplier.name} {stmt.closing:.2f} 元',
            '\n'.join(facts),
            buttons=[['ok', '复核通过', 1], ['no', '退回重对', 2]],
            payload={
                'id': stmt.pk,
                'review_token': monthly.review_token(stmt),
                'supplier': stmt.supplier_id,
                'supplier_name': stmt.supplier.name,
                'month': stmt.month,
                'kind': kind,
            },
            link=link,
        )


# ---- 4b. 采购经理复核单笔供应商对账/预付款 ----


def _pending_pm_reconcile(user, item):
    if not has_role(user, BUSINESS_PURCHASE_MANAGER):
        return False
    return Reconciliation.objects.filter(
        pk=item.payload['id'],
        status='pm_review',
        entry__purchase__isnull=False,
    ).exists()


@register('pm_reconcile', waiting=_pending_pm_reconcile, asks={'no': '请回复退回原因。'})
def _pm_reconcile(user, item, button, words, key):
    if button == 'no':
        reconciliation.action(user, key, item.payload['id'], {'reason': words[:300]}, void=True)
        return f'已退回供应商对账单 {item.payload["code"]}。'
    reconciliation.pm_review(user, key, item.payload['id'], {'reason': '企业微信采购经理复核通过'})
    next_step = '项目/总经理核准' if item.payload.get('kind') == 'prepayment' else '财务确认'
    return f'已复核通过供应商对账单 {item.payload["code"]}，已流转至{next_step}。'


def _offer_pm_reconcile(user):
    if not has_role(user, BUSINESS_PURCHASE_MANAGER):
        return
    records = (
        Reconciliation.objects.filter(status='pm_review', entry__purchase__isnull=False)
        .select_related('entry__project', 'entry__purchase__supplier', 'created_by')
        .order_by('id')[:20]
    )
    for rec in records:
        po = rec.entry.purchase
        submitter = (rec.created_by.display_name or rec.created_by.username) if rec.created_by else '采购'
        kind_label = '采购预付款核准' if rec.kind == 'prepayment' else rec.get_kind_display()
        facts = [
            f'对账单：{rec.code}（{kind_label}）',
            f'采购单：{po.original_po or po.code}（{po.supplier.name}）',
            f'项目：{rec.entry.project.code} {rec.entry.project.name}',
            f'本次核定金额：{rec.approved_amount:.2f} 元　发起人：{submitter}',
            f'依据：{rec.basis or "无"}',
        ]
        offer(
            user,
            'pm_reconcile',
            f'pm_reconcile:{rec.pk}',
            f'供应商对账待复核：{po.supplier.name} {rec.approved_amount:.2f} 元',
            '\n'.join(facts),
            buttons=[['ok', '复核通过', 1], ['no', '退回对账', 2]],
            payload={'id': rec.pk, 'code': rec.code, 'kind': rec.kind},
            link=f'/purchases?section=reconciliations&project=all&resource=reconciliations&focus={rec.pk}',
        )


# ---- 4c. 采购经理复核快递与物流费 ----


def _pending_pm_logistics(user, item):
    if not has_role(user, BUSINESS_PURCHASE_MANAGER):
        return False
    return LogisticsExpense.objects.filter(
        pk=item.payload['id'],
        status=LogisticsExpense.Status.PM_REVIEW,
    ).exists()


@register('pm_logistics', waiting=_pending_pm_logistics, asks={'no': '请回复退回原因。'})
def _pm_logistics(user, item, button, words, key):
    if button == 'no':
        logistics.reject(user, key, {'ids': [item.payload['id']], 'reason': words[:300]})
        return f'已退回快递/物流费 #{item.payload["id"]}（{item.payload["carrier"]}）。'
    logistics.review(user, key, {'ids': [item.payload['id']], 'reason': '企业微信采购经理复核通过'})
    return f'已复核通过快递/物流费 #{item.payload["id"]}（{item.payload["carrier"]}），已流转至财务付款。'


def _offer_pm_logistics(user):
    if not has_role(user, BUSINESS_PURCHASE_MANAGER):
        return
    records = (
        LogisticsExpense.objects.filter(status=LogisticsExpense.Status.PM_REVIEW)
        .select_related('project', 'created_by')
        .order_by('-ship_date', 'id')[:20]
    )
    for rec in records:
        submitter = (rec.created_by.display_name or rec.created_by.username) if rec.created_by else '采购'
        scope = f'{rec.project.code} {rec.project.name}' if rec.project_id else '公司公共（未指定项目）'
        facts = [
            f'类型：{rec.get_kind_display()}　承运商：{rec.carrier}',
            f'金额：{rec.amount:.2f} 元　日期：{rec.ship_date}（账期 {rec.billing_month}）',
            f'归属：{scope}　登记人：{submitter}',
            *([f'运单号：{rec.waybill_no}'] if rec.waybill_no else []),
            f'事由：{rec.description}',
        ]
        offer(
            user,
            'pm_logistics',
            f'pm_logistics:{rec.pk}',
            f'快递/物流费待复核：{rec.carrier} {rec.amount:.2f} 元',
            '\n'.join(facts),
            buttons=[['ok', '复核通过', 1], ['no', '退回修改', 2]],
            payload={'id': rec.pk, 'carrier': rec.carrier},
            link='/purchases?section=logistics',
        )


# ---- 4. 供应商月度对账单确认 ----


def _recent_months(today):
    prev = (today.replace(day=1) - timezone.timedelta(days=1)).strftime('%Y-%m')
    return [today.strftime('%Y-%m'), prev]


def _pending_monthly(user, item):
    if not has_role(user, BUSINESS_FINANCE):
        return False
    try:
        report = monthly.summary(user, item.payload['supplier'], item.payload['month'], item.payload['kind'])
    except Exception:
        return False
    state = monthly.statement_of(report['supplier'], report['month'], report['kind'])
    if (
        report['snapshot_hash'] != item.payload['snapshot']
        or state['status'] != 'confirmed'
        or not item.payload.get('review_token')
        or state.get('review_token') != item.payload.get('review_token')
    ):
        return False

    entries = {row['entry'] for row in report['rows'] if Decimal(row['closing']) > ZERO}
    return bool(entries - reconciliation.active_settlements(entries).keys())


@register('monthly', waiting=_pending_monthly)
def _monthly(user, item, button, words, key):
    if button == 'no':
        return '好的，暂不确认该月度对账单。'
    result = monthly.confirm(
        user,
        key,
        {
            'supplier': item.payload['supplier'],
            'month': item.payload['month'],
            'kind': item.payload['kind'],
            'expected_snapshot': item.payload['snapshot'],
            'review_token': item.payload.get('review_token'),
            'counterparty_balance': item.payload['closing'],
            'reason': '企业微信确认月度对账',
        },
    )
    count = len(result.get('reconciliations') or [])
    reused = len(result.get('reused') or [])
    note = f'沿用 {reused} 笔已有付款依据，未重复生成。' if reused else ''
    return f'已确认 {item.payload["supplier_name"]} {item.payload["month"]} 月度对账单，生成 {count} 笔付款授权。{note}'


def _offer_monthly(user, now):
    if not has_role(user, BUSINESS_FINANCE):
        return
    today = now.date() if now else timezone.localdate()
    seen = set()
    for month in _recent_months(today):
        try:
            board = monthly.overview(user, month)
        except Exception:
            continue
        for row in board['rows']:
            if row.get('status') != 'confirmed' or Decimal(row['closing']) <= ZERO:
                continue
            try:
                report = monthly.summary(user, row['supplier'], month, row['kind'])
            except Exception:
                continue
            pos_entries = [r['entry'] for r in report['rows'] if Decimal(r['closing']) > ZERO]
            if not pos_entries:
                continue

            settled = reconciliation.active_settlements(pos_entries).keys()
            if set(pos_entries) <= settled:
                continue
            # 两个提醒月份沿用同一批复核，且待处理应付相同，只推最近一期。
            key = (row['supplier'], row['kind'], row['review_token'], frozenset(set(pos_entries) - settled))
            if key in seen:
                continue
            seen.add(key)
            facts = [
                f'供应商：{row["supplier_name"]}（{row["kind_label"]}）',
                f'账期：{month}　单据数：{len(report["rows"])} 张',
                f'期初：{row["opening"]}　收货：{row["received"]}　退货：{row["returned"]}',
                '请先与供应商回函核对，以下余额由系统计算。',
                f'已付：{row["paid"]}　期末应付：{row["closing"]} 元',
                f'未收票：{row["uninvoiced"]} 元　采购经理复核：{row.get("reviewed_by") or row.get("confirmed_by") or "已复核"}',
            ]
            offer(
                user,
                'monthly',
                f'monthly:{row["supplier"]}:{month}:{row["kind"]}:{report["snapshot_hash"][:12]}:{row["review_token"][:12]}',
                f'月度对账待确认：{row["supplier_name"]} {row["closing"]} 元',
                '\n'.join(facts),
                buttons=[['ok', '确认月度对账', 1], ['no', '暂不确认', 2]],
                payload={
                    'supplier': row['supplier'],
                    'supplier_name': row['supplier_name'],
                    'month': month,
                    'kind': row['kind'],
                    'closing': report['totals']['closing'],
                    'snapshot': report['snapshot_hash'],
                    'review_token': row.get('review_token'),
                },
                link='/purchases?section=monthly',
            )


# ---- 5. 供应商收款账号变动电话核实 ----


def _pending_bankverify(user, item):
    if not has_role(user, BUSINESS_FINANCE):
        return False
    change = PartnerBankChange.objects.filter(pk=item.payload['id'], status=PartnerBankChange.Status.PENDING).first()
    return bool(change and change.created_by_id != user.pk)


@register(
    'bankverify',
    waiting=_pending_bankverify,
    asks={
        'ok': '请回复电话核实记录（例如：已致电张会计确认新账号无误）。',
        'no': '请回复驳回原因。',
    },
)
def _bankverify(user, item, button, words, key):
    decision = 'confirm' if button == 'ok' else 'reject'
    partner_bank_changes.decide(user, key, item.payload['id'], decision, {'note': words[:500]})
    return f'已{"核实生效" if decision == "confirm" else "驳回"} {item.payload["partner_name"]} 的收款账号变动。'


def _offer_bankverify(user):
    if not has_role(user, BUSINESS_FINANCE):
        return
    try:
        items = partner_bank_changes.listed(user, {})
    except Exception:
        return
    for row in items[:20]:
        if not row.get('can_decide'):
            continue
        warnings = []
        if row.get('first_account'):
            warnings.append('首次登记收款账号，请勿只拨打本次同步填写的电话，务必通过公开渠道二次核实。')
        if row.get('phone_changed'):
            warnings.append('该往来单位近期刚改过联系电话，请提高警惕核实对方身份。')
        facts = [
            *(f'风险提醒：{w}' for w in warnings),
            f'单位：{row["partner_name"]}（{row["partner_code"]}）',
            f'原账号：{row["old_bank_name"] or "无"} {row["old_bank_account"] or ""}'.strip(),
            f'新账号：{row["new_bank_name"] or "无"} {row["new_bank_account"] or ""}'.strip(),
            f'登记人：{row["requested_by"]}',
            f'电话：{row["phone"] or "未填"}',
        ]
        offer(
            user,
            'bankverify',
            f'bankverify:{row["id"]}',
            f'核实供应商账号：{row["partner_name"]}',
            '\n'.join(facts),
            buttons=[['ok', '电话核实生效', 1], ['no', '驳回改动', 2]],
            payload={'id': row['id'], 'partner_name': row['partner_name']},
            link='/masterdata?section=partners',
        )


# ---- 6. 仓库隔离待检品判定 ----


def _pending_quarantine(user, item):
    if not has_role(user, WAREHOUSE):
        return False
    line = (
        PurchaseLine.objects.select_related('purchase')
        .filter(pk=item.payload['line_id'], purchase__status__in=['approved', 'partial'], pending_quantity__gt=ZERO)
        .first()
    )
    return bool(line and line.pending_quantity == Decimal(item.payload['qty']))


@register('quarantine', waiting=_pending_quarantine, asks={'return': '请回复退回供应商的原因。'})
def _quarantine(user, item, button, words, key):
    line = get_object_or_404(PurchaseLine.objects.select_related('purchase', 'item'), pk=item.payload['line_id'])
    qty = str(line.pending_quantity)
    if button == 'return':
        supply.quality_return(
            user,
            key,
            line.purchase_id,
            {'lines': [{'line': line.pk, 'quantity': qty}], 'reason': words[:300]},
        )
        return f'已将隔离品 {line.item.name} × {line.pending_quantity.normalize():f} 退回供应商。'
    location = item.payload['location']
    supply.receive(
        user,
        key,
        line.purchase_id,
        {
            'location': location,
            'lines': [{'line': line.pk, 'quantity': qty}],
            'reason': '企业微信隔离品复检合格入库',
        },
        from_quarantine=True,
    )
    return f'已将 {line.item.name} × {line.pending_quantity.normalize():f} 合格入库至 {location}。'


def _offer_quarantine(user):
    if not has_role(user, WAREHOUSE):
        return
    lines = (
        PurchaseLine.objects.filter(
            purchase__status__in=['approved', 'partial'],
            purchase__project__status__in=['active', 'delivering', 'warranty'],
            pending_quantity__gt=ZERO,
        )
        .select_related('purchase__project', 'purchase__supplier', 'item')
        .order_by('-updated_at')[:20]
    )
    for line in lines:
        order = line.purchase
        code = order.original_po or order.code
        loc = _default_location(order)
        arrived = supply.quarantine_arrivals(order).get(line.pk)
        facts = [
            f'采购单：{code}（{order.supplier.name}）',
            f'项目：{order.project.code} {order.project.name}',
            f'物料：{line.item.name} {line.item.specification}'.strip(),
            f'隔离数量：{line.pending_quantity.normalize():f} {line.item.unit}　默认库位：{loc}',
            *([f'到货日期：{arrived}'] if arrived else []),
            '如需折价让步接收，请到网页端填写折价单价。',
        ]
        offer(
            user,
            'quarantine',
            f'quarantine:{line.pk}:{line.pending_quantity.normalize():f}',
            f'隔离品待判定：{line.item.name}',
            '\n'.join(facts),
            buttons=[['ok', '合格入库', 1], ['return', '退回供应商', 2]],
            payload={'line_id': line.pk, 'qty': str(line.pending_quantity), 'location': loc},
            link='/inventory?section=receipts&project=all',
        )


def ready(user, now):
    _offer_pochange(user)
    _offer_poreversal(user)
    _offer_bomrev(user)
    _offer_pm_monthly(user)
    _offer_pm_reconcile(user)
    _offer_pm_logistics(user)
    _offer_monthly(user, now)
    _offer_bankverify(user)
    _offer_quarantine(user)
