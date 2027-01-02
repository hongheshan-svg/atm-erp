"""供应商报价自动登记：只登记没有任何疑点的，并指出报全的几家里谁最低；定标仍由人做。"""

from django.db import transaction

from apps.core.api import Conflict
from apps.core.permissions import PURCHASERS

from ...models import AutoRule, InboxFile, InboxFolder, Inquiry
from .. import buy_kinds, inbox, inbox_papers, inquiries, mailroom, quote_reading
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
    if not buy_kinds.allowed(setting.actor, target.get('buy_kind')):
        return '', '当前账号不能办理该类别询价'
    inbox.require_current(setting.actor, file)
    read = quote_reading.incoming(setting.actor, inbox._reopen(file), layout=target.get('quote_layout'))
    inbox.require_current(setting.actor, file)
    digest = target.get('quote_digest')
    if (digest and digest != quote_reading.fingerprint(read)) or (not digest and read.by != 'program'):
        return '', '识别结果发生变化或缺少原始识别依据，请重新处理'
    found = quote_reading.read_quote(
        setting.actor, target['inquiry'], {'supplier': target['supplier']}, None, incoming_read=read
    )
    doubts = _doubts(found)
    if doubts:
        return '', '；'.join(doubts[:3])

    def check(user, inquiry, supplier):
        inbox.require_current(setting.actor, file)
        if not buy_kinds.allowed(user, inquiry.kind) or inbox_papers._supplier(found['supplier_read']) != supplier:
            raise Conflict('采购类别或供应商已变化，请人工复核。')
        if file.mailed_from and mailroom._partners(file.mailed_from) != [supplier]:
            raise Conflict('发件邮箱与报价供应商不能唯一对应，请核对。')
        matches = quote_reading.open_inquiries(user, read)
        if len(matches) != 1 or matches[0][0] != inquiry:
            raise Conflict('在询物料已变化或对应多张询价单，请核对。')
        current = quote_reading.read_quote(user, inquiry.pk, {'supplier': supplier.pk}, None, incoming_read=read)
        if current != found:
            raise Conflict('报价依据已变化，请重新核对。')

    with inbox._exclusive(file.folder), transaction.atomic():
        if (
            not AutoRule.objects.select_for_update()
            .filter(pk=setting.pk, enabled=True, actor=setting.actor, since=setting.since)
            .exists()
        ):
            raise Conflict('自动登记设置已变化。')
        InboxFolder.objects.select_for_update().get(pk=file.folder_id, is_active=True)
        InboxFile.objects.select_for_update().get(pk=file.pk)
        inbox.require_current(setting.actor, file)
        result = inquiries.quote(
            setting.actor,
            child_key('quote', file.pk),
            target['inquiry'],
            {
                'supplier': target['supplier'],
                'lead_days': found['lead_days'],
                'note': found['note'],
                'lines': [{'line': row['line'], 'unit_price': row['price']} for row in found['lines']],
            },
            append_check=check,
        )
        added = result.get('added', 0)
        # 补报时以合并后的比价表为准，不使用当前附件缺失的行数。
        inquiry = Inquiry.objects.get(pk=target['inquiry'])
        total = inquiry.lines.count()
        remaining = total - inquiry.quotes.filter(supplier_id=target['supplier']).count()
        missing = f'，还有 {remaining} 行没报' if remaining else ''
        action = f'已登记 {found["supplier_name"]} 的 {added} 行报价' if added else '报价与已登记内容一致，无需重复登记'
        message = f'{action}{missing}。{recommendation(inquiry)}。'
        inbox._conclude(setting.actor, file, InboxFile.Status.DONE, f'{action}{missing}。', target, added=added)
        return message, ''


def run(setting):
    files = inbox._visible(setting.actor).filter(
        folder__is_active=True,
        folder__flow=InboxFolder.Flow.QUOTE,
        status=InboxFile.Status.PENDING,
        created_at__gte=setting.since,
    )
    for file in files.order_by('id'):
        key = f'file:{file.pk}'
        previous = recorded(setting.name, key)
        if not file.summary.get('link') or (previous and (previous.done or previous.updated_at >= file.updated_at)):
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
    about='放进“供应商报价单”目录的文件，供应商和询价单都唯一对得上、写明含税、没有任何疑点的，只补未报行，重复报价不再登记，改价、撤回或条款冲突交给采购确认，并指出报全的几家里谁合计最低。照片和扫描件要人核对。选哪家仍由人定。',
    actor_label='以谁的名义登记',
    roles=frozenset(PURCHASERS),
    run=run,
)
