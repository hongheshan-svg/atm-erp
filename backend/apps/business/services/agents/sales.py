"""销售助手：向客户问清需求、跟进报价、通知发货和质保到期。

这些信直接发给客户，不写金额；问题里涉及付款和价格的不代问。报价定价、签约、取消只提醒负责人。
每个销售经理跟自己的销售单，负责人不在岗的归兜底的人。
"""

import hashlib
import re
from datetime import timedelta

from django.db.models import Max
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.permissions import SALES, has_role, sales_for

from ...models import AgentSuggestion, Delivery, SalesOrder
from .base import Agent, Suggestion

LIMIT = 20
ASK_AFTER_DAYS = 1
QUOTE_WAIT_DAYS = 3
FOLLOW_DAYS = 7
OLD_DAYS = 60  # 更早的单子不再给客户发信，免得一启用就翻出旧账
SHIPPED_DAYS = 3
WARRANTY_DAYS = 30
QUESTIONS = '【要问客户的问题】'  # 与“整理客户技术要求”写进需求说明的标题一致
MONEY = re.compile(r'付款|账期|价|金额|预算|费用|发票|质保金|定金|预付')


def _name(user):
    return user.display_name or user.username


def _letter(sale, subject, **extra):
    return {'to': 'partner', 'partner': sale.customer_id, 'subject': subject, 'contact': _name(sale.manager), **extra}


def _questions(text):
    """需求说明里列给客户的问题；(可以代问的, 涉及钱要自己问的)。"""
    if QUESTIONS not in text:
        return [], []
    found = []
    for line in text.split(QUESTIONS, 1)[1].strip().splitlines():
        if line.startswith('【'):
            break
        line = line.strip().lstrip('-').strip()
        if line:
            found.append(line)
    return [q for q in found if not MONEY.search(q)], [q for q in found if MONEY.search(q)]


def _asked(sales):
    """{销售单: (问过的问题, 最近那次的 key)}。"""
    found = {sale.pk: (set(), '') for sale in sales}
    rows = AgentSuggestion.objects.filter(
        kind='ask_customer', status__in=['auto', 'adopted', 'edited', 'dismissed'], payload__sale__in=list(found)
    )
    for key, payload in rows.order_by('pk').values_list('key', 'payload'):
        found[payload['sale']] = (found[payload['sale']][0] | set(payload['questions']), key)
    return found


def _drafts(sales, today):
    sales = list(sales)
    asked = _asked(sales)
    for sale in sales:
        created = timezone.localdate(sale.created_at)
        changed = timezone.localdate(sale.updated_at)
        common = {'link': f'/sales/{sale.pk}'}
        facts = (('客户', sale.customer.name), ('负责人', _name(sale.manager)))
        if (today - changed).days > OLD_DAYS:
            yield Suggestion(
                kind='stale_sale',
                key=f'sale:{sale.pk}',
                title=f'{sale.code} {sale.name}：很久没有进展',
                reason=f'还在需求阶段，已经 {(today - changed).days} 天没有动过。不再跟进的请取消。',
                facts=facts,
                **common,
            )
            continue
        ask, own = _questions(sale.requirements)
        if not sale.requirements.strip() and (today - created).days >= ASK_AFTER_DAYS:
            yield Suggestion(
                kind='ask_customer',
                key=f'sale:{sale.pk}:empty',
                title=f'{sale.code} {sale.name}：还没有客户的技术要求',
                reason=f'{created} 建单，需求说明还是空的。',
                facts=facts,
                message=(
                    f'{sale.customer.contact or sale.customer.name}您好：\n关于“{sale.name}”，为了尽快做出方案，请提供以下资料：\n'
                    '1. 设备要完成的工作和加工、装配的产品\n2. 节拍或产能要求\n3. 现场尺寸、气源和电源条件\n'
                    '4. 指定的品牌和电气要求\n5. 验收标准和希望的交期\n有现成的技术要求文件，直接回复发来即可。谢谢！'
                ),
                payload=_letter(sale, f'请提供“{sale.name}”的技术要求'),
                **common,
            )
        elif ask:
            # 问过的（或负责人说不用问的）不再问：删掉已答的、补上新的，只发新的那几个。
            known, last = asked[sale.pk]
            fresh = [question for question in ask if question not in known]
            ask = fresh or ask
            mark = hashlib.sha256('\n'.join(ask).encode()).hexdigest()[:16]
            yield Suggestion(
                kind='ask_customer',
                # 没有新问题就还是原来那一件：不再发信，过几天没答复交给负责人。
                key=f'sale:{sale.pk}:{mark}' if fresh else last,
                title=f'{sale.code} {sale.name}：有 {len(ask)} 个问题要问客户',
                reason='需求说明里列了要问客户的问题。得到答复后请更新需求说明并删掉已答的问题。',
                facts=(*facts, *(('涉及付款或价格，请自己问', q) for q in own)),
                message=f'{sale.customer.contact or sale.customer.name}您好：\n关于“{sale.name}”，有几个问题想和您确认：\n'
                + '\n'.join(f'{n}. {q}' for n, q in enumerate(ask, 1))
                + '\n麻烦直接回复这封邮件，谢谢！',
                payload=_letter(sale, f'关于“{sale.name}”的几个问题', times=1) | {'sale': sale.pk, 'questions': ask},
                **common,
            )
        elif sale.requirements.strip() and (today - changed).days >= QUOTE_WAIT_DAYS:
            yield Suggestion(
                kind='pending_quote',
                key=f'sale:{sale.pk}',
                title=f'{sale.code} {sale.name}：需求已写好，还没报价',
                reason=f'已经 {(today - changed).days} 天没有动过。报价由你定。',
                facts=facts,
                urgent=(today - changed).days >= 7,
                **common,
            )


def _quoted(sales, today):
    dates = dict(
        AuditLog.objects.filter(operation='sale.quote', resource__in=[f'salesorder:{sale.pk}' for sale in sales])
        .values_list('resource')
        .annotate(last=Max('created_at'))
        .order_by()
    )
    for sale in sales:
        day = timezone.localdate(dates.get(f'salesorder:{sale.pk}') or sale.updated_at)
        days = (today - day).days
        if days < FOLLOW_DAYS:
            continue
        facts = (('客户', sale.customer.name), ('负责人', _name(sale.manager)), ('报价日期', str(day)))
        if days > OLD_DAYS:
            yield Suggestion(
                kind='stale_sale',
                key=f'sale:{sale.pk}',
                title=f'{sale.code} {sale.name}：报价很久没签约',
                reason=f'{day} 报价，已过 {days} 天。请决定继续谈、重新报价还是取消。',
                facts=facts,
                link=f'/sales/{sale.pk}',
            )
            continue
        yield Suggestion(
            kind='quote_followup',
            key=f'sale:{sale.pk}:{day}',
            title=f'{sale.code} {sale.name}：报价后还没有结果',
            reason=f'{day} 报价，已过 {days} 天没有签约。',
            facts=facts,
            link=f'/sales/{sale.pk}',
            message=(
                f'{sale.customer.contact or sale.customer.name}您好：\n我们 {day} 提交了“{sale.name}”的方案和报价，'
                '想了解一下评估的进展。方案有需要调整或补充说明的地方，请直接回复，我们尽快配合。谢谢！'
            ),
            payload=_letter(sale, f'“{sale.name}”方案的进展'),
        )


def _deliveries(sales, today):
    rows = Delivery.objects.filter(project__in=[sale.project_id for sale in sales]).order_by('shipped_date', 'pk')
    owners = {sale.project_id: sale for sale in sales}
    for delivery in rows.filter(
        shipped_date__gt=today - timedelta(days=SHIPPED_DAYS), shipped_date__lte=today, accepted_date__isnull=True
    ):
        sale = owners[delivery.project_id]
        logistics = f'\n物流信息：{delivery.logistics_info}' if delivery.logistics_info else ''
        yield Suggestion(
            kind='shipped_notice',
            key=f'delivery:{delivery.pk}',
            title=f'{sale.name}：{delivery.quantity} 台已发货，通知客户',
            reason=f'{delivery.shipped_date} 登记发货。',
            facts=(('客户', sale.customer.name), ('交付批次', delivery.code)),
            link=f'/projects/{delivery.project_id}?tab=deliveries',
            message=(
                f'{sale.customer.contact or sale.customer.name}您好：\n“{sale.name}”的 {delivery.quantity} 台设备已于 '
                f'{delivery.shipped_date} 发出。{logistics}\n请安排接收；到货时如有外观破损，请先拍照再签收并告诉我们。谢谢！'
            ),
            payload=_letter(sale, f'“{sale.name}”已发货', times=1, notice=True),
        )
    for delivery in rows.filter(warranty_until__range=(today, today + timedelta(days=WARRANTY_DAYS))):
        sale = owners[delivery.project_id]
        yield Suggestion(
            kind='warranty_notice',
            key=f'delivery:{delivery.pk}:{delivery.warranty_until}',
            title=f'{sale.name}：质保 {delivery.warranty_until} 到期，通知客户',
            reason=f'还有 {(delivery.warranty_until - today).days} 天到期，共 {delivery.quantity} 台。',
            facts=(('客户', sale.customer.name), ('交付批次', delivery.code)),
            link=f'/projects/{delivery.project_id}?tab=deliveries',
            message=(
                f'{sale.customer.contact or sale.customer.name}您好：\n“{sale.name}”的 {delivery.quantity} 台设备质保期到 '
                f'{delivery.warranty_until} 为止。使用中如有没解决的问题，请在到期前告诉我们，我们安排处理。谢谢！'
            ),
            payload=_letter(sale, f'“{sale.name}”质保即将到期', times=1, notice=True),
        )


def scope(user=None):
    rows = SalesOrder.objects.exclude(status='cancelled').exclude(project__status__in=['closed', 'cancelled'])
    return rows if user is None else sales_for(user, rows)


def collect(user, today, desk=None):
    if not has_role(user, SALES):
        return []
    groups = {'draft': [], 'quoted': [], 'signed': []}
    rows = scope(user) if desk is None else desk.rows
    for sale in rows.select_related('customer', 'manager').order_by('pk'):
        groups[sale.status].append(sale)
    rows = [
        *_drafts(groups['draft'], today),
        *_quoted(groups['quoted'], today),
        *_deliveries([sale for sale in groups['signed'] if sale.project_id], today),
    ]
    kept, seen = [], {}
    for row in rows:
        seen[row.kind] = seen.get(row.kind, 0) + 1
        if seen[row.kind] <= LIMIT:
            kept.append(row)
    return kept


AGENT = Agent(
    name='sales',
    label='销售助手',
    about='直接办：给客户发邮件，问清技术要求、跟进报价、通知发货和质保到期。留给人：报价定价、签约、取消，60 天以上没动的旧单。',
    roles=('sales_manager', 'general_manager'),
    kinds={
        'ask_customer': '问清需求',
        'pending_quote': '待报价',
        'quote_followup': '报价跟进',
        'stale_sale': '久未进展',
        'shipped_notice': '发货通知',
        'warranty_notice': '质保到期',
    },
    collect=collect,
    scope=scope,
    send=dict.fromkeys(('ask_customer', 'quote_followup', 'shipped_notice', 'warranty_notice')),
)
