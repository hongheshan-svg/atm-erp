"""“全部批准”：把等我批的日常单据列成一张卡片，点一下逐单批准。

规则同工作台的批量审批：要写原因的、需要先看提醒的不带上；只批卡片上列出的那一版。
"""

import re

from apps.core.permissions import has_role

from .. import batch_approval
from .items import offer, register, tidy

SPOKEN = re.compile(
    r'(?:全部|全都|所有|都|一起|一次)[^，。；]{0,8}(?:批准|批了|批掉|审批通过)|批准[^，。；]{0,4}(?:全部|所有)'
    r'|^(?:全部|全都|都)(?:同意|通过)[。！]?$'
)
NOT = re.compile(r'客户|不同意|不批|驳回|怎么|如何|能不能|[?？]')
MOST = 30


def spoken(user, words):
    return request(user) if SPOKEN.search(words) and not NOT.search(words) else ''


def _ready(user):
    rows = batch_approval.listed(user)['results']
    return [row for row in rows if not row['blocked'] and not row['warnings']], rows


def request(user):
    from .talk import _once

    if not has_role(user, batch_approval.APPROVERS):
        return '没有等你批的采购、报销和付款。'
    ready, rows = _ready(user)
    if not ready:
        return (
            f'有 {len(rows)} 张要逐张看过再批，请到工作台“等我审批的单据”办理。' if rows else '现在没有等你批的单据。'
        )
    chosen, total = ready[:MOST], sum(float(row['amount']) for row in ready[:MOST])
    lines = [
        f'{number}. {row["type_label"]} {row["amount"]} 元　{row["title"]}　{row["applicant"]}'
        + (f'（{row["note"]}）' if row['note'] else '')
        for number, row in enumerate(chosen, 1)
    ]
    left = len(rows) - len(chosen)
    items = [{name: row[name] for name in ('type', 'id', 'version')} for row in chosen]
    offer(
        user,
        'batch',
        _once(user, 'batch', items),
        f'一起批准 {len(chosen)} 张，合计 {total:,.2f} 元',
        '\n'.join(
            [*lines, *([f'另有 {left} 张没有列入：要写原因、要看提醒或一次放不下，请到工作台逐张看。'] if left else [])]
        ),
        buttons=[['ok', f'批准这 {len(chosen)} 张', 1], ['no', '先不批', 2]],
        payload={'items': items},
        link='/workbench',
        again=True,
    )
    return '请核对下面这张清单，点一下才会批准。请假、工时等另有各自的卡片。'


def _pending(user, item):
    if not has_role(user, batch_approval.APPROVERS):
        return False
    ready, _ = _ready(user)
    current = {(r['type'], r['id'], r['version']) for r in ready}
    return all((r['type'], r['id'], r['version']) in current for r in item.payload['items'])


@register('batch', waiting=_pending)
def _batch(user, item, button, words, key):
    if button == 'no':
        return '好的，一张都没有批。'
    result = batch_approval.approve(user, key, {'items': item.payload['items']})
    # 这几张单各自的待批卡片马上收起，不留着等人再点。
    tidy(user)
    text = f'已批准 {result["approved"]} 张。'
    failed = [row['message'] for row in result['results'] if not row['ok']]
    if failed:
        # 变更后的单据仍待本人审批时，按最新金额重建待办。
        from . import watch

        watch._purchases(user, None)
    return text + (f'{len(failed)} 张没有批成：{"；".join(dict.fromkeys(failed))}'[:400] if failed else '')
