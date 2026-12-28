"""发货登记：条件齐了问一声项目经理，发完点一下或说一句就登记；检查与页面发货完全相同。"""

import re
import uuid
from datetime import date
from decimal import Decimal

from django.core.cache import cache
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import MANAGERS, MONEY_READERS, project_allowed

from ...models import Item, Project
from .. import boss_approval, execution, field_notes, open_items, trade
from ..autopilot.base import child_key, reason_of
from ..rules import failed
from .items import offer, register

STATES = {'active', 'delivering'}
CHECK_EVERY = 30 * 60


def _label(project):
    return f'{project.code} {project.name}'


def _money(user, project):
    """还有没收的款，发货前提醒一句；只给能看项目金额的人。"""
    if not project_allowed(user, project, MONEY_READERS) or not execution.receivable_rows(project):
        return []
    return [f'注意：{execution.receivable_check(project)["detail"]}'[:500]]


def _rehearse(user, project, data):
    """先真的走一遍再撤销，办不成的当场说明，不等点了卡片才报错。"""
    try:
        with transaction.atomic():
            execution.ship(user, str(uuid.uuid4()), project.pk, data)
            transaction.set_rollback(True)
    except Exception as exc:
        return reason_of(exc)
    return ''


def request(user, row):
    """“A 项目今天发货 1 台，顺丰 SF123” → 待确认的卡片。"""
    from .talk import _once, ask_again

    visible = [p for p in field_notes._visible_projects(user) if p.status in STATES and p.requires_delivery]
    visible = [p for p in visible if project_allowed(user, p, MANAGERS)]
    if not visible:
        return '你名下没有可以登记发货的项目；发货由项目经理登记。'
    project, _, problem = field_notes._match_project(row['project'], visible)
    if project is None:
        return ask_again(f'发货{problem.replace("请选择", "请说清")}。')
    today = timezone.localdate()
    day = field_notes.relative_day(row['start'], today, future=False) if row['start'] else today
    if day is None or day > today:
        return ask_again('没有认出是哪天发的货，发货日期也不能晚于今天，请说清日期。')
    if project.is_trade:
        return _trade(user, project, row, day)
    left = project.equipment_quantity - execution.shipped_quantity(project)
    found = re.findall(field_notes.NUMERAL, row['count'])
    count = field_notes._numeral(found[0]) if len(found) == 1 else None
    if row['count'] and count is None or count is None and left > 1:
        return ask_again(f'{project.name} 还有 {left} 台没发，这次发了几台？')
    count = Decimal(1) if count is None else count
    if count != int(count):
        return ask_again('发货台数要是整数，请重新说一遍。')
    data = {'quantity': int(count), 'date': day.isoformat()}
    data |= {'logistics_info': row['reason'][:500]} if row['reason'] else {}
    data |= {'serial_numbers': row['item']} if row['item'] else {}
    problem = _rehearse(user, project, data)
    if problem:
        if (
            problem.startswith('客户有逾期款')
            and boss_approval.shipment_state(project) == 'needed'
            and not boss_approval.is_boss(user)
        ):
            boss_approval.ask_release(user, project, '准备发货')
            return f'{_label(project)} 的客户有逾期款，已替你申请总经理放行。批准后再说一遍就能登记。'
        return _leftovers(user, project, data, problem)
    facts = [f'项目：{_label(project)}', f'数量：{data["quantity"]} 台　日期：{day}']
    facts += [f'物流：{data["logistics_info"]}'] if 'logistics_info' in data else ['物流：没有说']
    facts += [f'序列号：{data["serial_numbers"]}'] if 'serial_numbers' in data else []
    offer(
        user,
        'ship',
        _once(user, 'ship', project.pk, data),
        f'登记发货：{project.name} {data["quantity"]} 台'[:120],
        '\n'.join([*facts, *_money(user, project)]),
        payload={'project': project.pk, 'data': data, 'batch': project.deliveries.count()},
        link=f'/projects/{project.pk}?tab=deliveries',
        again=True,
    )
    return '请核对下面的卡片，点“确认”才会登记发货。'


def _leftovers(user, project, data, problem):
    """只差少量任务或物料的，列出清单问要不要带遗留发货；其他原因照实说明。"""
    from .talk import _once

    rows = open_items.preview(project, execution.ship_checks(project))
    if not rows:
        return f'{_label(project)} 还不能登记发货：{problem}'
    data = {
        **data,
        'open_items': {
            'owner': project.manager_id,
            'lines': [{'key': row['key'], 'owner': row['owner']} for row in rows if row['owner']],
        },
    }
    trial = {**data['open_items'], 'reason': '核对', 'due_date': data['date']}
    refused = _rehearse(user, project, {**data, 'open_items': trial})
    if refused:
        return f'{_label(project)} 还不能登记发货：{refused}'
    offer(
        user,
        'shipopen',
        _once(user, 'shipopen', project.pk, data),
        f'带遗留发货：{project.name} {data["quantity"]} 台'[:120],
        '\n'.join(
            [
                f'项目：{_label(project)}',
                f'数量：{data["quantity"]} 台　日期：{data["date"]}',
                f'还有 {len(rows)} 项没做完，发货后到现场继续做：',
                *[f'• {row["title"]}' for row in rows[:20]],
                *([f'另有 {len(rows) - 20} 项'] if len(rows) > 20 else []),
                '任务由原来的负责人做完，缺料由项目经理跟进。全部关闭后项目才能结项，系统会通知总经理。',
                *_money(user, project),
            ]
        ),
        buttons=[['ok', '带遗留发货', 1], ['no', '先不发', 2]],
        payload={'project': project.pk, 'data': data, 'batch': project.deliveries.count()},
        link=f'/projects/{project.pk}?tab=deliveries',
        again=True,
    )
    return f'{_label(project)} 还有 {len(rows)} 项没做完。可以带遗留发货，请看卡片；点了以后写一句原因和完成期限。'


def _trade_data(project):
    """代采购从仓库发：已出库还没发走的全部发出；没有未到货的采购时就是最后一批。"""
    waiting = trade.waiting_goods(project)
    if not waiting:
        return None, []
    names = Item.all_objects.in_bulk(list(waiting))
    lines = [{'item': pk, 'quantity': str(quantity)} for pk, quantity in sorted(waiting.items())]
    facts = [
        f'• {names[pk].name} × {quantity.normalize():f} {names[pk].unit}' for pk, quantity in sorted(waiting.items())
    ]
    final = not trade.open_lines(project).exists()
    facts.append('这是最后一批，登记后合同货物全部发完。' if final else '还有采购没到货，这次登记为分批发货。')
    return {'mode': 'warehouse', 'final': final, 'lines': lines}, facts


def _trade_card(user, project, data, facts, key, *, again=False):
    offer(
        user,
        'ship',
        key,
        f'登记发货：{project.name}'[:120],
        '\n'.join([f'项目：{_label(project)}', *facts, *_money(user, project)]),
        buttons=[['ok', '已发出，登记', 1], ['no', '还没发', 2]],
        payload={'project': project.pk, 'data': data, 'batch': project.deliveries.count()},
        link=f'/projects/{project.pk}?tab=deliveries',
        again=again,
    )


def _trade(user, project, row, day):
    from .talk import _once

    data, facts = _trade_data(project)
    if data is None:
        if trade.open_lines(project).exists():
            return f'{_label(project)} 没有已出库的货。供应商直接送到客户的，把客户签收单拍给我；要从仓库发的，请仓库先领料出库。'
        return f'{_label(project)} 没有可以发的货。'
    if row['count']:
        return f'{_label(project)} 是代采购，只发一部分货的请到[登记发货](/projects/{project.pk}?tab=deliveries)里填数量；全部发出的，说“{project.name}今天发货”就行。'
    data |= {'date': day.isoformat()} | ({'logistics_info': row['reason'][:500]} if row['reason'] else {})
    problem = _rehearse(user, project, data)
    if problem and boss_approval.shipment_state(project) != 'needed':
        return f'{_label(project)} 还不能登记发货：{problem}'
    facts = [f'日期：{day}', f'物流：{data.get("logistics_info") or "没有说"}', *facts]
    _trade_card(user, project, data, facts, _once(user, 'ship', project.pk, data), again=True)
    return '请核对下面的卡片，点“已发出，登记”才会登记发货。'


def ready(user, now):
    """设计到调试都做完、料也领齐了，问项目经理发没发货。"""
    if now.weekday() > 4 or not 8 <= now.hour < 20:
        return
    mine = Project.objects.filter(manager=user, is_stock_pool=False, status__in=STATES)
    for project in mine.order_by('pk'):
        if not project.requires_delivery or not cache.add(f'chat:ship:{project.pk}', 1, CHECK_EVERY):
            continue
        if project.is_trade:
            # 仓库出库了还没登记发走的，问一声；同样的货只问一次。
            data, facts = _trade_data(project)
            if data:
                key = child_key('trade-ready', project.pk, project.deliveries.count(), data['lines'])
                _trade_card(user, project, data, ['仓库已经出库，还没有登记发货：', *facts], key)
            continue
        if failed(execution.ship_checks(project)):
            continue
        batch, left = project.deliveries.count(), project.equipment_quantity - execution.shipped_quantity(project)
        example = f'例如“{project.name}今天发货 {left} 台，顺丰 SF123”'
        single = left == 1
        offer(
            user,
            'shipready',
            f'shipready:{project.pk}:{batch}',
            f'可以发货了：{project.name}'[:120],
            '\n'.join(
                [
                    _label(project),
                    f'还有 {left} 台没发，前面的任务和领料都齐了。',
                    *([] if single else [f'发了以后说一句就登记，{example}。']),
                    *_money(user, project),
                ]
            ),
            buttons=[['ok', '今天发了', 1], ['no', '还没发', 2]] if single else [['no', '知道了', 1]],
            payload={'project': project.pk, 'batch': batch},
            link=f'/projects/{project.pk}?tab=deliveries',
        )


def _same_batch(user, item):
    project = get_object_or_404(Project, pk=item.payload['project'])
    if item.kind == 'shipready' and project.manager_id != user.pk:
        return False
    return (
        project_allowed(user, project, MANAGERS)
        and project.status in STATES
        and project.deliveries.count() == item.payload['batch']
    )


def _done(user, key, item, data):
    if not _same_batch(user, item):
        raise ValidationError('这个项目在发出卡片以后已经登记过发货，请到系统里核对。')
    project = get_object_or_404(Project, pk=item.payload['project'])
    if boss_approval.shipment_state(project) == 'needed' and not boss_approval.is_boss(user):
        boss_approval.ask_release(user, project, '准备发货')
        return '客户有逾期款，已替你申请总经理放行，这次没有登记。批准后跟我说一声发货就能登记。'
    if project.is_trade:
        # 卡片可能隔几天才点，没说日期的按点的当天。
        execution.ship(user, key, project.pk, {'date': timezone.localdate().isoformat(), **data})
        return (
            '已登记发货，'
            + ('合同货物全部发完。' if data['final'] else '还有货没发完，项目继续。')
            + '客户签收后请登记验收。'
        )
    execution.ship(user, key, project.pk, data)
    return f'已登记发货 {data["quantity"]} 台，{date.fromisoformat(data["date"]):%m-%d}。安装和验收任务已生成。'


@register('ship', waiting=_same_batch)
def _ship(user, item, button, words, key):
    return _done(user, key, item, item.payload['data']) if button == 'ok' else '好的，没有登记。'


@register(
    'shipready', waiting=_same_batch, asks={'ok': '请回复物流公司和单号；自己送的回复“自送”。回复后就登记今天发货。'}
)
def _shipready(user, item, button, words, key):
    if button == 'no':
        return '好的。发了以后说一句“某某项目今天发货”就行。'
    data = {'quantity': 1, 'date': timezone.localdate().isoformat(), 'logistics_info': words[:500]}
    return _done(user, key, item, data)


@register(
    'shipopen',
    waiting=_same_batch,
    asks={'ok': '请回复原因和完成期限，例如“客户急用，1 月 20 日前做完”。'},
)
def _shipopen(user, item, button, words, key):
    if button == 'no':
        return '好的，没有登记。'
    data = item.payload['data']
    due = field_notes.relative_day(words, timezone.localdate(), future=True)
    if due is None or due.isoformat() < data['date']:
        raise ValidationError('没有认出完成期限，请写一个发货日期以后的日期，例如“客户急用，1 月 20 日前做完”。')
    arranged = {**data['open_items'], 'reason': words.strip()[:500], 'due_date': due.isoformat()}
    return _done(user, key, item, {**data, 'open_items': arranged}) + '遗留项已列入整改与遗留清单，并通知总经理。'
