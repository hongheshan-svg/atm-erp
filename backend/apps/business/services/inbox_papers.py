"""收件目录里的单据：合同、报价单、对账单、送货单、报销票据。

这些都要对着系统里的一张单据办，有的还涉及价格和签约，所以不自动写入：读出内容、找到对应的单据，给出入口，
由人在原来的页面核对后保存。唯一不用人看的是和系统完全一致的对账单。
"""

from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import urlencode

from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.permissions import ADMIN, ALL_ROLES, PURCHASERS, SALES, WAREHOUSE

from ..models import InboxFolder, Partner
from . import contract_reading, paper_reading, quote_reading, statement_reading
from .buy_kinds import LABELS

Flow = InboxFolder.Flow


def _rule(roles, hint):
    return {'roles': tuple(sorted(roles - ADMIN)), 'hint': f'{hint}。PDF 和照片要先启用 AI 识别'}


PAPERS = {
    Flow.CONTRACT: _rule(SALES, '客户签回的销售合同：找到对应的销售单，核对后签约'),
    Flow.QUOTE: _rule(PURCHASERS, '供应商报价单：找到对应的询价单，核对后登记报价'),
    Flow.STATEMENT: _rule(
        PURCHASERS, '供应商月度对账单：按原 PO 或分单号逐笔核对收退货。启用自动登记后，月末过后按批提交复核'
    ),
    Flow.DELIVERY: _rule(WAREHOUSE, '送货单表格、照片或 PDF：按 PO 找到待收货的采购单，清点后入库'),
    Flow.TICKET: _rule(ALL_ROLES, '自己的发票、车票：填好报销单，核对后提交；仅本人和管理员可见，只有本人能提交报销'),
}


@dataclass
class Found:
    message: str
    link: str
    finished: bool = False
    data: dict = field(default_factory=dict)  # 供自动登记用：对应哪张单据


def _link(path, **query):
    return f'{path}?{urlencode({name: value for name, value in query.items() if value})}'


def _supplier(name):
    rows = Partner.objects.filter(kind__in=['supplier', 'both'], is_active=True)
    found = [partner for partner in rows if name and paper_reading._same_supplier(name, partner.name)]
    return found[0] if len(found) == 1 else None


def _contract(actor, upload):
    found = contract_reading.read_contract(actor, upload)
    ready = [sale for sale in found['sales'] if sale['can_sign']]
    target = f'对应销售单 {ready[0]["code"]}' if len(ready) == 1 else f'有 {len(found["sales"])} 张可能对应的销售单'
    if not found['sales']:
        target = '没有找到对应的销售单'
    total = f'，总价 {found["total"]} 元' if found['total'] else ''
    return Found(f'{found["buyer"] or "没读出买方"} 的合同{total}，{target}', _link('/sales', section='orders'))


def _quote(actor, upload):
    read = quote_reading.incoming(actor, upload)
    if not any(row.get('unit_price') for row in read.rows):
        raise ValidationError({'file': '没有读到单价，请确认这是供应商报价单。'})
    name = read.head.get('supplier', '')
    supplier, inquiries = _supplier(name), quote_reading.open_inquiries(actor, read)
    if not inquiries:
        if read.head.get('inquiry_code'):
            raise ValidationError({'file': '指定询价单不可办理或物料不符，请核对询价单号。'})
        raise ValidationError(
            {'file': f'{name or "这份"}报价单里的物料没有对应的询价单，请先建询价单再点「重新处理」。'}
        )
    inquiry, hits, total = inquiries[0]
    others = f'，另有 {len(inquiries) - 1} 张也对得上' if len(inquiries) > 1 else ''
    who = supplier.name if supplier else f'{name or "没读出供应商"}（请自己选供应商）'
    return Found(
        f'{who} 的报价，对应询价单「{inquiry.title}」（{total} 行里对上 {hits} 行）{others}',
        _link('/purchases', section='inquiries', inquiry=inquiry.pk, supplier=supplier and supplier.pk),
        data={
            'quote_digest': quote_reading.fingerprint(read),
            'quote_layout': read.layout,
            'read_by': read.by,
            'inquiry': inquiry.pk,
            'supplier': supplier and supplier.pk,
            'only': len(inquiries) == 1,
            'buy_kind': inquiry.kind,
        },
    )


def _difference_text(row):
    side = row['theirs'] or row['ours']
    where = ' '.join(filter(None, [side.get('date') or '', side.get('order') or '', side.get('label') or '']))
    return f'{where}：{"；".join(row["details"])}'[:300]


def _statement(actor, upload):
    read = statement_reading.read_file(actor, upload, supplement=True)
    name, month = read.head.get('supplier', ''), statement_reading.month_of(read)
    supplier = _supplier(name)
    link = _link('/purchases', section='monthly', supplier=supplier and supplier.pk, month=month)
    if not supplier or not month:
        lacking = [*([] if supplier else ['供应商']), *([] if month else ['月份'])]
        return Found(f'{name or "供应商"} 的对账单，没有认出{"和".join(lacking)}，请选择后比对', link)
    kind, found, evidence = statement_reading.incoming(actor, supplier.pk, month, upload, read)
    link = _link('/purchases', section='monthly', supplier=supplier.pk, month=month, kind=kind or None)
    label = f'{supplier.name} {month} {LABELS.get(kind, "")}对账单'
    if evidence:
        label += f'（{sum(map(len, evidence["batches"].values()))} 张采购单）'
    data = {
        **evidence,
        'supplier': supplier.pk,
        'month': month,
        'kind': kind,
        'buy_kind': kind,
        'read_by': read.by,
    }
    if (
        found['matched']
        and not found['differences']
        and found['complete']
        and found['difference'] == '0.00'
        and not found['notices']
    ):
        return Found(
            f'{label}和系统完全一致：{found["matched"]} 笔，合计 {found["ours_total"]} 元',
            link,
            True,
            {**data, 'matched': True},
        )
    # 没有任何识别疑点时，差异才可靠到能发给对方。
    if found['differences'] and found['complete'] and not found['notices']:
        data['differences'] = [_difference_text(row) for row in found['differences']]
    problems = [f'{len(found["differences"])} 处不一致'] if found['differences'] else []
    problems += found['notices'][:2]
    return Found(f'{label}：对上 {found["matched"]} 笔，{"；".join(problems) or "请人工核对"}', link, data=data)


def _delivery(actor, upload):
    found = paper_reading.read_delivery(actor, upload)
    codes = '、'.join(row['code'] for row in found['purchases'][:3])
    target = f'对应采购单 {codes}' if codes else '没有找到待收货的采购单'
    return Found(f'{found["supplier"] or "没读出供应商"} 的送货单，{target}', _link('/inventory', section='receipts'))


def _ticket(actor, upload):
    result = paper_reading.read_tickets(actor, upload)
    tickets = result['tickets']
    total = sum((Decimal(ticket['amount'] or 0) for ticket in tickets if not ticket.get('duplicate')), Decimal(0))
    repeated = [ticket['number'] for ticket in tickets if ticket.get('duplicate')]
    warning = f'；{"、".join(repeated)} 以前报过，未重复计入' if repeated else ''
    data = {}
    if result['token'] and paper_reading.read_numbers(actor, [result['token']])['ticket_clean']:
        data = {
            'claim_token': result['token'],
            'claim_owner': actor.pk,
            'categories': sorted({t['category'] for t in tickets}),
            'title': '、'.join(dict.fromkeys(t['content'] for t in tickets if t['content']))[:150],
        }
    return Found(f'{len(tickets)} 张票据，合计 {total:.2f} 元{warning}', _link('/hr', section='claims'), data=data)


READERS = {
    Flow.CONTRACT: _contract,
    Flow.QUOTE: _quote,
    Flow.STATEMENT: _statement,
    Flow.DELIVERY: _delivery,
    Flow.TICKET: _ticket,
}


def read(actor, flow, upload):
    # 表格形式的报价单、对账单程序自己能读，不需要 AI。
    if flow not in {Flow.QUOTE, Flow.STATEMENT, Flow.DELIVERY} and not ai.status()['ready']:
        raise ValidationError({'file': '单据要靠 AI 识别，目前没有启用。请管理员在“设置 → AI 识别”里选择服务商。'})
    return READERS[flow](actor, upload)
