"""登记新客户：销售说一句名称、联系人和电话，核对后建档；带着技术要求来的，建好接着读文件。"""

import re
import unicodedata

from rest_framework.exceptions import ValidationError

from apps.core.permissions import CUSTOMER_WRITERS, has_role

from ...models import ChatMessage, Partner, SalesOrder
from .. import masterdata
from ..masterdata import comparison_key
from .items import offer, register

HOW = '请回复客户全称，可以带上设备名称、联系人和电话，用逗号隔开，例如“某某精机有限公司，涂胶机，联系人王工 13800000000”。'
VERB = r'(?:登记|新增|新建|添加)(?:一个|一家)?'
# “添加客户反馈”这类话不算：要么说“新客户”，要么后面有冒号或逗号。
SPOKEN = re.compile(
    rf'(?:帮我|请)?\s*(?:{VERB}新客户\s*[:：,，]?|{VERB}客户\s*[:：,，]|新客户\s*[:：,，])\s*(.+)', re.S
)
PHONE = re.compile(r'(?<!\d)(1\d{10}|0\d{2,3}-?\d{7,8})(?!\d)')
SUFFIX = r'(?:股份)?(?:有限)?(?:责任)?公司$'


def _parse(words):
    """第一段是客户名称；带电话或写了“联系人”的是联系人，剩下的是设备名称。"""
    parts = [part.strip() for part in re.split(r'[,;\n，；。]', unicodedata.normalize('NFKC', words)) if part.strip()]
    name = re.sub(r'^(?:新?客户|名称|叫)\s*[:是]?\s*', '', parts[0]) if parts else ''
    contact = phone = device = ''
    for part in parts[1:]:
        found = PHONE.search(part)
        said = re.sub(r'联系人|联系电话|电话|手机|[:]', ' ', PHONE.sub(' ', part)).strip()
        if found:
            phone, contact = phone or found[1], contact or said
        elif part.startswith('联系人'):
            contact = contact or said
        else:
            device = device or re.sub(r'^设备\s*[:是]?\s*', '', part)
    if len(comparison_key(name)) < 2 or len(name) > 150 or PHONE.search(name):
        raise ValidationError(f'没有认出客户名称。{HOW}')
    return {'name': name, 'contact': contact[:80], 'phone': phone}, device[:150]


def _alike(name):
    """名称一样的，和去掉“有限公司”以后互相包含的。"""
    wanted = comparison_key(name)
    short = re.sub(SUFFIX, '', wanted)
    same, near = [], []
    for row in Partner.objects.all():
        key = comparison_key(row.name)
        core = re.sub(SUFFIX, '', key)
        if key == wanted:
            same.append(row)
        elif min(len(core), len(short)) >= 2 and (core in short or short in core):
            near.append(row)
    return same, near


def propose(user, words, message_id=None):
    if not has_role(user, CUSTOMER_WRITERS):
        return '登记客户由销售或项目经理办理。'
    customer, device = _parse(words)
    same, near = _alike(customer['name'])
    if same:
        row = same[0]
        if not row.is_active:
            raise ValidationError(f'{row.name} 已停用，要用请先在系统里启用。')
        if row.kind == 'supplier':
            raise ValidationError(f'{row.name} 已登记为供应商，请采购把类型改成“客户及供应商”。')
        if message_id is None:
            return f'{row.name} 已经登记过，编码 {row.code}，不用再建。'
    title = f'用已有客户：{same[0].name}' if same else f'新建客户：{customer["name"]}'
    facts = [f'客户名称：{same[0].name if same else customer["name"]}']
    if not same:
        facts += [f'联系人：{customer["contact"] or "没有说"}　电话：{customer["phone"] or "没有说"}']
        facts += [f'注意：已有名称相近的 {row.code} {row.name}，请确认不是同一家' for row in near[:5]]
    if message_id:
        facts.append(f'设备：{device or "没有说，先叫“新设备”"}')
    offer(
        user,
        'customer',
        f'customer:{message_id or comparison_key(customer["name"])[:60]}',
        title,
        '\n'.join(facts),
        payload={
            'data': {**customer, 'kind': 'customer'},
            'customer': same[0].pk if same else None,
            'device': device,
            'message': message_id,
        },
        link='/masterdata',
        again=True,
    )
    return '请核对客户资料，点“确认”。'


def _next(user, item, button):
    """带着技术要求来的，接着读文件、准备新建销售单。"""
    from .quotes import _read

    if button != 'ok' or not item.payload['message']:
        return ''
    message = ChatMessage.objects.filter(pk=item.payload['message'], user=user).exclude(file='').first()
    if message is None:
        raise ValidationError('文件已经不在了，请重新发送。')
    customer = Partner.objects.get(pk=item.payload['customer'])
    name = item.payload['device'] or f'{customer.name}新设备'
    return _read(user, message, SalesOrder(name=name[:150], customer=customer, manager=user, status='draft'))


@register('customer', after=_next, visible=lambda user, item: has_role(user, CUSTOMER_WRITERS))
def _customer(user, item, button, words, key):
    if button == 'no':
        return '好的，没有登记。'
    if item.payload['customer']:
        return '好的，用已有的客户。'
    if _alike(item.payload['data']['name'])[0]:
        raise ValidationError('这个客户刚刚有人登记过，请重新说一次。')
    result = masterdata.masterdata(user, key, Partner, item.payload['data'])
    item.payload['customer'] = result['id']
    return f'已登记客户 {item.payload["data"]["name"]}，编码 {Partner.objects.get(pk=result["id"]).code}。'
