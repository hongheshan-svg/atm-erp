"""岗位助手：谁负责、查出了哪些建议、每次查得怎样。建议是派生内容，写业务单据仍由原业务服务完成。"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel
from apps.core.workflow import StatusFlow

from .procurement import BuyKind


class AgentSetting(BaseModel):
    """一个岗位助手一条；默认停用，管理员启用；owner 是按岗位自动定的兜底的人，每件事归谁见 agents/desk.py。"""

    name = models.CharField(max_length=20)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    enabled = models.BooleanField(default=False)
    # 不涉及钱的事和已发生的银行收付直接办；关掉就只提醒。
    auto = models.BooleanField(default=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_agent_setting'
        constraints = [
            models.UniqueConstraint(fields=['name'], condition=Q(is_deleted=False), name='lean_agent_setting_name')
        ]


class AgentSuggestion(StatusFlow, BaseModel):
    class Status(models.TextChoices):
        OPEN = 'open', '待处理'
        AUTO = 'auto', '助手已办'
        ADOPTED = 'adopted', '已采用'
        EDITED = 'edited', '改后采用'
        DISMISSED = 'dismissed', '不用处理'
        EXPIRED = 'expired', '已失效'

    STATUS_FLOW_LABEL = '助手建议'
    STATUS_FLOW = {
        'open': {'auto', 'adopted', 'edited', 'dismissed', 'expired'},
        'auto': set(),
        'adopted': set(),
        'edited': set(),
        'dismissed': set(),
        'expired': set(),
    }

    agent = models.CharField(max_length=20)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='+')
    # 没有归属的事：同岗位的人都能看到，谁先处理算谁的；owner 是助手自动办时用的账号。
    shared = models.BooleanField(default=False)
    kind = models.CharField(max_length=40)
    # 标准件还是非标件；空的看不出来，或与采购无关。
    buy_kind = models.CharField(max_length=10, blank=True, default='', choices=BuyKind.choices)
    key = models.CharField(max_length=100)
    title = models.CharField(max_length=300)
    reason = models.TextField(blank=True, default='')
    facts = models.JSONField(default=list, blank=True)
    link = models.CharField(max_length=300, blank=True, default='')
    message = models.TextField(blank=True, default='')
    payload = models.JSONField(default=dict, blank=True)
    urgent = models.BooleanField(default=False)
    members = models.JSONField(default=list, blank=True)
    # 类别和执行参数的指纹：用来确认执行的就是人看到的那一版。
    digest = models.CharField(max_length=64)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    # 这件事已经不存在了（条件消失或升级成了新的一条）：以后再出现算新的事。
    settled = models.BooleanField(default=False)
    handled_reason = models.CharField(max_length=500, blank=True, default='')
    handled_at = models.DateTimeField(null=True, blank=True)
    result = models.JSONField(default=dict, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_agent_suggestion'
        constraints = [
            models.UniqueConstraint(
                fields=['owner', 'agent', 'kind', 'key'],
                condition=Q(status='open', is_deleted=False),
                name='lean_agent_suggestion_open',
            )
        ]
        indexes = [models.Index(fields=['agent', 'owner'], condition=Q(settled=False), name='lean_agent_live')]


class AgentRun(BaseModel):
    agent = models.CharField(max_length=20)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='+')
    day = models.DateField()
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField()
    count = models.PositiveIntegerField(default=0)
    # 给人看的失败原因，空串表示查完了；堆栈只进服务器日志。
    error = models.CharField(max_length=200, blank=True, default='')

    class Meta(BaseModel.Meta):
        db_table = 'lean_agent_run'
        indexes = [models.Index(fields=['agent', 'owner', 'day'], name='lean_agent_run_day')]
