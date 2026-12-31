"""采购登记的快递费与物流费服务：采购录入/月结导入 -> 采购经理复核 -> 财务对公付款并核销银行流水。

- 单一事实、不重复计成本：
  - 指定项目：采购经理复核通过时自动生成唯一的项目费用 Entry(kind='expense')，计入项目费用成本；
  - 留空项目：采购经理复核通过时自动生成唯一的公司日常费用 CompanyExpense，计入公司运营费用。
- 采购员录入进入「待采购经理复核」；采购经理本人录入视为已过采购经理节点，直接生效进入「待财务付款」。
- 财务可按快递/物流公司与账期月份单笔或批量合并一次付款，并同步核销同一笔银行支出流水（或直接登记付款）。
- 纯系统管理员不具备复核、退回或付款核销权限。
"""

import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.db.models import Case, CharField, F, IntegerField, Prefetch, Q, Sum, Value, When
from django.db.models.functions import Abs, Cast
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    BUSINESS_FINANCE,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_MANAGER,
    PURCHASE_MONEY_READERS,
    STOCK_VALUE_READERS,
    SUPPLIER_CHECKERS,
    has_role,
    project_allowed,
    projects_for,
    require_role,
)

from ..models import BankMatch, BankRecord, CompanyExpense, Entry, LogisticsExpense, Payment, Project
from . import approval_flows, bank_identity, banking, boss_approval, tabular
from .common import ZERO, audit, event_date, fields, identity, number, rounded, save, state, text

KIND_LABELS = dict(LogisticsExpense.Kind.choices)
STATUS_LABELS = dict(LogisticsExpense.Status.choices)
KIND_ALIASES = {'快递费': 'courier', '快递': 'courier', '物流货运': 'freight', '物流费': 'freight', '物流': 'freight'}
MONTH_RE = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')
EXPORT_COLUMNS = [
    '编号',
    '费用类型',
    '寄件日期',
    '账期月份',
    '快递/物流公司',
    '运单号',
    '归属项目',
    '含税金额',
    '事由',
    '状态',
    '登记人',
    '采购经理复核人',
    '财务付款人',
    '备注',
]


_CARRIER_NOISE = (
    '有限责任公司',
    '股份有限公司',
    '集团有限公司',
    '有限公司',
    '物流公司',
    '快递公司',
    '仓储物流',
    '物流货运',
    '物流',
    '速运',
    '仓储',
    '货运',
    '快递',
    '深圳市',
    '成都市',
    '广州市',
    '上海市',
    '北京市',
    '东莞市',
    '苏州市',
    '广东省',
    '四川省',
    '江苏省',
    '浙江省',
)


def _person(user):
    return (user.display_name or user.username) if user else ''


def _active_bank_matches(row):
    """返回该物流费当前生效（未冲销）的银行流水核销记录，兼容在「银行核对」页面直接核销或撤销的场景。"""
    target = row.payment if row.payment_id else (row.company_expense if row.company_expense_id else None)
    if target is None:
        return []
    prefetched = getattr(target, 'active_bank_matches', None)
    if prefetched is not None:
        return prefetched
    return list(
        target.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True)
        .select_related('bank')
        .order_by('pk')
    )


def _bank_match_summary(row):
    if row.status != LogisticsExpense.Status.PAID:
        return False, None, ''
    matches = _active_bank_matches(row)
    if not matches:
        return False, None, ''
    matched_total = sum((m.amount for m in matches), ZERO)
    first_bank = matches[0].bank
    if len(matches) == 1:
        label = (
            f'{first_bank.date} · {first_bank.counterparty or "无户名"}'
            f' · ¥{abs(first_bank.amount):.2f} · {first_bank.reference}'
        )
    else:
        label = (
            f'{first_bank.date} · {first_bank.counterparty or "无户名"}'
            f' 等 {len(matches)} 笔（已核销 ¥{matched_total:.2f}）'
        )
    return matched_total >= row.amount, first_bank.pk, label


def serialize(row):
    bank_matched, bank_record_id, bank_label = _bank_match_summary(row)
    return {
        'id': row.pk,
        'kind': row.kind,
        'kind_label': KIND_LABELS.get(row.kind, row.kind),
        'ship_date': str(row.ship_date),
        'billing_month': row.billing_month,
        'carrier': row.carrier,
        'waybill_no': row.waybill_no,
        'project': row.project_id,
        'project_code': row.project.code if row.project_id else '',
        'project_name': row.project.name if row.project_id else '',
        'scope_label': f'{row.project.code} · {row.project.name}' if row.project_id else '公司公共（未指定项目）',
        'amount': f'{row.amount:.2f}',
        'description': row.description,
        'note': row.note,
        'status': row.status,
        'status_label': STATUS_LABELS.get(row.status, row.status),
        'created_by': row.created_by_id,
        'created_by_name': _person(row.created_by),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'reviewed_by_name': _person(row.reviewed_by),
        'reviewed_at': row.reviewed_at.isoformat() if row.reviewed_at else None,
        'review_note': row.review_note,
        'paid_by_name': _person(row.paid_by),
        'paid_at': row.paid_at.isoformat() if row.paid_at else None,
        'pay_note': row.pay_note,
        'cancel_reason': row.cancel_reason,
        'entry': row.entry_id,
        'company_expense': row.company_expense_id,
        'payment': row.payment_id,
        'bank_record': bank_record_id,
        'bank_matched': bank_matched,
        'bank_label': bank_label,
    }


def _visible_queryset(user):
    active_matches = (
        BankMatch.objects.filter(reversal_of__isnull=True, reversal__isnull=True).select_related('bank').order_by('pk')
    )
    qs = LogisticsExpense.objects.select_related(
        'project',
        'created_by',
        'reviewed_by',
        'paid_by',
        'entry',
        'company_expense',
        'payment',
        'bank_record',
    ).prefetch_related(
        Prefetch('payment__bank_matches', queryset=active_matches, to_attr='active_bank_matches'),
        Prefetch('company_expense__bank_matches', queryset=active_matches, to_attr='active_bank_matches'),
    )
    if has_role(user, STOCK_VALUE_READERS) or getattr(user, 'management_reports', False):
        return qs
    # 项目经理仅查看归属本人负责或参与项目的快递/物流费（不含公司公共项及他人项目）。
    visible = projects_for(user, Project.objects.all(), PURCHASE_MONEY_READERS)
    return qs.filter(project__in=visible)


def _filtered(user, params):
    qs = _visible_queryset(user)
    month = str(params.get('month') or '').strip()
    if month:
        if not MONTH_RE.match(month):
            raise ValidationError({'month': '账期月份格式应为 YYYY-MM。'})
        qs = qs.filter(billing_month=month)
    status = str(params.get('status') or '').strip()
    if status:
        if status not in LogisticsExpense.Status.values:
            raise ValidationError({'status': '无效的状态筛选。'})
        qs = qs.filter(status=status)
    elif str(params.get('include_cancelled') or '').lower() != 'true':
        qs = qs.exclude(status=LogisticsExpense.Status.CANCELLED)
    kind = str(params.get('kind') or '').strip()
    if kind:
        if kind not in LogisticsExpense.Kind.values:
            raise ValidationError({'kind': '无效的费用类型。'})
        qs = qs.filter(kind=kind)
    carrier = str(params.get('carrier') or '').strip()
    if carrier:
        qs = qs.filter(carrier__icontains=carrier)
    project_param = str(params.get('project') or '').strip()
    if project_param:
        if project_param == 'public':
            qs = qs.filter(project__isnull=True)
        else:
            qs = qs.filter(project_id=identity(project_param, 'project'))
    search = str(params.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(carrier__icontains=search)
            | Q(waybill_no__icontains=search)
            | Q(description__icontains=search)
            | Q(note__icontains=search)
            | Q(project__code__icontains=search)
            | Q(project__name__icontains=search)
        )
    return qs.order_by('-ship_date', '-pk')


def listing(user, params):
    require_role(user, PURCHASE_MONEY_READERS)
    qs = _filtered(user, params)
    try:
        page, size = max(1, int(params.get('page', 1))), max(1, min(200, int(params.get('page_size', 20))))
    except (TypeError, ValueError):
        raise ValidationError('页码与每页条数须为正整数。') from None
    active = qs.exclude(status=LogisticsExpense.Status.CANCELLED)
    totals = active.aggregate(
        total=Sum('amount'),
        pm_review=Sum('amount', filter=Q(status=LogisticsExpense.Status.PM_REVIEW)),
        approved=Sum('amount', filter=Q(status=LogisticsExpense.Status.APPROVED)),
        paid=Sum('amount', filter=Q(status=LogisticsExpense.Status.PAID)),
    )
    carriers = sorted({c for c in qs.values_list('carrier', flat=True).distinct() if c})
    start = (page - 1) * size
    return {
        'count': qs.count(),
        'page': page,
        'page_size': size,
        'total_amount': f'{rounded(totals["total"] or ZERO):.2f}',
        'pm_review_amount': f'{rounded(totals["pm_review"] or ZERO):.2f}',
        'approved_amount': f'{rounded(totals["approved"] or ZERO):.2f}',
        'paid_amount': f'{rounded(totals["paid"] or ZERO):.2f}',
        'carriers': carriers,
        'results': [serialize(row) for row in qs[start : start + size]],
    }


def export(user, params):
    require_role(user, PURCHASE_MONEY_READERS)
    rows = _filtered(user, params)
    tabular.check_export_size(rows.count())
    data = [
        [
            row.pk,
            KIND_LABELS.get(row.kind, row.kind),
            str(row.ship_date),
            row.billing_month,
            row.carrier,
            row.waybill_no,
            f'{row.project.code} {row.project.name}' if row.project_id else '公司公共',
            f'{row.amount:.2f}',
            row.description,
            STATUS_LABELS.get(row.status, row.status),
            _person(row.created_by),
            _person(row.reviewed_by),
            _person(row.paid_by),
            row.note,
        ]
        for row in rows
    ]
    fmt = str(params.get('file_format') or 'xlsx').lower()
    return tabular.document('logistics-expenses', EXPORT_COLUMNS, data, fmt, numeric={7}, sheet_name='快递与物流费')


def _clean_values(user, data):
    fields(
        data,
        {'kind', 'ship_date', 'billing_month', 'carrier', 'waybill_no', 'project', 'amount', 'description', 'note'},
    )
    raw_kind = str(data.get('kind') or LogisticsExpense.Kind.COURIER).strip()
    kind = KIND_ALIASES.get(raw_kind, raw_kind)
    if kind not in LogisticsExpense.Kind.values:
        raise ValidationError({'kind': '费用类型请选择「快递费」或「物流货运」。'})
    ship_date = event_date(data, 'ship_date')
    raw_month = str(data.get('billing_month') or '').strip()
    billing_month = raw_month or f'{ship_date:%Y-%m}'
    if not MONTH_RE.match(billing_month):
        raise ValidationError({'billing_month': '账期月份格式应为 YYYY-MM。'})
    carrier = text(data, 'carrier', maximum=120)
    waybill_no = text(data, 'waybill_no', default='', maximum=80)
    amount = number(data.get('amount'), 'amount', places=2, positive=True)
    description = text(data, 'description', maximum=200)
    note = text(data, 'note', default='', maximum=500)
    project = None
    raw_project = data.get('project')
    if raw_project not in (None, ''):
        project = Project.objects.filter(pk=identity(raw_project, 'project')).first()
        if project is None or not project_allowed(user, project, SUPPLIER_CHECKERS):
            raise ValidationError({'project': '所选项目不存在或无权操作。'})
        if project.is_stock_pool:
            raise ValidationError({'project': '公共备库不能直接挂快递或物流费，留空项目即可归入公司公共费用。'})
        state(project, {'active', 'delivering', 'warranty'})
    return {
        'kind': kind,
        'ship_date': ship_date,
        'billing_month': billing_month,
        'carrier': carrier,
        'waybill_no': waybill_no,
        'project': project,
        'amount': amount,
        'description': description,
        'note': note,
    }


def _materialize_cost(user, row):
    """采购经理复核通过后落入唯一费用源：有项目生成 Entry(expense)，无项目生成 CompanyExpense。"""
    kind_label = KIND_LABELS.get(row.kind, row.kind)
    wb = f'（运单 {row.waybill_no}）' if row.waybill_no else ''
    title = f'[{kind_label}] {row.carrier} · {row.description}{wb}'[:150]
    if row.project_id:
        project = Project.objects.select_for_update().get(pk=row.project_id)
        state(project, {'active', 'delivering', 'warranty'})
        entry = save(
            Entry(
                project=project,
                kind='expense',
                title=title,
                amount=row.amount,
                due_date=row.ship_date,
            ),
            user,
        )
        row.entry = entry
        row.company_expense = None
        boss_approval.request_payment(user, [(entry, entry.amount)])
    else:
        comp = save(
            CompanyExpense(
                category=CompanyExpense.Category.OTHER,
                title=title,
                amount=row.amount,
                date=row.ship_date,
                payee=row.carrier,
                note=f'采购物流费 #{row.pk}（{row.billing_month}）{f" · {row.note}" if row.note else ""}'[:500],
            ),
            user,
        )
        row.company_expense = comp
        row.entry = None
        boss_approval.expense_created(user, comp)


def create(actor, key, data):
    """采购员或采购经理登记快递/物流费（导入也复用此服务）：
    - 采购员或管理员登记 -> 待采购经理复核（不落入项目成本或公司费用）；
    - 采购经理本人登记 -> 视为已复核通过，直接生成唯一项目费用或公司费用并进入待财务付款。
    """

    def execute(user):
        values = _clean_values(user, data)
        if values['waybill_no']:
            dup = (
                LogisticsExpense.objects.exclude(status=LogisticsExpense.Status.CANCELLED)
                .filter(carrier=values['carrier'], waybill_no=values['waybill_no'])
                .first()
            )
            if dup is not None:
                raise Conflict(f'该承运商运单号「{values["waybill_no"]}」已登记（记录 #{dup.pk}），请核对勿重复录入。')
        is_pm = has_role(user, BUSINESS_PURCHASE_MANAGER)
        custom = approval_flows.is_configured('logistics_expense')
        row = LogisticsExpense(
            **values,
            status=(
                LogisticsExpense.Status.PM_REVIEW
                if custom
                else (LogisticsExpense.Status.APPROVED if is_pm else LogisticsExpense.Status.PM_REVIEW)
            ),
            reviewed_by=None if custom else (user if is_pm else None),
            reviewed_at=None if custom else (timezone.now() if is_pm else None),
            review_note='' if custom else ('采购经理登记并复核' if is_pm else ''),
        )
        row = save(row, user)
        if custom:
            inst = approval_flows.start(
                user, 'logistics_expense', f'logisticsexpense:{row.pk}', amount=row.amount, project=row.project
            )
            if inst is not None and inst.status == 'approved':
                row.status = LogisticsExpense.Status.APPROVED
                row.reviewed_by = user
                row.reviewed_at = timezone.now()
                row.review_note = '发起人具备复核权限，自动通过'
                _materialize_cost(user, row)
                row = save(row, user)
        elif is_pm:
            _materialize_cost(user, row)
            row = save(row, user)
        audit(
            user,
            'logistics.create',
            row,
            kind=row.kind,
            carrier=row.carrier,
            waybill_no=row.waybill_no,
            project=row.project_id,
            amount=str(row.amount),
            status=row.status,
        )
        return serialize(row)

    return perform(
        actor=actor,
        key=key,
        operation='logistics.create',
        payload=data,
        authorize=lambda user: require_role(user, SUPPLIER_CHECKERS),
        execute=execute,
    )


def edit(actor, key, expense_id, data):
    """修改待复核或被退回的快递/物流费，修改后重新进入待采购经理复核（采购经理修改直接生效）。"""
    eid = identity(expense_id, 'logistics_expense')

    def execute(user):
        row = LogisticsExpense.objects.select_for_update().filter(pk=eid).first()
        if row is None:
            raise ValidationError('快递/物流费记录不存在。')
        if row.status not in {LogisticsExpense.Status.PM_REVIEW, LogisticsExpense.Status.REJECTED}:
            raise Conflict('仅待采购经理复核或已退回的记录允许修改。')
        if row.created_by_id != user.pk and not has_role(user, BUSINESS_PURCHASE_MANAGER):
            raise PermissionDenied('仅原登记人或采购经理可修改此记录。')
        values = _clean_values(user, data)
        if values['waybill_no']:
            dup = (
                LogisticsExpense.objects.exclude(status=LogisticsExpense.Status.CANCELLED)
                .exclude(pk=row.pk)
                .filter(carrier=values['carrier'], waybill_no=values['waybill_no'])
                .first()
            )
            if dup is not None:
                raise Conflict(f'该承运商运单号「{values["waybill_no"]}」已登记（记录 #{dup.pk}），请勿重复。')
        for attr, val in values.items():
            setattr(row, attr, val)
        is_pm = has_role(user, BUSINESS_PURCHASE_MANAGER)
        custom = approval_flows.is_configured('logistics_expense')
        if custom:
            row.status = LogisticsExpense.Status.PM_REVIEW
            row.reviewed_by = None
            row.reviewed_at = None
            row.review_note = ''
            row = save(row, user)
            inst = approval_flows.start(
                user, 'logistics_expense', f'logisticsexpense:{row.pk}', amount=row.amount, project=row.project
            )
            if inst is not None and inst.status == 'approved':
                row.status = LogisticsExpense.Status.APPROVED
                row.reviewed_by = user
                row.reviewed_at = timezone.now()
                row.review_note = '发起人具备复核权限，自动通过'
                _materialize_cost(user, row)
                row = save(row, user)
        else:
            row.status = LogisticsExpense.Status.APPROVED if is_pm else LogisticsExpense.Status.PM_REVIEW
            row.reviewed_by = user if is_pm else None
            row.reviewed_at = timezone.now() if is_pm else None
            row.review_note = '采购经理修改并复核' if is_pm else ''
            if is_pm:
                _materialize_cost(user, row)
            row = save(row, user)
        audit(user, 'logistics.edit', row, amount=str(row.amount), status=row.status)
        return serialize(row)

    return perform(
        actor=actor,
        key=key,
        operation='logistics.edit',
        payload={'id': eid, 'data': data},
        authorize=lambda user: require_role(user, SUPPLIER_CHECKERS),
        execute=execute,
    )


def _extract_ids(data):
    ids = data.get('ids')
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
        raise ValidationError({'ids': '请选择 1 至 200 条记录。'})
    parsed = [identity(value, 'ids') for value in ids]
    if len(set(parsed)) != len(parsed):
        raise ValidationError({'ids': '所选记录重复，请刷新后重试。'})
    return sorted(parsed)


def review(actor, key, data):
    """采购经理单笔或批量复核通过：落入唯一项目费用 Entry 或公司费用 CompanyExpense，流转至财务付款。"""

    def execute(user):
        fields(data, {'ids', 'reason'})
        ids = _extract_ids(data)
        reason = text(data, 'reason', default='') or '采购经理复核通过'
        rows = list(LogisticsExpense.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
        if len(rows) != len(ids):
            raise ValidationError({'ids': '有记录不存在，请刷新后重试。'})
        not_waiting = [r.pk for r in rows if r.status != LogisticsExpense.Status.PM_REVIEW]
        if not_waiting:
            raise Conflict('所选记录包含非待复核状态，请刷新后重试。')
        now = timezone.now()
        # 按主键顺序先锁涉及的项目，防止并发与结项冲突。
        project_ids = sorted({r.project_id for r in rows if r.project_id})
        if project_ids:
            list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by('pk'))
        done = []
        for row in rows:
            inst = approval_flows.active_instance(f'logisticsexpense:{row.pk}')
            all_done = True
            if inst is not None and inst.status == 'pending':
                ok, err = approval_flows.can_approve(user, inst, project=row.project)
                if not ok:
                    raise PermissionDenied(err)
                all_done, _, _, _ = approval_flows.advance(user, inst, note=reason, project=row.project)
            if all_done:
                row.status = LogisticsExpense.Status.APPROVED
                row.reviewed_by = user
                row.reviewed_at = now
                row.review_note = reason
                _materialize_cost(user, row)
            else:
                row.review_note = reason
            row = save(row, user)
            audit(
                user,
                'logistics.review',
                row,
                project=row.project_id,
                entry=row.entry_id,
                company_expense=row.company_expense_id,
                amount=str(row.amount),
                reason=reason,
            )
            done.append(serialize(row))
        return {'count': len(done), 'results': done}

    review_roles = (
        (BUSINESS_PURCHASE_MANAGER | BUSINESS_MANAGERS | BUSINESS_FINANCE)
        if approval_flows.is_configured('logistics_expense')
        else BUSINESS_PURCHASE_MANAGER
    )
    return perform(
        actor=actor,
        key=key,
        operation='logistics.review',
        payload=data,
        authorize=lambda user: require_role(user, review_roles),
        execute=execute,
    )


def reject(actor, key, data):
    """采购经理单笔或批量退回待复核的快递/物流费（原因必填）。"""

    def execute(user):
        fields(data, {'ids', 'reason'})
        ids = _extract_ids(data)
        reason = text(data, 'reason', maximum=500)
        rows = list(LogisticsExpense.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
        if len(rows) != len(ids):
            raise ValidationError({'ids': '有记录不存在，请刷新后重试。'})
        if any(r.status != LogisticsExpense.Status.PM_REVIEW for r in rows):
            raise Conflict('仅待采购经理复核的记录可退回，请刷新。')
        now = timezone.now()
        done = []
        for row in rows:
            inst = approval_flows.active_instance(f'logisticsexpense:{row.pk}')
            if inst is not None and inst.status == 'pending':
                ok, err = approval_flows.can_approve(user, inst, project=row.project)
                if not ok:
                    raise PermissionDenied(err)
            row.status = LogisticsExpense.Status.REJECTED
            row.reviewed_by = user
            row.reviewed_at = now
            row.review_note = reason
            row = save(row, user)
            approval_flows.close(user, f'logisticsexpense:{row.pk}', status='rejected', note=reason)
            audit(user, 'logistics.reject', row, reason=reason)
            done.append(serialize(row))
        return {'count': len(done), 'results': done}

    review_roles = (
        (BUSINESS_PURCHASE_MANAGER | BUSINESS_MANAGERS | BUSINESS_FINANCE)
        if approval_flows.is_configured('logistics_expense')
        else BUSINESS_PURCHASE_MANAGER
    )
    return perform(
        actor=actor,
        key=key,
        operation='logistics.reject',
        payload=data,
        authorize=lambda user: require_role(user, review_roles),
        execute=execute,
    )


def cancel(actor, key, data):
    """作废未付款的快递/物流费：
    - 待复核/已退回：原登记采购员或采购经理可作废；
    - 待财务付款（已生成费用源但未付款）：采购经理或财务可作废，并同步取消关联的项目费用或公司费用，确保成本一致。
    """

    def execute(user):
        fields(data, {'ids', 'reason'})
        ids = _extract_ids(data)
        reason = text(data, 'reason', maximum=500)
        rows = list(
            LogisticsExpense.objects.select_for_update(of=('self',))
            .select_related('entry', 'company_expense', 'project')
            .filter(pk__in=ids)
            .order_by('pk')
        )
        if len(rows) != len(ids):
            raise ValidationError({'ids': '有记录不存在，请刷新后重试。'})
        is_pm = has_role(user, BUSINESS_PURCHASE_MANAGER)
        is_fin = has_role(user, BUSINESS_FINANCE)
        for row in rows:
            if row.status in {LogisticsExpense.Status.PAID, LogisticsExpense.Status.CANCELLED}:
                raise Conflict('已付款或已作废的记录不能直接作废。')
            if row.status == LogisticsExpense.Status.APPROVED and not (is_pm or is_fin):
                raise PermissionDenied('已由采购经理复核通过的记录须由采购经理或财务作废。')
            if row.status in {LogisticsExpense.Status.PM_REVIEW, LogisticsExpense.Status.REJECTED}:
                if row.created_by_id != user.pk and not is_pm:
                    raise PermissionDenied('仅原登记人或采购经理可作废待复核记录。')
        # 锁项目并同步取消底层费用源。
        project_ids = sorted({r.project_id for r in rows if r.project_id})
        if project_ids:
            list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by('pk'))
        done = []
        for row in rows:
            if row.entry_id:
                entry = Entry.objects.select_for_update().get(pk=row.entry_id)
                if entry.payments.exists():
                    raise Conflict(f'记录 #{row.pk} 关联的项目费用已有付款记录，请先冲销付款后再作废。')
                if entry.project.status == 'closed':
                    raise Conflict('关联项目已结项，请先重新打开项目后再作废。')
                entry.cancelled = True
                entry.credit_amount = entry.amount
                save(entry, user)
                boss_approval.entry_closed(user, entry, f'物流费作废：{reason}')
            if row.company_expense_id:
                comp = CompanyExpense.objects.select_for_update().get(pk=row.company_expense_id)
                if comp.bank_matches.filter(reversal_of__isnull=True, reversal__isnull=True).exists():
                    raise Conflict(f'记录 #{row.pk} 关联的公司费用已核销银行流水，请先撤销银行匹配后再作废。')
                comp.cancelled = True
                comp.cancel_reason = f'物流费作废：{reason}'[:500]
                save(comp, user)
                boss_approval.target_closed(user, comp, f'物流费作废：{reason}')
            row.status = LogisticsExpense.Status.CANCELLED
            row.cancel_reason = reason
            row = save(row, user)
            audit(user, 'logistics.cancel', row, reason=reason)
            done.append(serialize(row))
        return {'count': len(done), 'results': done}

    return perform(
        actor=actor,
        key=key,
        operation='logistics.cancel',
        payload=data,
        authorize=lambda user: require_role(user, SUPPLIER_CHECKERS | BUSINESS_FINANCE),
        execute=execute,
    )


def pay(actor, key, data):
    """财务对公单笔或批量合并付款快递/物流费，支持直接关联一笔银行支出流水同步核销。

    - 有项目记录：在关联的项目费用 Entry 下登记 Payment；若选了银行流水，同时生成 BankMatch 核销该付款。
    - 无项目公共记录：若选了银行流水，直接生成 BankMatch 核销该 CompanyExpense；未选银行流水则记录已线下付款。
    - 全部校验和入账在同一事务内原子完成，绝不重复计入成本或重复扣减银行余额。
    """

    def execute(user):
        fields(data, {'ids', 'date', 'method', 'account', 'reference', 'bank_record', 'reason'})
        ids = _extract_ids(data)
        pay_date = event_date(data, 'date') if data.get('date') else timezone.localdate()
        method = text(data, 'method', default='bank', maximum=30)
        if method not in {'bank', 'bank_acceptance', 'commercial_acceptance', 'cash', 'other'}:
            raise ValidationError({'method': '请选择有效的结算方式。'})
        account = text(data, 'account', default='', maximum=100)
        reference = text(data, 'reference', default='', maximum=120)
        reason = text(data, 'reason', default='') or '财务对公支付快递/物流费'
        bank_id = identity(data['bank_record'], 'bank_record') if data.get('bank_record') not in (None, '') else None

        # 先按统一锁序锁项目，再锁银行账户和流水行，再锁快递费和费用源。
        rows_preview = list(LogisticsExpense.objects.filter(pk__in=ids).order_by('pk'))
        if len(rows_preview) != len(ids):
            raise ValidationError({'ids': '有记录不存在，请刷新后重试。'})
        project_ids = sorted({r.project_id for r in rows_preview if r.project_id})
        if project_ids:
            list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by('pk'))

        bank = None
        if bank_id is not None:
            bank_ref = BankRecord.objects.filter(pk=bank_id).first()
            if bank_ref is None:
                raise ValidationError({'bank_record': '所选银行流水不存在。'})
            bank_identity.lock_accounts([bank_ref.account])
            bank = BankRecord.objects.select_for_update().get(pk=bank_ref.pk)
            banking.check_review(bank)
            if bank.void_reason or bank.amount >= ZERO:
                raise Conflict('仅有效的银行支出流水可用于核销物流费付款。')
            method = 'bank'
            account = bank.account
            reference = bank.reference
            pay_date = bank.date

        rows = list(
            LogisticsExpense.objects.select_for_update(of=('self',))
            .select_related('entry', 'company_expense', 'project')
            .filter(pk__in=ids)
            .order_by('pk')
        )
        if any(r.status != LogisticsExpense.Status.APPROVED for r in rows):
            raise Conflict('仅「待财务付款」状态的记录可办理付款，请刷新。')
        total = sum((r.amount for r in rows), ZERO)
        if bank is not None:
            left = banking.remaining(bank)
            if total > left:
                raise Conflict(f'所选快递/物流费合计 {total:.2f} 元超过该银行流水未匹配余额 {left:.2f} 元。')

        # 校验总经理大额审批（复用项目费用和公司费用的统一口径）。
        entry_pairs = []
        for r in rows:
            if r.entry_id:
                entry = Entry.objects.select_for_update().get(pk=r.entry_id)
                if entry.cancelled:
                    raise Conflict(f'记录 #{r.pk} 关联的项目费用已取消，不能付款。')
                if entry.payments.exists():
                    raise Conflict(f'记录 #{r.pk} 关联的项目费用已有付款流水，请勿重复付款。')
                entry_pairs.append((entry, r.amount))
        if entry_pairs:
            boss_approval.require_payment(user, entry_pairs)

        now = timezone.now()
        done = []
        for r in rows:
            payment = None
            if r.entry_id:
                entry = Entry.objects.select_for_update().get(pk=r.entry_id)
                payment = save(
                    Payment(
                        entry=entry,
                        amount=r.amount,
                        date=pay_date,
                        method=method,
                        account=account,
                        reference=reference,
                        reason=f'物流费付款 #{r.pk}：{reason}'[:500],
                    ),
                    user,
                )
                if bank is not None:
                    save(
                        BankMatch(
                            bank=bank,
                            payment=payment,
                            amount=r.amount,
                            reason=f'物流费核销 #{r.pk}：{reason}'[:500],
                        ),
                        user,
                    )
            elif r.company_expense_id:
                comp = CompanyExpense.objects.select_for_update().get(pk=r.company_expense_id)
                if comp.cancelled:
                    raise Conflict(f'记录 #{r.pk} 关联的公司费用已取消，不能付款。')
                if bank is not None:
                    matched = comp.bank_matches.aggregate(v=Sum('amount'))['v'] or ZERO
                    if matched + r.amount > comp.amount:
                        raise Conflict(f'记录 #{r.pk} 关联的公司费用已核销，请勿重复核销。')
                    save(
                        BankMatch(
                            bank=bank,
                            company_expense=comp,
                            amount=r.amount,
                            reason=f'公共物流费核销 #{r.pk}：{reason}'[:500],
                        ),
                        user,
                    )
            r.status = LogisticsExpense.Status.PAID
            r.paid_by = user
            r.paid_at = now
            r.pay_note = reason
            r.payment = payment
            r.bank_record = bank
            r = save(r, user)
            audit(
                user,
                'logistics.pay',
                r,
                amount=str(r.amount),
                method=method,
                payment=payment.pk if payment else None,
                bank_record=bank.pk if bank else None,
                reason=reason,
            )
            done.append(serialize(r))
        return {'count': len(done), 'paid_total': f'{total:.2f}', 'results': done}

    return perform(
        actor=actor,
        key=key,
        operation='logistics.pay',
        payload=data,
        authorize=lambda user: require_role(user, BUSINESS_FINANCE),
        execute=execute,
    )


def carrier_summary(user, params):
    """按承运商与账期月份汇总，便于采购经理复核月结账单与财务一键合并付款。"""
    require_role(user, PURCHASE_MONEY_READERS)
    qs = _filtered(user, params).exclude(status=LogisticsExpense.Status.CANCELLED)
    groups = defaultdict(
        lambda: {
            'count': 0,
            'total': ZERO,
            'pm_review': ZERO,
            'approved': ZERO,
            'paid': ZERO,
            'projects': set(),
            'public_count': 0,
        }
    )
    for row in qs:
        key_pair = (row.billing_month, row.carrier)
        g = groups[key_pair]
        g['count'] += 1
        g['total'] += row.amount
        if row.status == LogisticsExpense.Status.PM_REVIEW:
            g['pm_review'] += row.amount
        elif row.status == LogisticsExpense.Status.APPROVED:
            g['approved'] += row.amount
        elif row.status == LogisticsExpense.Status.PAID:
            g['paid'] += row.amount
        if row.project_id:
            g['projects'].add(row.project.code)
        else:
            g['public_count'] += 1
    rows = [
        {
            'billing_month': month,
            'carrier': carrier,
            'count': g['count'],
            'project_count': len(g['projects']),
            'public_count': g['public_count'],
            'total': f'{rounded(g["total"]):.2f}',
            'pm_review': f'{rounded(g["pm_review"]):.2f}',
            'approved': f'{rounded(g["approved"]):.2f}',
            'paid': f'{rounded(g["paid"]):.2f}',
        }
        for (month, carrier), g in sorted(
            groups.items(), key=lambda pair: (pair[0][0], -pair[1]['total']), reverse=True
        )
    ]
    return {'results': rows}


def match_bank(actor, key, data):
    """财务为已付款入账、尚未关联银行流水的快递/物流费补核销银行支出流水（支持单笔或批量合并核销）。

    - 绝不重复生成 Payment 或重复计入项目成本/公司费用，仅在原付款或公司费用上建立 BankMatch 核销关系。
    - 全程按全局锁序（项目 → 银行账户 → 银行流水 → 物流费 → 付款/公司费用）原子校验并落账。
    """

    def execute(user):
        fields(data, {'ids', 'bank_record', 'reason'})
        ids = _extract_ids(data)
        if data.get('bank_record') in (None, ''):
            raise ValidationError({'bank_record': '请选择要核销的银行支出流水。'})
        bank_id = identity(data['bank_record'], 'bank_record')
        reason = text(data, 'reason', default='') or '财务补核销物流费银行流水'

        rows_preview = list(LogisticsExpense.objects.filter(pk__in=ids).order_by('pk'))
        if len(rows_preview) != len(ids):
            raise ValidationError({'ids': '有记录不存在，请刷新后重试。'})
        project_ids = sorted({r.project_id for r in rows_preview if r.project_id})
        if project_ids:
            list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by('pk'))

        bank_ref = BankRecord.objects.filter(pk=bank_id).first()
        if bank_ref is None:
            raise ValidationError({'bank_record': '所选银行流水不存在。'})
        bank_identity.lock_accounts([bank_ref.account])
        bank = BankRecord.objects.select_for_update().get(pk=bank_ref.pk)
        banking.check_review(bank)
        if bank.void_reason or bank.amount >= ZERO:
            raise Conflict('仅有效的银行支出流水可用于核销物流费。')

        rows = list(
            LogisticsExpense.objects.select_for_update(of=('self',))
            .select_related('entry', 'company_expense', 'payment', 'project')
            .filter(pk__in=ids)
            .order_by('pk')
        )
        if any(r.status != LogisticsExpense.Status.PAID for r in rows):
            raise Conflict('仅「已付款入账」状态的记录可补核销银行流水，待付款记录请直接点击「付款」。')

        targets = []
        for r in rows:
            if r.payment_id:
                payment = Payment.objects.select_for_update().get(pk=r.payment_id)
                if Payment.objects.filter(reversal_of=payment).exists():
                    raise Conflict(f'记录 #{r.pk} 关联的付款已被冲销，不能核销银行流水。')
                matched = payment.bank_matches.aggregate(v=Sum('amount'))['v'] or ZERO
                if matched + r.amount > payment.amount:
                    raise Conflict(f'记录 #{r.pk} 已核销银行流水，请勿重复核销。')
                targets.append((r, payment, None))
            elif r.company_expense_id:
                comp = CompanyExpense.objects.select_for_update().get(pk=r.company_expense_id)
                if comp.cancelled:
                    raise Conflict(f'记录 #{r.pk} 关联的公司费用已取消，不能核销银行流水。')
                matched = comp.bank_matches.aggregate(v=Sum('amount'))['v'] or ZERO
                if matched + r.amount > comp.amount:
                    raise Conflict(f'记录 #{r.pk} 关联的公司费用已核销银行流水，请勿重复核销。')
                targets.append((r, None, comp))
            else:
                raise Conflict(f'记录 #{r.pk} 缺少对应的付款或公司费用单据，无法核销银行流水。')

        total = sum((r.amount for r in rows), ZERO)
        left = banking.remaining(bank)
        if total > left:
            raise Conflict(f'所选快递/物流费合计 {total:.2f} 元超过该银行流水未匹配余额 {left:.2f} 元。')

        done = []
        for r, payment, comp in targets:
            if payment is not None:
                save(
                    BankMatch(
                        bank=bank,
                        payment=payment,
                        amount=r.amount,
                        reason=f'物流费核销 #{r.pk}：{reason}'[:500],
                    ),
                    user,
                )
            else:
                save(
                    BankMatch(
                        bank=bank,
                        company_expense=comp,
                        amount=r.amount,
                        reason=f'公共物流费核销 #{r.pk}：{reason}'[:500],
                    ),
                    user,
                )
            r.bank_record = bank
            r = save(r, user)
            audit(
                user,
                'logistics.match_bank',
                r,
                amount=str(r.amount),
                payment=payment.pk if payment else None,
                company_expense=comp.pk if comp else None,
                bank_record=bank.pk,
                reason=reason,
            )
            done.append(serialize(r))
        return {'count': len(done), 'matched_total': f'{total:.2f}', 'bank_record': bank.pk, 'results': done}

    return perform(
        actor=actor,
        key=key,
        operation='logistics.match_bank',
        payload=data,
        authorize=lambda user: require_role(user, BUSINESS_FINANCE),
        execute=execute,
    )


def _carrier_keywords(carrier):
    raw = str(carrier or '').strip()
    if not raw:
        return []
    tokens = [raw]
    core = raw
    for noise in _CARRIER_NOISE:
        core = core.replace(noise, '')
    core = core.strip('()（）·- ')
    if len(core) >= 2 and core != raw:
        tokens.append(core)
    return tokens


MAX_SEARCH_AMOUNT = Decimal('999999999999.99')


def _parse_optional_amount(raw):
    text_val = str(raw or '').strip().replace('¥', '').replace('￥', '').replace(',', '').lstrip('-')
    if not text_val:
        return None
    try:
        val = Decimal(text_val)
    except InvalidOperation:
        return None
    if not val.is_finite() or val <= ZERO or val > MAX_SEARCH_AMOUNT:
        return None
    if isinstance(val.as_tuple().exponent, int) and val.as_tuple().exponent < -2:
        return None
    return val


def bank_options(user, params=None):
    """返回财务可用的待核销银行支出流水列表（支持搜索、承运商/金额优先排序与分页，不截断历史流水）。"""
    require_role(user, BUSINESS_FINANCE)
    params = params or {}
    try:
        page = max(1, int(params.get('page', 1)))
        size = max(1, min(200, int(params.get('page_size', 50))))
    except (TypeError, ValueError):
        raise ValidationError('页码与每页条数须为正整数。') from None

    qs = (
        banking.with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False, amount__lt=ZERO))
        .filter(net_remaining__gt=ZERO)
        .annotate(date_text=Cast('date', CharField()))
    )

    search = str(params.get('search') or '').strip()
    if search:
        search_q = (
            Q(counterparty__icontains=search)
            | Q(reference__icontains=search)
            | Q(account__icontains=search)
            | Q(reason__icontains=search)
            | Q(date_text__icontains=search)
        )
        search_amount = _parse_optional_amount(search)
        if search_amount is not None:
            search_q |= Q(amount=-search_amount) | Q(net_remaining=search_amount)
        qs = qs.filter(search_q)

    order_fields = []
    carrier_tokens = _carrier_keywords(params.get('carrier'))
    if carrier_tokens:
        carrier_q = Q()
        for token in carrier_tokens:
            carrier_q |= Q(counterparty__icontains=token) | Q(reason__icontains=token)
        qs = qs.annotate(
            carrier_rank=Case(When(carrier_q, then=Value(0)), default=Value(1), output_field=IntegerField())
        )
        order_fields.append('carrier_rank')

    target_amount = _parse_optional_amount(params.get('amount'))
    if target_amount is not None:
        qs = qs.annotate(
            abs_amount=Abs(F('amount')),
            exact_amount_rank=Case(
                When(Q(abs_amount=target_amount) | Q(net_remaining=target_amount), then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            enough_rank=Case(
                When(net_remaining__gte=target_amount, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
        )
        order_fields.extend(['exact_amount_rank', 'enough_rank'])

    order_fields.extend(['-date', '-id'])
    qs = qs.order_by(*order_fields)

    total = qs.count()
    start = (page - 1) * size
    banks = list(qs[start : start + size])
    has_next = start + len(banks) < total
    return {
        'count': total,
        'page': page,
        'page_size': size,
        'next': has_next,
        'results': [
            {
                'id': b.pk,
                'name': f'{b.date} · {b.counterparty or "无户名"}',
                'detail': f'支出 ¥{abs(b.amount):.2f}（剩余 ¥{b.net_remaining:.2f}）· {b.reference}',
                'date': str(b.date),
                'account': b.account,
                'reference': b.reference,
                'counterparty': b.counterparty,
                'amount': f'{abs(b.amount):.2f}',
                'remaining': f'{b.net_remaining:.2f}',
                'label': f'{b.date} · {b.counterparty or "无户名"} · 支出 ¥{abs(b.amount):.2f}（剩余 ¥{b.net_remaining:.2f}）· {b.reference}',
            }
            for b in banks
        ],
    }
