"""来信自动办理：交期回复更新到采购明细，附件放进对应的收件目录。

发件人可以伪造，所以交期只认“从档案里的邮箱、回复系统发出的信”；信里提到账号或付款的整封留给人。
"""

import re
from pathlib import Path

from django.utils import timezone

from apps.core.api import Conflict
from apps.core.permissions import ADMIN, FINANCE, PURCHASERS, SALES

from ...models import InboxFolder
from .. import inbox, mailroom, purchase_expedite, sheets, supplier_reply
from .base import Rule, child_key, note, reason_of, recorded

BATCH = 10  # 一轮最多处理几封，其余下一轮
Flow = InboxFolder.Flow
WORDS = {
    Flow.QUOTE: r'报价|quotation|\bquote\b',
    Flow.STATEMENT: r'对账|对帐|statement of account',
    Flow.INVOICE: r'发票|invoice|dzfp|\bfapiao\b',
    Flow.DELIVERY: r'送货单|发货单|出库单|delivery note',
    Flow.CONTRACT: r'合同|contract',
}


def _letters(setting):
    return (
        mailroom.visible(setting.actor)
        .filter(handled_at=None, automatic=False, created_at__gte=setting.since, partner__isnull=False)
        .select_related('partner')
    )


def _why_not(row):
    if row['cannot_supply']:
        return '供应商说供不了货'
    if not row['new_date']:
        return '；'.join(row['warnings']) or '没有明确的日期'
    if row['warnings']:
        return '；'.join(row['warnings'])
    if row['new_date'] < timezone.localdate().isoformat():
        return f'交期 {row["new_date"]} 已经过去'
    if row['late']:
        return f'交期 {row["new_date"]} 晚于需求日期 {row["required_date"]}'
    risky = [node['title'] for node in row['milestones'] if node['at_risk']]
    return f'交期 {row["new_date"]} 会影响{"、".join(risky)}' if risky else ''


def _reply(setting, message):
    """返回 (办成的, 留给人的)。"""
    text = mailroom._fresh(message.body)
    if message.sender.lower() != message.partner.email.lower():
        return [], ['不是从档案里的邮箱发来的']
    if mailroom.ACCOUNT.search(f'{message.subject}\n{text}'):
        return [], ['信里提到收款账号，请按档案里的电话核实']
    if len(text) > supplier_reply.MAX_TEXT:
        return [], ['信太长，请人工处理']
    found = supplier_reply.read_reply(setting.actor, {'supplier': message.partner_id, 'text': text})
    if found['alerts']:
        return [], found['alerts']
    done, left = [], [f'{row["text"]}：{row["reason"]}' for row in found['unmatched']]
    if not found['rows'] and not left:
        left.append('没有读到交期')
    for row in found['rows']:
        label, why = f'{row["purchase_code"]} {row["item_name"]}', _why_not(row)
        if not why:
            data = {'note': f'自动登记：{row["note"]}'[:500]}
            if row['new_date'] != str(row['due_date']):
                data |= {'line': row['id'], 'due_date': row['new_date']}
            try:
                purchase_expedite.record_expedite(
                    setting.actor, child_key('reply', message.pk, row['id']), row['purchase'], data
                )
            except Exception as exc:
                why = reason_of(exc)
        if why:
            left.append(f'{label}：{why}')
        else:
            done.append(f'{label} 交期 {row["new_date"]}')
    return done, left


def replies(setting):
    seen = 0
    rows = _letters(setting).filter(owner__isnull=False, partner__kind__in=['supplier', 'both'])
    # 回的是催票、对账的信，里面没有交期。
    rows = rows.exclude(link__startswith='/finance').exclude(link__contains='section=monthly').order_by('id')
    for message in rows:
        key = f'mail:{message.pk}'
        if recorded(setting.name, key):
            continue
        if seen >= BATCH:
            break
        seen += 1
        try:
            done, left = _reply(setting, message)
        except Exception as exc:
            done, left = [], [reason_of(exc)]
        detail = '；'.join(
            [*([f'已更新：{"；".join(done)}'] if done else []), *([f'留给人：{"；".join(left)}'] if left else [])]
        )
        finished = bool(done) and not left
        note(setting, key, f'{message.partner.name} 的交期回复', detail, done=finished, link='/workbench')
        if finished and not message.attachments:
            mailroom.finish(setting.actor, child_key('finish', message.pk), message.pk)


def _flow(name, subject, partner):
    """按文件名认类型，文件名看不出时按邮件标题；图片只认文件名，免得把签名图片当单据发给 AI。"""
    allowed = {Flow.CONTRACT} if partner.kind == 'customer' else set(WORDS) - {Flow.CONTRACT}
    for source in [name, *([] if Path(name).suffix.lower() in mailroom.PICTURES else [subject])]:
        found = [flow for flow, words in WORDS.items() if re.search(words, source, re.I)]
        if found:
            return found[0] if len(found) == 1 and found[0] in allowed else None
    return None


def _statement_sheet(setting, message, index, name):
    """无类型文件名和标题时，仅本地读取单表的明确对账标题，不向模型投递未知附件。"""
    if Path(name).suffix.lower() not in ('.xlsx', '.xls', '.csv') or message.partner.kind == 'customer':
        return None
    if any(re.search(words, f'{name} {message.subject}', re.I) for words in WORDS.values()):
        return None
    folders = list(InboxFolder.objects.filter(flow=Flow.STATEMENT, is_active=True)[:2])
    if len(folders) != 1 or not inbox.can_drop(setting.actor, folders[0]):
        return None
    partners = mailroom._partners(message.sender)
    if len(partners) != 1 or partners[0].pk != message.partner_id:
        return None
    _, content = mailroom.attachment(setting.actor, message.pk, index)
    source = sheets.read(content)
    if source.kind != sheets.TABLE or len(source.sheets) != 1:
        return None
    rows = next(iter(source.sheets.values()))
    # “送货单号”是对账明细列。只读表头之前的独立标题行，避免与送货单混淆。
    headings = []
    for row in rows[:4]:
        cells = list(dict.fromkeys(str(value).strip() for value in row if value is not None and str(value).strip()))
        if len(cells) > 1:
            break
        if cells:
            headings.append(cells[0][:100])
    title = ' '.join(headings)
    if (
        re.search(r'对[账帐]单|statement of account', title, re.I)
        and _flow(title, '', message.partner) == Flow.STATEMENT
    ):
        return content
    return None


def _route(setting, message, index, name):
    flow = _flow(name, message.subject, message.partner)
    content = None
    if flow is None:
        content = _statement_sheet(setting, message, index, name)
        if content is None:
            return '', '认不出是哪种单据'
        flow = Flow.STATEMENT
    folders = [folder for folder in InboxFolder.objects.filter(flow=flow, is_active=True)]
    label = Flow(flow).label
    if len(folders) != 1:
        return '', f'{"有多个" if folders else "没有启用"}“{label}”收件目录'
    if not inbox.can_drop(setting.actor, folders[0]):
        return '', f'{setting.actor.display_name or setting.actor.username} 不能使用“{folders[0].name}”目录'
    if not message.sender:
        return '', '缺少发件邮箱，请人工核对'
    if content is None:
        _, content = mailroom.attachment(setting.actor, message.pk, index)
    try:
        result = inbox.upload(
            setting.actor,
            child_key('file', message.pk, index),
            folders[0].pk,
            content,
            unattended=True,
            mailed_from=message.sender,
        )
    except Conflict as exc:
        return '', reason_of(exc)
    if result['status'] == 'rejected':
        return '', f'附件已接收，识别未通过，请到收件目录核对：{result["message"]}'
    return f'已放进“{folders[0].name}”：{result["message"]}', ''


def files(setting):
    seen = 0
    for message in _letters(setting).exclude(attachments=[]).order_by('id'):
        for index, item in enumerate(message.attachments):
            key, name = f'mail:{message.pk}:{index}', item['name']
            if Path(name).suffix.lower() not in sheets.SUFFIXES or recorded(setting.name, key):
                continue
            if seen >= BATCH:
                return
            seen += 1
            try:
                done, why = _route(setting, message, index, name)
            except Exception as exc:
                done, why = '', reason_of(exc)
            note(
                setting,
                key,
                f'{message.partner.name} 的附件 {name}',
                done or f'没有自动放：{why}。',
                done=bool(done),
                link='/inbox' if done else '/workbench',
            )


REPLIES = Rule(
    name='reply',
    label='供应商交期自动更新',
    brief='供应商回信写明日期、不耽误项目的，直接更新交期',
    about='供应商从档案里的邮箱回复系统发出的信，写明了日期、对得上采购明细，并且不晚于需求日期和项目节点的，直接更新交期。写“下周五”这类算出来的日期、供不了货、提到账号或付款的，都留给人。',
    actor_label='以谁的名义登记',
    roles=frozenset(PURCHASERS),
    run=replies,
    needs_ai=True,
)
FILES = Rule(
    name='mail_file',
    label='来信附件自动进目录',
    brief='邮件里的报价单、对账单、发票等，自动放进对应的收件目录',
    about='按文件名和邮件标题认出报价单、对账单、发票、送货单、客户合同，放进对应的收件目录，再按目录原来的设置处理。无类型名称的单表附件也会检查表内对账单标题和发件邮箱。同一种目录有多个，或认不出类型时留给人。PDF 和照片会发给所选的 AI 服务商。',
    actor_label='以谁的名义放入',
    roles=frozenset(ADMIN | PURCHASERS | SALES | FINANCE),
    run=files,
)
