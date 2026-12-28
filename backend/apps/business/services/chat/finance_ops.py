"""企业微信财务第二期闭环：登记客户收款、登记项目费用、单笔银行到账认领、未核销流水/汇票与欠款直查。

严格遵守资金安全边界：仅支持收款登记、到账认领与未付费用挂账（超额自动进总经理审批），不在企微新发起对外付款。
"""

import re
import uuid
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.permissions import FINANCE, MONEY_READERS, SALES, has_role, project_allowed

from ...models import AcceptanceBill, BankRecord, Entry
from .. import banking, bills, customer_reconciliation, field_notes, finance
from ..autopilot.base import reason_of
from ..common import ZERO
from .items import offer, register

ASKING = re.compile(r'为什么|为啥|怎么|如何|能不能|可以吗|吗[?？]?$|[?？]$')
BLOCK_WORDS = re.compile(r'撤销|冲销|作废|反审|付款|支付|打款|转出|发工资|改收款账号|请假|出差')

UNMATCHED_BANK_RE = re.compile(r'^(?:查一下|查询|查看|查|看看)?(?:未匹配|未核销|待认领|没对上的?)(?:银行)?流水$')
UNMATCHED_BILL_RE = re.compile(
    r'^(?:查一下|查询|查看|查|看看)?(?:未匹配|未核销|待核销|待处理)(?:承兑|汇票|承兑汇票|票据)$'
)
AR_QUERY_RE = re.compile(
    r'^(?:查一下|查询|查看|查|看看)?(?:逾期应收|客户欠款|应收欠款|未收款|待收款|客户回款)$'
    r'|^(?:查一下|查询|查看|查|看看)?(?P<proj>.+?)(?:的)?(?:回款|收款进度|欠款|还差多少款)$'
)
BANK_CLAIM_RE = re.compile(r'认领.{0,20}(?:到账|流水|入账)|(?:到账|流水).{0,16}认领到')
RECV_PAY_RE = re.compile(
    r'(?:登记|记录|记)?.*?(?:收款|回款)\s*(?:\d|一|二|两|三|四|五|六|七|八|九|十)'
    r'|(?:登记|记录|记)?.*?(?:收到|到账)\s*(?:\d+(?:\.\d+)?)\s*(?:万|万元|元|块)'
)
PROJ_EXP_RE = re.compile(
    r'(?:登记|记录|记)\s*.+?(?:项目)?(?:费用|运费|物流费|调试费|差旅费|安装费|外协费|加工费|杂费)\s*(?:\d)'
    r'|.+?项目.{0,12}(?:运费|物流费|调试费|差旅费|安装费|外协费|加工费|费用)\s*\d'
)

KINDS = ('recvpay', 'projexp', 'bankclaim')


def _once(user, kind, *parts):
    from .talk import _once as make_key

    return make_key(user, kind, *parts)


def _rehearse(fn, *args, **kwargs):
    try:
        with transaction.atomic():
            fn(*args, **kwargs)
            transaction.set_rollback(True)
    except Exception as exc:
        return reason_of(exc)
    return ''


def _parse_amount(words):
    cleaned = words.replace('，', ',').replace(',', '')
    hits = re.findall(r'(\d+(?:\.\d{1,2})?)\s*(万|万元|元|块)?', cleaned)
    for num_str, unit in hits:
        val = Decimal(num_str)
        if unit in {'万', '万元'}:
            val *= Decimal('10000')
        if val > ZERO:
            return val.quantize(Decimal('0.01'))
    return None


def _open_receivables(project):
    entries = list(Entry.objects.filter(project=project, kind='receivable', cancelled=False).order_by('due_date', 'pk'))
    return [(e, finance.balance(e)) for e in entries if finance.balance(e) > ZERO]


# ---- 1. 登记客户收款 ----


def _pending_recvpay(user, item):
    if not has_role(user, FINANCE):
        return False
    entry = Entry.objects.filter(pk=item.payload['entry'], kind='receivable', cancelled=False).first()
    return bool(entry and finance.balance(entry) >= Decimal(item.payload['data']['amount']))


@register('recvpay', waiting=_pending_recvpay)
def _recvpay(user, item, button, words, key):
    if button == 'no':
        return '好的，未登记收款。'
    finance.pay(user, key, item.payload['entry'], item.payload['data'])
    return (
        f'已登记 {item.payload["project_label"]} 收款 ¥{item.payload["data"]["amount"]} '
        f'（节点：{item.payload["entry_title"]}）。'
    )


def request_receive_payment(user, words):
    if not has_role(user, FINANCE):
        return '登记客户收款由财务办理。'
    visible = [p for p in field_notes.all_projects(user) if p.status in {'active', 'delivering', 'warranty', 'closed'}]
    project, _, problem = field_notes._match_project(words, visible)
    if project is None:
        return f'登记收款{problem.replace("请选择", "请说清项目名称或编号")}。'
    amount = _parse_amount(words)
    if not amount:
        return f'请写明 {project.code} {project.name} 本次收款金额（例如“登记 {project.name} 收款 50000 元”）。'
    open_rows = _open_receivables(project)
    if not open_rows:
        return f'{project.code} {project.name} 目前没有待收款节点。'
    entry, bal = next(((e, b) for e, b in open_rows if b >= amount), open_rows[0])
    if amount > bal:
        return f'{project.code} {project.name} 最早未收节点「{entry.title}」余额 ¥{bal:.2f}，本次 ¥{amount:.2f} 超过该节点余额，请分节点登记。'
    today = timezone.localdate()
    day = field_notes.relative_day(words, today, future=False) or today
    ref_match = re.search(r'(?:流水号|单号|回单号|票号)\s*[:：=]?\s*([A-Za-z0-9_-]{4,40})', words)
    if '现金' in words:
        method, ref = 'cash', ''
    elif ref_match:
        method, ref = 'bank', ref_match[1]
    else:
        method, ref = 'other', ''
    data = {
        'amount': f'{amount:.2f}',
        'date': day.isoformat(),
        'method': method,
        'reason': '企业微信登记客户收款',
        **({'reference': ref} if ref else {}),
    }
    err = _rehearse(finance.pay, user, str(uuid.uuid4()), entry.pk, data)
    if err:
        return f'暂不能登记收款：{err}'
    label = f'{project.code} {project.name}'
    facts = [
        f'项目：{label}',
        f'收款节点：{entry.title}（当前未收 ¥{bal:.2f}）',
        f'本次收款：¥{amount:.2f}　日期：{day}',
        f'方式：{"银行转账 " + ref if method == "bank" else "现金" if method == "cash" else "其他（后续可补流水号）"}',
    ]
    offer(
        user,
        'recvpay',
        _once(user, 'recvpay', entry.pk, data),
        f'确认登记收款：{amount:.2f} 元',
        '\n'.join(facts),
        payload={'entry': entry.pk, 'entry_title': entry.title, 'project_label': label, 'data': data},
        link='/finance?section=entries',
        again=True,
    )
    return '收款信息已校验，请核对卡片并点“确认”入账。'


# ---- 2. 登记项目费用 ----


def _pending_projexp(user, item):
    return has_role(user, FINANCE)


@register('projexp', waiting=_pending_projexp)
def _projexp(user, item, button, words, key):
    if button == 'no':
        return '好的，未登记项目费用。'
    finance.expense(user, key, item.payload['data'])
    return (
        f'已登记 {item.payload["project_label"]} 项目费用「{item.payload["data"]["title"]}」'
        f'¥{item.payload["data"]["amount"]}（未付款挂账，实际付款请在财务页办理）。'
    )


def request_project_expense(user, words):
    if not has_role(user, FINANCE):
        return '登记项目费用由财务办理；员工垫付请直接发送发票照片报销。'
    visible = [p for p in field_notes.all_projects(user) if p.status in {'active', 'delivering', 'warranty'}]
    project, _, problem = field_notes._match_project(words, visible)
    if project is None:
        return f'登记项目费用{problem.replace("请选择", "请说清项目名称或编号")}。'
    amount = _parse_amount(words)
    if not amount:
        return f'请写明 {project.code} {project.name} 的费用金额（例如“登记 {project.name} 运费 800 元”）。'
    today = timezone.localdate()
    day = field_notes.relative_day(words, today, future=False) or today
    kind_match = re.search(r'(运费|物流费|调试费|差旅费|安装费|外协费|加工费|杂费|费用)', words)
    title = kind_match[1] if kind_match else '项目费用'
    extra = re.search(r'[，,：:]\s*([^\d，,。]{2,30})$', words)
    if extra:
        title = extra[1].strip()
    data = {
        'project': project.pk,
        'title': title[:150],
        'amount': f'{amount:.2f}',
        'due_date': day.isoformat(),
        'paid': False,
    }
    err = _rehearse(finance.expense, user, str(uuid.uuid4()), data)
    if err:
        return f'暂不能登记项目费用：{err}'
    label = f'{project.code} {project.name}'
    facts = [
        f'项目：{label}',
        f'费用名目：{data["title"]}',
        f'金额：¥{amount:.2f}　日期：{day}',
        '说明：仅登记项目费用应付（不直接发起对外打款），超过总经理限额将自动进入总经理审批。',
    ]
    offer(
        user,
        'projexp',
        _once(user, 'projexp', project.pk, data),
        f'确认项目费用：{amount:.2f} 元',
        '\n'.join(facts),
        payload={'project_label': label, 'data': data},
        link='/finance?section=entries',
        again=True,
    )
    return '项目费用信息已核对，请点卡片“确认”登记。'


# ---- 3. 未核销银行流水 / 承兑汇票查询与单笔到账认领 ----


def unmatched_bank_summary(user):
    if not has_role(user, FINANCE):
        return '银行流水仅对财务开放。'
    qs = banking.with_remaining(BankRecord.objects.filter(void_reason='')).filter(net_remaining__gt=ZERO)
    rows = list(qs.order_by('-date', '-pk')[:8])
    if not rows:
        return '当前没有未核销完的银行流水。'
    lines = [f'**未核销银行流水**（展示最近 {len(rows)} 笔）']
    for r in rows:
        direction = '收入' if r.amount > ZERO else '支出'
        lines.append(
            f'• #{r.pk} {r.date} {direction} ¥{abs(r.amount):.2f}（待核销 ¥{r.net_remaining:.2f}）｜{r.counterparty or "未知户名"}'
        )
    lines.append('收款认领可直接说“把 50000 的到账认领到 A 项目”，或说“把确定的银行流水自动匹配了”。')
    lines.append('[打开银行流水](/finance?section=bank)')
    return '\n'.join(lines)


def unmatched_bill_summary(user):
    if not has_role(user, FINANCE):
        return '承兑汇票台账仅对财务开放。'
    rows = [
        b
        for b in AcceptanceBill.objects.filter(void_reason='').order_by('maturity_date', '-pk')[:40]
        if bills.remaining(b) > ZERO
    ][:8]
    if not rows:
        return '当前没有未核销完的承兑汇票。'
    lines = [f'**未核销承兑汇票**（展示前 {len(rows)} 张）']
    for b in rows:
        rem = bills.remaining(b)
        lines.append(
            f'• {b.bill_no}｜{b.get_direction_display()} ¥{b.amount:.2f}（待核销 ¥{rem:.2f}）｜{b.counterparty or "未填"}｜到期 {b.maturity_date or "未定"}'
        )
    lines.append('可说“自动匹配承兑汇票”或“用 AI 智能对账”。[打开承兑台账](/finance?section=bills)')
    return '\n'.join(lines)


def _pending_bankclaim(user, item):
    if not has_role(user, FINANCE):
        return False
    bank = BankRecord.objects.filter(pk=item.payload['bank'], void_reason='').first()
    entry = Entry.objects.filter(pk=item.payload['data']['entry'], cancelled=False).first()
    amount = Decimal(item.payload['data']['amount'])
    return bool(bank and entry and banking.remaining(bank) >= amount and finance.balance(entry) >= amount)


@register('bankclaim', waiting=_pending_bankclaim)
def _bankclaim(user, item, button, words, key):
    if button == 'no':
        return '好的，未认领该笔银行流水。'
    banking.match(user, key, item.payload['bank'], item.payload['data'], allocate=True)
    return (
        f'已将银行到账 #{item.payload["bank"]} 中的 ¥{item.payload["data"]["amount"]} '
        f'认领至 {item.payload["project_label"]}（{item.payload["entry_title"]}）。'
    )


def request_bank_claim(user, words):
    if not has_role(user, FINANCE):
        return '认领银行到账流水由财务办理。'
    visible = [p for p in field_notes.all_projects(user) if p.status in {'active', 'delivering', 'warranty', 'closed'}]
    project, _, problem = field_notes._match_project(words, visible)
    if project is None:
        return f'认领到账{problem.replace("请选择", "请说清目标项目名称或编号")}。'
    amount = _parse_amount(words)
    qs = banking.with_remaining(BankRecord.objects.filter(void_reason='', amount__gt=ZERO)).filter(
        net_remaining__gt=ZERO
    )
    candidates = list(qs.order_by('-date', '-pk')[:50])
    if amount:
        exact = [r for r in candidates if r.net_remaining == amount or r.amount == amount]
        matched = exact or [r for r in candidates if r.net_remaining >= amount]
    else:
        matched = [r for r in candidates if project.customer_id and project.customer.name in (r.counterparty or '')]
    if not matched:
        return '没有找到可认领的未核销银行到账记录，请先发送“查未匹配银行流水”核对金额。'
    if len(matched) > 1 and project.customer_id:
        narrowed = [r for r in matched if project.customer.name in (r.counterparty or '')]
        if narrowed:
            matched = narrowed
    if len(matched) != 1:
        lines = '\n'.join(
            f'• #{r.pk} {r.date} ¥{r.net_remaining:.2f} {r.counterparty or "未知户名"}' for r in matched[:5]
        )
        return f'匹配到 {len(matched)} 笔待认领到账，请写明具体金额或到银行流水页指定单笔认领：\n{lines}'
    bank = matched[0]
    open_rows = _open_receivables(project)
    if not open_rows:
        return f'{project.code} {project.name} 没有待收款节点可供认领。'
    claim_amount = min(amount or bank.net_remaining, bank.net_remaining)
    entry, bal = next(((e, b) for e, b in open_rows if b >= claim_amount), open_rows[0])
    claim_amount = min(claim_amount, bal)
    data = {'entry': entry.pk, 'amount': f'{claim_amount:.2f}', 'reason': '企业微信单笔到账认领'}
    err = _rehearse(banking.match, user, str(uuid.uuid4()), bank.pk, data, allocate=True)
    if err:
        return f'暂不能认领该笔流水：{err}'
    label = f'{project.code} {project.name}'
    facts = [
        f'银行到账：#{bank.pk} {bank.date}（{bank.counterparty or "未知户名"}）',
        f'流水待认领：¥{bank.net_remaining:.2f}　本次认领：¥{claim_amount:.2f}',
        f'目标项目：{label}',
        f'对应节点：{entry.title}（未收 ¥{bal:.2f}）',
    ]
    offer(
        user,
        'bankclaim',
        _once(user, 'bankclaim', bank.pk, entry.pk, data),
        f'认领银行到账：{claim_amount:.2f} 元',
        '\n'.join(facts),
        payload={'bank': bank.pk, 'entry_title': entry.title, 'project_label': label, 'data': data},
        link='/finance?section=bank',
        again=True,
    )
    return '银行到账认领已核对，请点卡片“确认”入账并核销。'


# ---- 4. 应收欠款与项目回款直查 ----


def ar_summary(user, project_hint=''):
    if not has_role(user, MONEY_READERS | SALES):
        return '应收与回款信息仅对财务、销售与管理岗位开放。'
    params = {}
    title = '客户应收与欠款'
    if project_hint:
        visible = field_notes.all_projects(user)
        project, _, _ = field_notes._match_project(project_hint, visible)
        if project is None:
            return ''
        if not (
            project_allowed(user, project, MONEY_READERS)
            or (has_role(user, SALES) and getattr(project, 'sale', None) and project.sale.manager_id == user.pk)
        ):
            return f'你没有查看 {project.code} {project.name} 回款金额的权限。'
        params['project'] = str(project.pk)
        title = f'{project.code} {project.name} 回款明细'
    else:
        params['only_unsettled'] = 'true'
    board = customer_reconciliation.listing(user, params)
    rows = board.get('results') or []
    totals = board.get('totals') or {}
    if not rows:
        return f'{title}：目前没有未结清应收款项。'
    lines = [
        f'**{title}**（共 {board.get("count", 0)} 份合同｜净应收 ¥{totals.get("receivable_amount", "0.00")}｜已回款 ¥{totals.get("paid_amount", "0.00")}｜待收 **¥{totals.get("balance_amount", "0.00")}**）'
    ]
    for r in rows[:8]:
        due = r.get('due_date') or '待起算'
        lines.append(f'• {r["project_code"]} {r["customer_name"]}｜{r["title"]}｜待收 ¥{r["balance"]}（到期 {due}）')
    if len(rows) > 8:
        lines.append(f'另有 {len(rows) - 8} 条收款节点，可在客户对账页查看或发“导出 客户名 对账单”。')
    lines.append('[打开客户对账](/finance?section=customer-reconciliation)')
    return '\n'.join(lines)


def spoken(user, words):
    cleaned = words.strip('。.!！~ \t\r\n')
    if not cleaned or len(cleaned) > 160 or ASKING.search(cleaned):
        return ''
    if UNMATCHED_BANK_RE.fullmatch(cleaned):
        return unmatched_bank_summary(user)
    if UNMATCHED_BILL_RE.fullmatch(cleaned):
        return unmatched_bill_summary(user)
    if m := AR_QUERY_RE.fullmatch(cleaned):
        proj = (m.groupdict().get('proj') or '').strip()
        res = ar_summary(user, proj)
        if res:
            return res
    if BLOCK_WORDS.search(cleaned):
        return ''
    if BANK_CLAIM_RE.search(cleaned):
        return request_bank_claim(user, cleaned)
    if PROJ_EXP_RE.search(cleaned):
        return request_project_expense(user, cleaned)
    if RECV_PAY_RE.search(cleaned):
        return request_receive_payment(user, cleaned)
    return ''
