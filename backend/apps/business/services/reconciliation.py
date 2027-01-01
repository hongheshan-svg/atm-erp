"""Settlement evidence is a snapshot of existing facts, never a second balance ledger."""

import json
from collections import defaultdict
from decimal import Decimal

from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_MANAGER,
    FINANCE,
    PURCHASE_ROLES,
    has_role,
    require_role,
)

from ..models import Document, Entry, Reconciliation
from . import approval_flows, buy_kinds
from .approval import independent_approval
from .common import ZERO, audit, fields, lookup, number, price_text, project_action, rounded, save, text
from .procurement_rules import invoice_match


def signed_number(value, key):
    # 字符串和 JSON 数字都可带负号；number() 只校验绝对值。
    negative = isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).startswith('-')
    return number(str(value)[1:] if negative else value, key) * (-1 if negative else 1)


def with_snapshot_sources(queryset):
    return queryset.select_related(
        'entry__project__customer',
        'entry__project__sale',
        'entry__purchase__supplier',
        'created_by',
        'pm_reviewed_by',
        'confirmed_by',
    ).prefetch_related(
        'payments',
        'entry__payments',
        'entry__purchase__lines__item',
        'entry__purchase__lines__stockmove_set',
        'entry__project__deliveries',
    )


def values(records, *fields):
    def value(record, field):
        for part in field.split('__'):
            record = getattr(record, part)
        return record

    return [{field: value(row, field) for field in fields} for row in sorted(records, key=lambda r: r.pk)]


def snapshot(statement):
    entry = statement.entry
    history = [p for p in entry.payments.all() if not statement.pk or p.reconciliation_id != statement.pk]
    payments = values(history, 'id', 'amount', 'reversal_of_id', 'date', 'reason', 'method', 'account', 'reference')
    for payment in payments:
        payment['reversal_of'] = payment.pop('reversal_of_id')
    baseline_paid = sum((p['amount'] for p in payments), ZERO)
    remaining = entry.amount - entry.credit_amount - baseline_paid
    data = {
        'entry': {
            'id': entry.pk,
            'title': entry.title,
            'kind': entry.kind,
            'amount': entry.amount,
            'credit_amount': entry.credit_amount,
            'due_date': entry.due_date,
            'cancelled': entry.cancelled,
        },
        'payments': payments,
        'paid': baseline_paid,
        'balance': remaining,
        'project': {
            'id': entry.project_id,
            'name': entry.project.name,
            'customer_id': entry.project.customer_id,
            'customer': entry.project.customer_name,
        },
    }
    eligible = abs(remaining)
    if entry.purchase_id:
        purchase = entry.purchase
        data['purchase'] = {
            'code': purchase.code,
            'supplier': purchase.supplier.name,
            'supplier_id': purchase.supplier_id,
            'status': purchase.status,
            'note': purchase.note,
            'payment_due_date': purchase.payment_due_date,
            'payment_term': purchase.payment_term,
            'payment_days': purchase.payment_days,
        }
        data['lines'] = values(
            purchase.lines.all(),
            'id',
            'item__code',
            'item__name',
            'quantity',
            'unit_price',
            'received_quantity',
            'returned_quantity',
            'cancelled_quantity',
            'pending_quantity',
        )
        for line in data['lines']:
            line['unit_price'] = price_text(line['unit_price'])
        moves = values(
            [move for line in purchase.lines.all() for move in line.stockmove_set.all()],
            'id',
            'kind',
            'quantity',
            'value',
            'supplier_credit',
            'received_date',
        )
        data['stock_moves'] = moves
        received_value = sum(
            (
                m['value']
                if m['kind'] == 'receipt'
                else -m['supplier_credit']
                if m['kind'] in ('purchase_return', 'receipt_reversal')
                else ZERO
                for m in moves
            ),
            ZERO,
        )
        data['received_net'] = received_value
        match = invoice_match(
            entry, ordered=entry.amount - entry.credit_amount, received=received_value, paid=baseline_paid
        )
        data['invoice_match'] = match
        if statement.kind == 'settlement':
            eligible = max(ZERO, min(remaining, received_value - baseline_paid))
            if match['limit'] is not None:
                # 付款前发票校验（拦截模式）：结算付款不超过已开票金额加容差；预付款不受此限。
                eligible = min(eligible, match['limit'])
            if statement.settlement_month:
                from .monthly import entry_totals

                monthly = entry_totals(entry, statement.settlement_month, excluded_statement=statement.pk)
                data['monthly'] = {'month': statement.settlement_month, **monthly}
                data['balance'] = Decimal(monthly['closing'])
                eligible = max(ZERO, min(eligible, data['balance']))
    else:
        sale = getattr(entry.project, 'sale', None)
        data['contract'] = (
            {
                'code': sale.code,
                'contract_number': sale.contract_number,
                'amount': sale.contract_amount,
                'updated_at': sale.updated_at,
            }
            if sale
            else None
        )
        data['deliveries'] = values(entry.project.deliveries.all(), 'code', 'quantity', 'shipped_date', 'accepted_date')
    data['eligible'] = rounded(eligible)
    return json.loads(json.dumps(data, cls=DjangoJSONEncoder))


def used(statement):
    # A reversal must not resurrect an old authorization; it requires a new check.
    return sum((abs(p.amount) for p in statement.payments.all() if p.reversal_of_id is None), ZERO)


def economic_facts(data):
    # Keep the original display snapshot, but names and notes are not authorization facts.
    ignored = {
        'entry': {'title'},
        'project': {'name', 'customer'},
        # 采购单号可更正为原合同号，不影响已核准的付款。
        'purchase': {'code', 'supplier', 'note'},
        'contract': {'updated_at'},
        'lines': {'item__name'},
        'payments': {'reason'},
    }
    result = dict(data)
    # 三单对照只作展示；拦截模式下的影响已体现在 eligible 里，旧对账单快照没有这一段也视为未变化。
    result.pop('invoice_match', None)
    for section, keys in ignored.items():
        value = data.get(section)
        if isinstance(value, list):
            result[section] = [{key: value for key, value in row.items() if key not in keys} for row in value]
        elif isinstance(value, dict):
            result[section] = {key: value for key, value in value.items() if key not in keys}
    return result


def current(statement):
    return economic_facts(snapshot(statement)) == economic_facts(statement.snapshot)


def active_settlements(entries):
    # 每笔应付只采用一份仍有效的结算依据。已发生的核销、冲销和旧凭证全部保留。
    rows = Reconciliation.objects.filter(entry_id__in=entries, status='confirmed', kind='settlement')
    result = {}
    candidates = [row for row in with_snapshot_sources(rows.order_by('pk')) if row.approved_amount > used(row)]
    issues = settlement_issues(candidates)
    for row in candidates:
        if row.pk not in issues and row.entry_id not in result and current(row):
            result[row.entry_id] = row
    return result


def check_allowance(statement):
    eligible = Decimal(statement.snapshot['eligible'])
    if statement.approved_amount > eligible:
        hint = (
            '未收货部分需按合同申请预付款核准。'
            if statement.entry.purchase_id and statement.kind == 'settlement'
            else ''
        )
        match = statement.snapshot.get('invoice_match') or {}
        if match.get('limit') is not None and statement.kind == 'settlement':
            hint += f'已开票 ¥{match["invoiced"]}，按公司规则结算付款不能超过已开票金额，请先登记供应商发票。'
        raise Conflict({'approved_amount': f'核准金额超过可结算额度，当前可结算额度为 {eligible:.2f} 元。{hint}'})


def difference(statement):
    return statement.counterparty_balance - Decimal(statement.snapshot['balance'])


def require_purchasing_check(purchase, month):
    """月结采购的结算付款以采购完成对账为准，财务不能单张绕过；预付款核准和退款不走这里。"""
    from .monthly import require_checked

    if month:
        require_checked(purchase.supplier_id, month, purchase.kind, {purchase.pk})
    elif purchase.monthly_settled:
        raise Conflict(
            '该采购单账期为月结：请采购先在「采购 → 供应商月度对账」完成对账，再由财务在该供应商明细里「确认月度对账」后付款。'
        )


def settlement_issues(statements):
    """按供应商、月份、类别合查。仅在本次读取内复用，付款时仍须在锁内重验。"""
    from . import monthly

    groups = defaultdict(list)
    for st in statements:
        if st.kind == 'settlement' and st.entry.purchase_id:
            po = st.entry.purchase
            groups[po.supplier_id, st.settlement_month, po.kind].append(st)
    issues = {}
    for (supplier, month, kind), group in groups.items():
        if month:
            state = monthly.statement_of(supplier, month, kind, visible={st.entry.purchase_id for st in group})
        for st in group:
            po = st.entry.purchase
            try:
                if month:
                    monthly.validate_checked(state, month, kind, {po.pk})
                else:
                    require_purchasing_check(po, month)
            except Conflict as exc:
                issues[st.pk] = f'{po.code} · {exc.detail}'
    return issues


def create(actor, key, data, *, prepared=None, from_monthly=None):
    """prepared: a snapshot the caller already took for this entry's settlement under the same locks.
    from_monthly: already PM-reviewed SupplierStatement passed internally by monthly.confirm.
    """
    entry = lookup(Entry, data.get('entry'), 'entry')
    is_supplier = bool(entry.purchase_id)
    create_roles = FINANCE if (not is_supplier or from_monthly is not None) else PURCHASE_ROLES

    def execute(user, project):
        fields(
            data,
            {
                'entry',
                'kind',
                'counterparty_balance',
                'approved_amount',
                'basis',
                'document',
                'reason',
                'settlement_month',
                'code',
            },
        )
        if project.status == 'closed':
            raise Conflict('项目已结项，请先重新打开。')
        source = Entry.objects.select_for_update().get(pk=entry.pk)
        if is_supplier and from_monthly is None:
            buy_kinds.require_purchase(user, source.purchase)
        kind = data.get('kind', 'settlement')
        month = text(data, 'settlement_month', default='', maximum=7)
        if month:
            from .monthly import bounds

            try:
                bounds(month)
            except ValidationError as exc:
                raise ValidationError({'settlement_month': exc.detail['month']}) from exc
            if kind != 'settlement' or not source.purchase_id:
                raise ValidationError('月度核对仅适用于采购普通结算。')
        if not isinstance(kind, str) or kind not in {'settlement', 'prepayment', 'refund'}:
            raise ValidationError({'kind': '请选择普通结算、预付款核准或退款对账。'})
        if kind == 'prepayment' and not source.purchase_id:
            raise ValidationError({'kind': '预付款核准仅适用于采购应付。'})
        if kind == 'settlement' and source.purchase_id and prepared is None:
            # 月结确认入口（带 prepared）已整体校验过；单张和导入的在这里校验。
            require_purchasing_check(source.purchase, month)
        doc = lookup(Document, data['document'], 'document') if data.get('document') else None
        if doc and doc.project_id and doc.category not in {'contract', 'receipt'}:
            raise ValidationError({'document': '项目对账附件请使用合同或结算凭证分类，避免向无金额权限人员公开。'})
        if doc and not (
            doc.project_id == project.pk
            or (doc.purchase_id and doc.purchase_id == source.purchase_id)
            or (doc.sale_id and doc.sale.project_id == project.pk)
        ):
            raise ValidationError({'document': '只能关联当前项目或原单据的附件。'})
        basis = text(data, 'basis', default='')
        if kind == 'prepayment' and not basis:
            raise ValidationError({'basis': '请填写合同编号、预付条款及比例或金额依据。'})
        CodeRule.objects.get_or_create(key='reconciliation', defaults={'prefix': 'DZ'})
        if is_supplier:
            if from_monthly is not None:
                init_status = 'draft'
                pm_by = from_monthly.reviewed_by
                pm_at = from_monthly.reviewed_at
                pm_note = from_monthly.review_note or (
                    '月度对账已由采购经理复核' if pm_by else '历史沿用，未记录复核人'
                )
            elif has_role(user, BUSINESS_PURCHASE_MANAGER):
                init_status = 'draft'
                pm_by = user
                pm_at = timezone.now()
                pm_note = '采购经理发起并复核'
            else:
                init_status = 'pm_review'
                pm_by = None
                pm_at = None
                pm_note = ''
        else:
            init_status = 'draft'
            pm_by = None
            pm_at = None
            pm_note = ''
        statement = Reconciliation(
            code=CodeRule.generate_code('reconciliation', custom=text(data, 'code', default='', maximum=30)),
            entry=source,
            kind=kind,
            status=init_status,
            settlement_month=month,
            counterparty_balance=signed_number(data.get('counterparty_balance'), 'counterparty_balance'),
            approved_amount=number(data.get('approved_amount'), 'approved_amount', positive=True),
            basis=basis,
            document=doc,
            reason=text(data, 'reason', default='') or '发起对账',
            pm_reviewed_by=pm_by,
            pm_reviewed_at=pm_at,
            pm_review_note=pm_note,
        )
        # snapshot() reads only the entry facts and this statement's kind/month; a new statement owns no payments
        # yet, so taking it before the insert gives the same result and avoids a second full_clean and UPDATE.
        reuse = (
            prepared is not None
            and kind == 'settlement'
            and prepared['entry']['id'] == source.pk
            and (prepared.get('monthly') or {}).get('month', '') == month
        )
        statement.snapshot = prepared if reuse else snapshot(statement)
        save(statement, user)
        if is_supplier and from_monthly is None:
            flow_key = 'prepayment' if kind == 'prepayment' else 'supplier_reconciliation'
            inst = approval_flows.start(
                user,
                flow_key,
                f'reconciliation:{statement.pk}',
                amount=statement.approved_amount,
                project=project,
                exclude_user_ids={user.pk} if kind == 'prepayment' else (),
            )
            if inst is not None:
                if approval_flows.current_stage(inst) == 'review':
                    statement.status = 'pm_review'
                    statement.pm_reviewed_by = None
                    statement.pm_reviewed_at = None
                    statement.pm_review_note = ''
                else:
                    statement.status = 'draft'
                    statement.pm_reviewed_by = user
                    statement.pm_reviewed_at = timezone.now()
                    statement.pm_review_note = '发起人具备复核权限，自动通过'
                save(statement, user)
        remaining = Decimal(statement.snapshot['balance'])
        if (kind == 'refund') != (remaining < 0) or remaining == 0:
            raise Conflict('请按当前待收付或待退款余额选择对账类型。')
        check_allowance(statement)
        return {
            **audit(user, 'reconciliation.create', statement, status=statement.status),
            'status': statement.status,
            'is_supplier': bool(statement.entry.purchase_id),
        }

    if is_supplier and from_monthly is None and not has_role(actor, PURCHASE_ROLES):
        raise PermissionDenied(
            '供应商对账（含结算、退款与预付款申请）须由采购员或采购经理发起，先经采购经理复核后再流转至财务/经理确认。'
        )
    return project_action(actor, key, 'reconciliation.create', entry.project_id, data, create_roles, execute)


def pm_review(actor, key, statement_id, data):
    """采购经理前置复核采购员发起的供应商对账单（结算、退款、预付款核准），通过后才流转至财务/经理确认。"""
    initial = lookup(Reconciliation, statement_id)

    def execute(user, project):
        fields(data, {'reason'})
        Entry.objects.select_for_update().get(pk=initial.entry_id)
        statement = (
            Reconciliation.objects.select_for_update(of=('self',))
            .select_related('entry__project', 'entry__purchase')
            .get(pk=initial.pk)
        )
        if not statement.entry.purchase_id:
            raise Conflict('仅供应商对账单需要采购经理复核。')
        if statement.status != 'pm_review':
            raise Conflict('此对账单不处于待采购经理复核状态，请刷新。')
        if statement.kind == 'settlement':
            require_purchasing_check(statement.entry.purchase, statement.settlement_month)
        if not current(statement):
            raise Conflict('原单据、收退货或资金流水已变化，请作废后重新生成对账单。')
        if difference(statement) != 0:
            raise Conflict('对账差异未解决，请先更正原业务或对方账单后重新生成。')
        check_allowance(statement)
        if project.status == 'closed':
            raise Conflict('项目已结项，请先重新打开。')
        note = text(data, 'reason', default='') or '采购经理复核通过'
        inst = approval_flows.active_instance(f'reconciliation:{statement.pk}')
        if inst is not None and inst.status == 'pending':
            ok, err = approval_flows.can_approve(user, inst, project=project, stage='review')
            if not ok:
                raise PermissionDenied(err)
            _, stage_done, _, _ = approval_flows.advance(user, inst, note=note, project=project, stage='review')
            if stage_done:
                statement.status = 'draft'
                statement.pm_reviewed_by = user
                statement.pm_reviewed_at = timezone.now()
                statement.pm_review_note = note
            else:
                statement.pm_review_note = note
        else:
            statement.status = 'draft'
            statement.pm_reviewed_by = user
            statement.pm_reviewed_at = timezone.now()
            statement.pm_review_note = note
        save(statement, user)
        return {
            **audit(user, 'reconciliation.pm_review', statement, reason=note),
            'status': statement.status,
            'pm_review_note': statement.pm_review_note,
        }

    has_custom = approval_flows.active_instance(f'reconciliation:{initial.pk}') is not None
    pm_roles = (
        (BUSINESS_PURCHASE_MANAGER | BUSINESS_MANAGERS | BUSINESS_FINANCE) if has_custom else BUSINESS_PURCHASE_MANAGER
    )
    return project_action(
        actor,
        key,
        'reconciliation.pm_review',
        initial.entry.project_id,
        {'id': initial.pk, 'data': data},
        pm_roles,
        execute,
    )


def action(actor, key, statement_id, data, *, void=False, checked=False):
    """checked: 月结确认已在同一事务内校验过采购对账，不必逐单重复。"""
    initial = lookup(Reconciliation, statement_id)

    def execute(user, project):
        fields(data, {'reason'})
        Entry.objects.select_for_update().get(pk=initial.entry_id)
        statement = (
            Reconciliation.objects.select_for_update(of=('self',))
            .select_related('entry__project', 'entry__purchase')
            .get(pk=initial.pk)
        )
        # 作废是纠错动作，原因必填；确认对账说明选填，但预付款核准仍遵守申请人分离。
        reason = text(data, 'reason') if void else text(data, 'reason', default='')
        self_approval = False
        if statement.status == 'void':
            raise Conflict('此对账单已处理，请刷新。')
        if not void and statement.status == 'pm_review':
            raise Conflict('该供应商对账单尚待采购经理复核，请先由采购经理复核通过后再确认。')
        if not void and statement.status != 'draft':
            raise Conflict('此对账单已处理，请刷新。')
        if void:
            if statement.status == 'pm_review':
                is_pm = has_role(user, BUSINESS_PURCHASE_MANAGER)
                is_owner = has_role(user, PURCHASE_ROLES) and statement.created_by_id == user.pk
                if not (is_pm or is_owner):
                    raise PermissionDenied('待采购经理复核的供应商对账单仅限采购经理退回或发起采购员撤回。')
            else:
                require_role(user, FINANCE)
            statement.status, statement.void_reason = 'void', reason
            approval_flows.close(user, f'reconciliation:{statement.pk}', status='cancelled', note=reason)
        else:
            inst = approval_flows.active_instance(f'reconciliation:{statement.pk}')
            if inst is not None and inst.status == 'pending':
                excluded = {statement.created_by_id} if statement.kind == 'prepayment' else ()
                ok, err = approval_flows.can_approve(
                    user, inst, project=project, exclude_user_ids=excluded, stage='final'
                )
                if not ok:
                    raise PermissionDenied(err)
            else:
                require_role(user, BUSINESS_MANAGERS if statement.kind == 'prepayment' else BUSINESS_FINANCE)
            if statement.kind == 'prepayment':
                self_approval = independent_approval(user, {statement.created_by_id}, reason)
            if statement.kind == 'settlement' and statement.entry.purchase_id and not checked:
                require_purchasing_check(statement.entry.purchase, statement.settlement_month)
            if not current(statement):
                raise Conflict('原单据、收退货或资金流水已变化，请作废后重新生成对账单。')
            if difference(statement) != 0:
                raise Conflict('对账差异未解决，请先更正原业务或对方账单后重新生成。')
            check_allowance(statement)
            if project.status == 'closed':
                raise Conflict('项目已结项，请先重新打开。')
            if inst is not None and inst.status == 'pending':
                approval_flows.advance(
                    user,
                    inst,
                    note=reason or '确认对账',
                    project=project,
                    exclude_user_ids={statement.created_by_id} if statement.kind == 'prepayment' else (),
                    stage='final',
                )
            statement.status, statement.confirmed_at, statement.confirmed_by = 'confirmed', timezone.now(), user
            reason = reason or '确认对账'
        save(statement, user)
        from . import boss_approval

        if void:
            boss_approval.entry_closed(user, statement.entry, f'对账单 {statement.code} 已作废')
        elif not checked:
            boss_approval.statements_confirmed(user, [statement])
        return audit(
            user,
            'reconciliation.void' if void else 'reconciliation.confirm',
            statement,
            reason=reason,
            self_approval=self_approval,
        )

    void_roles = (FINANCE | PURCHASE_ROLES) if initial.status == 'pm_review' else FINANCE
    has_custom = not void and approval_flows.active_instance(f'reconciliation:{initial.pk}') is not None
    confirm_roles = (
        (BUSINESS_PURCHASE_MANAGER | BUSINESS_MANAGERS | BUSINESS_FINANCE)
        if has_custom
        else (BUSINESS_MANAGERS if initial.kind == 'prepayment' else BUSINESS_FINANCE)
    )
    return project_action(
        actor,
        key,
        'reconciliation.void' if void else 'reconciliation.confirm',
        initial.entry.project_id,
        {'id': initial.pk, 'data': data},
        void_roles if void else confirm_roles,
        execute,
        # 补库采购的预付款核准属于采购业务：经理可在公共备库项目办理，不借此维护备库项目或读取其成本。
        stock_pool=True if initial.kind == 'prepayment' and not void else None,
    )


def authorize_payment(entry, data, amount, refund):
    required = refund or bool(entry.purchase_id)
    if not data.get('reconciliation'):
        if required:
            raise Conflict('此付款或退款必须先完成对账；采购预付款请先按合同核准。')
        return None
    statement = lookup(Reconciliation, data['reconciliation'], 'reconciliation', entry=entry)
    if statement.status != 'confirmed' or not current(statement):
        raise Conflict('对账未确认或原业务已变化，请重新对账。')
    if (statement.kind == 'refund') != refund:
        raise Conflict('对账类型与收付款方向不一致。')
    if entry.purchase_id and statement.kind == 'settlement':
        # 财务确认后，采购仍可能撤回重对。所有付款入口在项目和应付锁内重新核对这一张 PO。
        require_purchasing_check(entry.purchase, statement.settlement_month)
        active = active_settlements([entry.pk]).get(entry.pk)
        if active and active != statement:
            raise Conflict(f'该应付已有有效结算依据 {active.code}，请使用原依据办理。')
    if abs(amount) > statement.approved_amount - used(statement):
        raise Conflict('本次金额超过对账剩余核准额度。')
    return statement
