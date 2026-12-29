import uuid
from decimal import Decimal

from django.test import TestCase

from apps.business.models import (
    BOMLine,
    Entry,
    ExpenseClaim,
    Inquiry,
    Partner,
    PurchaseOrder,
    ReservationRelease,
    Stock,
)

from .test_commercial_chain import TODAY, BusinessFixtures


class ControlFixtures(BusinessFixtures):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.revise_bom(self.project, '5')

    def revise_bom(self, project, quantity, unit=''):
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {
                'expected_revision': self.bom_version(project.pk),
                'lines': [{'item': self.item.pk, 'quantity': quantity, 'assembly_unit': unit}],
            },
        )

    def rules(self, **values):
        current = {
            key: value
            for key, value in self.get('admin', 'procurement-rules/').items()
            if key
            in {
                'second_approval_amount',
                'invoice_match',
                'invoice_tolerance',
                'reserve_lead_days',
                'payment_separation_amount',
            }
        }
        return self.clients['admin'].post('/api/business/procurement-rules/', {**current, **values}, format='json')

    def draft(self, qty='5', price='100', project=None, supplier=None, bom=None):
        project = project or self.project
        data = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': (supplier or self.supplier).pk,
                'due_date': TODAY,
                'lines': [
                    {
                        'item': self.item.pk,
                        'quantity': qty,
                        'unit_price': price,
                        **({'bom_line': bom.pk} if bom else {}),
                    }
                ],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{data["id"]}/submit/')
        return PurchaseOrder.objects.get(pk=data['id'])

    def receive(self, purchase, qty='5'):
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': qty}], 'reason': '到货'},
        )


class TieredApprovalTests(ControlFixtures, TestCase):
    """金额达到二级审批线：一级审批后仍待批准，须另一位经理终审。"""

    def test_second_approval_by_another_manager(self):
        self.assertEqual(
            self.clients['manager'].post('/api/business/procurement-rules/', {}, format='json').status_code, 403
        )
        self.assertEqual(self.rules(second_approval_amount='300').status_code, 200)
        purchase = self.draft(qty='4.5')
        self.post('purchase_manager', f'purchases/{purchase.pk}/approve/', {'reason': '价格已核'})
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        self.assertEqual(purchase.first_approved_by, self.users['purchase_manager'])
        row = self.get('purchase_manager', f'purchases/{purchase.pk}/')
        self.assertEqual(
            row['first_approved_by_name'], self.users['purchase_manager'].display_name or 'purchase_manager'
        )
        self.assertFalse(row['can_approve'])

        # 工作台「待批准采购」与可否批准同一口径：一审人不再看到，能终审的经理看得到。
        def pending(role):
            data = self.get(role, 'workbench/', {'bucket': 'approvals'})
            return [row['id'] for row in data['approvals']['results']]

        self.assertNotIn(purchase.pk, pending('purchase_manager'))
        self.assertIn(purchase.pk, pending('manager'))
        self.post('purchase_manager', f'purchases/{purchase.pk}/approve/', status=403)
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'approved')
        small = self.draft(qty='0.5')
        self.post('purchase_manager', f'purchases/{small.pk}/approve/')
        small.refresh_from_db()
        self.assertEqual(small.status, 'approved')

    def test_first_approver_cannot_finalize_and_admin_cannot_approve(self):
        self.rules(second_approval_amount='300')
        purchase = self.draft()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.post('manager', f'purchases/{purchase.pk}/approve/', status=403)
        self.post('admin', f'purchases/{purchase.pk}/approve/', status=403)
        self.post('general_manager', f'purchases/{purchase.pk}/approve/')
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'approved')


class PaymentSeparationTests(ControlFixtures, TestCase):
    """审付分离：达到金额的采购单、报销单，批准人本人不能再付款；其他财务照常，留空即关闭。"""

    def pay(self, role, entry):
        return self.clients[role].post(
            f'/api/business/entries/{entry.pk}/pay/',
            {'amount': '100.00', 'date': TODAY},
            format='json',
            HTTP_IDEMPOTENCY_KEY=f'sep-{role}-{uuid.uuid4()}',
        )

    def test_default_threshold_and_validation(self):
        self.assertEqual(self.get('admin', 'procurement-rules/')['payment_separation_amount'], '50000.00')
        response = self.rules(payment_separation_amount='0')
        self.assertEqual(response.status_code, 400, response.data)

    def test_purchase_approver_cannot_pay_large_purchase(self):
        self.rules(payment_separation_amount='400')
        self.users['general_manager'].additional_roles = ['finance']
        self.users['general_manager'].save(update_fields=['additional_roles'])
        purchase = self.draft()  # 5 × 100 = 500，达到 400
        self.post('general_manager', f'purchases/{purchase.pk}/approve/')
        entry = Entry.objects.get(purchase=purchase)
        blocked = self.pay('general_manager', entry)
        self.assertEqual(blocked.status_code, 409, blocked.data)
        self.assertIn('审付分离金额', str(blocked.data))
        # 另一位财务不受此规则限制，继续走原有校验（采购付款须先对账）
        other = self.pay('finance', entry)
        self.assertNotIn('审付分离金额', str(other.data))
        self.assertIn('必须先完成对账', str(other.data))
        # 留空即关闭：批准人本人也回到原有校验
        self.rules(payment_separation_amount='')
        self.assertNotIn('审付分离金额', str(self.pay('general_manager', entry).data))

    def test_small_purchase_below_threshold_is_not_separated(self):
        self.rules(payment_separation_amount='600')
        self.users['general_manager'].additional_roles = ['finance']
        self.users['general_manager'].save(update_fields=['additional_roles'])
        purchase = self.draft()
        self.post('general_manager', f'purchases/{purchase.pk}/approve/')
        entry = Entry.objects.get(purchase=purchase)
        self.assertNotIn('审付分离金额', str(self.pay('general_manager', entry).data))

    def test_claim_approver_cannot_pay_own_large_claim(self):
        self.rules(payment_separation_amount='500')
        claim = ExpenseClaim.objects.create(
            code='BX-SEP-1',
            applicant=self.users['member'],
            expense_date=TODAY,
            amount=Decimal('800.00'),
            title='客户现场差旅',
            status=ExpenseClaim.Status.APPROVED,
            approver=self.users['admin'],
        )
        url = f'/api/business/expense-claims/{claim.pk}/pay/'
        blocked = self.clients['admin'].post(url, {}, format='json', HTTP_IDEMPOTENCY_KEY='sep-claim-1')
        self.assertEqual(blocked.status_code, 409, blocked.data)
        self.assertIn('本报销单金额 800.00 元达到审付分离金额 500.00 元', str(blocked.data))
        paid = self.clients['finance'].post(url, {}, format='json', HTTP_IDEMPOTENCY_KEY='sep-claim-2')
        self.assertEqual(paid.status_code, 200, paid.data)
        claim.refresh_from_db()
        self.assertEqual((claim.status, claim.paid_by_id), ('paid', self.users['finance'].pk))


class PriceAgreementTests(ControlFixtures, TestCase):
    """协议价：采购经理维护，下单参考价能看到，高于协议价批准时须写原因。"""

    def test_agreement_hint_and_approval_reason(self):
        payload = {'supplier': self.supplier.pk, 'item': self.item.pk, 'unit_price': '80', 'valid_from': '2026-01-01'}
        self.post('purchaser', 'price-agreements/', payload, status=403)
        created = self.post('purchase_manager', 'price-agreements/', payload, status=201)
        self.post('purchase_manager', 'price-agreements/', {**payload, 'valid_from': '2026-06-01'}, status=409)
        history = self.get('purchaser', f'items/{self.item.pk}/price-history/')
        self.assertEqual(history['agreements'][0]['unit_price'], '80.00')
        purchase = self.draft()
        response = self.clients['manager'].post(
            f'/api/business/purchases/{purchase.pk}/approve/', {}, format='json', HTTP_IDEMPOTENCY_KEY='agr-1'
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('协议价', str(response.data))
        self.post('manager', f'purchases/{purchase.pk}/approve/', {'reason': '急单加价'})
        self.post('purchase_manager', f'price-agreements/{created["id"]}/remove/', {'reason': '协议到期'})
        self.assertEqual(self.get('purchaser', 'price-agreements/'), [])


class InvoiceMatchTests(ControlFixtures, TestCase):
    """拦截模式：结算付款不超过已开票金额加容差；登记进项发票后可付。"""

    def test_block_until_invoice_registered(self):
        self.rules(invoice_match='block', invoice_tolerance='1')
        purchase = self.draft()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.receive(purchase)
        entry = Entry.objects.get(purchase=purchase)
        data = {
            'entry': entry.pk,
            'kind': 'settlement',
            'counterparty_balance': '500.00',
            'approved_amount': '500.00',
            'basis': '到货结算',
            'reason': '核对',
        }
        response = self.clients['purchase_manager'].post(
            '/api/business/reconciliations/', data, format='json', HTTP_IDEMPOTENCY_KEY='m-1'
        )
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('已开票', str(response.data))
        self.post(
            'finance',
            'invoices/',
            {
                'direction': 'input',
                'invoice_type': 'vat_special',
                'invoice_number': 'IN-001',
                'invoice_date': TODAY,
                'tax_rate': '13.00',
                'amount': '500.00',
                'purchase': purchase.pk,
            },
            status=201,
        )
        created = self.post('purchase_manager', 'reconciliations/', data, status=201)
        detail = self.get('finance', f'reconciliations/{created["id"]}/')
        match = detail['snapshot']['invoice_match']
        self.assertEqual((match['received'], match['invoiced'], match['mode']), ('500.00', '500.00', 'block'))

    def test_warn_mode_only_reports(self):
        self.rules(invoice_match='warn')
        purchase = self.draft()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.receive(purchase)
        self.reconciliation_data(Entry.objects.get(purchase=purchase))


class ReservationTests(ControlFixtures, TestCase):
    """长周期件：其他项目到货后，仓管不能直接挪用，须采购经理或经理（含管理员）办理。"""

    def test_long_lead_arrival_needs_manager(self):
        self.item.lead_days = 45
        self.item.save(update_fields=['lead_days'])
        purchase = self.draft()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.receive(purchase)
        other = self.active_project()
        self.revise_bom(other, '2')
        stock = Stock.objects.get(item=self.item)
        payload = {'project': other.pk, 'stock': stock.pk, 'quantity': '1', 'reason': '急用', 'confirm_shared': True}
        response = self.clients['warehouse'].post(
            '/api/business/stocks/issue/', payload, format='json', HTTP_IDEMPOTENCY_KEY='r-1'
        )
        self.assertEqual(response.status_code, 403, response.data)
        self.assertIn('长周期', str(response.data))
        self.post('admin', 'stocks/issue/', payload, status=403)
        self.users['general_manager'].additional_roles = ['warehouse']
        self.users['general_manager'].save(update_fields=['additional_roles'])
        self.post('general_manager', 'stocks/issue/', payload)
        self.rules(reserve_lead_days=0)
        self.post('warehouse', 'stocks/issue/', payload)

    def test_warehouse_issues_against_approved_release(self):
        """采购经理批准挪用额度后，仓管可凭额度领用并逐次扣减；额度用完再次被拦。"""
        self.item.lead_days = 45
        self.item.save(update_fields=['lead_days'])
        purchase = self.draft()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.receive(purchase)
        other = self.active_project()
        self.revise_bom(other, '3')
        stock = Stock.objects.get(item=self.item)
        payload = {'project': other.pk, 'stock': stock.pk, 'quantity': '1', 'reason': '急用', 'confirm_shared': True}
        grant = {'project': other.pk, 'quantity': '2', 'reason': '原项目延期，先给急单'}
        self.post('warehouse', f'stocks/{stock.pk}/release/', grant, status=403)
        self.post('purchaser', f'stocks/{stock.pk}/release/', grant, status=403)
        self.post('purchase_manager', f'stocks/{stock.pk}/release/', grant, status=201)
        self.post('warehouse', 'stocks/issue/', payload)
        self.post('warehouse', 'stocks/issue/', payload)
        release = ReservationRelease.objects.get(item=self.item, project=other)
        self.assertEqual((release.quantity, release.used_quantity), (Decimal('2.000'), Decimal('2.000')))
        response = self.clients['warehouse'].post(
            '/api/business/stocks/issue/', payload, format='json', HTTP_IDEMPOTENCY_KEY='r-over'
        )
        self.assertEqual(response.status_code, 403, response.data)
        self.assertIn('批准挪用', str(response.data))

    def test_release_rejected_for_short_lead_items(self):
        purchase = self.draft()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.receive(purchase)
        stock = Stock.objects.get(item=self.item)
        self.post(
            'manager',
            f'stocks/{stock.pk}/release/',
            {'project': self.project.pk, 'quantity': '1', 'reason': '试'},
            status=409,
        )


class ScorecardTests(ControlFixtures, TestCase):
    def test_scorecard_from_receipts(self):
        purchase = self.draft()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.receive(purchase)
        data = self.get('purchaser', 'supplier-scorecard/')
        row = data['results'][0]
        self.assertEqual((row['name'], row['batches'], row['grade']), (self.supplier.name, 1, ''))
        self.assertIsNotNone(row['score'])
        self.get('warehouse', 'supplier-scorecard/', status=403)


class InquiryTests(ControlFixtures, TestCase):
    """询价比价：两家报价，选非最低须写原因，定标生成关联 BOM 的采购草稿。"""

    def test_quote_compare_and_award(self):
        other = Partner.objects.create(code='S2', name='第二供应商', kind='supplier')
        bom = BOMLine.objects.get(project=self.project)
        created = self.post(
            'purchaser',
            'inquiries/',
            {
                'project': self.project.pk,
                'title': '导轨询价',
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'bom_line': bom.pk, 'quantity': '5'}],
            },
            status=201,
        )
        pk = created['id']
        line = self.get('purchaser', f'inquiries/{pk}/')['lines'][0]['id']
        self.post(
            'purchaser',
            f'inquiries/{pk}/quote/',
            {'supplier': self.supplier.pk, 'lead_days': 10, 'lines': [{'line': line, 'unit_price': '90'}]},
        )
        self.post(
            'purchaser',
            f'inquiries/{pk}/quote/',
            {'supplier': other.pk, 'lines': [{'line': line, 'unit_price': '95.001'}]},
        )
        detail = self.get('purchaser', f'inquiries/{pk}/')
        self.assertEqual(detail['lowest'], self.supplier.pk)
        self.assertEqual({row['total'] for row in detail['suppliers']}, {'450.00', '475.01'})
        self.post('purchaser', f'inquiries/{pk}/award/', {'supplier': other.pk}, status=400)
        result = self.post('purchaser', f'inquiries/{pk}/award/', {'supplier': other.pk, 'reason': '交期更短'})
        purchase = PurchaseOrder.objects.get(pk=result['purchase'])
        line_row = purchase.lines.get()
        self.assertEqual(
            (purchase.status, purchase.supplier, line_row.unit_price, line_row.bom_line),
            ('draft', other, Decimal('95.001'), bom),
        )
        inquiry = Inquiry.objects.get(pk=pk)
        self.assertEqual((inquiry.status, inquiry.award_reason), ('awarded', '交期更短'))
        self.post('purchaser', f'inquiries/{pk}/quote/', {'supplier': other.pk, 'lines': []}, status=409)
        listing = self.get('purchaser', 'inquiries/', {'project': self.project.pk})
        self.assertEqual(listing[0]['purchase_code'], purchase.code)
        self.get('warehouse', 'inquiries/', status=403)


class UnitBudgetTests(ControlFixtures, TestCase):
    def test_unit_budget_compares_purchases(self):
        self.revise_bom(self.project, '5', unit='机架')
        project = self.project
        project.budget_materials, project.budget_labor, project.budget_expenses = (
            Decimal('1000'),
            Decimal('0'),
            Decimal('0'),
        )
        project.save(update_fields=['budget_materials', 'budget_labor', 'budget_expenses'])
        report = self.get('manager', f'projects/{project.pk}/unit-budgets/')
        self.assertEqual(report['rows'][0]['unit'], '机架')
        self.post(
            'manager', f'projects/{project.pk}/unit-budgets/', {'budgets': {'机架': '2000'}, 'expected': {}}, status=400
        )
        self.post(
            'purchaser',
            f'projects/{project.pk}/unit-budgets/',
            {'budgets': {'机架': '300'}, 'expected': {}},
            status=403,
        )
        report = self.post(
            'manager', f'projects/{project.pk}/unit-budgets/', {'budgets': {'机架': '300'}, 'expected': {}}
        )
        self.assertEqual(report['rows'][0]['budget'], '300.00')
        bom = BOMLine.objects.get(project=project, assembly_unit='机架')
        purchase = self.draft(bom=bom)
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        row = self.get('purchaser', f'projects/{project.pk}/unit-budgets/')['rows'][0]
        self.assertEqual((row['purchased'], row['over']), ('500.00', True))
