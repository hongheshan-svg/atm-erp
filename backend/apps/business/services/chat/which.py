"""文件是哪个项目、哪张销售单的：说明或文件名里对得上就直接办，对不上让本人点或说一句。"""

import re
from pathlib import Path

from rest_framework.exceptions import ValidationError

from ...models import ChatMessage
from . import customers
from .items import offer, register

HANDLERS = {}  # {单据种类: (列出可选的, 按一句话找, 选定以后怎么办, 叫什么)}
NOISE = r'bom|物料清单|材料清单|明细表?|技术要求|技术协议|需求|规格书|客户|报价|导入|的|最新|版|[_\-—()（）\[\]]'


def handler(kind, options, match, label):
    def wrap(run):
        HANDLERS[kind] = (options, match, run, label)
        return run

    return wrap


def words_of(message):
    """说明和文件名里去掉“BOM”“技术要求”这类词，剩下的多半是项目或客户名。"""
    texts = [message.text, Path(message.filename).stem]
    return [text for text in (re.sub(NOISE, ' ', text or '', flags=re.I).strip() for text in texts) if text]


def start(user, message, kind, *, new=False):
    """new：可以点“新客户”，先登记客户再接着办。"""
    options, match, run, label = HANDLERS[kind]
    rows = options(user)
    if not rows and not new:
        return f'你名下没有可以办的{label}。'
    for words in words_of(message):
        found = match(words, rows)
        if found is not None:
            return run(user, message, found)
    shown = rows[: 3 if new else 4]
    offer(
        user,
        'which',
        f'which:{message.pk}',
        f'这份文件是哪{label}的？',
        '\n'.join([message.filename, *(f'• {row.code} {row.name}' for row in shown)]),
        buttons=[[f'p:{row.pk}', row.name[:10], 1] for row in shown]
        + ([['new', '是新客户', 1]] if new else [])
        + ([['say', '都不是，我来说', 2]] if rows else [])
        + [['no', '不用处理', 2]],
        payload={'message': message.pk, 'kind': kind},
    )
    return f'收到。请点卡片告诉我是哪{label}的。'


def _go(user, item, button):
    if button in {'no', 'new'}:
        return ''
    options, _, run, _ = HANDLERS[item.payload['kind']]
    found = next((row for row in options(user) if row.pk == item.payload['chosen']), None)
    message = ChatMessage.objects.filter(pk=item.payload['message'], user=user).exclude(file='').first()
    if found is None or message is None:
        raise ValidationError('文件或单据已经不在了，请重新发送。')
    return run(user, message, found)


def _visible(user, item):
    options = HANDLERS[item.payload['kind']][0](user)
    allowed = {f'p:{row.pk}' for row in options}
    return all(key in allowed for key, *_ in item.buttons if key.startswith('p:'))


@register('which', visible=_visible, after=_go, asks={'say': '请回复编号或名称。', 'new': customers.HOW})
def _which(user, item, button, words, key):
    if button == 'no':
        return '好的，没有办理。'
    if button == 'new':
        return customers.propose(user, words, item.payload['message'])
    options, match, _, label = HANDLERS[item.payload['kind']]
    if button == 'say':
        found = match(words, options(user))
        if found is None:
            raise ValidationError(f'没有找到，或对得上几{label}，请再点一次并说清编号。')
        item.payload['chosen'] = found.pk
    else:
        item.payload['chosen'] = int(button[2:])
    return '收到，正在处理。'
