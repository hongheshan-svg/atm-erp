"""领料：谁要料谁说一句，仓库备好料点一下出库。只领本项目 BOM 里还没领、仓库有货的；其他情况请到系统办。"""

import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.permissions import OPERATION_ROLES, WAREHOUSE, has_role

from ...models import ChatItem, ChatMessage, Project
from .. import field_notes, inventory
from ..autopilot.base import child_key
from ..paper_reading import _key
from .actions import WHY, _tell, name_of
from .items import offer, register

ALL = r'全部|所有|按\s*BOM|整套'


def _count(phrase):
    """“3个”“两套”→ 数量；认不出或说了两个数返回 None。"""
    found = re.findall(field_notes.NUMERAL, phrase)
    return field_notes._numeral(found[0]) if len(found) == 1 else None


def _find(phrase, lines):
    text = _key(phrase)
    if len(text) < 2:
        return []
    names = [
        (line, {_key(line['item_name']), _key(line['item_code']), _key(line['specification'])} - {''}) for line in lines
    ]
    exact = [line for line, keys in names if text in keys or text == _key(line['item_name'] + line['specification'])]
    return exact or [line for line, keys in names if text in _key(line['item_name'] + line['specification'])]


def request(user, rows):
    """rows 是同一句话里要领的各种料；返回告诉本人的话。"""
    from .talk import ask_again

    if not has_role(user, OPERATION_ROLES):
        return '你的岗位不领料。'
    phrase = next((row['project'] for row in rows if row['project']), '')
    visible = [p for p in field_notes._visible_projects(user) if p.status in {'active', 'delivering'}]
    project, _, problem = field_notes._match_project(phrase, visible)
    if project is None:
        return ask_again(f'领料{problem.replace("请选择", "请说清")}。')
    lines = [line for line in inventory.bom_issue_lines(project)['lines'] if Decimal(line['quantity']) > 0]
    picked, problems = {}, []
    for row in rows:
        if not row['item'] or re.search(ALL, row['item'] + row['excerpt'], re.I):
            picked |= {line['stock']: (line, Decimal(line['quantity'])) for line in lines}
            continue
        found, count = _find(row['item'], lines), _count(row['count'])
        if count is None or count <= 0:
            problems.append(f'“{row["item"]}”要几个')
        elif not found:
            problems.append(f'“{row["item"]}”在 {project.name} 的 BOM 里没有可领的，请核对名称，或让仓库在系统里领')
        elif len({line['item'] for line in found}) > 1:
            options = '、'.join(f'{line["item_name"]} {line["specification"]}'.strip() for line in found[:5])
            problems.append(f'“{row["item"]}”有几种：{options}，要哪一种')
        else:
            left = count
            for line in found:
                take = min(left, Decimal(line['quantity']))
                if take > 0:
                    picked[line['stock']] = (line, take)
                    left -= take
            if left > 0:
                problems.append(f'“{row["item"]}”最多还能领 {(count - left).normalize():f} {found[0]["unit"]}')
    if problems:
        return ask_again('；'.join(problems) + '。请把要领的料重新说一遍。')
    if not picked:
        return f'{project.name} 的 BOM 现在没有可领的料：可能都领完了，或还没到货。'
    if len(picked) > 100:
        return '一次最多领 100 行，请到系统里按 BOM 领料。'
    payload = {
        'project': project.pk,
        'lines': [{'stock': stock, 'quantity': f'{take.normalize():f}'} for stock, (_, take) in sorted(picked.items())],
        'recipient': name_of(user)[:50],
        'from': user.pk,
    }
    # 没办的重复说不多发；办过以后再说就是又要领一次。
    done = ChatItem.objects.filter(kind='issue', payload__from=user.pk, status='done').count()
    payload['ask'] = child_key('issue', user.pk, payload['project'], payload['lines'], done)
    facts = [f'项目：{project.code} {project.name}', f'领料人：{name_of(user)}']
    facts += [
        f'• {line["item_name"]} {line["specification"]} × {take.normalize():f} {line["unit"]}（{line["location"]}）'
        for line, take in picked.values()
    ]
    keepers = [user] if has_role(user, WAREHOUSE) else _keepers()
    if not keepers:
        return '仓库还没有人启用聊天助手，请直接找仓库领料。'
    for keeper in keepers:
        offer(
            keeper,
            'issue',
            f'issue:{payload["ask"]}',
            f'{name_of(user)}领料：{len(picked)} 种',
            '\n'.join(facts),
            buttons=[['ok', '已发料，出库', 1], ['no', '发不了', 2]],
            payload=payload,
            link='/inventory?section=stocks',
        )
    return '请核对卡片，料发出去以后点“出库”。' if keepers == [user] else '已发给仓库，备好会告诉你。'


def _keepers():
    people = get_user_model().objects.filter(is_active=True, pk__in=ChatMessage.objects.values('user'))
    people = people.exclude(wecom_userid='')
    # 管理员也有仓库权限，但不该收领料卡片。
    return [person for person in people if has_role(person, {'warehouse'})]


def _others(item):
    return ChatItem.objects.filter(kind=item.kind, payload__ask=item.payload['ask'], status='done').exclude(pk=item.pk)


@register('issue', waiting=lambda user, item: not _others(item).exists(), asks={'no': WHY})
def _issue(user, item, button, words, key):
    # 几位仓管都收到卡片：先锁项目再看别人办没办，避免同一份料出两次库。
    Project.objects.select_for_update().get(pk=item.payload['project'])
    if _others(item).exists():
        raise Conflict('另一位仓管已经处理了。')
    if button == 'no':
        _tell(item, '仓库发不了这份料', words)
        return '已转告领料人。'
    data = {name: item.payload[name] for name in ('project', 'lines', 'recipient')}
    result = inventory.issue_batch(user, key, data)
    if item.payload['from'] != user.pk:
        _tell(item, '料备好了，已出库', item.detail)
    if not result:
        raise ValidationError('没有出库。')
    return '已出库。'
