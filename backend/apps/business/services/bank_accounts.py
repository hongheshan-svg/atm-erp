"""本公司银行账户：账号 → 开户行与简称。

开户行的来源优先级：财务手工选择 > 导入银行原始流水时按文件格式识别 > 个人卡按卡头识别。
登记银行流水（手工或导入）时遇到未登记的账号会自动补一条账户记录，财务之后只需补开户行或简称。
"""

import re

from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.permissions import FINANCE, require_role

from ..bank_codes import BANKS, bank_label, guess_bank, masked
from ..models import BankAccount
from .common import audit, fields, lookup, save, text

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
        fields(data, {'account', 'bank', 'alias', 'is_active'} if account_id else {'account', 'bank', 'alias'})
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
        save(obj, user)
        return audit(user, 'bank_account.update' if account_id else 'bank_account.create', obj)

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
