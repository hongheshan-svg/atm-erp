"""全部岗位助手。"""

from . import finance, hr, project, purchasing, sales

AGENTS = {module.AGENT.name: module.AGENT for module in (sales, purchasing, finance, hr, project)}
