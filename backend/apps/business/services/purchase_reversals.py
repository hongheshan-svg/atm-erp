"""仓库提交的冲回申请，用已有采购审计时间线追踪，不改变订单状态或提前动账。"""

from django.db.models import CharField, Exists, OuterRef, Value
from django.db.models.functions import Cast, Concat
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import ADMIN, PURCHASE_APPROVERS, WAREHOUSE, has_role, project_allowed, require_project

from .approval import independent_approval
from .common import audit, fields, identity, save, state, text
from .supply import applicants_by_purchase, purchase_action, purchase_applicants
from .unapprove import PROJECT_STATES, STATUSES, receipts

REQUEST = 'purchase.request_reversal'
REJECT = 'purchase.reject_reversal'
CLOSED = [REJECT, 'purchase.reverse_receipts', 'purchase.unapprove']


def open_requests():
    resolved = AuditLog.objects.filter(resource=OuterRef('resource'), operation__in=CLOSED, id__gt=OuterRef('id'))
    return AuditLog.objects.filter(operation=REQUEST).filter(~Exists(resolved))


def pending_orders(queryset):
    resource = Concat(Value('purchaseorder:'), Cast(OuterRef('pk'), CharField()))
    return queryset.filter(Exists(open_requests().filter(resource=resource)), status__in=STATUSES)


def pending_by_order(orders, user):
    resources = {f'purchaseorder:{p.pk}': p for p in orders if p.status in STATUSES}
    if not resources:
        return {}
    logs = list(open_requests().filter(resource__in=resources).select_related('actor'))
    whole = [resources[log.resource] for log in logs if log.detail['kind'] == 'order']
    applicants = applicants_by_purchase(whole) if whole else {}
    result = {}
    for log in logs:
        order = resources[log.resource]
        approver = project_allowed(user, order.project, PURCHASE_APPROVERS)
        independent = user.pk != log.actor_id and user.pk not in applicants.get(order.pk, set())
        result[order.pk] = {
            'id': log.pk,
            'kind': log.detail['kind'],
            'receipts': log.detail['receipts'],
            'requested_by': log.actor.display_name or log.actor.username,
            'requested_at': log.created_at.isoformat(),
            'reason': log.detail['reason'],
            'can_review': approver and (independent or has_role(user, ADMIN)),
        }
    return result


def request_reversal(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'reason', 'kind', 'receipts'})
        state(purchase.project, PROJECT_STATES)
        state(purchase, STATUSES)
        if pending_by_order([purchase], user):
            raise Conflict('已有待反审申请，请勿重复提交。')
        kind = data.get('kind')
        ids = data.get('receipts', [])
        if kind not in ('receipt', 'order') or not isinstance(ids, list) or len(ids) > 1000:
            raise ValidationError('请选择冲回入库或整单反审。')
        ids = [identity(pk, 'receipts') for pk in ids]
        if kind == 'receipt':
            if not ids or len(set(ids)) != len(ids) or not set(ids) <= {move.pk for move in receipts(purchase)}:
                raise Conflict('请勾选本单尚未冲回的收货，刷新后重试。')
        elif ids:
            raise ValidationError('整单反审不能选择部分收货。')
        reason = text(data, 'reason', maximum=400)
        save(purchase, user)
        return audit(user, REQUEST, purchase, kind=kind, receipts=ids, reason=reason)

    return purchase_action(actor, key, REQUEST, purchase_id, data, WAREHOUSE, execute)


def validate_review(user, purchase, data, reason, kind, picked=None):
    """在采购单行锁内核对申请、范围和经办人。无申请时保留原来的直接办理。"""
    pending = open_requests().filter(resource=f'purchaseorder:{purchase.pk}').first()
    if not pending and 'request_id' not in data and kind != 'reject':
        return {}
    if not pending or 'request_id' not in data or identity(data['request_id'], 'request_id') != pending.pk:
        raise Conflict('反审申请已变化，请刷新并从「处理反审申请」办理。')
    if kind != 'reject' and (kind != pending.detail['kind'] or set(picked or []) != set(pending.detail['receipts'])):
        raise Conflict('办理范围与反审申请不一致，请重新核对。')
    require_project(user, purchase.project, PURCHASE_APPROVERS)
    applicants = {pending.actor_id}
    if pending.detail['kind'] == 'order':
        applicants.update(purchase_applicants(purchase))
    exception = independent_approval(user, applicants, reason)
    return {'request_id': pending.pk, 'reversal_self_approval': exception}


def reject_reversal(actor, key, purchase_id, data):
    def execute(user, purchase):
        fields(data, {'request_id', 'reason'})
        state(purchase, STATUSES)
        reason = text(data, 'reason')
        details = validate_review(user, purchase, data, reason, 'reject')
        save(purchase, user)
        return audit(user, REJECT, purchase, reason=reason, **details)

    return purchase_action(actor, key, REJECT, purchase_id, data, PURCHASE_APPROVERS, execute)
