"""财务助手。"""

from .base import Agent


def collect(user, today):
    return []


AGENT = Agent(
    name='finance',
    label='财务助手',
    about='',
    roles=frozenset({'finance'}),
    kinds={},
    collect=collect,
)
