"""审批进度：流程上每个节点的人都看得到走到哪一步、现在等谁（含用户名与角色）。只读，不越权看他人单据。"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.models import AuditLog
from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_APPROVERS,
    BUSINESS_PURCHASE_MANAGER,
    has_role,
    project_allowed,
    role,
    roles,
)

from ..models import (
    BossApproval,
    ExpenseClaim,
    HRPayrollPeriod,
    HRRequest,
    LogisticsExpense,
    PurchaseOrder,
    Reconciliation,
    SalesOrder,
    SupplierStatement,
)
from . import approval_flows, boss_approval, buy_kinds
from .common import ZERO
from .expenses import can_approve_claim

# 办完以后再留几天，让人看到结果。
KEEP_DAYS = 7
LIMIT = 50
Status = BossApproval.Status


def _name(user):
    return (user.display_name or user.username) if user else ''


def _role_labels(user):
    if not user:
        return []
    primary = role(user)
    all_codes = roles(user)
    return [user.Role(primary).label] + [label for value, label in user.Role.choices if value in all_codes - {primary}]


def _actor(user):
    if not user:
        return None
    return {'id': user.pk, 'name': _name(user), 'username': user.username, 'roles': _role_labels(user)}


def _format_actor(actor):
    role_text = '/'.join(actor['roles'])
    if actor['name'] and actor['name'] != actor['username']:
        return (
            f'{actor["name"]}（{actor["username"]} · {role_text}）'
            if role_text
            else f'{actor["name"]}（{actor["username"]}）'
        )
    return f'{actor["username"]}（{role_text}）' if role_text else actor['username']


class _People:
    """在岗人员只读一次，逐张单据判断谁能办下一步。"""

    def __init__(self):
        self.all = list(get_user_model().objects.filter(is_active=True).order_by('pk'))

    def matching(self, able):
        """只返回具备对应业务审批岗位的人员，不把纯系统管理员作为兜底审批人。"""
        return [person for person in self.all if able(person)]

    def names(self, able):
        regular = self.matching(able)
        more = f' 等 {len(regular)} 人' if len(regular) > 3 else ''
        return '、'.join(_name(person) for person in regular[:3]) + more or '还没有人能办，请找管理员设置岗位'

    def boss_list(self):
        return self.matching(lambda person: has_role(person, boss_approval.DECIDERS))

    def boss(self):
        return self.names(lambda person: has_role(person, boss_approval.DECIDERS))

    def finance_list(self):
        return self.matching(lambda person: has_role(person, BUSINESS_FINANCE))

    def pm_list(self):
        return self.matching(lambda person: has_role(person, BUSINESS_PURCHASE_MANAGER))


def _step(label, state, actors=(), at=None, note='', *, role_hint='', hide_who=False):
    """state：done 已办，now 正在等，todo 还没到，no 没通过。"""
    if isinstance(actors, str):
        who = '' if hide_who else actors
        return {
            'label': label,
            'state': state,
            'who': who,
            'who_detail': who,
            'actors': [],
            'actor_total': 0,
            'role_hint': role_hint,
            'at': at,
            'note': note,
            '_ids': set(),
        }
    people_list = [person for person in (actors or ()) if person is not None]
    shown = [_actor(person) for person in people_list[:3]]
    more = f' 等 {len(people_list)} 人' if len(people_list) > 3 else ''
    if hide_who:
        who = ''
    elif people_list:
        who = '、'.join(actor['name'] for actor in shown) + more
    elif state == 'now':
        who = '还没有人能办，请找管理员设置岗位'
    else:
        who = ''
    who_detail = (
        '、'.join(_format_actor(actor) for actor in shown) + more
        if people_list
        else ('还没有人能办，请找管理员设置岗位' if state == 'now' else '')
    )
    return {
        'label': label,
        'state': state,
        'who': who,
        'who_detail': who_detail,
        'actors': [{'name': a['name'], 'username': a['username'], 'roles': a['roles']} for a in shown],
        'actor_total': len(people_list),
        'role_hint': role_hint,
        'at': at,
        'note': note,
        '_ids': {person.pk for person in people_list},
    }


def _strip(steps):
    return [{key: value for key, value in step.items() if key != '_ids'} for step in steps]


def _pack(user, key, kind, title, amount, link, steps):
    now_step = next((step for step in steps if step['state'] == 'now'), None)
    failed_step = next((step for step in steps if step['state'] == 'no'), None)
    return {
        'key': key,
        'kind': kind,
        'title': title,
        'amount': amount,
        'link': link,
        'current_step': now_step['label'] if now_step else ('未通过' if failed_step else '已完成'),
        'current_who': now_step['who'] if now_step else '',
        'current_who_detail': now_step['who_detail'] if now_step else '',
        'current_actors': now_step['actors'] if now_step else [],
        'waiting_on_me': bool(now_step and user.pk in now_step['_ids']),
        'steps': _strip(steps),
    }


def _purchase_steps(order, people):
    """内部版本：附带各节点人员 ID，用于判断流程节点可见性与 waiting_on_me。"""
    from .supply import total

    amount = total(order)
    inst = approval_flows.active_instance(f'purchaseorder:{order.pk}')
    if inst is not None:
        steps = [
            _step('提交', 'done', [order.created_by], order.created_at, role_hint='提交人'),
            *approval_flows.to_progress_steps(
                inst, people, project=order.project, exclude_user_ids={order.created_by_id}
            ),
            _step('下单', 'todo', role_hint='采购'),
        ]
        return amount, steps

    boss = boss_approval.purchase_line(order, amount) is not None
    first = order.first_approved_by
    steps = [
        _step(
            '提交',
            'done',
            [order.created_by],
            order.updated_at if first is None else None,
            role_hint='提交人',
        )
    ]

    def approver(person, order=order):
        return person.pk != order.created_by_id and project_allowed(person, order.project, BUSINESS_PURCHASE_APPROVERS)

    if first:
        steps.append(_step('经理审批', 'done', [first], order.first_approved_at, role_hint='采购/项目经理'))
    else:
        steps.append(_step('经理审批', 'now', people.matching(approver), role_hint='采购/项目经理'))
    if boss:
        steps.append(_step('总经理审批', 'now' if first else 'todo', people.boss_list(), role_hint='总经理'))
    elif first:

        def final(person, order=order):
            return person.pk != order.first_approved_by_id and project_allowed(
                person, order.project, BUSINESS_MANAGERS, stock_pool=True
            )

        steps.append(_step('终审', 'now', people.matching(final), role_hint='项目/总经理'))
    steps.append(_step('下单', 'todo', role_hint='采购'))
    return amount, steps


def purchase_steps(order, people):
    """待批采购单走到哪一步、现在等谁。"""
    _, steps = _purchase_steps(order, people)
    return _strip(steps)


def _purchases(user, people):
    orders = (
        buy_kinds.scope(user, PurchaseOrder.objects.all())
        .filter(status='submitted')
        .select_related('supplier', 'project', 'created_by', 'first_approved_by')
        .prefetch_related('lines', 'project__members')
        .order_by('-pk')[: LIMIT * 2]
    )
    yielded = 0
    for order in orders:
        amount, steps = _purchase_steps(order, people)
        participants = {uid for step in steps for uid in step['_ids']}
        if user.pk not in participants:
            continue
        yield _pack(
            user,
            f'purchase:{order.pk}',
            '采购',
            f'{order.original_po or order.code} {order.supplier.name}',
            f'{amount:.2f}',
            f'/projects/{order.project_id}?tab=purchases&resource=purchases&focus={order.pk}',
            steps,
        )
        yielded += 1
        if yielded >= LIMIT:
            break


def _claims(user, people):
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    claims = (
        ExpenseClaim.objects.filter(
            Q(status__in=['submitted', 'approved']) | Q(status__in=['rejected', 'paid'], updated_at__gte=since)
        )
        .select_related('applicant', 'approver', 'paid_by', 'project')
        .prefetch_related('boss_approvals__decided_by', 'project__members')
        .order_by('-pk')[: LIMIT * 2]
    )
    finances = people.finance_list()
    yielded = 0
    for claim in claims:
        steps = [_step('提交', 'done', [claim.applicant], role_hint='报销人')]
        if claim.status == 'submitted':
            inst = approval_flows.active_instance(f'expenseclaim:{claim.pk}')
            if inst is not None:
                steps += [
                    *approval_flows.to_progress_steps(
                        inst, people, project=claim.project, exclude_user_ids={claim.applicant_id}
                    ),
                    _step('财务付款', 'todo', finances, role_hint='财务', hide_who=True),
                ]
            else:
                reviewers = people.matching(lambda person, claim=claim: can_approve_claim(person, claim))
                steps += [
                    _step('审核', 'now', reviewers, role_hint='审核人'),
                    _step('财务付款', 'todo', finances, role_hint='财务', hide_who=True),
                ]
        else:
            latest = max(claim.boss_approvals.all(), key=lambda row: row.pk, default=None)
            refused = latest is not None and latest.status == Status.REJECTED
            if claim.status == 'rejected' and not refused:
                steps.append(_step('审核', 'no', [claim.approver], note=claim.approval_note, role_hint='审核人'))
            else:
                steps.append(_step('审核', 'done', [claim.approver], claim.approved_at, role_hint='审核人'))
            waiting = False
            if latest is not None and latest.status != Status.VOID:
                steps.append(_decision(latest, people))
                waiting = latest.status == Status.PENDING
            if claim.status != 'rejected':
                paid = claim.status == 'paid'
                actors = [claim.paid_by] if paid and claim.paid_by_id else ([] if paid else finances)
                steps.append(
                    _step(
                        '财务付款',
                        'done' if paid else 'todo' if waiting else 'now',
                        actors,
                        role_hint='财务',
                        hide_who=paid or waiting,
                    )
                )
        # 财务仅在已过审进入待付款/待总审阶段可见，避免未审核草稿刷屏；其余节点人全程可见。
        participants = {
            uid
            for step in steps
            if not (step['label'] == '财务付款' and step['state'] == 'todo' and claim.status == 'submitted')
            for uid in step['_ids']
        }
        if user.pk not in participants:
            continue
        yield _pack(
            user,
            f'claim:{claim.pk}',
            '报销',
            f'{claim.code} {claim.title}',
            f'{claim.amount:.2f}',
            '/hr?section=expenses',
            steps,
        )
        yielded += 1
        if yielded >= LIMIT:
            break


def _decision(approval, people):
    if approval.status == Status.PENDING:
        return _step('总经理审批', 'now', people.boss_list(), role_hint='总经理')
    state = 'no' if approval.status == Status.REJECTED else 'done'
    return _step('总经理审批', state, [approval.decided_by], approval.decided_at, approval.note, role_hint='总经理')


def _others(user, people):
    """付款、签约和放行发货；报销已在报销单里列出。"""
    kinds = BossApproval.Kind
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    is_boss = has_role(user, boss_approval.DECIDERS)
    is_finance = has_role(user, BUSINESS_FINANCE)
    scope = (
        Q(created_by=user)
        | Q(sale__manager=user)
        | Q(project__manager=user)
        | Q(decided_by=user)
        | Q(lines__entry__purchase__created_by=user)
    )
    if is_boss:
        scope |= Q(status=Status.PENDING)
    if is_finance:
        scope |= Q(
            status=Status.APPROVED,
            kind__in=[kinds.SUPPLIER, kinds.REFUND, kinds.PROJECT, kinds.COMPANY, kinds.OTHER],
        )
    approvals = (
        BossApproval.objects.filter(scope)
        .filter(Q(status=Status.PENDING) | Q(status__in=[Status.APPROVED, Status.REJECTED], decided_at__gte=since))
        .exclude(kind=kinds.CLAIM)
        .select_related('created_by', 'decided_by', 'sale__manager', 'project__manager', 'company_expense')
        .prefetch_related('lines__entry__purchase')
        .distinct()
        .order_by('-pk')[:LIMIT]
    )
    finance_reader = has_role(user, boss_approval.READERS)
    finances = people.finance_list()
    for approval in approvals:
        steps = [
            _step('提交', 'done', [approval.created_by], approval.created_at, role_hint='提交人'),
            _decision(approval, people),
        ]
        done = boss_approval.finished(approval)
        if approval.status != Status.REJECTED:
            label = {kinds.SALE: '签约', kinds.SHIPMENT: '登记发货', kinds.CHANGE: '生效'}.get(
                approval.kind, '财务付款'
            )
            redo = approval.kind == kinds.CHANGE and approval.status == Status.APPROVED and not done
            state = 'done' if done else 'now' if approval.status == Status.APPROVED else 'todo'
            if approval.kind == kinds.SALE and approval.sale_id:
                final_actors, hint = [approval.sale.manager], '销售经理'
            elif approval.kind == kinds.SHIPMENT and approval.project_id:
                final_actors, hint = [approval.project.manager], '项目经理'
            elif approval.kind == kinds.CHANGE:
                final_actors, hint = [approval.created_by], '申请人'
            else:
                final_actors, hint = finances, '财务'
            steps.append(
                _step(
                    label,
                    state,
                    final_actors if state != 'done' else (),
                    note='请在批准后 24 小时内再操作一次' if redo else '',
                    role_hint=hint,
                    hide_who=state == 'todo',
                )
            )
        amount, title = approval.amount, approval.title
        if not finance_reader and approval.created_by_id != user.pk and approval.kind == kinds.SUPPLIER:
            # 采购只看到自己那几张单的金额，合并付款里别人的不显示。
            mine = [line for line in approval.lines.all() if line.entry.purchase.created_by_id == user.pk]
            amount = sum(line.amount for line in mine)
            title = '、'.join(line.entry.purchase.original_po or line.entry.purchase.code for line in mine)[:200]
        links = {
            kinds.CHANGE: '/workbench',
            kinds.SALE: '/sales',
            kinds.SHIPMENT: f'/projects/{approval.project_id}?tab=deliveries',
        }
        yield _pack(
            user,
            f'approval:{approval.pk}',
            approval.get_kind_display(),
            title,
            '' if approval.kind == kinds.CHANGE else f'{amount:.2f}',
            links.get(approval.kind, boss_approval.LINK if finance_reader else '/purchases'),
            steps,
        )


def _hr_requests(user, people):
    """请假、出差、外出、加班审批：提交人与审批人都看得到当前节点与角色。"""
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    requests = (
        HRRequest.objects.filter(Q(applicant=user) | Q(approver=user) | Q(decided_by=user))
        .filter(Q(status=HRRequest.Status.PENDING) | Q(status__in=['approved', 'rejected'], updated_at__gte=since))
        .select_related('applicant', 'approver', 'decided_by')
        .order_by('-pk')[:LIMIT]
    )
    for req in requests:
        steps = [_step('提交', 'done', [req.applicant], req.submitted_at or req.created_at, role_hint='申请人')]
        if req.status == HRRequest.Status.PENDING:
            steps.append(_step('审批', 'now', [req.approver] if req.approver_id else (), role_hint='审批人'))
        else:
            state = 'done' if req.status == HRRequest.Status.APPROVED else 'no'
            actor = req.decided_by or req.approver
            steps.append(
                _step(
                    '审批',
                    state,
                    [actor] if actor else (),
                    req.decided_at,
                    req.decision_note,
                    role_hint='审批人',
                )
            )
        span = f'{req.start_date} 至 {req.end_date}' if req.end_date != req.start_date else str(req.start_date)
        yield _pack(
            user,
            f'hr:{req.pk}',
            req.get_category_display(),
            f'{req.code} {span} · {req.reason[:30]}',
            '',
            '/hr?section=requests',
            steps,
        )


def _reconciliations(user, people):
    """供应商单笔对账与预付款核准：采购发起 -> 采购经理复核 -> 财务确认 / 经理核准。"""
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    records = (
        Reconciliation.objects.filter(entry__purchase__isnull=False)
        .filter(Q(status__in=['pm_review', 'draft']) | Q(status__in=['confirmed', 'void'], updated_at__gte=since))
        .select_related(
            'entry__project',
            'entry__purchase__supplier',
            'created_by',
            'pm_reviewed_by',
            'confirmed_by',
            'updated_by',
        )
        .prefetch_related('entry__project__members')
        .order_by('-pk')[: LIMIT * 2]
    )
    pms = people.pm_list()
    finances = people.finance_list()
    is_money_side = has_role(user, BUSINESS_FINANCE | BUSINESS_MANAGERS)
    yielded = 0
    for rec in records:
        steps = [_step('采购发起', 'done', [rec.created_by], rec.created_at, role_hint='采购')]
        if rec.status == 'pm_review':
            steps.append(_step('采购经理复核', 'now', pms, role_hint='采购经理'))
        elif rec.status == 'void' and not rec.pm_reviewed_by_id:
            steps.append(
                _step(
                    '采购经理复核',
                    'no',
                    [rec.updated_by] if rec.updated_by_id else (),
                    rec.updated_at,
                    rec.reason,
                    role_hint='采购经理',
                )
            )
        else:
            steps.append(
                _step(
                    '采购经理复核',
                    'done',
                    [rec.pm_reviewed_by] if rec.pm_reviewed_by_id else (),
                    rec.pm_reviewed_at or rec.created_at,
                    rec.pm_review_note,
                    role_hint='采购经理',
                )
            )
        if not (rec.status == 'void' and not rec.pm_reviewed_by_id):
            if rec.kind == 'prepayment':
                label, hint = '经理核准', '项目/总经理'
                final_actors = people.matching(
                    lambda person, rec=rec: (
                        person.pk != rec.created_by_id
                        and project_allowed(person, rec.entry.project, BUSINESS_MANAGERS, stock_pool=True)
                    )
                )
            else:
                label, hint = '财务确认', '财务'
                final_actors = finances
            if rec.status == 'pm_review':
                steps.append(_step(label, 'todo', final_actors, role_hint=hint, hide_who=True))
            elif rec.status == 'draft':
                steps.append(_step(label, 'now', final_actors, role_hint=hint))
            elif rec.status == 'confirmed':
                steps.append(
                    _step(
                        label,
                        'done',
                        [rec.confirmed_by] if rec.confirmed_by_id else (),
                        rec.confirmed_at,
                        role_hint=hint,
                    )
                )
            else:
                steps.append(
                    _step(
                        label,
                        'no',
                        [rec.updated_by] if rec.updated_by_id else (),
                        rec.updated_at,
                        rec.reason,
                        role_hint=hint,
                    )
                )
        participants = {
            uid for step in steps if not (step['state'] == 'todo' and rec.status == 'pm_review') for uid in step['_ids']
        }
        if user.pk not in participants:
            continue
        po = rec.entry.purchase
        base = '/finance' if is_money_side else '/purchases'
        yield _pack(
            user,
            f'reconciliation:{rec.pk}',
            '预付款核准' if rec.kind == 'prepayment' else '供应商对账',
            f'{rec.code} {po.supplier.name} · {po.original_po or po.code}',
            f'{rec.approved_amount:.2f}',
            f'{base}?section=reconciliations&project=all&resource=reconciliations&focus={rec.pk}',
            steps,
        )
        yielded += 1
        if yielded >= LIMIT:
            break


def _monthly_statements(user, people):
    """供应商月度对账：采购对账 -> 采购经理复核 -> 财务确认。"""
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    statements = (
        SupplierStatement.objects.filter(void_reason='')
        .filter(
            Q(review_status=SupplierStatement.ReviewStatus.PENDING_REVIEW)
            | Q(
                review_status__in=[
                    SupplierStatement.ReviewStatus.APPROVED,
                    SupplierStatement.ReviewStatus.REJECTED,
                ],
                updated_at__gte=since,
            )
        )
        .select_related('supplier', 'created_by', 'reviewed_by')
        .order_by('-pk')[: LIMIT * 2]
    )
    pms = people.pm_list()
    finances = people.finance_list()
    yielded = 0
    for stmt in statements:
        steps = [_step('采购对账', 'done', [stmt.created_by], stmt.created_at, role_hint='采购')]
        if stmt.review_status == SupplierStatement.ReviewStatus.PENDING_REVIEW:
            steps.append(_step('采购经理复核', 'now', pms, role_hint='采购经理'))
            steps.append(_step('财务确认', 'todo', finances, role_hint='财务', hide_who=True))
        elif stmt.review_status == SupplierStatement.ReviewStatus.REJECTED:
            steps.append(
                _step(
                    '采购经理复核',
                    'no',
                    [stmt.reviewed_by] if stmt.reviewed_by_id else (),
                    stmt.reviewed_at,
                    stmt.review_note,
                    role_hint='采购经理',
                )
            )
        else:
            steps.append(
                _step(
                    '采购经理复核',
                    'done',
                    [stmt.reviewed_by] if stmt.reviewed_by_id else (),
                    stmt.reviewed_at or stmt.created_at,
                    stmt.review_note,
                    role_hint='采购经理',
                )
            )
            fin_qs = Reconciliation.objects.filter(
                entry__purchase__supplier_id=stmt.supplier_id,
                settlement_month=stmt.month,
                kind='settlement',
                status='confirmed',
            ).select_related('confirmed_by')
            if stmt.kind:
                fin_qs = fin_qs.filter(entry__purchase__kind=stmt.kind)
            fin_rec = fin_qs.order_by('-confirmed_at', '-pk').first()
            if fin_rec is not None:
                steps.append(
                    _step(
                        '财务确认',
                        'done',
                        [fin_rec.confirmed_by] if fin_rec.confirmed_by_id else (),
                        fin_rec.confirmed_at,
                        role_hint='财务',
                    )
                )
            elif stmt.closing <= ZERO:
                steps.append(
                    _step(
                        '财务确认',
                        'done',
                        (),
                        stmt.reviewed_at,
                        note='期末应付为 0，无需生成付款授权',
                        role_hint='财务',
                    )
                )
            else:
                steps.append(_step('财务确认', 'now', finances, role_hint='财务'))
        participants = {
            uid
            for step in steps
            if not (step['state'] == 'todo' and stmt.review_status == SupplierStatement.ReviewStatus.PENDING_REVIEW)
            for uid in step['_ids']
        }
        if user.pk not in participants:
            continue
        kind_label = buy_kinds.LABELS.get(stmt.kind, '全部') if stmt.kind else '全部'
        link = f'/purchases?section=monthly&supplier={stmt.supplier_id}&month={stmt.month}'
        if stmt.kind:
            link += f'&kind={stmt.kind}'
        yield _pack(
            user,
            f'monthly:{stmt.pk}',
            '月度对账',
            f'{stmt.supplier.name} {stmt.month}（{kind_label}）',
            f'{stmt.closing:.2f}',
            link,
            steps,
        )
        yielded += 1
        if yielded >= LIMIT:
            break


def _logistics(user, people):
    """快递与物流费：采购登记 -> 采购经理复核 -> 财务对公付款。"""
    since = timezone.now() - timedelta(days=KEEP_DAYS)
    rows = (
        LogisticsExpense.objects.filter(
            Q(status__in=[LogisticsExpense.Status.PM_REVIEW, LogisticsExpense.Status.APPROVED])
            | Q(
                status__in=[LogisticsExpense.Status.PAID, LogisticsExpense.Status.REJECTED],
                updated_at__gte=since,
            )
        )
        .select_related('project', 'created_by', 'reviewed_by', 'paid_by')
        .order_by('-pk')[: LIMIT * 2]
    )
    pms = people.pm_list()
    finances = people.finance_list()
    yielded = 0
    for rec in rows:
        steps = [_step('采购登记', 'done', [rec.created_by], rec.created_at, role_hint='采购')]
        if rec.status == LogisticsExpense.Status.PM_REVIEW:
            steps.append(_step('采购经理复核', 'now', pms, role_hint='采购经理'))
            steps.append(_step('财务付款', 'todo', finances, role_hint='财务', hide_who=True))
        elif rec.status == LogisticsExpense.Status.REJECTED:
            steps.append(
                _step(
                    '采购经理复核',
                    'no',
                    [rec.reviewed_by] if rec.reviewed_by_id else (),
                    rec.reviewed_at,
                    rec.review_note,
                    role_hint='采购经理',
                )
            )
        else:
            steps.append(
                _step(
                    '采购经理复核',
                    'done',
                    [rec.reviewed_by] if rec.reviewed_by_id else (),
                    rec.reviewed_at or rec.created_at,
                    rec.review_note,
                    role_hint='采购经理',
                )
            )
            if rec.status == LogisticsExpense.Status.PAID:
                steps.append(
                    _step(
                        '财务付款',
                        'done',
                        [rec.paid_by] if rec.paid_by_id else (),
                        rec.paid_at,
                        rec.pay_note,
                        role_hint='财务',
                    )
                )
            else:
                steps.append(_step('财务付款', 'now', finances, role_hint='财务'))
        participants = {
            uid
            for step in steps
            if not (step['state'] == 'todo' and rec.status == LogisticsExpense.Status.PM_REVIEW)
            for uid in step['_ids']
        }
        if user.pk not in participants:
            continue
        scope = rec.project.code if rec.project_id else '公司公共'
        yield _pack(
            user,
            f'logistics:{rec.pk}',
            rec.get_kind_display(),
            f'{rec.carrier} · {rec.description}（{scope}）',
            f'{rec.amount:.2f}',
            '/purchases?section=logistics',
            steps,
        )
        yielded += 1
        if yielded >= LIMIT:
            break


def _boss_steps(approval, people):
    kinds = BossApproval.Kind
    finances = people.finance_list()
    inst = approval_flows.latest_instance(f'bossapproval:{approval.pk}')
    if inst is not None:
        excluded = {approval.created_by_id} if approval.kind == kinds.CHANGE else ()
        decision_steps = approval_flows.to_progress_steps(
            inst, people, project=approval.project, exclude_user_ids=excluded
        )
    else:
        decision_steps = [_decision(approval, people)]
    steps = [
        _step('提交', 'done', [approval.created_by], approval.created_at, role_hint='提交人'),
        *decision_steps,
    ]
    done = boss_approval.finished(approval)
    if approval.status == Status.VOID:
        steps.append(
            _step(
                '已失效',
                'no',
                [approval.updated_by] if approval.updated_by_id else (),
                approval.updated_at,
                approval.note,
            )
        )
    elif approval.status != Status.REJECTED:
        label = {kinds.SALE: '签约', kinds.SHIPMENT: '登记发货', kinds.CHANGE: '生效'}.get(approval.kind, '财务付款')
        redo = approval.kind == kinds.CHANGE and approval.status == Status.APPROVED and not done
        state = 'done' if done else 'now' if approval.status == Status.APPROVED else 'todo'
        if approval.kind == kinds.SALE and approval.sale_id:
            final_actors, hint = [approval.sale.manager], '销售经理'
        elif approval.kind == kinds.SHIPMENT and approval.project_id:
            final_actors, hint = [approval.project.manager], '项目经理'
        elif approval.kind == kinds.CHANGE:
            final_actors, hint = [approval.created_by], '申请人'
        else:
            final_actors, hint = finances, '财务'
        steps.append(
            _step(
                label,
                state,
                final_actors if state != 'done' else (),
                note='请在批准后 24 小时内再操作一次' if redo else '',
                role_hint=hint,
                hide_who=state == 'todo',
            )
        )
    return steps


def boss_approval_flow(user, approval, people=None):
    """总经理审批单据上的内嵌审批流（含发起人、审批人及后续经办人用户名与角色）。"""
    people = people or _People()
    steps = _boss_steps(approval, people)
    return _pack(
        user,
        f'approval:{approval.pk}',
        approval.get_kind_display(),
        approval.title,
        '' if approval.kind == BossApproval.Kind.CHANGE else f'{approval.amount:.2f}',
        '',
        steps,
    )


def _purchase_record_steps(order, people):
    from .supply import total

    amount = total(order)
    if order.status == PurchaseOrder.Status.SUBMITTED:
        return amount, _purchase_steps(order, people)[1]
    boss = boss_approval.purchase_line(order, amount) is not None

    def approver(person, order=order):
        return person.pk != order.created_by_id and project_allowed(person, order.project, BUSINESS_PURCHASE_APPROVERS)

    if order.status == PurchaseOrder.Status.DRAFT:
        steps = [
            _step('提交', 'now', [order.created_by], order.created_at, role_hint='采购'),
            _step('经理审批', 'todo', people.matching(approver), role_hint='采购/项目经理', hide_who=True),
        ]
        if boss:
            steps.append(_step('总经理审批', 'todo', people.boss_list(), role_hint='总经理', hide_who=True))
        steps.append(_step('下单', 'todo', role_hint='采购'))
        return amount, steps

    if order.status == PurchaseOrder.Status.CANCELLED:
        steps = [_step('提交', 'done', [order.created_by], order.created_at, role_hint='提交人')]
        if order.first_approved_by_id:
            steps.append(
                _step('经理审批', 'done', [order.first_approved_by], order.first_approved_at, role_hint='采购/项目经理')
            )
        steps.append(
            _step(
                '已取消',
                'no',
                [order.updated_by] if order.updated_by_id else (),
                order.updated_at,
                role_hint='操作人',
            )
        )
        return amount, steps

    # approved / partial / received
    inst = approval_flows.latest_instance(f'purchaseorder:{order.pk}')
    if inst is not None and inst.status == 'approved':
        steps = [
            _step('提交', 'done', [order.created_by], order.created_at, role_hint='提交人'),
            *approval_flows.to_progress_steps(
                inst, people, project=order.project, exclude_user_ids={order.created_by_id}
            ),
            _step('下单执行', 'done', [order.created_by] if order.created_by_id else (), role_hint='采购'),
        ]
        return amount, steps

    approve_log = (
        AuditLog.objects.filter(resource=f'purchaseorder:{order.pk}', operation='purchase.approve')
        .select_related('actor')
        .order_by('-id')
        .first()
    )
    final_actor = [approve_log.actor] if approve_log and approve_log.actor_id else ()
    final_at = approve_log.created_at if approve_log else None
    steps = [_step('提交', 'done', [order.created_by], order.created_at, role_hint='提交人')]
    if order.first_approved_by_id:
        steps.append(
            _step('经理审批', 'done', [order.first_approved_by], order.first_approved_at, role_hint='采购/项目经理')
        )
        steps.append(
            _step(
                '总经理审批' if boss else '终审',
                'done',
                final_actor,
                final_at,
                role_hint='总经理' if boss else '项目/总经理',
            )
        )
    else:
        steps.append(_step('经理审批', 'done', final_actor, final_at, role_hint='采购/项目经理'))
    steps.append(_step('下单执行', 'done', [order.created_by] if order.created_by_id else (), role_hint='采购'))
    return amount, steps


def _reconciliation_record_steps(rec, people):
    pms = people.pm_list()
    finances = people.finance_list()
    if not rec.entry.purchase_id:
        steps = [_step('财务发起', 'done', [rec.created_by], rec.created_at, role_hint='财务')]
        if rec.status == 'draft':
            steps.append(_step('财务确认', 'now', finances, role_hint='财务'))
        elif rec.status == 'confirmed':
            steps.append(
                _step(
                    '财务确认',
                    'done',
                    [rec.confirmed_by] if rec.confirmed_by_id else (),
                    rec.confirmed_at,
                    role_hint='财务',
                )
            )
        else:
            steps.append(
                _step(
                    '已作废',
                    'no',
                    [rec.updated_by] if rec.updated_by_id else (),
                    rec.updated_at,
                    rec.void_reason or rec.reason,
                    role_hint='财务',
                )
            )
        return steps

    steps = [_step('采购发起', 'done', [rec.created_by], rec.created_at, role_hint='采购')]
    inst = approval_flows.latest_instance(f'reconciliation:{rec.pk}')
    if inst is not None:
        excluded = {rec.created_by_id} if rec.kind == 'prepayment' else ()
        steps.extend(
            approval_flows.to_progress_steps(inst, people, project=rec.entry.project, exclude_user_ids=excluded)
        )
        if rec.status == 'void':
            steps.append(
                _step(
                    '已作废',
                    'no',
                    [rec.updated_by] if rec.updated_by_id else (),
                    rec.updated_at,
                    rec.void_reason or rec.reason,
                    role_hint='操作人',
                )
            )
        return steps
    if rec.status == 'pm_review':
        steps.append(_step('采购经理复核', 'now', pms, role_hint='采购经理'))
    elif rec.status == 'void' and not rec.pm_reviewed_by_id:
        steps.append(
            _step(
                '采购经理复核',
                'no',
                [rec.updated_by] if rec.updated_by_id else (),
                rec.updated_at,
                rec.void_reason or rec.reason,
                role_hint='采购经理',
            )
        )
    else:
        steps.append(
            _step(
                '采购经理复核',
                'done',
                [rec.pm_reviewed_by] if rec.pm_reviewed_by_id else (),
                rec.pm_reviewed_at or rec.created_at,
                rec.pm_review_note,
                role_hint='采购经理',
            )
        )
    if not (rec.status == 'void' and not rec.pm_reviewed_by_id):
        if rec.kind == 'prepayment':
            label, hint = '经理核准', '项目/总经理'
            final_actors = people.matching(
                lambda person, rec=rec: (
                    person.pk != rec.created_by_id
                    and project_allowed(person, rec.entry.project, BUSINESS_MANAGERS, stock_pool=True)
                )
            )
        else:
            label, hint = '财务确认', '财务'
            final_actors = finances
        if rec.status == 'pm_review':
            steps.append(_step(label, 'todo', final_actors, role_hint=hint, hide_who=True))
        elif rec.status == 'draft':
            steps.append(_step(label, 'now', final_actors, role_hint=hint))
        elif rec.status == 'confirmed':
            steps.append(
                _step(
                    label,
                    'done',
                    [rec.confirmed_by] if rec.confirmed_by_id else (),
                    rec.confirmed_at,
                    role_hint=hint,
                )
            )
        else:
            steps.append(
                _step(
                    label,
                    'no',
                    [rec.updated_by] if rec.updated_by_id else (),
                    rec.updated_at,
                    rec.void_reason or rec.reason,
                    role_hint=hint,
                )
            )
    return steps


def _claim_record_steps(claim, people):
    finances = people.finance_list()
    reviewers = people.matching(lambda person, claim=claim: can_approve_claim(person, claim))
    if claim.status == ExpenseClaim.Status.DRAFT:
        return [
            _step('提交', 'now', [claim.applicant], claim.created_at, role_hint='报销人'),
            _step('审核', 'todo', reviewers, role_hint='审核人', hide_who=True),
            _step('财务付款', 'todo', finances, role_hint='财务', hide_who=True),
        ]
    if claim.status == ExpenseClaim.Status.CANCELLED:
        return [
            _step('提交', 'done', [claim.applicant], claim.created_at, role_hint='报销人'),
            _step('已取消', 'no', [claim.updated_by or claim.applicant], claim.updated_at, role_hint='操作人'),
        ]
    steps = [_step('提交', 'done', [claim.applicant], claim.created_at, role_hint='报销人')]
    inst = approval_flows.latest_instance(f'expenseclaim:{claim.pk}')
    if inst is not None:
        steps.extend(
            approval_flows.to_progress_steps(inst, people, project=claim.project, exclude_user_ids={claim.applicant_id})
        )
        latest = max(claim.boss_approvals.all(), key=lambda row: row.pk, default=None)
        waiting = inst.status == 'pending'
        if latest is not None and latest.status != Status.VOID:
            steps.append(_decision(latest, people))
            waiting = waiting or latest.status == Status.PENDING
        if claim.status != ExpenseClaim.Status.REJECTED:
            paid = claim.status == ExpenseClaim.Status.PAID
            actors = [claim.paid_by] if paid and claim.paid_by_id else ([] if paid else finances)
            steps.append(
                _step(
                    '财务付款',
                    'done' if paid else 'todo' if waiting else 'now',
                    actors,
                    claim.paid_at if paid else None,
                    claim.finance_note if paid else '',
                    role_hint='财务',
                    hide_who=paid or waiting,
                )
            )
        return steps
    if claim.status == ExpenseClaim.Status.SUBMITTED:
        steps += [
            _step('审核', 'now', reviewers, role_hint='审核人'),
            _step('财务付款', 'todo', finances, role_hint='财务', hide_who=True),
        ]
        return steps
    latest = max(claim.boss_approvals.all(), key=lambda row: row.pk, default=None)
    refused = latest is not None and latest.status == Status.REJECTED
    if claim.status == ExpenseClaim.Status.REJECTED and not refused:
        steps.append(_step('审核', 'no', [claim.approver], claim.approved_at, claim.approval_note, role_hint='审核人'))
    else:
        steps.append(
            _step('审核', 'done', [claim.approver], claim.approved_at, claim.approval_note, role_hint='审核人')
        )
    waiting = False
    if latest is not None and latest.status != Status.VOID:
        steps.append(_decision(latest, people))
        waiting = latest.status == Status.PENDING
    if claim.status != ExpenseClaim.Status.REJECTED:
        paid = claim.status == ExpenseClaim.Status.PAID
        actors = [claim.paid_by] if paid and claim.paid_by_id else ([] if paid else finances)
        steps.append(
            _step(
                '财务付款',
                'done' if paid else 'todo' if waiting else 'now',
                actors,
                claim.paid_at if paid else None,
                claim.finance_note if paid else '',
                role_hint='财务',
                hide_who=paid or waiting,
            )
        )
    return steps


def _hr_record_steps(req, _people):
    if req.status == HRRequest.Status.DRAFT:
        return [
            _step('提交', 'now', [req.applicant], req.created_at, role_hint='申请人'),
            _step('审批', 'todo', [req.approver] if req.approver_id else (), role_hint='审批人', hide_who=True),
        ]
    if req.status == HRRequest.Status.CANCELLED:
        return [
            _step('提交', 'done', [req.applicant], req.submitted_at or req.created_at, role_hint='申请人'),
            _step('已取消', 'no', [req.updated_by or req.applicant], req.updated_at, role_hint='操作人'),
        ]
    steps = [_step('提交', 'done', [req.applicant], req.submitted_at or req.created_at, role_hint='申请人')]
    if req.status == HRRequest.Status.PENDING:
        steps.append(_step('审批', 'now', [req.approver] if req.approver_id else (), role_hint='审批人'))
    else:
        state = 'done' if req.status == HRRequest.Status.APPROVED else 'no'
        actor = req.decided_by or req.approver
        steps.append(
            _step(
                '审批',
                state,
                [actor] if actor else (),
                req.decided_at,
                req.decision_note,
                role_hint='审批人',
            )
        )
    return steps


def _logistics_record_steps(rec, people):
    pms = people.pm_list()
    finances = people.finance_list()
    steps = [_step('采购登记', 'done', [rec.created_by], rec.created_at, role_hint='采购')]
    inst = approval_flows.latest_instance(f'logisticsexpense:{rec.pk}')
    if inst is not None and rec.status != LogisticsExpense.Status.CANCELLED:
        steps.extend(approval_flows.to_progress_steps(inst, people, project=rec.project))
        if rec.status == LogisticsExpense.Status.PM_REVIEW:
            steps.append(_step('财务付款', 'todo', finances, role_hint='财务', hide_who=True))
        elif rec.status == LogisticsExpense.Status.APPROVED:
            steps.append(_step('财务付款', 'now', finances, role_hint='财务'))
        elif rec.status == LogisticsExpense.Status.PAID:
            steps.append(
                _step(
                    '财务付款',
                    'done',
                    [rec.paid_by] if rec.paid_by_id else (),
                    rec.paid_at,
                    rec.pay_note,
                    role_hint='财务',
                )
            )
        return steps
    if rec.status == LogisticsExpense.Status.CANCELLED:
        if rec.reviewed_by_id:
            steps.append(
                _step('采购经理复核', 'done', [rec.reviewed_by], rec.reviewed_at, rec.review_note, role_hint='采购经理')
            )
        steps.append(
            _step(
                '已作废',
                'no',
                [rec.updated_by] if rec.updated_by_id else (),
                rec.updated_at,
                rec.cancel_reason,
                role_hint='操作人',
            )
        )
        return steps
    if rec.status == LogisticsExpense.Status.PM_REVIEW:
        steps.append(_step('采购经理复核', 'now', pms, role_hint='采购经理'))
        steps.append(_step('财务付款', 'todo', finances, role_hint='财务', hide_who=True))
    elif rec.status == LogisticsExpense.Status.REJECTED:
        steps.append(
            _step(
                '采购经理复核',
                'no',
                [rec.reviewed_by] if rec.reviewed_by_id else (),
                rec.reviewed_at,
                rec.review_note,
                role_hint='采购经理',
            )
        )
    else:
        steps.append(
            _step(
                '采购经理复核',
                'done',
                [rec.reviewed_by] if rec.reviewed_by_id else (),
                rec.reviewed_at or rec.created_at,
                rec.review_note,
                role_hint='采购经理',
            )
        )
        if rec.status == LogisticsExpense.Status.PAID:
            steps.append(
                _step(
                    '财务付款',
                    'done',
                    [rec.paid_by] if rec.paid_by_id else (),
                    rec.paid_at,
                    rec.pay_note,
                    role_hint='财务',
                )
            )
        else:
            steps.append(_step('财务付款', 'now', finances, role_hint='财务'))
    return steps


def _sale_record_steps(sale, people):
    steps = [_step('销售立项', 'done', [sale.created_by or sale.manager], sale.created_at, role_hint='销售')]
    latest = (
        BossApproval.objects.filter(sale=sale)
        .exclude(status=Status.VOID)
        .select_related('created_by', 'decided_by')
        .order_by('-pk')
        .first()
    )
    waiting_boss = False
    if latest is not None:
        steps.append(_decision(latest, people))
        waiting_boss = latest.status == Status.PENDING
    if sale.status == 'cancelled':
        steps.append(_step('已取消', 'no', [sale.updated_by or sale.manager], sale.updated_at, role_hint='销售'))
    elif sale.status == 'signed':
        steps.append(_step('签约执行', 'done', [sale.manager], sale.updated_at, role_hint='销售经理'))
    elif sale.status == 'quoted' and not waiting_boss:
        steps.append(_step('签约执行', 'now', [sale.manager], role_hint='销售经理'))
    else:
        steps.append(_step('签约执行', 'todo', [sale.manager], role_hint='销售经理', hide_who=True))
    return steps


def for_record(request, resource_value):
    """单张单据的实时审批流：严格复用 business.api.resources 的详情读取范围，绝不越权泄露。"""
    from apps.core.views import resource_key

    from ..api.resources import RESOURCES, reader_request, resource_object

    parsed = resource_key(resource_value)
    if not parsed:
        raise ValidationError({'resource': '请提供有效的对象标识（例如 purchaseorder:12）。'})
    model_name, pk = parsed
    read_req = reader_request(request.user)
    obj = resource_object(read_req, model_name, pk)
    if obj is None:
        raise PermissionDenied('无权查看该单据。')
    money_visible = bool(RESOURCES[model_name].money(read_req, obj))
    user = request.user
    people = _People()
    canonical = f'{model_name}:{pk}'
    if model_name == 'purchaseorder':
        order = (
            PurchaseOrder.objects.select_related('supplier', 'project', 'created_by', 'updated_by', 'first_approved_by')
            .prefetch_related('lines', 'project__members')
            .get(pk=obj.pk)
        )
        amount, steps = _purchase_record_steps(order, people)
        return {
            'resource': canonical,
            'has_flow': True,
            **_pack(
                user,
                f'purchase:{order.pk}',
                '采购',
                f'{order.original_po or order.code} {order.supplier.name}',
                f'{amount:.2f}' if money_visible else '',
                '',
                steps,
            ),
        }
    if model_name == 'reconciliation':
        rec = (
            Reconciliation.objects.select_related(
                'entry__project',
                'entry__purchase__supplier',
                'created_by',
                'pm_reviewed_by',
                'confirmed_by',
                'updated_by',
            )
            .prefetch_related('entry__project__members')
            .get(pk=obj.pk)
        )
        steps = _reconciliation_record_steps(rec, people)
        kind_label = (
            '预付款核准' if rec.kind == 'prepayment' else ('供应商对账' if rec.entry.purchase_id else '客户对账')
        )
        return {
            'resource': canonical,
            'has_flow': True,
            **_pack(user, f'reconciliation:{rec.pk}', kind_label, rec.code, f'{rec.approved_amount:.2f}', '', steps),
        }
    if model_name == 'expenseclaim':
        claim = (
            ExpenseClaim.objects.select_related('applicant', 'approver', 'paid_by', 'project', 'updated_by')
            .prefetch_related('boss_approvals__decided_by', 'project__members')
            .get(pk=obj.pk)
        )
        steps = _claim_record_steps(claim, people)
        return {
            'resource': canonical,
            'has_flow': True,
            **_pack(user, f'claim:{claim.pk}', '报销', f'{claim.code} {claim.title}', f'{claim.amount:.2f}', '', steps),
        }
    if model_name == 'hrrequest':
        req = HRRequest.objects.select_related('applicant', 'approver', 'decided_by', 'updated_by').get(pk=obj.pk)
        steps = _hr_record_steps(req, people)
        return {
            'resource': canonical,
            'has_flow': True,
            **_pack(user, f'hr:{req.pk}', req.get_category_display(), req.code, '', '', steps),
        }
    if model_name == 'logisticsexpense':
        rec = LogisticsExpense.objects.select_related(
            'project', 'created_by', 'reviewed_by', 'paid_by', 'updated_by'
        ).get(pk=obj.pk)
        steps = _logistics_record_steps(rec, people)
        return {
            'resource': canonical,
            'has_flow': True,
            **_pack(
                user,
                f'logistics:{rec.pk}',
                rec.get_kind_display(),
                f'{rec.carrier} · {rec.description}',
                f'{rec.amount:.2f}',
                '',
                steps,
            ),
        }
    if model_name == 'salesorder':
        sale = SalesOrder.objects.select_related('customer', 'manager', 'created_by', 'updated_by').get(pk=obj.pk)
        steps = _sale_record_steps(sale, people)
        return {
            'resource': canonical,
            'has_flow': True,
            **_pack(user, f'sale:{sale.pk}', '销售', f'{sale.code} {sale.name}', '', '', steps),
        }
    if model_name == 'hrpayrollperiod':
        period = HRPayrollPeriod.objects.select_related(
            'submitted_by', 'finance_confirmed_by', 'approved_by', 'rejected_by'
        ).get(pk=obj.pk)
        inst = approval_flows.latest_instance(f'hrpayrollperiod:{period.pk}')
        steps = [
            _step(
                '人事提交',
                'done' if period.submitted_by_id else 'now',
                [period.submitted_by] if period.submitted_by_id else (),
                period.submitted_at or period.created_at,
                role_hint='人事行政',
            )
        ]
        if inst is not None:
            steps.extend(
                approval_flows.to_progress_steps(
                    inst,
                    people,
                    exclude_user_ids={period.submitted_by_id} if period.submitted_by_id else (),
                )
            )
        else:
            finances = people.finance_list()
            bosses = people.boss_list()
            if period.status == HRPayrollPeriod.Status.DRAFT:
                steps.append(_step('财务复核', 'todo', finances, role_hint='财务', hide_who=True))
                steps.append(_step('总经理批准发放', 'todo', bosses, role_hint='总经理', hide_who=True))
            elif period.status == HRPayrollPeriod.Status.FINANCE_REVIEW:
                steps.append(_step('财务复核', 'now', finances, role_hint='财务'))
                steps.append(_step('总经理批准发放', 'todo', bosses, role_hint='总经理', hide_who=True))
            elif period.status == HRPayrollPeriod.Status.PENDING_APPROVAL:
                steps.append(
                    _step(
                        '财务复核',
                        'done',
                        [period.finance_confirmed_by] if period.finance_confirmed_by_id else (),
                        period.finance_confirmed_at,
                        period.finance_note,
                        role_hint='财务',
                    )
                )
                steps.append(_step('总经理批准发放', 'now', bosses, role_hint='总经理'))
            else:
                steps.append(
                    _step(
                        '财务复核',
                        'done',
                        [period.finance_confirmed_by] if period.finance_confirmed_by_id else (),
                        period.finance_confirmed_at,
                        period.finance_note,
                        role_hint='财务',
                    )
                )
                steps.append(
                    _step(
                        '总经理批准发放',
                        'done',
                        [period.approved_by] if period.approved_by_id else (),
                        period.approved_at,
                        period.approval_note,
                        role_hint='总经理',
                    )
                )
        return {
            'resource': canonical,
            'has_flow': True,
            **_pack(
                user,
                f'payroll:{period.pk}',
                period.get_run_type_display(),
                f'{period.month} {period.get_run_type_display()}',
                '',
                '',
                steps,
            ),
        }
    return {'resource': canonical, 'has_flow': False, 'steps': []}


def mine(user):
    people = _People()
    rows = [
        *_purchases(user, people),
        *_reconciliations(user, people),
        *_monthly_statements(user, people),
        *_logistics(user, people),
        *_claims(user, people),
        *_others(user, people),
        *_hr_requests(user, people),
    ]
    # 待我处理的排最前，其次其他还在等的，办完和没通过的排最后。
    rows.sort(
        key=lambda row: (
            not row['waiting_on_me'],
            not any(step['state'] == 'now' for step in row['steps']),
        )
    )
    return {'results': rows}
