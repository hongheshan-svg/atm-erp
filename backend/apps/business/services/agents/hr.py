"""人事助手。"""

from .base import Agent


def collect(user, today):
    return []


AGENT = Agent(
    name='hr',
    label='人事助手',
    about='',
    roles=frozenset({'hr_admin'}),
    kinds={},
    collect=collect,
)
