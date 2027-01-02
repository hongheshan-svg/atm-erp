"""收件目录：把银行流水、发票和各类业务表格放进指定目录，系统读取、登记、入账，拿不准的留给人。

边界：
- 只收登录后上传的文件，每份都知道是谁放的；不扫描服务器磁盘，直接拷进服务器的文件不会被处理。
- 目录绑定一种流程，放错目录整份不处理，不猜它该走哪个流程。
- 登记和入账都走 bank_import、transfers、bank_suggest 原有的写入，规则、权限、锁账和去重不另写一套。
- 自动入账只做 bank_suggest 标为 sure 的：只有一种对法，付款账号和档案也一致；其余留在待处理清单。
- 物料、采购单等表格整份走原有的表格导入：有一行不对就整份不导；导入的是普通单据，之后仍要走审批，也不能整份撤销。
  收付款、对账、期初库存、领料、发货不收：要对应到具体单据或实物，由人在各自页面导入。
- 每笔入账单独一个事务。项目、款项、账户、流水有固定的加锁顺序，几笔合在一个事务里会打乱它。
"""

import hashlib
import time
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    ExpressionWrapper,
    Func,
    IntegerField,
    Max,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core import ai, mailbox
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import ActionReceipt
from apps.core.periods import mutation_lock
from apps.core.permissions import ADMIN, GENERAL_MANAGERS, has_role, require_role
from apps.core.wecom import notify_on_commit, users_with_roles

from ..models import BankMatch, BankRecord, Entry, InboxEntry, InboxFile, InboxFolder, Invoice, Project
from . import (
    bank_balance,
    bank_import,
    bank_suggest,
    banking,
    bills_import,
    buy_kinds,
    change_approval,
    finance,
    inbox_papers,
    invoices,
    sheets,
    transfers,
)
from .common import audit, fields, identity, lookup, save, text
from .invoice_matching import PO_TOKEN, Matcher, billing_period, unresolved_pos

Flow = InboxFolder.Flow
BANK, INVOICE, BILLS = Flow.BANK, Flow.INVOICE, Flow.BILLS
Status, State = InboxFile.Status, InboxEntry.State
# 每种流程：本来就有录入权限的岗位（目录只能从中选），以及收哪些文件。
FLOWS = {
    BANK: {'roles': ('finance',), 'hint': '银行流水：网银导出的原始文件；启用 AI 识别后，其他格式的对账单也可以'},
    BILLS: {
        'roles': ('finance',),
        'hint': '承兑汇票：网银电票明细或 ERP 模板；其他清单可识别表头。登记后由财务助手核销',
    },
    INVOICE: {
        'roles': ('finance',),
        'hint': '发票：税务系统导出的清单；启用 AI 识别后，其他清单、发票 PDF、OFD 和照片也可以',
    },
}
# 表格类流程：岗位沿用该资源的导入权限，文件要求沿用导入说明。
TABLES = tuple(flow for flow in InboxFolder.Flow if flow not in FLOWS and flow not in inbox_papers.PAPERS)
FLOWS |= {
    flow: {
        'roles': tuple(sorted(transfers.SCHEMAS[flow][0] - ADMIN)),
        'hint': f'{flow.label}：系统导入模板；启用 AI 识别后，其他格式的表格、Word、PDF 和照片也可以',
    }
    for flow in TABLES
}
TABLES += (BILLS,)
FLOWS |= inbox_papers.PAPERS
PAPERS = inbox_papers.PAPERS
# 这些流程可以指定发件邮箱自动收；供应商和客户的单据走「来信附件自动进目录」规则。
MAILED = (BANK, INVOICE, BILLS)
ROLES = ADMIN | {role for flow in FLOWS.values() for role in flow['roles']}
LOCK = 731960912
# 一次请求最多连续入账多少秒；没做完返回 more，由页面接着调。
BUDGET = 15
PAGE = 50


class _Rejected(Exception):
    """整份不处理；flags 告诉页面可以补什么（本方账号、余额接不上的依据）。"""

    def __init__(self, message, **flags):
        super().__init__(message)
        self.message, self.flags = message, flags


# ---- 目录 ----


def default_folders():
    """仅使用本版各导入流程准入的岗位。客户与供应商、两类采购草稿分别收原件。"""
    from apps.core.permissions import CUSTOMER_WRITERS, KIND_PURCHASERS, SUPPLIER_WRITERS

    for flow, spec in FLOWS.items():
        roles = set(spec['roles'])
        groups = [(flow.label, roles)]
        if flow == Flow.PARTNERS:
            groups = [('客户档案', roles & CUSTOMER_WRITERS), ('供应商档案', roles & SUPPLIER_WRITERS)]
        elif flow == Flow.PURCHASES:
            groups = [('采购单（草稿）', roles - KIND_PURCHASERS.keys())]
            for role, kind in KIND_PURCHASERS.items():
                title = '标准件采购单（草稿）' if kind == 'standard' else '非标件采购单（草稿）'
                groups.append((title, roles & {role}))
        for title, writers in groups:
            if writers:
                yield {'flow': flow, 'name': title, 'roles': sorted(writers), 'auto_post': False, 'is_active': True}


def install_default_folders():
    """仅由 init_system 在公司行锁内初始化。管理员已配置、停用或删除过的流程都保留原意。"""
    configured = set(InboxFolder.all_objects.values_list('flow', flat=True))
    taken = set(InboxFolder.objects.values_list('name', flat=True))
    created = []
    for item in default_folders():
        if item['flow'] in configured:
            continue
        name = item['name']
        suffix = 1
        while item['name'] in taken:
            item['name'] = f'{name}（默认{suffix}）'
            suffix += 1
        taken.add(item['name'])
        created.append(InboxFolder.objects.create(**item))
    return created


def _allowed(user, folder):
    """管理员始终可以；其他人要在目录里被勾选，并且本来就有该流程的录入权限。"""
    return has_role(user, ADMIN | (set(folder.roles) & set(FLOWS[folder.flow]['roles'])))


def _require(user, folder):
    if not user.is_active or not _allowed(user, folder):
        raise PermissionDenied('你的岗位不能使用这个收件目录，请联系管理员在设置里调整。')


def can_drop(user, folder):
    """能不能以这个人的名义收服务器文件夹里的文件；报销票据要认本人，只能自己上传。"""
    return user is not None and user.is_active and folder.flow != Flow.TICKET and _allowed(user, folder)


def _drop_view():
    """服务器文件夹的状态和可选的人，只给管理员。"""
    from . import inbox_drop

    return {
        'problem': inbox_drop.problem(),
        'mail_ready': mailbox.ready(),
        'users': [
            {'value': user.pk, 'label': _person(user), 'roles': sorted({user.role, *user.additional_roles})}
            for user in User.objects.filter(is_active=True).order_by('pk')
        ],
    }


def folders_for(user):
    require_role(user, ROLES)
    return [folder for folder in InboxFolder.objects.select_related('drop_user') if _allowed(user, folder)]


def _intake(folders, drop):
    from ..models import AutoRule
    from .autopilot import letters
    from .autopilot.runner import problem

    rule = AutoRule.objects.filter(name=letters.FILES.name, enabled=True).select_related('actor').first()
    checks = {}
    for folder in folders:
        if not folder.is_active or folder.flow == Flow.TICKET:
            continue
        sources = []
        if not can_drop(folder.drop_user, folder):
            sources.append('未指定有效投递人，共享文件夹不可用')
        elif drop['problem']:
            sources.append('共享文件夹未就绪')
        else:
            sources.append('共享文件夹已配置')
        if folder.mail_from:
            ready = drop['mail_ready'] and can_drop(folder.drop_user, folder)
            sources.append('指定邮箱收件已配置' if ready else '请检查公司收信设置及投递人')
        if folder.flow in letters.WORDS:
            if sum(f.is_active and f.flow == folder.flow for f in folders) > 1:
                sources.append('同类目录不唯一，来信附件需人工分配')
            elif not drop['mail_ready']:
                sources.append('公司收信未开启')
            elif not rule or problem(rule, letters.FILES) or not can_drop(rule.actor, folder):
                sources.append('请检查来信附件规则及执行人权限')
            else:
                sources.append('来信附件分配已配置')
        checks[folder.pk] = ' · '.join(sources)
    return checks


def overview(user):
    """目录、每个目录待处理的数量，以及可选的流程和岗位；自动入账开关旁的试运行数据也在这里。"""
    from . import inbox_drop

    folders = folders_for(user)
    files = _visible(user)
    waiting_rows = dict(_grouped(waiting(InboxEntry.objects.filter(file__in=files)), 'file__folder'))
    received = dict(_grouped(files, 'folder'))
    stuck = dict(_grouped(_actionable(files, user).filter(status__in=[Status.PENDING, Status.REJECTED]), 'folder'))
    connected = dict(_grouped(files.filter(summary__balance=bank_balance.OK), 'folder'))
    names = dict(User.Role.choices)
    admin = has_role(user, ADMIN)
    drop = _drop_view() if admin else None
    intake = _intake(folders, drop) if admin else {}
    return {
        'editable': admin,
        'drop': drop,
        'folders': [
            {
                'id': folder.pk,
                'name': folder.name,
                'flow': folder.flow,
                'flow_label': folder.get_flow_display(),
                'roles': folder.roles,
                'role_labels': [names[role] for role in folder.roles if role in names],
                'account': folder.account,
                'auto_post': folder.auto_post,
                'is_active': folder.is_active,
                'drop_user': folder.drop_user_id if admin else None,
                'mail_from': folder.mail_from if admin else [],
                'intake': intake.get(folder.pk, ''),
                'drop_place': inbox_drop.place(folder) if admin and folder.drop_user_id else '',
                'suffixes': sheets.SUFFIXES,
                'hint': FLOWS[folder.flow]['hint'],
                'table': folder.flow in TABLES,
                'paper': folder.flow in PAPERS,
                'files': received.get(folder.pk, 0),
                'revision': folder.updated_at.isoformat(),
                'waiting': waiting_rows.get(folder.pk, 0) + stuck.get(folder.pk, 0),
                'balance_passed': connected.get(folder.pk, 0),
            }
            for folder in folders
        ],
        'flows': [
            {
                'value': flow,
                'label': flow.label,
                'table': flow in TABLES,
                'paper': flow in PAPERS,
                'mailed': flow in MAILED,
                'roles': [{'value': r, 'label': names[r]} for r in rule['roles']],
            }
            for flow, rule in FLOWS.items()
            if admin or has_role(user, set(rule['roles']))
        ],
        'trial': trial() if admin else None,
        'ai': ai.status(),
    }


def _grouped(queryset, field):
    return queryset.order_by().values(field).annotate(total=Count('pk')).values_list(field, 'total')


def trial():
    """打开自动入账前的依据：近 90 天财务按系统建议确认了多少笔，其中后来撤销了多少。"""
    results = ActionReceipt.objects.filter(
        operation__in=['bank.match', 'bank.allocate', 'bank.batch_match', 'bank.match_payroll'],
        key__startswith='suggest:',
        created_at__gte=timezone.now() - timedelta(days=90),
        result__isnull=False,
    ).values_list('result', flat=True)
    matches = [match for result in results for match in result.get('matches') or [result.get('id')]]
    return {
        'days': 90,
        'accepted': len(matches),
        'undone': BankMatch.objects.filter(reversal_of__in=matches).count(),
    }


def save_folder(actor, key, data, folder_id=None):
    """管理员新建或修改目录。已收过文件的目录不能改流程，改成另一种会让旧文件对不上号。"""

    from . import inbox_drop

    def execute(user):
        fields(data, {'name', 'flow', 'roles', 'account', 'auto_post', 'is_active', 'drop_user', 'mail_from'})
        folder = (
            get_object_or_404(InboxFolder.objects.select_for_update(), pk=folder_id) if folder_id else InboxFolder()
        )
        before = _settings(folder) if folder_id else None
        name = text(data, 'name', maximum=50)
        if InboxFolder.objects.filter(name=name).exclude(pk=folder.pk).exists():
            raise ValidationError({'name': '已经有同名的目录。'})
        flow = data.get('flow')
        if flow not in FLOWS:
            raise ValidationError({'flow': '请选择这个目录走哪个流程。'})
        if folder_id and flow != folder.flow and folder.files.exists():
            raise ValidationError({'flow': '这个目录已经收过文件，不能改流程；请停用后另建一个。'})
        roles = data.get('roles')
        if not isinstance(roles, list) or not set(map(str, roles)) <= set(FLOWS[flow]['roles']):
            raise ValidationError({'roles': '只能选择本来就有该流程录入权限的岗位。'})
        account = text(data, 'account', default='', maximum=40)
        if account and flow != BANK:
            raise ValidationError({'account': '只有银行流水目录需要填写本方账号。'})
        flags = {key: data.get(key, default) for key, default in (('auto_post', False), ('is_active', True))}
        for field, value in flags.items():
            if not isinstance(value, bool):
                raise ValidationError({field: '请选择是或否。'})
        folder.name, folder.flow, folder.roles = name, flow, sorted(set(roles))
        folder.account = bank_import.own_account(account)
        folder.auto_post, folder.is_active = flags['auto_post'], flags['is_active']
        folder.drop_user = None
        if data.get('drop_user'):
            folder.drop_user = lookup(User, identity(data['drop_user'], 'drop_user'), 'drop_user', is_active=True)
            if not can_drop(folder.drop_user, folder):
                raise ValidationError({'drop_user': '这个人的岗位不能使用这个目录；报销票据只能本人在网页上传。'})
        folder.mail_from = _senders(folder, data.get('mail_from'))
        save(folder, user)
        transaction.on_commit(inbox_drop.prepare, robust=True)
        return audit(user, 'inbox.folder', folder, before=before, after=_settings(folder))

    return perform(
        actor=actor,
        key=key,
        operation='inbox.folder',
        payload={'folder': folder_id, 'data': data},
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


def delete_folder(actor, key, folder_id, data):
    # 和上传、管理员改设置锁同一行。任何一次收件都需要保留原件、审批、去重与重试依据。
    def execute(user):
        fields(data, {'revision'})
        folder = get_object_or_404(InboxFolder.objects.select_for_update(), pk=folder_id)
        if text(data, 'revision', maximum=64) != folder.updated_at.isoformat():
            raise Conflict('目录设置已变化，请刷新后重新确认。')
        if InboxFile.all_objects.filter(folder_id=folder.pk).exists():
            raise Conflict('该目录已有收件记录，请在设置里停用，原件与办理记录将保留。')
        if folder.drop_user_id or folder.mail_from:
            raise Conflict('请先在设置中解除共享文件夹和邮件投递，核对未收文件后再删除。')
        before = _settings(folder)
        folder.soft_delete(user)
        return audit(user, 'inbox.folder_delete', folder, before=before)

    return perform(
        actor=actor,
        key=key,
        operation='inbox.folder_delete',
        payload={'folder': folder_id, 'data': data},
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


def _senders(folder, value):
    """自动收附件的发件邮箱；一个邮箱只能对应一个目录，否则不知道放哪里。"""
    if value in (None, '', []):
        return []
    if not isinstance(value, list) or len(value) > 10 or not all(isinstance(item, str) for item in value):
        raise ValidationError({'mail_from': '请填写发件邮箱，最多 10 个。'})
    if folder.flow not in MAILED:
        raise ValidationError({'mail_from': '只有银行流水、承兑汇票和发票目录可以指定发件邮箱。'})
    if folder.drop_user is None:
        raise ValidationError({'drop_user': '填写发件邮箱时，请选择以谁的名义收下。'})
    senders = sorted({item.strip().lower() for item in value if item.strip()})
    for sender in senders:
        try:
            validate_email(sender)
        except DjangoValidationError as exc:
            raise ValidationError({'mail_from': f'“{sender[:80]}”不是完整的邮箱地址。'}) from exc
        other = InboxFolder.objects.filter(mail_from__contains=[sender]).exclude(pk=folder.pk).first()
        if other:
            raise ValidationError({'mail_from': f'“{sender}”已经用在“{other.name}”目录。'})
    return senders


def _settings(folder):
    return {
        name: getattr(folder, name)
        for name in ('name', 'flow', 'roles', 'account', 'auto_post', 'is_active', 'drop_user_id', 'mail_from')
    }


# ---- 收文件 ----


def trial_file(actor, folder_id, file):
    """沿用正式识别器，只返回脱离确认凭据的样例，不创建收件文件或进入自动办理队列。"""
    folder = lookup(InboxFolder, folder_id, 'folder')
    _require(actor, folder)
    if not folder.is_active or folder.flow not in {BANK, INVOICE, BILLS, Flow.STATEMENT}:
        raise ValidationError('仅在用的银行、承兑汇票、发票和供应商对账单目录可试识别。')
    name, content = _content(folder, file)
    sample = ContentFile(content, name=name)
    if folder.flow == Flow.STATEMENT:
        found = inbox_papers.read(actor, folder.flow, sample)
        return {'source': '供应商对账单比对', 'notes': [found.message], 'sample': []}
    notes = []
    if folder.flow == BANK:
        data = bank_import.preview(actor, sample, manual_account=folder.account)
        rows = data['rows']
        known = sum(row.get('status') in bank_import.SKIPS for row in rows)
        examples = [
            ' · '.join((row['data']['date'], row['data']['counterparty'], row['data']['amount'], row['status']))
            for row in rows[:10]
        ]
        notes.extend(row['message'] for row in data['notices'][:5])
    elif folder.flow == BILLS:
        data = bills_import.preview(actor, sample, intake=True)
        rows = data['rows']
        known = data['summary']['skipped_existing']
        notes.append(data['summary']['check'])
        if reason := data['summary'].get('manual_reason'):
            notes.append(reason)
        examples = [
            ' · '.join(str(row['data'][key]) for key in ('trade_date', 'direction', 'bill_no', 'sub_range', 'amount'))
            + ' · '
            + row['status']
            for row in rows[:10]
        ]
    else:
        data = transfers.preview(actor, 'invoices', sample)
        rows = data['rows']
        known = len(data['duplicate_rows'])
        examples = [
            ' · '.join(str(row['data'].get(key) or '') for key in ('invoice_date', 'invoice_number', 'amount'))
            for row in rows[:10]
        ]
        if data.get('source_notice'):
            notes.append(data['source_notice'])
    info = data.get('recognized') or {}
    if info and not info.get('confirmed'):
        notes.append('新格式，正式导入时须核对列对应。')
    if info.get('doubtful'):
        notes.append('识别有疑点，须核对原件。')
    notes.extend(r['message'] for r in info.get('notices', [])[:5])
    if data['errors']:
        notes.append(_errors(data['errors']))
    source = info.get('provider') or {'memory': '已确认格式', 'label': '表头规则'}.get(info.get('by'), '标准表头')
    return {'source': source, 'rows': len(rows), 'known': known, 'notes': notes, 'sample': examples}


def _check_drop(user, folder, sender):
    if not folder.is_active or folder.drop_user_id != user.pk or not can_drop(user, folder):
        raise Conflict('投递人或目录权限已变更，请检查目录设置。')
    if sender and sender not in folder.mail_from:
        raise Conflict('发件邮箱已不属于该目录。')


def upload(
    actor,
    key,
    folder_id,
    file,
    account='',
    *,
    unattended=False,
    mailed_from='',
    designated=False,
    from_chat=False,
    revision=None,
):
    """收下一份文件并马上处理。同一份内容在一个目录里只收一次。unattended：不是本人在页面上放的。"""
    folder = lookup(InboxFolder, folder_id, 'folder')
    _require(actor, folder)
    name, content = _content(folder, file)
    account = bank_import.own_account(text({'account': account}, 'account', default='', maximum=40))
    digest = hashlib.sha256(content).hexdigest()
    written = []

    def execute(user):
        # 锁住目录：和停用、改岗位互斥，同一份文件同时传两次时后一次能查到前一次。
        current = get_object_or_404(InboxFolder.objects.select_for_update(), pk=folder.pk)
        _require(user, current)
        if revision is not None and revision != current.updated_at.isoformat():
            raise Conflict('目录设置已变更，请刷新后重新核对投递目录和自动入账设置。')
        if designated:
            _check_drop(user, current, mailed_from)
        if current.flow != folder.flow or not current.is_active:
            raise Conflict('这个目录已停用，请放到其他目录。')
        same = current.files.filter(sha256=digest).select_related('created_by').first()
        if same and not _visible(user).filter(pk=same.pk).exists():
            raise Conflict('这份文件已经有人放进来过，请先确认是不是重复。')
        if same:
            raise Conflict(
                f'这份文件已经在目录里了：{timezone.localtime(same.created_at):%Y-%m-%d %H:%M} 由'
                f'{_person(same.created_by)}放入，名为「{same.original_name}」。要再处理一次，请在那一份上点「重新处理」。'
            )
        record = InboxFile(folder=current, original_name=name, sha256=digest, size=len(content), account=account)
        record.mailed_from = mailed_from
        if from_chat and current.flow == BILLS:
            record.summary = {'from_chat': True}
        record.file.save(uuid4().hex, ContentFile(content), save=False)
        written.append(record.file)
        save(record, user)
        return audit(user, 'inbox.upload', record, folder=current.name, filename=name, sha256=digest)

    try:
        result = perform(
            actor=actor,
            key=key,
            operation='inbox.upload',
            payload={'folder': folder.pk, 'name': name, 'sha256': digest, 'account': account},
            authorize=lambda user: _require(user, folder),
            execute=execute,
        )
    except Exception:
        for stored in written:
            stored.storage.delete(stored.name)
        raise
    return process(actor, result['id'], {}, unattended=unattended, initial=True, designated=designated)


def _content(folder, file):
    if file is None or not hasattr(file, 'read'):
        raise ValidationError({'file': '请选择文件。'})
    name = Path(str(file.name).replace('\\', '/')).name
    if not name or len(name) > 250 or any(ord(char) < 32 for char in name):
        raise ValidationError({'file': '文件名无效或超过 250 字符。'})
    if Path(name).suffix.lower() not in sheets.SUFFIXES:
        hint = FLOWS[folder.flow]['hint'] + '。' if folder else ''
        raise ValidationError({'file': f'只收 {"、".join(sheets.SUFFIXES)} 文件。{hint}'})
    content = file.read(sheets.MAX_DOCUMENT + 1)
    if not content or len(content) > sheets.MAX_DOCUMENT:
        raise ValidationError({'file': '文件不能为空，也不能超过 10 MB。'})
    return name, content


def _reopen(file):
    """取回原件，并确认和上传时一样。"""
    try:
        with file.file.open('rb') as handle:
            content = handle.read()
    except FileNotFoundError as exc:
        raise Conflict('服务器上找不到这份原件，请移除后重新上传。') from exc
    if hashlib.sha256(content).hexdigest() != file.sha256:
        raise Conflict('服务器上的原件和上传时不一致，没有处理，请联系管理员。')
    return ContentFile(content, name=file.original_name)


# 只有放文件的本人和这些岗位能看：票据是个人的，合同按销售经理各管各的单。
# 原始表格可能同时含多个项目、客户或采购类别。不能因为同岗能上传，就开放他人的整份原件。
PRIVATE = {
    Flow.TICKET: ADMIN,
    Flow.CONTRACT: GENERAL_MANAGERS,
    Flow.SALES: GENERAL_MANAGERS,
    Flow.PROJECTS: GENERAL_MANAGERS,
    Flow.TASKS: GENERAL_MANAGERS,
    Flow.PURCHASES: GENERAL_MANAGERS | {'purchase_manager'},
    Flow.PARTNERS: ADMIN,
}


def _visible(user):
    """能看到的文件：PRIVATE 里的限本人，其他按目录的岗位。"""
    files = InboxFile.objects.filter(folder__in=folders_for(user))
    hidden = [flow for flow, roles in PRIVATE.items() if not has_role(user, roles)]
    if hidden:
        files = files.exclude(~Q(created_by=user), folder__flow__in=hidden)
    if kind := buy_kinds.limited(user):
        # 对上另一类采购单、询价单或对账的文件不给看；还没对上的按目录岗位，两边都能看到。
        other = [name for name in buy_kinds.KINDS if name != kind]
        others = InboxFile.objects.filter(summary__buy_kind__in=other).exclude(created_by=user)
        files = files.exclude(pk__in=others.values('pk'))
        # 合并来件同时含两类采购的信息，换岗后也不能继续查看。
        files = files.exclude(pk__in=InboxFile.objects.filter(summary__batches__has_any_keys=other).values('pk'))
    return files


def _actionable(files, user):
    # 管理员可以查阅个人票据，但不代办、不计入管理员待办。
    return files.exclude(~Q(created_by=user), folder__flow=Flow.TICKET)


def _file(user, file_id):
    file = lookup(InboxFile, file_id, 'file')
    _require(user, file.folder)
    if not _visible(user).filter(pk=file.pk).exists():
        raise PermissionDenied('这个目录里的文件只有放文件的本人能查看和处理。')
    return file


def require_current(actor, file):
    # 模型识别用时可能较长，办理前须按当前账号、投递人、目录设置重新判断。
    from .ask_data import current_reader

    fresh = current_reader(actor)
    current = _file(fresh, file.pk)
    if (
        current.status != file.status
        or (
            current.folder.flow in {Flow.STATEMENT, Flow.QUOTE, BILLS}
            and (current.summary != file.summary or current.mailed_from != file.mailed_from)
        )
        or _settings(current.folder) != _settings(file.folder)
    ):
        raise Conflict('目录已停用或设置发生变化，请刷新后核对。')


def original(user, file_id):
    file = _file(user, file_id)
    return file.original_name, _reopen(file)


def remove(actor, key, file_id):
    """移除一份没有处理成的文件（放错目录、传错内容）；已经登记过内容的只能撤销，不能移除。"""
    file = _file(actor, file_id)
    if file.folder.flow == Flow.TICKET and file.created_by_id != actor.pk:
        raise PermissionDenied('个人报销票据只能由上传人移除。')

    def execute(user):
        current = InboxFile.objects.select_for_update().get(pk=file.pk)
        if current.status not in {Status.PENDING, Status.REJECTED} or current.entries.exists():
            raise Conflict('这份文件已经登记过内容，不能移除；需要撤回请用「撤销入账」。')
        current.soft_delete(user)
        return audit(user, 'inbox.remove', current, filename=current.original_name)

    with _exclusive(file.folder):
        return perform(
            actor=actor,
            key=key,
            operation='inbox.remove',
            payload={'file': file.pk},
            authorize=lambda user: _require(user, file.folder),
            execute=execute,
        )


# ---- 处理 ----


@contextmanager
def _exclusive(folder):
    """同一个目录一次只处理一份文件，免得两边抢同一批流水。处理中断时，锁随数据库连接一起释放。"""
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', [LOCK, folder.pk])
        locked = cursor.fetchone()[0]
    if not locked:
        raise Conflict('这个目录正在处理另一份文件，请稍后在这份文件上点「重新处理」。')
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [LOCK, folder.pk])


def process(actor, file_id, data, *, unattended=False, initial=False, designated=False):
    """读取文件、登记、入账。一次没做完时返回 more 和 since，带着 since 再调一次接着做。

    post：目录没开自动入账时，由财务点「入账」传入；account：文件里没有本方账号时补填；
    gap_reason：余额接不上、人工核对后仍要导入时写明的依据；mapping：第一次见到的格式，由人核对过的列对应关系。
    """
    fields(data, {'post', 'since', 'account', 'gap_reason', 'mapping', 'review_id'})
    if not isinstance(data.get('post', False), bool):
        raise ValidationError({'post': '请选择是否入账。'})
    gap_reason = text(data, 'gap_reason', default='')
    since = _since(data)
    file = _file(actor, file_id)
    folder, more = file.folder, False
    asked = data.get('post', False)
    with _exclusive(folder):
        from .ask_data import current_reader

        actor = current_reader(actor)
        file = _file(actor, file_id)
        folder = file.folder
        if designated:
            _check_drop(actor, folder, file.mailed_from)
        if unattended and not folder.is_active:
            raise Conflict('目录已停用，自动处理已停止。')
        if (initial or unattended) and (file.processed_at or file.status == Status.REVERTED):
            # 同一请求重放只返回当前状态。整份撤销后，只有人主动重新处理才能恢复。
            return {**file_views([file], viewer=actor)[0], 'more': False, 'since': None}
        post, mapping = asked or (folder.is_active and folder.auto_post and not file.mailed_from), data.get('mapping')
        if data.get('account'):
            file.account = bank_import.own_account(text(data, 'account', maximum=40))
        try:
            if folder.flow == INVOICE:
                _read_invoices(actor, file, post, asked, mapping)
            elif folder.flow == BILLS:
                _read_bills(
                    actor, file, post and not file.summary.get('from_chat'), asked, mapping, data.get('review_id')
                )
            elif folder.flow in TABLES:
                _read_table(actor, file, post, asked, mapping)
            elif folder.flow in PAPERS:
                _read_paper(actor, file, asked)
            elif file.status != Status.DONE:
                _read_bank(actor, file, gap_reason, mapping)
        except _Rejected as exc:
            if file.status not in {Status.PENDING, Status.REJECTED}:
                raise Conflict(exc.message) from exc
            _conclude(actor, file, Status.REJECTED, exc.message, exc.flags)
        else:
            if folder.flow == BANK:
                require_current(actor, file)
            resume = since
            since = since or timezone.now()
            more = folder.flow == BANK and _post_bank(actor, file, post, resume, asked)
        if not more and file.processed_at is None:
            file.processed_at = timezone.now()
            file.save(update_fields=['processed_at', 'updated_at'])
            _notify(actor, file, unattended)
    return {**file_views([file], viewer=actor)[0], 'more': more, 'since': since.isoformat() if since else None}


def _since(data):
    raw = data.get('since')
    since = parse_datetime(raw) if isinstance(raw, str) else None
    return since if since and timezone.is_aware(since) else None


def _conclude(actor, file, status, message, summary, **detail):
    file.status, file.message, file.summary = status, message[:1000], summary
    save(file, actor)
    audit(actor, 'inbox.process', file, filename=file.original_name, status=status, message=file.message, **detail)


def _reason(exc):
    detail = exc.detail
    if isinstance(detail, dict) and 'detail' in detail:
        detail = detail['detail']
    return bank_suggest.message(detail).rstrip('。')


def _errors(errors):
    shown = '；'.join(f'第 {error["row"]} 行：{error["message"]}'.rstrip('。') for error in errors[:5])
    return f'{shown}；共 {len(errors)} 处' if len(errors) > 5 else shown


def _recognised(preview, mapping):
    """这份文件是不是靠认列或 AI 读的。第一次见到的格式要有人核对列对应，之后同样的表头自动处理。"""
    seen = preview.get('recognized')
    if not seen:
        return {}, []
    if not seen['confirmed'] and not mapping:
        by = f'由{seen["provider"]}识别' if seen['by'] == 'ai' else '系统按表头'
        raise _Rejected(f'第一次收到这种格式，{by}了每一列，请核对一次；以后同样格式自动处理', recognized=seen)
    notices = [notice['message'] for notice in seen['notices'][:5]]
    return {
        'review': bool(seen['doubtful']),
        'recognition': (
            '模型识别 · ' + seen.get('provider', '')
            if seen.get('by') == 'ai'
            else '复用已确认列'
            if seen.get('confirmed')
            else '表头规则'
        ),
    }, notices


def _read_bank(actor, file, gap_reason, mapping):
    """读取流水、核对余额、登记新流水。撤销过的文件流水都在，只把撤销的行放回待处理。"""
    if file.status == Status.REVERTED:
        with transaction.atomic():
            file.entries.filter(state=State.HELD).update(state=State.OPEN, note='')
            _conclude(actor, file, Status.DONE, '', file.summary)
        return
    try:
        preview = bank_import.preview(
            actor, _reopen(file), manual_account=file.account or file.folder.account, mapping=mapping
        )
    except ValidationError as exc:
        missing = isinstance(exc.detail, dict) and 'account_required' in exc.detail
        raise _Rejected(_reason(exc), **({'account_required': True} if missing else {})) from exc
    review, seen = _recognised(preview, mapping)
    if preview['errors']:
        raise _Rejected(_errors(preview['errors']), **review)
    records = preview['rows']
    fresh = [record for record in records if record['status'] not in bank_import.SKIPS]
    balance, message = bank_balance.check(records) if fresh else ('', '这份文件里的流水之前都已登记，没有新的')
    if balance == bank_balance.GAP:
        if not gap_reason:
            raise _Rejected(f'余额接不上，整份没有导入：{message}', gap=True)
        file.gap_reason = gap_reason
        message = f'余额接不上，由{_person(actor)}核对后导入：{gap_reason}'
    summary = {
        'rows': len(records),
        'known': len(records) - len(fresh),
        'balance': balance,
        'recognition': '标准表头',
        **review,
    }
    notices = [*(notice['message'].rstrip('。') for notice in preview['notices'][:3]), *seen]
    try:
        with transaction.atomic():
            require_current(actor, file)
            newest = BankRecord.all_objects.aggregate(top=Max('pk'))['top'] or 0
            if fresh:
                bank_import.confirm(actor, preview['token'])
            banks = BankRecord.objects.filter(pk__gt=newest, source__file_sha256=file.sha256).order_by('pk')
            InboxEntry.objects.bulk_create(
                InboxEntry(file=file, row=bank.source['row'], bank=bank, created_by=actor, updated_by=actor)
                for bank in banks
            )
            _conclude(
                actor,
                file,
                Status.DONE,
                '；'.join(part for part in (message, *notices) if part),
                summary,
                rows=len(records),
                imported=len(banks),
                gap_reason=file.gap_reason,
            )
    except APIException as exc:
        raise _Rejected(_reason(exc)) from exc


def _post_bank(actor, file, post, since, asked):
    """逐笔入账，超过时间没做完返回 True。

    开了自动入账的目录，以前的文件里没对上的也一起再试：客户、供应商或对账单可能是后来才补齐的。
    """
    rows = waiting(InboxEntry.objects.filter(bank__isnull=False, state__in=[State.OPEN, State.READY]))
    # 时间戳只用于续跑。首次处理在目录锁内按待办状态取数，同刻写入或时钟回拨也不能漏行。
    if since is not None:
        rows = rows.filter(updated_at__lt=since)
    rows = rows.filter(file__folder=file.folder) if file.folder.auto_post else rows.filter(file=file)
    first = Case(When(file=file, then=0), default=1, output_field=IntegerField())
    ctx, deadline = bank_suggest.Context(), time.monotonic() + BUDGET
    for index, entry in enumerate(list(rows.select_related('bank', 'file__folder').order_by(first, 'pk'))):
        if index and time.monotonic() > deadline:
            return True
        # 有看不清或核对不上的地方，自动入账的目录也要等人点一下。
        explicit = asked and entry.file_id == file.pk
        unattended = (
            file.folder.is_active and post and not entry.file.mailed_from and not entry.file.summary.get('review')
        )
        _try_bank(actor, entry, ctx, explicit or unattended)
    return False


def _try_bank(actor, entry, ctx, post):
    bank = entry.bank
    bank.net_remaining = entry.left
    found = bank_suggest.suggest(bank, ctx)
    sure = bool(found and found['sure'])
    if not (sure and post):
        note = f'{found["label"]}（{found["basis"]}）' if sure else _why_not(bank, found, ctx)
        _record(actor, entry, state=State.READY if sure else State.OPEN, note=note)
        return
    folder = entry.file.folder
    reason = f'收件目录「{folder.name}」{"自动" if folder.auto_post else "确认"}入账：{entry.file.original_name}第{entry.row}行'
    try:
        with transaction.atomic():
            matches = bank_suggest.apply(actor, f'inbox:{entry.pk}:{entry.round}', bank, found, reason)
            if found['action'] == 'internal_transfer':
                tracked = [['transfer', offset_id] for offset_id in matches]
            else:
                # 记下哪些收付款是这次新登记的：撤销时一并冲销；匹配的是原来就登记过的，撤销时只解除匹配。
                paid = (
                    dict(BankMatch.objects.filter(pk__in=matches).values_list('pk', 'payment_id'))
                    if found['action'] in {'allocate', 'allocate_multi', 'batch'}
                    else {}
                )
                tracked = [[match, paid.get(match)] for match in matches]
            _record(
                actor,
                entry,
                state=State.POSTED,
                note=f'{found["label"]}（{found["basis"]}）',
                matches=tracked,
            )
        ctx.forget()
    except APIException as exc:
        _record(actor, entry, state=State.OPEN, note=f'{found["label"]}，但没能入账：{_reason(exc)}', matches=[])


def _why_not(bank, found, ctx):
    if bank.needs_review:
        return '银行没有给出对方户名，请先到银行流水核实户名'
    if found and found.get('doubt'):
        return f'{found["doubt"]}。可能是：{found["label"]}'
    if found:
        return found['label']
    incoming = bank.amount > 0
    partner, _ = ctx.partner(bank)
    if partner is None:
        return f'往来单位里没有唯一对应「{bank.counterparty}」的{"客户" if incoming else "供应商"}'
    return f'「{partner.name}」没有金额对得上的{"待收款" if incoming else "已确认对账单"}'


def _record(actor, entry, **values):
    for name, value in values.items():
        setattr(entry, name, value[:1000] if name == 'note' else value)
    entry.updated_by = actor
    entry.save(update_fields=[*values, 'updated_by', 'updated_at'])


# ---- 发票 ----


def _settled(message):
    """不登记、也不用人管的发票行：台账里已有同一张，或税务状态本来就不该登记（作废、已相抵、金额为 0）。"""
    return message.endswith(('已在台账登记', '不登记')) or '内容完全相同' in message


def _recheck(message):
    """问题出在台账里已有的那张：税务已作废但台账仍有效，或两边金额不一致。"""
    return '台账中该发票仍有效' in message or '已在台账登记，但' in message


def _read_invoices(actor, file, post, asked, mapping):
    """读取发票并逐行给出结果；post 为真时登记能登记的。重新处理时再读一遍原件，补建的往来单位随之生效。"""
    try:
        preview = transfers.preview(actor, 'invoices', _reopen(file), mapping=mapping)
    except ValidationError as exc:
        raise _Rejected(_reason(exc)) from exc
    review, seen = _recognised(preview, mapping)
    post = asked or (post and not review.get('review'))
    if preview['errors']:
        raise _Rejected(_errors(preview['errors']), **review)
    verdicts = {row['row']: row for row in preview['duplicate_rows']}
    entries = {entry.row: entry for entry in file.entries.select_related('invoice')}
    # 整份撤销时作废过的发票，重新处理就是要重新登记，不再当作疑似重复。
    again = [row for row, verdict in verdicts.items() if verdict['kind'] == 'suspect' and _held(entries.get(row))]
    candidates = {row['row'] for row in preview['rows'] if row['row'] not in verdicts or row['row'] in again}
    dismissed = set(
        InboxEntry.objects.filter(file__folder=file.folder, invoice=None)
        .exclude(dismissed='')
        .exclude(number='')
        .values_list('number', flat=True)
    )
    fresh = [
        row['row']
        for row in preview['rows']
        if row['row'] in candidates
        and not (row['row'] in entries and entries[row['row']].dismissed)
        and str(row['data'].get('invoice_number') or '') not in dismissed
    ]
    try:
        with transaction.atomic():
            created = {}
            if post and fresh:
                require_current(actor, file)
                result = transfers.confirm(
                    actor, 'invoices', preview['token'], confirm_rows=again, only_invoice_rows=fresh
                )
                skipped = {row['row'] for row in result['skipped_rows']}
                order = [row['row'] for row in preview['rows'] if row['row'] not in skipped]
                created = dict(zip(order, result['results'], strict=True))
            known = _invoice_entries(actor, file, preview['rows'], verdicts, again, created, entries)
            summary = {'rows': len(preview['rows']), 'known': known, 'recognition': '标准表头', **review}
            message = '；'.join(
                part for part in ((preview['source_notice'] or '').partition('注意：')[2], *seen) if part
            )
            _conclude(actor, file, Status.DONE, message, summary, rows=summary['rows'], imported=len(created))
    except APIException as exc:
        raise _Rejected(_reason(exc)) from exc


def pending_bill_files(user):
    return _visible(user).filter(
        folder__flow=BILLS, folder__is_active=True, status=Status.PENDING, summary__has_key='review_id'
    )


def _read_bills(actor, file, post, asked, mapping, review_id):
    if file.status == Status.DONE:
        raise Conflict('该文件已处理，请在承兑汇票台账核对。')
    if not file.folder.is_active:
        raise Conflict('目录已停用，请联系管理员。')
    if asked and (
        not isinstance(review_id, str)
        or not review_id
        or review_id != file.summary.get('review_id')
        or mapping is not None
    ):
        raise Conflict('请先核对这份文件最新的票号、方向和金额。')
    mapping = mapping or file.summary.get('mapping')
    try:
        data = bills_import.preview(actor, _reopen(file), mapping=mapping, intake=True)
    except ValidationError as exc:
        raise _Rejected(_reason(exc)) from exc
    require_current(actor, file)
    review, notices = _recognised(data, mapping)
    if data['errors']:
        raise _Rejected(_errors(data['errors']), **review)
    info = data['summary']
    current_id = hashlib.sha256(f'{file.pk}:{info["review_id"]}'.encode()).hexdigest()
    if asked and review_id != current_id:
        raise Conflict('原票或台账已变化，请重新处理后核对。')
    ready = info['income_count'] + info['expense_count']
    summary = {
        'rows': data['count'],
        'known': info['skipped_existing'],
        'invalid': info['skipped_invalid'],
        'recognition': '银行原始电票' if info['mode'] == 'bank_raw' else '标准表头',
        **review,
    }
    message = f'{info["check"]} 收票 {info["income"]} 元，付票 {info["expense"]} 元。'
    # 邮件、聊天、非银行原件和缺少成功凭据的清单，始终先核对。旧的待确认批次不能通过重试转成自动办理。
    if ready and not asked and not (post and info['automatic'] and not file.processed_at and not file.mailed_from):
        summary.update(
            ready=ready,
            review_id=current_id,
            sample=_sample(BILLS, data),
            review=bool(review.get('review') or not info['automatic'] or file.mailed_from),
        )
        if mapping:
            summary['mapping'] = mapping
        message += info['manual_reason'] + '请核对原件后导入台账。'
        _conclude(actor, file, Status.PENDING, '；'.join([message, *notices]), summary)
        return
    with transaction.atomic():
        if ready:
            InboxFolder.objects.select_for_update().get(pk=file.folder_id)
            require_current(actor, file)
            try:
                result = bills_import.confirm(actor, data['token'])
            except (Conflict, ValidationError) as exc:
                raise _Rejected(_reason(exc)) from exc
            summary['imported'] = result['count']
            message += '已登记承兑汇票，未发起付款。请在承兑汇票台账查看核销。'
        _conclude(actor, file, Status.DONE, message, summary, imported=summary.get('imported', 0))


def _read_table(actor, file, post, asked, mapping):
    """物料、采购单等表格：先试跑，全部通过才导入，一行不对整份不导。没开自动处理时停在待处理，等人点「导入」。"""
    if file.status == Status.DONE:
        raise Conflict('这份文件已经处理过；要补充或更正，请在对应模块里修改，或放入新的文件。')
    resource = file.folder.flow
    # 列对应已由人核对过、只是还没点导入的，不用再核对一次。
    mapping = mapping or file.summary.get('mapping')
    try:
        preview = transfers.preview(actor, resource, _reopen(file), mapping=mapping)
    except ValidationError as exc:
        raise _Rejected(_reason(exc)) from exc
    review, seen = _recognised(preview, mapping)
    if preview['errors']:
        raise _Rejected(_errors(preview['errors']), **review)
    # 疑似重复的不替人决定：不导入，写明在哪里处理。
    known = sum(row['kind'] == 'skip' for row in preview['duplicate_rows'])
    suspects = len(preview['duplicate_rows']) - known
    total = preview['count']
    ready = total - known - suspects
    summary = {'rows': total, 'known': known, 'recognition': '标准表头', **review}
    notes = [*seen]
    if suspects:
        notes.append(f'{suspects} 行疑似重复，没有导入；确认不是重复的，请在对应模块用「导入」勾选后导入')
    if preview['duplicate_import']:
        ready, summary['known'] = 0, total
        notes.append('相同内容以前导入过，没有重复导入')
    if ready and not (asked or (post and not review.get('review'))):
        waiting_note = f'读出 {ready} 行，核对无误后点「导入」'
        summary.update(ready=ready, sample=_sample(resource, preview), **({'mapping': mapping} if mapping else {}))
        _conclude(actor, file, Status.PENDING, '；'.join([waiting_note, *notes]), summary)
        return
    try:
        with transaction.atomic():
            if ready:
                require_current(actor, file)
                summary['imported'] = transfers.confirm(actor, resource, preview['token'])['count']
            _conclude(actor, file, Status.DONE, '；'.join(notes), summary, imported=summary.get('imported', 0))
    except APIException as exc:
        raise _Rejected(_reason(exc)) from exc


def _read_paper(actor, file, asked):
    """合同、报价单、对账单、送货单、票据：读出内容并找到对应的单据，由人在原来的页面核对后保存。"""
    if file.folder.flow == Flow.TICKET and file.created_by_id != actor.pk:
        raise PermissionDenied('个人报销票据只能由上传人办理。')
    if file.status == Status.DONE:
        raise Conflict('这份文件已经处理过。')
    if asked:
        _conclude(actor, file, Status.DONE, f'由{_person(actor)}处理：{file.message}', {})
        return
    try:
        found = inbox_papers.read(actor, file.folder.flow, _reopen(file))
    except ValidationError as exc:
        raise _Rejected(_reason(exc)) from exc
    require_current(actor, file)
    link = found.link + ('&' if '?' in found.link else '?') + f'inbox={file.pk}'
    status = Status.DONE if found.finished else Status.PENDING
    _conclude(actor, file, status, found.message, found.data if found.finished else {**found.data, 'link': link})


def _sample(resource, preview):
    """读出的内容，供人导入前核对；整列都空的不列，导入后不再保留。"""
    source = preview['rows'] if resource == BILLS else preview['rows'][:200]
    rows = [(row['row'], row['data'], row.get('status', '')) for row in source]
    limit = None if resource == BILLS else 100
    choices = bills_import.INTAKE_COLUMNS if resource == BILLS else transfers.SCHEMAS[resource][1]
    columns = [(label, key) for label, key in choices if any(data.get(key) for _, data, _ in rows)]
    return {
        'columns': [label for label, _ in columns],
        'rows': [
            {'row': line, 'status': status, 'values': [str(data.get(key) or '')[:limit] for _, key in columns]}
            for line, data, status in rows
        ],
    }


def _held(entry):
    return entry is not None and entry.state == State.HELD


def _invoice_entries(actor, file, rows, verdicts, again, created, entries):
    """逐行写下结果，返回之前已登记过的行数。"""
    matcher, known = Matcher(), 0
    numbers = [str(row['data'].get('invoice_number') or '')[:64] for row in rows]
    older = InboxEntry.objects.filter(
        file__folder=file.folder, number__in=[number for number in numbers if number], invoice=None
    ).exclude(file=file)
    # 税务导出常常前后重叠：上次标过「不用处理」的同一张，这次不再问。
    settled_before = dict(older.exclude(dismissed='').values_list('number', 'dismissed'))
    for row, number in zip(rows, numbers, strict=True):
        line, data = row['row'], row['data']
        entry = entries.get(line) or InboxEntry(file=file, row=line, number=number, created_by=actor)
        verdict = None if line in again else verdicts.get(line)
        message = verdict['message'].partition('行：')[2] if verdict else ''
        values = {'updated_by': actor}
        if line in created:
            values.update(_registered(created[line], matcher))
        elif verdict and _settled(message):
            known += message.endswith('已在台账登记') and entry.invoice_id is None
            if entry.pk is None or entry.invoice_id or entry.dismissed:
                continue
            values['dismissed'] = message
        elif entry.invoice_id and not entry.invoice.void_reason:
            continue
        elif verdict:
            values.update(state=State.RECHECK if _recheck(message) else State.OPEN, note=message[:1000])
        else:
            link = '；'.join(value for key, value in (row.get('matches') or {}).items() if key != 'partner' and value)
            values.update(state=State.READY, note=f'可以登记{f"，关联 {link}" if link else ""}'[:1000])
        if entry.pk is None and line not in created and number in settled_before:
            values['dismissed'] = settled_before[number]
        entry.detail = {
            'direction': data.get('direction'),
            'date': data.get('invoice_date'),
            'partner': (row.get('matches') or {}).get('partner') or data.get('partner'),
            'amount': data.get('amount'),
        }
        for name, value in values.items():
            setattr(entry, name, value)
        entry.save()
    older.filter(dismissed='').update(dismissed=f'同一张发票已在后来的文件「{file.original_name}」里处理'[:500])
    return known


def _registered(invoice, matcher):
    """登记成功的一行：关联上了，或本来就没有单据可关联的，到此为止；该单位还有没开完票的单据时请人确认。"""
    values = {'invoice_id': invoice['id'], 'dismissed': ''}
    code = invoice['sale_code'] or invoice['purchase_code'] or invoice['entry_title']
    if code:
        return {**values, 'state': State.POSTED, 'note': f'已登记，关联 {code}'}
    if invoice['direction'] == Invoice.Direction.INPUT and (refs := unresolved_pos(invoice.get('note') or '')):
        hint = invoice.get('link_hint') or f'请核对票面采购单号 {"、".join(refs[:3])} 和原应付'
        return {**values, 'state': State.LINK, 'note': f'已登记；{hint}'}
    if invoice['direction'] == Invoice.Direction.INPUT and billing_period(invoice.get('note')):
        return {**values, 'state': State.LINK, 'note': '已登记，请财务到发票台账按票面采购账期核对。'}
    partner = Invoice.objects.select_related('partner').get(pk=invoice['id']).partner
    count = matcher.open_orders(invoice['direction'], partner)
    if not count:
        return {**values, 'state': State.POSTED, 'note': f'已登记；「{partner.name}」没有待开票的单据，不用关联'}
    kind = '合同没开完票' if invoice['direction'] == Invoice.Direction.OUTPUT else '采购单没收完票'
    note = f'已登记；「{partner.name}」还有 {count} 张{kind}，请确认这张发票属于哪一张'
    if invoice.get('link_hint'):
        note = f'已登记；{invoice["link_hint"]}'
    return {**values, 'state': State.LINK, 'note': note}


# ---- 待处理清单 ----


def _annotated(queryset):
    """按业务记录的现状判断每一行是否还要人处理：在银行流水、发票台账里办完的，这里随之消失。"""
    bank = banking.with_remaining(BankRecord.objects.filter(pk=OuterRef('bank'), void_reason=''))
    live = Invoice.objects.filter(void_reason='')
    from .invoices import waiting_invoices

    unlinked = waiting_invoices()
    # 旧版对没有待收票单据的供应商一概显示“不用关联”。按今天的原票判断，不重导、不改历史状态。
    return (
        queryset.alias(invoice_memo=Func('invoice__note', template='NORMALIZE(%(expressions)s, NFKC)'))
        .annotate(
            # 流水已作废或这一行没有流水时为 0。
            left=Coalesce(Subquery(bank.values('net_remaining')), Value(Decimal('0'))),
            unlinked=Exists(unlinked.filter(pk=OuterRef('invoice'))),
            known=Exists(live.filter(invoice_number=OuterRef('number'))),
        )
        .annotate(
            is_waiting=ExpressionWrapper(
                Q(dismissed='')
                & (
                    Q(left__gt=0)
                    | Q(state=State.LINK, unlinked=True)
                    | Q(
                        state=State.POSTED,
                        unlinked=True,
                        invoice__direction=Invoice.Direction.INPUT,
                        invoice_memo__iregex=PO_TOKEN.pattern,
                    )
                    | Q(state=State.RECHECK, known=True)
                    | Q(state__in=[State.OPEN, State.READY], bank=None, known=False)
                ),
                output_field=BooleanField(),
            )
        )
    )


def waiting(queryset):
    return _annotated(queryset).filter(is_waiting=True)


def pending_files(user):
    """还有事要做的文件：没处理成的，或有行要人处理的。"""
    files = _actionable(_visible(user), user)
    rows = waiting(InboxEntry.objects.filter(file__in=files)).order_by().values('file')
    return files.filter(Q(status__in=[Status.PENDING, Status.REJECTED]) | Q(pk__in=rows))


def waiting_files(user):
    """工作台卡片：还要人处理的收件文件。"""
    files = pending_files(user).filter(folder__is_active=True).select_related('folder', 'created_by').order_by('pk')
    return [
        {**view, 'title': f'{view["folder_name"]} · {view["name"]}'}
        for view in file_views(list(files[:200]), viewer=user)
    ]


def file_views(files, *, sample=False, viewer=None):
    counts = {
        row['file']: row
        for row in _annotated(InboxEntry.objects.filter(file__in=files))
        .order_by()
        .values('file')
        .annotate(
            waiting=Count('pk', filter=Q(is_waiting=True) & ~Q(state=State.READY)),
            ready=Count('pk', filter=Q(is_waiting=True, state=State.READY)),
            posted=Count('pk', filter=Q(is_waiting=False, state__in=[State.POSTED, State.LINK])),
        )
    }
    result = []
    for file in files:
        count, summary = counts.get(file.pk, {}), file.summary
        ticket_readonly = file.folder.flow == Flow.TICKET and (not viewer or file.created_by_id != viewer.pk)
        result.append(
            {
                'id': file.pk,
                'folder': file.folder_id,
                'folder_name': file.folder.name,
                'flow': file.folder.flow,
                'name': file.original_name,
                'mailed_from': file.mailed_from,
                'size': file.size,
                'uploaded_by': _person(file.created_by),
                'uploaded_at': file.created_at.isoformat(),
                'status': file.status,
                'status_label': file.get_status_display(),
                'message': file.message,
                'finished': file.processed_at is not None,
                'rows': summary.get('rows', 0),
                **(
                    {'review_id': summary.get('review_id', ''), 'invalid': summary.get('invalid', 0)}
                    if file.folder.flow == BILLS
                    else {}
                ),
                'known': summary.get('known', 0),
                'balance': summary.get('balance', ''),
                'account_required': summary.get('account_required', False),
                'gap': summary.get('gap', False),
                'recognized': summary.get('recognized'),
                'recognition': summary.get('recognition', ''),
                'review': summary.get('review', False),
                'table': file.folder.flow in TABLES,
                'paper': file.folder.flow in PAPERS,
                'claim_ready': bool(
                    viewer
                    and file.folder.flow == Flow.TICKET
                    and file.folder.is_active
                    and file.status == Status.PENDING
                    and summary.get('claim_token')
                    and file.created_by_id == viewer.pk == summary.get('claim_owner')
                ),
                'ticket_readonly': ticket_readonly,
                'statement_review': f'{summary["statement_link"]}&inbox={file.pk}'
                if file.folder.flow == Flow.STATEMENT
                and file.folder.is_active
                and file.status == Status.DONE
                and summary.get('statement_link')
                else '',
                'link': summary.get('link', '') if file.status == Status.PENDING and not ticket_readonly else '',
                **({'sample': summary.get('sample')} if sample else {}),
                'waiting': count.get('waiting', 0),
                'ready': count.get('ready', 0) or (summary.get('ready', 0) if file.status == Status.PENDING else 0),
                'posted': count.get('posted', 0) or summary.get('imported', 0),
            }
        )
    return result


def _page(params):
    raw = str(params.get('page') or 1)
    return int(raw) if raw.isdigit() and 0 < int(raw) < 100000 else 1


def _size(params, default):
    raw = str(params.get('page_size') or default)
    return min(int(raw), 200) if raw.isdigit() and int(raw) else default


def files_view(user, params):
    queryset = _visible(user).select_related('folder', 'created_by')
    if params.get('folder'):
        queryset = queryset.filter(folder=identity(params['folder'], 'folder'))
    if params.get('file'):
        queryset = queryset.filter(pk=identity(params['file'], 'file'))
    page, size = _page(params), _size(params, 20)
    return {
        'count': queryset.count(),
        'page_size': size,
        'results': file_views(
            list(queryset[(page - 1) * size : page * size]), sample=bool(params.get('file')), viewer=user
        ),
    }


def entries_view(user, params):
    """逐行清单。默认只列还要人处理的；view=all 列出全部，用来核对一份文件每一行的去向。"""
    queryset = _annotated(InboxEntry.objects.filter(file__in=_visible(user)))
    for name, path in (('folder', 'file__folder'), ('file', 'file')):
        if params.get(name):
            queryset = queryset.filter(**{path: identity(params[name], name)})
    if params.get('view') != 'all':
        queryset = queryset.filter(is_waiting=True)
    page, size = _page(params), _size(params, PAGE)
    rows = queryset.select_related('file__folder', 'bank', 'invoice__partner')[(page - 1) * size : page * size]
    return {'count': queryset.count(), 'page_size': size, 'results': [_entry_view(entry) for entry in rows]}


def _entry_view(entry):
    bank, invoice, detail = entry.bank, entry.invoice, entry.detail
    if bank:
        shown = {'date': str(bank.date), 'name': bank.counterparty, 'amount': str(bank.amount), 'memo': bank.reason}
        shown['memo'] = (shown['memo'].partition('行；')[2] or shown['memo']).strip('；; ')
    elif invoice:
        shown = {'date': str(invoice.invoice_date), 'name': invoice.partner.name, 'amount': str(invoice.amount)}
    else:
        shown = {'date': detail.get('date'), 'name': detail.get('partner'), 'amount': detail.get('amount')}
    status, note = entry.state, entry.note
    if invoice and entry.is_waiting and entry.state == State.POSTED:
        status = State.LINK
        note = '已登记，请核对票面采购单号和原应付：' + '、'.join(unresolved_pos(invoice.note)[:3])
    return {
        'id': entry.pk,
        'file': entry.file_id,
        'file_name': entry.file.original_name,
        'folder_name': entry.file.folder.name,
        'flow': entry.file.folder.flow,
        'row': entry.row,
        'direction': detail.get('direction', ''),
        'number': entry.number,
        'memo': '',
        **shown,
        'bank': entry.bank_id,
        'invoice': entry.invoice_id,
        'waiting': entry.is_waiting,
        'status': status if entry.is_waiting else '',
        'status_label': _status_label(entry),
        'note': entry.dismissed or note,
        'dismissed': bool(entry.dismissed),
    }


def _status_label(entry):
    if entry.dismissed:
        return '不用处理'
    if entry.is_waiting:
        if entry.state == State.POSTED:
            return State.LINK.label if entry.invoice_id else '入账后被人工撤销'
        return entry.get_state_display()
    record = entry.bank or entry.invoice
    if record is not None and record.void_reason:
        return '已作废'
    if entry.state in {State.POSTED, State.LINK}:
        return '已入账' if entry.bank_id else '已登记'
    return '已由人工处理'


def dismiss(actor, key, data):
    """把几行标为不用处理（手续费、不归公司管的发票等），写明原因；undo 恢复。流水和发票本身不变。"""

    def execute(user):
        fields(data, {'ids', 'reason', 'undo'})
        ids = data.get('ids')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
            raise ValidationError({'ids': '请选择 1 至 200 行。'})
        ids = sorted({identity(value, 'ids') for value in ids})
        undo = data.get('undo') is True
        reason = '' if undo else text(data, 'reason')
        entries = list(
            InboxEntry.objects.select_for_update(of=('self',)).select_related('file__folder').filter(pk__in=ids)
        )
        if len(entries) != len(ids):
            raise ValidationError({'ids': '有的行已经不存在，请刷新后重试。'})
        visible = _visible(user).filter(pk__in={entry.file_id for entry in entries})
        if set(visible.values_list('pk', flat=True)) != {entry.file_id for entry in entries}:
            raise PermissionDenied('无权处理所选文件。')
        for entry in entries:
            _require(user, entry.file.folder)
            _record(user, entry, dismissed=reason)
            audit(user, 'inbox.dismiss', entry, filename=entry.file.original_name, row=entry.row, reason=reason)
        return {'count': len(entries)}

    return perform(
        actor=actor,
        key=key,
        operation='inbox.dismiss',
        payload=data,
        authorize=lambda user: require_role(user, ROLES),
        execute=execute,
    )


# ---- 整份撤销 ----


def revert(actor, file_id, data):
    """整份撤销：只冲回这份文件入账产生的匹配、收付款和发票，人工做的不动。没做完时返回 more。

    银行流水默认保留（它是银行的事实，作废后同一笔不能再次导入）；void_records 为真时连同流水一起作废。
    """
    fields(data, {'reason', 'void_records', 'since'})
    reason = text(data, 'reason', maximum=300)
    void_records = data.get('void_records') is True
    file = _file(actor, file_id)
    with _exclusive(file.folder):
        file.refresh_from_db(fields=['status', 'message', 'summary'])
        if file.folder.flow in TABLES:
            raise Conflict('表格导入的是普通单据，不能整份撤销，请在对应模块里逐条作废或删除。')
        if file.status != Status.DONE:
            raise Conflict('这份文件没有已入账的内容可以撤销。')
        change_approval.review(
            actor,
            'inbox.revert',
            {'file': file.pk, 'reason': reason, 'void_records': void_records},
            'boss_reversal',
            f'整份撤销：{file.original_name}',
            f'冲回这份文件入账的收付款和发票{"，连同银行流水一起作废" if void_records else ""}。原因：{reason}',
            again='since' in data,
        )
        since, more = _since(data) or timezone.now(), False
        booked = Q(state__in=[State.POSTED, State.LINK])
        rows = file.entries.filter(updated_at__lt=since).filter(
            booked | Q(bank__isnull=False, bank__void_reason='') if void_records else booked
        )
        deadline = time.monotonic() + BUDGET
        for index, entry in enumerate(list(rows.select_related('bank', 'invoice').order_by('pk'))):
            if index and time.monotonic() > deadline:
                more = True
                break
            try:
                with transaction.atomic(), change_approval.running():
                    _undo(actor, entry, reason, void_records)
            except APIException as exc:
                _record(actor, entry, note=f'撤销没成功：{_reason(exc)}')
        if not more:
            failed = file.entries.filter(note__startswith='撤销没成功：', updated_at__gte=since).count()
            message = f'已撤销：{reason}' + (f'；有 {failed} 行没能撤销，原因见明细' if failed else '')
            status = Status.DONE if failed else Status.REVERTED
            file.status, file.message = status, message[:1000]
            save(file, actor)
            audit(
                actor,
                'inbox.revert',
                file,
                filename=file.original_name,
                reason=reason,
                void_records=void_records,
                failed=failed,
            )
    return {**file_views([file])[0], 'more': more, 'since': since.isoformat()}


def _undo(actor, entry, reason, void_records):
    tag = f'inbox-undo:{entry.pk}:{entry.round}'
    if entry.invoice_id:
        if not entry.invoice.void_reason:
            invoices.void_invoice(actor, tag, entry.invoice_id, {'reason': reason})
    else:
        transfer_ids = [item[1] for item in entry.matches if item and item[0] == 'transfer']
        booked = dict(item for item in entry.matches if item and item[0] != 'transfer')
        # 人工已经撤销过的匹配/互转不再动，它对应的收付款可能已另作他用。
        live = list(
            BankMatch.objects.filter(pk__in=booked, reversal__isnull=True)
            .select_related('payment__entry')
            .order_by('pk')
        )
        paid = [match.payment.entry for match in live if match.payment_id]
        # 一笔付款可能核销了几个项目的对账单：先按全局顺序一次锁齐，再逐条冲回。
        mutation_lock()
        list(Project.objects.select_for_update().filter(pk__in={e.project_id for e in paid}).order_by('pk'))
        list(Entry.objects.select_for_update().filter(pk__in={e.pk for e in paid}).order_by('pk'))
        for match in live:
            banking.unmatch(actor, f'{tag}:{match.pk}', match.pk, {'reason': reason})
            if booked[match.pk]:
                day = max(timezone.localdate(), match.payment.date).isoformat()
                finance.reverse(actor, f'{tag}:{match.pk}:pay', booked[match.pk], {'date': day, 'reason': reason})
        if transfer_ids:
            from ..models import BankOffset

            for offset in BankOffset.objects.filter(
                pk__in=transfer_ids, kind=BankOffset.Kind.TRANSFER, reversal__isnull=True
            ).order_by('pk'):
                banking.internal_transfer(
                    actor,
                    f'{tag}:transfer:{offset.pk}',
                    offset.source_id,
                    {'offset': offset.pk, 'reason': reason},
                    reverse=True,
                )
        if void_records and not entry.bank.void_reason:
            banking.void(actor, f'{tag}:void', entry.bank_id, {'reason': reason})
    _record(actor, entry, state=State.HELD, matches=[], round=entry.round + 1, note=f'已撤销：{reason}')


# ---- 提醒 ----


def _notify(actor, file, unattended):
    """第一次处理完还有事要人做时，提醒能处理这个目录的其他人；放文件的人在页面上已经看到结果，自动收的才提醒他。"""
    view = file_views([file], viewer=actor)[0]
    if file.status == Status.REJECTED:
        problem = f'整份没有处理：{file.message}'
    elif view['link'] or (file.folder.flow == BILLS and view['ready']):
        problem = file.message
    elif view['waiting'] or view['ready']:
        parts = [f'已入账 {view["posted"]} 笔']
        parts += [f'{view["ready"]} 笔等确认入账'] if view['ready'] else []
        parts += [f'{view["waiting"]} 笔要人处理'] if view['waiting'] else []
        problem = '，'.join(parts)
    else:
        return
    roles = set(file.folder.roles) & set(FLOWS[file.folder.flow]['roles']) or ADMIN
    people = [] if file.folder.flow in PRIVATE else users_with_roles(roles, exclude_ids=[actor.pk])
    if unattended:
        people.append(actor.pk)
    if kind := file.summary.get('buy_kind'):
        people = [pk for seen, ids in buy_kinds.audiences(people).items() if seen in (None, kind) for pk in ids]
    notify_on_commit(
        people,
        f'收件目录「{file.folder.name}」有文件要处理',
        f'{file.original_name}：{problem}'[:400],
        f'/inbox?file={file.pk}',
    )


def _person(user):
    return (user.display_name or user.username) if user else ''
