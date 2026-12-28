"""企业微信通用多轮槽位追问与确认卡片修正引擎。

1. 槽位追问（slot）：员工说一件事但漏了必填信息（如数量、日期、规格、原因）时，记住上下文逐项追问，
   收齐后直接预演校验并生成标准确认卡片，不用重说整句话；回复“取消/算了”随时终止。
2. 卡片微调（try_revise）：员工在 10 分钟内对刚发出还没点的确认卡片说“数量改成 8”“金额改成 35000”
   “日期改成明天”“库位改成 B-02”等，程序直接重算预演、作废旧卡片并输出更新后的新卡片。
"""

import re
import uuid
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from ...models import ChatItem, Stock
from .. import field_notes, finance, purchase_amend, supply, warehouse_ops
from ..autopilot.base import reason_of
from ..common import ZERO
from .items import OPEN, offer, register

SLOT_HANDLERS = {}
REVISE_WINDOW = timedelta(minutes=10)

REVISE_RE = re.compile(
    r'^(?:把)?(?:(?P<field>数量|个数|台数|金额|收款|费用|单价|价格|日期|交期|到期日|库位|目标库位)\s*)?'
    r'(?:改成|改为|换成|调整为|改到|应该是|错了[，,]?应该是)\s*[:：=]?\s*(?P<value>.+)$'
)


def register_slot(action):
    """登记多轮槽位构建器：fn(user, collected) -> str。"""

    def wrap(fn):
        SLOT_HANDLERS[action] = fn
        return fn

    return wrap


def ask(user, action, collected, missing, prompt, *, title='补充信息', link='/workbench'):
    """创建或更新当前用户的多轮追问状态，下一句回复自动接续。"""
    # 同一用户同时只保留一条活跃追问，避免旧追问串台。
    ChatItem.objects.filter(user=user, kind='slot', status=OPEN).update(
        status=ChatItem.Status.CLOSED, asking='', result='已切换为新的办理对话。', updated_at=timezone.now()
    )
    item = offer(
        user,
        'slot',
        f'slot:{user.pk}:{action}:{uuid.uuid4().hex[:8]}',
        title[:100],
        prompt[:500],
        buttons=[['reply', '回复补充', 1], ['no', '取消办理', 2]],
        payload={'action': action, 'collected': collected, 'missing': missing},
        link=link,
        again=True,
    )
    item.asking = 'reply'
    item.asked_at = timezone.now()
    item.save(update_fields=['asking', 'asked_at', 'updated_at'])
    return prompt


def _slot_waiting(user, item):
    return item.updated_at >= timezone.now() - timedelta(minutes=20)


@register('slot', waiting=_slot_waiting, asks={'reply': '请直接回复要补充的内容，或回复“取消”终止本次办理。'})
def _handle_slot(user, item, button, words, key):
    if button == 'no':
        return '好的，已取消本次办理。'
    action = item.payload.get('action')
    handler = SLOT_HANDLERS.get(action)
    if not handler:
        return '本次对话已过期，请重新说明要办的事。'
    collected = dict(item.payload.get('collected') or {})
    missing = item.payload.get('missing')
    if missing:
        collected[missing] = (words or '').strip()
    return handler(user, collected)


# ---- 对刚发出未点的确认卡片直接口语修正字段 ----


def _rehearse(fn, *args, **kwargs):
    try:
        with transaction.atomic():
            fn(*args, **kwargs)
            transaction.set_rollback(True)
    except Exception as exc:
        return reason_of(exc)
    return ''


def _parse_decimal(text):
    cleaned = text.replace('，', ',').replace(',', '').strip()
    m = re.search(r'(\d+(?:\.\d{1,4})?)\s*(万|万元|元|块|个|件|台|套|根|米|支)?', cleaned)
    if not m:
        return None
    val = Decimal(m[1])
    if m[2] in {'万', '万元'}:
        val *= Decimal('10000')
    return val if val > ZERO else None


def _close_old(item):
    ChatItem.objects.filter(pk=item.pk, status=OPEN, round=item.round).update(
        status=ChatItem.Status.CLOSED,
        result='已按新的说法更新卡片。',
        updated_at=timezone.now(),
    )


def _revise_card(user, item, field_hint, raw_value):
    kind = item.kind
    payload = dict(item.payload or {})
    today = timezone.localdate()

    # 1) 数量修正：bomrevise / textrecv / transfer
    if kind == 'bomrevise' and field_hint in {'', '数量', '个数', '台数'}:
        qty = _parse_decimal(raw_value)
        if not qty:
            return '没有认出新的数量，请说例如“数量改成 6”。'
        data = dict(payload['data'])
        line0 = {**data['lines'][0], 'quantity': str(qty.normalize())}
        data['lines'] = [line0]
        from .. import bom

        err = _rehearse(bom.revise_bom, user, str(uuid.uuid4()), payload['project'], data)
        if err:
            return f'修改后的 BOM 数量校验未通过：{err}'
        _close_old(item)
        new_payload = {**payload, 'data': data, 'qty': str(qty.normalize())}
        offer(
            user,
            'bomrevise',
            f'bomrevise:{payload["project"]}:{line0["item"]}:{qty.normalize():f}:{uuid.uuid4().hex[:6]}',
            f'BOM 变更：{payload["item_name"]} × {qty.normalize():f}',
            f'项目：{payload["project_label"]}\n物料：{payload["item_label"]}\n更新后数量：{qty.normalize():f}',
            payload=new_payload,
            link=item.link,
            again=True,
        )
        return f'已将数量更新为 {qty.normalize():f}，请点新卡片“确认”。'

    if kind == 'textrecv':
        data = dict(payload['data'])
        if field_hint in {'库位', '目标库位'}:
            loc = raw_value.strip()[:20]
            data['location'] = loc
            data['new_location'] = not Stock.objects.filter(location=loc).exists()
        elif field_hint in {'', '数量', '个数', '台数'} and len(data.get('lines') or []) == 1:
            qty = _parse_decimal(raw_value)
            if not qty:
                return '没有认出新的收货数量，请说例如“数量改成 4”。'
            data['lines'] = [{**data['lines'][0], 'quantity': str(qty.normalize())}]
        else:
            return ''
        err = _rehearse(supply.receive, user, str(uuid.uuid4()), payload['id'], data)
        if err:
            return f'修改后的收货信息校验未通过：{err}'
        _close_old(item)
        offer(
            user,
            'textrecv',
            f'textrecv:{payload["id"]}:{uuid.uuid4().hex[:6]}',
            f'确认收货：{payload["code"]}',
            f'采购单：{payload["code"]}\n入库库位：{data["location"]}\n本次收货数量：{data["lines"][0]["quantity"]}',
            payload={**payload, 'data': data},
            link=item.link,
            again=True,
        )
        return '已更新收货确认卡片，请核对后点“确认”。'

    if kind == 'transfer':
        data = dict(payload['data'])
        if field_hint in {'库位', '目标库位'}:
            loc = raw_value.strip()[:20]
            data['target_location'] = loc
            data['new_location'] = not Stock.objects.filter(location=loc).exists()
        elif field_hint in {'', '数量', '个数', '台数'}:
            qty = _parse_decimal(raw_value)
            if not qty:
                return '没有认出新的调拨数量，请说例如“数量改成 3”。'
            data['quantity'] = str(qty.normalize())
        else:
            return ''
        err = _rehearse(warehouse_ops.transfer, user, str(uuid.uuid4()), data)
        if err:
            return f'修改后的库位调拨校验未通过：{err}'
        _close_old(item)
        offer(
            user,
            'transfer',
            f'transfer:{data["stock"]}:{data["target_location"]}:{data["quantity"]}:{uuid.uuid4().hex[:6]}',
            f'确认库位调拨：{payload["item_name"]}',
            f'物料：{payload["item_name"]}\n路径：{payload["from_loc"]} → {data["target_location"]}\n数量：{data["quantity"]}',
            payload={**payload, 'data': data},
            link=item.link,
            again=True,
        )
        return '已更新库位调拨卡片，请点新卡片“确认”。'

    # 2) 金额修正：recvpay / projexp / poamend
    if kind == 'recvpay' and field_hint in {'', '金额', '收款'}:
        amt = _parse_decimal(raw_value)
        if not amt:
            return '没有认出新的收款金额，请说例如“金额改成 40000”。'
        amt = amt.quantize(Decimal('0.01'))
        data = {**payload['data'], 'amount': f'{amt:.2f}'}
        err = _rehearse(finance.pay, user, str(uuid.uuid4()), payload['entry'], data)
        if err:
            return f'修改后的收款金额校验未通过：{err}'
        _close_old(item)
        offer(
            user,
            'recvpay',
            f'recvpay:{payload["entry"]}:{amt:.2f}:{uuid.uuid4().hex[:6]}',
            f'确认登记收款：{amt:.2f} 元',
            f'项目：{payload["project_label"]}\n节点：{payload["entry_title"]}\n更新后收款：¥{amt:.2f}　日期：{data["date"]}',
            payload={**payload, 'data': data},
            link=item.link,
            again=True,
        )
        return f'已将收款金额更新为 ¥{amt:.2f}，请点新卡片“确认”。'

    if kind == 'projexp' and field_hint in {'', '金额', '费用'}:
        amt = _parse_decimal(raw_value)
        if not amt:
            return '没有认出新的费用金额，请说例如“金额改成 1200”。'
        amt = amt.quantize(Decimal('0.01'))
        data = {**payload['data'], 'amount': f'{amt:.2f}'}
        err = _rehearse(finance.expense, user, str(uuid.uuid4()), data)
        if err:
            return f'修改后的费用金额校验未通过：{err}'
        _close_old(item)
        offer(
            user,
            'projexp',
            f'projexp:{data["project"]}:{amt:.2f}:{uuid.uuid4().hex[:6]}',
            f'确认项目费用：{amt:.2f} 元',
            f'项目：{payload["project_label"]}\n名目：{data["title"]}\n更新后金额：¥{amt:.2f}　日期：{data["due_date"]}',
            payload={**payload, 'data': data},
            link=item.link,
            again=True,
        )
        return f'已将项目费用更新为 ¥{amt:.2f}，请点新卡片“确认”。'

    if kind == 'poamend' and field_hint in {'', '单价', '价格', '金额'}:
        price = _parse_decimal(raw_value)
        if not price:
            return '没有认出新的单价，请说例如“单价改成 90”。'
        data = dict(payload['data'])
        data['lines'] = [{**data['lines'][0], 'unit_price': str(price.normalize())}]
        err = _rehearse(purchase_amend.amend, user, str(uuid.uuid4()), payload['purchase'], data)
        if err:
            return f'修改后的单价校验未通过：{err}'
        _close_old(item)
        offer(
            user,
            'poamend',
            f'poamend:{payload["purchase"]}:{price.normalize():f}:{uuid.uuid4().hex[:6]}',
            f'采购改价：{payload["code"]}',
            f'采购单：{payload["code"]}\n物料：{payload["item_name"]}\n新单价：{price.normalize():f} 元\n原因：{data["reason"]}',
            payload={**payload, 'data': data},
            link=item.link,
            again=True,
        )
        return f'已将单价更新为 {price.normalize():f} 元，请点新卡片“确认”。'

    # 3) 日期修正：taskresched / accept
    if kind == 'taskresched' and field_hint in {'', '日期', '交期', '到期日'}:
        new_day = field_notes.relative_day(raw_value, today, future=True)
        if not new_day:
            return '没有认出新的计划日期，请说例如“日期改成 2027-01-20”。'
        data = {**payload['data'], 'due_date': new_day.isoformat()}
        from .. import execution

        err = _rehearse(execution.reschedule_task, user, str(uuid.uuid4()), payload['task'], data)
        if err:
            return f'修改后的计划日期校验未通过：{err}'
        _close_old(item)
        offer(
            user,
            'taskresched',
            f'taskresched:{payload["task"]}:{new_day.isoformat()}:{uuid.uuid4().hex[:6]}',
            f'调整任务日期：{payload["title"]}',
            f'项目：{payload["project_label"]}\n任务：{payload["title"]}\n新计划日期：{new_day}\n原因：{data["reason"]}',
            payload={**payload, 'data': data},
            link=item.link,
            again=True,
        )
        return f'已将任务计划日期更新为 {new_day}，请点新卡片“确认”。'

    return ''


def try_revise(user, words):
    """对最近 10 分钟内本人未点的确认卡片进行字段微调。"""
    cleaned = words.strip('。.!！~ \t\r\n')
    if not cleaned or len(cleaned) > 60:
        return ''
    m = REVISE_RE.fullmatch(cleaned)
    if not m:
        return ''
    field_hint = (m.groupdict().get('field') or '').strip()
    raw_value = (m.groupdict().get('value') or '').strip()
    if not raw_value:
        return ''
    recent = (
        ChatItem.objects.filter(
            user=user,
            status=OPEN,
            updated_at__gte=timezone.now() - REVISE_WINDOW,
            kind__in=['bomrevise', 'textrecv', 'transfer', 'recvpay', 'projexp', 'poamend', 'taskresched'],
        )
        .order_by('-updated_at', '-pk')
        .first()
    )
    if not recent:
        return ''
    return _revise_card(user, recent, field_hint, raw_value)
