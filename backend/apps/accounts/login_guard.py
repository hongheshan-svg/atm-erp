"""账号级密码登录保护：按用户名累计失败，连续失败后暂停该账号的密码登录。

来源 IP 限流挡不住换 IP 轮番猜同一账号的密码，这里按账号计数。暂停可由管理员在用户管理解除，
重设密码（网页、本人修改或服务器 changepassword）同样解除；管理员本人被暂停、无法登录网页时，
在服务器执行 `manage.py unlock_login <用户名>`。
"""

import hashlib
import time
from datetime import datetime
from datetime import timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from rest_framework.exceptions import APIException, Throttled
from rest_framework.fields import DateTimeField

LIMIT = 10
WINDOW = 15 * 60
LOCK = 15 * 60


class AccountLocked(Throttled):
    """账号级登录暂停：沿用 429 与 Retry-After，但给出具体原因（通用限流提示会让人误以为是网络或系统繁忙）。"""

    default_code = 'account_locked'

    def __init__(self, wait):
        minutes = max(1, -(-int(wait) // 60))
        APIException.__init__(
            self,
            f'该账号连续登录失败次数过多，已暂停密码登录，请约 {minutes} 分钟后再试，或请管理员在用户管理中解除锁定；'
            '忘记密码请联系管理员重置。',
            self.default_code,
        )
        self.wait = max(1, int(wait))


def login_username(value):
    """与登录序列化器的用户名字段同一规范化（DRF CharField：数字转字符串、去掉首尾空白），换写法不能另起计数。"""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ''
    return str(value).strip()


def _keys(username):
    digest = hashlib.sha256(username.encode()).hexdigest()
    return f'login-failures:{digest}', f'login-locked:{digest}'


def login_locked_until(username):
    """该账号密码登录暂停到何时（与接口其他时间字段同一格式的字符串），未暂停为 None。"""
    username = login_username(username)
    if not username:
        return None
    until = cache.get(_keys(username)[1])
    if not until or until <= time.time():
        return None
    return DateTimeField().to_representation(datetime.fromtimestamp(until, tz=dt_timezone.utc))


def clear_login_lock(username):
    """解除暂停并清零失败计数；返回解除前是否处于暂停。"""
    username = login_username(username)
    if not username:
        return False
    count_key, lock_key = _keys(username)
    locked = bool(cache.get(lock_key))
    cache.delete_many([count_key, lock_key])
    return locked


class AccountLoginGuard:
    """同一用户名 15 分钟内失败 10 次即暂停该账号的密码登录 15 分钟（期间密码正确也拒绝），登录成功清零。

    不存在的用户名同样计数，响应与真实账号一致，不暴露账号是否存在。企业微信登录不受影响；
    开发环境与来源 IP 限流一样不启用。
    """

    def __init__(self, username):
        username = login_username(username)
        self.enabled = settings.APP_ENVIRONMENT != 'development' and bool(username)
        self.count_key, self.lock_key = _keys(username) if self.enabled else ('', '')

    def check(self):
        if not self.enabled:
            return
        until = cache.get(self.lock_key)
        if until:
            raise AccountLocked(until - time.time())

    def failed(self):
        if not self.enabled:
            return
        if cache.add(self.count_key, 1, WINDOW):
            count = 1
        else:
            try:
                count = cache.incr(self.count_key)
            except ValueError:  # 计数恰好过期
                cache.add(self.count_key, 1, WINDOW)
                count = 1
        if count >= LIMIT:
            cache.set(self.lock_key, time.time() + LOCK, LOCK)
            cache.delete(self.count_key)

    def succeeded(self):
        if self.enabled:
            cache.delete(self.count_key)
