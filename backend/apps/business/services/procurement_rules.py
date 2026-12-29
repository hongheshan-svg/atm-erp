"""采购管控规则：按公司配置的二级审批金额线、付款前发票校验、长周期件预留，以及供应商协议价检查。

规则存在 Company.procurement_rules（JSON），缺省值见 DEFAULTS：
- second_approval_amount：采购单含税合计达到该金额时须两人审批，第二人须为经理或管理员；空为不启用。
- boss_purchase_amount、boss_payment_amount：采购单或付款超过该金额须总经理批准，见 boss_approval；空为不启用。
  boss_payment_since 是付款审批启用的日期，由系统记录，以前发生的不追溯。
- boss_purchase_days：同一供应商这么多天内的采购单合起来判断，0 为只看单张。
- boss_sale_amount、boss_sale_margin：合同额超过、或预计毛利率低于时，签约前须总经理批准；空为不启用。
- boss_overdue_ship：客户有逾期款时，发货须总经理放行。
- stock_review_amount：盘点、单项调整、登记实物、报废的金额超过时由经理办理，且盘点人不能审自己的单；空为不启用。
- verify_new_accounts：新建供应商时填的收款账号也要另一个人核实后才写进档案。
- invoice_match：结算付款时对照进项发票。off 不校验；warn 只在对账单上提示；block 付款不得超过
  已开票金额加容差（预付款不受限）。invoice_tolerance 为容差金额。
- payment_separation_amount：审付分离金额。采购单或报销单金额达到该金额时，批准过它的人不能再登记付款或核付，
  须由另一位财务人员办理；空为不启用。
- remittance_keywords：银行出账流水的对方户名或摘要含这些词，且金额正好等于某张已发工资表的社保、公积金或个税
  （单位加个人）待核销合计时，给出核销建议，由财务确认后入账。
- reserve_lead_days：采购周期不少于该天数的物料按到货归属预留给原项目，挪用须采购经理或经理办理，或由其「批准挪用」后仓管凭额度领用；0 为不启用。
"""

import re
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.api import Conflict
from apps.core.models import AuditLog, Company
from apps.core.permissions import (
    ADMIN,
    BUSINESS_MANAGERS,
    BUSINESS_PURCHASE_APPROVERS,
    MONEY_READERS,
    PURCHASERS,
    has_role,
    require_role,
)

from ..models import Invoice, InvoiceAllocation, Item, PriceAgreement, ReservationRelease, Stock
from .common import ZERO, audit, fields, number, price_text, project_action, save, text

# 一个人就能改掉的重要事项，启用后要总经理批准，见 change_approval.py。
CHANGE_SWITCHES = {
    'boss_people': '调薪、年假和调休调账',
    'boss_due_date': '应收到期日往后延',
    'boss_price_agreement': '新增协议价',
    'boss_budget': '调高项目预算',
    'boss_reversal': '冲销收付款、作废发票和流水',
    'boss_admin': '管理员的重要操作',
}
DEFAULTS = {
    **dict.fromkeys(CHANGE_SWITCHES, False),
    'second_approval_amount': None,
    'boss_purchase_amount': None,
    'boss_purchase_days': 7,
    'boss_payment_amount': None,
    'boss_payment_since': None,
    'boss_sale_amount': None,
    'boss_sale_margin': None,
    'boss_overdue_ship': False,
    'stock_review_amount': None,
    'verify_new_accounts': False,
    'invoice_match': 'off',
    'invoice_tolerance': '1.00',
    'reserve_lead_days': 30,
    'payment_separation_amount': '50000.00',
    'remittance_keywords': {
        'social_security': ['社保', '社会保险'],
        'housing_fund': ['公积金'],
        'income_tax': ['个税', '个人所得税', '税务'],
    },
    'approval_flows': {},
}
MATCH_MODES = {'off': '不校验', 'warn': '只提示', 'block': '超出已开票金额不能付款'}
READERS = PURCHASERS | MONEY_READERS
EDITORS = ADMIN | {'general_manager'}


def rules():
    stored = Company.objects.filter(pk=1).values_list('procurement_rules', flat=True).first() or {}
    return {**DEFAULTS, **{key: value for key, value in stored.items() if key in DEFAULTS}}


def settings_view(user):
    from . import approval_flows

    require_role(user, READERS)
    return {
        **rules(),
        'match_modes': MATCH_MODES,
        'editable': has_role(user, EDITORS),
        'flow_meta': approval_flows.settings_metadata(),
    }


def decimal_value(data, key, *, allow_blank):
    raw = data.get(key)
    if raw in (None, '') and allow_blank:
        return None
    try:
        value = Decimal(str(raw)).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError({key: '请输入金额。'}) from exc
    if value < ZERO or value > Decimal('9999999999'):
        raise ValidationError({key: '金额须在 0 到 99 亿之间。'})
    return value


def _said(value):
    return {None: '不启用', True: '启用', False: '不启用'}.get(value, value)


def save_settings(user, data):
    """管理员和总经理修改审批与管控规则；保存并写审计，之后提交的审批、付款、领料按新规则执行。

    启用“管理员的重要操作”以后，管理员改审批规则也要总经理批准。
    """
    require_role(user, EDITORS)
    fields(data, set(DEFAULTS) - {'boss_payment_since'})
    current = rules()
    amount = decimal_value(data, 'second_approval_amount', allow_blank=True)
    if amount is not None and amount <= ZERO:
        raise ValidationError({'second_approval_amount': '二级审批金额须大于 0；不启用请留空。'})
    mode = data.get('invoice_match', 'off')
    if mode not in MATCH_MODES:
        raise ValidationError({'invoice_match': '发票校验方式不正确。'})
    tolerance = decimal_value({'v': data.get('invoice_tolerance', '1.00')}, 'v', allow_blank=False)
    try:
        days = int(data.get('reserve_lead_days', 30) or 0)
    except (TypeError, ValueError) as exc:
        raise ValidationError({'reserve_lead_days': '请输入天数。'}) from exc
    if not 0 <= days <= 365:
        raise ValidationError({'reserve_lead_days': '天数须在 0 到 365 之间。'})
    separation = decimal_value(data, 'payment_separation_amount', allow_blank=True)
    if separation is not None and separation <= ZERO:
        raise ValidationError({'payment_separation_amount': '审付分离金额须大于 0；不启用请留空。'})
    boss = {}
    for name in ('boss_purchase_amount', 'boss_payment_amount', 'boss_sale_amount', 'stock_review_amount'):
        value = decimal_value(data if name in data else current, name, allow_blank=True)
        if value is not None and value <= ZERO:
            raise ValidationError({name: '审批金额须大于 0；不启用请留空。'})
        boss[name] = None if value is None else str(value)
    margin = decimal_value(data if 'boss_sale_margin' in data else current, 'boss_sale_margin', allow_blank=True)
    if margin is not None and margin > 100:
        raise ValidationError({'boss_sale_margin': '毛利率须在 0 到 100 之间；填 0 表示低于成本才要批。'})
    boss['boss_sale_margin'] = None if margin is None else str(margin)
    window = data.get('boss_purchase_days', current['boss_purchase_days'])
    if window in (None, ''):
        window = 0
    if not re.fullmatch(r'\d{1,2}', str(window)):
        raise ValidationError({'boss_purchase_days': '合并计算的天数须在 0 到 99 之间。'})
    boss['boss_purchase_days'] = int(window)
    for name in ('boss_overdue_ship', 'verify_new_accounts', *CHANGE_SWITCHES):
        boss[name] = data.get(name, current[name])
        if not isinstance(boss[name], bool):
            raise ValidationError({name: '必须为布尔值。'})
    since = (current['boss_payment_since'] or str(timezone.localdate())) if boss['boss_payment_amount'] else None
    keywords = remittance_keywords(data.get('remittance_keywords', DEFAULTS['remittance_keywords']))
    from . import approval_flows

    flows = (
        approval_flows.validate_flows(data.get('approval_flows'))
        if 'approval_flows' in data
        else current.get('approval_flows', {})
    )
    configured = {
        'second_approval_amount': None if amount is None else str(amount),
        **boss,
        'boss_payment_since': since,
        'invoice_match': mode,
        'invoice_tolerance': str(tolerance),
        'reserve_lead_days': days,
        'payment_separation_amount': None if separation is None else str(separation),
        'remittance_keywords': keywords,
        'approval_flows': flows,
    }
    from . import boss_approval, change_approval

    if any(configured[name] and not current[name] for name in CHANGE_SWITCHES) and not boss_approval.has_boss():
        raise ValidationError('系统里还没有在用的总经理账号，启用后没人能批。请先给老板设置“总经理”岗位。')
    changed = [
        f'{label} {_said(current[name])} → {_said(configured[name])}'
        for name, label in boss_approval.LABELS.items()
        if configured[name] != current[name]
    ]
    if configured['approval_flows'] != current.get('approval_flows', {}):
        changed.append('自定义审批流程已更新')
    if changed:
        change_approval.review(
            user, 'company.procurement_rules', data, 'boss_admin', '修改审批规则', f'改动：{"、".join(changed)}。'
        )
    with transaction.atomic():
        company, _ = Company.objects.select_for_update().get_or_create(pk=1)
        before = company.procurement_rules
        company.procurement_rules = configured
        company.save(update_fields=['procurement_rules'])
        audit(user, 'company.procurement_rules', company, before=before, after=configured)
        boss_approval.rules_changed(user, current, configured)
        if any(
            boss[name] is not None and boss[name] != current[name]
            for name in ('boss_payment_amount', 'boss_sale_amount', 'boss_sale_margin')
        ):
            boss_approval.sweep(user)
    return settings_view(user)


def remittance_keywords(value):
    """社保、公积金、个税的识别关键词：每类一组词，可传列表或用逗号、顿号分隔的文字；某类留空即不给该类建议。"""
    parts = DEFAULTS['remittance_keywords']
    if not isinstance(value, dict) or set(value) - set(parts):
        raise ValidationError({'remittance_keywords': '请按社保、公积金、个税分别填写关键词。'})
    result = {}
    for part in parts:
        raw = value.get(part, [])
        words = re.split(r'[,，、;；\s]+', raw) if isinstance(raw, str) else raw
        if not isinstance(words, list) or not all(isinstance(word, str) for word in words):
            raise ValidationError({'remittance_keywords': '关键词格式不正确。'})
        words = list(dict.fromkeys(word.strip() for word in words if word.strip()))
        if len(words) > 20 or any(len(word) > 20 for word in words):
            raise ValidationError({'remittance_keywords': '每类最多 20 个关键词，每个不超过 20 个字。'})
        result[part] = words
    return result


# ---- 审付分离 ----


def separation_line(amount):
    """金额达到审付分离金额时返回该金额线，否则 None。"""
    line = rules()['payment_separation_amount']
    if line in (None, ''):
        return None
    line = Decimal(str(line))
    return line if amount >= line else None


def purchase_approvers(purchase):
    """批准过这张采购单的人：一级审批人与每次终审人（含超预算批准）。撤销后重批的前任审批人仍计入，从严。"""
    ids = set(
        AuditLog.objects.filter(
            operation__in=['purchase.approve', 'purchase.approve_over_budget'],
            resource=f'purchaseorder:{purchase.pk}',
        ).values_list('actor_id', flat=True)
    )
    if purchase.first_approved_by_id:
        ids.add(purchase.first_approved_by_id)
    return ids


def require_separate_payer(user, amount, approver_ids, document):
    """大额单据由批准人以外的财务人员付款：只拦截批准人本人，不改变其他岗位权限。"""
    line = separation_line(amount)
    if line is not None and user.pk in approver_ids:
        raise Conflict(
            f'{document}金额 {amount:,.2f} 元达到审付分离金额 {line:,.2f} 元，您批准过该单，'
            '不能再办理付款，请由另一位财务人员办理。'
        )


# ---- 库存差异审核 ----


def stock_reviewing():
    return rules()['stock_review_amount'] not in (None, '')


def stock_roles(regular):
    """能调整库存的岗位：启用库存差异审核后加上经理和总经理，由他们办理仓库办不了的大额调整。"""
    return regular | BUSINESS_MANAGERS if stock_reviewing() else regular


def stock_review_line(value):
    """库存金额变动超过设定值时返回设定值，否则 None。"""
    line = rules()['stock_review_amount']
    if line in (None, ''):
        return None
    line = Decimal(str(line))
    return line if abs(value) > line else None


def require_stock_review(user, value, action):
    """大额的库存增减由经理办理，仓库一个人改不了。"""
    line = stock_review_line(value)
    if line is not None and not has_role(user, BUSINESS_MANAGERS):
        # 仓库看不到成本，提示里不写涉及多少钱。
        raise PermissionDenied(f'{action}涉及的库存金额超过设定的 {line:,.2f} 元，须由经理或总经理办理。')


# ---- 二级审批 ----


def second_approval_line(amount):
    """采购合计达到二级审批线时返回该金额线，否则 None。"""
    line = rules()['second_approval_amount']
    if line in (None, ''):
        return None
    line = Decimal(str(line))
    return line if amount >= line else None


def check_second_approver(user, purchase, reason):
    """终审：须为项目经理或总经理，且不能与一级审批人相同。"""
    if not has_role(user, BUSINESS_MANAGERS):
        raise PermissionDenied('本单已过一级审批，金额达到二级审批线，须由经理终审。')
    if user.pk != purchase.first_approved_by_id:
        return False
    raise PermissionDenied('一级审批人不能再做终审，请交由其他经理审批。')


# ---- 付款发票校验 ----


def invoiced_amount(entry):
    """采购应付已收到的进项发票价税合计（不含作废）：挂在该款项或该采购单上的都算，有分摊明细的不重复计入。"""
    query = Q(entry=entry)
    if entry.purchase_id:
        query |= Q(purchase_id=entry.purchase_id)
    has_alloc = Exists(InvoiceAllocation.objects.filter(invoice=OuterRef('pk')))
    allocated = InvoiceAllocation.objects.filter(entry=entry, invoice__void_reason='').aggregate(total=Sum('amount'))
    direct = (
        Invoice.objects.filter(query, direction='input', void_reason='')
        .annotate(_has_alloc=has_alloc)
        .filter(_has_alloc=False)
        .aggregate(total=Sum('amount'))['total']
        or ZERO
    )
    return (allocated['total'] or ZERO) + direct


def invoice_match(entry, *, ordered, received, paid):
    """三单对照：采购（订货）、收货、发票、已付。返回展示信息与 block 模式下付款上限。"""
    current = rules()
    mode = current['invoice_match']
    invoiced = invoiced_amount(entry)
    tolerance = Decimal(str(current['invoice_tolerance']))
    warnings = []
    if invoiced > received + tolerance:
        warnings.append(f'已开票 ¥{invoiced:.2f} 多于收货金额 ¥{received:.2f}，请核对是否多开或未收货。')
    if received > invoiced + tolerance:
        warnings.append(f'已收货 ¥{received:.2f}，发票只到 ¥{invoiced:.2f}，差 ¥{received - invoiced:.2f} 未开票。')
    if invoiced > ordered + tolerance:
        warnings.append(f'已开票 ¥{invoiced:.2f} 超过采购金额 ¥{ordered:.2f}。')
    return {
        'mode': mode,
        'mode_label': MATCH_MODES[mode],
        'ordered': f'{ordered:.2f}',
        'received': f'{received:.2f}',
        'invoiced': f'{invoiced:.2f}',
        'paid': f'{paid:.2f}',
        'tolerance': f'{tolerance:.2f}',
        'warnings': warnings if mode != 'off' else [],
        'limit': max(ZERO, invoiced + tolerance - paid) if mode == 'block' else None,
    }


# ---- 长周期件预留 ----


def reserved_release(user, item_id, shared, *, lead_days=None, days=None, project=None, quantity=None):
    """挪用其他项目已到货的长周期物料：采购经理或经理可直接办理；仓管须凭「批准挪用」额度办理，逐次扣减。

    批量领料由调用方一次读出 lead_days（{物料: 天数}）与 days（预留天数），避免逐行查询。
    """
    if not shared:
        return
    if days is None:
        days = int(rules()['reserve_lead_days'] or 0)
    if not days:
        return
    if lead_days is None:
        lead = Item.objects.filter(pk=item_id).values_list('lead_days', flat=True).first() or 0
    else:
        lead = lead_days.get(item_id, 0)
    if lead < days or has_role(user, BUSINESS_PURCHASE_APPROVERS):
        return
    if project is not None and quantity is not None and consume_release(user, item_id, project, quantity):
        return
    projects = '、'.join(row['project'] for row in shared)
    raise PermissionDenied(
        f'该物料采购周期 {lead} 天，属长周期件，已到货部分预留给 {projects}；'
        '挪用须由采购经理或经理在「库存」中对该物料办理「批准挪用」后再领用，或先为本项目补采。'
    )


def consume_release(user, item_id, project, quantity):
    """按先批先用扣减本项目该物料的挪用批准额度；额度不足时不扣减，返回 False。"""
    releases = list(
        ReservationRelease.objects.select_for_update()
        .filter(item_id=item_id, project=project, used_quantity__lt=F('quantity'))
        .order_by('pk')
    )
    if sum((row.quantity - row.used_quantity for row in releases), ZERO) < quantity:
        return False
    left = quantity
    for row in releases:
        take = min(left, row.quantity - row.used_quantity)
        row.used_quantity += take
        left -= take
        save(row, user)
        if not left:
            break
    return True


def grant_release(actor, key, stock_id, data):
    """采购经理或经理批准某项目挪用该物料的预留到货，仓管凭此领用；额度按领用逐次扣减。"""
    stock = get_object_or_404(Stock.objects.select_related('item'), pk=stock_id)

    def execute(user, project):
        fields(data, {'project', 'quantity', 'reason'})
        if project.status not in {'active', 'delivering', 'warranty'}:
            raise Conflict('项目未在执行中，不能批准挪用。')
        days = int(rules()['reserve_lead_days'] or 0)
        item = stock.item
        if not days or (item.lead_days or 0) < days:
            raise Conflict(
                f'{item.name} 不属长周期预留件（采购周期 {item.lead_days or 0} 天），仓管可直接领用，无需批准。'
            )
        quantity = number(data.get('quantity'), 'quantity', 3, positive=True)
        reason = text(data, 'reason', maximum=500)
        release = save(ReservationRelease(item=item, project=project, quantity=quantity, reason=reason), user)
        return audit(
            user, 'stock.release', release, item=item.pk, project=project.pk, quantity=str(quantity), reason=reason
        )

    return project_action(actor, key, 'stock.release', data.get('project'), data, BUSINESS_PURCHASE_APPROVERS, execute)


# ---- 协议价 ----


def active_agreements(item_ids, *, on=None, supplier=None):
    """有效期内的协议价，{(供应商, 物料): 协议}；同一供应商物料有多条时取最新生效的一条。"""
    on = on or timezone.localdate()
    query = PriceAgreement.objects.filter(item_id__in=item_ids, valid_from__lte=on).filter(
        Q(valid_to__isnull=True) | Q(valid_to__gte=on)
    )
    if supplier is not None:
        query = query.filter(supplier=supplier)
    result = {}
    for row in query.select_related('supplier').order_by('valid_from', 'pk'):
        result[(row.supplier_id, row.item_id)] = row
    return result


def agreement_overruns(purchase):
    """采购明细单价高于同一供应商有效协议价的行。"""
    lines = list(purchase.lines.select_related('item'))
    agreements = active_agreements(
        {line.item_id for line in lines}, on=purchase.order_date, supplier=purchase.supplier_id
    )
    overruns = []
    for line in lines:
        agreement = agreements.get((purchase.supplier_id, line.item_id))
        if agreement and line.unit_price > agreement.unit_price:
            overruns.append(
                {
                    'item': line.item.code,
                    'item_name': line.item.name,
                    'unit_price': price_text(line.unit_price),
                    'agreement_price': price_text(agreement.unit_price),
                }
            )
    return overruns
