"""岗位助手的共用约定。

助手没有自己的权限：以跟这件事的人的数据范围查，建议只给他看（没有归属的同岗位都能看）；办事时用负责人本人的账号重新授权、
重新校验并执行。不涉及钱的事直接办（apply、send）；钱已经实际收付的，
只把银行流水登记入账。新的付款、催款、发票、预算、工资、审批、改收款账号、选供应商定价和签合同
不得放进 apply 或 send，只能提醒；采购只到草稿。限额内的自动提交、批准另由管理员在自动办理规则
（services/autopilot）里开启，不属于助手。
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
    message: str = ''  # 拟好的文字（如催货消息）
    payload: dict = field(default_factory=dict)  # 可确认执行时交给 apply 的参数，须能存为 JSON
    urgent: bool = False
    # 合并成一条的各笔单据；处理过以后又多出新的一笔，会重新提醒。
    members: tuple[str, ...] = ()
    buy: str = ''  # 采购事项是标准件还是非标件；只管一类的采购员看不到另一类
    holder: int | None = None  # 归谁跟（账号编号）；空的同岗位共用。按单据分好再查的助手不用填


@dataclass(frozen=True)
class Agent:
    name: str
    label: str
    about: str
    roles: tuple[str, ...]  # 哪些岗位可以当负责人，直接经办的岗位在前
    kinds: Mapping[str, str]  # 事项类别 -> 中文名称
    collect: Callable  # (user, today, desk) -> list[Suggestion]，只读，不调用 AI
    # 各管各的单据（有 manager 字段）：(user 或 None) -> 他看得到的或全部。没有的表示岗位内人人看得全，见 desk.py。
    scope: Callable | None = None
    apply: Mapping[str, Callable] = field(default_factory=dict)  # 类别 -> (actor, key, payload) -> dict；没有的只提醒
    # 须人工在工作台点「确认」后才能执行的 apply 类别：后台自动巡查（auto=True）绝不自动执行。
    manual_apply: frozenset[str] = frozenset()
    by_purchase: bool = False  # 事情按标准件、非标件分给对应的采购员
    # 要对外发的类别 -> 发出后的补记 (actor, key, payload, detail) 或 None。payload 写明 to、收件人和 subject。
    send: Mapping[str, Callable | None] = field(default_factory=dict)
