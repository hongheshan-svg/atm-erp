"""总经理审批卡片：付款、签约、放行发货和重要改动。付款、签约和发货批完仍由各自的人去办，改动批完自动生效。"""

from django.utils import timezone

from ...models import BossApproval
from .. import boss_approval
from .items import offer, register

WHY = '请回复不批准的原因。'


def _open(user, item):
    return boss_approval.is_boss(user) and BossApproval.objects.filter(pk=item.payload['id'], status='pending').exists()


@register('payment', waiting=_open, asks={'no': WHY})
def _payment(user, item, button, words, key):
    pk = item.payload['id']
    if button == 'no':
        boss_approval.decide(user, key, pk, 'reject', {'reason': words[:300]})
        return '已回复不批准，原因发给了经办人。'
    boss_approval.decide(user, key, pk, 'approve', {})
    return '已批准，已通知经办人。'


def ready(user, now):
    if not boss_approval.is_boss(user):
        return
    for row in boss_approval.waiting(user)[:30]:
        lines = [
            f'• {line["purchase_code"] or line["title"]}（{line["project"]}）{line["amount"]} 元'
            for line in row['lines']
        ]
        payee_label = '客户' if row['kind'] in boss_approval.DEALS else '收款方'
        facts = [
            *(['注意：这笔钱已经付出去了，现在是补批。'] if row['paid'] else []),
            f'类型：{row["kind_label"]}',
            *([f'{payee_label}：{row["payee"] or "未填"}'] if row['amount'] else []),
            *([f'金额：¥{row["amount"]}'] if row['amount'] else []),
            f'提交人：{row["requested_by"]}',
            f'提交时间：{timezone.localtime(row["requested_at"]):%m-%d %H:%M}',
            *([f'**明细（{len(lines)} 笔）**'] if len(lines) > 2 else []),
            *lines[:12],
            *([f'另有 {len(lines) - 12} 笔，请到系统里看全。'] if len(lines) > 12 else []),
            *([row['detail'][:300]] if row['detail'] else []),
        ]
        offer(
            user,
            'payment',
            f'payment:{row["id"]}',
            f'待批{row["kind_label"]}：{row["amount"] + " 元，" if row["amount"] else ""}{row["title"]}'[:120],
            '\n'.join(facts),
            buttons=[['ok', '批准', 1], ['no', '不批准', 2]],
            payload={'id': row['id']},
            link=boss_approval.LINK,
        )
