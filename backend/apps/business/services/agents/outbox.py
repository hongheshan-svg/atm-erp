"""助手自动发出的消息：事务提交后才发，发出去再记已办；没发出的留给负责人，不确定的不重发。"""

import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.core import mail, wecom
from apps.core.models import Company

from ...models import AgentSetting, AgentSuggestion, Partner
from .. import buy_kinds, mailroom
from ..common import audit, save
from .desk import eligible
from .registry import AGENTS

logger = logging.getLogger(__name__)

UNSURE = '上次发送中途断开，不确定对方有没有收到，系统不会重发。请核实后处理。'
CLAIM_MINUTES = 10


def blocked(payload):
    """现在为什么发不了；能发返回空串。"""
    if payload['to'] == 'partner':
        partner = Partner.objects.filter(pk=payload['partner'], is_active=True).first()
        if partner is None or not partner.email:
            return '没有自动发出：客户与供应商档案里没有填邮箱。'
        if not mail.ready():
            return '没有自动发出：还没有启用公司发件邮箱（设置 → 公司资料）。'
        # 对方已经回信、还没人看：先看回信，别再催。发货、质保这类通知不受影响。
        letter = None if payload.get('notice') else mailroom.unread_from(partner)
        if letter:
            return f'没有自动发出：{partner.name} {timezone.localdate(letter.received_at)} 有来信还没处理，请先看来信。'
        return ''
    user = get_user_model().objects.filter(pk=payload['user'], is_active=True).first()
    if user is None or not user.wecom_userid:
        return '没有自动发出：对方账号没有绑定企业微信。'
    return '' if wecom.settings_snapshot()['enabled'] else '没有自动发出：还没有启用企业微信。'


def interrupted(row):
    """认领过却没有结果：太久就当作不确定，刚认领的是别人正在发。"""
    since = datetime.fromisoformat(row.result['sending'])
    return timezone.now() - since > timedelta(minutes=CLAIM_MINUTES)


def _merged(messages):
    """同一家供应商的几张采购单合成一封：称呼和结尾只留一份，明细重新编号。"""
    if len(messages) == 1:
        return messages[0]
    parts = [text.split('\n') for text in messages]
    lines = [line for part in parts for line in part[1:-1]]
    return '\n'.join(
        [parts[0][0], *(re.sub(r'^\d+\. ', f'{n}. ', line) for n, line in enumerate(lines, 1)), parts[0][-1]]
    )


def _finish(rows, owner, *, detail='', problem='', unsure=False, number=''):
    for row in rows:
        with transaction.atomic():
            row = AgentSuggestion.objects.select_for_update().get(pk=row.pk)
            # 发送期间负责人可能已经自己处理了。
            if row.status != 'open':
                continue
            if not detail:
                keep = {'sending': row.result['sending']} if unsure and 'sending' in row.result else {}
                row.result = {**keep, 'blocked': problem}
                save(row, owner)
                continue
            row.status, row.handled_at, row.result = 'auto', timezone.now(), {'detail': detail}
            if number:
                row.result['message_id'] = number
            save(row, owner)
            audit(owner, 'agent.auto', row, agent=row.agent, kind=row.kind)
        after = AGENTS[row.agent].send[row.kind]
        if after:
            try:
                after(owner, f'agent-sent-{row.pk}', row.payload, detail)
            except Exception:
                logger.exception('岗位助手已发出消息，但补记跟进失败：%s', row.pk)


def signature(owner, company, name=''):
    contact = ' '.join(filter(None, [name or owner.display_name or owner.username, company and company.phone]))
    return f'\n\n{company.name if company else ""}\n联系人：{contact}\n（本邮件由系统自动发送；不涉及付款和账号变更）'


def _mail(owner, rows):
    groups = defaultdict(list)
    for row in rows:
        # 催货按供应商合并；其他每件事单独一封。
        merged = f'{row.kind}:{row.buy_kind}' if row.payload.get('merge') else row.pk
        groups[row.payload['partner'], merged].append(row)
    try:
        backend = mail.connect()
    except mail.NotSent as exc:
        return _finish(rows, owner, problem=f'没有自动发出：{exc}。')
    company = Company.objects.filter(pk=1).first()

    try:
        for (partner_id, _), group in groups.items():
            partner = Partner.objects.get(pk=partner_id)
            subject = group[0].payload['subject']
            try:
                number = mail.send(
                    backend,
                    partner.email,
                    subject,
                    _merged([row.message for row in group])
                    + signature(owner, company, group[0].payload.get('contact')),
                )
            except mail.NotSent as exc:
                _finish(group, owner, problem=f'没有自动发出：{exc}。')
            except mail.Uncertain:
                _finish(group, owner, problem=UNSURE, unsure=True)
                # 连接已坏，其余的确定没发，下次再试。
                rest = [row for key, items in groups.items() for row in items if row not in group]
                return _finish(
                    [row for row in rest if AgentSuggestion.objects.filter(pk=row.pk, status='open').exists()],
                    owner,
                    problem='没有自动发出：邮件服务器断开，下次再试。',
                )
            else:
                _finish(group, owner, detail=f'已发邮件给 {partner.name}（{partner.email}）。', number=number)
    finally:
        try:
            backend.close()
        except Exception:
            logger.warning('关闭邮件连接失败', exc_info=True)


def deliver(owner, ids):
    owner = get_user_model().objects.filter(pk=owner.pk, is_active=True).first()
    if not owner:
        return
    active = AgentSetting.objects.filter(enabled=True, auto=True).values('name')
    rows = [
        row
        for row in AgentSuggestion.objects.filter(pk__in=ids, owner=owner, status='open', agent__in=active).order_by(
            'id'
        )
        if row.agent in AGENTS and eligible(owner, AGENTS[row.agent]) and buy_kinds.allowed(owner, row.buy_kind)
    ]

    from .desk import staff
    from .runner import scoped_rows

    if any(AGENTS[row.agent].scope for row in rows):
        settings = list(AgentSetting.objects.filter(enabled=True, auto=True).select_related('owner'))
        rows = scoped_rows(owner, rows, settings, staff())
    try:
        letters = [row for row in rows if row.payload['to'] == 'partner']
        if letters:
            _mail(owner, letters)
        for row in rows:
            if row.payload['to'] != 'user':
                continue
            person = get_user_model().objects.get(pk=row.payload['user'])
            result = wecom.send_card([person], row.payload['subject'], row.message)
            if result['sent']:
                _finish([row], owner, detail=f'已用企业微信通知 {person.display_name or person.username}。')
            else:
                _finish([row], owner, problem='没有自动发出：企业微信发送失败。')
    except Exception:
        # 认领标记还在：超时后按“不确定”交给负责人，不会重发。
        logger.exception('岗位助手发送消息失败')
