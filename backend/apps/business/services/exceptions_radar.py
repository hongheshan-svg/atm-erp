"""全链路「例外管理雷达」与企业微信每日异常早报服务（只读聚合 + 幂等推送）。

按现有岗位权限与项目范围严格过滤，金额类风险（四流缺口、超预算/低毛利）仅对 MONEY_READERS 可见。
"""

from collections import Counter
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.utils import timezone

from apps.core.actions import perform
from apps.core.models import AuditLog
from apps.core.permissions import (
    ADMIN,
    ENGINEERS,
    FINANCE,
    HR_ADMINS,
    MANAGERS,
    MONEY_READERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    PURCHASE_READERS,
    PURCHASERS,
    has_role,
    projects_for,
    require_role,
)

from ..models import BankRecord, BOMLine, DeliveryPunchItem, Project, PurchaseLine, TimeEntry
from . import banking, bom, budgets, buy_kinds, finance, four_flow
from .common import ZERO, rounded

CATEGORY_LABELS = {
    'schedule_mismatch': '交期倒挂',
    'stale_overdue_po': '逾期未催采购',
    'four_flow_risk': '四流缺口',
    'margin_budget_risk': '超预算 / 低毛利',
    'unclaimed_bank_inflow': '大额待认领进账',
    'unbudgeted_project': '在执行未设预算',
    'zero_rate_labor': '零时薪工时入账',
    'delivery_punch_risk': 'FAT/SAT 整改未闭环',
}

MONEY_SENSITIVE_CATEGORIES = frozenset(
    {
        'four_flow_risk',
        'margin_budget_risk',
        'unclaimed_bank_inflow',
        'unbudgeted_project',
        'zero_rate_labor',
    }
)
LARGE_UNCLAIMED_INFLOW = Decimal('50000')

HUNDRED = Decimal('100')
LOW_MARGIN_THRESHOLD = Decimal('15')
HIGH_RISK_MARGIN_THRESHOLD = Decimal('10')
STALE_FOLLOWUP_DAYS = 3
PUNCH_LOOKAHEAD_DAYS = 5


def _schedule_mismatch_items(user):
    """交期倒挂：在执行项目未齐套 BOM 行存在采购承诺交期晚于 BOM 需求日。"""
    if not has_role(user, OPERATION_ROLES):
        return []
    projects = list(
        projects_for(user, Project.objects.filter(status__in=['active', 'delivering']), OPERATION_ROLES)
        .filter(Exists(BOMLine.objects.filter(project=OuterRef('pk'))))
        .order_by('code', 'pk')
    )
    if not projects:
        return []
    project_ids = [p.pk for p in projects]
    planned = bom.allocations(project_ids)
    promised_line, promised_item = {}, {}
    for pid, bom_line_id, item_id, qty, received, cancelled, pending, line_due, po_due in (
        PurchaseLine.objects.filter(purchase__project_id__in=project_ids, purchase__is_deleted=False)
        # 草稿交期是采购还在填写的计划，不是供应商承诺，不参与交期倒挂。
        .exclude(purchase__status__in=['cancelled', 'draft'])
        .values_list(
            'purchase__project_id',
            'bom_line_id',
            'item_id',
            'quantity',
            'received_quantity',
            'cancelled_quantity',
            'pending_quantity',
            'due_date',
            'purchase__due_date',
        )
    ):
        open_qty = (qty or ZERO) - (received or ZERO) - (cancelled or ZERO) - (pending or ZERO)
        due = line_due or po_due
        if open_qty > ZERO and due is not None:
            key_pair = (pid, bom_line_id) if bom_line_id else (pid, item_id)
            target = promised_line if bom_line_id else promised_item
            prev = target.get(key_pair)
            if prev is None or due > prev:
                target[key_pair] = due

    items = []
    for project in projects:
        lines, plan = planned.get(project.pk, ([], {}))
        mismatches = 0
        max_delay = 0
        sample_items = []
        for line in lines:
            entry = plan[line.pk]
            used, _ordered, _unapproved = bom.line_supply(entry)
            phys_ready = min(line.quantity, used + entry['available']) >= line.quantity
            promised = promised_line.get((project.pk, line.pk)) or promised_item.get((project.pk, line.item_id))
            if not phys_ready and line.required_date and promised and promised > line.required_date:
                mismatches += 1
                delay = (promised - line.required_date).days
                if delay > max_delay:
                    max_delay = delay
                if len(sample_items) < 2:
                    sample_items.append(line.item.code)
        if not mismatches:
            continue
        sample_text = f'（如 {"、".join(sample_items)}）' if sample_items else ''
        items.append(
            {
                'id': f'schedule_mismatch:{project.pk}',
                'category': 'schedule_mismatch',
                'category_label': CATEGORY_LABELS['schedule_mismatch'],
                'severity': 'high' if max_delay >= 7 else 'medium',
                'project': project.pk,
                'code': project.code,
                'title': f'{project.code} {project.name}',
                'summary': f'{mismatches} 行 BOM 承诺交期晚于需求日，最大延期 {max_delay} 天{sample_text}',
                'path': f'/bom?project={project.pk}&view=purchase',
            }
        )
    return items


def _stale_overdue_po_items(user, today):
    """逾期未催采购：已批准/部分收货采购单有逾期未到齐明细，且近 3 天无催货/交期调整记录。"""
    if not has_role(user, PURCHASE_READERS):
        return []
    allowed_projects = projects_for(user, Project.objects.all(), PURCHASE_READERS)
    open_lines = list(
        buy_kinds.scope(user, PurchaseLine.objects.all(), 'purchase__')
        .filter(
            purchase__is_deleted=False,
            purchase__status__in=['approved', 'partial'],
            purchase__project__in=allowed_projects,
        )
        .select_related('purchase', 'purchase__supplier', 'purchase__project')
        .order_by('purchase_id', 'pk')
    )
    overdue_by_po = {}
    for line in open_lines:
        open_qty = max(
            ZERO,
            line.quantity
            + line.replace_quantity
            - line.received_quantity
            - line.cancelled_quantity
            - line.pending_quantity,
        )
        if open_qty <= ZERO:
            continue
        due = line.due_date or line.purchase.due_date
        if due is None or due >= today:
            continue
        delay = (today - due).days
        rec = overdue_by_po.setdefault(
            line.purchase_id,
            {'po': line.purchase, 'count': 0, 'max_delay': 0},
        )
        rec['count'] += 1
        if delay > rec['max_delay']:
            rec['max_delay'] = delay

    if not overdue_by_po:
        return []

    cutoff = timezone.now() - timedelta(days=STALE_FOLLOWUP_DAYS)
    resources = [f'purchaseorder:{pk}' for pk in overdue_by_po]
    recently_followed = set(
        AuditLog.objects.filter(
            resource__in=resources,
            operation__in=['purchase.expedite', 'purchase.delivery_plan'],
            created_at__gte=cutoff,
        ).values_list('resource', flat=True)
    )

    items = []
    for po_id, rec in overdue_by_po.items():
        if f'purchaseorder:{po_id}' in recently_followed:
            continue
        po = rec['po']
        items.append(
            {
                'id': f'stale_overdue_po:{po.pk}',
                'category': 'stale_overdue_po',
                'category_label': CATEGORY_LABELS['stale_overdue_po'],
                'severity': 'high' if rec['max_delay'] >= 5 else 'medium',
                'project': po.project_id,
                'buy_kind': po.kind,
                'code': po.code,
                'title': f'{po.code} · {po.supplier.name if po.supplier_id else ""}',
                'summary': (
                    f'{rec["count"]} 行逾期未到齐（最长逾期 {rec["max_delay"]} 天），'
                    f'近 {STALE_FOLLOWUP_DAYS} 天无催货跟进'
                ),
                'path': '/purchases?section=expedite',
            }
        )
    return items


def _four_flow_risk_items(user):
    """四流缺口：供应商欠票（已付未收票）或已发未开票，严格仅对 MONEY_READERS 开放。"""
    if not has_role(user, MONEY_READERS):
        return []
    projects = list(
        projects_for(user, Project.objects.exclude(status='cancelled'), MONEY_READERS)
        .select_related('customer', 'sale')
        .order_by('code', 'pk')
    )
    if not projects:
        return []
    rows = four_flow._build_project_rows(projects)
    items = []
    for row in rows:
        proj = row['project']
        paid_uninv = Decimal(row['purchase']['paid_uninvoiced'])
        shipped_uninv = Decimal(row['sales']['shipped_uninvoiced'])
        if paid_uninv <= ZERO and shipped_uninv <= ZERO:
            continue
        parts = []
        if paid_uninv > ZERO:
            parts.append(f'供应商欠票 ¥{paid_uninv:,.2f}')
        if shipped_uninv > ZERO:
            parts.append(f'已发未开票 ¥{shipped_uninv:,.2f}')
        high = paid_uninv >= Decimal('50000') or shipped_uninv >= Decimal('100000')
        items.append(
            {
                'id': f'four_flow_risk:{proj["id"]}',
                'category': 'four_flow_risk',
                'category_label': CATEGORY_LABELS['four_flow_risk'],
                'severity': 'high' if high else 'medium',
                'project': proj['id'],
                'code': proj['code'],
                'title': f'{proj["code"]} {proj["name"]}',
                'summary': '；'.join(parts),
                'path': f'/projects/{proj["id"]}?tab=finance',
            }
        )
    return items


def _margin_budget_risk_items(user):
    """超预算 / 低毛利红灯：在执行项目成本+在途超过总预算或预计毛利率低于 15%，严格仅对 MONEY_READERS 开放。"""
    if not has_role(user, MONEY_READERS):
        return []
    projects = list(
        projects_for(user, Project.objects.filter(status__in=['active', 'delivering']), MONEY_READERS)
        .select_related('sale')
        .order_by('code', 'pk')
    )
    if not projects:
        return []
    project_ids = [p.pk for p in projects]
    actuals_map = finance.costs(project_ids)
    committed_map = budgets.commitments(project_ids)

    items = []
    for project in projects:
        actual_total = Decimal(actuals_map[project.pk]['total'])
        committed = committed_map.get(project.pk, ZERO)
        occupied = rounded(actual_total + committed)

        reasons = []
        high = False
        if project.budget_materials is not None:
            total_budget = (
                (project.budget_materials or ZERO) + (project.budget_labor or ZERO) + (project.budget_expenses or ZERO)
            )
            if total_budget > ZERO and occupied > total_budget:
                over = rounded(occupied - total_budget)
                reasons.append(f'已超预算 ¥{over:,.2f}')
                high = True

        sale = getattr(project, 'sale', None)
        if sale is not None and not sale.is_deleted and sale.status == 'signed' and sale.contract_amount > ZERO:
            margin_pct = rounded((sale.contract_amount - occupied) * HUNDRED / sale.contract_amount)
            if margin_pct < LOW_MARGIN_THRESHOLD:
                reasons.append(f'预计毛利率 {margin_pct:.1f}%（低于 {LOW_MARGIN_THRESHOLD}% 红线）')
                if margin_pct < HIGH_RISK_MARGIN_THRESHOLD:
                    high = True

        if not reasons:
            continue
        items.append(
            {
                'id': f'margin_budget_risk:{project.pk}',
                'category': 'margin_budget_risk',
                'category_label': CATEGORY_LABELS['margin_budget_risk'],
                'severity': 'high' if high else 'medium',
                'project': project.pk,
                'code': project.code,
                'title': f'{project.code} {project.name}',
                'summary': '；'.join(reasons),
                'path': f'/projects/{project.pk}?tab=budget',
            }
        )
    return items


def _unclaimed_bank_inflow_items(user):
    """大额待认领银行进账：单笔未认领进账 >= 5 万元，仅对 ADMIN | FINANCE 开放。"""
    if not has_role(user, ADMIN | FINANCE):
        return []
    rows = list(
        banking.with_remaining(BankRecord.objects.filter(void_reason='', amount__gt=ZERO))
        .filter(net_remaining__gte=LARGE_UNCLAIMED_INFLOW)
        .order_by('-net_remaining', '-date', '-pk')[:15]
    )
    items = []
    for row in rows:
        cp = row.counterparty.strip() or '缺失对手方户名'
        items.append(
            {
                'id': f'unclaimed_bank_inflow:{row.pk}',
                'category': 'unclaimed_bank_inflow',
                'category_label': CATEGORY_LABELS['unclaimed_bank_inflow'],
                'severity': 'high' if row.net_remaining >= Decimal('200000') else 'medium',
                'project': row.project_id,
                'code': f'BANK#{row.pk}',
                'title': f'{cp} · {row.date.isoformat()}',
                'summary': (
                    f'单笔待认领进账 ¥{rounded(row.net_remaining):,.2f}'
                    f'（账户尾号 {row.account[-4:] if row.account else "未知"}）'
                ),
                'path': '/finance?section=bank',
            }
        )
    return items


def _unbudgeted_project_items(user):
    """在执行未设预算项目：active/delivering 非备库项目未配置预算基线，仅对 MONEY_READERS 开放。"""
    if not has_role(user, MONEY_READERS):
        return []
    projects = list(
        projects_for(
            user,
            Project.objects.filter(
                is_stock_pool=False,
                status__in=['active', 'delivering'],
                budget_materials__isnull=True,
            ),
            MONEY_READERS,
        )
        .select_related('sale')
        .order_by('code', 'pk')[:25]
    )
    items = []
    for p in projects:
        sale = getattr(p, 'sale', None)
        contract = (
            sale.contract_amount if (sale and not sale.is_deleted and sale.status == 'signed') else ZERO
        )
        contract_note = f'已签合同 ¥{contract:,.2f}，' if contract > ZERO else ''
        items.append(
            {
                'id': f'unbudgeted_project:{p.pk}',
                'category': 'unbudgeted_project',
                'category_label': CATEGORY_LABELS['unbudgeted_project'],
                'severity': 'high' if contract >= Decimal('100000') else 'medium',
                'project': p.pk,
                'code': p.code,
                'title': f'{p.code} {p.name}',
                'summary': f'{contract_note}项目已进入{p.get_status_display()}但尚未配置成本预算基线',
                'path': f'/projects/{p.pk}?tab=budget',
            }
        )
    return items


def _zero_rate_labor_items(user):
    """零时薪工时入账：已产生正式工时但核算时薪为 0，导致项目人工成本漏记，仅对 ADMIN | HR_ADMINS | FINANCE 开放。"""
    if not has_role(user, ADMIN | HR_ADMINS | FINANCE):
        return []
    agg = TimeEntry.objects.filter(hourly_cost__lte=ZERO, hours__gt=ZERO).aggregate(
        total_hours=Sum('hours'),
        user_count=Count('user_id', distinct=True),
        entry_count=Count('pk'),
    )
    total_hours = agg['total_hours'] or ZERO
    user_count = agg['user_count'] or 0
    if total_hours <= ZERO or not user_count:
        return []
    return [
        {
            'id': 'zero_rate_labor:company',
            'category': 'zero_rate_labor',
            'category_label': CATEGORY_LABELS['zero_rate_labor'],
            'severity': 'high' if total_hours >= Decimal('40') else 'medium',
            'project': None,
            'code': 'LABOR-RATE',
            'title': f'{user_count} 名员工工时按 0 元/小时入账',
            'summary': (
                f'累计 {rounded(total_hours):g} 小时（{agg["entry_count"]} 条记录）因员工档案未设核算时薪而记为 0 成本，'
                '请在员工管理补齐时薪'
            ),
            'path': '/settings?tab=users',
        }
    ]


def _delivery_punch_risk_items(user, today):
    """FAT/SAT 整改未闭环：项目临近或已超过交期（5天内/已逾期），仍存在未关闭整改项。"""
    punch_roles = MANAGERS | PRODUCTION_MANAGERS | ENGINEERS
    if not has_role(user, punch_roles):
        return []
    allowed_projects = projects_for(
        user,
        Project.objects.filter(status__in=['active', 'delivering', 'warranty']),
        punch_roles,
    )
    deadline = today + timedelta(days=PUNCH_LOOKAHEAD_DAYS)
    open_punches = list(
        DeliveryPunchItem.objects.filter(
            status=DeliveryPunchItem.Status.OPEN,
            delivery__is_deleted=False,
            delivery__project__in=allowed_projects,
        )
        .filter(Q(delivery__project__due_date__lte=deadline) | Q(delivery__shipped_date__isnull=False))
        .select_related('delivery', 'delivery__project')
        .order_by('delivery__project_id', 'pk')
    )
    by_project = {}
    for punch in open_punches:
        project = punch.delivery.project
        rec = by_project.setdefault(
            project.pk,
            {'project': project, 'fat': 0, 'sat': 0, 'titles': []},
        )
        if punch.stage == DeliveryPunchItem.Stage.FAT:
            rec['fat'] += 1
        else:
            rec['sat'] += 1
        if len(rec['titles']) < 2:
            rec['titles'].append(punch.title)

    items = []
    for rec in by_project.values():
        project = rec['project']
        overdue = bool(project.due_date and project.due_date < today)
        stage_parts = []
        if rec['fat']:
            stage_parts.append(f'FAT {rec["fat"]} 项')
        if rec['sat']:
            stage_parts.append(f'SAT {rec["sat"]} 项')
        sample = f'（如 {"、".join(rec["titles"])}）' if rec['titles'] else ''
        due_note = f'项目交期 {project.due_date.isoformat()}' if project.due_date else '已进入交付阶段'
        items.append(
            {
                'id': f'delivery_punch_risk:{project.pk}',
                'category': 'delivery_punch_risk',
                'category_label': CATEGORY_LABELS['delivery_punch_risk'],
                'severity': 'high' if overdue else 'medium',
                'project': project.pk,
                'code': project.code,
                'title': f'{project.code} {project.name}',
                'summary': f'尚有未闭环整改 {" / ".join(stage_parts)}，{due_note}{sample}',
                'path': f'/projects/{project.pk}?tab=deliveries',
            }
        )
    return items


def radar(user):
    """汇总当前登录用户可见范围内的跨模块例外风险清单。"""
    today = timezone.localdate()
    all_items = [
        *_schedule_mismatch_items(user),
        *_stale_overdue_po_items(user, today),
        *_four_flow_risk_items(user),
        *_margin_budget_risk_items(user),
        *_unclaimed_bank_inflow_items(user),
        *_unbudgeted_project_items(user),
        *_zero_rate_labor_items(user),
        *_delivery_punch_risk_items(user, today),
    ]
    severity_rank = {'high': 0, 'medium': 1, 'low': 2}
    all_items.sort(key=lambda row: (severity_rank.get(row['severity'], 9), row['category'], row['code']))

    counts = {key: {'count': 0, 'high_count': 0} for key in CATEGORY_LABELS}
    for item in all_items:
        bucket = counts[item['category']]
        bucket['count'] += 1
        if item['severity'] == 'high':
            bucket['high_count'] += 1

    categories = [
        {
            'key': key,
            'label': label,
            'count': counts[key]['count'],
            'high_count': counts[key]['high_count'],
        }
        for key, label in CATEGORY_LABELS.items()
        if counts[key]['count'] > 0
    ]

    return {
        'generated_at': timezone.localtime().isoformat(),
        'date': today.isoformat(),
        'total_count': len(all_items),
        'high_count': sum(1 for item in all_items if item['severity'] == 'high'),
        'categories': categories,
        'items': all_items[:100],
    }


def _brief_text(today, categories, items):
    if not items:
        return f'截至 {today}，当前没有高优先级的跨模块例外风险。'
    summary_line = '；'.join(f'{c["label"]} {c["count"]} 项' for c in categories)
    top_lines = [f'· [{it["category_label"]}] {it["title"]}：{it["summary"]}' for it in items[:5]]
    return f'截至 {today}，共发现 {len(items)} 项异常（{summary_line}）：\n' + '\n'.join(top_lines)


def push_daily_brief(actor, key):
    """管理员/经理一键或定时推送「每日异常早报」到企业微信：金额类风险仅发管理层，运营类发采购/生产。"""
    from apps.core import wecom

    def execute(user):
        today = timezone.localdate()
        report = radar(user)
        groups = []
        sent_cards = 0
        total_recipients = 0

        mgmt_preview = _brief_text(today, report['categories'], report['items'])
        if report['items']:
            mgmt_targets = wecom.users_with_roles(ADMIN | MANAGERS)
            res = wecom.send_card(
                mgmt_targets,
                f'ERP 每日异常早报（{report["total_count"]} 项 · 高危 {report["high_count"]} 项）',
                mgmt_preview,
                '/workbench',
            )
            sent_cards += 1 if res.get('sent', 0) > 0 else 0
            total_recipients += res.get('sent', 0)
            groups.append({'audience': 'management', 'count': report['total_count'], **res})

        # 运营岗位早报严格过滤掉金额/预算/薪资敏感分类，杜绝向非金额岗位泄密。
        ops_items = [it for it in report['items'] if it['category'] not in MONEY_SENSITIVE_CATEGORIES]
        if ops_items:
            ops_cats = [c for c in report['categories'] if c['key'] not in MONEY_SENSITIVE_CATEGORIES]
            audience = wecom.users_with_roles(
                PURCHASERS | PRODUCTION_MANAGERS,
                exclude_ids=wecom.users_with_roles(ADMIN | MANAGERS),
            )
            for kind, ops_targets in buy_kinds.audiences(audience).items():
                # 只管一类的采购员收不到另一类的单号和供应商。
                shown = [it for it in ops_items if not kind or it.get('buy_kind', kind) == kind]
                if not shown:
                    continue
                left = Counter(it['category'] for it in shown)
                cats = [{**c, 'count': left[c['key']]} for c in ops_cats if left[c['key']] or not c['count']]
                res = wecom.send_card(
                    ops_targets,
                    f'ERP 每日交付与催料早报（{len(shown)} 项）',
                    _brief_text(today, cats, shown),
                    '/workbench',
                )
                sent_cards += 1 if res.get('sent', 0) > 0 else 0
                total_recipients += res.get('sent', 0)
                groups.append({'audience': 'operations', 'count': len(shown), **res})

        AuditLog.objects.create(
            actor=user,
            operation='workbench.push_daily_brief',
            resource='company:1',
            detail={
                'date': today.isoformat(),
                'total_exceptions': report['total_count'],
                'high_exceptions': report['high_count'],
                'sent_cards': sent_cards,
                'total_recipients': total_recipients,
            },
        )
        return {
            'enabled': wecom.config_public()['enabled'],
            'date': today.isoformat(),
            'total_exceptions': report['total_count'],
            'high_exceptions': report['high_count'],
            'sent_cards': sent_cards,
            'total_recipients': total_recipients,
            'preview': mgmt_preview,
            'groups': groups,
        }

    return perform(
        actor=actor,
        key=key,
        operation='workbench.push_daily_brief',
        payload={'date': timezone.localdate().isoformat()},
        authorize=lambda user: require_role(user, ADMIN | MANAGERS),
        execute=execute,
    )
