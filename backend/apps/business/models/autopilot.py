"""自动办理规则：管理员指定以谁的名义、在什么限额内自动办；记录是派生内容，业务事实仍在原单据和操作审计。"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel


class AutoRule(BaseModel):
    name = models.CharField(max_length=20)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    enabled = models.BooleanField(default=False)
    # 只办启用以后新来的，不翻旧账。
    since = models.DateTimeField(null=True, blank=True)
    options = models.JSONField(default=dict, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_auto_rule'
        constraints = [
            models.UniqueConstraint(fields=['name'], condition=Q(is_deleted=False), name='lean_auto_rule_name')
        ]


class AutoRecord(BaseModel):
    """一件事办了没有；没办的写明原因，留给原来的人处理。"""

    rule = models.CharField(max_length=20)
    key = models.CharField(max_length=100)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name='+')
    done = models.BooleanField(default=False)
    title = models.CharField(max_length=300)
    detail = models.TextField(blank=True, default='')
    link = models.CharField(max_length=300, blank=True, default='')
    data = models.JSONField(default=dict, blank=True)

    @property
    def owner(self):
        return self.actor

    class Meta(BaseModel.Meta):
        db_table = 'lean_auto_record'
        constraints = [
            models.UniqueConstraint(fields=['rule', 'key'], condition=Q(is_deleted=False), name='lean_auto_record_key')
        ]
        indexes = [models.Index(fields=['rule', 'done', 'updated_at'], name='lean_auto_record_recent')]
