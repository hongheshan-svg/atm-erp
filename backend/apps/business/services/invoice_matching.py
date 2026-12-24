"""发票自动匹配销售单 / 采购单：只认同一往来单位，且只有唯一结果才给出，并写明匹配依据。

依次按：备注里的单号 → 金额等于未开票的收款节点或整单未开票余额 → 该单位仅有一张未开完票的单据。
同一批发票共用一个 Matcher，前面匹配掉的节点和余额不会再分给后面的发票。
"""

import re
from decimal import Decimal

from django.db.models import Q, Sum

from ..models import Entry, Invoice, PurchaseOrder, SalesOrder

ZERO = Decimal('0')
OPEN_PURCHASE = ('draft', 'submitted', 'cancelled')
REFERENCE = re.compile(r'(?:P\.?O|合同|订单)(?:编?号)?[^A-Za-z0-9]{0,4}[A-Za-z0-9][A-Za-z0-9-]{4,}', re.I)


def mentions(note, name):
    return re.search(rf'(?<![A-Za-z0-9-]){re.escape(name)}(?![A-Za-z0-9-])', note, re.I)


def _invoiced(query, field):
    rows = Invoice.objects.filter(query, void_reason='').values(field).annotate(total=Sum('amount'))
    return {row[field]: row['total'] for row in rows}


class Matcher:
    def __init__(self):
        self.cache = {}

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
                'name': sale.name,
                'contract': sale.contract_number or '',
                'names': [sale.code, sale.contract_number, sale.project.code if sale.project_id else ''],
                'remaining': sale.contract_amount - invoiced.get(sale.pk, ZERO),
                'nodes': nodes.get(sale.project_id, []),
            }
            for sale in sales
        ]

    def _purchases(self, partner):
        purchases = list(
            PurchaseOrder.objects.filter(supplier=partner, entry__isnull=False)
            .exclude(status__in=OPEN_PURCHASE)
            .select_related('entry', 'project')
        )
        # 采购发票登记时总会带出应付款项，按款项统计即可覆盖挂采购单和只挂款项两种情况。
        from .monthly import invoiced_totals

        invoiced = invoiced_totals(order.pk for order in purchases)
        return [
            {
                'id': order.pk,
                'code': order.code,
                'name': order.project.name,
                'contract': order.code,
                'source_po': order.source_po,
                'names': [order.code],
                'remaining': order.entry.amount - order.entry.credit_amount - invoiced.get(order.pk, ZERO),
                'nodes': [],
            }
            for order in purchases
        ]

    def _candidates(self, direction, partner):
        key = (direction, partner.pk)
        if key not in self.cache:
            self.cache[key] = self._sales(partner) if direction == 'output' else self._purchases(partner)
        return self.cache[key]

    def open_orders(self, direction, partner):
        """该单位还没开完（收完）票的单据数；为 0 说明这张发票本来就没有单据可关联。"""
        return sum(order['remaining'] > 0 for order in self._candidates(direction, partner))

    def find(self, direction, partner, note, amount):
        """返回 {'id', 'code', 'name', 'entry', 'entry_title', 'basis'}，不能唯一确定时返回 None。"""
        candidates = self._candidates(direction, partner)
        if direction == 'input' and any(
            c.get('source_po') and mentions(note or '', c['source_po']) for c in candidates
        ):
            # 备注写的是整张外部 PO，不能把票面金额都记在第一个项目上。
            return None
        order, basis = self._choose(direction, candidates, note or '', amount)
        if order is None:
            return None
        exact = [node for node in order['nodes'] if node['amount'] == amount]
        node = exact[0] if len(exact) == 1 else None
        if node:
            order['nodes'].remove(node)
        order['remaining'] -= amount
        return {
            'id': order['id'],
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
        if any(c['source_po'] and mentions(note or '', c['source_po']) for c in candidates):
            return None
        named = [c for c in candidates if len(c['code']) >= 4 and mentions(note or '', c['code'])]
        if len(named) < 2 or any(c['remaining'] <= 0 for c in named) or sum(c['remaining'] for c in named) != amount:
            return None
        parts = [{'id': c['id'], 'code': c['code'], 'amount': c['remaining']} for c in named]
        for order in named:
            order['remaining'] = ZERO
        return parts

    @staticmethod
    def _choose(direction, candidates, note, amount):
        named = [c for c in candidates if any(name and len(name) >= 4 and mentions(note, name) for name in c['names'])]
        if len(named) == 1:
            return named[0], '备注中写有单号'
        same = [
            c
            for c in named or candidates
            if c['remaining'] >= amount
            and (c['remaining'] == amount or any(node['amount'] == amount for node in c['nodes']))
        ]
        output = direction == 'output'
        if len(same) == 1:
            return same[0], '金额与未开票的收款节点或合同余额一致' if output else '金额与采购单未收票余额一致'
        still_open = [c for c in candidates if c['remaining'] > 0]
        if named or len(still_open) != 1 or still_open[0]['remaining'] < amount:
            return None, ''
        if still_open[0]['contract'] and REFERENCE.search(note):
            # 备注写了别的合同号 / 订单号，说明多半不是这一张，不能因为只剩一张就挂上去。
            return None, ''
        return still_open[0], '该客户仅有这一张未开完票的合同' if output else '该供应商仅有这一张未收完票的采购单'
