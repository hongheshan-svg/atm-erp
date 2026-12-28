"""退料：用剩的料说一句，仓库收到实物点一下入库；按领料记录退回原库位，检查与页面退料相同。"""

from collections import defaultdict
from decimal import Decimal

from django.db.models import Q, Sum

from apps.core.api import Conflict
from apps.core.permissions import OPERATION_ROLES, WAREHOUSE, has_role

from ...models import ChatItem, Project, StockMove
from .. import field_notes, inventory
from ..autopilot.base import child_key
from .actions import WHY, _tell, name_of
from .items import offer, register
from .materials import _count, _find, _keepers, _others

DEFAULT = '项目余料退回'


def _left(project):
    """本项目每条领料还能退多少，后领的在前。"""
    moves = StockMove.objects.filter(project=project, kind='issue').select_related('stock__item')
    moves = moves.annotate(back=Sum('returns__quantity', filter=Q(returns__kind='return', returns__is_deleted=False)))
    rows = []
    for move in moves.order_by('-pk'):
        left = -move.quantity - (move.back or 0)
        if left > 0:
            item = move.stock.item
            rows.append(
                {
                    'move': move.pk,
                    'item': item.pk,
                    'item_name': item.name,
                    'item_code': item.code,
                    'specification': item.specification,
                    'unit': item.unit,
                    'location': move.stock.location,
                    'left': left,
                }
            )
    return rows


def request(user, rows):
    from .talk import ask_again

    if not has_role(user, OPERATION_ROLES):
        return '你的岗位不退料。'
    phrase = next((row['project'] for row in rows if row['project']), '')
    project, _, problem = field_notes._match_project(phrase, field_notes._visible_projects(user))
    if project is None:
        return ask_again(f'退料{problem.replace("请选择", "请说清")}。')
    lines, picked, problems = _left(project), defaultdict(Decimal), []
    for row in rows:
        found, count = _find(row['item'], lines), _count(row['count'])
        kinds = {line['item'] for line in found}
        if not row['item']:
            problems.append('没有说退哪种料')
        elif count is None or count <= 0:
            problems.append(f'“{row["item"]}”退几个')
        elif not found:
            problems.append(f'“{row["item"]}”在 {project.name} 没有可退的领料记录，请核对名称')
        elif len(kinds) > 1:
            names = dict.fromkeys(f'{line["item_name"]} {line["specification"]}'.strip() for line in found)
            problems.append(f'“{row["item"]}”领过几种：{"、".join(list(names)[:5])}，退哪一种')
        else:
            short = count
            for line in found:
                take = min(short, line['left'] - picked[line['move']])
                if take > 0:
                    picked[line['move']] += take
                    short -= take
            if short > 0:
                problems.append(f'“{row["item"]}”最多还能退 {(count - short).normalize():f} {found[0]["unit"]}')
    if problems:
        return ask_again('；'.join(problems) + '。请把要退的料重新说一遍。')
    keepers = [user] if has_role(user, WAREHOUSE) else _keepers()
    if not keepers:
        return '仓库还没有人启用聊天助手，请直接找仓库退料。'
    chosen = [(line, picked[line['move']]) for line in lines if picked.get(line['move'])]
    reason = next((row['reason'] for row in rows if row['reason']), '') or DEFAULT
    payload = {
        'project': project.pk,
        'lines': [{'move': line['move'], 'quantity': f'{take.normalize():f}'} for line, take in chosen],
        'reason': reason[:200],
        'from': user.pk,
    }
    done = ChatItem.objects.filter(kind='return', payload__from=user.pk, status='done').count()
    payload['ask'] = child_key('return', user.pk, payload['project'], payload['lines'], done)
    facts = [f'项目：{project.code} {project.name}', f'退料人：{name_of(user)}　原因：{reason}']
    facts += [
        f'• {line["item_name"]} {line["specification"]} × {take.normalize():f} {line["unit"]}（退回 {line["location"]}）'
        for line, take in chosen
    ]
    facts.append('收到实物、数量对上再点入库；要放别的库位请到系统里退料。')
    for keeper in keepers:
        offer(
            keeper,
            'return',
            f'return:{payload["ask"]}',
            f'{name_of(user)}退料：{len({line["item"] for line, _ in chosen})} 种',
            '\n'.join(facts),
            buttons=[['ok', '已收到，入库', 1], ['no', '不能退', 2]],
            payload=payload,
            link='/inventory?section=moves',
        )
    return '请核对卡片，收到实物以后点“入库”。' if keepers == [user] else '已发给仓库，把料送过去，入库后会告诉你。'


@register(
    'return', waiting=lambda user, item: has_role(user, WAREHOUSE) and not _others(item).exists(), asks={'no': WHY}
)
def _return(user, item, button, words, key):
    # 几位仓管都收到卡片：先锁项目再看别人办没办，避免同一份料退两次。
    Project.objects.select_for_update().get(pk=item.payload['project'])
    if _others(item).exists():
        raise Conflict('另一位仓管已经处理了。')
    if button == 'no':
        _tell(item, '仓库没有收这份退料', words)
        return '已转告退料人。'
    inventory.return_batch(user, key, {name: item.payload[name] for name in ('project', 'lines', 'reason')})
    if item.payload['from'] != user.pk:
        _tell(item, '退料已入库', item.detail)
    return '已退料入库。'
