"""供应商收款账号改动：登记后由另一位财务打档案里的电话核实，确认了才写进档案。

冒充供应商发“账号变更通知”是最常见的付款诈骗，所以改的人和确认的人必须不同，也不能只凭通知上的号码核实。
"""

import re
from datetime import timedelta

from django.db.models import Exists, OuterRef
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import BUSINESS_FINANCE, FINANCE, SUPPLIER_WRITERS, has_role, require_role
from apps.core.wecom import notify_on_commit, users_with_roles

from ..models import Partner, PartnerBankChange
from .common import audit, fields, identity, save, text
from .procurement_rules import rules

FIELDS = ('bank_name', 'bank_account')
READERS = FINANCE | SUPPLIER_WRITERS
Status = PartnerBankChange.Status
# 刚改过的电话可能就是骗子留的，这段时间内要另找号码核实。
PHONE_DAYS = 90


def plain(value):
    return re.sub(r'[\s-]', '', value)


def hold(partner, before, actor):
    """保存往来单位前调用：供应商的收款账号改动先不写进档案，返回待登记的改动；没有改动返回 None。

    before 为保存前的档案快照；新建供应商为 None，启用“新账号也要核实”时同样先不写进档案。原来只是客户的，改成供应商后原有账号同样要核实，否则可以先当客户改好账号再改类型。
    """
    if partner.kind == Partner.Kind.CUSTOMER:
        return None
    if before is None:
        if not rules()['verify_new_accounts']:
            return None
        before = {'kind': Partner.Kind.CUSTOMER, 'contact': partner.contact, 'phone': partner.phone}
    was_supplier = before['kind'] != Partner.Kind.CUSTOMER
    old = {field: before[field] if was_supplier else '' for field in FIELDS}
    new = {field: getattr(partner, field) for field in FIELDS}
    if all(plain(old[field]) == plain(new[field]) for field in FIELDS):
        return None
    for field in FIELDS:
        setattr(partner, field, old[field])
    current = partner.pk and PartnerBankChange.objects.filter(partner=partner, status=Status.PENDING).first()
    if current:
        if all(plain(getattr(current, f'new_{field}')) == plain(new[field]) for field in FIELDS):
            return None
        raise Conflict('该供应商已有一条收款账号改动等待核实，请先由财务确认或驳回，或由登记人撤回后再改。')
    return PartnerBankChange(
        partner=partner,
        contact=before['contact'],
        phone=before['phone'],
        **{f'old_{field}': old[field] for field in FIELDS},
        **{f'new_{field}': new[field] for field in FIELDS},
    )


def register(change, actor):
    change.partner = change.partner  # 新建供应商时，登记改动之后才有主键
    save(change, actor)
    audit(actor, 'partner_bank_change.request', change, partner=change.partner_id)
    notify_on_commit(
        users_with_roles(BUSINESS_FINANCE, exclude_ids=[actor.pk]),
        '供应商收款账号改动待核实',
        f'{change.partner.name} 的收款账号有改动，请打档案里的电话核实后确认；确认前仍用原账号。',
        '/masterdata?section=partners',
    )
    return change


def with_pending(queryset):
    pending = PartnerBankChange.objects.filter(partner=OuterRef('pk'), status=Status.PENDING)
    return queryset.annotate(bank_change_pending=Exists(pending))


def _phone_changed(changes):
    resources = {f'partner:{change.partner_id}' for change in changes}
    since = timezone.now() - timedelta(days=PHONE_DAYS)
    return set(
        AuditLog.objects.filter(
            operation='partner.save', resource__in=resources, detail__has_key='phone_before', created_at__gte=since
        ).values_list('resource', flat=True)
    )


def _name(user):
    return (user.display_name or user.username) if user else ''


def rows(user, changes):
    changes = list(changes)
    recent = _phone_changed(changes)
    decides = has_role(user, BUSINESS_FINANCE)
    return [
        {
            'id': change.pk,
            'partner': change.partner_id,
            'partner_code': change.partner.code,
            'partner_name': change.partner.name,
            **{f'{side}_{field}': getattr(change, f'{side}_{field}') for side in ('old', 'new') for field in FIELDS},
            'contact': change.contact,
            'phone': change.phone,
            # 第一次填账号：电话和账号是同一个人填的，不能只打这个电话。
            'first_account': not (change.old_bank_name or change.old_bank_account),
            'phone_changed': f'partner:{change.partner_id}' in recent,
            'status': change.status,
            'status_label': change.get_status_display(),
            'note': change.note,
            'requested_by': _name(change.created_by),
            'requested_at': change.created_at,
            'decided_by': _name(change.decided_by),
            'decided_at': change.decided_at,
            'can_decide': change.status == Status.PENDING and decides and change.created_by_id != user.pk,
            'can_cancel': change.status == Status.PENDING and change.created_by_id == user.pk,
        }
        for change in changes
    ]


def listed(user, params):
    """待核实的全部列出；带 partner 时列出该单位的全部历史。"""
    require_role(user, READERS)
    changes = PartnerBankChange.objects.select_related('partner', 'created_by', 'decided_by')
    if params.get('partner'):
        changes = changes.filter(partner=identity(params['partner'], 'partner'))
    else:
        changes = changes.filter(status=Status.PENDING)
    return rows(user, changes[:200])


def decide(actor, key, change_id, name, data):
    """confirm 确认生效，reject 驳回，cancel 由登记人撤回。"""
    target = {'confirm': Status.CONFIRMED, 'reject': Status.REJECTED, 'cancel': Status.CANCELLED}[name]
    context = {}

    def authorize(user):
        require_role(user, READERS if name == 'cancel' else BUSINESS_FINANCE)
        found = PartnerBankChange.objects.get(pk=identity(change_id))
        # 与保存往来单位同一锁序：先锁往来单位，再锁改动。
        context['partner'] = Partner.objects.select_for_update().get(pk=found.partner_id)
        change = context['change'] = PartnerBankChange.objects.select_for_update().get(pk=found.pk)
        own = change.created_by_id == user.pk
        if name == 'cancel' and not own:
            raise PermissionDenied('只能由登记人撤回；财务可以驳回。')
        if name != 'cancel' and own:
            raise PermissionDenied('收款账号改动要由另一位财务核实，不能自己确认。')

    def execute(user):
        fields(data, {'note'})
        change, partner = context['change'], context['partner']
        if change.status != Status.PENDING:
            raise Conflict(f'这条改动{change.get_status_display()}，请刷新后查看。')
        note = text(data, 'note', default='' if name == 'cancel' else None, maximum=500)
        if name == 'confirm':
            if any(plain(getattr(partner, field)) != plain(getattr(change, f'old_{field}')) for field in FIELDS):
                raise Conflict('档案里的收款账号在登记后又变过，请驳回这条改动，重新登记。')
            for field in FIELDS:
                setattr(partner, field, getattr(change, f'new_{field}'))
            save(partner, user)
        change.status, change.note = target, note
        change.decided_by, change.decided_at = user, timezone.now()
        save(change, user)
        return audit(user, f'partner_bank_change.{name}', change, partner=partner.pk, note=note)

    return perform(
        actor=actor,
        key=key,
        operation=f'partner_bank_change.{name}',
        payload={'id': change_id, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def _extract_ids(data):
    ids = data.get('ids')
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
        raise ValidationError({'ids': '请选择 1 至 200 条待核实记录。'})
    parsed = [identity(value, 'ids') for value in ids]
    if len(set(parsed)) != len(parsed):
        raise ValidationError({'ids': '所选记录包含重复项，请刷新后重试。'})
    return sorted(parsed)


def batch_decide(actor, key, name, data):
    """批量确认或驳回供应商收款账号改动：限财务角色，逐条校验不可自审、待核实状态与原账号未漂移，全部原子落账。"""
    if name not in {'confirm', 'reject'}:
        raise ValidationError('不支持的批量操作。')
    target = {'confirm': Status.CONFIRMED, 'reject': Status.REJECTED}[name]

    def execute(user):
        fields(data, {'ids', 'note'})
        ids = _extract_ids(data)
        note = text(data, 'note', maximum=500)

        preview = list(PartnerBankChange.objects.filter(pk__in=ids).values_list('pk', 'partner_id'))
        if len(preview) != len(ids):
            raise ValidationError({'ids': '部分待核实记录不存在，请刷新后重试。'})

        # 与单笔核实、保存往来单位保持一致的全局锁序：先按主键序锁往来单位，再按主键序锁变更记录。
        partner_ids = sorted({partner_id for _, partner_id in preview})
        partners = {p.pk: p for p in Partner.objects.select_for_update().filter(pk__in=partner_ids).order_by('pk')}
        changes = list(PartnerBankChange.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
        if len(changes) != len(ids):
            raise ValidationError({'ids': '部分待核实记录不存在，请刷新后重试。'})

        for change in changes:
            partner = partners[change.partner_id]
            if change.created_by_id == user.pk:
                raise PermissionDenied(f'{partner.name} 的收款账号改动由您登记，须由另一位财务核实，不能自己确认。')
            if change.status != Status.PENDING:
                raise Conflict(f'{partner.name} 的这条改动{change.get_status_display()}，请刷新后查看。')
            if name == 'confirm' and any(
                plain(getattr(partner, field)) != plain(getattr(change, f'old_{field}')) for field in FIELDS
            ):
                raise Conflict(f'{partner.name} 档案里的收款账号在登记后又变过，请先单独驳回后再重新登记。')

        now = timezone.now()
        done = []
        for change in changes:
            partner = partners[change.partner_id]
            if name == 'confirm':
                for field in FIELDS:
                    setattr(partner, field, getattr(change, f'new_{field}'))
                save(partner, user)
            change.status, change.note = target, note
            change.decided_by, change.decided_at = user, now
            save(change, user)
            audit(user, f'partner_bank_change.{name}', change, partner=partner.pk, note=note, batch=True)
            done.append(change.pk)
        return {'count': len(done), 'ids': done, 'action': name}

    return perform(
        actor=actor,
        key=key,
        operation=f'partner_bank_change.batch_{name}',
        payload=data,
        authorize=lambda user: require_role(user, BUSINESS_FINANCE),
        execute=execute,
    )
