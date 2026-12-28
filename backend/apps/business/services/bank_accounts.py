"""本公司银行账户：账号 → 开户行与简称。

开户行的来源优先级：财务手工选择 > 导入银行原始流水时按文件格式识别 > 个人卡按卡头识别。
登记银行流水（手工或导入）时遇到未登记的账号会自动补一条账户记录，财务之后只需补开户行或简称。
"""

import re

from django.db.models import Max, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.permissions import FINANCE, require_role

from ..bank_codes import BANKS, bank_label, guess_bank, masked
from ..models import BankAccount, BankRecord
from . import bank_balance
from .common import ZERO, audit, day, fields, lookup, number, save, text

# 导入文件格式识别出的银行代码与目录一致（工行、华夏、招行、建行、农行、宁波）。


def account_number(data):
    value = re.sub(r'[\s-]', '', text(data, 'account', maximum=60))
    if not re.fullmatch(r'\d{6,40}', value):
        raise ValidationError({'account': '银行账号须为 6 至 40 位数字（可含空格，保存时去掉）。'})
    return value


def bank_code(data, account):
    value = data.get('bank', '')
    if value in (None, ''):
        guessed = guess_bank(account)
        if not guessed:
            raise ValidationError({'bank': '无法按卡头自动识别开户银行（对公账户没有统一卡头），请选择开户银行。'})
        return guessed
    if value not in BANKS:
        raise ValidationError({'bank': '请选择列表中的开户银行。'})
    return value


def describe(account, bank='', alias='', *, registered=True):
    """流水与下拉里显示的账户名称，例如「中国工商银行 基本户 ****0379」。

    未登记且认不出银行的手写标识（如「基本户尾号1234」）原样显示，不加掩码。
    """
    if not registered and not bank:
        return str(account or '')
    parts = [bank_label(bank) or '开户行待补', alias, masked(account)]
    return ' '.join(part for part in parts if part)


def save_account(actor, key, data, account_id=None):
    def execute(user):
        fields(
            data,
            {'account', 'bank', 'alias', 'is_active', 'opening_balance', 'opening_date'}
            if account_id
            else {'account', 'bank', 'alias', 'opening_balance', 'opening_date'},
        )
        if account_id:
            obj = BankAccount.objects.select_for_update().get(pk=lookup(BankAccount, account_id).pk)
            if 'account' in data and account_number(data) != obj.account:
                raise ValidationError({'account': '已登记的账号不能修改；账号不同请新增账户。'})
        else:
            number = account_number(data)
            if BankAccount.all_objects.filter(account=number).exists():
                raise ValidationError({'account': '该账号已登记，请在列表中编辑。'})
            obj = BankAccount(account=number)
        if 'bank' in data or not account_id:
            obj.bank = bank_code(data, obj.account)
        if 'alias' in data:
            obj.alias = text(data, 'alias', default='', maximum=50)
        if 'is_active' in data:
            if not isinstance(data['is_active'], bool):
                raise ValidationError({'is_active': '必须为布尔值。'})
            obj.is_active = data['is_active']
        before = opening_snapshot(obj)
        if 'opening_balance' in data or 'opening_date' in data:
            set_opening(obj, data)
        save(obj, user)
        changed = (
            {'opening': opening_snapshot(obj), 'opening_before': before} if opening_snapshot(obj) != before else {}
        )
        return audit(user, 'bank_account.update' if account_id else 'bank_account.create', obj, **changed)

    return perform(
        actor=actor,
        key=key,
        operation='bank_account.update' if account_id else 'bank_account.create',
        payload={'id': account_id, **data} if account_id else data,
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )


def register(user, account, detected_bank=''):
    """登记流水时调用（已在调用方事务内）：账号未登记就补一条；已登记但开户行空缺时用导入识别结果补上。"""
    account = str(account or '').strip()
    # 只登记真实的数字账号；「基本户尾号1234」这类手写标识不当作账户。
    if not re.fullmatch(r'\d{6,40}', account):
        return
    obj = BankAccount.all_objects.select_for_update().filter(account=account).first()
    bank = detected_bank if detected_bank in BANKS else guess_bank(account)
    if obj is None:
        save(BankAccount(account=account, bank=bank), user)
    elif not obj.bank and bank:
        obj.bank = bank
        save(obj, user)


def opening_snapshot(obj):
    return {
        'balance': None if obj.opening_balance is None else str(obj.opening_balance),
        'date': obj.opening_date.isoformat() if obj.opening_date else None,
    }


def set_opening(obj, data):
    """期初余额与日期成对填写或成对清空：只有余额没有日期无法判断哪些流水已经计入。"""
    raw_balance, raw_date = data.get('opening_balance'), data.get('opening_date')
    if raw_balance in (None, '') and raw_date in (None, ''):
        obj.opening_balance = obj.opening_date = None
        return
    if raw_balance in (None, '') or raw_date in (None, ''):
        raise ValidationError(
            {
                'opening_date'
                if raw_date in (None, '')
                else 'opening_balance': '期初余额和余额日期须同时填写；清除请两项都留空。'
            }
        )
    obj.opening_balance = number(raw_balance, 'opening_balance', 2)
    obj.opening_date = day(data, 'opening_date')


def statement_states(accounts, today):
    """批量核对多个账户已导入银行流水的余额链（单次查询），识别夹在连续对账单区间内的手工流水。"""
    account_list = list(dict.fromkeys(accounts))
    if not account_list:
        return {}
    by_account = {acc: ([], []) for acc in account_list}
    for record in (
        BankRecord.objects.filter(account__in=account_list, void_reason='', date__lte=today)
        .select_related('project')
        .order_by('date', 'pk')
    ):
        imported, manual = by_account[record.account]
        try:
            step = bank_balance._step(record.amount, record.source, record.pk)
        except (KeyError, TypeError, ValueError, ValidationError):
            manual.append(record)
        else:
            imported.append((record, step))
    result = {}
    for acc, (imported, manual) in by_account.items():
        if not imported:
            continue
        span = bank_balance._chain([step for _, step in imported])
        if span is not None:
            opening_balance, closing_balance = span
        else:
            earliest_step = min((step for _, step in imported), key=lambda step: (step.stamp, step.row or 0))
            latest_step = max((step for _, step in imported), key=lambda step: (step.stamp, step.row or 0))
            opening_balance, closing_balance = earliest_step.opening, latest_step.closing
        earliest_date = min(record.date for record, _ in imported)
        latest_date = max(record.date for record, _ in imported)
        inside_manual = [record for record in manual if earliest_date <= record.date <= latest_date] if span else []
        after_manual = [record for record in manual if record.date > latest_date] if span else []
        statement_balance = closing_balance + sum((record.amount for record in after_manual), ZERO)
        as_of = max([latest_date, *(record.date for record in after_manual)])
        result[acc] = {
            'chain_ok': span is not None,
            'opening_balance': opening_balance,
            'opening_date': earliest_date,
            'closing_balance': closing_balance,
            'closing_date': latest_date,
            'inside_manual': inside_manual,
            'after_manual': after_manual,
            'statement_balance': statement_balance,
            'as_of': as_of,
        }
    return result


def statement_state(account, today):
    return statement_states([account], today).get(account)


def coverage(today):
    accounts = list(BankAccount.objects.filter(is_active=True))
    balances, missing = projected_balances(accounts, today=today)
    bank = BankRecord.objects.filter(void_reason='', date__lte=today)
    stale = sum(row['as_of'] < today - timezone.timedelta(days=1) for row in balances)
    unknown = bank.exclude(account__in=[a.account for a in accounts]).values('account').distinct().count()
    has_drift = any(row.get('drift') or row.get('conflicts') for row in balances)
    complete = bool(balances) and not missing and not stale and not unknown and not has_drift
    return balances, missing, stale, unknown, complete


def projected_balances(accounts=None, *, today=None):
    """推算各账户当前余额：优先按「期初余额 + 之后有效流水」，未填期初时可引用连续导入的对账单余额。

    流水金额带方向（到账为正、出账为负），作废流水不计。余额日期当日的流水视为已含在期初余额中。
    若连续导入对账单区间内夹杂手工录入流水，或期初推算结果与导入期末余额不一致，记入 conflicts / drift 提示核查。
    """
    today = today or timezone.localdate()
    accounts = list(accounts if accounts is not None else BankAccount.objects.filter(is_active=True))
    states = statement_states([account.account for account in accounts], today)
    rows, missing = [], []
    for account in accounts:
        stmt = states.get(account.account)
        label = describe(account.account, account.bank, account.alias)
        if account.opening_balance is None or account.opening_date is None or account.opening_date > today:
            if stmt and stmt['chain_ok']:
                conflicts = stmt['inside_manual']
                drift = sum((record.amount for record in conflicts), ZERO)
                rows.append(
                    {
                        'id': account.pk,
                        'label': label,
                        'opening_balance': stmt['opening_balance'],
                        'opening_date': stmt['opening_date'],
                        'net_since': stmt['statement_balance'] - stmt['opening_balance'],
                        'balance': stmt['statement_balance'],
                        'as_of': stmt['as_of'],
                        'source': 'statement',
                        'statement_balance': stmt['closing_balance'],
                        'drift': drift,
                        'conflicts': conflicts,
                    }
                )
            else:
                missing.append(label)
            continue
        later = BankRecord.objects.filter(
            account=account.account, void_reason='', date__gt=account.opening_date, date__lte=today
        )
        totals = later.aggregate(net=Sum('amount'), last=Max('date'))
        projected = account.opening_balance + (totals['net'] or ZERO)
        conflicts = stmt['inside_manual'] if (stmt and stmt['chain_ok']) else []
        drift = ZERO
        if stmt and stmt['chain_ok']:
            if conflicts:
                drift = sum((record.amount for record in conflicts), ZERO)
            elif account.opening_date < stmt['closing_date'] and projected != stmt['statement_balance']:
                drift = projected - stmt['statement_balance']
        rows.append(
            {
                'id': account.pk,
                'label': label,
                'opening_balance': account.opening_balance,
                'opening_date': account.opening_date,
                'net_since': totals['net'] or ZERO,
                'balance': projected,
                'as_of': totals['last'] or account.opening_date,
                'source': 'opening',
                'statement_balance': stmt['closing_balance'] if (stmt and stmt['chain_ok']) else None,
                'drift': drift,
                'conflicts': conflicts,
            }
        )
    return rows, missing
