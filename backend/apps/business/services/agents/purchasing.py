"""采购助手。"""

from .base import Agent


def collect(user, today):
    return []


AGENT = Agent(
    name='purchasing',
    label='采购助手',
    about='',
    roles=frozenset({'purchaser', 'purchase_manager'}),
    kinds={},
    collect=collect,
)
