"""银行流水自动对到项目：按对方户名、历史认领过的对方账号和金额，给出唯一的认领或核销建议。

规则：
1. 已登记、尚未匹配银行的同一笔收付款（同账户、同流水号或日期）金额正好相等 → 建议「匹配已有收付款」；
2. 内部账户互转：未指定项目、对方账号为本公司另一启用账户（或对方户名为本公司），且 2 天内存在唯一反向等额未匹配流水
   → 建议「内部账户互转核销」；
3. 支出：对方户名或摘要含社保、公积金、个税关键词（采购与付款管控里可改）或工资代发关键词，金额正好等于唯一一张
   已发工资表对应部分待核销余额 → 建议「核销工资 / 代缴」；
4. 收入：对方是客户，未结清应收中金额正好等于待认领余额的唯一一笔，或同一项目全部未结应收合计正好相等（>=2 笔）
   → 建议「认领到账」或「汇总认领多笔应收」；
5. 支出：对方是供应商，已确认付款对账单中剩余额度正好相等的唯一一张，或合计正好相等的一组（见 _settlement）
   → 建议「核销应付」；
6. 支出：未指定项目、匹配不到往来单位款项时，金额正好等于唯一一条未核销公司费用且收款方或标题吻合 → 建议「核销公司费用」；
7. 未指定项目、非往来单位且摘要/户名明确为银行手续费或存款结息 → 建议「非经营往来核销」；
8. 只对上唯一一个进行中的项目时，只标项目，不给入账建议。
第 4、5、8 条先看摘要：写有该单位的合同号、销售单号、采购单号或项目号时，只在对应单据的款项里找。

每条建议带 sure：只有这一种对法且无风险疑点时为真。自动匹配（收件目录、财务助手、一键自动匹配）只执行 sure=True 的建议，
doubt 写明为什么不确定；财务在银行流水页面逐条确认时不受此限制，doubt 会显示在依据里。
"""

import hashlib
import json
import re
from collections import defaultdict
from itertools import combinations

from django.db import transaction
from django.db.models import DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce
from rest_framework.exceptions import APIException, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import Company
from apps.core.permissions import FINANCE, require_role

from ..models import (
    BankAccount,
    BankMatch,
    BankOffset,
    BankRecord,
    BillMatch,
    CompanyExpense,
    Entry,
    HRPayrollPeriod,
    InboxEntry,
    Partner,
    Payment,
    Project,
    Reconciliation,
)
from . import bank_identity
from .banking import remaining, with_remaining
from .common import audit, identity, text
from .invoice_matching import mentions

OPEN_PROJECTS = {'active', 'delivering', 'warranty'}
# 任意组合只在对账单不多时逐一试：12 张以内最多约四千种，再多既慢，也容易凑巧相等。
COMBINE_LIMIT = 12
SUFFIXES = ('股份有限公司', '有限责任公司', '有限公司', '分公司', '公司')
SALARY_WORDS = ('工资', '薪资', '代发', '薪酬', '奖金')
BANK_FEE_WORDS = (
    '手续费',
    '工本费',
    '账户管理费',
    '年费',
    '回单箱',
    '短信费',
    '网银服务费',
    '转账费',
    '对公账户维护费',
)
BANK_FEE_EXCLUDES = ('贷款', '利息', '社保', '公积金', '税', '工资', '薪资', '备用金', '借款', '还款')
INTEREST_WORDS = ('结息', '利息收入', '活期利息', '存款利息', '季度结息')
INTEREST_EXCLUDES = ('贷款', '融资', '贴现', '借款', '还款', '备用金')
GENERIC_COUNTERPARTY_WORDS = ('银行', '税务', '社保', '公积金', '工资', '薪资', '代发', '待核实')
AUTO_LIMIT = 200


def normalize(name):
    """户名比对时忽略括号、空格和「有限公司」之类的后缀：「苏州某某（集团）有限公司」≈「苏州某某集团」。"""
    value = re.sub(r'[\s()（）\[\]【】·.,，、\-_]', '', str(name or ''))
    for suffix in SUFFIXES:
        if value.endswith(suffix) and len(value) > len(suffix) + 1:
            value = value[: -len(suffix)]
            break
    return value


def _memo(bank):
    """去掉银行导入前缀，避免文件名里的词误触发摘要或关键词识别。"""
    return re.sub(r'^银行导入：.*?第\d+行；', '', bank.reason or '')


def _digits(value):
    return re.sub(r'[\s-]', '', str(value or ''))


def by_hand():
    """人处理过或有疑点的流水不自动入账：解除过匹配/互转、整份撤销、标为不用处理、识别时要人核对的。"""
    reversed_offsets = BankOffset.objects.filter(reversal_of__isnull=False)
    return (
        Q(pk__in=BankMatch.objects.filter(reversal_of__isnull=False, bank__isnull=False).values('bank'))
        | Q(pk__in=reversed_offsets.values('source'))
        | Q(pk__in=reversed_offsets.values('returned'))
        | Q(
            pk__in=InboxEntry.objects.filter(bank__isnull=False)
            .filter(
                Q(state=InboxEntry.State.HELD)
                | ~Q(dismissed='')
                | Q(file__summary__review=True)
                | ~Q(file__mailed_from='')
                | Q(file__folder__auto_post=False)
                | Q(file__folder__is_active=False)
            )
            .values('bank')
        )
    )


class Context:
    """一次请求内共用的往来单位索引、本公司账户与「对方账号 → 往来单位」学习结果。"""

    def __init__(self):
        self._registered = {}
        self._names = None
        self._accounts = None
        self._learned_names = None
        self._entries = {}
        self._remittances = None
        self._own_accounts = None
        self._open_banks = None
        self._company_expenses = None

    def prepare_payments(self, banks):
        """巡检窗口一次取回已登记款项，保留银行别名、日期、方向及撤销过滤。"""
        from .banking import cash_amount

        index = defaultdict(list)
        for bank in banks:
            for ref in bank_identity.references(bank):
                index[bank.account, ref, bank.amount > 0].append(bank)
        self._registered = {bank.pk: [] for bank in banks}
        payments = Payment.objects.filter(
            account__in={key[0] for key in index},
            reference__in={key[1] for key in index},
            reversal_of__isnull=True,
            reversal__isnull=True,
        )
        for payment in bank_identity.unmatched(payments).select_related(
            'entry__project', 'entry__purchase__supplier', 'reconciliation'
        ):
            for bank in index.get((payment.account, payment.reference, cash_amount(payment) > 0), ()):
                if bank_identity.reference_matches(bank, payment.reference, payment.date):
                    self._registered[bank.pk].append(payment)

    def registered(self, bank):
        if bank.pk in self._registered:
            return self._registered[bank.pk]
        return list(
            bank_identity.unmatched(bank_identity.bank_payments(bank)).select_related(
                'entry__project', 'entry__purchase__supplier', 'reconciliation'
            )
        )

    def entries(self, partner, incoming):
        # 同一请求或同一批导入里不入账，同一往来单位的未结款项只查一次；入账后须调用 forget()。
        cache_key = (partner.pk, incoming)
        if cache_key not in self._entries:
            self._entries[cache_key] = list(_entries(partner, incoming))
        return self._entries[cache_key]

    def forget(self):
        """入账改变了余额：丢掉缓存的未结款项、代缴、开放流水和公司费用余额，下一条按最新数据重新计算。"""
        self._registered = {}
        self._entries = {}
        self._remittances = None
        self._open_banks = None
        self._company_expenses = None

    def own_accounts(self):
        """本公司启用银行账户（纯数字账号 → 账号）与规范化公司名称。"""
        if self._own_accounts is None:
            accounts = {}
            for acc in BankAccount.objects.filter(is_active=True).values_list('account', flat=True):
                digits = _digits(acc)
                if digits:
                    accounts[digits] = acc
            profile = Company.objects.order_by('pk').values_list('name', flat=True).first() or ''
            self._own_accounts = (accounts, normalize(profile))
        return self._own_accounts

    def open_banks(self):
        """未指定项目且待匹配的银行流水（供内部账户互转配对）。"""
        if self._open_banks is None:
            self._open_banks = list(
                with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False, project__isnull=True))
                .filter(net_remaining__gt=0)
                .order_by('date', 'pk')
            )
        return self._open_banks

    def company_expenses(self):
        """有效且尚有未核销余额的公司级运营费用：[(expense, unmatched)]。"""
        if self._company_expenses is None:
            rows = (
                CompanyExpense.objects.filter(cancelled=False)
                .annotate(
                    matched=Coalesce(
                        Sum('bank_matches__amount'),
                        Value(0),
                        output_field=DecimalField(max_digits=18, decimal_places=2),
                    )
                )
                .order_by('-date', '-pk')
            )
            self._company_expenses = [(exp, exp.amount - exp.matched) for exp in rows if exp.amount - exp.matched > 0]
        return self._company_expenses

    def remittances(self):
        """已发工资表各部分（社保、公积金、个税代缴 + 实发工资代发）待核销金额与识别关键词。"""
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
            self._remittances.append(
                (
                    '',
                    PAYROLL_PARTS[''][0],
                    SALARY_WORDS,
                    {period: left[period.pk][''][2] for period in periods if left[period.pk][''][2] > 0},
                )
            )
        return self._remittances

    def names(self):
        if self._names is None:
            index = {}
            for partner in Partner.objects.filter(is_active=True).only('pk', 'name', 'kind', 'bank_account'):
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

    def learned_names(self):
        """历史已确认认领/核销过的非标户名或代付方 → 往来单位；同一户名对应过多个单位时不用。"""
        if self._learned_names is None:
            _, own_company = self.own_accounts()
            seen = {}

            def record(counterparty, kind, customer, supplier):
                norm = normalize(counterparty)
                if not norm or len(norm) < 2 or norm == own_company:
                    return
                if any(word in str(counterparty or '') for word in GENERIC_COUNTERPARTY_WORDS):
                    return
                incoming = kind == 'receivable'
                partner = customer if incoming else supplier
                if partner:
                    seen.setdefault((norm, incoming), set()).add(partner)

            bank_rows = (
                BankMatch.objects.filter(payment__isnull=False, reversal_of__isnull=True, reversal__isnull=True)
                .values_list(
                    'bank__counterparty',
                    'payment__entry__kind',
                    'payment__entry__project__customer',
                    'payment__entry__purchase__supplier',
                )
                .order_by('-pk')[:5000]
            )
            for row in bank_rows:
                record(*row)
            bill_rows = (
                BillMatch.objects.filter(reversal_of__isnull=True, reversal__isnull=True)
                .values_list(
                    'bill__counterparty',
                    'payment__entry__kind',
                    'payment__entry__project__customer',
                    'payment__entry__purchase__supplier',
                )
                .order_by('-pk')[:5000]
            )
            for row in bill_rows:
                record(*row)
            self._learned_names = {pair: next(iter(ids)) for pair, ids in seen.items() if len(ids) == 1}
        return self._learned_names

    def partner(self, bank):
        account = str((bank.source or {}).get('counterparty_account') or '').strip()
        return self.partner_for(bank.counterparty, bank.amount > 0, account)

    def partner_for(self, counterparty, incoming, account=''):
        learned = self.accounts().get(account) if account else None
        if learned:
            partner = Partner.objects.filter(pk=learned).first()
            if partner:
                return partner, f'对方账号曾认领到「{partner.name}」'
        norm = normalize(counterparty)
        found = self.names().get(norm) or []
        wanted = {'customer', 'both'} if incoming else {'supplier', 'both'}
        found = [partner for partner in found if partner.kind in wanted]
        if len(found) == 1:
            return found[0], f'对方户名对应{"客户" if incoming else "供应商"}「{found[0].name}」'
        learned_partner_id = self.learned_names().get((norm, incoming)) if norm else None
        if learned_partner_id:
            partner = Partner.objects.filter(pk=learned_partner_id, is_active=True, kind__in=wanted).first()
            if partner:
                return partner, f'对方户名曾认领/核销到「{partner.name}」'
        return None, ''


def _label(project):
    return f'{project.code} · {project.name}'


def payment_evidence(entries):
    """按供应商和未付余额找银行支出线索。多对多全部保留，绝不推定为已付。"""
    from .finance import balance

    candidates = defaultdict(list)
    for entry in entries:
        if balance(entry) > 0:
            candidates[entry.purchase.supplier_id, balance(entry)].append(entry)
    result = defaultdict(list)
    if not candidates:
        return result
    banks = with_remaining(BankRecord.objects.filter(void_reason='', amount__lt=0))
    ctx = Context()
    for bank in banks.filter(net_remaining__in={amt for _, amt in candidates}).order_by('-date', '-pk'):
        supplier, _ = ctx.partner(bank)
        if not supplier:
            continue
        for entry in candidates[supplier.pk, bank.net_remaining]:
            if not bank.project_id or bank.project_id == entry.project_id:
                result[entry.pk].append(bank)
    return result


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


def plan_id(found, left):
    # 文字相同也可能换了目标，需核对分摊明细、余额与目标主键。
    values = [found.get(name) for name in ('action', 'target', 'items', 'part', 'kind', 'project')]
    return hashlib.sha256(json.dumps([values, f'{left:.2f}'], sort_keys=True, default=str).encode()).hexdigest()


def registered_group(source, payments, left, ctx):
    """同一笔资金已分项目登记。只匹配完整原记录组，不凑子集、不补差额。"""
    from . import banking

    bank = isinstance(source, BankRecord)
    incoming = source.amount > 0 if bank else source.direction == 'in'
    when = source.date if bank else source.trade_date
    method = 'bank' if bank else source.bill_type
    if not 2 <= len(payments) <= 100 or sum(abs(p.amount) for p in payments) != left:
        return None
    if len({p.entry_id for p in payments}) != len(payments):
        return None
    partner, _ = ctx.partner(source) if bank else ctx.partner_for(source.counterparty, incoming)
    if not partner or not partner.is_active or normalize(partner.name) != normalize(source.counterparty):
        return None
    if len(ctx.names().get(normalize(source.counterparty), [])) != 1:
        return None
    projects = {}
    items = []
    for payment in sorted(payments, key=lambda row: row.pk):
        entry = payment.entry
        if (
            payment.method != method
            or payment.date != when
            or payment.amount <= 0
            or (banking.cash_amount(payment) > 0) != incoming
            or (source.project_id and entry.project_id != source.project_id)
            or payment.account != source.account
            or entry.cancelled
            or entry.is_deleted
            or entry.project.is_deleted
            or entry.project.status == 'cancelled'
        ):
            return None
        if incoming:
            if entry.kind != 'receivable' or entry.project.customer_id != partner.pk:
                return None
        elif (
            entry.kind != 'payable'
            or not entry.purchase_id
            or entry.purchase.supplier_id != partner.pk
            or entry.purchase.is_deleted
            or entry.purchase.status == 'cancelled'
            or not payment.reconciliation_id
            or payment.reconciliation.entry_id != entry.pk
            or payment.reconciliation.status != 'confirmed'
        ):
            return None
        projects[entry.project_id] = entry.project
        items.append(
            {'payment': payment.pk, 'entry': entry.pk, 'project': entry.project_id, 'amount': f'{payment.amount:.2f}'}
        )
    sole = len(projects) == 1
    project = next(iter(projects.values())) if sole else None
    found = {
        'action': 'match_registered',
        'project': project.pk if sole else None,
        'project_label': _label(project) if sole else f'{len(projects)} 个项目',
        'items': items,
        'label': f'匹配已登记的 {len(items)} 笔收付款 · {left:.2f} 元',
        'basis': f'{partner.name}，同日、同账号、同{"流水号" if bank else "票号"}，全部未核销记录合计一致。只关联原记录，不新增收付款',
        'sure': True,
        'exact': True,
        'sole_project': sole,
    }
    return _checked_account(source, None if incoming else partner, found) if bank else found


def match_registered(actor, key, source, found, reason):
    """先统一锁定全部项目与款项，再锁资金来源，重查整组后复用原业务核销服务。"""
    from . import banking, bill_identity, bill_suggest, bills

    bank = isinstance(source, BankRecord)
    service = banking if bank else bills
    kind = 'bank' if bank else 'bill'
    items = found['items']

    def execute(user):
        projects = {item['project'] for item in items}
        entries = {item['entry'] for item in items}
        list(Project.objects.filter(pk__in=projects).order_by('pk').select_for_update())
        list(Entry.objects.filter(pk__in=entries).order_by('pk').select_for_update())
        if bank:
            bank_identity.lock_accounts([source.account])
        else:
            bill_identity.lock(source.bill_no)
        current = type(source).objects.select_for_update().get(pk=source.pk)
        if current.account != source.account or (not bank and current.bill_no != source.bill_no):
            raise Conflict('资金来源已变，请重新核对。')
        fresh = suggest(current) if bank else bill_suggest.suggest(current)
        if not fresh or fresh.get('action') != 'match_registered' or fresh['items'] != items or not fresh['sure']:
            raise Conflict('原收付款或资金余额已变化，整组未核销，请重新核对。')
        matches = []
        for row in items:
            child = hashlib.sha256(f'{kind}:{source.pk}:{key}:{row["payment"]}'.encode()).hexdigest()
            linked = service.match(user, child, current.pk, {'payment': row['payment'], 'reason': reason})
            matches.append(linked['id'])
        if service.remaining(current):
            raise Conflict('整组未能对平，已回滚，请重新核对。')
        return {'matches': matches}

    return perform(
        actor=actor,
        key=key,
        operation=f'{kind}.match_registered',
        payload={kind: source.pk, 'items': items, 'reason': reason},
        authorize=lambda user: require_role(user, FINANCE),
        execute=execute,
    )['matches']


def suggest(bank, ctx=None, *, registered=True):
    """返回一条流水的建议；没有把握时返回 None。只标项目时也要排除已有分笔登记，避免把跨项目流水误标为单项目。"""
    if bank.void_reason or bank.needs_review:
        return None
    left = remaining(bank)
    if left <= 0:
        return None
    ctx = ctx or Context()
    incoming = bank.amount > 0
    memo = _memo(bank)

    unmatched_payments = ctx.registered(bank)
    if len(unmatched_payments) > 1:
        return registered_group(bank, unmatched_payments, left, ctx)
    if unmatched_payments and (not registered or unmatched_payments[0].method != 'bank'):
        return None
    has_unmatched_payment = bool(unmatched_payments)
    registered_rows = [payment for payment in unmatched_payments if abs(payment.amount) == left]
    if len(registered_rows) == 1 and (not bank.project_id or registered_rows[0].entry.project_id == bank.project_id):
        payment = registered_rows[0]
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

    if has_unmatched_payment:
        # 同一流水号已有未核销款项但金额、项目或候选数量不符，不能退回到新认领。
        return None
    if registered and not bank.project_id:
        transfer = _internal_transfer(bank, left, ctx)
        if transfer:
            return transfer

    if not incoming:
        found = _remittance(bank, left, ctx, memo)
        if found:
            return found

    partner, basis = ctx.partner(bank)
    if partner is not None:
        found = by_partner(ctx, partner, basis, incoming, left, bank.project_id, memo, bank.date)
        if found and (found['action'] or found.get('review_required')):
            return _checked_account(bank, None if incoming else partner, found)
        if not incoming and not bank.project_id:
            expense = _company_expense(bank, left, ctx, memo)
            if expense:
                return expense
        return _checked_account(bank, None if incoming else partner, found)

    if not bank.project_id:
        if not incoming:
            expense = _company_expense(bank, left, ctx, memo)
            if expense:
                return expense
        if not has_unmatched_payment:
            non_op = _non_operating(bank, left, memo)
            if non_op:
                return non_op
    return None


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


def by_partner(ctx, partner, basis, incoming, left, project_id, memo, paid_on=None):
    """已知往来单位后找款项：单号 → 金额 → 唯一项目；银行流水和承兑汇票共用。"""
    entries = ctx.entries(partner, incoming)
    if project_id:
        entries = [entry for entry in entries if entry.project_id == project_id]
    entries, named = _named(entries, memo)
    basis += named
    projects = {entry.project_id: entry.project for entry in entries}
    sole = len(projects) == 1

    if incoming:
        open_entries = [(entry, entry.amount - entry.credit_amount - entry.net_paid) for entry in entries]
        open_entries = [(entry, bal) for entry, bal in open_entries if bal > 0]
        exact = [(entry, bal) for entry, bal in open_entries if bal == left]
        by_project = {}
        for entry, bal in open_entries:
            by_project.setdefault(entry.project_id, []).append((entry, bal))
        proj_groups = [rows for rows in by_project.values() if len(rows) >= 2 and sum(bal for _, bal in rows) == left]
        cross_all = (
            not project_id
            and len(by_project) >= 2
            and len(open_entries) >= 2
            and sum(bal for _, bal in open_entries) == left
        )
        cross_combo = (
            _only_combination(open_entries, left)
            if (not project_id and len(by_project) >= 2 and not cross_all)
            else None
        )
        if len(exact) == 1:
            entry = exact[0][0]
            ambiguous = (
                bool(proj_groups)
                or any(len(rows) >= 2 and _only_combination(rows, left) for rows in by_project.values())
                or cross_all
                or bool(cross_combo)
            )
            found = {
                'action': 'allocate',
                'project': entry.project_id,
                'project_label': _label(entry.project),
                'target': entry.pk,
                'label': f'认领到 {_label(entry.project)}{_order(entry)} · {entry.title} · 待结 {left:.2f}',
                'basis': f'{basis}，金额与待结金额一致',
                'exact': True,
                'sure': not ambiguous,
                'sole_project': sole,
            }
            if ambiguous:
                doubt = '金额同时等于多笔未结应收合计，请核实认领哪几笔'
                found.update(doubt=doubt, basis=f'{found["basis"]}；注意：{doubt}')
            return found
        if not exact:
            chosen, group_basis = None, ''
            if len(proj_groups) == 1:
                chosen, group_basis = proj_groups[0], '金额等于该项目全部未结应收合计'
            elif not proj_groups:
                combos = [
                    combo for rows in by_project.values() if len(rows) >= 2 and (combo := _only_combination(rows, left))
                ]
                if len(combos) == 1:
                    chosen, group_basis = combos[0], '金额等于该项目这几笔未结应收的唯一组合合计'
                elif not combos and cross_all:
                    chosen, group_basis = open_entries, '金额等于该客户跨项目全部未结应收合计'
                elif not combos and cross_combo:
                    chosen, group_basis = cross_combo, '金额等于该客户跨项目这几笔未结应收的唯一组合合计'
            if chosen:
                chosen_projects = {entry.project_id: entry.project for entry, _ in chosen}
                titles = '、'.join(entry.title for entry, _ in chosen[:4]) + (
                    f' 等 {len(chosen)} 笔' if len(chosen) > 4 else ''
                )
                if len(chosen_projects) == 1:
                    proj = next(iter(chosen_projects.values()))
                    proj_id, proj_label = proj.pk, _label(proj)
                    label = f'汇总认领到 {proj_label} 的 {len(chosen)} 笔应收（{left:.2f}）：{titles}'
                else:
                    proj_id, proj_label = None, '多个项目'
                    label = f'跨项目汇总认领 {len(chosen)} 笔应收（{left:.2f}）：{titles}'
                return {
                    'action': 'allocate_multi',
                    'project': proj_id,
                    'project_label': proj_label,
                    'target': None,
                    'items': [{'entry': entry.pk, 'amount': str(bal)} for entry, bal in chosen],
                    'label': label,
                    'basis': f'{basis}，{group_basis}',
                    'exact': True,
                    'sure': True,
                    'sole_project': sole,
                }
    else:
        found = _settlement(entries, left, basis, bool(named), paid_on)
        if found:
            return {**found, 'exact': not found.get('review_required'), 'sole_project': sole}
        pending = _pending_reconciliation(entries, left, basis, projects, sole)
        if pending:
            return pending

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


def _pending_reconciliation(entries, left, basis, projects, sole):
    """付款识别到供应商且金额对上待确认对账单或未对账采购应付时，给出待对账指引（不绕过「付款先对账」）。"""
    if not entries:
        return None
    entry_ids = [entry.pk for entry in entries]
    drafts = [
        (statement, statement.approved_amount)
        for statement in Reconciliation.objects.filter(
            status='draft', kind__in=['settlement', 'prepayment'], entry_id__in=entry_ids
        )
        .select_related('entry__project', 'entry__purchase')
        .order_by('pk')
        if statement.approved_amount > 0
    ]
    matched_drafts = [row for row in drafts if row[1] == left]
    if len(matched_drafts) != 1:
        matched_drafts = (
            drafts
            if len(drafts) >= 2 and sum(amt for _, amt in drafts) == left
            else (_only_combination(drafts, left) or [])
        )
    if matched_drafts:
        codes = '、'.join(st.code for st, _ in matched_drafts[:4]) + (
            f' 等 {len(matched_drafts)} 张' if len(matched_drafts) > 4 else ''
        )
        proj = next(iter(projects.values())) if sole else None
        prefix = f'归属 {_label(proj)} · ' if proj else ''
        return {
            'action': '',
            'project': proj.pk if proj else None,
            'project_label': _label(proj) if proj else '多个项目',
            'target': None,
            'pending_reconciliation': True,
            'guidance_link': '/finance?section=reconciliations',
            'label': f'{prefix}待确认对账单：{codes}（{left:.2f}），请先确认对账单后再核销',
            'basis': f'{basis}，金额与待确认付款对账单一致；确认对账单后即可自动核销',
            'exact': False,
            'sure': False,
            'sole_project': sole,
        }

    open_payables = [
        (entry, entry.amount - entry.credit_amount - entry.net_paid)
        for entry in entries
        if entry.purchase_id and (entry.amount - entry.credit_amount - entry.net_paid) > 0
    ]
    matched_entries = [row for row in open_payables if row[1] == left]
    if len(matched_entries) != 1:
        matched_entries = (
            open_payables
            if len(open_payables) >= 2 and sum(bal for _, bal in open_payables) == left
            else (_only_combination(open_payables, left) or [])
        )
    if matched_entries:
        codes = '、'.join(entry.purchase.code for entry, _ in matched_entries[:4]) + (
            f' 等 {len(matched_entries)} 单' if len(matched_entries) > 4 else ''
        )
        any_monthly = any(getattr(entry.purchase, 'monthly_settled', False) for entry, _ in matched_entries)
        guidance_link = '/purchases?section=monthly' if any_monthly else '/finance?section=entries'
        step_hint = '请先在供应商月度对账确认后再核销' if any_monthly else '请先生成并确认付款对账单后再核销'
        proj = next(iter(projects.values())) if sole else None
        prefix = f'归属 {_label(proj)} · ' if proj else ''
        return {
            'action': '',
            'project': proj.pk if proj else None,
            'project_label': _label(proj) if proj else '多个项目',
            'target': None,
            'pending_reconciliation': True,
            'guidance_link': guidance_link,
            'label': f'{prefix}待先对账：{codes}（{left:.2f}），{step_hint}',
            'basis': f'{basis}，金额与未对账采购应付一致；付款须先完成对账单确认',
            'exact': False,
            'sure': False,
            'sole_project': sole,
        }
    return None


def early_payment(statements, paid_on):
    # 预付款有独立核准。按结算单补历史流水时，收货前已支出的款项还需核实归属。
    from django.db.models import Min

    from .common import live_receipts

    purchases = {st.entry.purchase_id for st in statements if st.kind == 'settlement' and st.entry.purchase_id}
    if not purchases or not paid_on:
        return ''
    if (
        live_receipts()
        .filter(purchase_line__purchase_id__in=purchases)
        .values('purchase_line__purchase_id')
        .annotate(first=Min('received_date'))
        .filter(first__gt=paid_on)
        .exists()
    ):
        return '支出早于首次有效收货，请核实预付款归属和历史核销记录'
    return ''


def _review_batch(found, rows, paid_on):
    from .reconciliation import settlement_issues

    issues = settlement_issues(st for st, _ in rows)
    seen = set()
    for statement, _ in rows:
        issue = issues.get(statement.pk)
        if statement.entry_id in seen:
            issue = '同一应付有多份付款依据，请财务核对历史核销记录，不能合并重复付款。'
        seen.add(statement.entry_id)
        if issue:
            return {
                **found,
                'action': '',
                'project': None,
                'project_label': '',
                'target': None,
                'sure': False,
                'pending_reconciliation': True,
                'review_required': True,
                'label': f'待复核，暂停核销 · {found["label"]}',
                'basis': f'{found["basis"]}；{issue}',
            }
    if doubt := early_payment((st for st, _ in rows), paid_on):
        found.update(sure=False, doubt=doubt, basis=f'{found["basis"]}；{doubt}')
    return {**found, **_batch(rows)}


def _settlement(entries, left, basis, named, paid_on=None):
    """一笔付款对到已确认的付款对账单。月结给每张采购单各生成一张对账单，而付款常常一次付清几张。

    先认单张；没有单张相等时认整组（摘要写明的几张单、同一原 PO 全部、某个月的全部、全部未付），再认任意组合。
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
    months, by_po = {}, {}
    for row in open_statements:
        if row[0].settlement_month:
            months.setdefault(row[0].settlement_month, []).append(row)
        po = getattr(row[0].entry.purchase, 'original_po', '') if row[0].entry.purchase_id else ''
        if po:
            by_po.setdefault(po, []).append(row)
    everything = '摘要写明的单据合计' if named else '全部未付对账单合计'
    groups = {}
    for title, rows in [
        *((f'原 PO {po} 合计', rows) for po, rows in by_po.items()),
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
        return _review_batch(found, singles, paid_on)
    if len(singles) > 1 and len({row[0].entry_id for row in singles}) == 1:
        found = {
            'target': None,
            'label': f'{_order(singles[0][0].entry)} 有 {len(singles)} 份同额付款依据，请财务核对，勿重复付款',
            'basis': basis,
            'sure': False,
        }
        return _review_batch(found, singles, paid_on)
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
    return _review_batch(
        {
            'target': None,
            'label': f'核销 {len(rows)} 张对账单合计 {left:.2f}：{shown}',
            'basis': f'{basis}，金额等于{title}',
            'sure': True,
        },
        rows,
        paid_on,
    )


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


def _internal_transfer(bank, left, ctx):
    """本公司不同银行账户间的内部资金互转：对方账号匹配另一启用账户（或户名为本公司），2 天内有唯一反向等额流水。"""
    if not bank.account or bank.project_id:
        return None
    own_accounts, own_company = ctx.own_accounts()
    cp_digits = _digits((bank.source or {}).get('counterparty_account'))
    target_account = own_accounts.get(cp_digits) if cp_digits.isdigit() else ''
    by_name = bool(own_company and len(own_company) >= 4 and normalize(bank.counterparty) == own_company)
    if not (target_account and target_account != bank.account) and not by_name:
        return None

    own_set = set(own_accounts.values())
    candidates = []
    for other in ctx.open_banks():
        if other.pk == bank.pk or other.account == bank.account:
            continue
        if target_account and target_account != bank.account:
            if other.account != target_account:
                continue
        elif own_set and other.account not in own_set and normalize(other.counterparty) != own_company:
            continue
        if other.amount * bank.amount >= 0:
            continue
        if other.net_remaining != left:
            continue
        if abs((other.date - bank.date).days) > 2:
            continue
        if bank_identity.unmatched(bank_identity.bank_payments(other)).exists():
            continue
        candidates.append(other)

    if len(candidates) != 1:
        return None
    other = candidates[0]
    manual = BankRecord.objects.filter(pk=other.pk).filter(by_hand()).exists()
    basis = (
        f'对方账号为本公司账户 {other.account}，且 {other.date} 存在唯一反向等额流水'
        if (target_account and target_account != bank.account)
        else f'对方户名为本公司，且另一账户 {other.account} 在 {other.date} 存在唯一反向等额流水'
    )
    return {
        'action': 'internal_transfer',
        'project': None,
        'project_label': '',
        'target': other.pk,
        'label': f'内部账户互转核销：{other.date} {other.account} · {left:.2f}',
        'basis': basis,
        'exact': True,
        'sure': not manual,
        **({'doubt': '对方流水需人工核对，不能从另一侧自动核销'} if manual else {}),
    }


def _remittance(bank, left, ctx, memo=''):
    """社保、公积金、个税代缴及实发工资代发：关键词命中且金额正好等于唯一一张已发工资表对应部分待核销余额。"""
    raw_text = f'{bank.counterparty} {bank.reason}'
    clean_text = f'{bank.counterparty} {memo or _memo(bank)}'
    for part, label, words, periods in ctx.remittances():
        haystack = clean_text if part == '' else raw_text
        hit = next((word for word in words if word in haystack), '')
        if not hit:
            continue
        if part == '' and ctx.partner(bank)[0] is not None:
            continue
        exact = [period for period, amount in periods.items() if amount == left]
        if len(exact) == 1:
            period = exact[0]
            if part == '':
                return {
                    'action': 'payroll',
                    'project': None,
                    'project_label': '',
                    'target': period.pk,
                    'part': '',
                    'label': f'核销 {period.month} 月度工资代发 · {left:.2f}',
                    'basis': f'对方户名或摘要含「{hit}」，金额与 {period.month} 工资表实发工资待核销余额一致',
                    'exact': True,
                    'sure': True,
                }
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


def expense_warning(bank, expense, left, ctx=None):
    # 同一物业、宽带等可能按月重复同额扣款。先核对完整户名与日期，再反向查流水是否唯一。
    payee = normalize(expense.payee)
    if len(payee) < 2 or normalize(bank.counterparty) != payee:
        return '收款方户名未完整对应，请核对费用凭据'
    if abs((bank.date - expense.date).days) > 31:
        return '流水与费用日期相差超过 31 天，请核对所属月份'
    if left != abs(bank.amount) or left != expense.amount:
        return '涉及部分核销，请核对原始金额与已核销记录'
    if ctx is not None and any(
        other.pk != bank.pk
        and other.amount < 0
        and other.net_remaining == left
        and normalize(other.counterparty) == payee
        and abs((other.date - expense.date).days) <= 31
        for other in ctx.open_banks()
    ):
        return '同一收款方有多笔同额流水，请核对银行回单'
    return ''


def _company_expense(bank, left, ctx, memo):
    """公司日常运营费用：支出未指定项目，金额正好等于唯一一条未核销公司费用且收款方或标题吻合。"""
    if bank.amount >= 0 or bank.project_id:
        return None
    cp_norm = normalize(bank.counterparty)
    matched = []
    for exp, unmatched in ctx.company_expenses():
        if unmatched != left:
            continue
        payee_norm = normalize(exp.payee)
        payee_hit = bool(
            payee_norm
            and len(payee_norm) >= 2
            and cp_norm
            and (payee_norm == cp_norm or payee_norm in cp_norm or cp_norm in payee_norm)
        )
        title_text = (exp.title or '').strip()
        title_hit = bool(len(title_text) >= 2 and title_text in memo)
        if payee_hit or title_hit:
            matched.append((exp, payee_hit))
    if len(matched) != 1:
        return None
    exp, payee_hit = matched[0]
    basis = (
        f'收款方与公司费用「{exp.title}」一致且金额相等'
        if payee_hit
        else f'摘要与公司费用「{exp.title}」吻合且金额相等'
    )
    doubt = expense_warning(bank, exp, left, ctx)
    return {
        'action': 'company_expense',
        'project': None,
        'project_label': '',
        'target': exp.pk,
        'label': f'核销公司费用：{exp.title} · {left:.2f}',
        'basis': basis,
        'exact': True,
        'sure': not doubt,
        **({'doubt': doubt} if doubt else {}),
    }


def _non_operating(bank, left, memo):
    """非往来单位且摘要/户名明确为银行手续费或存款结息时，建议非经营往来核销。"""
    if bank.project_id:
        return None
    haystack = f'{bank.counterparty} {memo}'
    if bank.amount < 0:
        if any(word in haystack for word in BANK_FEE_EXCLUDES):
            return None
        hit = next((word for word in BANK_FEE_WORDS if word in haystack), '')
        if not hit:
            return None
        return {
            'action': 'non_operating',
            'project': None,
            'project_label': '',
            'target': None,
            'kind': 'bank_fee',
            'label': f'非经营往来核销：银行手续费 / 工本费 · {left:.2f}',
            'basis': f'对方户名或摘要含「{hit}」且非往来单位款项',
            'exact': True,
            'sure': True,
        }
    if any(word in haystack for word in INTEREST_EXCLUDES):
        return None
    hit = next((word for word in INTEREST_WORDS if word in haystack), '')
    if not hit:
        return None
    return {
        'action': 'non_operating',
        'project': None,
        'project_label': '',
        'target': None,
        'kind': 'interest',
        'label': f'非经营往来核销：银行结息 / 利息收入 · {left:.2f}',
        'basis': f'对方户名或摘要含「{hit}」且非往来单位款项',
        'exact': True,
        'sure': True,
    }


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
    """按一条建议入账，走 banking 原有的认领、匹配、核销写入；返回产生的记录编号（供撤销追踪）。"""
    from . import banking

    left = str(remaining(bank))
    action = found['action']
    if action == 'match_registered':
        return match_registered(actor, key, bank, found, reason)
    if action == 'match':
        result = banking.match(actor, key, bank.pk, {'payment': found['target'], 'reason': reason})
        return [result['id']]
    if action == 'internal_transfer':
        data = {'counterpart': found['target'], 'amount': left, 'reason': reason}
        result = banking.internal_transfer(actor, key, bank.pk, data)
        return [result['id']]
    if action == 'payroll':
        data = {'payroll_period': found['target'], 'part': found['part'], 'amount': left, 'reason': reason}
        result = banking.match_payroll(actor, key, bank.pk, data)
        return [result['id']]
    if action == 'company_expense':
        data = {'company_expense': found['target'], 'amount': left, 'reason': reason}
        result = banking.match_company_expense(actor, key, bank.pk, data)
        return [result['id']]
    if action == 'non_operating':
        data = {'kind': found['kind'], 'amount': left, 'reason': reason}
        result = banking.match_non_operating(actor, key, bank.pk, data)
        return [result['id']]
    if action == 'allocate':
        data = {'entry': found['target'], 'amount': left, 'reason': reason}
        result = banking.match(actor, key, bank.pk, data, allocate=True)
        return [result['id']]
    if action == 'allocate_multi':
        created = []
        with transaction.atomic():
            for index, item in enumerate(found['items']):
                data = {'entry': item['entry'], 'amount': item['amount'], 'reason': reason}
                result = banking.match(actor, f'{key}:{index}', bank.pk, data, allocate=True)
                created.append(result['id'])
        return created
    result = banking.batch_match(actor, key, bank.pk, {'items': found['items'], 'reason': reason})
    return result['matches']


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
        if remaining(bank) <= 0:
            failed.append({'id': bank_id, 'reason': '该流水已没有待匹配余额。'})
            continue
        found = suggest(bank, ctx)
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


def auto_preview(project_id=None, limit=AUTO_LIMIT, *, include_extras=True):
    """预览当前可一键自动入账的确定流水（sure=True）、存在疑点、待先对账指引及联合结算/AI 状态。"""
    base = with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False)).filter(net_remaining__gt=0)
    if project_id:
        base = base.filter(project_id=project_id)
    excluded = by_hand()
    manual_count = base.filter(excluded).count()
    window = list(base.exclude(excluded).order_by('date', 'pk')[: limit + 1])
    candidates = window[:limit]
    ctx = Context()
    ready, doubt, pending_rec, seen_transfers = [], [], [], set()
    ready_ids = set()
    ctx.prepare_payments(candidates)
    for bank in candidates:
        found = suggest(bank, ctx)
        if not found:
            continue
        if not found['action']:
            if found.get('pending_reconciliation'):
                pending_rec.append(
                    {
                        'id': bank.pk,
                        'date': bank.date.isoformat(),
                        'counterparty': bank.counterparty,
                        'amount': str(bank.amount),
                        'label': found['label'],
                        'basis': found['basis'],
                        'guidance_link': found.get('guidance_link', '/finance?section=reconciliations'),
                    }
                )
            continue
        if found['sure']:
            if found['action'] == 'internal_transfer':
                pair = frozenset((bank.pk, found['target']))
                if pair in seen_transfers:
                    ready_ids.add(bank.pk)
                    continue
                seen_transfers.add(pair)
                ready_ids.add(found['target'])
            ready_ids.add(bank.pk)
            ready.append(
                {
                    'id': bank.pk,
                    'date': bank.date.isoformat(),
                    'counterparty': bank.counterparty,
                    'amount': str(bank.amount),
                    'remaining': str(bank.net_remaining),
                    'plan': plan_id(found, bank.net_remaining),
                    'action': found['action'],
                    'label': found['label'],
                    'basis': found['basis'],
                }
            )
        else:
            doubt.append(
                {
                    'id': bank.pk,
                    'date': bank.date.isoformat(),
                    'counterparty': bank.counterparty,
                    'amount': str(bank.amount),
                    'label': found['label'],
                    'reason': found.get('doubt') or found['basis'],
                }
            )
    unmatched_count = sum(1 for bank in candidates if bank.pk not in ready_ids)
    result = {
        'ready_count': len(ready),
        'doubt_count': len(doubt),
        'manual_count': manual_count,
        'pending_reconciliation_count': len(pending_rec),
        'unmatched_count': unmatched_count,
        'has_more': len(window) > limit,
        'ready': ready[:50],
        'doubt': doubt[:20],
        'pending_reconciliation': pending_rec[:20],
    }
    if include_extras:
        from apps.core import ai

        from . import smart_reconcile

        combos = smart_reconcile.combo_candidates(project_id=project_id, limit=limit)
        combo_bank_ids = {s['id'] for c in combos['ready'] for s in c['sources'] if s['kind'] == 'bank'}
        result.update(
            ai=ai.status(),
            combo_ready_count=combos['ready_count'],
            combo_doubt_count=combos['doubt_count'],
            combo_ready=combos['ready'],
            combo_doubt=combos['doubt'],
            unmatched_count=max(0, unmatched_count - len(combo_bank_ids)),
        )
    return result


def auto_apply(actor, key, data, *, expected=None):
    """立即对当前确定流水（sure=True）自动入账，跳过人工撤销过和存在疑点的流水。"""
    payload = data or {}
    if not isinstance(payload, dict) or set(payload) - {'ids', 'project', 'reason'}:
        raise ValidationError('请提交有效的自动匹配参数。')
    reason = text(payload, 'reason', default='') or '自动匹配入账'
    base = with_remaining(BankRecord.objects.filter(void_reason='', needs_review=False)).filter(net_remaining__gt=0)
    if payload.get('project'):
        base = base.filter(project_id=identity(payload['project'], 'project'))
    excluded = by_hand()
    if payload.get('ids') is not None:
        raw_ids = payload['ids']
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= AUTO_LIMIT:
            raise ValidationError({'ids': f'请选择 1 至 {AUTO_LIMIT} 条银行流水。'})
        ids = list(dict.fromkeys(identity(value, 'bank') for value in raw_ids))
        allowed = set(base.filter(pk__in=ids).exclude(excluded).values_list('pk', flat=True))
        candidate_ids = [bank_id for bank_id in ids if bank_id in allowed]
    else:
        candidate_ids = list(base.exclude(excluded).order_by('date', 'pk').values_list('pk', flat=True)[:AUTO_LIMIT])

    ctx = Context()
    done, skipped, failed = [], [], []
    for bank_id in candidate_ids:
        bank = BankRecord.objects.filter(pk=bank_id).first()
        if bank is None or bank.void_reason or bank.needs_review or remaining(bank) <= 0:
            continue
        found = suggest(bank, ctx)
        if expected is not None and (not found or expected.get(bank_id) != plan_id(found, remaining(bank))):
            failed.append({'id': bank_id, 'reason': '原单或分摊发生变化，请重新核对。'})
            continue
        if not found or not found['action']:
            continue
        if not found['sure']:
            skipped.append(
                {
                    'id': bank_id,
                    'counterparty': bank.counterparty,
                    'label': found['label'],
                    'reason': found.get('doubt') or '存在疑点，请人工核对',
                }
            )
            continue
        inner = hashlib.sha256(f'{key}:{bank_id}'.encode()).hexdigest()
        try:
            apply(actor, f'auto:{inner}', bank, found, f'{reason}：{found["basis"]}'[:500])
            ctx.forget()
            done.append({'id': bank_id, 'action': found['action'], 'label': found['label']})
        except APIException as exc:
            failed.append({'id': bank_id, 'reason': message(exc.detail)})
    return {'count': len(done), 'done': done, 'skipped': skipped, 'failed': failed}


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
