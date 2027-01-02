"""供应商月度对账：收件目录里和系统逐笔一致的对账单，登记“已对账”，供应商再按确认的金额开票；不一致的发信请对方核对。

比对只在读文件时做一次，这里登记前再确认收退货没有变过。财务确认和付款仍由人办。
"""

from django.db import transaction
from django.utils import timezone

from apps.core.permissions import BUSINESS_PURCHASE_MANAGER, PURCHASE_ROLES, has_role

from ...models import InboxFile, InboxFolder, Partner
from .. import inbox, monthly
from .base import Rule, child_key, note, reason_of, recorded, sweep
from .post import letter, working_hours

LISTED = 20


def _open_kinds(setting, file, supplier, month):
    """这份对账单还有哪几类没对：没写明类别的，按本月实际有往来的类别算。"""
    kind = file.summary.get('kind')
    kinds = [kind] if kind else monthly.kinds_present(setting.actor, supplier.pk, month) or ['standard']
    done = set(monthly.live_statements(month).filter(supplier_id=supplier.pk).values_list('kind', flat=True))
    return [] if '' in done else [value for value in kinds if value not in done]


def _check(setting, file, supplier, month, kinds):
    """返回没有登记的原因；登记好返回空串。"""
    if month >= f'{timezone.localdate():%Y-%m}':
        return '这个月还没结束，月底后再登记'
    if monthly.receipts_hash(setting.actor, supplier.pk, month, file.summary.get('kind') or '') != file.summary.get(
        'receipts'
    ):
        return '比对以后收退货有变动，请到收件目录重新处理这份对账单'
    for kind in kinds:
        totals = monthly.supplier_totals(monthly.purchase_facts(month, supplier.pk, kind).values()).get(supplier.pk)
        if totals is None:
            return '本月没有可核对的往来'
        monthly.check(
            setting.actor,
            child_key('statement', file.pk, kind),
            {
                'supplier': supplier.pk,
                'month': month,
                'kind': kind,
                'expected_snapshot': monthly.check_hash(totals),
                'reason': f'自动对账：对账单与系统逐笔一致（{file.original_name[:100]}）',
            },
        )
    return ''


def _ask(setting, file, supplier, month, link):
    """对账单和系统不一致：把差异列给对方。照片、有疑点的不发，免得把识别错误当成差异。"""
    rows = file.summary['differences']
    body = '\n'.join(
        [
            f'{supplier.contact or supplier.name}您好，贵司 {month} 的对账单与我方记录有 {len(rows)} 处不一致，请核对：',
            *(f'{n}. {text}' for n, text in enumerate(rows[:LISTED], 1)),
            *([f'另有 {len(rows) - LISTED} 处，核对时请一并检查。'] if len(rows) > LISTED else []),
            '核对后请重新发一份对账单（Excel），或回复说明，谢谢！',
        ]
    )
    letter(
        setting,
        f'diff:{file.pk}',
        supplier,
        title=f'{supplier.name} {month} 对账单有 {len(rows)} 处不一致',
        subject=f'{month} 对账单请核对',
        body=body,
        link=link,
    )


def run(setting):
    files = (
        inbox._visible(setting.actor)
        .filter(
            folder__is_active=True,
            folder__flow=InboxFolder.Flow.STATEMENT,
            status__in=[InboxFile.Status.PENDING, InboxFile.Status.DONE],
            created_at__gte=setting.since,
            summary__has_key='supplier',
        )
        .order_by('id')
    )
    keys = []
    for file in files:
        inbox.require_current(setting.actor, file)
        supplier = Partner.objects.filter(pk=file.summary['supplier']).first()
        month = file.summary['month']
        if supplier is None or not month:
            continue
        kind = file.summary.get('kind') or ''
        link = f'/purchases?section=monthly&supplier={supplier.pk}&month={month}'
        key = f'statement:{supplier.pk}:{month}'
        if kind:
            link += f'&kind={kind}'
        if kind == 'custom':
            key += ':custom'
        kinds = _open_kinds(setting, file, supplier, month)
        # 人已经对过账，或自动登记后又被撤销的，不再自动办。
        done = recorded(setting.name, key)
        if not kinds or (done and done.done):
            continue
        if file.summary.get('matched'):
            title = f'{supplier.name} {month} 对账'
            try:
                with transaction.atomic():
                    why = _check(setting, file, supplier, month, kinds)
            except Exception as exc:
                why = reason_of(exc)
            keys.append(key)
            ok_text = (
                '对账单与系统逐笔一致，已登记“已对账”并完成采购经理复核，供应商可以按这个金额开票。'
                if has_role(setting.actor, BUSINESS_PURCHASE_MANAGER)
                else '对账单与系统逐笔一致，已提交采购经理复核；复核通过后流转至财务确认。'
            )
            note(
                setting,
                key,
                title,
                f'没有自动登记：{why}。' if why else ok_text,
                done=not why,
                link=link,
            )
        elif file.summary.get('differences'):
            keys.append(f'diff:{file.pk}')
            if working_hours():
                _ask(setting, file, supplier, month, link)
    sweep(setting, keys)


RULE = Rule(
    name='statement',
    label='供应商对账自动登记',
    brief='对账单和收退货逐笔一致的，自动登记“已对账”',
    about='放进“供应商对账单”目录的文件，和系统的收退货逐笔一致的，月份结束后自动登记“已对账”，不用等发票；供应商再按确认的金额开票。不一致的发邮件请供应商核对。照片、扫描件和没写含税的留给人。只核对当月收退货，不核对对方写的期末欠款；财务确认和付款仍由人办。',
    actor_label='以谁的名义对账',
    roles=frozenset(PURCHASE_ROLES),
    run=run,
)
