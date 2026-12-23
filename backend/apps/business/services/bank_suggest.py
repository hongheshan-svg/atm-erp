"""银行流水自动对到项目：按对方户名、历史认领过的对方账号和金额，给出唯一的认领或核销建议。

只做建议和「标项目」，不自动入账：要动钱的认领、匹配、核销由财务确认后走 banking 里原有的写入路径。
规则：
1. 已登记、尚未匹配银行的同一笔收付款（同账户、同流水号或日期）金额正好相等 → 建议「匹配已有收付款」；
2. 收入：对方是客户，未结清应收中金额正好等于未认领余额的唯一一笔 → 建议「认领到账」；
3. 支出：对方是供应商，已确认付款对账单中剩余额度正好相等的唯一一张，或合计正好相等的一组（见 _settlement）
   → 建议「核销应付」；
4. 支出：对方户名或摘要含社保、公积金、个税关键词（采购与付款管控里可改），金额正好等于唯一一张已发工资表
   该部分（单位加个人）待核销合计 → 建议「核销代缴」；
5. 只对上唯一一个进行中的项目时，只标项目，不给入账建议。
第 2、3、5 条先看摘要：写有该单位的合同号、销售单号、采购单号或项目号时，只在对应单据的款项里找。

每条建议带 sure：只有这一种对法时为真。收件目录只自动处理 sure 的建议，doubt 写明为什么不确定；
财务在银行流水页面逐条确认时不受此限制，doubt 会显示在依据里。
"""

import hashlib
import re
from itertools import combinations

from django.db.models import DecimalField, F, Sum, Value
from django.db.models.functions import Coalesce
from rest_framework.exceptions import APIException, ValidationError

from ..models import BankMatch, BankRecord, Entry, HRPayrollPeriod, Partner, Project, Reconciliation
from . import bank_identity
from .banking import remaining
from .common import audit, identity, text
from .invoice_matching import mentions

OPEN_PROJECTS = {'active', 'delivering', 'warranty'}
# 任意组合只在对账单不多时逐一试：12 张以内最多约四千种，再多既慢，也容易凑巧相等。
COMBINE_LIMIT = 12
SUFFIXES = ('股份有限公司', '有限责任公司', '有限公司', '分公司', '公司')


def normalize(name):
    """户名比对时忽略括号、空格和「有限公司」之类的后缀：「苏州某某（集团）有限公司」≈「苏州某某集团」。"""
    value = re.sub(r'[\s()（）\[\]【】·.,，、\-_]', '', str(name or ''))
    for suffix in SUFFIXES:
        if value.endswith(suffix) and len(value) > len(suffix) + 1:
            value = value[: -len(suffix)]
            break
    return value


class Context:
    """一次请求内共用的往来单位索引和「对方账号 → 往来单位」学习结果。"""

    def __init__(self):
        self._names = None
        self._accounts = None
        self._entries = {}
        self._remittances = None

    def entries(self, partner, incoming):
        # 同一请求或同一批导入里不入账，同一往来单位的未结款项只查一次；入账后须调用 forget()。
        cache_key = (partner.pk, incoming)
        if cache_key not in self._entries:
            self._entries[cache_key] = list(_entries(partner, incoming))
        return self._entries[cache_key]

    def forget(self):
        """入账改变了余额：丢掉缓存的未结款项和代缴余额，下一条按最新数据重新计算。"""
        self._entries = {}
        self._remittances = None

    def remittances(self):
        """已发工资表各代缴部分的待核销金额与识别关键词：[(part, label, words, {period: unmatched})]。"""
        if self._remittances is None:
            from .banking import PAYROLL_PARTS, payroll_unmatched
            from .procurement_rules import rules

            words = rules()['remittance_keywords']
            periods = list(HRPayrollPeriod.objects.filter(status=HRPayrollPeriod.Status.PAID))
            left = payroll_unmatched(periods) if periods else {}
            self._remittances = [
                (
                    part,
                    PAYROLL_PARTS[part][0],
                    words.get(part) or [],
                    {period: left[period.pk][part][2] for period in periods if left[period.pk][part][2] > 0},
                )
                for part in ('social_security', 'housing_fund', 'income_tax')
            ]
        return self._remittances

    def names(self):
        if self._names is None:
            index = {}
            for partner in Partner.objects.filter(is_active=True).only('pk', 'name', 'kind'):
                index.setdefault(normalize(partner.name), []).append(partner)
            self._names = index
        return self._names

    def accounts(self):
        """财务认领或匹配过的银行流水：对方账号 → 往来单位；同一账号对应过多个单位时不用。"""
        if self._accounts is None:
            seen = {}
            rows = (
                BankMatch.objects.filter(payment__isnull=False, reversal_of__isnull=True, reversal__isnull=True)
                .exclude(bank__source__counterparty_account__isnull=True)
                .values_list(
                    'bank__source__counterparty_account',
                    'payment__entry__kind',
                    'payment__entry__project__customer',
                    'payment__entry__purchase__supplier',
                )
                .order_by('-pk')[:5000]
            )
            for account, kind, customer, supplier in rows:
                account = str(account or '').strip()
                partner = customer if kind == 'receivable' else supplier
                if account and partner:
                    seen.setdefault(account, set()).add(partner)
            self._accounts = {account: next(iter(ids)) for account, ids in seen.items() if len(ids) == 1}
        return self._accounts

    def partner(self, bank):
        account = str((bank.source or {}).get('counterparty_account') or '').strip()
        return self.partner_for(bank.counterparty, bank.amount > 0, account)

    def partner_for(self, counterparty, incoming, account=''):
        learned = self.accounts().get(account) if account else None
        if learned:
            partner = Partner.objects.filter(pk=learned).first()
            if partner:
                return partner, f'对方账号曾认领到「{partner.name}」'
        found = self.names().get(normalize(counterparty)) or []
        wanted = {'customer', 'both'} if incoming else {'supplier', 'both'}
        found = [partner for partner in found if partner.kind in wanted]
        if len(found) == 1:
            return found[0], f'对方户名对应{"客户" if incoming else "供应商"}「{found[0].name}」'
        return None, ''


def _label(project):
    return f'{project.code} · {project.name}'


def _entries(partner, incoming):
    queryset = Entry.objects.filter(cancelled=False, project__status__in=OPEN_PROJECTS).annotate(
        net_paid=Coalesce(Sum('payments__amount'), Value(0), output_field=DecimalField(max_digits=18, decimal_places=2))
    )
    if incoming:
        queryset = queryset.filter(kind='receivable', project__customer=partner)
    else:
        queryset = queryset.filter(kind='payable', purchase__supplier=partner)
    return queryset.exclude(amount=F('credit_amount') + F('net_paid')).select_related('project__sale', 'purchase')


def _sale(entry):
    return getattr(entry.project, 'sale', None)


def _order(entry):
    """款项对应的单据：应收为销售单，应付为采购单。"""
    if entry.purchase_id:
        return f' · 采购单 {entry.purchase.code}'
    sale = _sale(entry)
    return f' · 销售单 {sale.code}' if sale else ''


def _named(entries, memo):
    """摘要、备注里写了单号时只看被点名的款项；应付先认采购单号，再认项目号。"""

    def codes(entry):
        if entry.purchase_id:
            return [entry.purchase.code], [entry.project.code]
        sale = _sale(entry)
        return [sale.contract_number, sale.code, entry.project.code] if sale else [entry.project.code], []

    for level in (0, 1):
        found, hits = [], set()
        for entry in entries:
            hit = next((code for code in codes(entry)[level] if code and len(code) >= 4 and mentions(memo, code)), '')
            if hit:
                found.append(entry)
                hits.add(hit)
        if found:
            return found, f'，摘要写有单号 {"、".join(sorted(hits))}'
    return entries, ''


def suggest(bank, ctx=None, *, registered=True):
    """返回一条流水的建议；没有把握时返回 None。registered=False 时不查同笔已登记收付款（只标项目用）。"""
    if bank.void_reason or bank.needs_review:
        return None
    left = remaining(bank)
    if left <= 0:
        return None
    ctx = ctx or Context()
    incoming = bank.amount > 0

    registered = (
        [
            payment
            for payment in bank_identity.unmatched(bank_identity.bank_payments(bank)).select_related(
                'entry__project', 'entry__purchase__supplier'
            )
            if abs(payment.amount) == left
        ]
        if registered
        else []
    )
    if len(registered) == 1 and (not bank.project_id or registered[0].entry.project_id == bank.project_id):
        payment = registered[0]
        purchase = payment.entry.purchase
        return _checked_account(
            bank,
            purchase.supplier if purchase else None,
            {
                'action': 'match',
                'project': payment.entry.project_id,
                'project_label': _label(payment.entry.project),
                'target': payment.pk,
                'label': f'匹配已登记的收付款：{payment.entry.title} · {abs(payment.amount):.2f}',
                'basis': '同一笔银行流水已手工登记收付款，金额一致',
                'exact': True,
                'sure': True,
            },
        )

    if not incoming:
        found = _remittance(bank, left, ctx)
        if found:
            return found

    partner, basis = ctx.partner(bank)
    if partner is None:
        return None
    # 导入流水的说明以「银行导入：文件名第N行；」开头，文件名里的字样不能当成摘要里的单号。
    memo = re.sub(r'^银行导入：.*?第\d+行；', '', bank.reason)
    found = by_partner(ctx, partner, basis, incoming, left, bank.project_id, memo)
    return _checked_account(bank, None if incoming else partner, found)


def _checked_account(bank, supplier, found):
    """付给供应商的钱实际进了哪个账号，要和档案里核实过的账号一致；不一致时只给建议，不自动入账。"""
    if not supplier or not found or not found['action']:
        return found
    paid, filed = (
        re.sub(r'[\s-]', '', str(value or ''))
        for value in ((bank.source or {}).get('counterparty_account'), supplier.bank_account)
    )
    # 档案没填账号，或银行导出时把账号打了星号，都没有可比的内容。
    if paid.isdigit() and filed.isdigit() and paid != filed:
        doubt = f'实际付到尾号 {paid[-4:]} 的账号，「{supplier.name}」档案里是尾号 {filed[-4:]}，请核实是否付错'
        return {**found, 'sure': False, 'doubt': doubt, 'basis': f'{found["basis"]}；注意：{doubt}'}
    return found


def by_partner(ctx, partner, basis, incoming, left, project_id, memo):
    """已知往来单位后找款项：单号 → 金额 → 唯一项目；银行流水和承兑汇票共用。"""
    entries = ctx.entries(partner, incoming)
    if project_id:
        entries = [entry for entry in entries if entry.project_id == project_id]
    entries, named = _named(entries, memo)
    basis += named
    projects = {entry.project_id: entry.project for entry in entries}
    sole = len(projects) == 1

    if incoming:
        exact = [entry for entry in entries if entry.amount - entry.credit_amount - entry.net_paid == left]
        if len(exact) == 1:
            entry = exact[0]
            return {
                'action': 'allocate',
                'project': entry.project_id,
                'project_label': _label(entry.project),
                'target': entry.pk,
                'label': f'认领到 {_label(entry.project)}{_order(entry)} · {entry.title} · 待结 {left:.2f}',
                'basis': f'{basis}，金额与待结金额一致',
                'exact': True,
                'sure': True,
                'sole_project': sole,
            }
    else:
        found = _settlement(entries, left, basis, bool(named))
        if found:
            return {**found, 'exact': True, 'sole_project': sole}

    if sole:
        project = next(iter(projects.values()))
        return {
            'action': '',
            'project': project.pk,
            'project_label': _label(project),
            'target': None,
            'label': f'归属 {_label(project)}（金额未对上具体款项，请人工认领）',
            'basis': basis,
            'exact': False,
            'sure': False,
            'sole_project': sole,
        }
    return None


def _settlement(entries, left, basis, named):
    """一笔付款对到已确认的付款对账单。月结给每张采购单各生成一张对账单，而付款常常一次付清几张。

    先认单张；没有单张相等时认整组（摘要写明的几张单、某个月的全部、全部未付），再认任意组合。
    每一步都要求只有一种对法。单张相等的同时还有一整组也相等，说不清付的是哪个，给建议但不算确定。
    """
    open_statements = []
    for statement in (
        Reconciliation.objects.filter(
            status='confirmed',
            kind__in=['settlement', 'prepayment'],
            entry__in=[entry.pk for entry in entries],
        )
        .select_related('entry__project__sale', 'entry__purchase')
        .prefetch_related('payments')
        .order_by('pk')
    ):
        available = statement.approved_amount - _used(statement)
        if available > 0:
            open_statements.append((statement, available))
    months = {}
    for row in open_statements:
        if row[0].settlement_month:
            months.setdefault(row[0].settlement_month, []).append(row)
    everything = '摘要写明的单据合计' if named else '全部未付对账单合计'
    groups = {}
    for title, rows in [
        *((f'{month} 月结合计', rows) for month, rows in months.items()),
        (everything, open_statements),
    ]:
        if len(rows) > 1 and sum(available for _, available in rows) == left:
            groups.setdefault(frozenset(statement.pk for statement, _ in rows), (title, rows))
    singles = [row for row in open_statements if row[1] == left]

    if len(singles) == 1:
        statement = singles[0][0]
        found = {
            'target': statement.pk,
            'label': f'核销 {_label(statement.entry.project)}{_order(statement.entry)} · {statement.entry.title}（对账单 {statement.code}）',
            'basis': f'{basis}，金额与对账单剩余额度一致',
            'sure': not groups,
        }
        if groups:
            doubt = f'金额同时等于{"、".join(title for title, _ in groups.values())}，请核实付的是哪几张'
            found.update(doubt=doubt, basis=f'{found["basis"]}；注意：{doubt}')
        return {**found, **_batch(singles)}
    if singles or len(groups) > 1:
        return None
    if groups:
        title, rows = next(iter(groups.values()))
    else:
        rows = _only_combination(open_statements, left)
        title = '这几张对账单的合计（只有这一种组合对得上）'
        if not rows:
            return None
    orders = [_order(statement.entry).removeprefix(' · ') or statement.code for statement, _ in rows]
    shown = '、'.join(orders[:5]) + (f' 等 {len(orders)} 张' if len(orders) > 5 else '')
    return {
        'target': None,
        'label': f'核销 {len(rows)} 张对账单合计 {left:.2f}：{shown}',
        'basis': f'{basis}，金额等于{title}',
        'sure': True,
        **_batch(rows),
    }


def _batch(rows):
    """核销明细，以及共同的归属项目；跨项目付款不归到任何一个项目。"""
    projects = {statement.entry.project_id: statement.entry.project for statement, _ in rows}
    project = next(iter(projects.values())) if len(projects) == 1 else None
    return {
        'action': 'batch',
        'project': project.pk if project else None,
        'project_label': _label(project) if project else '多个项目',
        'items': [{'reconciliation': statement.pk, 'amount': str(available)} for statement, available in rows],
    }


def _only_combination(rows, left):
    """合计正好相等的组合只有一种时返回它；没有、不止一种或张数太多都返回空。"""
    rows = [row for row in rows if row[1] < left]
    if len(rows) > COMBINE_LIMIT:
        return None
    found = None
    for size in range(2, len(rows) + 1):
        for chosen in combinations(rows, size):
            if sum(available for _, available in chosen) != left:
                continue
            if found:
                return None
            found = list(chosen)
    return found


def _remittance(bank, left, ctx):
    """社保、公积金、个税代缴：关键词命中且金额正好等于唯一一张工资表该部分待核销合计。"""
    text_ = f'{bank.counterparty} {bank.reason}'
    for part, label, words, periods in ctx.remittances():
        hit = next((word for word in words if word in text_), '')
        if not hit:
            continue
        exact = [period for period, amount in periods.items() if amount == left]
        if len(exact) == 1:
            period = exact[0]
            return {
                'action': 'payroll',
                'project': None,
                'project_label': '',
                'target': period.pk,
                'part': part,
                'label': f'核销 {period.month} 工资表{label}代缴（单位加个人）· {left:.2f}',
                'basis': f'对方户名或摘要含「{hit}」，金额与该月{label}待核销合计一致',
                'exact': True,
                'sure': True,
            }
    return None


def _used(statement):
    from .reconciliation import used

    return used(statement)


def tag_project(user, bank, ctx=None):
    """登记或导入后：建议只对上唯一项目时直接标到该项目上（只打标签，不动钱）。"""
    if bank.project_id:
        return
    found = suggest(bank, ctx, registered=False)
    if found and found['project'] and Project.objects.filter(pk=found['project'], status__in=OPEN_PROJECTS).exists():
        BankRecord.objects.filter(pk=bank.pk, project__isnull=True).update(project_id=found['project'])
        bank.project_id = found['project']
        audit(user, 'bank.auto_project', bank, project=found['project'], basis=found['basis'])


def apply(actor, key, bank, found, reason):
    """按一条建议入账，走 banking 原有的认领、匹配、核销写入；返回产生的银行匹配编号，供整份撤销时逐条冲回。"""
    from . import banking

    left = str(remaining(bank))
    if found['action'] == 'match':
        result = banking.match(actor, key, bank.pk, {'payment': found['target'], 'reason': reason})
    elif found['action'] == 'payroll':
        data = {'payroll_period': found['target'], 'part': found['part'], 'amount': left, 'reason': reason}
        result = banking.match_payroll(actor, key, bank.pk, data)
    elif found['action'] == 'allocate':
        data = {'entry': found['target'], 'amount': left, 'reason': reason}
        result = banking.match(actor, key, bank.pk, data, allocate=True)
    else:
        result = banking.batch_match(actor, key, bank.pk, {'items': found['items'], 'reason': reason})
        return result['matches']
    return [result['id']]


def confirm(actor, key, data):
    """财务确认建议：逐条按服务端重新计算的建议，走原有认领、匹配、核销写入；各条互不影响。"""
    if not isinstance(data, dict) or set(data) - {'ids', 'reason'}:
        raise ValidationError('请提交要确认的银行流水和说明。')
    ids = data.get('ids')
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
        raise ValidationError({'ids': '请选择 1 至 200 条银行流水。'})
    ids = [identity(value, 'bank') for value in ids]
    reason = text(data, 'reason', default='') or '确认系统匹配建议'
    ctx = Context()
    done, failed = [], []
    for bank_id in dict.fromkeys(ids):
        bank = BankRecord.objects.filter(pk=bank_id).first()
        if bank is None:
            failed.append({'id': bank_id, 'reason': '银行流水不存在。'})
            continue
        found = suggest(BankRecord.objects.get(pk=bank_id), ctx)
        if not found or not found['action']:
            failed.append({'id': bank_id, 'reason': '已没有可直接确认的建议，请刷新后人工处理。'})
            continue
        inner = hashlib.sha256(f'{key}:{bank_id}'.encode()).hexdigest()
        try:
            apply(actor, f'suggest:{inner}', bank, found, reason)
            ctx.forget()
            done.append({'id': bank_id, 'label': found['label']})
        except APIException as exc:  # 每条独立报告原因（校验、冲突、权限），其余照常确认
            detail = exc.detail
            failed.append({'id': bank_id, 'reason': message(detail)})
    return {'count': len(done), 'done': done, 'failed': failed}


def message(detail):
    if isinstance(detail, dict):
        return '；'.join(message(value) for value in detail.values())
    if isinstance(detail, list):
        return '；'.join(message(value) for value in detail)
    return str(detail)


def with_suggestions(queryset):
    """「有匹配建议」筛选：只在待认领的流水里逐条计算（待认领队列通常不长）。"""
    ctx = Context()
    open_rows = queryset.filter(void_reason='', needs_review=False, net_remaining__gt=0)
    keep = [bank.pk for bank in open_rows if suggest(bank, ctx)]
    return queryset.filter(pk__in=keep)
