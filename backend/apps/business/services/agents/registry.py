"""全部岗位助手。"""

from . import finance, hr, project, purchasing

AGENTS = {module.AGENT.name: module.AGENT for module in (purchasing, finance, hr, project)}
