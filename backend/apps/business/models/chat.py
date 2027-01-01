"""企业微信聊天助手：员工发来的消息，和等本人点一下的事。"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel


class ChatMessage(BaseModel):
    """收到的一条消息；msgid 防止重发时办两次。网页上说的以 WEB 开头，不代表能在企业微信里找到本人。"""

    WEB = 'web-'

    msgid = models.CharField(max_length=200, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='+')
    text = models.TextField(blank=True, default='')
    file = models.FileField(upload_to='protected/chat/%Y/%m/', blank=True, default='')
    filename = models.CharField(max_length=250, blank=True, default='')
    reply = models.TextField(blank=True, default='')
    # 说得不全、在等本人补充：下一句和这一句连起来理解。
    incomplete = models.BooleanField(default=False)

    class Meta(BaseModel.Meta):
        db_table = 'lean_chat_message'
        indexes = [models.Index(fields=['user', 'created_at'], name='lean_chat_message_recent')]


class AssistantSkill(BaseModel):
    """公司自己加给助手的技能：什么时候用、怎么办。只用来回答问题，不带动作，不给任何权限。"""

    title = models.CharField(max_length=60)
    when = models.CharField(max_length=300, blank=True, default='')
    body = models.TextField()
    roles = models.JSONField(default=list, blank=True)  # 空的所有岗位可用
    enabled = models.BooleanField(default=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_assistant_skill'
        constraints = [
            models.UniqueConstraint(fields=['title'], condition=Q(is_deleted=False), name='lean_assistant_skill_title')
        ]


class AssistantTerm(BaseModel):
    """公司自己的叫法指哪个项目、物料或单位；由人选定后记住。"""

    kind = models.CharField(max_length=10)
    phrase = models.CharField(max_length=60)
    target = models.PositiveBigIntegerField()
    label = models.CharField(max_length=200)

    class Meta(BaseModel.Meta):
        db_table = 'lean_assistant_term'
        constraints = [
            models.UniqueConstraint(
                fields=['kind', 'phrase'], condition=Q(is_deleted=False), name='lean_assistant_term_phrase'
            )
        ]


class ChatReminder(BaseModel):
    """本人让助手到时候提醒的事。"""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='+')
    text = models.CharField(max_length=200)
    due_at = models.DateTimeField()
    done = models.BooleanField(default=False)

    class Meta(BaseModel.Meta):
        db_table = 'lean_chat_reminder'
        indexes = [models.Index(fields=['user', 'done', 'due_at'], name='lean_chat_reminder_due')]


class ChatItem(BaseModel):
    """一张卡片：等本人点按钮的一件事。点了以后用本人的权限办，办理规则与页面相同。"""

    class Status(models.TextChoices):
        OPEN = 'open', '等本人处理'
        DONE = 'done', '已处理'
        CLOSED = 'closed', '不用处理了'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='+')
    kind = models.CharField(max_length=20)
    key = models.CharField(max_length=100)
    title = models.CharField(max_length=120)
    detail = models.TextField(blank=True, default='')
    link = models.CharField(max_length=300, blank=True, default='')
    buttons = models.JSONField(default=list)
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    result = models.CharField(max_length=500, blank=True, default='')
    # 点了要写原因的按钮以后，等本人发来下一句话。
    asking = models.CharField(max_length=20, blank=True, default='')
    asked_at = models.DateTimeField(null=True, blank=True)
    # 为空表示卡片还没发出去；重发一次加一，企业微信不允许同一张卡片编号用两次。
    sent_at = models.DateTimeField(null=True, blank=True)
    # 既有 sent_at 只表示系统处理过，不推断历史平台回执。
    delivery_status = models.CharField(max_length=16, blank=True, default='')
    reminded = models.PositiveSmallIntegerField(default=0)
    round = models.PositiveIntegerField(default=0)

    class Meta(BaseModel.Meta):
        db_table = 'lean_chat_item'
        constraints = [
            models.UniqueConstraint(fields=['user', 'key'], condition=Q(is_deleted=False), name='lean_chat_item_key')
        ]
        indexes = [models.Index(fields=['status', 'sent_at'], name='lean_chat_item_unsent')]
