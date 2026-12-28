"""已批准采购的变更：不退回草稿、不冲回收货，直接调整尚未发生收货的明细单价，并同步应付。

- 只改「干净」的明细：没有收货、隔离、取消、退货、退货待补和换版的行；已发生的部分按原价入库、冲减，
  改价会让库存成本和应付对不上，这些行请用采购反审。
- 应付金额随新单价调整，扣除已冲减后不得低于已付款、已登记发票、已核准对账中的最大值。
- 调高单价等同追加采购金额：须由采购审批人办理（不能审批本人申请的采购，管理员例外须写原因），
  调整后项目预算超额则拒绝，改走反审后重新提交、按超预算审批。调低单价由采购直接办理。
- 每次变更写入 purchase.amend 审计，在采购「处理记录」中按明细显示原单价和新单价。
"""

from decimal import Decimal

from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.api import Conflict
from apps.core.permissions import BUSINESS_PURCHASE_APPROVERS, PURCHASERS, has_role, require_project, require_role

from ..models import Entry, PurchaseOrder
from . import buy_kinds
from .approval import independent_approval
from .common import (
    ZERO,
    audit,
    fields,
    identity,
    lookup,
    number,
    price_text,
    purchase_price,
    rounded,
    rows,
    save,
    state,
    text,
)

OPERATION = 'purchase.amend'
ROLES = PURCHASERS
STATES = {'approved', 'partial'}


def blocked(line):
    """明细不能改价的原因；可以改时返回空字符串。"""
    if line.revision_id or line.revision_pending:
        return '换版明细'
    if line.received_quantity or line.pending_quantity:
        return '已有收货或隔离'
    if line.cancelled_quantity:
        return '已取消部分余量'
    if line.returned_quantity or line.replace_quantity:
        return '已有退货'
    return ''


def entry_facts(entry):
    from .sales import entry_facts as facts

    return facts(entry)


def floor(entry):
    facts = entry_facts(entry)
    return facts, max(facts['paid'], facts['invoiced'], facts['reconciled'], ZERO)


def form(actor, purchase_id):
    """改价表单：每行能否改价及原因，应付已发生的付款、开票、对账，用来提示最低能改到多少。"""
    purchase = lookup(PurchaseOrder, purchase_id)
    require_role(actor, ROLES)
    require_project(actor, purchase.project, ROLES)
    buy_kinds.require_purchase(actor, purchase)
    if purchase.status not in STATES:
        raise Conflict('只有待收货或部分收货的采购单可以变更单价。')
    entry = Entry.objects.filter(purchase=purchase).first()
    facts, minimum = floor(entry) if entry else ({'paid': ZERO, 'invoiced': ZERO, 'reconciled': ZERO}, ZERO)
    lines = []
    for line in purchase.lines.select_related('item').order_by('pk'):
        lines.append(
            {
                'id': line.pk,
                'item': f'{line.item.code} · {line.item.name}',
                'quantity': str(line.quantity),
                'unit_price': price_text(line.unit_price),
                'amount': str(rounded(line.quantity * line.unit_price)),
                'blocked': blocked(line),
            }
        )
    return {
        'purchase': purchase.pk,
        'code': purchase.code,
        'expected_updated_at': purchase.updated_at.isoformat(),
        'can_increase': has_role(actor, BUSINESS_PURCHASE_APPROVERS),
        'payable': str(entry.amount - entry.credit_amount) if entry else '0',
        'paid': str(facts['paid']),
        'invoiced': str(facts['invoiced']),
        'reconciled': str(facts['reconciled']),
        'minimum': str(minimum),
        'lines': lines,
    }


def amend(actor, key, purchase_id, data):
    from .boss_approval import require_for_increase
    from .budgets import analysis
    from .supply import purchase_action, purchase_applicants, total

    def execute(user, purchase):
        fields(data, {'expected_updated_at', 'reason', 'lines'})
        state(purchase.project, {'active', 'delivering', 'warranty'})
        state(purchase, STATES)
        version = data.get('expected_updated_at')
        try:
            expected = parse_datetime(version) if isinstance(version, str) else None
        except ValueError:
            expected = None
        if expected != purchase.updated_at:
            raise Conflict('采购单已更新，请刷新后重试。')
        reason = text(data, 'reason')
        lines = {line.pk: line for line in purchase.lines.select_for_update().select_related('item').order_by('pk')}
        changes, problems, seen = [], [], set()
        for index, row in enumerate(rows(data)):
            fields(row, {'id', 'unit_price'})
            pk = identity(row.get('id'), 'id')
            if pk not in lines or pk in seen:
                raise ValidationError({'lines': {index: {'id': '明细重复或不属于本采购单。'}}})
            seen.add(pk)
            line = lines[pk]
            try:
                price = purchase_price(row.get('unit_price'))
            except ValidationError as exc:
                raise ValidationError({'lines': {index: exc.detail}}) from exc
            if price == line.unit_price:
                continue
            why = blocked(line)
            if why:
                problems.append(f'{line.item.code} · {line.item.name}：{why}，不能直接改价，请用采购反审后修改')
                continue
            changes.append((line, price))
        if problems:
            raise Conflict('不能这样变更：' + '；'.join(problems) + '。')
        if not changes:
            raise ValidationError('没有需要保存的单价变更。')
        delta = sum(
            (rounded(line.quantity * price) - rounded(line.quantity * line.unit_price) for line, price in changes), ZERO
        )
        increase = any(price > line.unit_price for line, price in changes)
        self_approval = False
        if increase:
            if not has_role(user, BUSINESS_PURCHASE_APPROVERS):
                raise PermissionDenied('调高单价会增加采购金额，须由采购审批人办理；也可以反审后修改并重新提交审批。')
            self_approval = independent_approval(user, purchase_applicants(purchase), reason)
        entry = Entry.objects.select_for_update().filter(purchase=purchase).first()
        before_entry = str(entry.amount) if entry else None
        if entry:
            facts, minimum = floor(entry)
            if entry.amount + delta - entry.credit_amount < minimum:
                raise Conflict(
                    f'变更后应付 {entry.amount + delta - entry.credit_amount:.2f} 元，低于已付款 {facts["paid"]:.2f}、'
                    f'已开票 {facts["invoiced"]:.2f}、已对账 {facts["reconciled"]:.2f} 元中的最大值，'
                    '请先处理退款、作废发票或对账单。'
                )
        detail = []
        for line, price in changes:
            detail.append(
                {
                    'line': line.pk,
                    'item': f'{line.item.code} · {line.item.name}',
                    'quantity': str(line.quantity),
                    'before_price': price_text(line.unit_price),
                    'after_price': price_text(price),
                }
            )
            line.unit_price = price
            number(rounded(line.quantity * price), 'line_amount')
            save(line, user)
        if entry:
            entry.amount += delta
            save(entry, user)
        budget = None
        agreed = None
        if increase:
            agreed = require_for_increase(user, purchase, total(purchase), reason)
            report = analysis(purchase.project)
            if report['over_budget']:
                raise Conflict(
                    '调价后' + '；'.join(report['warnings']) + '。请调整项目预算，或反审后重新提交、按超预算审批。'
                )
            budget = {'warnings': report['warnings'], 'committed_total': report['committed_total']}
        save(purchase, user)
        return audit(
            user,
            OPERATION,
            purchase,
            reason=reason,
            lines=detail,
            delta=str(Decimal(delta)),
            before_payable=before_entry,
            after_payable=str(entry.amount) if entry else None,
            increase=increase,
            self_approval=self_approval,
            boss_approved=agreed,
            budget_check=budget,
        )

    return purchase_action(actor, key, OPERATION, purchase_id, data, ROLES, execute)


NOTE = 'purchase.note'


def note(actor, key, purchase_id, data):
    """补充说明随时可改：不影响数量、金额和收货，已批准、收货中或已收货的采购单都可由采购直接修改，留审计。"""
    from .supply import purchase_action

    def execute(user, purchase):
        fields(data, {'note', 'reason'})
        state(purchase, {'approved', 'partial', 'received'})
        value = text(data, 'note', default='')
        if len(value) > 500:
            raise ValidationError({'note': '补充说明最多500字。'})
        if value == purchase.note:
            raise ValidationError({'note': '补充说明没有变化。'})
        before = purchase.note
        purchase.note = value
        save(purchase, user)
        return audit(
            user, NOTE, purchase, before=before, after=value, reason=text(data, 'reason', default='') or '修改补充说明'
        )

    return purchase_action(actor, key, NOTE, purchase_id, data, ROLES, execute)
