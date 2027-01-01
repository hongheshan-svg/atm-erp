"""自动办理规则发消息：先认领再发，发出去才算办成；不确定对方收没收到的不重发，由人核实。"""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.core import mail
from apps.core.models import Company

from ...models import AutoRecord
from ..common import save
from .base import note, recorded

UNSURE = '上次发送中途断开，不确定对方有没有收到，系统不会重发。请核实后处理。'
MAX_LETTERS = 4  # 同一家同一类信 60 天内最多发几封，之后转给人


def working_hours():
    from ..agents.runner import DAILY_AT

    now = timezone.localtime()
    return now.weekday() < 5 and now.time() >= DAILY_AT


def _claim(setting, key, title, link, data):
    """认领成功才能发；已发过、正在发或结果不确定的返回 False。"""
    with transaction.atomic():
        row = AutoRecord.objects.select_for_update().filter(rule=setting.name, key=key).first()
        if row and row.done:
            return False
        if row and 'sending' in row.data:
            note(setting, key, title, UNSURE, done=False, link=link, data=row.data)
            return False
        row = row or AutoRecord(rule=setting.name, key=key)
        row.actor, row.title, row.link = setting.actor, title[:300], link
        row.data = {**data, 'sending': timezone.now().isoformat()}
        save(row, setting.actor)
        return True


def send_once(setting, key, title, link, data, send):
    """send() 返回 (说明, 附加数据)；没发出去的抛 mail.NotSent，下次再试。返回是否发出。"""
    if not _claim(setting, key, title, link, data):
        return False
    claimed = recorded(setting.name, key).data
    try:
        detail, extra = send()
    except mail.NotSent as exc:
        note(setting, key, title, f'没有自动发出：{exc}。', done=False, link=link, data=data)
        return False
    except mail.Uncertain:
        note(setting, key, title, UNSURE, done=False, link=link, data=claimed)
        return False
    note(setting, key, title, detail, done=True, link=link, data={**data, **extra})
    return True


def delivery_problem(setting, key, partner):
    from ..agents.outbox import blocked

    why = blocked({'to': 'partner', 'partner': partner.pk})
    since = timezone.now() - timedelta(days=60)
    sent = AutoRecord.objects.filter(
        rule=setting.name, done=True, data__partner=partner.pk, data__has_key='message_id', created_at__gte=since
    ).exclude(key=key)
    if not why and sent.count() >= MAX_LETTERS:
        why = f'60 天内已经发过 {MAX_LETTERS} 封还没解决，请你联系对方。'
    return why


def letter(setting, key, partner, *, title, subject, body, link, data=None):
    """给往来单位发一封邮件。回信凭编号认出，出现在来信里。"""
    from ..agents.outbox import signature

    data = {**(data or {}), 'partner': partner.pk}
    before = recorded(setting.name, key)
    if before and before.done:
        return False
    if before is None or 'sending' not in before.data:
        why = delivery_problem(setting, key, partner)
        if why:
            note(setting, key, title, why, done=False, link=link, data=data)
            return False

    def send():
        backend = mail.connect()
        try:
            company = Company.objects.filter(pk=1).first()
            number = mail.send(backend, partner.email, subject, body + signature(setting.actor, company))
        finally:
            backend.close()
        return f'已发邮件给 {partner.name}（{partner.email}）。', {'message_id': number}

    return send_once(setting, key, title, link, data, send)
