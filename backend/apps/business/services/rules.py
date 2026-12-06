"""业务动作的前置条件写成「检查项列表」：只读预检与真正执行共用同一组函数。

每个动作提供 ``<动作>_checks(obj, *, lock=False)``，按执行时的校验顺序返回检查项：
- 推进检查、对话框预检把整组返回给前端，一次列出所有未满足项及跳转位置；
- 执行动作时 ``enforce(checks)`` 按顺序报第一条未满足项的原文，与预检口径一致。
lock 只在实际执行时为真，用来锁定参与判断的行，只读预检不加锁、不排队。
"""

from apps.core.api import Conflict


def check(key, ok, label, detail, *, blocking=True, target=None, message=''):
    """一项检查。blocking 的项不满足时动作被服务端拒绝；非 blocking 只提示。

    message 是动作被拒时的报错原文，只在服务端内部使用，不随预检返回。
    """
    return {
        'key': key,
        'ok': ok,
        'label': label,
        'detail': detail,
        'blocking': blocking,
        'target': target or {},
        'message': message,
    }


def failed(checks):
    """未满足的阻断项，保持原顺序。"""
    return [item for item in checks if item['blocking'] and not item['ok']]


def enforce(checks):
    """按顺序报第一条未满足的阻断项；全部满足时返回检查项本身。"""
    for item in failed(checks):
        raise Conflict(item['message'] or item['label'])
    return checks


def public(checks):
    """返回给前端的检查项：去掉服务端内部使用的报错原文。"""
    return [{key: value for key, value in item.items() if key != 'message'} for item in checks]
