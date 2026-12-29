from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.accounts.models import User
from apps.business.models import Delivery, Entry, Invoice, Payment, Project, PurchaseLine, PurchaseOrder

from .test_commercial_chain import TODAY, BusinessFixtures


class FourFlowTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.project.equipment_quantity = 2
        self.project.save(update_fields=['equipment_quantity'])
        self.sale = self.project.sale
        self.sale.equipment_quantity = 2
        self.sale.quote_amount = Decimal('100000.00')
        self.sale.contract_amount = Decimal('100000.00')
        self.sale.contract_date = date.fromisoformat(TODAY)
        self.sale.save(update_fields=['equipment_quantity', 'quote_amount', 'contract_amount', 'contract_date'])

    def test_project_and_portfolio_four_flow_metrics_and_void_exclusion(self):
        # 销售侧：合同 100,000（2台），发货 1 台（发货额 50,000），销项开票 30,000（另作废 9,000 不计），回款 10,000
        Delivery.objects.create(
            code='DL-FF-1',
            project=self.project,
            quantity=1,
            shipped_date=date.fromisoformat(TODAY),
        )
        Invoice.objects.create(
            direction=Invoice.Direction.OUTPUT,
            invoice_number='OUT-001',
            invoice_date=date.fromisoformat(TODAY),
            amount=Decimal('30000.00'),
            tax_amount=Decimal('3451.33'),
            partner=self.customer,
            project=self.project,
            sale=self.sale,
        )
        Invoice.objects.create(
            direction=Invoice.Direction.OUTPUT,
            invoice_number='OUT-VOID',
            invoice_date=date.fromisoformat(TODAY),
            amount=Decimal('9000.00'),
            tax_amount=Decimal('1035.40'),
            partner=self.customer,
            project=self.project,
            sale=self.sale,
            void_reason='开票有误作废',
        )
        rec = Entry.objects.create(
            project=self.project,
            kind='receivable',
            title='发货款',
            amount=Decimal('50000.00'),
            due_date=date.fromisoformat(TODAY),
        )
        Payment.objects.create(entry=rec, amount=Decimal('10000.00'), date=date.fromisoformat(TODAY), reason='首笔回款')

        # 采购侧：已批采购 20,000，净收货 12,000，进项收票 5,000，已付款 8,000
        po = PurchaseOrder.objects.create(
            code='PO-FF-1',
            project=self.project,
            supplier=self.supplier,
            status='partial',
            due_date=date.fromisoformat(TODAY),
        )
        PurchaseLine.objects.create(
            purchase=po,
            item=self.item,
            quantity=Decimal('20.000'),
            received_quantity=Decimal('12.000'),
            unit_price=Decimal('1000.00'),
        )
        Invoice.objects.create(
            direction=Invoice.Direction.INPUT,
            invoice_number='IN-001',
            invoice_date=date.fromisoformat(TODAY),
            amount=Decimal('5000.00'),
            tax_amount=Decimal('575.22'),
            partner=self.supplier,
            project=self.project,
            purchase=po,
        )
        pay_entry = Entry.objects.create(
            project=self.project,
            purchase=po,
            kind='payable',
            title='采购货款',
            amount=Decimal('12000.00'),
            due_date=date.fromisoformat(TODAY),
        )
        Payment.objects.create(
            entry=pay_entry, amount=Decimal('8000.00'), date=date.fromisoformat(TODAY), reason='预付货款'
        )

        resp = self.clients['finance'].get(f'/api/business/projects/{self.project.pk}/four-flow/')
        self.assertEqual(resp.status_code, 200)
        sales = resp.data['sales']
        purchase = resp.data['purchase']
        self.assertEqual(sales['contract_amount'], '100000.00')
        self.assertEqual(sales['shipped_amount'], '50000.00')
        self.assertEqual(sales['invoiced_amount'], '30000.00')
        self.assertEqual(sales['paid_amount'], '10000.00')
        self.assertEqual(sales['shipped_uninvoiced'], '20000.00')
        self.assertEqual(sales['invoiced_unpaid'], '20000.00')
        self.assertEqual(sales['shipped_pct'], 50.0)
        self.assertEqual(sales['invoiced_pct'], 30.0)
        self.assertEqual(sales['paid_pct'], 10.0)

        self.assertEqual(purchase['ordered_amount'], '20000.00')
        self.assertEqual(purchase['received_amount'], '12000.00')
        self.assertEqual(purchase['invoiced_amount'], '5000.00')
        self.assertEqual(purchase['paid_amount'], '8000.00')
        self.assertEqual(purchase['received_uninvoiced'], '7000.00')
        self.assertEqual(purchase['paid_uninvoiced'], '3000.00')
        self.assertEqual(purchase['received_unpaid'], '4000.00')

        alert_keys = {a['key'] for a in resp.data['alerts']}
        self.assertEqual(
            alert_keys, {'shipped_uninvoiced', 'invoiced_unpaid', 'paid_uninvoiced', 'received_uninvoiced'}
        )

        portfolio = self.clients['finance'].get('/api/business/entries/four-flow/')
        self.assertEqual(portfolio.status_code, 200)
        self.assertEqual(portfolio.data['gap_count'], 1)
        self.assertEqual(portfolio.data['projects'][0]['id'], self.project.pk)
        self.assertEqual(portfolio.data['sales']['shipped_uninvoiced'], '20000.00')
        self.assertEqual(portfolio.data['purchase']['paid_uninvoiced'], '3000.00')

        filtered = self.clients['finance'].get(f'/api/business/entries/four-flow/?project={self.project.pk}')
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.data['project_count'], 1)

    def test_four_flow_respects_money_role_and_project_scope(self):
        for role in ('purchaser', 'warehouse', 'member'):
            with self.subTest(role=role):
                self.assertEqual(
                    self.clients[role].get(f'/api/business/projects/{self.project.pk}/four-flow/').status_code,
                    403,
                )
                self.assertEqual(self.clients[role].get('/api/business/entries/four-flow/').status_code, 403)

        other_manager = User.objects.create_user(username='other_mgr', password='pw', role='manager')
        other_project = Project.objects.create(
            code='P-OTHER',
            name='其他经理项目',
            customer=self.customer,
            manager=other_manager,
            status='active',
        )
        # 当前经理不可跨项目看他人项目四流，汇总也只含自己负责项目
        self.assertEqual(
            self.clients['manager'].get(f'/api/business/projects/{other_project.pk}/four-flow/').status_code,
            404,
        )
        mgr_portfolio = self.clients['manager'].get('/api/business/entries/four-flow/')
        self.assertEqual(mgr_portfolio.status_code, 200)
        self.assertEqual(mgr_portfolio.data['project_count'], 1)

    def test_four_flow_entry_only_and_allocated_invoices_no_double_count(self):
        from apps.business.models import InvoiceAllocation
        from apps.business.services import sales as sales_service

        po = PurchaseOrder.objects.create(
            code='PO-FF-ALLOC',
            project=self.project,
            supplier=self.supplier,
            status='approved',
            due_date=date.fromisoformat(TODAY),
        )
        PurchaseLine.objects.create(
            purchase=po,
            item=self.item,
            quantity=Decimal('10.000'),
            unit_price=Decimal('1000.00'),
        )
        pay_entry = Entry.objects.create(
            project=self.project,
            purchase=po,
            kind='payable',
            title='采购应付',
            amount=Decimal('10000.00'),
            due_date=date.fromisoformat(TODAY),
        )
        # 1. 仅挂 entry_id（未填 project/purchase）的进项发票也能被四流合一统计
        Invoice.objects.create(
            direction=Invoice.Direction.INPUT,
            invoice_number='IN-ENTRY-ONLY',
            invoice_date=date.fromisoformat(TODAY),
            amount=Decimal('2000.00'),
            tax_amount=Decimal('230.09'),
            partner=self.supplier,
            entry=pay_entry,
        )
        # 2. 有分摊明细的发票即使同时挂了 project 也不会被重复计入
        alloc_inv = Invoice.objects.create(
            direction=Invoice.Direction.INPUT,
            invoice_number='IN-ALLOC-1',
            invoice_date=date.fromisoformat(TODAY),
            amount=Decimal('3000.00'),
            tax_amount=Decimal('345.13'),
            partner=self.supplier,
            project=self.project,
        )
        InvoiceAllocation.objects.create(invoice=alloc_inv, entry=pay_entry, amount=Decimal('3000.00'))

        resp = self.clients['finance'].get(f'/api/business/projects/{self.project.pk}/four-flow/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['purchase']['invoiced_amount'], '5000.00')

        # 3. entry_facts（合同更正与采购改价下限共用）也能统计仅挂 purchase 的单张发票且不重复计分摊
        Invoice.objects.create(
            direction=Invoice.Direction.INPUT,
            invoice_number='IN-PO-ONLY',
            invoice_date=date.fromisoformat(TODAY),
            amount=Decimal('1000.00'),
            tax_amount=Decimal('115.04'),
            partner=self.supplier,
            purchase=po,
        )
        self.assertEqual(sales_service.entry_facts(pay_entry)['invoiced'], Decimal('6000.00'))
