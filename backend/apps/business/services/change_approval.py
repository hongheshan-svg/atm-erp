"""一个人就能改掉的重要事项，启用后要总经理批准：调薪和假期调账、应收到期日往后延、协议价、调高预算、冲销作废、管理员的重要操作。

接在统一写入入口（core.actions.perform）上，不用逐个改业务服务：

- 先照常试办一遍，填错的当场退回；确实属于要批的改动，就撤回这次写入，存成一条待批申请。
- 批准后按原申请、以申请人的账号重新办一遍，权限、锁账和版本照常校验；期间单据变过的办不成，总经理会看到原因。
- 试办产生的写入、通知都随保存点一起撤回。
- 删除、清空、恢复备份和整份撤销不自动办：批准后 24 小时内由申请人再操作一次，内容必须和申请时一样。
- 总经理本人办理不用批；公司没有在用的总经理账号时不启用，免得没人能批。
"""

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import ADMIN, has_role

from ..models import BossApproval, Entry, HRCompensationProfile, Item, Partner, Payment, Project
from .common import save
from .procurement_rules import rules

_running = ContextVar('change_approval_running', default=False)
REDO_HOURS = 24
# 能审批或经手钱的岗位：给人加上这些岗位要总经理批。
SENSITIVE_ROLES = {'general_manager', 'admin', 'finance', 'manager', 'purchase_manager'}
PROFILE_LABELS = {
    'base_salary': '底薪',
    'position_allowance': '岗位津贴',
    'fixed_allowance': '固定补贴',
    'performance_base': '绩效基数',
    'overtime_base': '加班基数',
    'travel_allowance_per_day': '出差补贴/天',
    'sick_leave_deduction_rate': '病假扣款%',
    'late_deduction_per_time': '迟到扣款/次',
    'early_leave_deduction_per_time': '早退扣款/次',
    'missing_card_deduction_per_time': '缺卡扣款/次',
    'social_security_personal': '个人社保',
    'housing_fund_personal': '个人公积金',
    'social_security_company': '公司社保',
    'housing_fund_company': '公司公积金',
    'other_fixed_deduction': '其他扣款',
}


class PendingApproval(Conflict):
    """已经存成申请、没有生效。用 409 返回：旧页面和聊天助手都不会误报“已保存”。"""

    def __init__(self, message):
        super().__init__({'detail': message, 'pending_approval': True})


@contextmanager
def running():
    """按批准过的申请办理时不再拦。"""
    token = _running.set(True)
    try:
        yield
    finally:
        _running.reset(token)


def login_reset(user):
    """密码刚被别人重设过：可能不是本人在用，24 小时内不能批或直接办重要改动，让总经理有时间发现。"""
    return (
        AuditLog.objects.filter(
            operation='user.update',
            resource=f'user:{user.pk}',
            detail__login_reset=True,
            created_at__gte=timezone.now() - timedelta(hours=REDO_HOURS),
        )
        .exclude(actor=user)
        .exists()
    )


def required(user, switch):
    from .boss_approval import has_boss, is_boss

    if _running.get() or not rules()[switch] or not has_boss():
        return False
    return not is_boss(user) or (bool(rules()['boss_admin']) and login_reset(user))


def _name(pk):
    person = get_user_model().objects.filter(pk=pk).first()
    return (person.display_name or person.username) if person else '员工'


def _pk(log):
    return int(log.resource.rpartition(':')[2])


# ---- 各事项：试办后根据留痕判断要不要批，返回 (标题, 说明)；不用批返回 None ----


def _profile(user, payload, logs, before):
    current = HRCompensationProfile.objects.get(employee=logs[-1].detail['employee'])
    changes = []
    for name, label in PROFILE_LABELS.items():
        old, new = before.get(name), getattr(current, name)
        if old != new and (before or new):
            changes.append(f'{label} {"未设" if old is None else old} → {"未设" if new is None else new}')
    person = _name(current.employee_id)
    own = '（申请人改自己的）' if current.employee_id == user.pk else ''
    return f'{person} 薪资调整{own}', '；'.join([*changes, f'生效日期 {current.effective_date}', current.note])


def _profile_before(payload):
    profile = HRCompensationProfile.objects.filter(employee=payload['data'].get('employee')).first()
    return {name: getattr(profile, name) for name in PROFILE_LABELS} if profile else {}


def _quota(user, payload, logs, before):
    d = logs[-1].detail
    old = d['before'] or {}
    own = '（申请人改自己的）' if d['employee'] == user.pk else ''
    return (
        f'{_name(d["employee"])} {d["year"]} 年假额度{own}',
        f'当年 {old.get("annual_days", "未设")} → {d["annual_days"]} 天，结转 {old.get("carryover_days", "未设")} → '
        f'{d["carryover_days"]} 天。{d["note"]}',
    )


def _quota_batch(user, payload, logs, before):
    d = logs[-1].detail
    if not d['created_count']:
        return None
    return f'{d["year"]} 年批量设置年假', f'{d["created_count"]} 人，每人 {d["annual_days"]} 天。{d["note"]}'


def _comp_off(user, payload, logs, before):
    d = logs[-1].detail
    own = '（申请人改自己的）' if d['employee'] == user.pk else ''
    return (
        f'{_name(d["employee"])} 调休调账{own}',
        f'{Decimal(d["hours"]):+} 小时，调整后可用 {d["available_after"]} 小时。{d["reason"]}',
    )


def _due_dates(user, payload, logs, before):
    moves = []
    for log in logs:
        if log.operation == 'entry.due_date':
            moves.append((_pk(log), log.detail['before'], log.detail['after'], log.detail['reason']))
        moves += [
            (r['entry'], r['before'], r['after'], log.detail['reason']) for r in log.detail.get('receivables', [])
        ]
    # 日期是 YYYY-MM-DD，可以直接比先后；提前不用批。
    later = [move for move in moves if move[2] > move[1]]
    if not later:
        return None
    entries = Entry.objects.select_related('project').in_bulk([move[0] for move in later])
    project = entries[later[0][0]].project
    lines = [f'{entries[pk].title} {entries[pk].amount:,.2f} 元：{old} → {new}' for pk, old, new, _ in later]
    return f'{project.code} {project.name} 收款到期日延后', '；'.join([*lines, f'原因：{later[0][3]}'])


def _restart_due_dates(user, payload, logs, before):
    """撤销发货或验收后，收款到期日会按重新登记的日期再算，等于可以往后延，所以同样要批。"""
    undone = [log for log in logs if log.operation == 'entry.trigger_undo']
    if not undone:
        return None
    entries = Entry.objects.select_related('project').in_bulk([_pk(log) for log in undone])
    project = entries[_pk(undone[0])].project
    lines = [f'{row.title} {row.amount:,.2f} 元（现到期 {row.due_date}）' for row in entries.values()]
    return (
        f'{project.code} {project.name} 撤销发货或验收，收款重新起算',
        '；'.join([*lines, f'原因：{undone[0].detail["reason"]}']),
    )


def _agreement(user, payload, logs, before):
    d = logs[-1].detail
    supplier, item = Partner.objects.get(pk=d['supplier']), Item.objects.get(pk=d['item'])
    dates = f'{payload["valid_from"]} 至 {payload.get("valid_to") or "长期"}'
    return (
        f'协议价：{supplier.name} {item.code} {item.name}',
        f'单价 {d["unit_price"]} 元，{dates}。{payload.get("note") or ""}',
    )


def _budget(user, payload, logs, before):
    d = logs[-1].detail
    labels = {'materials': '材料', 'labor': '人工', 'expenses': '费用'}
    if any(value == 'None' for value in d['before'].values()):
        return None
    raised = [name for name in labels if Decimal(d['after'][name]) > Decimal(d['before'][name])]
    if not raised:
        return None
    project = Project.objects.get(pk=_pk(logs[-1]))
    lines = [f'{labels[name]} {d["before"][name]} → {d["after"][name]}' for name in raised]
    return f'{project.code} {project.name} 调高预算', '；'.join([*lines, f'原因：{d["reason"]}'])


def _reverse(user, payload, logs, before):
    source = Payment.objects.select_related('entry__project').get(pk=logs[-1].detail['original'])
    entry = source.entry
    return (
        f'冲销收付款 {abs(source.amount):,.2f} 元',
        f'{entry.project.code} {entry.title}，{source.date} 登记。原因：{payload["data"]["data"]["data"].get("reason")}',
    )


def _party(row):
    name = getattr(row, 'counterparty', '') or getattr(getattr(row, 'partner', None), 'name', '')
    return f'{name}，' if name else ''


def _unpay(user, payload, logs, before):
    d = logs[-1].detail
    return f'撤销报销核付 {d["code"]}', f'金额 {Decimal(d["amount"]):,.2f} 元。原因：{d["reason"]}'


def _void(label, model_name, number, amount):
    def describe(user, payload, logs, before):
        from django.apps import apps

        row = apps.get_model('business', model_name).objects.get(pk=_pk(logs[-1]))
        return (
            f'作废{label} {getattr(row, number) or row.pk}'[:200],
            f'{_party(row)}金额 {abs(getattr(row, amount)):,.2f} 元。原因：{logs[-1].detail["reason"]}',
        )

    return describe


def _period(user, payload, logs, before):
    d = logs[-1].detail
    if not d['before'] or (d['after'] and d['after'] >= d['before']):
        return None
    return '解锁已锁账的月份', f'锁账到 {d["before"]} → {d["after"] or "全部重开"}。原因：{d["reason"]}'


def _account(user, payload, logs, before):
    from apps.accounts.models import User

    from .boss_approval import BOSS, tell_boss

    log = logs[-1]
    d, names = log.detail, dict(User.Role.choices)
    old, new = set(d['roles']['before']), set(d['roles']['after'])
    person = _name(_pk(log))
    added = (new - old) & SENSITIVE_ROLES
    boss_touched = bool(old & BOSS) and (old != new or d.get('disabled') or d.get('wecom_changed'))
    if not added and not boss_touched:
        if old & BOSS and d['login_reset']:
            tell_boss(
                '总经理账号的密码被重设', f'{_name(user.pk)} 重设了 {person} 的登录密码。不是你要求的，请马上改密码。'
            )
        return None
    if d['login_reset']:
        raise Conflict('改岗位要总经理批准，密码不能存进申请。请把改岗位和改密码分两次保存。')
    lines = [f'岗位 {"、".join(names[r] for r in sorted(old))} → {"、".join(names[r] for r in sorted(new))}']
    lines += ['停用账号'] if d.get('disabled') else []
    lines += ['更换绑定的企业微信'] if d.get('wecom_changed') else []
    return f'{person} 的账号权限', '；'.join(lines)


def _new_account(user, payload, logs, before):
    if set(logs[-1].detail['roles']) & SENSITIVE_ROLES:
        raise Conflict(
            '新账号带有总经理、管理员、财务或经理岗位，要总经理批准。请先按“员工”建好账号，再修改岗位，修改会自动送总经理审批。'
        )
    return None


def _delete(user, payload, logs, before):
    from .deletions import RESOURCES

    if payload.get('resource') == 'tasks':
        return None
    rows = [log.detail for log in logs if log.operation == 'record.delete']
    label = RESOURCES[payload['resource']][1]
    return (
        f'删除{label} {len(payload["ids"])} 条',
        f'编号 {payload["ids"][:20]}，共 {len(rows)} 条留痕。原因：{payload["reason"]}',
    )


def _purge(user, payload, logs, before):
    return '清空模块数据', f'范围：{"、".join(payload["confirmed_modules"])}。原因：{payload["reason"]}'


def _restore(user, payload, logs, before):
    return '用备份覆盖当前全部数据', f'备份文件：{payload["archive"]}'


# ---- 批准后怎么办 ----


def _replay(operation, actor, key, p):
    from apps.accounts.api import update_account
    from apps.core import periods

    from . import (
        banking,
        bills,
        budgets,
        delivery_corrections,
        delivery_ledger,
        expenses,
        finance,
        hr_payroll,
        hr_quota,
        inquiries,
        invoices,
        procurement_rules,
        schedules,
    )

    data = p.get('data')
    return {
        'hrcompensationprofile.upsert': lambda: hr_payroll.upsert_profile(actor, key, data),
        'hrleavequota.upsert': lambda: hr_quota.upsert_annual_quota(actor, key, data),
        'hrleavequota.batch_init': lambda: hr_quota.batch_init_annual_quota(actor, key, data),
        'hrcompoff.adjust': lambda: hr_quota.adjust_comp_off(actor, key, data),
        'entry.due_date': lambda: finance.adjust_due_date(actor, key, data['entry'], data['data']),
        'delivery.ship_date': lambda: delivery_ledger.correct_ship_date(actor, key, data['delivery'], data['data']),
        'delivery.undo_accept': lambda: delivery_corrections.undo_accept(actor, key, data['delivery'], data['data']),
        'delivery.undo_ship': lambda: delivery_corrections.undo_ship(actor, key, data['delivery'], data['data']),
        'delivery.undo_finish': lambda: delivery_corrections.undo_finish(actor, key, data['delivery'], data['data']),
        'project.delay': lambda: schedules.delay(actor, key, p['sale'], data),
        'price_agreement.create': lambda: inquiries.save_agreement(actor, key, p),
        'project.budget': lambda: budgets.revise(actor, key, p['project'], data),
        'payment.reverse': lambda: finance.reverse(actor, key, data['data']['payment'], data['data']['data']),
        'expenseclaim.unpay': lambda: expenses.unpay_claim(actor, key, p['id'], {'reason': p['reason']}),
        'invoice.void': lambda: invoices.void_invoice(actor, key, p['invoice'], {'reason': p['reason']}),
        'bank.void': lambda: banking.void(actor, key, p['id'], data),
        'bill.void': lambda: bills.void(actor, key, p['id'], data),
        'period.lock': lambda: periods.configure(actor, key, p),
        'user.update': lambda: update_account(actor, key, p['user'], data),
        'company.procurement_rules': lambda: procurement_rules.save_settings(actor, p),
    }[operation]()


REDO = {'record.delete', 'module.purge', 'system.restore', 'inbox.revert'}
ADMIN_OPERATIONS = {
    'period.lock', 'user.update', 'record.delete', 'module.purge', 'system.restore', 'company.procurement_rules',
}  # fmt: skip
# 操作 → (开关, 判断)。
GUARDS = {
    'hrcompensationprofile.upsert': ('boss_people', _profile),
    'hrleavequota.upsert': ('boss_people', _quota),
    'hrleavequota.batch_init': ('boss_people', _quota_batch),
    'hrcompoff.adjust': ('boss_people', _comp_off),
    'entry.due_date': ('boss_due_date', _due_dates),
    'delivery.ship_date': ('boss_due_date', _due_dates),
    'delivery.undo_accept': ('boss_due_date', _restart_due_dates),
    'delivery.undo_ship': ('boss_due_date', _restart_due_dates),
    'delivery.undo_finish': ('boss_due_date', _restart_due_dates),
    'project.delay': ('boss_due_date', _due_dates),
    'price_agreement.create': ('boss_price_agreement', _agreement),
    'project.budget': ('boss_budget', _budget),
    'payment.reverse': ('boss_reversal', _reverse),
    'expenseclaim.unpay': ('boss_reversal', _unpay),
    'invoice.void': ('boss_reversal', _void('发票', 'Invoice', 'invoice_number', 'amount')),
    'bank.void': ('boss_reversal', _void('银行流水', 'BankRecord', 'reference', 'amount')),
    'bill.void': ('boss_reversal', _void('承兑汇票', 'AcceptanceBill', 'bill_no', 'amount')),
    'period.lock': ('boss_admin', _period),
    'user.create': ('boss_admin', _new_account),
    'user.update': ('boss_admin', _account),
    'record.delete': ('boss_admin', _delete),
    'module.purge': ('boss_admin', _purge),
    'system.restore': ('boss_admin', _restore),
}
BEFORE = {'hrcompensationprofile.upsert': _profile_before}
# 清空会写快照文件，恢复会交给升级服务，都不试办。
NO_TRIAL = {'module.purge', 'system.restore'}


def screen(user, operation, payload, execute):
    """统一写入入口在授权、查过回执以后调用，代替直接办理。"""
    if operation not in GUARDS:
        return execute(user)
    switch, describe = GUARDS[operation]
    if not required(user, switch) or (operation in REDO and take(user, operation, payload)):
        return execute(user)
    if operation in NO_TRIAL:
        return submit(user, operation, payload, *describe(user, payload, [], None))
    before = BEFORE[operation](payload) if operation in BEFORE else None
    last = AuditLog.objects.order_by('-pk').values_list('pk', flat=True).first() or 0
    point = transaction.savepoint()
    result = execute(user)
    logs = list(AuditLog.objects.filter(pk__gt=last, actor=user).order_by('pk'))
    found = describe(user, payload, logs, before)
    if found is None:
        transaction.savepoint_commit(point)
        return result
    transaction.savepoint_rollback(point)
    return submit(user, operation, payload, *found)


def review(user, operation, payload, switch, title, detail, *, again=False):
    """不经统一入口、分多次提交的操作（整份撤销）：没批准就存成申请并报出来；again 表示接着做没做完的部分。"""
    if not required(user, switch):
        return
    with transaction.atomic():
        if take(user, operation, payload, again=again):
            return
        result = submit(user, operation, payload, title, detail)
    settle(result)


def _stored(operation, payload):
    """删除、清空等只存指纹：再操作时核对内容一样就行，里面可能有密码摘要。"""
    plain = json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    if operation not in REDO:
        return plain
    return {'fingerprint': hashlib.sha256(json.dumps(plain, sort_keys=True).encode()).hexdigest()}


def take(user, operation, payload, *, again=False):
    """用掉一次已批准的申请。"""
    recent = timezone.now() - timedelta(hours=1)
    approval = (
        BossApproval.objects.select_for_update()
        .filter(
            kind=BossApproval.Kind.CHANGE,
            status=BossApproval.Status.APPROVED,
            operation=operation,
            created_by=user,
            payload=_stored(operation, payload),
            decided_at__gte=timezone.now() - timedelta(hours=REDO_HOURS),
        )
        .filter(Q(used_at__isnull=True) | Q(used_at__gte=recent) if again else Q(used_at__isnull=True))
        .order_by('-pk')
        .first()
    )
    if approval is None:
        return False
    approval.used_at = timezone.now()
    save(approval, user)
    return True


def submit(user, operation, payload, title, detail):
    """存成待批申请；同样的申请没批完前不重复提交。返回给写入回执的结果，由 settle 在提交后转成提示。"""
    from .boss_approval import _create

    stored = _stored(operation, payload)
    same = BossApproval.objects.filter(
        kind=BossApproval.Kind.CHANGE,
        status=BossApproval.Status.PENDING,
        operation=operation,
        created_by=user,
        payload=stored,
    )
    after = f'批准后 {REDO_HOURS} 小时内，请再操作一次。' if operation in REDO else '批准后自动生效，不用再操作。'
    if same.exists():
        return {'pending_approval': f'这项改动已经提交过，正在等总经理审批，还没有生效。{after}'}
    _create(
        user,
        kind=BossApproval.Kind.CHANGE,
        title=title[:200],
        amount=0,
        detail=detail.strip('；。 ')[:500],
        operation=operation,
        payload=stored,
    )
    return {'pending_approval': f'已提交总经理审批，还没有生效。{after}'}


def settle(result):
    """申请已随事务保存，这时再报出来。"""
    if isinstance(result, dict) and isinstance(result.get('pending_approval'), str):
        raise PendingApproval(result['pending_approval'])
    return result


def carry_out(approval):
    """批准后按原申请办理；返回是否已经办好（删除、清空等留给申请人再操作一次）。"""
    if approval.operation in REDO:
        return False
    from rest_framework.exceptions import APIException

    from .bom_import import message

    try:
        with running():
            _replay(approval.operation, approval.created_by, f'boss-approval:{approval.pk}', approval.payload)
    except APIException as exc:
        raise Conflict(f'按申请办理没有成功：{message(exc.detail)} 请点“不批准”，让申请人核对后重新提交。') from exc
    return True


def can_stand_in(user, approval):
    """管理员代批：不能批自己的申请，也不能批管理员操作。"""
    return has_role(user, ADMIN) and approval.created_by_id != user.pk and approval.operation not in ADMIN_OPERATIONS
