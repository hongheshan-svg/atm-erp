"""混合收件的只读分拣。仅推荐本人可投递的目录；确认后仍走 inbox.upload。"""

import hashlib
from dataclasses import replace
from pathlib import Path

from django.core.files.base import ContentFile
from rest_framework.exceptions import ValidationError

from ..models import InboxFolder
from . import bank_import, bills_import, inbox, sheets, tax_invoices
from .ask_data import current_reader
from .chat import papers, tables

Flow = InboxFolder.Flow


def _kind(flow):
    return tables.PREFIX + flow if flow in inbox.TABLES and flow != Flow.BILLS else flow


def _partner_type(rows):
    for index, row in enumerate(rows[:5]):
        labels = [str(v).strip(' *') for v in row]
        if '类型' in labels:
            column = labels.index('类型')
            values = {str(r[column]).strip() for r in rows[index + 1 :] if len(r) > column and any(r)}
            if len(values) == 1:
                return {'客户': '客户档案', '供应商': '供应商档案'}.get(values.pop())
    return None


def _local(source):
    """先在全部已知格式中辨别类型，避免把没有权限的文件猜成相似的另一类。"""
    kinds, accounts, partners = set(), set(), set()
    for rows in source.sheets.values():
        account = bank_import.identify_account(rows)
        if account is not None:
            kinds.add(Flow.BANK)
            accounts.add(account)
            continue
        if bills_import.is_bill_sheet(rows):
            kinds.add(Flow.BILLS)
            continue
        heads = [{str(v).strip(' *') for v in row if v} for row in rows[:10]]
        if any(
            tax_invoices.OWN_HEADERS <= head
            or (tax_invoices.REQUIRED <= head and head.intersection(tax_invoices.NUMBER_HEADERS))
            for head in heads
        ):
            kinds.add(Flow.INVOICE)
            continue
        if kind := tables.by_headings(replace(source, sheets={'sheet': rows}), tables.LABELS):
            kinds.add(kind)
            if kind == _kind(Flow.PARTNERS):
                partners.add(_partner_type(rows))
        # 只看表头前的独立标题，避免“送货单号”等明细列把对账表误分为送货单。
        for head in heads[:4]:
            if len(head) > 1:
                break
            if head and (title := papers._by_words(next(iter(head)), papers.NAMES, strict=True)):
                kinds.add(title)
    return kinds, accounts, partners


def _active(actor):
    return [row for row in inbox.folders_for(current_reader(actor)) if row.is_active]


def suggest(actor, upload, *, use_ai=False):
    folders = _active(actor)
    if not folders:
        raise ValidationError('当前没有可投递的收件目录。')
    name, content = inbox._content(None, upload)
    digest = hashlib.sha256(content).hexdigest()

    def reply(reason, folder=None, *, existing=None):
        return {
            'folder': folder.pk if folder else None,
            'revision': folder.updated_at.isoformat() if folder else None,
            'reason': reason,
            'existing': existing,
            'sha256': digest,
        }

    existing = inbox._visible(actor).filter(sha256=digest, folder__is_active=True).values_list('pk', flat=True).first()
    if existing:
        return reply('已有相同文件，请核对原件，无需再次投递。', existing=existing)
    source = sheets.read(ContentFile(content, name=name))
    kinds, accounts, partners = _local(source)
    reason = '已识别表头或标题'
    if named := papers._by_words(Path(name).stem, papers.NAMES, strict=True):
        if not kinds:
            reason = '依据文件名，需核对'
        kinds.add(named)
    if 'ambiguous' in kinds or len(kinds) > 1 or len(accounts) > 1:
        return reply('识别到不同类型或本方账号，请拆分或核对原件。')
    kind = next(iter(kinds), None)
    if not kind and use_ai:
        choices = sorted({_kind(folder.flow) for folder in _active(actor)})
        kind = papers.classify(actor, source, choices, purpose='inbox-sort')
        reason = 'AI 建议，需核对'
    if not kind:
        return reply('未能确定类型，请选择目录。')

    matches = [folder for folder in _active(actor) if _kind(folder.flow) == kind]
    if not matches:
        return reply('没有可用的匹配目录，请核对文件和岗位权限。')
    if kind == Flow.BANK:
        account = next(iter(accounts), None)
        exact = [folder for folder in matches if account and folder.account == account]
        if exact:
            matches = exact
            reason = '网银表头和本方账号匹配'
        elif account:
            matches = [folder for folder in matches if not folder.account]
            if not matches:
                return reply('本方账号与目录不符，请核对。')
        elif any(folder.account for folder in matches):
            return reply('未读出本方账号，请选择正确的银行目录。')
    if kind == _kind(Flow.PARTNERS):
        if len(partners) != 1 or None in partners:
            return reply('请核对客户、供应商类型，混合名单请拆分。')
        label = next(iter(partners))
        matches = [folder for folder in matches if folder.name == label]
        if not matches:
            return reply('未找到对应的档案目录，请核对类型和权限。')
    if len(matches) != 1:
        return reply('有多个同类目录，请选择。')
    return reply(reason, matches[0])
