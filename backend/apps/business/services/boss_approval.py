"""总经理审批：超过设定金额的采购和付款、低毛利或大额签约、有逾期款时发货，由总经理点头后才能办。

- 采购沿用原有两级审批：经理批过的转给总经理；总经理也可以直接批，或本来就是总经理自己提交的，不再批第二次。
- 付款按款项算「累计可以付到多少」：总经理批过的采购单，付款不超过批准金额的不用再批；其余先批后付。
- 银行、票据里已经付出去的钱照常入账，没批过的事后提交总经理补批。
- 同一供应商几天内的几张采购单合起来判断，拆小了也要批。
- 签约看报价和毛利；没有填成本测算的，启用毛利线后同样要批，免得不填就绕过去。
- 管理员可以代批，必须写原因。没有启用（金额留空）时全部照旧。
"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import F, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core import wecom
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import BUSINESS_FINANCE, BUSINESS_MANAGERS, has_role, require_project, require_role

from ..models import (
    BossApproval,
    BossApprovalLine,
    CompanyExpense,
    Entry,
    ExpenseClaim,
    Project,
    PurchaseOrder,
    Reconciliation,
    SalesOrder,
)
from .common import ZERO, audit, fields, identity, number, rounded, save, text
from .procurement_rules import CHANGE_SWITCHES, rules

BOSS = frozenset({'general_manager'})
DECIDERS = BOSS
READERS = BOSS | BUSINESS_FINANCE
MANAGERS = BUSINESS_MANAGERS
FINANCE = BUSINESS_FINANCE
Status, Kind = BossApproval.Status, BossApproval.Kind
LINK = '/finance?section=approvals'
SWITCHES = (
    'boss_purchase_amount', 'boss_payment_amount', 'boss_sale_amount', 'boss_sale_margin', 'boss_overdue_ship',
    *CHANGE_SWITCHES,
)  # fmt: skip
APPROVED_OPERATIONS = ('purchase.approve', 'purchase.approve_first', 'purchase.amend', 'purchase.revision_confirm')
PROXY_REASON = '该事项须由总经理本人审批，管理员不具备代批权限。'


def is_boss(user):
    return has_role(user, BOSS)


def has_boss():
    return any(is_boss(person) for person in get_user_model().objects.filter(is_active=True))


def exceeded(rule, amount):
    """金额超过设定值时返回设定值，否则 None；正好等于不算超过。"""
    line = rules()[rule]
    if line in (None, ''):
        return None
    line = Decimal(str(line))
    return line if amount > line else None


def in_force(when):
    """启用以前发生的不追溯。"""
    since = rules()['boss_payment_since']
    return bool(since) and when >= parse_date(since)


def _bosses(ids):
    return {user.pk for user in get_user_model().objects.filter(pk__in={pk for pk in ids if pk}) if is_boss(user)}


def tell_boss(title, description):
    _tell(title, description, '/settings?section=rules')


def _tell(title, description, link, *, exclude=(), in_chat=False):
    """通知总经理。"""
    users = wecom.users_with_roles(BOSS, exclude_ids=exclude)
    wecom.notify_on_commit(users, title, description, link, in_chat=in_chat)


# ---- 采购 ----


def _since_submit(purchase):
    """最近一次提交起的审批记录；退回重提以后，以前批过的不算数。"""
    logs = AuditLog.objects.filter(resource=f'purchaseorder:{purchase.pk}')
    submitted = logs.filter(operation='purchase.submit').order_by('-id').first()
    return submitted, logs.filter(id__gt=submitted.pk) if submitted else logs


def purchase_consent(purchase):
    """总经理是否已经点头：本单就是总经理提交的，或一级审批人是总经理。"""
    submitted, _ = _since_submit(purchase)
    return bool(_bosses({purchase.first_approved_by_id, submitted.actor_id if submitted else None}))


def nearby(purchase):
    """同一供应商前后几天内、总经理没有批过的其他小单：[(编号, 金额)]。

    本身就超过金额线的单会单独送总经理，不是拆单，不计入合计，免得连带几百元的小单也要批。
    """
    days = int(rules()['boss_purchase_days'] or 0)
    if not days or rules()['boss_purchase_amount'] in (None, ''):
        return []
    from .supply import total

    span = timedelta(days=days)
    others = (
        PurchaseOrder.objects.filter(
            supplier_id=purchase.supplier_id,
            status__in=['submitted', 'approved', 'partial', 'received'],
            created_at__range=(purchase.created_at - span, purchase.created_at + span),
        )
        .exclude(pk=purchase.pk)
        .prefetch_related('lines')
        .order_by('pk')
    )
    small = [(order, total(order)) for order in others]
    return [
        (order.original_po or order.code, amount)
        for order, amount in small
        if exceeded('boss_purchase_amount', amount) is None and not approved_amount(order)
    ]


def purchase_line(purchase, amount):
    """本单还要总经理批时返回金额线，否则 None；本单不超、加上同一供应商近期的单超过，也要批。"""
    if rules()['boss_purchase_amount'] in (None, ''):
        return None
    line = exceeded('boss_purchase_amount', amount)
    if line is None:
        line = exceeded('boss_purchase_amount', amount + sum((value for _, value in nearby(purchase)), ZERO))
    return None if line is None or purchase_consent(purchase) else line


def purchase_reason(purchase, amount, line):
    """给审批人看的说明：是本单超过，还是合起来超过。"""
    if amount > line:
        return f'本单 {amount:,.2f} 元，超过总经理审批金额 {line:,.2f} 元'
    others = nearby(purchase)
    whole = amount + sum((value for _, value in others), ZERO)
    codes = '、'.join(code for code, _ in others[:5]) + (' 等' if len(others) > 5 else '')
    return f'本单 {amount:,.2f} 元，和同一供应商近期的 {codes} 合计 {whole:,.2f} 元，超过总经理审批金额 {line:,.2f} 元'


def stand_in(user, reason):
    """仅总经理本人可以代表总经理批准，管理员不再具备代批权限。"""
    return is_boss(user)


def require_for_increase(user, purchase, amount, reason):
    """已批准的采购单涨价后超过金额线：由总经理办理。返回是否算总经理批准。"""
    line = exceeded('boss_purchase_amount', amount)
    if line is None and rules()['boss_purchase_amount'] not in (None, ''):
        line = exceeded('boss_purchase_amount', amount + sum((value for _, value in nearby(purchase)), ZERO))
    if line is None:
        return is_boss(user)
    if not stand_in(user, reason):
        raise PermissionDenied(
            f'涨价后{purchase_reason(purchase, amount, line)}，须由总经理办理；也可以反审后修改并重新提交审批。'
        )
    return True


def approved_amount(purchase):
    """总经理对这张采购单批准过的最高金额。启用以前由总经理批的同样算数。"""
    _, logs = _since_submit(purchase)
    logs = list(logs.filter(operation__in=APPROVED_OPERATIONS).values_list('operation', 'actor_id', 'detail'))
    bosses, best = _bosses({actor for _, actor, _ in logs}), ZERO
    for operation, actor, detail in logs:
        agreed = detail.get('boss_approved')
        if agreed is None:
            agreed = actor in bosses and (operation != 'purchase.amend' or detail.get('increase'))
        amount = (
            detail.get('amount')
            or (detail.get('after_payable') if operation == 'purchase.amend' else None)
            or (detail.get('budget_check') or {}).get('purchase_amount')
        )
        if operation == 'purchase.revision_confirm':
            # 换版调价的预算核对只含涨价部分，不能当成整单金额。
            amount = detail.get('amount')
        if agreed and amount:
            best = max(best, Decimal(str(amount)))
    return best


# ---- 付款额度 ----


def outgoing(entry, *, refund=False):
    """这笔款项是不是往外付：应付和费用是付款，应收只有退款才是。"""
    return (entry.kind == 'receivable') == refund


def spent(entry):
    """累计已经付出去的钱，冲销的不算。应付款收到的退款不减少已付，免得退回来又能不经审批再付一次。"""
    sign = -1 if entry.kind == 'receivable' else 1
    rows = entry.payments.annotate(original=F('reversal_of__amount'))
    out = Q(reversal_of__isnull=True, amount__gt=0) | Q(original__gt=0)
    if sign < 0:
        out = Q(reversal_of__isnull=True, amount__lt=0) | Q(original__lt=0)
    return sign * (rows.filter(out).aggregate(total=Sum('amount'))['total'] or ZERO)


def allowed(entry, *, pending=False):
    """累计可以付到多少；pending 时把已提交还没批的也算上，用来避免重复提交。"""
    statuses = [Status.APPROVED, Status.PENDING] if pending else [Status.APPROVED]
    lines = entry.approval_lines.filter(approval__status__in=statuses).values_list('limit', flat=True)
    best = max(lines, default=ZERO)
    return max(best, approved_amount(entry.purchase)) if entry.purchase_id else best


def missing(parts, *, pending=False):
    """parts：[(款项, 本次付完累计付到多少)]。返回还缺审批的 [(款项, 缺多少, 付到多少)]，不用批时为空。

    按整笔款项的金额判断，把一张单拆成几次付不能绕过；一次付几张小单的按合计判断。
    """
    if rules()['boss_payment_amount'] in (None, ''):
        return []
    found, hit = [], False
    for entry, target in parts:
        size = target if entry.kind == 'receivable' else max(target, entry.amount - entry.credit_amount)
        gap = target - max(allowed(entry, pending=pending), spent(entry))
        if gap <= ZERO:
            continue
        found.append((entry, gap, target))
        refused = entry.approval_lines.filter(approval__status__in=[Status.PENDING, Status.REJECTED]).exists()
        hit = hit or exceeded('boss_payment_amount', size) is not None or (refused and not pending)
    if not hit and exceeded('boss_payment_amount', sum((gap for _, gap, _ in found), ZERO)) is None:
        return []
    return found


def why_not(found):
    """给财务看的说明：批到哪一步、下一步做什么。"""
    total = sum((gap for _, gap, _ in found), ZERO)
    latest = (
        BossApproval.objects.filter(
            lines__entry__in=[entry for entry, _, _ in found], status__in=[Status.PENDING, Status.REJECTED]
        )
        .order_by('-pk')
        .first()
    )
    if latest and latest.status == Status.PENDING:
        return f'这次付款有 {total:,.2f} 元还在等总经理审批（{latest.title}），批准后再付。'
    if latest:
        return f'总经理没有批准这次付款：{latest.note}。处理后请到「收付款 → 总经理审批」重新提交。'
    return f'这次付款有 {total:,.2f} 元需要总经理先审批，请到「收付款 → 总经理审批」点“补提审批”。'


def require_payment(user, parts):
    """手工登记付款前调用；总经理本人登记的视为已同意。"""
    if is_boss(user):
        return
    found = missing(parts)
    if found:
        raise Conflict(why_not(found))


def request_payment(user, parts, title='', *, notify=True):
    """缺审批的部分提交总经理；已经提交过的不重复提交。总经理自己办的直接记为已批准。"""
    found = missing(parts, pending=True)
    return _submit(user, found, title, notify=notify) if found else None


def _submit(user, found, title='', *, notify=True):
    first = found[0][0]
    if first.kind == 'receivable':
        kind, payee = Kind.REFUND, first.project.customer_name
    elif first.purchase_id:
        kind, payee = Kind.SUPPLIER, first.purchase.supplier.name
    else:
        kind, payee = Kind.PROJECT, ''
    more = f' 等 {len(found)} 笔' if len(found) > 1 else ''
    approval = _create(
        user,
        kind=kind,
        title=(title or f'{first.title}{more}')[:200],
        payee=payee[:150],
        amount=sum((gap for _, gap, _ in found), ZERO),
        notify=notify,
    )
    for entry, gap, target in found:
        save(BossApprovalLine(approval=approval, entry=entry, amount=gap, limit=target), user)
    return approval


def _create(user, *, notify=True, **values):
    approval = BossApproval(**values)
    if is_boss(user) and approval.kind != Kind.CHANGE:
        approval.status, approval.note = Status.APPROVED, '总经理本人办理'
        approval.decided_by, approval.decided_at = user, timezone.now()
    save(approval, user)
    from . import approval_flows

    inst = None
    if approval.status == Status.PENDING:
        inst = approval_flows.start(
            user,
            'boss_approval',
            f'bossapproval:{approval.pk}',
            amount=approval.amount,
            project=approval.project,
            exclude_user_ids={user.pk} if approval.kind == Kind.CHANGE else (),
        )
    audit(
        user, 'boss_approval.request', approval, amount=str(approval.amount), title=approval.title,
        status=approval.status,
    )  # fmt: skip
    if notify and approval.status == Status.PENDING:
        change = approval.kind == Kind.CHANGE
        title_msg = (
            '重要改动待审批'
            if change
            else f'{"待审批" if approval.kind in DEALS else "付款待审批"}：{approval.amount:,.2f} 元'
        )
        body_msg = (
            f'{approval.get_kind_display()}：{approval.title}\n{approval.detail or "收款方：" + (approval.payee or "未填")}\n'
            f'提交人：{user.display_name or user.username}'
        )
        if inst is not None:
            targets = [
                u.pk
                for u in approval_flows.current_step_users(
                    inst, project=approval.project, exclude_user_ids={user.pk} if change else ()
                )
            ]
            wecom.notify_on_commit(targets, title_msg, body_msg, LINK, in_chat=True)
        else:
            _tell(title_msg, body_msg, LINK, in_chat=True)
    return approval


# ---- 接到各个付款环节 ----


def statement_part(statement):
    """对账单确认后最多可以付到多少；收款类对账不涉及付款。"""
    entry = statement.entry
    if not outgoing(entry, refund=statement.kind == 'refund'):
        return None
    paid = sum((abs(row.amount) for row in statement.payments.all() if row.reversal_of_id is None), ZERO)
    left = statement.approved_amount - paid
    return (entry, spent(entry) + left) if left > ZERO else None


def statements_confirmed(user, statements, title=''):
    parts = [part for part in map(statement_part, statements) if part]
    return request_payment(user, parts, title) if parts else None


def entry_closed(user, entry, reason):
    """款项对账作废或费用取消：没批的先撤下，同一张审批里的其他款项重新提交。"""
    approvals = BossApproval.objects.select_for_update().filter(
        pk__in=entry.approval_lines.values('approval'), status=Status.PENDING
    )
    for approval in approvals:
        others = [
            (line.entry, line.limit) for line in approval.lines.exclude(entry=entry).select_related('entry__purchase')
        ]
        _void(user, approval, reason)
        if others:
            request_payment(user, others, approval.title)


def paid_already(user, entry, date):
    """银行或票据里已经付出去的钱：照常入账，没批过的部分提交总经理补批。"""
    if not in_force(date) or is_boss(user):
        return
    total, limit = spent(entry), allowed(entry, pending=True)
    size = total if entry.kind == 'receivable' else max(total, entry.amount - entry.credit_amount)
    if total > limit and exceeded('boss_payment_amount', size) is not None:
        _submit(user, [(entry, total - limit, total)], f'已付款，待补批：{entry.title}')


def _void(user, approval, reason):
    from . import approval_flows

    approval.status = Status.VOID
    approval.note = (f'{approval.note}；{reason}' if approval.note else reason)[:500]
    save(approval, user)
    approval_flows.close(user, f'bossapproval:{approval.pk}', status='cancelled', note=reason)
    audit(user, 'boss_approval.void', approval, reason=reason)


def _claim_exempt(claim):
    """总经理自己的报销，或经总经理审核通过的，不用再批。"""
    return bool(_bosses({claim.applicant_id, claim.approver_id}))


def claim_approved(user, claim):
    """报销审核通过以后：超过金额的转总经理。"""
    if exceeded('boss_payment_amount', claim.amount) is None or _claim_exempt(claim):
        return None
    if claim.boss_approvals.filter(status__in=[Status.PENDING, Status.APPROVED]).exists():
        return None
    name = claim.applicant.display_name or claim.applicant.username
    return _create(
        user, kind=Kind.CLAIM, title=f'{claim.code} {claim.title}'[:200], payee=name[:150], amount=claim.amount, claim=claim
    )  # fmt: skip


def require_claim(user, claim):
    if exceeded('boss_payment_amount', claim.amount) is None or is_boss(user) or _claim_exempt(claim):
        return
    if claim.boss_approvals.filter(status=Status.APPROVED, amount__gte=claim.amount).exists():
        return
    if claim.boss_approvals.filter(status=Status.PENDING).exists():
        raise Conflict('这张报销单还在等总经理审批，批准后再核付。')
    raise Conflict('这张报销单需要总经理先审批，请到「收付款 → 总经理审批」点“补提审批”。')


def expense_created(user, expense):
    """公司日常费用登记以后：超过金额的转总经理；以前月份的补录不追溯。"""
    if exceeded('boss_payment_amount', expense.amount) is None or not in_force(expense.date):
        return None
    return _create(
        user, kind=Kind.COMPANY, title=expense.title[:200], payee=expense.payee, amount=expense.amount, company_expense=expense
    )  # fmt: skip


def approval_label(target):
    """报销和费用列表上显示的审批状态；不需要总经理批的为空。"""
    latest = target.boss_approvals.exclude(status=Status.VOID).order_by('-pk').first()
    return '' if latest is None else '总经理已批准' if latest.status == Status.APPROVED else latest.get_status_display()


def target_closed(user, target, reason):
    """报销退回或费用取消：对应的审批一并失效，改完重新批。"""
    for approval in target.boss_approvals.select_for_update().filter(status__in=[Status.PENDING, Status.APPROVED]):
        _void(user, approval, reason)


# ---- 其他支出：员工借款、押金、备用金等 ----


def request_other(actor, key, data):
    """借款、押金等不挂项目和费用的支出：财务先提交，总经理批准后再转账。"""

    def execute(user):
        fields(data, {'kind', 'title', 'payee', 'amount', 'reason'})
        amount = number(data.get('amount'), 'amount', positive=True)
        approval = _create(
            user,
            kind=Kind.OTHER,
            title=text(data, 'title', maximum=200),
            payee=text(data, 'payee', maximum=150),
            amount=amount,
            detail=text(data, 'reason', default='', maximum=500),
        )
        return {'id': approval.pk}

    return perform(
        actor=actor,
        key=key,
        operation='boss_approval.request_other',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def other_paid(user, match, bank):
    """银行流水按“其他往来”核销后：先批过的（收款方和金额相同）自动对上，没批过的送总经理补批。"""
    if bank.amount > ZERO or exceeded('boss_payment_amount', match.amount) is None or not in_force(bank.date):
        return
    ready = BossApproval.objects.select_for_update().filter(
        kind=Kind.OTHER, status__in=[Status.APPROVED, Status.PENDING], bank_match__isnull=True, amount=match.amount
    )
    found = ready.filter(payee=bank.counterparty.strip()).order_by('pk').first()
    if found:
        found.bank_match = match
        save(found, user)
        audit(user, 'boss_approval.paid', found, bank_match=match.pk)
        return
    label = match.get_non_operating_kind_display()
    _create(
        user,
        kind=Kind.OTHER,
        title=f'已付款，待补批：{label}'[:200],
        payee=bank.counterparty[:150],
        amount=match.amount,
        detail=match.reason[:500],
        bank_match=match,
    )


def other_unmatched(user, match):
    """撤销核销：先批后付的放回去等重新核销，事后补批的一并撤下。"""
    for approval in match.boss_approvals.select_for_update().exclude(status=Status.VOID):
        if approval.title.startswith('已付款，待补批'):
            _void(user, approval, '银行核销已撤销')
        else:
            approval.bank_match = None
            save(approval, user)


# ---- 签约 ----


def sale_reasons(sale):
    """这张报价签约前为什么要总经理批；不用批时为空。"""
    from .sales import estimate_total

    found = []
    line = exceeded('boss_sale_amount', sale.quote_amount)
    if line is not None:
        found.append(f'合同额 {sale.quote_amount:,.2f} 元，超过 {line:,.2f} 元')
    lowest = rules()['boss_sale_margin']
    if lowest not in (None, '') and sale.quote_amount > ZERO:
        cost = estimate_total(sale)
        if cost is None:
            found.append('没有填成本测算，算不出毛利')
        else:
            margin = rounded((sale.quote_amount - cost) * 100 / sale.quote_amount)
            if margin < Decimal(str(lowest)):
                found.append(f'预计毛利 {margin}%，低于 {lowest}%（报价 {sale.quote_amount:,.2f}，成本 {cost:,.2f}）')
    return found


def sale_quoted(user, sale):
    """报价后：需要总经理批的自动提交；报价和理由都没变的不重复提交。"""
    if not sale_reasons(sale):
        target_closed(user, sale, '报价已修改，不再需要审批')
        return None
    detail = '；'.join(sale_reasons(sale))[:500]
    active = sale.boss_approvals.filter(status__in=[Status.PENDING, Status.APPROVED])
    if active.filter(amount=sale.quote_amount, detail=detail).exists():
        return None
    target_closed(user, sale, '报价已修改')
    return _create(
        user,
        kind=Kind.SALE,
        title=f'{sale.code} {sale.name}'[:200],
        payee=sale.customer.name[:150],
        amount=sale.quote_amount,
        detail=detail,
        sale=sale,
    )


def require_sale_approval(user, sale):
    """签约前：总经理本人签的视为同意；其他人要有与当前报价、测算一致的批准。"""
    reasons = sale_reasons(sale)
    if not reasons or is_boss(user):
        return
    detail = '；'.join(reasons)[:500]
    latest = sale.boss_approvals.exclude(status=Status.VOID).order_by('-pk').first()
    if latest and latest.amount == sale.quote_amount and latest.detail == detail:
        if latest.status == Status.APPROVED:
            return
        if latest.status == Status.PENDING:
            raise Conflict(f'这份报价还在等总经理审批：{detail}。批准后再签约。')
        raise Conflict(f'总经理没有批准这份报价：{latest.note}。请调整后重新报价。')
    raise Conflict(f'签约前需要总经理审批：{detail}。请重新点一次“报价”，系统会自动提交。')


# ---- 有逾期款时发货 ----


def overdue_rows(project):
    from .execution import receivable_rows

    return [row for row in receivable_rows(project) if row['overdue']]


def _release(project, total):
    return project.boss_approvals.filter(kind=Kind.SHIPMENT, used_at__isnull=True, amount__gte=total)


def shipment_state(project):
    """发货前的放行情况：'' 不用批；'needed' 要申请；'pending' 已申请；'approved' 已放行。"""
    rows = overdue_rows(project) if rules()['boss_overdue_ship'] else []
    if not rows:
        return ''
    found = set(_release(project, _total(rows)).values_list('status', flat=True))
    return 'approved' if Status.APPROVED in found else 'pending' if Status.PENDING in found else 'needed'


def _total(rows):
    return sum((Decimal(row['outstanding']) for row in rows), ZERO)


def require_release(user, project):
    """登记发货前调用；放行一次用一次。总经理本人登记的视为已同意。"""
    state = shipment_state(project)
    if not state or is_boss(user):
        return
    if state == 'approved':
        approval = _release(project, _total(overdue_rows(project))).filter(status=Status.APPROVED)
        approval = approval.select_for_update().order_by('pk').first()
        approval.used_at = timezone.now()
        save(approval, user)
        return
    if state == 'pending':
        raise Conflict('客户有逾期款，已申请总经理放行，批准后再登记发货。')
    raise Conflict('客户有逾期款，发货前要总经理放行。请在项目里点“申请放行发货”。')


def ask_release(user, project, reason):
    rows = overdue_rows(project)
    if shipment_state(project) != 'needed':
        raise Conflict('这个项目现在不用申请放行，或已经申请过，请刷新后查看。')
    total = _total(rows)
    return _create(
        user,
        kind=Kind.SHIPMENT,
        title=f'{project.code} {project.name}'[:200],
        payee=project.customer_name[:150],
        amount=total,
        detail=f'逾期 {len(rows)} 笔，共 {total:,.2f} 元。申请原因：{reason}'[:500],
        project=project,
    )


def request_shipment(actor, key, data):
    pk = identity(data.get('project'), 'project')

    def authorize(user):
        require_project(user, get_object_or_404(Project.objects.select_for_update(), pk=pk), MANAGERS)

    def execute(user):
        fields(data, {'kind', 'project', 'reason'})
        return {'id': ask_release(user, Project.objects.get(pk=pk), text(data, 'reason', maximum=300)).pk}

    return perform(
        actor=actor,
        key=key,
        operation='boss_approval.request_shipment',
        payload=data,
        authorize=authorize,
        execute=execute,
    )


def sweep(user):
    """把已经确认、还没付完的款项和已报价的销售单补提审批：启用时和财务点“补提审批”时用。没批准的不自动重提。"""
    created = 0
    quoted = SalesOrder.objects.filter(status='quoted').select_related('customer').order_by('pk')
    for sale in quoted if rules()['boss_sale_amount'] or rules()['boss_sale_margin'] is not None else ():
        if not sale.boss_approvals.filter(status=Status.REJECTED).exists() and sale_reasons(sale):
            created += sale_quoted(user, sale) is not None
    if rules()['boss_payment_amount'] in (None, ''):
        return created
    groups = {}
    refused = BossApprovalLine.objects.filter(approval__status=Status.REJECTED).values('entry')
    statements = (
        Reconciliation.objects.filter(status='confirmed', entry__cancelled=False)
        .exclude(entry__project__status='closed')
        .exclude(entry__in=refused)
        .select_related('entry__purchase__supplier', 'entry__project')
        .prefetch_related('payments')
        .order_by('pk')
    )
    for statement in statements:
        part = statement_part(statement)
        if part and _balance(part[0], statement.kind == 'refund') > ZERO:
            month = statement.settlement_month
            group = (part[0].purchase.supplier_id, month) if month else ('statement', statement.pk)
            groups.setdefault(group, []).append(part)
    for (_, month), parts in groups.items():
        entry = parts[0][0]
        title = f'{entry.purchase.supplier.name} {month} 月结' if isinstance(month, str) else ''
        created += request_payment(user, parts, title) is not None
    costs = (
        Entry.objects.filter(kind='expense', cancelled=False).exclude(project__status='closed').exclude(pk__in=refused)
    )
    for entry in costs.order_by('pk'):
        if _balance(entry, False) > ZERO:
            created += request_payment(user, [(entry, entry.amount - entry.credit_amount)]) is not None
    claims = ExpenseClaim.objects.filter(status='approved').select_related('applicant')
    for claim in claims.order_by('pk'):
        created += claim_approved(user, claim) is not None
    return created


def _balance(entry, refund):
    left = entry.amount - entry.credit_amount - (entry.payments.aggregate(total=Sum('amount'))['total'] or ZERO)
    return -left if refund else left


# ---- 审批和查看 ----


def _name(user):
    return (user.display_name or user.username) if user else ''


def finished(approval):
    """批准以后的事是不是已经办完：付了款、签了约或发了货。"""
    if approval.kind == Kind.SALE:
        return approval.sale.status == 'signed'
    if approval.kind in {Kind.SHIPMENT, Kind.CHANGE}:
        return approval.used_at is not None
    return _paid(approval)


def _paid(approval):
    """批的这些钱是不是已经付出去了。"""
    if approval.kind in NOT_MONEY:
        return False
    if approval.kind == Kind.OTHER:
        return approval.bank_match_id is not None
    if approval.claim_id:
        return approval.claim.status == ExpenseClaim.Status.PAID
    if approval.company_expense_id:
        matched = approval.company_expense.bank_matches.aggregate(total=Sum('amount'))['total'] or ZERO
        return matched >= approval.amount
    return all(spent(line.entry) >= line.limit for line in approval.lines.all())


def row(user, approval, *, flow=None):
    pending = approval.status == Status.PENDING
    data = {
        'id': approval.pk,
        'kind': approval.kind,
        'kind_label': approval.get_kind_display(),
        'title': approval.title,
        'payee': approval.payee,
        'amount': '' if approval.kind == Kind.CHANGE else f'{approval.amount:.2f}',
        'status': approval.status,
        'status_label': approval.get_status_display(),
        'paid': _paid(approval),
        'note': approval.note,
        'requested_by': _name(approval.created_by),
        'requested_at': approval.created_at,
        'decided_by': _name(approval.decided_by),
        'decided_at': approval.decided_at,
        'lines': [
            {
                'entry': line.entry_id,
                'title': line.entry.title,
                'project': f'{line.entry.project.code} {line.entry.project.name}',
                'purchase': line.entry.purchase_id,
                'purchase_code': line.entry.purchase.original_po if line.entry.purchase_id else '',
                'amount': f'{line.amount:.2f}',
            }
            for line in approval.lines.all()
        ],
        'detail': approval.claim.detail if approval.claim_id else approval.company_expense.note if approval.company_expense_id else approval.detail,
        'can_decide': pending and may_decide(user, approval),
        'reason_required': pending and not is_boss(user),
        'can_revoke': approval.status == Status.APPROVED and approval.kind != Kind.CHANGE and has_role(user, DECIDERS) and not finished(approval),
        'can_resubmit': approval.status == Status.REJECTED and approval.kind in ENTRY_KINDS and has_role(user, FINANCE) and _open(approval),
    }  # fmt: skip
    if flow is not None:
        data['approval_flow'] = flow
    return data


ENTRY_KINDS = {Kind.SUPPLIER, Kind.REFUND, Kind.PROJECT}
# 不是付款的审批：签约和放行发货。
DEALS = {Kind.SALE, Kind.SHIPMENT}
NOT_MONEY = DEALS | {Kind.CHANGE}


def may_decide(user, approval):
    from . import approval_flows

    inst = approval_flows.active_instance(f'bossapproval:{approval.pk}')
    if inst is not None and inst.status == 'pending':
        ok, _ = approval_flows.can_approve(
            user,
            inst,
            project=approval.project,
            exclude_user_ids={approval.created_by_id} if approval.kind == Kind.CHANGE else (),
        )
        return ok
    return is_boss(user)


def _open(approval):
    return bool(missing([(line.entry, line.limit) for line in approval.lines.all()], pending=True))


def _rows(queryset):
    return queryset.select_related(
        'created_by', 'decided_by', 'claim', 'company_expense', 'sale__manager', 'project__manager'
    ).prefetch_related('lines__entry__project', 'lines__entry__purchase')


def listed(user, params):
    from . import approval_flows, approval_progress

    allowed = (READERS | MANAGERS | {'purchase_manager'}) if approval_flows.is_configured('boss_approval') else READERS
    require_role(user, allowed)
    status = str(params.get('status') or Status.PENDING)
    approvals = _rows(BossApproval.objects.order_by('-pk'))
    if not has_role(user, DECIDERS):
        # 财务只看钱的审批；非总经理的自定义审批人仅看自己参与的审批。
        if has_role(user, BUSINESS_FINANCE):
            approvals = approvals.filter(~Q(kind=Kind.CHANGE) | Q(created_by=user))
        else:
            from ..models import ApprovalInstance

            inst_rows = ApprovalInstance.objects.filter(flow_key='boss_approval', active=True)
            ids = [
                int(i.resource.split(':', 1)[1])
                for i in inst_rows
                if ':' in i.resource and approval_flows.user_in_instance(user, i)
            ]
            approvals = approvals.filter(pk__in=ids)
    if status != 'all':
        if status not in Status.values:
            raise ValidationError({'status': '请选择有效的审批状态。'})
        approvals = approvals.filter(status=status)
    current = rules()
    people = approval_progress._People()
    items = list(approvals[:200])
    return {
        'line': current['boss_payment_amount'],
        'enabled': any(current[name] not in (None, '', False) for name in SWITCHES),
        'can_sweep': bool(current['boss_payment_amount']) and has_role(user, FINANCE),
        'results': [
            row(user, approval, flow=approval_progress.boss_approval_flow(user, approval, people)) for approval in items
        ],
    }


def waiting(user):
    """等本人审批的总经理/自定义审批事项；纯管理员不再看到或代批审批队列。"""
    from . import approval_flows, approval_progress

    if not is_boss(user) and not approval_flows.is_configured('boss_approval'):
        return []
    people = approval_progress._People()
    rows = []
    for approval in _rows(BossApproval.objects.filter(status=Status.PENDING).order_by('pk')):
        if may_decide(user, approval):
            rows.append(row(user, approval, flow=approval_progress.boss_approval_flow(user, approval, people)))
    return rows


NEXT = {Kind.SALE: '签约', Kind.SHIPMENT: '登记发货'}


def _link(approval):
    if approval.kind == Kind.CHANGE:
        return '/workbench'
    if approval.kind == Kind.SALE:
        return '/sales'
    return f'/projects/{approval.project_id}?tab=deliveries' if approval.kind == Kind.SHIPMENT else LINK


def decide(actor, key, approval_id, name, data):
    pk = identity(approval_id)
    approve = {'approve': True, 'reject': False}[name]

    def execute(user):
        fields(data, {'reason'})
        found = get_object_or_404(BossApproval, pk=pk)
        # 与报销核付、费用取消同一锁序：先锁单据，再锁审批。
        claim = ExpenseClaim.objects.select_for_update().get(pk=found.claim_id) if found.claim_id else None
        expense = (
            CompanyExpense.objects.select_for_update().get(pk=found.company_expense_id)
            if found.company_expense_id
            else None
        )
        approval = BossApproval.objects.select_for_update().get(pk=pk)
        if approval.status != Status.PENDING:
            raise Conflict(f'这项审批{approval.get_status_display()}，请刷新后查看。')
        from . import approval_flows

        inst = approval_flows.active_instance(f'bossapproval:{approval.pk}')
        excluded = {approval.created_by_id} if approval.kind == Kind.CHANGE else ()
        if inst is not None and inst.status == 'pending':
            ok, err = approval_flows.can_approve(user, inst, project=approval.project, exclude_user_ids=excluded)
            if not ok:
                raise PermissionDenied(err)
        elif not may_decide(user, approval):
            raise PermissionDenied('这项改动要总经理本人审批，管理员不能代批自己的申请和管理员操作。')
        reason = text(data, 'reason', default='' if approve else None)
        if inst is not None and inst.status == 'pending':
            if approve:
                all_done, _, nxt, next_user_ids = approval_flows.advance(
                    user, inst, note=reason, project=approval.project, exclude_user_ids=excluded
                )
                if not all_done:
                    approval.note = reason
                    save(approval, user)
                    step_label = nxt['label'] if nxt else '下一级审批'
                    wecom.notify_on_commit(
                        next_user_ids,
                        f'审批单待「{step_label}」：{approval.title}',
                        f'{approval.get_kind_display()}：{approval.title}\n前序审批：{user.display_name or user.username}',
                        LINK,
                        in_chat=True,
                    )
                    audit(user, 'boss_approval.step', approval, next_step=step_label, note=reason)
                    return {'id': approval.pk, 'status': approval.status, 'next_step': step_label}
            else:
                approval_flows.close(user, f'bossapproval:{approval.pk}', status='rejected', note=reason)
        done = False
        if approve and approval.kind == Kind.CHANGE:
            from .change_approval import carry_out, login_reset

            if rules()['boss_admin'] and login_reset(user):
                raise Conflict(
                    '这个账号的密码在 24 小时内被别人重设过，为防冒用，暂时不能批准重要改动，请明天再批。付款等审批不受影响。'
                )

            done = carry_out(approval)
            approval.used_at = timezone.now() if done else None
        approval.status = Status.APPROVED if approve else Status.REJECTED
        approval.note, approval.decided_by, approval.decided_at = reason, user, timezone.now()
        save(approval, user)
        if not approve and claim and claim.status == ExpenseClaim.Status.APPROVED:
            claim.status, claim.approval_note = ExpenseClaim.Status.REJECTED, f'总经理未批准：{reason}'[:500]
            save(claim, user)
            wecom.notify_on_commit(
                [claim.applicant_id], f'报销未批准：{claim.code}', f'事由：{claim.title}\n原因：{reason}', '/hr?section=expenses'
            )  # fmt: skip
        if not approve and expense and not expense.cancelled and not _matched(expense):
            expense.cancelled, expense.cancel_reason = True, f'总经理未批准：{reason}'[:500]
            save(expense, user)
        outcome = f'可以{NEXT.get(approval.kind, "付款")}了。'
        if approve and approval.kind == Kind.CHANGE:
            outcome = '已经按申请办好，不用再操作。' if done else '请在 24 小时内回到原页面再操作一次。'
        if reason:
            outcome = f'{outcome}\n说明：{reason}' if approve else f'原因：{reason}'
        wecom.notify_on_commit(
            (
                {approval.created_by_id}
                if approval.kind in NOT_MONEY
                else {approval.created_by_id, *wecom.users_with_roles({'finance'})}
            )
            - {user.pk, None},
            f'{approval.get_kind_display()}{"已批准" if approve else "未批准"}'
            + ('' if approval.kind == Kind.CHANGE else f'：{approval.amount:,.2f} 元'),
            f'{approval.title}\n{outcome}',
            _link(approval),
        )
        return audit(
            user,
            f'boss_approval.{name}',
            approval,
            amount=str(approval.amount),
            reason=reason,
            admin_exception=not is_boss(user),
        )

    return perform(
        actor=actor,
        key=key,
        operation=f'boss_approval.{name}',
        payload={'id': pk, 'data': data},
        authorize=lambda user: require_role(user, DECIDERS),
        execute=execute,
    )


def revoke(actor, key, approval_id, data):
    """批错了、还没付款、签约或发货的，撤回批准，回到待审批。"""
    pk = identity(approval_id)

    def execute(user):
        fields(data, {'reason'})
        found = get_object_or_404(BossApproval, pk=pk)
        # 与批准、核付同一锁序，避免一边撤回一边付款。
        if found.claim_id:
            ExpenseClaim.objects.select_for_update().get(pk=found.claim_id)
        if found.company_expense_id:
            CompanyExpense.objects.select_for_update().get(pk=found.company_expense_id)
        if found.project_id:
            Project.objects.select_for_update().get(pk=found.project_id)
        if found.sale_id:
            SalesOrder.objects.select_for_update().get(pk=found.sale_id)
        list(Entry.objects.select_for_update(of=('self',)).filter(approval_lines__approval=found).order_by('pk'))
        approval = BossApproval.objects.select_for_update().get(pk=pk)
        if approval.status != Status.APPROVED or approval.kind == Kind.CHANGE:
            raise Conflict('只有已批准的付款、签约和发货放行可以撤回；重要改动已经生效，请直接改回来。')
        if finished(approval):
            raise Conflict('批准后的付款、签约或发货已经办了，请先冲销付款、撤销签约或撤销发货。')
        reason = text(data, 'reason', maximum=400)
        approval.status, approval.note = Status.PENDING, f'撤回批准：{reason}'
        approval.decided_by = approval.decided_at = None
        save(approval, user)
        wecom.notify_on_commit(
            {approval.created_by_id, *(() if approval.kind in NOT_MONEY else wecom.users_with_roles({'finance'}))}
            - {user.pk, None},
            f'{approval.get_kind_display()}已撤回批准：{approval.amount:,.2f} 元',
            f'{approval.title}\n原因：{reason}\n重新批准前请不要办理。',
            _link(approval),
        )
        return audit(user, 'boss_approval.revoke', approval, reason=reason)

    return perform(
        actor=actor,
        key=key,
        operation='boss_approval.revoke',
        payload={'id': pk, 'data': data},
        authorize=lambda user: require_role(user, DECIDERS),
        execute=execute,
    )


def _matched(expense):
    return expense.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists()


def resubmit(actor, key, approval_id, data):
    """没批准的付款，处理好以后由财务说明情况重新提交。"""
    pk = identity(approval_id)

    def execute(user):
        fields(data, {'reason'})
        reason = text(data, 'reason')
        approval = get_object_or_404(BossApproval.objects.select_for_update(), pk=pk)
        if approval.status != Status.REJECTED or approval.kind not in ENTRY_KINDS:
            raise Conflict('只有没批准的货款、退款和项目费用可以重新提交，请刷新后查看。')
        parts = [(line.entry, line.limit) for line in approval.lines.select_related('entry__purchase__supplier')]
        created = request_payment(user, parts, f'{approval.title}（重新提交：{reason}）')
        if created is None:
            raise Conflict('这笔付款已经不需要审批，或已经重新提交过。')
        return {'id': created.pk}

    return perform(
        actor=actor,
        key=key,
        operation='boss_approval.resubmit',
        payload={'id': pk, 'data': data},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def submit_missing(actor, key, data):
    def execute(user):
        fields(data, set())
        return {'created': sweep(user)}

    return perform(
        actor=actor,
        key=key,
        operation='boss_approval.sweep',
        payload=data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def rules_changed(user, before, after):
    """审批规则被放宽或关掉时告诉总经理，免得有人先关掉再办。"""
    names = [LABELS[name] for name in LABELS if before.get(name) != after.get(name)]
    if names and not is_boss(user):
        _tell(
            '审批规则有改动',
            f'{user.display_name or user.username} 改了：{"、".join(names)}。请到「设置 → 审批与管控」核对。',
            '/settings?section=rules',
        )


LABELS = {
    **CHANGE_SWITCHES,
    'boss_purchase_amount': '采购审批金额',
    'boss_purchase_days': '同一供应商合并计算天数',
    'boss_payment_amount': '付款审批金额',
    'boss_sale_amount': '签约审批金额',
    'boss_sale_margin': '签约最低毛利',
    'boss_overdue_ship': '有逾期款时发货要放行',
    'stock_review_amount': '库存差异审核金额',
    'verify_new_accounts': '新供应商账号核实',
}
