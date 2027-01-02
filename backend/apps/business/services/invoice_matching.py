"""发票自动匹配销售单 / 采购单：只认同一往来单位，且只有唯一结果才给出，并写明匹配依据。

依次按：备注里的单号 → 金额等于未开票的收款节点或整单未开票余额 → 该单位仅有一张未开完票的单据。
供应商先对账再开票：进项发票先按采购已对账、还没开票的金额分到各采购单，月结采购单没有对账的不关联。
同一批发票共用一个 Matcher，前面匹配掉的节点和余额不会再分给后面的发票。
"""

import re
import unicodedata
from collections import defaultdict
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from ..models import Entry, Invoice, PurchaseOrder, SalesOrder

ZERO = Decimal('0')
OPEN_PURCHASE = ('draft', 'submitted', 'cancelled')
REFERENCE = re.compile(r'(?:P\.?O|合同|订单)(?:编?号)?[^A-Za-z0-9]{0,4}[A-Za-z0-9][A-Za-z0-9-]{4,}', re.I)


# 只用于拦截和追查。全角、P0、标点或后缀不得据此自动替换成其他原单号。
PO_TOKEN = re.compile(r'(?<![A-Z0-9-])(?:P[ \t]*\.?[ \t]*O\.?|P0)(?:编?号)?[ \t:#]*-?[0-9]{5,}[A-Z0-9]*(?:-[A-Z0-9]+)*')


def unresolved_pos(rest):
    text = unicodedata.normalize('NFKC', rest).upper()
    return list(dict.fromkeys(PO_TOKEN.findall(text)))


MONTH = re.compile(r'(?<![0-9])(?:(20[0-9]{2})年)?(0?[1-9]|1[0-2])月份?(?![0-9]{1,2}日)')
GOODS = r'对账货款|货款|加工费|材料款|配件款|采购款|对账单|对账'


def billing_period(note):
    """只提取明确的采购账期。保留缺年和多期疑点，不能据开票日猜年份。"""
    text = re.sub(r'\s+', '', unicodedata.normalize('NFKC', note or ''))
    if iso := re.fullmatch(rf'(20[0-9]{{2}})[./-](0?[1-9]|1[0-2])(?:{GOODS})', text):
        return f'{iso[1]}-{int(iso[2]):02d}'
    if re.search(rf'20[0-9]{{2}}[-./][0-9]+(?:{GOODS})', text):
        return '?'
    if '月' not in text:
        return ''
    match = MONTH.search(text)
    if not match:
        return '?' if re.search(rf'[0-9]+月份?(?:{GOODS}|$)', text) else ''
    rest = text[: match.start()] + text[match.end() :]
    if re.fullmatch(rf'(?:{GOODS})?', rest):
        return (match[1] + '-' if match[1] else '') + f'{int(match[2]):02d}'
    if re.search(rf'{GOODS}|采购单|P\.?O[0-9-]', text, re.I) or MONTH.search(rest):
        return '?'
    return ''


def mentions(note, name):
    return re.search(rf'(?<![A-Za-z0-9-]){re.escape(name)}(?![A-Za-z0-9-])', note, re.I)


def _invoiced(query, field):
    rows = Invoice.objects.filter(query, void_reason='').values(field).annotate(total=Sum('amount'))
    return {row[field]: row['total'] for row in rows}


def _open(order):
    return order.get('open', order['remaining'])


def _merge(months, amount):
    parts = {}
    for _, shares in months:
        for pk, left in shares.items():
            used = min(left, amount)
            if used > 0:
                parts[pk] = parts.get(pk, ZERO) + used
                amount -= used
    return parts


def _shared(parts, basis):
    single = parts[0] if len(parts) == 1 else None
    return {
        'target': single['id'] if single else None,
        'target_code': '、'.join(part['code'] for part in parts),
        'target_name': single['name'] if single else f'合开 {len(parts)} 张采购单',
        'entry': None,
        'entry_title': '',
        'basis': basis,
        **(
            {}
            if single
            else {'allocations': [{'purchase': part['id'], 'amount': f'{part["amount"]:.2f}'} for part in parts]}
        ),
    }


class Matcher:
    def __init__(self):
        self.cache = {}
        self.billing = {}
        self.blocked = ''

    def _sales(self, partner):
        sales = list(SalesOrder.objects.filter(customer=partner, status='signed').select_related('project'))
        invoiced = _invoiced(Q(direction='output', sale__in=sales), 'sale_id')
        nodes = {}
        entries = Entry.objects.filter(
            project__in=[sale.project_id for sale in sales if sale.project_id], kind='receivable', cancelled=False
        ).order_by('due_date', 'pk')
        used = set(
            Invoice.objects.filter(entry__in=entries, void_reason='').values_list('entry_id', flat=True).distinct()
        )
        for entry in entries:
            if entry.pk not in used and entry.amount > entry.credit_amount:
                nodes.setdefault(entry.project_id, []).append(
                    {'id': entry.pk, 'title': entry.title, 'amount': entry.amount - entry.credit_amount}
                )
        return [
            {
                'id': sale.pk,
                'code': sale.code,
                'project': sale.project_id,
                'name': sale.name,
                'contract': sale.contract_number or '',
                'names': [sale.code, sale.contract_number, sale.project.code if sale.project_id else ''],
                'unpriced': sale.contract_amount == ZERO and not sale.project_id,
                'remaining': sale.contract_amount - invoiced.get(sale.pk, ZERO),
                'nodes': nodes.get(sale.project_id, []),
            }
            for sale in sales
        ]

    def prepare_inputs(self, suppliers, checked=None, billing=None):
        """未关联进项票批量预载。_take 只消耗本次匹配的副本，不改变缺票巡检依据。"""
        from .monthly import confirmed_batch, invoiced_totals

        if not suppliers:
            return
        groups = defaultdict(list)
        purchases = list(
            PurchaseOrder.objects.filter(supplier_id__in=suppliers, entry__isnull=False)
            .exclude(status__in=OPEN_PURCHASE)
            .exclude(entry__cancelled=True)
            .select_related('entry', 'project')
        )
        for order in purchases:
            groups[order.supplier_id].append(order)
        invoiced = invoiced_totals(order.pk for order in purchases)
        receipts = self._group_receipts(purchases)
        self.billing = billing if billing is not None else {}
        checks = checked if checked is not None else confirmed_batch(suppliers, billing=self.billing)
        for pk in suppliers:
            months = [(month, shares.copy()) for month, shares in checks[pk]]
            self.cache['confirmed', pk] = months
            self.cache['input', pk] = self._purchase_rows(groups[pk], invoiced, months, receipts)

    def _purchases(self, partner):
        purchases = list(
            PurchaseOrder.objects.filter(supplier=partner, entry__isnull=False)
            .exclude(status__in=OPEN_PURCHASE)
            .exclude(entry__cancelled=True)
            .select_related('entry', 'project')
        )
        # 采购发票登记时总会带出应付款项，按款项统计即可覆盖挂采购单和只挂款项两种情况。
        from .monthly import invoiced_totals

        invoiced = invoiced_totals(order.pk for order in purchases)
        return self._purchase_rows(purchases, invoiced, self._confirmed(partner), self._group_receipts(purchases))

    @staticmethod
    def _group_receipts(purchases):
        # 原 PO 的分摊上限与合并收票一致，不能把未交货的合同额分给某个项目。
        from .monthly import purchase_facts

        suppliers = {order.supplier_id for order in purchases if order.source_po}
        return purchase_facts(f'{timezone.localdate():%Y-%m}', suppliers=suppliers) if suppliers else {}

    @staticmethod
    def _purchase_rows(purchases, invoiced, months, receipts):
        confirmed = {}
        for _, shares in months:
            for pk, amount in shares.items():
                confirmed[pk] = confirmed.get(pk, ZERO) + amount
        rows = [
            {
                'id': order.pk,
                'code': order.code,
                'project': order.project_id,
                'kind': order.kind,
                'name': order.project.name,
                'contract': order.code,
                'source_po': order.source_po,
                'names': [order.code],
                'monthly': order.monthly_settled,
                # open 是整张采购单没收的票；remaining 是现在可以关联的，月结的以对账确认的金额为限。
                'open': order.entry.amount - order.entry.credit_amount - invoiced.get(order.pk, ZERO),
                'nodes': [],
            }
            for order in purchases
        ]
        by_code = {row['code']: row for row in rows}
        for row in rows:
            row['remaining'] = min(row['open'], confirmed.get(row['id'], ZERO)) if row['monthly'] else row['open']
            if row['source_po']:
                left = receipts.get(row['id'], {}).get('uninvoiced', ZERO)
                row['remaining'] = min(row['remaining'], left)
            elif re.search(r'-[1-9][0-9]*$', row['code']):
                root = by_code.get(row['code'].rsplit('-', 1)[0])
                if root and root['project'] != row['project'] and root['source_po'] in ('', root['code']):
                    root['unconfirmed_suffix'] = row['unconfirmed_suffix'] = True
        return rows

    def _confirmed(self, partner):
        """[(月份, {采购单: 已对账未开票金额})]，从早到晚。"""
        key = ('confirmed', partner.pk)
        if key not in self.cache:
            from .monthly import confirmed_uninvoiced

            self.cache[key] = confirmed_uninvoiced(partner.pk)
        return self.cache[key]

    def _take(self, partner, parts, first=None):
        """这些金额已经给了一张发票，后面的发票不能再用。"""
        orders = {order['id']: order for order in self._candidates('input', partner)}
        months = sorted(self._confirmed(partner), key=lambda pair: pair[0] != first)
        for pk, amount in parts.items():
            orders[pk]['remaining'] -= amount
            orders[pk]['open'] -= amount
            for _, shares in months:
                used = min(shares.get(pk, ZERO), amount)
                if used:
                    shares[pk] -= used
                    amount -= used

    def _candidates(self, direction, partner):
        key = (direction, partner.pk)
        if key not in self.cache:
            self.cache[key] = self._sales(partner) if direction == 'output' else self._purchases(partner)
        return self.cache[key]

    def balances(self, direction, partner, project=None, kind=None):
        return {
            row['id']: row['remaining']
            for row in self._candidates(direction, partner)
            if (not project or row['project'] == project)
            and (direction == 'output' or not kind or row['kind'] == kind)
            and row['remaining'] > 0
        }

    def references(self, inv):
        """只认原票上完整的合同/销售单/采购单号，外部 PO 包括所有项目。"""
        targets, rest = {}, inv.note or ''
        for row in self._candidates(inv.direction, inv.partner):
            for code in (row['code'], row.get('source_po') or row['contract']):
                if code and len(code) >= 4 and mentions(inv.note or '', code):
                    targets[row['id']] = row
                    rest = re.sub(rf'(?<![A-Za-z0-9-]){re.escape(code)}(?![A-Za-z0-9-])', ' ', rest, flags=re.I)
        return targets, rest

    def _period_match(self, inv, kind, period):
        if period == '?':
            return None, '备注含多个账期、单号或其他内容，请财务核对采购月份及原件。'
        if len(period) == 2:
            return None, f'票面只写了 {period} 月，缺少年份，请财务核对原始对账单。'
        if period > inv.invoice_date.strftime('%Y-%m'):
            return None, f'采购月份 {period} 晚于开票日期，请财务核对。'
        options = [
            p for p in self.billing.get((inv.partner_id, period), []) if not kind or not p['kind'] or p['kind'] == kind
        ]
        if not options:
            return None, f'{period} 缺少有效对账，请采购核对该月收退货并完成复核。'
        matches = [p for p in options if sum(p['net'].values(), ZERO) == inv.amount]
        if len(matches) != 1:
            return None, f'{period} 未找到唯一同额的月度净收货，请核对采购类别及分批开票。'
        proof = matches[0]
        if proof['issue']:
            return proof, f'{period} {proof["issue"]}。'
        orders = {row['id']: row for row in self._candidates('input', inv.partner)}
        remaining = {
            pk: value
            for month, shares in self._confirmed(inv.partner)
            if month == period
            for pk, value in shares.items()
        }
        if (
            len(proof['net']) > 200
            or any(
                remaining.get(pk, ZERO) < amount
                or pk not in orders
                or orders[pk]['remaining'] < amount
                or orders[pk].get('unconfirmed_suffix')
                or (inv.project_id and orders[pk]['project'] != inv.project_id)
                or (kind and orders[pk]['kind'] != kind)
                for pk, amount in proof['net'].items()
            )
            or len({orders[pk]['kind'] for pk in proof['net']}) != 1
        ):
            return proof, f'{period} 单据、类别、项目或额度存在冲突，请核对原单。'
        return proof, ''

    def _from_period(self, inv, kind, period):
        proof, self.blocked = self._period_match(inv, kind, period)
        if self.blocked:
            return None
        orders = {row['id']: row for row in self._candidates('input', inv.partner)}
        parts = [
            {'id': pk, 'code': orders[pk]['code'], 'name': orders[pk]['name'], 'amount': amount}
            for pk, amount in sorted(proof['net'].items())
        ]
        self._take(inv.partner, proof['net'], period)
        return {
            **_shared(parts, f'票面 {period} 与已复核对账单 #{proof["statement"]} 的逐单净收货及可收票额一致'),
            'billing_month': period,
            'period_check': proof['token'],
            'statement': proof['statement'],
        }

    def from_ledger(self, inv, kind, hint):
        """空备注数电票可沿已核销的完整票号定位，不在同金额单据中猜测。"""
        if inv.direction == 'input' and (period := billing_period(inv.note)):
            return self._from_period(inv, kind, period)
        proof = hint.get('settled')
        if not proof or inv.note.strip():
            return self.suggest(inv.direction, inv.partner, inv.note, inv.amount, inv.project_id, kind)
        self.blocked = '原收付款对应的单据、项目、节点或可开收票额度有变化，请财务核对原件。'
        target = hint['target']
        orders = self._candidates(inv.direction, inv.partner)
        order = next((row for row in orders if row['id'] == target), None)
        if not order or order['project'] != proof['project'] or order.get('unconfirmed_suffix'):
            return None
        available = self.balances(inv.direction, inv.partner, inv.project_id, kind)
        if available.get(target, ZERO) < inv.amount:
            return None
        node = None
        if inv.direction == 'output':
            node = next((n for n in order['nodes'] if n['id'] == proof['entry'] and n['amount'] == inv.amount), None)
            if not node:
                return None
            order['nodes'].remove(node)
        elif available[target] != inv.amount:
            return None
        self.reserve(inv.direction, inv.partner, {target: inv.amount})
        self.blocked = ''
        return {
            'target': target,
            'target_code': order['code'],
            'target_name': order['name'],
            'entry': node['id'] if node else None,
            'entry_title': node['title'] if node else '',
            'basis': f'完整数电票号、单位和金额与流水 #{hint["bank"]} 及已核销收付款 #{hint["payment"]} 一致',
            'settlement_check': proof['digest'],
        }

    def diagnose(self, inv, kind, cutoff):
        """以当前原账独立试算一张票的上限。不把其他预览当成已经占用的余额。"""
        incoming = inv.direction == 'input'
        candidates = self._candidates(inv.direction, inv.partner)
        named, rest = self.references(inv)
        missing = unresolved_pos(rest) if incoming else []
        scoped = [
            row
            for row in candidates
            if (not inv.project_id or row['project'] == inv.project_id)
            and (not incoming or not kind or row['kind'] == kind)
            and (row['id'] in named or (not named and not missing))
        ]
        # 进项可以跨 PO 分摊，销项只能归一份销售合同。
        balances = [max(ZERO, row['remaining']) for row in scoped]
        available = sum(balances, ZERO) if incoming else max(balances, default=ZERO)
        gap = max(ZERO, inv.amount - available)

        def result(label, action):
            return {
                'category': label,
                'action_hint': action,
                'available': f'{available:.2f}',
                'gap': f'{gap:.2f}',
                'orders': len(scoped),
                **({'missing_pos': missing, 'partner': inv.partner_id} if missing else {}),
            }

        if cutoff and inv.invoice_date <= cutoff:
            return result('已锁账', '由财务核对所属期间及原凭证，勿重复登记。')
        if missing:
            return result('采购单号待查', '请核对票面原号、供应商、审批和应付。补齐原单后重新匹配，勿重复建单或付款。')
        if incoming and (period := billing_period(inv.note)):
            proof, issue = self._period_match(inv, kind, period)
            scoped = proof['net'] if proof else {}
            available = sum(proof['available'].values(), ZERO) if proof and not issue else ZERO
            gap = max(ZERO, inv.amount - available)
            return {
                **result('采购账期待核', issue or '请财务核对同月其他发票及已有归属。'),
                'billing_month': period if len(period) == 7 else '',
                'statement': proof['statement'] if proof else None,
            }
        if not candidates:
            return result(
                '缺少原单',
                '核对往来单位、历史采购和应付，查明是否为公司费用。'
                if incoming
                else '请销售核对客户、历史合同及签约状态。',
            )
        if (
            REFERENCE.search(rest)
            or not scoped
            or (named and len(scoped) != len(named))
            or any(r.get('unconfirmed_suffix') for r in scoped)
        ):
            return result(
                '单号或范围待核',
                '请采购核对原 PO、历史后缀、项目及采购类别。' if incoming else '请销售核对原合同号、客户和项目。',
            )
        if gap:
            if incoming:
                opened = sum((max(ZERO, r['open']) for r in scoped), ZERO)
                if opened >= inv.amount:
                    return result('待核对账或收货', '请采购核对月结复核、跨项目净收货和退货明细。')
            if not available:
                return result('没有剩余额度', '请财务先查原票、历史分摊及冲销，避免重复挂票。')
            return result(
                '额度不足',
                '核对已收票、退货和缺失的历史采购单。'
                if incoming
                else '销项不能跨合同拼凑金额，请核对合同和历次开票。',
            )
        if incoming:
            conflict = self._conflict(inv.partner, inv.note or '', inv.amount, inv.project_id, kind)
        else:
            conflict, _ = self._sale_reference(inv.partner, inv.note or '', inv.amount, inv.project_id, False)
        if conflict:
            return result('单号或范围待核', conflict)
        return result('候选待复核', '核对同批其他发票是否占用额度，再结合原件及 AI 建议确认。')

    def reserve(self, direction, partner, parts):
        # 只改变当前分析的副本，避免同批建议重复使用同一笔未开票余额。
        if direction == 'input':
            self._take(partner, parts)
        else:
            for row in self._candidates(direction, partner):
                row['remaining'] -= parts.get(row['id'], ZERO)

    def open_orders(self, direction, partner):
        """该单位还没开完（收完）票的单据数；为 0 说明这张发票本来就没有单据可关联。"""
        return sum(_open(order) > 0 for order in self._candidates(direction, partner))

    def _conflict(self, partner, note, amount, project, kind):
        """先核对明确的单号和项目，再按金额匹配。冲突不能降级成猜测其他单据。"""
        orders = self._candidates('input', partner)
        named = set()
        rest = note
        for row in orders:
            for code in (row['code'], row['source_po']):
                if code and len(code) >= 4 and mentions(note, code):
                    named.add(row['id'])
                    rest = re.sub(rf'(?<![A-Za-z0-9-]){re.escape(code)}(?![A-Za-z0-9-])', ' ', rest, flags=re.I)
        if missing := unresolved_pos(rest):
            return f'以下采购单号未匹配到同一供应商的有效原单（{"、".join(missing[:3])}），请核对原 PO。'
        if REFERENCE.search(rest):
            return '备注里的单号未全部对应，请核对供应商和原 PO。'
        eligible = {
            row['id']: row
            for row in orders
            if (not project or row['project'] == project) and (not kind or row['kind'] == kind)
        }
        if named - eligible.keys() or len({eligible[pk]['kind'] for pk in named}) > 1:
            return '单号涉及其他项目或采购类别，请人工核对。'
        if any(eligible[pk].get('unconfirmed_suffix') for pk in named):
            return '同一供应商有未确认归属的历史后缀单，请采购核对原 PO 后再关联。'
        if named and amount > sum((max(ZERO, eligible[pk]['remaining']) for pk in named), ZERO):
            if not any(eligible[pk]['monthly'] for pk in named):
                return '票面金额超过指定采购单的未收票余额，请核对已关联发票。'
        exact = set()
        for _, shares in self._confirmed(partner):
            parts = tuple(
                sorted(
                    (pk, value)
                    for pk, value in shares.items()
                    if value > 0 and pk in eligible and (not named or pk in named)
                )
            )
            if parts and sum(value for _, value in parts) == amount:
                exact.add(parts)
        if len(exact) > 1:
            return '多个对账批次金额相同且采购单不同，请核对发票对应的 PO。'
        if len(named) > 1:
            if exact:
                if {pk for pk, _ in next(iter(exact))} != named:
                    return '票面只对应部分指定采购单，请核对分摊。'
            elif (
                any(eligible[pk]['remaining'] <= 0 for pk in named)
                or sum(eligible[pk]['remaining'] for pk in named) != amount
            ):
                return '多张指定采购单的未收票余额与票面不符，请核对分摊。'
        return ''

    def _sale_reference(self, partner, note, amount, project, tax_preview):
        # 备注写了合同号或销售单号时，不能再把金额相等的另一份合同当成唯一结果。
        named = []
        rest = note
        for row in self._candidates('output', partner):
            if any(code and len(code) >= 4 and mentions(note, code) for code in row['names']):
                named.append(row)
                for code in row['names']:
                    if code and len(code) >= 4:
                        rest = re.sub(rf'(?<![A-Za-z0-9-]){re.escape(code)}(?![A-Za-z0-9-])', ' ', rest, flags=re.I)
        if REFERENCE.search(rest) or len(named) > 1:
            return '发票备注中的单号无法唯一对应，请核对原合同。', None
        # 旧税票导入支持按明确单号预填没有项目、未录合同金额的历史销售单。
        # 仅供导入人核对；不放宽存量巡检、自动办理或已开满合同的余额限制。
        if tax_preview and not project and named and named[0]['unpriced']:
            row = named[0]
            return '', {
                'target': row['id'],
                'target_code': row['code'],
                'target_name': row['name'],
                'entry': None,
                'entry_title': '',
                'basis': '备注单号唯一，历史合同金额为零，请核对',
            }
        if named and (named[0]['remaining'] < amount or (project and named[0]['project'] != project)):
            return '票面金额超出指定合同余额或项目不一致，请核对原合同。', None
        return '', None

    def suggest(self, direction, partner, note, amount, project=None, kind=None, *, tax_preview=False):
        """这张发票该挂哪里；分到几张采购单时带 allocations。project: 登记时已选的项目，只在这个项目里找。

        kind: 标准采购员、非标采购员登记的，只在他那一类里找。
        """
        note = note or ''
        if direction == 'input':
            # 自动收件、税票导入和采购复核只登记原票，显式月份交由财务归单时按当前对账快照重查。
            if billing_period(note):
                self.blocked = '备注含采购账期，请到发票台账按月核对原单。'
                return None
            self.blocked = self._conflict(partner, note, amount, project, kind)
        else:
            self.blocked, legacy = self._sale_reference(partner, note, amount, project, tax_preview)
            if legacy:
                return legacy
        if self.blocked:
            return None
        whole = self._from_confirmed(partner, note, amount, project, kind, whole=True) if direction == 'input' else None
        if whole:
            return whole
        found = self.find(direction, partner, note, amount, kind, project=project)
        if found and (not project or found['project'] == project):
            return {
                'target': found['id'],
                'target_code': found['code'],
                'target_name': found['name'],
                'entry': found['entry'],
                'entry_title': found['entry_title'],
                'basis': found['basis'],
            }
        if direction != 'input':
            return None
        parts = None if project else self.find_many(direction, partner, note, amount)
        if parts:
            if any(part.get('original') for part in parts):
                return _shared(parts, '原 PO 对应各项目的净收货未收票余额合计等于票面')
            return _shared(parts, '备注写了这几张采购单号，未收票余额合计等于票面')
        return self._from_confirmed(partner, note, amount, project, kind, whole=False)

    def _from_confirmed(self, partner, note, amount, project, kind, *, whole):
        """按已对账未开票的金额分到采购单；标准件、非标件各对各的账，一张票只分给其中一类。

        whole: 只认正好等于某个月（或全部月份合计）的；否则票面不超过已对账未开票合计的，从最早的月份开始分。
        """
        orders = {order['id']: order for order in self._candidates('input', partner)}
        named = {
            pk
            for pk, order in orders.items()
            if any(name and len(name) >= 4 and mentions(note, name) for name in (order['code'], order['source_po']))
        }
        found = [
            result
            for current in ([kind] if kind else ['standard', 'custom'])
            if (result := self._fit(partner, note, amount, project, current, orders, named, whole=whole))
        ]
        if len(found) != 1:
            return None
        if not whole and not kind and not named and len({o['kind'] for o in orders.values() if _open(o) > 0}) > 1:
            # 两类都还有没收的票，光凭“金额不超过”分不清是哪一类的。
            return None
        first, parts, basis = found[0]
        self._take(partner, parts, first)
        return _shared(
            [
                {'id': pk, 'code': orders[pk]['code'], 'name': orders[pk]['name'], 'amount': part}
                for pk, part in parts.items()
            ],
            basis,
        )

    def _fit(self, partner, note, amount, project, kind, orders, named, *, whole):
        months = []
        for month, shares in self._confirmed(partner):
            shares = {
                pk: left
                for pk, left in sorted(shares.items())
                if left > 0
                and pk in orders
                and orders[pk]['kind'] == kind
                and (not named or pk in named)
                and (not project or orders[pk]['project'] == project)
            }
            if shares:
                months.append((month, shares))
        total = sum((sum(shares.values()) for _, shares in months), ZERO)
        first = None
        if whole:
            exact = next(((month, shares) for month, shares in months if sum(shares.values()) == amount), None)
            if exact:
                first, parts = exact
                basis = f'金额等于 {first} 已对账未开票金额'
            elif months and total == amount:
                parts, basis = _merge(months, amount), '金额等于全部已对账未开票金额'
            else:
                return None
        else:
            if not months or total < amount or (REFERENCE.search(note) and not named):
                # 超过对账确认的金额，或备注写了别的单号，都要人看。
                return None
            parts, basis = _merge(months, amount), '在已对账未开票金额以内，从最早的对账月份开始分'
        return first, parts, basis

    def why_not(self, partner, amount):
        """进项发票没有自动关联的原因；该供应商没有待收票的采购单时返回空串。"""
        if self.blocked:
            return self.blocked
        waiting = [order for order in self._candidates('input', partner) if order['open'] > 0]
        if not waiting:
            return ''
        confirmed = sum((sum(shares.values()) for _, shares in self._confirmed(partner)), ZERO)
        if confirmed and amount > confirmed:
            return f'票面 {amount:.2f} 元大于已对账未开票金额 {confirmed:.2f} 元，请和供应商核对'
        if not confirmed and any(order['monthly'] for order in waiting):
            return '采购还没有和这家供应商对账，完成月度对账后自动关联'
        if len({order['kind'] for order in waiting}) > 1:
            return '标准件、非标件都有没收的票，分不清是哪一类，请点“关联单据”选择'
        return '对不准是哪张采购单，请点“关联单据”选择'

    def find(self, direction, partner, note, amount, kind=None, *, project=None):
        """返回 {'id', 'code', 'name', 'entry', 'entry_title', 'basis'}，不能唯一确定时返回 None。"""
        candidates = self._candidates(direction, partner)
        if direction == 'input' and any(
            c.get('source_po') and mentions(note or '', c['source_po']) for c in candidates
        ):
            # 备注写的是整张外部 PO，不能把票面金额都记在第一个项目上。
            return None
        if project:
            candidates = [c for c in candidates if c['project'] == project]
        if kind:
            candidates = [c for c in candidates if c.get('kind') == kind]
        order, basis = self._choose(direction, candidates, note or '', amount)
        if order is None:
            return None
        exact = [node for node in order['nodes'] if node['amount'] == amount]
        node = exact[0] if len(exact) == 1 else None
        if node:
            order['nodes'].remove(node)
        if direction == 'input':
            self._take(partner, {order['id']: amount})
        else:
            order['remaining'] -= amount
        return {
            'id': order['id'],
            'project': order['project'],
            'code': order['code'],
            'name': order['name'],
            'entry': node['id'] if node else None,
            'entry_title': node['title'] if node else '',
            'basis': basis,
        }

    def find_many(self, direction, partner, note, amount):
        """供应商几张采购单合开一张票：备注写明了每张单号，且未收票余额合计正好等于票面才给出。"""
        if direction != 'input':
            return None
        candidates = self._candidates(direction, partner)
        named = [
            c
            for c in candidates
            if any(code and len(code) >= 4 and mentions(note or '', code) for code in (c['code'], c['source_po']))
        ]
        if (
            not 2 <= len(named) <= 200
            or len({c['kind'] for c in named}) != 1
            or any(c['remaining'] <= 0 or c.get('unconfirmed_suffix') for c in named)
            or sum(c['remaining'] for c in named) != amount
        ):
            return None
        parts = [
            {'id': c['id'], 'code': c['code'], 'amount': c['remaining'], 'original': c['source_po']}
            for c in sorted(named, key=lambda c: c['id'])
        ]
        self._take(partner, {part['id']: part['amount'] for part in parts})
        return parts

    @staticmethod
    def _choose(direction, candidates, note, amount):
        named = [c for c in candidates if any(name and len(name) >= 4 and mentions(note, name) for name in c['names'])]
        if len(named) == 1:
            if named[0]['remaining'] < amount:
                return None, ''  # 月结的先对账，金额也不能超过对账确认的。
            return named[0], '备注中写有单号'
        same = [
            c
            for c in named or candidates
            if _open(c) >= amount
            and (amount in (c['remaining'], _open(c)) or any(node['amount'] == amount for node in c['nodes']))
        ]
        output = direction == 'output'
        if len(same) == 1:
            if same[0]['remaining'] < amount:
                return None, ''
            return same[0], '金额与未开票的收款节点或合同余额一致' if output else '金额与采购单未收票余额一致'
        still_open = [c for c in candidates if _open(c) > 0]
        if named or len(still_open) != 1 or still_open[0]['remaining'] < amount:
            return None, ''
        if still_open[0]['contract'] and REFERENCE.search(note):
            # 备注写了别的合同号 / 订单号，说明多半不是这一张，不能因为只剩一张就挂上去。
            return None, ''
        return still_open[0], '该客户仅有这一张未开完票的合同' if output else '该供应商仅有这一张未收完票的采购单'
