"""审批进度：自己提交的、自己批过的单据走到哪一步、现在等谁。只读，不看别人的单据和金额。"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from apps.core.permissions import ADMIN, FINANCE, PURCHASE_APPROVERS, has_role, project_allowed

from ..models import BossApproval, ExpenseClaim, PurchaseOrder
from . import boss_approval, buy_kinds
from .expenses import can_approve_claim

# 办完以后再留几天，让人看到结果。
KEEP_DAYS = 7
LIMIT = 50
Status = BossApproval.Status


def _name(user):
    return (user.display_name or user.username) if user else ''


class _People:
    """在岗人员只读一次，逐张单据判断谁能办下一步。"""

    def __init__(self):
        self.all = list(get_user_model().objects.filter(is_active=True).order_by('pk'))

    def names(self, able):
        """能办的人；有对应岗位的人时不列管理员，管理员只是例外代办。"""
        found = [person for person in self.all if able(person)]
        regular = [person for person in found if not has_role(person, ADMIN)] or found
        more = f' 等 {len(regular)} 人' if len(regular) > 3 else ''
        return '、'.join(_name(person) for person in regular[:3]) + more or '还没有人能办，请找管理员设置岗位'

    def boss(self):
        return self.names(lambda person: has_role(person, boss_approval.DECIDERS))


def _step(label, state, who='', at=None, note=''):
    """state：done 已办，now 正在等，todo 还没到，no 没通过。"""
    return {'label': label, 'state': state, 'who': who, 'at': at, 'note': note}


def purchase_steps(order, people):
    """待批采购单走到哪一步、现在等谁。"""
    from .supply import total

    amount = total(order)
    boss = boss_approval.purchase_line(order, amount) is not None
    first = order.first_approved_by
    steps = [_step('提交', 'done', _name(order.created_by), order.updated_at if first is None else None)]

    def approver(person, order=order):
        return person.pk != order.created_by_id and project_allowed(person, order.project, PURCHASE_APPROVERS)

    if first:
        steps.append(_step('经理审批', 'done', _name(first), order.first_approved_at))
    else:
        steps.append(_step('经理审批', 'now', people.names(approver)))
    if boss:
        steps.append(_step('总经理审批', 'now' if first else 'todo', people.boss()))
    elif first:

        def final(person, order=order):
            return person.pk != order.first_approved_by_id and project_allowed(
                person, order.project, boss_approval.MANAGERS
            )

        steps.append(_step('终审', 'now', people.names(final)))
    steps.append(_step('下单', 'todo'))
    return steps


def _purchases(user, people):
    from .supply import total

    orders = (
        buy_kinds.scope(user, PurchaseOrder.objects.all())
        .filter(Q(created_by=user) | Q(first_approved_by=user), status='submitted')
        .select_related('supplier', 'project', 'created_by', 'first_approved_by')
        .prefetch_related('lines', 'project__members')
        .order_by('-pk')[:LIMIT]
    )
    for order in orders:
        amount, steps = total(order), purchase_steps(order, people)
        yield {
            'key': f'purchase:{order.pk}',
            'kind': '采购',
            'title': f'{order.original_po or order.code} {order.supplier.name}',
            'amount': f'{amount:.2f}',
            'link': f'/projects/{order.project_id}?tab=purchases&resource=purchases&focus={order.pk}',
            'steps': steps,
        }


def _claims(user, people):
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    claims = (
        ExpenseClaim.objects.filter(Q(applicant=user) | Q(approver=user))
        .filter(Q(status__in=['submitted', 'approved']) | Q(status__in=['rejected', 'paid'], updated_at__gte=since))
        .select_related('applicant', 'approver', 'project')
        .prefetch_related('boss_approvals__decided_by', 'project__members')
        .order_by('-pk')[:LIMIT]
    )
    for claim in claims:
        steps = [_step('提交', 'done', _name(claim.applicant))]
        if claim.status == 'submitted':
            steps += [
                _step('审核', 'now', people.names(lambda person, claim=claim: can_approve_claim(person, claim))),
                _step('财务付款', 'todo'),
            ]
        else:
            latest = max(claim.boss_approvals.all(), key=lambda row: row.pk, default=None)
            refused = latest is not None and latest.status == Status.REJECTED
            if claim.status == 'rejected' and not refused:
                steps.append(_step('审核', 'no', _name(claim.approver), note=claim.approval_note))
            else:
                steps.append(_step('审核', 'done', _name(claim.approver), claim.approved_at))
            waiting = False
            if latest is not None and latest.status != Status.VOID:
                steps.append(_decision(latest, people))
                waiting = latest.status == Status.PENDING
            if claim.status != 'rejected':
                paid = claim.status == 'paid'
                who = '' if paid or waiting else people.names(lambda person: has_role(person, FINANCE))
                steps.append(_step('财务付款', 'done' if paid else 'todo' if waiting else 'now', who))
        yield {
            'key': f'claim:{claim.pk}',
            'kind': '报销',
            'title': f'{claim.code} {claim.title}',
            'amount': f'{claim.amount:.2f}',
            'link': '/hr?section=expenses',
            'steps': steps,
        }


def _decision(approval, people):
    if approval.status == Status.PENDING:
        return _step('总经理审批', 'now', people.boss())
    state = 'no' if approval.status == Status.REJECTED else 'done'
    return _step('总经理审批', state, _name(approval.decided_by), approval.decided_at, approval.note)


def _others(user, people):
    """付款、签约和放行发货；报销已在报销单里列出。"""
    kinds = BossApproval.Kind
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    approvals = (
        BossApproval.objects.filter(
            Q(created_by=user)
            | Q(sale__manager=user)
            | Q(project__manager=user)
            | Q(decided_by=user)
            | Q(lines__entry__purchase__created_by=user)
        )
        .filter(Q(status=Status.PENDING) | Q(status__in=[Status.APPROVED, Status.REJECTED], decided_at__gte=since))
        .exclude(kind=kinds.CLAIM)
        .select_related('created_by', 'decided_by', 'sale', 'company_expense')
        .prefetch_related('lines__entry__purchase')
        .distinct()
        .order_by('-pk')[:LIMIT]
    )
    finance = has_role(user, boss_approval.READERS)
    for approval in approvals:
        steps = [
            _step('提交', 'done', _name(approval.created_by), approval.created_at),
            _decision(approval, people),
        ]
        done = boss_approval.finished(approval)
        if approval.status != Status.REJECTED:
            label = {kinds.SALE: '签约', kinds.SHIPMENT: '登记发货', kinds.CHANGE: '生效'}.get(
                approval.kind, '财务付款'
            )
            redo = approval.kind == kinds.CHANGE and approval.status == Status.APPROVED and not done
            state = 'done' if done else 'now' if approval.status == Status.APPROVED else 'todo'
            steps.append(_step(label, state, note='请在批准后 24 小时内再操作一次' if redo else ''))
        amount, title = approval.amount, approval.title
        if not finance and approval.created_by_id != user.pk and approval.kind == kinds.SUPPLIER:
            # 采购只看到自己那几张单的金额，合并付款里别人的不显示。
            mine = [line for line in approval.lines.all() if line.entry.purchase.created_by_id == user.pk]
            amount = sum(line.amount for line in mine)
            title = '、'.join(line.entry.purchase.original_po or line.entry.purchase.code for line in mine)[:200]
        links = {
            kinds.CHANGE: '/workbench',
            kinds.SALE: '/sales',
            kinds.SHIPMENT: f'/projects/{approval.project_id}?tab=deliveries',
        }
        yield {
            'key': f'approval:{approval.pk}',
            'kind': approval.get_kind_display(),
            'title': title,
            'amount': '' if approval.kind == kinds.CHANGE else f'{amount:.2f}',
            'link': links.get(approval.kind, boss_approval.LINK if finance else '/purchases'),
            'steps': steps,
        }


def mine(user):
    people = _People()
    rows = [*_purchases(user, people), *_claims(user, people), *_others(user, people)]
    # 还在等的排前面，办完和没通过的排后面。
    rows.sort(key=lambda row: not any(step['state'] == 'now' for step in row['steps']))
    return {'results': rows}
