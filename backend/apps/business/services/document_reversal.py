"""入库、领料单据的反审与红冲：库存流水不能改、不能删，纠错一律登记反向流水并保留原单。

两种方式由系统按单据情况判定，办理人不选：
- 反审（reverse）：当月、未锁账、没有后续业务的单据。仓管可反审本人经手的单据，采购审批岗位可反审项目范围内的单据；
- 红冲（red）：跨月、已锁账，或已有退料、付款、开票的单据，只归采购审批岗位。反向流水记在办理当天，不动以前月份的账。

领料单按各条流水尚未退回的数量和成本退回原库位；收货按累计收货金额冲回，并把数量还给采购单，可重新收货。
每张领料单、每次收货只能冲回一次，登记为 StockReversal；重新领料的新单用 IssueSlip.replaces 指回原单。
"""

from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.api import Conflict
from apps.core.models import Company
from apps.core.permissions import PURCHASE_APPROVERS, WAREHOUSE, has_role, require_project

from ..models import BOMLine, Entry, IssueSlip, PurchaseWarranty, Stock, StockMove, StockReversal
from .common import (
    RECEIPT_REVERSAL,
    ZERO,
    audit,
    fields,
    identity,
    lock_items,
    lookup,
    move_day,
    project_action,
    rounded,
    save,
    text,
)
from .finance import paid
from .unapprove import PROJECT_STATES, STATUSES, plain, receipts, stock_problems

ONE_CENT = Decimal('0.01')
REVERSE, RED = StockReversal.Mode.REVERSE, StockReversal.Mode.RED
ROLES = WAREHOUSE | PURCHASE_APPROVERS


def period_reason(day):
    """单据日期为何只能红冲；当月且未锁账返回空串。"""
    cutoff = Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()
    if cutoff and day <= cutoff:
        return f'业务已锁账至 {cutoff}'
    today = timezone.localdate()
    return '' if (day.year, day.month) == (today.year, today.month) else '单据不在本月'


def permission_problem(user, mode, owner_id):
    """当前用户能否办理；返回拒绝原因，None 表示可以。"""
    if has_role(user, PURCHASE_APPROVERS):
        return None
    if mode == RED:
        return '红冲须由采购经理、项目经理或管理员办理。'
    if owner_id != user.pk:
        return '仓管只能反审本人经手的单据；他人的单据请交由采购经理、项目经理或管理员办理。'
    return None


# ---- 领料单 ----


def slip_moves(slip):
    """领料流水及其已退数量，按物料、库存行排序（与加锁顺序一致）。"""
    moves = list(
        slip.moves.filter(kind='issue').select_related('stock__item').order_by('stock__item_id', 'stock_id', 'pk')
    )
    returned = dict(
        StockMove.objects.filter(kind='return', source__in=moves)
        .values('source_id')
        .annotate(total=Sum('quantity'))
        .values_list('source_id', 'total')
    )
    return [(move, returned.get(move.pk, ZERO)) for move in moves]


def slip_review(user, slip, moves):
    """返回（方式、改为红冲的原因、不能办理的原因）。"""
    service = slip.task_id is not None and slip.task.kind == 'service'
    reasons = [period_reason(move_day(moves[0][0]) if moves else timezone.localdate(slip.created_at))]
    if any(returned for _, returned in moves):
        reasons.append('已有退料')
    reasons = [reason for reason in reasons if reason]
    mode = RED if reasons else REVERSE
    problems = []
    if StockReversal.objects.filter(slip=slip).exists():
        return mode, reasons, ['这张领料单已经冲回，不能重复办理。']
    if slip.project.status not in PROJECT_STATES | ({'closed'} if service else set()):
        problems.append('项目不在执行中，不能冲回领料单。')
    left = defaultdict(lambda: ZERO)
    for move, returned in moves:
        left[move.stock.item_id] += -move.quantity - returned
    if not any(left.values()):
        problems.append('这张领料单的物料已全部退回，无需冲回。')
    elif not service:
        problems += delivered_problems(slip.project, moves, left)
    denied = permission_problem(user, mode, slip.created_by_id)
    return mode, reasons, problems + ([denied] if denied else [])


def delivered_problems(project, moves, left):
    """已交付设备用掉的领料不能冲回（与退料同一规则）。"""
    from .bom import issued_by_item
    from .execution import delivered_materials

    required = delivered_materials(project)
    if not required:
        return []
    items = {move.stock.item_id: move.stock.item for move, _ in moves}
    tracked = set(BOMLine.objects.filter(project=project, item_id__in=list(items)).values_list('item_id', flat=True))
    if project.is_trade:
        tracked = set(items)
    used = issued_by_item(project, sorted(tracked))
    return [
        f'{items[pk].code} {items[pk].name} 已随设备交付，不能整单冲回；请对未使用的余料办理「退料」。'
        for pk in sorted(tracked)
        if left[pk] and used.get(pk, ZERO) - left[pk] < required.get(pk, ZERO)
    ]


def check_slip(user, slip):
    """冲回前预览：方式、会退回哪些物料、不能办理的原因。只读，提交时在锁内重新校验。"""
    require_project(user, slip.project, ROLES)
    moves = slip_moves(slip)
    mode, reasons, problems = slip_review(user, slip, moves)
    return {
        'allowed': not problems,
        'mode': mode,
        'mode_reasons': reasons,
        'problems': problems,
        'lines': [
            {
                'id': move.pk,
                'item_code': move.stock.item.code,
                'item_name': move.stock.item.name,
                'unit': move.stock.item.unit,
                'location': move.stock.location,
                'quantity': plain(-move.quantity - returned),
            }
            for move, returned in moves
            if -move.quantity > returned
        ],
    }


def require_mode(data, mode):
    """界面确认的是反审、提交时已变成红冲（刚退过料、刚跨月）时，要求重新确认。"""
    if data.get('mode') not in StockReversal.Mode.values:
        raise ValidationError({'mode': '请刷新后重新确认办理方式。'})
    if data['mode'] != mode:
        raise Conflict(f'单据情况已变化，现在只能按「{StockReversal.Mode(mode).label}」办理，请刷新后重新确认。')


def raise_denied(user, mode, owner_id):
    denied = permission_problem(user, mode, owner_id)
    if denied:
        raise PermissionDenied(denied)


def slip_back(user, project, slip, data):
    """在已加锁的项目内整张冲回领料单；撤销供应商直发时也用。"""
    fields(data, {'mode', 'reason'})
    reason = text(data, 'reason', maximum=400)
    slip = IssueSlip.objects.select_related('task', 'project').get(pk=slip.pk, project=project)
    if StockReversal.objects.filter(slip=slip).exists():
        raise Conflict('这张领料单已经冲回，不能重复办理。')
    moves = slip_moves(slip)
    mode, _, problems = slip_review(user, slip, moves)
    raise_denied(user, mode, slip.created_by_id)
    if problems:
        raise Conflict('不能冲回：' + '；'.join(problems))
    require_mode(data, mode)
    lock_items({move.stock.item_id for move, _ in moves})
    stocks = Stock.objects.select_for_update().order_by('pk').in_bulk({move.stock_id for move, _ in moves})
    label = StockReversal.Mode(mode).label
    created = []
    for move, returned in moves:
        qty = -move.quantity - returned
        if not qty:
            continue
        # 已退部分按累计比例计过成本，这里退回余下的全部成本，合计与原领料分毫不差。
        value = -move.value - rounded(-move.value * returned / -move.quantity)
        stock = stocks[move.stock_id]
        stock.quantity += qty
        stock.value += value
        save(stock, user)
        created.append(
            save(
                StockMove(
                    stock=stock,
                    project=project,
                    task=move.task,
                    source=move,
                    kind='return',
                    quantity=qty,
                    value=value,
                    reason=f'{label}领料单 {slip.code}：{reason}',
                ),
                user,
            )
        )
    save(StockReversal(project=project, slip=slip, mode=mode, reason=reason), user)
    result = audit(
        user,
        'stock.reverse_slip',
        slip,
        mode=mode,
        reason=reason,
        slip=slip.code,
        moves=[{'move': m.source_id, 'return': m.pk, 'quantity': str(m.quantity)} for m in created],
    )
    return {**result, 'mode': mode, 'code': slip.code}


def reverse_slip(actor, key, slip_id, data):
    source = lookup(IssueSlip, slip_id)

    def execute(user, project):
        return slip_back(user, project, source, data)

    return project_action(
        actor, key, 'stock.reverse_slip', source.project_id, {'slip': source.pk, 'data': data}, ROLES, execute
    )


def replaced_slip(user, slip_id):
    """重新领料时关联的原单：须已冲回且还没有重开过。"""
    slip = lookup(IssueSlip, slip_id, 'replaces')
    require_project(user, slip.project, WAREHOUSE)
    # 原单可能属于另一个项目（项目填错），不在本次项目锁内，单独锁住防止同时重开两张。
    slip = IssueSlip.objects.select_for_update().get(pk=slip.pk)
    if not StockReversal.objects.filter(slip=slip).exists():
        raise Conflict('原领料单还没有反审或红冲，不能重新领料。')
    if IssueSlip.objects.filter(replaces=slip).exists():
        raise Conflict('原领料单已经重新领料，请查看新单。')
    return slip


# ---- 采购收货 ----


def receipt_day(move):
    return move.received_date or timezone.localdate(move.created_at)


def expected_value(move, line):
    return rounded(move.quantity * line.unit_price)


def receipt_review(user, purchase, moves, all_moves=None):
    """返回（每次收货的方式、原因、不能办理的原因）；moves 为本次要冲回的收货。"""
    entry = Entry.objects.filter(purchase=purchase).first()
    followed = []
    if entry is not None:
        if paid(entry):
            followed.append('本单已有付款')
        if (
            entry.invoices.filter(voided_at__isnull=True).exists()
            or entry.invoice_allocations.filter(invoice__void_reason='').exists()
        ):
            followed.append('本单已登记发票')
    modes = {}
    for move in moves:
        period = period_reason(receipt_day(move))
        reasons = [*([period] if period else []), *followed]
        modes[move.pk] = (RED if reasons else REVERSE, reasons)

    problems = []
    if purchase.project.status not in PROJECT_STATES:
        problems.append('项目不在执行中，不能冲回收货。')
    if purchase.status not in STATUSES:
        problems.append('采购单状态已变化，请刷新后重试。')
    if entry is not None:
        # 预付款核准与收货无关；结算对账单按收货金额核定，先作废才能改收货。
        statements = list(
            entry.reconciliations.filter(kind='settlement')
            .exclude(status='void')
            .order_by('pk')
            .values_list('code', flat=True)
        )
        if statements:
            problems.append(f'本单已有对账单 {"、".join(statements)}，请财务先作废对账单，再冲回收货。')
    ids = [move.pk for move in moves]
    lines = {line.pk: line for line in purchase.lines.select_related('item')}
    returned = set(
        StockMove.objects.filter(
            kind='purchase_return',
            source__purchase_line__in={move.purchase_line_id for move in moves},
            undoes__isnull=True,
            undone_by__isnull=True,
        ).values_list('source__purchase_line_id', flat=True)
    )
    warranted = set(PurchaseWarranty.objects.filter(receipt_id__in=ids).values_list('receipt_id', flat=True)) | set(
        PurchaseWarranty.objects.filter(replacement_id__in=ids).values_list('replacement_id', flat=True)
    )
    for move in moves:
        line = lines[move.purchase_line_id]
        name = f'{line.item.code} {line.item.name}'
        if line.pk in returned or line.replace_quantity:
            problems.append(f'{name} 已办理采购退货，不能冲回收货；数量有误请按退货、补单处理。')
        if move.pk in warranted:
            problems.append(f'{name} 这次收货已用于采购质保，不能冲回。')
        if line.revision_id or line.revision_role or line.revision_pending:
            problems.append(f'{name} 是换版改单或返修明细，旧版处理挂在收货上，不能冲回。')
        # 累计舍入最多差一分；差得更多说明是让步接收，应付已另行扣减。
        if abs(move.value - expected_value(move, line)) > ONE_CENT:
            problems.append(f'{name} 这次收货不是按采购单价入库（让步接收），请用采购单「反审」整单处理。')
    stocks = {
        stock.pk: stock for stock in Stock.objects.filter(pk__in={m.stock_id for m in moves}).select_related('item')
    }
    problems += stock_problems(purchase.project, moves, stocks)
    for move in moves:
        denied = permission_problem(user, modes[move.pk][0], move.created_by_id)
        if denied:
            problems.append(denied)
    return modes, list(dict.fromkeys(problems))


def check_receipts(user, purchase):
    """列出本单可冲回的收货，逐次给出方式与不能办理的原因。"""
    require_project(user, purchase.project, ROLES)
    result = []
    for move in sorted(receipts(purchase), key=lambda row: row.pk):
        modes, problems = receipt_review(user, purchase, [move])
        mode, reasons = modes[move.pk]
        result.append(
            {
                'id': move.pk,
                'item_code': move.stock.item.code,
                'item_name': move.stock.item.name,
                'unit': move.stock.item.unit,
                'location': move.stock.location,
                'quantity': plain(move.quantity),
                'received_date': receipt_day(move).isoformat(),
                'remark': move.remark,
                'mode': mode,
                'mode_reasons': reasons,
                'problems': problems,
            }
        )
    return {'code': purchase.code, 'receipts': result}


def receipts_back(user, purchase, data, validate=None):
    """在已加锁的采购单内冲回所选收货；撤销供应商直发时也用。"""
    from .supply import locked_lines, receiving_status

    fields(data, {'receipts', 'reason', 'request_id'})
    reason = text(data, 'reason', maximum=400)
    chosen = data.get('receipts')
    if not isinstance(chosen, list) or not 1 <= len(chosen) <= 1000:
        raise ValidationError({'receipts': '请勾选要冲回的收货。'})
    picked = {}
    for row in chosen:
        if not isinstance(row, dict) or set(row) != {'id', 'mode'} or row['mode'] not in StockReversal.Mode.values:
            raise ValidationError({'receipts': '请刷新后重新勾选要冲回的收货。'})
        picked[identity(row['id'], 'receipts')] = row['mode']
    if len(picked) != len(chosen):
        raise ValidationError({'receipts': '同一次收货不能重复勾选。'})
    lines = locked_lines(purchase)
    review = validate(reason, picked) if validate else {}
    moves = [move for move in receipts(purchase) if move.pk in picked]
    if len(moves) != len(picked):
        raise Conflict('所选收货已被冲回或不属于本单，请刷新后重试。')
    lock_items({move.stock.item_id for move in moves})
    stocks = Stock.objects.select_for_update().order_by('pk').in_bulk({move.stock_id for move in moves})
    modes, problems = receipt_review(user, purchase, moves)
    for move in moves:
        raise_denied(user, modes[move.pk][0], move.created_by_id)
    if problems:
        raise Conflict('不能冲回：' + '；'.join(problems))
    from .inventory import take_value

    rows = []
    for move in moves:
        mode = modes[move.pk][0]
        require_mode({'mode': picked[move.pk]}, mode)
        stock, line = stocks[move.stock_id], lines[move.purchase_line_id]
        value = take_value(stock, move.quantity)
        stock.quantity -= move.quantity
        stock.value -= value
        save(stock, user)
        # 与收货相同的累计舍入口径：冲回后剩余收货的金额仍等于「累计数量 × 单价」，重新收货不差一分。
        left = line.received_quantity - move.quantity
        credit = rounded(line.received_quantity * line.unit_price) - rounded(left * line.unit_price)
        line.received_quantity = left
        save(line, user)
        reversal = save(
            StockMove(
                stock=stock,
                project=purchase.project,
                purchase_line=line,
                source=move,
                kind=RECEIPT_REVERSAL,
                quantity=-move.quantity,
                value=-value,
                supplier_credit=credit,
                reason=f'{StockReversal.Mode(mode).label}收货：{reason}',
            ),
            user,
        )
        save(StockReversal(project=purchase.project, receipt=move, mode=mode, reason=reason), user)
        rows.append(
            {
                'receipt': move.pk,
                'reversal': reversal.pk,
                'line': line.pk,
                'mode': mode,
                'quantity': str(move.quantity),
            }
        )
    before = purchase.status
    purchase.status = receiving_status(purchase.lines.all())
    save(purchase, user)
    result = audit(
        user, 'purchase.reverse_receipts', purchase, reason=reason, previous_status=before, receipts=rows, **review
    )
    return {**result, 'count': len(rows)}


def reverse_receipts(actor, key, purchase_id, data):
    from .supply import purchase_action

    def execute(user, purchase):
        from .purchase_reversals import validate_review

        return receipts_back(
            user,
            purchase,
            data,
            lambda reason, picked: validate_review(user, purchase, data, reason, 'receipt', picked),
        )

    return purchase_action(actor, key, 'purchase.reverse_receipts', purchase_id, data, ROLES, execute)
