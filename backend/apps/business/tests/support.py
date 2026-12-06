"""业务测试共用的造数据工具（不在业务代码中使用）。"""


def force_status(obj, value):
    """测试造数据：直接把单据置为某状态并保存，跳过模型流转表核对。

    只用于构造「项目已结项/已验收」等前置场景；业务动作的状态变化必须经服务层并符合 STATUS_FLOW。
    """
    obj.status = value
    obj._status_loaded = value
    obj.save()
    return obj
