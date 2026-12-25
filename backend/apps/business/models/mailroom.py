"""收到的客户和供应商来信。只保存和 ERP 有关的：回复系统发出的信，或发件人是档案里的往来单位。"""

from django.conf import settings
from django.db import models

from apps.core.models import BaseModel

from .procurement import BuyKind


class MailMessage(BaseModel):
    # 信头里的编号；同一封信重复读到时靠它去重。
    number = models.CharField(max_length=255, unique=True)
    received_at = models.DateTimeField()
    sender = models.CharField(max_length=254)
    subject = models.CharField(max_length=300, blank=True, default='')
    body = models.TextField(blank=True, default='')
    # [{name, size, file}]；file 是附件存储里的路径，只能登录后下载。
    attachments = models.JSONField(default=list, blank=True)
    partner = models.ForeignKey('Partner', models.PROTECT, null=True, blank=True, related_name='+')
    # 回复的是助手发出的哪封信：当时的标题、页面和负责人。
    about = models.CharField(max_length=300, blank=True, default='')
    link = models.CharField(max_length=300, blank=True, default='')
    # 标准件还是非标件；空的看不出来，或与采购无关。
    buy_kind = models.CharField(max_length=10, blank=True, default='', choices=BuyKind.choices)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    # 自动回复和退信不算对方已经答复。
    automatic = models.BooleanField(default=False)
    handled_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')

    class Meta(BaseModel.Meta):
        db_table = 'lean_mail_message'
        indexes = [
            models.Index(fields=['partner'], condition=models.Q(handled_at__isnull=True), name='lean_mail_waiting')
        ]
