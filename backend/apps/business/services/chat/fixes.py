"""登错了在聊天里撤销：发货、验收、代采购“全部发完”。其他单据给出更正办法。

撤销规则与页面相同（services/delivery_corrections.py）：先看能不能撤、会影响什么，本人写明原因后才办。
"""

import re

from apps.core.permissions import MANAGERS, project_allowed

from ...models import Delivery
from .. import delivery_corrections, field_notes
from ..change_approval import PendingApproval
from .items import offer, register

WRONG = r'登错|填错|录错|登记错|撤销|撤回|撤掉|作废'
THING = r'发货|验收|签收|直发|全部发完'
SPOKEN = re.compile(rf'(?:{THING}).*(?:{WRONG})|(?:{WRONG}).*(?:{THING})')
# 只改日期、问办法的不是撤销。
NOT_UNDO = re.compile(r'日期|怎么|如何|怎样|能不能|可以吗|[?？]')
STEPS = {
    'accept': ('撤销验收', delivery_corrections.undo_accept, '这一批退回待验收，之后按正确日期重新登记验收'),
    'ship': ('撤销发货', delivery_corrections.undo_ship, '这一批发货作废，安装、验收任务和遗留项一并撤下；领料不变'),
    'finish': ('取消全部发完', delivery_corrections.undo_finish, '这一批保留，项目可以继续发货'),
}


def spoken(user, words):
    """“A 项目发货登错了，撤销”；听不出是哪个项目时返回空，照常往下理解。"""
    if not SPOKEN.search(words) or NOT_UNDO.search(words):
        return ''
    return request(user, words)


def request(user, words, project=''):
    from .talk import _once, ask_again

    if re.search(r'日期', words) or not re.search(THING, words):
        return ''
    visible = [p for p in field_notes.seen_projects(user) if project_allowed(user, p, MANAGERS)]
    found, _, problem = field_notes._match_project(project or words, visible)
    if found is None:
        return ask_again(f'要撤销哪个项目的？{problem}。') if visible else '发货和验收由项目经理撤销，请找他办理。'
    delivery = found.deliveries.order_by('-pk').first()
    if delivery is None:
        return f'{found.name} 还没有登记过发货，不用撤销。'
    step = 'finish' if '全部发完' in words else 'accept' if re.search('验收|签收', words) and not delivery.direct else 'ship'  # fmt: skip
    check = delivery_corrections.preview(delivery)
    label, _, effect = STEPS[step]
    if check[f'undo_{step}']:
        return f'{delivery.code} 还不能{label}：{"；".join(check[f"undo_{step}"])}。'
    if step == 'ship' and delivery.direct:
        effect = '这一批直发作废，同时办的采购收货和出库一起冲回，采购单恢复为未到货'
    facts = [
        f'项目：{found.code} {found.name}',
        f'批次：{delivery.code}　发货日期 {delivery.shipped_date}',
        f'结果：{effect}。',
    ]
    if step == 'ship' and check['manual_punch']:
        facts.append(f'另有 {check["manual_punch"]} 条手工登记的整改项也会撤下。')
    if check['receivables']:
        facts.append(f'{"、".join(check["receivables"])} 可能要重新起算，到期日先不动。')
    offer(
        user,
        'undo',
        _once(user, 'undo', delivery.pk, step, check['updated_at']),
        f'{label}：{found.name}',
        '\n'.join(facts),
        buttons=[['ok', f'确认{label}', 1], ['no', '不撤了', 2]],
        payload={'delivery': delivery.pk, 'step': step, 'updated_at': check['updated_at']},
        link=f'/projects/{found.pk}?tab=deliveries',
        again=True,
    )
    return '请核对下面的卡片；点确认后写一句原因才会撤销。'


def _same(user, item):
    row = Delivery.objects.filter(pk=item.payload['delivery']).first()
    return row is not None and row.updated_at.isoformat() == item.payload['updated_at']


@register('undo', waiting=_same, asks={'ok': '请回复原因，例如“台数登错”。'})
def _undo(user, item, button, words, key):
    if button == 'no':
        return '好的，没有撤销。'
    label, action, _ = STEPS[item.payload['step']]
    data = {'reason': words[:400], 'expected_updated_at': item.payload['updated_at']}
    try:
        action(user, key, item.payload['delivery'], data)
    except PendingApproval as exc:
        # 已经存成总经理的待批申请，不能当成失败撤回。
        return str(exc.detail['detail'])
    return f'已{label}，并通知总经理。现在可以按正确的内容重新登记。'
