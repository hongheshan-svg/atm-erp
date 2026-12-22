"""项目助手。"""

from .base import Agent


def collect(user, today):
    return []


AGENT = Agent(
    name='project',
    label='项目助手',
    about='',
    roles=frozenset({'manager', 'general_manager'}),
    kinds={},
    collect=collect,
)
