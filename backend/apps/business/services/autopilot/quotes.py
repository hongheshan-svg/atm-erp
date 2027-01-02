"""供应商报价自动登记：只登记没有任何疑点的，并指出报全的几家里谁最低；定标仍由人做。"""

from apps.core.permissions import PURCHASERS

from ...models import InboxFile, InboxFolder, Inquiry
from .. import inbox, inquiries, quote_reading
from .base import Rule, child_key, note, reason_of, recorded


def recommendation(inquiry):
    found = inquiries.comparison(inquiry)
    complete = [row for row in found['suppliers'] if row['complete']]
    best = next((row for row in complete if row['supplier'] == found['lowest']), None)
    if best is None:
        return '还没有一家报全'
    if len(complete) == 1:
        return f'目前只有 {best["name"]} 报全，合计 {best["total"]} 元'
    return f'{len(complete)} 家报全，{best["name"]} 合计最低，{best["total"]} 元；请结合交期和质量定标'


def _doubts(found):
    doubts = list(found['notices'])
    doubts += [f'{row["label"]}：{"；".join(row["warnings"])}' for row in found['lines'] if row['warnings']]
    doubts += [f'{row["label"]}：没有单价' for row in found['lines'] if not row['price'] and not row['warnings']]
    doubts += [f'{row["label"]}：{row["reason"]}' for row in found['unmatched']]
    if not found['supplier_read']:
        doubts.append('没有读到供应商名称')
    return doubts


def _register(setting, file):
    """返回 (办成的说明, 没办的原因)。"""
    target = file.summary
    if not target.get('inquiry') or not target.get('supplier'):
        return '', '供应商或询价单对不准'
    if not target.get('only'):
        return '', '有几张询价单都对得上'
    found = quote_reading.read_quote(
        setting.actor, target['inquiry'], {'supplier': target['supplier']}, inbox._reopen(file)
    )
    doubts = _doubts(found)
    if doubts:
        return '', '；'.join(doubts[:3])
    inbox.require_current(setting.actor, file)
    inquiries.quote(
        setting.actor,
        child_key('quote', file.pk),
        target['inquiry'],
        {
            'supplier': target['supplier'],
            'lead_days': found['lead_days'],
            'note': found['note'],
            'lines': [{'line': row['line'], 'unit_price': row['price']} for row in found['lines']],
        },
    )
    inbox.process(setting.actor, file.pk, {'post': True})
    missing = f'，还有 {len(found["missing"])} 行没报' if found['missing'] else ''
    return (
        f'已登记 {found["supplier_name"]} 的 {len(found["lines"])} 行报价{missing}。'
        f'{recommendation(Inquiry.objects.get(pk=target["inquiry"]))}。'
    ), ''


def run(setting):
    files = inbox._visible(setting.actor).filter(
        folder__is_active=True,
        folder__flow=InboxFolder.Flow.QUOTE,
        status=InboxFile.Status.PENDING,
        created_at__gte=setting.since,
    )
    for file in files.order_by('id'):
        key = f'file:{file.pk}'
        if recorded(setting.name, key) or not file.summary.get('link'):
            continue
        link = file.summary['link']
        try:
            done, why = _register(setting, file)
        except Exception as exc:
            done, why = '', reason_of(exc)
        note(setting, key, f'报价单 {file.original_name}', done or f'没有自动登记：{why}。', done=bool(done), link=link)


RULE = Rule(
    name='quote',
    label='供应商报价自动登记',
    brief='对得上询价单的报价文件，自动登记并指出谁最低',
    about='放进“供应商报价单”目录的文件，供应商和询价单都唯一对得上、写明含税、没有任何疑点的，直接登记报价，并指出报全的几家里谁合计最低。照片和扫描件要人核对。选哪家仍由人定。',
    actor_label='以谁的名义登记',
    roles=frozenset(PURCHASERS),
    run=run,
)
