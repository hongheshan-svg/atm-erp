"""入库、领料单据的反审与红冲：库存、成本、应付和采购数量回滚，原单保留，权限与判定方式。"""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.business.models import Entry, IssueSlip, PurchaseOrder, Stock, StockMove, StockReversal
from apps.core.models import AuditLog, Company

from .test_commercial_chain import TODAY, BusinessFixtures


class ReversalFixtures(BusinessFixtures):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.set_bom(self.project)

    def set_bom(self, project, quantity='5'):
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {
                'expected_revision': self.bom_version(project.pk),
                'lines': [{'item': self.item.pk, 'quantity': quantity}],
            },
        )

    def stock(self):
        row = Stock.objects.get(item=self.item)
        return row.quantity, row.value

    def next_month(self):
        """把办理日期推到下个月，单据随之跨月。"""
        today = timezone.localdate()
        later = (today.replace(day=1) + timedelta(days=32)).replace(day=3)
        return mock.patch('apps.business.services.document_reversal.timezone.localdate', self.localdate(later))

    @staticmethod
    def localdate(today):
        real = timezone.localdate
        return lambda value=None, *args, **kwargs: today if value is None else real(value, *args, **kwargs)


class SlipReversalTests(ReversalFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.post(
            'admin',
            'stocks/opening/',
            {'item': self.item.pk, 'quantity': '10', 'unit_cost': '20', 'reason': '期初确认'},
        )

    def issue(self, quantity='4', role='warehouse', **extra):
        stock = Stock.objects.get(item=self.item)
        data = {'project': self.project.pk, 'lines': [{'stock': stock.pk, 'quantity': quantity}], **extra}
        return self.post(role, 'stocks/bom-issue/', data)['slip']

    def reverse(self, slip, role='warehouse', mode='reverse', status=200, **kwargs):
        data = {'mode': mode, 'reason': '数量填错'}
        return self.post(role, f'issue-slips/{slip}/reverse/', data, status=status, **kwargs)

    def check(self, slip, role='warehouse'):
        return self.get(role, f'issue-slips/{slip}/reverse-check/')

    def test_reverse_restores_stock_cost_and_demand_and_keeps_the_original(self):
        slip = self.issue()
        self.assertEqual(self.stock(), (Decimal('6'), Decimal('120')))
        preview = self.check(slip)
        self.assertTrue(preview['allowed'], preview)
        self.assertEqual((preview['mode'], preview['lines'][0]['quantity']), ('reverse', '4'))
        self.post('warehouse', f'issue-slips/{slip}/reverse/', {'mode': 'reverse', 'reason': ''}, status=400)
        self.reverse(slip)
        self.assertEqual(self.stock(), (Decimal('10'), Decimal('200')))
        demand = self.get('purchaser', f'projects/{self.project.pk}/demand/')['lines'][0]
        self.assertEqual(Decimal(demand['issued']), 0)
        detail = self.get('warehouse', f'issue-slips/{slip}/')
        self.assertEqual((detail['reversal_label'], detail['reversal_reason']), ('已反审', '数量填错'))
        self.assertEqual(detail['reversed_by_name'], 'warehouse')
        self.assertEqual(Decimal(detail['lines'][0]['quantity']), 4)
        move = self.get('warehouse', 'moves/', {'kind': 'issue'})['results'][0]
        self.assertTrue(move['reversed'])
        self.assertEqual(AuditLog.objects.filter(operation='stock.reverse_slip').count(), 1)
        self.reverse(slip, status=409)
        self.assertEqual(self.stock(), (Decimal('10'), Decimal('200')))

    def test_reissue_links_the_new_slip_once_and_may_move_to_another_project(self):
        slip = self.issue()
        other = self.active_project()
        self.set_bom(other)
        stock = Stock.objects.get(item=self.item)
        data = {'project': other.pk, 'lines': [{'stock': stock.pk, 'quantity': '3'}], 'replaces': slip}
        self.post('warehouse', 'stocks/bom-issue/', data, status=409)
        self.reverse(slip)
        new = self.post('warehouse', 'stocks/bom-issue/', data)
        self.assertEqual(IssueSlip.objects.get(pk=new['slip']).replaces_id, slip)
        detail = self.get('warehouse', f'issue-slips/{slip}/')
        self.assertEqual((detail['replacement'], detail['replacement_code']), (new['slip'], new['slip_code']))
        self.assertEqual(self.get('warehouse', f'issue-slips/{new["slip"]}/')['replaces_code'], detail['code'])
        self.post('warehouse', 'stocks/bom-issue/', data, status=409)

    def test_partly_returned_slip_is_red_reversed_by_an_approver_to_the_cent(self):
        Stock.objects.filter(item=self.item).update(value=Decimal('100.01'))
        slip = self.issue('3')
        move = StockMove.objects.get(slip_id=slip)
        self.post('warehouse', f'moves/{move.pk}/return-material/', {'quantity': '1', 'reason': '余料'})
        preview = self.check(slip)
        self.assertEqual((preview['mode'], preview['mode_reasons']), ('red', ['已有退料']))
        self.assertFalse(preview['allowed'])
        self.reverse(slip, mode='red', status=403)
        # 按反审确认、实际已变成红冲时要求重新确认。
        self.reverse(slip, role='manager', mode='reverse', status=409)
        self.reverse(slip, role='manager', mode='red')
        self.assertEqual(self.stock(), (Decimal('10'), Decimal('100.01')))
        self.assertEqual(StockReversal.objects.get().mode, 'red')

    def test_cross_month_or_locked_slip_is_red_and_dated_today(self):
        slip = self.issue()
        with self.next_month():
            self.assertEqual(self.check(slip, 'manager')['mode'], 'red')
            self.reverse(slip, status=403)
        Company.objects.update_or_create(pk=1, defaults={'locked_through': timezone.localdate()})
        self.assertEqual(self.check(slip, 'manager')['mode'], 'red')

    def test_warehouse_only_reverses_own_slip_and_others_are_denied(self):
        slip = self.issue(role='admin')
        self.assertIn('本人经手', self.check(slip)['problems'][0])
        self.reverse(slip, status=403)
        for role in ('purchaser', 'finance'):
            self.reverse(slip, role=role, status=403)
        self.reverse(slip, role='manager')

    def test_fully_returned_slip_has_nothing_to_reverse(self):
        slip = self.issue()
        move = StockMove.objects.get(slip_id=slip)
        self.post('warehouse', f'moves/{move.pk}/return-material/', {'quantity': '4', 'reason': '余料'})
        self.assertIn('全部退回', self.check(slip, 'manager')['problems'][0])
        self.reverse(slip, role='manager', mode='red', status=409)

    def test_material_delivered_with_equipment_cannot_be_reversed(self):
        slip = self.issue('5')
        with (
            mock.patch('apps.business.services.execution.shipped_quantity', return_value=1),
            mock.patch(
                'apps.business.services.execution.delivered_materials', return_value={self.item.pk: Decimal('5')}
            ),
        ):
            self.assertIn('已随设备交付', self.check(slip)['problems'][0])
            self.reverse(slip, status=409)
        self.assertEqual(self.stock()[0], Decimal('5'))


class ReceiptReversalTests(ReversalFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.order = self.purchase(self.project)
        self.url = f'purchases/{self.order.pk}/'
        self.line = self.order.lines.get()

    def receive(self, quantity, **row):
        data = {'lines': [{'line': self.line.pk, 'quantity': quantity, **row}]}
        self.post('warehouse', self.url + 'receive/', data)
        return StockMove.objects.filter(kind='receipt').latest('pk')

    def check(self, role='warehouse'):
        return self.get(role, self.url + 'reverse-receipts/')['receipts']

    def reverse(self, *moves, role='warehouse', mode='reverse', status=200):
        data = {'receipts': [{'id': move.pk, 'mode': mode} for move in moves], 'reason': '数量填错'}
        return self.post(role, self.url + 'reverse-receipts/', data, status=status)

    def test_one_receipt_is_reversed_and_received_again(self):
        first, second = self.receive('3'), self.receive('2')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'received')
        self.assertEqual([row['problems'] for row in self.check()], [[], []])
        self.reverse(second)
        self.order.refresh_from_db()
        self.line.refresh_from_db()
        self.assertEqual((self.order.status, self.line.received_quantity), ('partial', Decimal('3')))
        self.assertEqual(self.stock(), (Decimal('3'), Decimal('300')))
        entry = Entry.objects.get(purchase=self.order)
        self.assertEqual((entry.amount, entry.credit_amount, entry.cancelled), (Decimal('500'), 0, False))
        reversal = StockMove.objects.get(kind='receipt_reversal')
        self.assertEqual((reversal.source_id, reversal.supplier_credit), (second.pk, Decimal('200')))
        self.assertEqual([row['id'] for row in self.check()], [first.pk])
        self.reverse(second, status=409)
        self.reverse(first)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'approved')
        self.receive('5')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'received')
        history = self.get('purchaser', self.url + 'handling-history/')['results']
        self.assertIn('purchase.reverse_receipts', [row['operation'] for row in history])

    def test_fractional_receipts_stay_exact_after_reversal(self):
        from apps.business.services.monthly import entry_totals

        type(self.line).objects.filter(pk=self.line.pk).update(unit_price=Decimal('0.33'))
        self.receive('1.5')
        middle = self.receive('1.5')
        self.receive('1')
        self.reverse(middle)
        self.receive('1.5')
        entry = Entry.objects.get(purchase=self.order)
        month = timezone.localdate().strftime('%Y-%m')
        self.assertEqual(entry_totals(entry, month)['received'], '1.32')

    def test_issued_goods_returned_goods_and_concessions_block(self):
        receipt = self.receive('5')
        stock = Stock.objects.get(item=self.item)
        self.post('warehouse', 'stocks/issue/', {'project': self.project.pk, 'stock': stock.pk, 'quantity': '2'})
        self.assertIn('现有库存 3', self.check()[0]['problems'][0])
        self.reverse(receipt, status=409)
        issue = StockMove.objects.get(kind='issue')
        self.post('warehouse', f'moves/{issue.pk}/return-material/', {'quantity': '2', 'reason': '退料'})
        self.post('warehouse', f'moves/{receipt.pk}/return-purchase/', {'quantity': '1', 'reason': '退货'})
        self.assertIn('采购退货', self.check()[0]['problems'][0])
        self.reverse(receipt, status=409)

    def test_concession_receipt_is_left_to_the_whole_order_reversal(self):
        self.post(
            'warehouse',
            self.url + 'receive/',
            {'lines': [{'line': self.line.pk, 'quantity': '0', 'pending_quantity': '5'}]},
        )
        row = {'line': self.line.pk, 'quantity': '5', 'concession_price': '80', 'concession_reason': '外观划伤'}
        self.post('warehouse', self.url + 'quality-accept/', {'lines': [row]})
        self.assertIn('让步接收', self.check()[0]['problems'][0])

    def test_paid_order_needs_red_reversal_by_an_approver(self):
        receipt = self.receive('5')
        entry = Entry.objects.get(purchase=self.order)
        statement = self.reconciliation_data(entry, prepayment=True)
        self.post(
            'finance', f'entries/{entry.pk}/pay/', {'amount': '100', 'date': TODAY, 'reason': '付款', **statement}
        )
        row = self.check('manager')[0]
        self.assertEqual((row['mode'], row['mode_reasons'], row['problems']), ('red', ['本单已有付款'], []))
        self.reverse(receipt, mode='red', status=403)
        self.reverse(receipt, role='manager', mode='reverse', status=409)
        self.reverse(receipt, role='manager', mode='red')
        self.assertEqual(self.stock(), (Decimal('0'), Decimal('0')))

    def test_settlement_statement_blocks_until_voided(self):
        receipt = self.receive('5')
        statement = self.reconciliation_data(Entry.objects.get(purchase=self.order))
        self.assertIn('对账单', self.check()[0]['problems'][0])
        self.reverse(receipt, status=409)
        self.post('finance', f'reconciliations/{statement["reconciliation"]}/void/', {'reason': '收货有误'})
        self.reverse(receipt)

    def test_warehouse_requests_cross_month_red_reversal_for_manager(self):
        m1, m2 = self.receive('2'), self.receive('3')
        request = {'kind': 'receipt', 'receipts': [m1.pk], 'reason': '实际到货数量录错'}
        role = 'purchase_manager'
        with self.next_month():
            self.post('purchaser', self.url + 'request-reversal/', request, status=403)
            self.post('warehouse', self.url + 'request-reversal/', request, key='request-one')
            self.post('warehouse', self.url + 'request-reversal/', request, key='request-one')
            self.post('warehouse', self.url + 'request-reversal/', request, status=409)
            self.assertEqual(self.stock()[0], 5)
            pending = self.get(role, 'workbench/', {'bucket': 'approvals'})['approvals']
            self.assertEqual(pending['count'], 1)
            review = pending['results'][0]['reversal_request']
            self.assertTrue(review['can_review'])
            self.assertEqual(review['receipts'], [m1.pk])
            self.assertFalse(self.get('warehouse', self.url)['reversal_request']['can_review'])
            self.assertEqual(self.get(role, 'purchases/', {'pending_reversal': 'true'})['count'], 1)
            self.reverse(m2, role=role, mode='red', status=409)
            data = {'request_id': review['id'], 'reason': '已核实', 'receipts': [{'id': m2.pk, 'mode': 'red'}]}
            self.post(role, self.url + 'reverse-receipts/', data, status=409)
            data['receipts'][0]['id'] = m1.pk
            self.post('warehouse', self.url + 'reverse-receipts/', data, status=403)
            self.post(role, self.url + 'reverse-receipts/', data, key='review-one')
            self.post(role, self.url + 'reverse-receipts/', data, key='review-one')
            self.assertEqual(self.stock()[0], 3)
            self.assertEqual(StockReversal.objects.get(receipt=m1).mode, 'red')
            self.assertEqual(self.get(role, 'workbench/', {'bucket': 'approvals'})['approvals']['count'], 0)
            self.assertEqual(self.get(role, 'purchases/', {'pending_reversal': 'true'})['count'], 0)
            self.assertIsNone(self.get(role, self.url)['reversal_request'])

    def test_reversal_count_and_priority_before_workbench_pagination(self):
        self.receive('5')
        ordinary = self.purchase(self.project, approve=False, over_bom_reason='额外备料')
        later = self.purchase(self.project, over_bom_reason='另一张采购单')
        self.post('warehouse', f'purchases/{later.pk}/request-reversal/', {'kind': 'order', 'reason': '数量有误'})
        params = {'bucket': 'approvals', 'page_size': 1}
        first = self.get('purchase_manager', 'workbench/', params)['approvals']
        self.assertEqual((first['count'], first['reversal_count']), (2, 1))
        self.assertEqual(first['results'][0]['id'], later.pk)
        second = self.get('purchase_manager', 'workbench/', {**params, 'approvals_page': 2})['approvals']
        self.assertEqual(second['results'][0]['id'], ordinary.pk)
        self.assertEqual(second['reversal_count'], 1)

    def test_whole_order_request_reject_stale_and_independent_review(self):
        self.receive('5')
        request = {'kind': 'order', 'reason': '采购数量有误'}
        self.post('warehouse', self.url + 'request-reversal/', request)
        pending = self.get('manager', self.url)['reversal_request']
        decision = {'reason': '核对数量', 'request_id': pending['id']}
        self.post('manager', self.url + 'reject-reversal/', decision)
        self.assertEqual(self.stock()[0], 5)
        self.post('warehouse', self.url + 'request-reversal/', request)
        self.post('purchase_manager', self.url + 'unapprove/', decision, status=409)
        decision['request_id'] = self.get('manager', self.url)['reversal_request']['id']
        user = self.users['warehouse']
        user.additional_roles = ['purchase_manager']
        user.save()
        self.assertEqual(self.get('warehouse', 'workbench/', {'bucket': 'approvals'})['approvals']['reversal_count'], 0)
        self.post('warehouse', self.url + 'unapprove/', decision, status=403)
        self.post('purchase_manager', self.url + 'unapprove/', decision)
        self.assertEqual(self.stock()[0], 0)
        self.assertTrue(Entry.objects.get(purchase=self.order).cancelled)
        self.assertIsNone(self.get('manager', self.url)['reversal_request'])

    def test_cross_month_receipt_and_foreign_receipts_are_controlled(self):
        receipt = self.receive('5')
        with self.next_month():
            self.assertEqual(self.check()[0]['mode'], 'red')
            self.reverse(receipt, mode='red', status=403)
        other = self.purchase(self.active_project())
        data = {'receipts': [{'id': receipt.pk, 'mode': 'reverse'}], 'reason': '数量填错'}
        self.post('warehouse', f'purchases/{other.pk}/reverse-receipts/', data, status=409)
        for role in ('purchaser', 'finance'):
            self.reverse(receipt, role=role, status=403)
        self.assertEqual(PurchaseOrder.objects.get(pk=self.order.pk).status, 'received')
