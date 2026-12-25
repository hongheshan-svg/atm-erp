"""采购自动提交和批准：价格有依据、数量不超缺口、预算和限额以内的小额采购。"""

from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.periods import mutation_lock
from apps.core.permissions import ADMIN, PURCHASE_APPROVERS, project_allowed

from ...models import AgentSuggestion, AutoRecord, Project, PurchaseLine, PurchaseOrder
from .. import supply
from ..boss_approval import purchase_line
from ..budgets import analysis
from ..common import ZERO, price_text
from ..procurement_rules import active_agreements, second_approval_line
from .base import Option, Rule, child_key, note, options_of, reason_of, sweep

BOUGHT = ['approved', 'partial', 'received']


def _assistant_drafts(since):
    """采购助手生成的草稿；人自己建的草稿由人提交。"""
    rows = AgentSuggestion.objects.filter(
        agent='purchasing',
        kind__in=['order_shortage', 'restock'],
        status__in=['auto', 'adopted'],
        handled_at__gte=since,
    ).values_list('result', flat=True)
    return {order['id'] for result in rows for order in result.get('orders', [])}


def _price_problem(purchase, line, agreements):
    label = f'{line.item.code} {line.item.name}'
    if line.unit_price <= ZERO:
        return f'{label} 没有单价'
    agreement = agreements.get((purchase.supplier_id, line.item_id))
    if agreement:
        basis, source = agreement.unit_price, '协议价'
    else:
        last = (
            PurchaseLine.objects.filter(
                item_id=line.item_id,
                unit_price__gt=0,
                purchase__supplier_id=purchase.supplier_id,
                purchase__status__in=BOUGHT,
                purchase__is_deleted=False,
            )
            .exclude(purchase=purchase)
            .order_by('-purchase__order_date', '-purchase_id', '-pk')
            .first()
        )
        if last is None:
            return f'{label} 在这家没有协议价，也没有买过'
        basis, source = last.unit_price, '上次采购价'
    if line.unit_price > basis:
        return f'{label} 单价 {price_text(line.unit_price)}，高于{source} {price_text(basis)}'
    return ''


def _spent_today(setting, supplier_id):
    midnight = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = AutoRecord.objects.filter(
        rule=setting.name, done=True, created_at__gte=midnight, data__supplier=supplier_id
    ).values_list('data', flat=True)
    return sum((Decimal(data['amount']) for data in rows), ZERO)


def problem(setting, purchase, options, *, assistant):
    """为什么不能自动批准；可以时返回空串。"""
    approver, amount = setting.actor, supply.total(purchase)
    if purchase.project.status not in {'active', 'delivering', 'warranty'}:
        return '项目当前状态不能采购'
    # 管理员平时可以写明原因后自审，自动批准不给这个例外。
    if approver.pk in supply.purchase_applicants(purchase):
        return '批准人同时是这张单的申请人'
    if not project_allowed(approver, purchase.project, PURCHASE_APPROVERS):
        return '批准人不负责这个项目'
    if not purchase.supplier.is_active:
        return '供应商已停用'
    limit, daily = Decimal(options['order_limit']), Decimal(options['daily_limit'])
    if amount > limit:
        return f'金额 {amount:.2f} 元，超过单张限额 {limit:.2f} 元'
    spent = _spent_today(setting, purchase.supplier_id)
    if spent + amount > daily:
        return f'这家今天已自动批准 {spent:.2f} 元，加上这张超过每日限额 {daily:.2f} 元'
    if second_approval_line(amount) is not None:
        return '达到二级审批金额，要两个人审批'
    if purchase_line(purchase, amount) is not None:
        return '超过总经理审批金额，要总经理批准'
    earlier = PurchaseOrder.objects.filter(supplier=purchase.supplier, status__in=BOUGHT).exclude(pk=purchase.pk)
    if not earlier.exists():
        return '第一次向这家供应商采购'
    lines = list(purchase.lines.select_related('item'))
    if not lines:
        return '没有采购明细'
    agreements = active_agreements({line.item_id for line in lines}, supplier=purchase.supplier_id)
    for line in lines:
        found = _price_problem(purchase, line, agreements)
        if found:
            return found
    if purchase.project.is_stock_pool:
        # 备库没有 BOM 可对照数量，只认助手按安全库存算出来的。
        if not assistant:
            return '备库采购要人核对数量'
    else:
        warnings = supply.bom_review(purchase)['bom_warnings']
        if warnings:
            return '；'.join(warnings)
        if analysis(purchase.project, amount)['over_budget']:
            return '超出项目预算'
        if approver.pk in supply.review_budget_adjusters(purchase, amount):
            return '批准人在提交后调整过项目预算'
    return ''


def _handle(setting, pk, options, assistant):
    key, title, link = f'purchase:{pk}', '', f'/purchases?focus={pk}'
    try:
        with transaction.atomic():
            mutation_lock()
            found = PurchaseOrder.objects.get(pk=pk)
            Project.objects.select_for_update().get(pk=found.project_id)
            purchase = PurchaseOrder.objects.select_for_update().get(pk=pk)
            title = f'{purchase.code} {purchase.supplier.name}'
            if purchase.status not in {'draft', 'submitted'}:
                return False
            drafted = purchase.status == 'draft'
            if drafted:
                creator = purchase.created_by
                if creator is None or not creator.is_active:
                    why = '建单人已停用'
                elif supply.purchase_trail([purchase])[pk]['returned']:
                    why = '被退回过，要人修改后重新提交'
                else:
                    why = problem(setting, purchase, options, assistant=assistant)
            else:
                why = problem(setting, purchase, options, assistant=assistant)
            if why:
                note(setting, key, title, f'没有自动{"提交" if drafted else "批准"}：{why}。', done=False, link=link)
                return False
            if drafted:
                supply.submit(creator, child_key('submit', pk), pk, {}, notify=False)
            amount = supply.total(purchase)
            supply.approve(
                setting.actor,
                child_key('approve', pk),
                pk,
                {'reason': f'自动批准：单张 {options["order_limit"]} 元以内，价格不高于协议价或上次采购价'},
            )
            note(
                setting,
                key,
                title,
                f'已自动{"提交并" if drafted else ""}批准，{amount:.2f} 元。',
                done=True,
                link=link,
                data={'purchase': pk, 'supplier': purchase.supplier_id, 'amount': str(amount)},
            )
            return True
    except Exception as exc:
        note(setting, key, title, f'没有自动批准：{reason_of(exc)}', done=False, link=link)
        return False


def run(setting):
    options = options_of(setting, RULE)
    assistant = _assistant_drafts(setting.since)
    submitted = {
        int(resource.partition(':')[2])
        for resource in AuditLog.objects.filter(operation='purchase.submit', created_at__gte=setting.since).values_list(
            'resource', flat=True
        )
    }
    # 自动批准过又被反审、退回的不再自动办。
    finished = set(AutoRecord.objects.filter(rule=setting.name, done=True).values_list('data__purchase', flat=True))
    waiting = list(
        PurchaseOrder.objects.filter(pk__in=submitted, status='submitted').values_list('pk', flat=True)
    ) + list(PurchaseOrder.objects.filter(pk__in=assistant, status='draft').values_list('pk', flat=True))
    waiting = sorted(set(waiting) - finished)
    approved = sum(_handle(setting, pk, options, pk in assistant) for pk in waiting)
    sweep(setting, [f'purchase:{pk}' for pk in waiting])
    if approved:
        _send_letters()


def _send_letters():
    """批准后让采购助手把订单发给供应商；不在工作时间的，下一个工作日再发。"""
    from ..agents import runner

    now = timezone.localtime()
    if now.weekday() < 5 and now.time() >= runner.DAILY_AT:
        runner.run('purchasing', force=True, wait=False)


def approved_since(days):
    """最近自动批准的采购单，供采购助手发订单。"""
    return AutoRecord.objects.filter(
        rule='purchase', done=True, created_at__gte=timezone.now() - timedelta(days=days)
    ).values_list('data__purchase', flat=True)


RULE = Rule(
    name='purchase',
    label='小额采购自动批准',
    brief='限额以内、价格不高于以往的采购单，自动批准',
    about='采购助手生成的草稿自动提交并批准，员工提交的自动批准。要同时满足：单价不高于这家的协议价或上次采购价、数量不超 BOM 缺口、不超项目预算、不是第一次合作的供应商、在下面的限额以内。批准后由采购助手把订单发给供应商。',
    actor_label='以谁的名义批准',
    roles=frozenset(PURCHASE_APPROVERS | ADMIN),
    run=run,
    options={
        'order_limit': Option('单张限额（元）', 'amount', '2000.00'),
        'daily_limit': Option('每家供应商每天限额（元）', 'amount', '5000.00'),
    },
)
