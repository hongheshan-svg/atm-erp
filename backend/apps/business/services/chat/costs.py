"""疑似变更的采购：从备注和原因里认出来、还没归类的，发给下单的采购点一下确认。只改归类，不动金额。"""

from django.core.cache import cache

from apps.core.permissions import PURCHASERS, has_role

from ...models import Project, PurchaseLine, PurchaseOrder
from .. import buy_kinds, cost_reasons
from ..autopilot.base import child_key
from .items import offer, register

CHECK_EVERY = 30 * 60
SHOWN = 20


def ready(user, now):
    if now.weekday() > 4 or not 8 <= now.hour < 20 or not has_role(user, PURCHASERS):
        return
    if not cache.add(f'chat:costs:{user.pk}', 1, CHECK_EVERY):
        return
    mine = PurchaseOrder.objects.filter(
        created_by=user, status__in=['approved', 'partial', 'received'], lines__cost_reason=''
    )
    for project in Project.objects.filter(
        pk__in=mine.values('project'), is_stock_pool=False, status__in=['active', 'delivering']
    ).order_by('pk'):
        if not cost_reasons.can_mark(user, project):
            continue
        codes = set(mine.filter(project=project).values_list('code', flat=True))
        rows = [row for row in cost_reasons.form(user, project, {})['lines'] if row['purchase_code'] in codes]
        rows = rows[:SHOWN]
        if not rows:
            continue
        offer(
            user,
            'costs',
            f'costs:{project.pk}:{child_key(*[(row["id"], row["cost_reason"]) for row in rows])[:12]}',
            f'这 {len(rows)} 行采购的变更原因对不对：{project.name}',
            '\n'.join(
                [
                    f'项目：{project.code} {project.name}',
                    *(
                        f'• {row["purchase_code"]} {row["item"]} × {float(row["quantity"]):g} → '
                        f'{cost_reasons.LABELS[row["cost_reason"]]}（写着“{row["remark"][:40]}”）'
                        for row in rows
                    ),
                    '只影响成本怎么分，不动数量、金额和应付。有的对有的不对，请到系统里逐行改。',
                ]
            ),
            buttons=[['ok', '都对，按这个', 1], ['normal', '都是采购物料', 2], ['no', '先不改', 2]],
            payload={'project': project.pk, 'lines': [[row['id'], row['cost_reason']] for row in rows]},
            link=f'/projects/{project.pk}?tab=cost',
        )


def _unmarked(user, item):
    lines = [pk for pk, _ in item.payload['lines']]
    project = Project.objects.filter(pk=item.payload['project']).first()
    if not project or not has_role(user, PURCHASERS) or not cost_reasons.can_mark(user, project):
        return False
    rows = PurchaseLine.objects.filter(
        pk__in=lines, cost_reason='', purchase__created_by=user, purchase__project=project
    )
    return buy_kinds.scope(user, rows, 'purchase__').count() == len(lines)


@register('costs', waiting=_unmarked)
def _costs(user, item, button, words, key):
    if button == 'no':
        return '好的，先不改；可以到项目成本页里确认。'
    lines = [
        {'id': pk, 'cost_reason': found if button == 'ok' else 'normal', 'before': ''}
        for pk, found in item.payload['lines']
    ]
    result = cost_reasons.mark(user, key, item.payload['project'], {'lines': lines, 'reason': '企业微信确认归类'})
    return f'已归类 {result["count"]} 行。'
