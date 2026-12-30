"""批量审批：把等我批的采购、报销、预付款和总经理审批列在一起，勾选后逐单批准。

- 每张单各走原来的审批动作和事务，权限、避嫌、预算和两级审批都不放松；一张办不成不影响其他。
- 超预算、高于协议价、批准本人申请等要写原因的，只列出不能勾选，回到原单据单独办理。
- 超 BOM 采购这类只是提醒的可以勾选，但「全部批准」不自动带上。
- 只批页面上看到的那一版：列表打开以后单据又变过的跳过。
- 重要改动（调薪、删除、权限等）和工资发放不在这里批。
"""

import hashlib
import uuid

from django.db.models import Max
from rest_framework.exceptions import ValidationError

from apps.core.actions import require_key
from apps.core.models import ActionReceipt
from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_APPROVERS,
    has_role,
    projects_for,
)

from ..models import BossApproval, ExpenseClaim, Project, PurchaseOrder, Reconciliation
from . import approval_flows, boss_approval, buy_kinds, expenses, reconciliation, supply
from .autopilot.base import reason_of
from .common import fields, identity
from .procurement_rules import agreement_overruns, second_approval_line

LIMIT = 100
FINANCE_PAGE = {*BUSINESS_MANAGERS, *BUSINESS_FINANCE}
APPROVERS = {*BUSINESS_MANAGERS, *BUSINESS_PURCHASE_APPROVERS, *expenses.CLAIM_APPROVERS, *boss_approval.DECIDERS}
TYPES = {'purchase': '采购', 'expense': '报销', 'prepayment': '预付款核准', 'boss': '总经理审批'}


def _version(*parts):
    return hashlib.sha256('|'.join(str(part) for part in parts).encode()).hexdigest()[:32]


def _row(kind, record, *, title, amount, version, link, code='', applicant='', blocked='', warnings=(), note=''):
    return {
        'type': kind,
        'type_label': TYPES[kind],
        'id': record.pk,
        'code': code,
        'title': title,
        'amount': f'{amount:.2f}',
        'applicant': applicant,
        'version': version,
        'link': link,
        # blocked：必须回原单写原因；warnings：可以批，但要看过再勾；note：批准以后还要谁批。
        'blocked': blocked,
        'warnings': list(warnings),
        'note': note,
    }


def _purchase_version(purchase):
    lines = purchase.lines.aggregate(at=Max('updated_at'))['at']
    return _version(supply.total(purchase), purchase.updated_at, lines)


def _purchases(user):
    from .budgets import purchase_check, purchase_visibility
    from .workbench import approvable_purchases

    allowed_roles = (
        (BUSINESS_PURCHASE_APPROVERS | BUSINESS_FINANCE)
        if approval_flows.is_configured('purchase')
        else BUSINESS_PURCHASE_APPROVERS
    )
    if not has_role(user, allowed_roles):
        return []
    scope = buy_kinds.scope(
        user,
        PurchaseOrder.objects.filter(project__in=projects_for(user, Project.objects.all(), allowed_roles)),
    ).select_related('project', 'supplier', 'created_by')
    approvals, mine = approvable_purchases(user, scope)
    pending_change = supply.pending_requests(approvals)
    orders = list(approvals.order_by('due_date', 'pk')[:LIMIT])
    inst_map = approval_flows.active_instances(f'purchaseorder:{row.pk}' for row in orders)
    result = []
    for purchase in orders:
        amount = supply.total(purchase)
        report = purchase_visibility(user, purchase_check(purchase), purchase.project)
        boss_line = boss_approval.purchase_line(purchase, amount)
        blocked = (
            '采购员已申请修改，请先处理申请'
            if purchase.pk in pending_change
            else '这是你自己申请的，不能自批'
            if purchase.pk in mine
            else '超预算，要写明批准原因'
            if report['over_budget']
            else '有明细高于协议价，要写明原因'
            if agreement_overruns(purchase)
            else ''
        )
        note = ''
        inst = inst_map.get(f'purchaseorder:{purchase.pk}')
        if inst is not None:
            later = [s for s in inst.steps[inst.current_index + 1 :] if s.get('status') == 'pending']
            if later:
                note = f'你批准后还将流转至「{later[0]["label"]}」'
        elif purchase.first_approved_by_id is None:
            if boss_line is not None and not boss_approval.is_boss(user):
                note = '你批准后还要总经理批准'
            elif second_approval_line(amount) is not None:
                note = '你批准后还要另一位经理终审'
        result.append(
            _row(
                'purchase',
                purchase,
                code=purchase.code,
                title=f'{purchase.supplier.name} · {purchase.project.name}',
                amount=amount,
                applicant=_person(purchase.created_by),
                version=_purchase_version(purchase),
                link=f'/purchases?resource=purchases&project=all&focus={purchase.pk}',
                blocked=blocked,
                warnings=supply.bom_review(purchase)['bom_warnings'],
                note=note,
            )
        )
    return result


def _person(user):
    return (user.display_name or user.username) if user else ''


def _expenses(user):
    if not has_role(user, expenses.CLAIM_APPROVERS):
        return []
    claims = ExpenseClaim.objects.filter(status='submitted').select_related('project', 'applicant').order_by('pk')
    rows = []
    for claim in claims:
        if not expenses.can_approve_claim(user, claim):
            continue
        rows.append(
            _row(
                'expense',
                claim,
                code=claim.code,
                title=' · '.join(
                    part for part in (claim.title, claim.project.name if claim.project_id else '') if part
                ),
                amount=claim.amount,
                applicant=_person(claim.applicant),
                version=_version(claim.amount, claim.updated_at),
                link='/finance?section=expenses' if has_role(user, FINANCE_PAGE) else '/hr?section=claims',
                blocked='这是你自己的报销，要写明例外原因' if claim.applicant_id == user.pk else '',
            )
        )
        if len(rows) == LIMIT:
            break
    return rows


def _prepayments(user):
    if not has_role(user, BUSINESS_MANAGERS):
        return []
    rows = (
        Reconciliation.objects.filter(
            status='draft',
            kind='prepayment',
            entry__project__in=projects_for(user, Project.objects.all(), BUSINESS_MANAGERS, stock_pool=True),
        )
        .exclude(created_by=user)
        .select_related('entry__project', 'entry__purchase__supplier', 'created_by')
    )
    return [
        _row(
            'prepayment',
            row,
            code=row.code,
            title=' · '.join(
                part
                for part in (
                    row.entry.purchase.supplier.name if row.entry.purchase_id else row.entry.title,
                    row.entry.project.name,
                )
                if part
            ),
            amount=row.approved_amount,
            applicant=_person(row.created_by),
            version=_version(row.approved_amount, row.updated_at),
            link=f'/finance?section=reconciliations&project=all&resource=reconciliations&focus={row.pk}',
            blocked='',
        )
        for row in rows.order_by('pk')[:LIMIT]
    ]


def _boss(user):
    if not has_role(user, boss_approval.DECIDERS):
        return []
    rows = []
    waiting = boss_approval.waiting(user)
    versions = dict(BossApproval.objects.filter(pk__in=[row['id'] for row in waiting]).values_list('pk', 'updated_at'))
    for row in waiting:
        if row['kind'] == boss_approval.Kind.CHANGE:
            continue
        rows.append(
            {
                'type': 'boss',
                'type_label': row['kind_label'],
                'id': row['id'],
                'code': '',
                'title': ' · '.join(part for part in (row['title'], row['payee']) if part),
                'amount': row['amount'],
                'applicant': row['requested_by'],
                'version': _version(row['amount'], versions[row['id']]),
                'link': boss_approval.LINK,
                'blocked': '管理员代总经理审批，要写明原因' if row['reason_required'] else '',
                'warnings': ['这笔钱已经付出去了，现在是补批'] if row['paid'] else [],
                'note': '',
            }
        )
    return rows[:LIMIT]


def listed(user):
    rows = [*_boss(user), *_purchases(user), *_prepayments(user), *_expenses(user)]
    return {'count': len(rows), 'limit': LIMIT, 'results': rows}


def _current_version(kind, pk):
    if kind == 'purchase':
        record = PurchaseOrder.objects.filter(pk=pk).first()
        return record and _purchase_version(record)
    model, amount = {
        'expense': (ExpenseClaim, 'amount'),
        'prepayment': (Reconciliation, 'approved_amount'),
        'boss': (BossApproval, 'amount'),
    }[kind]
    record = model.objects.filter(pk=pk).first()
    if record is None or (kind == 'boss' and record.kind == boss_approval.Kind.CHANGE):
        return None
    value = getattr(record, amount)
    return _version(f'{value:.2f}' if kind == 'boss' else value, record.updated_at)


def _approve_one(user, key, kind, pk):
    if kind == 'purchase':
        supply.approve(user, key, pk, {})
        waiting = PurchaseOrder.objects.filter(pk=pk, status='submitted').exists()
        return '一级审批已完成，还要终审' if waiting else '已批准'
    if kind == 'expense':
        expenses.approve_claim(user, key, pk, {})
    elif kind == 'prepayment':
        reconciliation.action(user, key, pk, {})
    else:
        boss_approval.decide(user, key, pk, 'approve', {})
    return '已批准'


def approve(user, key, data):
    """逐单批准并逐单说明结果。同一次提交重发时，已批过的按原结果返回，不会重复审批。"""
    require_key(key)
    fields(data, {'items'})
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= LIMIT * len(TYPES):
        raise ValidationError({'items': '请选择要批准的单据。'})
    chosen = []
    for row in items:
        if not isinstance(row, dict):
            raise ValidationError({'items': '单据格式不正确。'})
        fields(row, {'type', 'id', 'version'})
        if row.get('type') not in TYPES:
            raise ValidationError({'items': '包含不能批量审批的单据。'})
        chosen.append((row['type'], identity(row.get('id'), 'id'), row.get('version')))
    if len({row[:2] for row in chosen}) != len(chosen):
        raise ValidationError({'items': '单据重复，请刷新后重新选择。'})
    results = []
    for kind, pk, version in chosen:
        own_key = f'batch-{uuid.uuid5(uuid.NAMESPACE_OID, f"{key}|{kind}|{pk}")}'
        replayed = ActionReceipt.objects.filter(actor=user, key=own_key).exists()
        ok, message = False, '列表打开后这张单据又有变化，请刷新后再看'
        if replayed or version == _current_version(kind, pk):
            try:
                ok, message = True, _approve_one(user, own_key, kind, pk)
            except Exception as exc:  # 一张办不成只跳过这一张；原因照实告诉审批人。
                ok, message = False, reason_of(exc)
        results.append({'type': kind, 'id': pk, 'ok': ok, 'message': message})
    done = sum(row['ok'] for row in results)
    return {'approved': done, 'failed': len(results) - done, 'results': results}
