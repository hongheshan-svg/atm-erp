"""岗位助手的共用约定。

助手没有自己的权限：以负责人的数据范围查，建议只给这位负责人看；负责人点确认时，用负责人本人的账号
重新授权、重新校验并执行。付款、审批、改收款账号、发工资、签合同不得做成可执行的建议，只能提醒。
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Suggestion:
    kind: str  # 助手内唯一的事项类别，例如 overdue_purchase
    key: str  # 同一件事每天不变，例如 purchase:12；据此不重复提醒
    title: str
    reason: str  # 为什么提醒，写明依据的日期、数量
    facts: tuple[tuple[str, str], ...] = ()  # 供人核对的数据，(名称, 值)
    link: str = ''  # 前端路径，去原单据处理
    message: str = ''  # 拟好的文字（如催货消息），由人复制发出，系统不代发
    payload: dict = field(default_factory=dict)  # 可确认执行时交给 apply 的参数，须能存为 JSON
    urgent: bool = False
    # 合并成一条的各笔单据；处理过以后又多出新的一笔，会重新提醒。
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class Agent:
    name: str
    label: str
    about: str
    roles: frozenset[str]  # 哪些岗位可以当负责人
    kinds: Mapping[str, str]  # 事项类别 -> 中文名称
    collect: Callable  # (user, today) -> list[Suggestion]，只读，不调用 AI
    apply: Mapping[str, Callable] = field(default_factory=dict)  # 类别 -> (actor, key, payload) -> dict；没有的只提醒
