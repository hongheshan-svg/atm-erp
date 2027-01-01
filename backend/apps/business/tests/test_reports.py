from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.business.models import Entry, Item, Payment, Project, PurchaseLine, Stock
from apps.business.services import attention, budgets, reports

from .test_commercial_chain import BusinessFixtures


class ReportTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def report(self, **params):
        response = self.clients['admin'].get('/api/business/reports/', params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_internal_costs_do_not_reduce_sales_margin(self):
        previous = self.report()['summary']
        internal = Project.objects.create(
            name='内部试制', code='PROTOTYPE', manager=self.users['manager'], status='active', project_type='trial'
        )
        self.post(
            'finance',
            'entries/expense/',
            {
                'project': internal.pk,
                'title': '研发支出',
                'amount': '500',
                'due_date': timezone.localdate().isoformat(),
            },
            status=201,
        )
        summary = self.report()['summary']
        self.assertEqual(summary['actual_cost'], '500.00')
        self.assertEqual(summary['contract_actual_cost'], '0.00')
        self.assertEqual(summary['internal_actual_cost'], '500.00')
        for key in ['gross_margin_pct', 'contract_amount', 'gross_profit']:
            self.assertEqual(summary[key], previous[key])
        self.assertEqual(reports.company_overview()['backlog_count'], 1)

    def test_company_overview_trend_includes_bank_actuals_and_unmatched(self):
        from apps.business.models import BankRecord

        today = timezone.localdate()
        BankRecord.objects.create(
            account='4000091109100670379',
            date=today,
            amount='5000.00',
            reference='TREND-IN-1',
            counterparty='客户A',
            reason='货款',
        )
        BankRecord.objects.create(
            account='4000091109100670379',
            date=today,
            amount='-1200.00',
            reference='TREND-OUT-1',
            counterparty='供应商A',
            reason='材料费',
        )
        trend = reports.company_overview(today)['monthly_trend']
        current = next(row for row in trend if row['month'] == today.strftime('%Y-%m'))
        self.assertEqual(current['bank_inflow'], '5000.00')
        self.assertEqual(current['bank_outflow'], '1200.00')
        self.assertEqual(current['bank_net'], '3800.00')
        self.assertEqual(current['bank_unmatched'], '6200.00')

    def test_cancelled_project_shows_signed_and_effective_amounts_separately(self):
        day = self.project.sale.contract_date
        self.post('manager', f'projects/{self.project.pk}/cancel/', {'reason': '取消'})
        row = reports.company_overview(day)['monthly_trend'][-1]
        self.assertEqual(
            (row['signed'], row['cancelled_signed'], row['effective_signed']), ('10000.00', '10000.00', '0.00')
        )

    def test_role_boundaries(self):
        for role in ['manager', 'finance', 'purchaser', 'warehouse', 'member']:
            self.assertEqual(self.clients[role].get('/api/business/reports/').status_code, 403)
        self.users['manager'].management_reports = True
        self.users['manager'].save()
        self.assertEqual(self.clients['manager'].get('/api/business/reports/').status_code, 200)

    def test_entry_summary_shares_the_report_rule_and_the_entry_reader_boundary(self):
        self.purchase(self.project)
        Entry.objects.filter(project=self.project, kind='payable').update(
            due_date=timezone.localdate() - timedelta(days=1)
        )
        report = self.report()['summary']
        totals = self.clients['finance'].get('/api/business/entries/summary/')
        self.assertEqual(totals.status_code, 200, totals.data)
        for key in ['receivable', 'payable', 'overdue_receivable', 'overdue_payable', 'refund_out', 'refund_in']:
            self.assertEqual(totals.data[key], report[key], key)
        # 财务拿不到经营报表，收付款页头的余额卡片只能来自这个接口。
        self.assertEqual(self.clients['finance'].get('/api/business/reports/').status_code, 403)
        for role in ['purchaser', 'warehouse', 'member']:
            self.assertEqual(self.clients[role].get('/api/business/entries/summary/').status_code, 403)
        # 汇总跟着列表同一套筛选走，页头和表格看到的是同一批款项。
        filtered = self.clients['finance'].get(
            '/api/business/entries/summary/', {'project': self.project.pk, 'kind': 'payable'}
        )
        self.assertEqual(filtered.data['receivable'], '0.00')
        self.assertEqual(filtered.data['payable'], report['payable'])

    def test_entry_rows_carry_partner_and_settlement_status(self):
        purchase = self.purchase(self.project)
        Entry.objects.filter(project=self.project, kind='payable').update(
            due_date=timezone.localdate() - timedelta(days=1)
        )
        rows = self.clients['finance'].get('/api/business/entries/', {'project': self.project.pk}).data['results']
        payable = next(row for row in rows if row['kind'] == 'payable')
        self.assertEqual(payable['partner_name'], self.supplier.name)
        # 未到货的货款付不出去，过了约定日期也不算逾期；合格收货后该部分才逾期。
        self.assertEqual(payable['status'], 'open')
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '1'}], 'reason': '到货'},
        )
        rows = self.clients['finance'].get('/api/business/entries/', {'project': self.project.pk}).data['results']
        payable = next(row for row in rows if row['kind'] == 'payable')
        self.assertEqual(payable['status'], 'overdue')
        receivable = next(row for row in rows if row['kind'] == 'receivable')
        self.assertEqual(receivable['partner_name'], self.project.customer.name)
        settled = Entry.objects.create(
            project=self.project,
            kind='expense',
            title='已结清费用',
            amount=10,
            credit_amount=10,
            due_date=timezone.localdate(),
        )
        detail = self.clients['finance'].get(f'/api/business/entries/{settled.pk}/').data
        self.assertEqual(detail['status'], 'closed')
        self.assertEqual(detail['partner_name'], '')

    def test_cost_commitments_balances_and_overdue_use_existing_facts(self):
        self.purchase(self.project)
        # Keep the payable due today: the shared fixture uses a fixed historical date.
        Entry.objects.filter(project=self.project, kind='payable').update(due_date=timezone.localdate())
        self.post(
            'manager',
            f'projects/{self.project.pk}/budget/',
            {'materials': '300', 'labor': '0', 'expenses': '50', 'reason': '预算', 'expected_revision': 0},
        )
        expense = Entry.objects.create(
            project=self.project,
            kind='expense',
            title='差旅',
            amount=50,
            due_date=timezone.localdate() - timedelta(days=1),
        )
        Payment.objects.create(entry=expense, amount=20, date=timezone.localdate(), reason='支付')
        self.project.due_date = timezone.localdate() - timedelta(days=1)
        self.project.save(update_fields=['due_date'])
        result = self.report()
        self.assertEqual(result['summary']['contract_amount'], '10000.00')
        self.assertEqual(result['summary']['actual_cost'], '50.00')
        self.assertEqual(result['summary']['committed_cost'], '500.00')
        self.assertEqual(result['summary']['payable'], '530.00')
        self.assertEqual(result['summary']['overdue_payable'], '30.00')
        self.assertEqual((result['summary']['over_budget'], result['summary']['overdue']), (1, 1))
        self.project.refresh_from_db()
        analysis = budgets.analysis(self.project)
        self.assertEqual(result['results'][0]['warnings'], analysis['warnings'])
        self.assertEqual(result['results'][0]['occupied_cost'], analysis['occupied_total'])
        Payment.objects.create(
            entry=expense, amount=-20, date=timezone.localdate(), reason='冲销', reversal_of=expense.payments.get()
        )
        self.assertEqual(self.report()['summary']['actual_cost'], '50.00')
        self.assertEqual(self.report()['summary']['payable'], '550.00')

    def test_cancelled_project_refunds_are_not_netted_against_other_balances(self):
        entry = self.project.entries.get()
        Payment.objects.create(entry=entry, amount=50, date=timezone.localdate(), reason='预收')
        self.post('manager', f'projects/{self.project.pk}/cancel/', {'reason': '取消'})
        result = self.report(status='cancelled')['summary']
        self.assertEqual(result['receivable'], '0.00')
        self.assertEqual(result['refund_out'], '50.00')
        Payment.objects.create(entry=entry, amount=-50, date=timezone.localdate(), reason='退回')
        self.assertEqual(self.report()['summary']['refund_out'], '0.00')

    def test_filters_empty_pagination_and_bounded_queries(self):
        for i in range(24):
            Project.objects.create(
                code=f'R{i}', name=f'筛选 {i}', customer=self.customer, manager=self.users['manager']
            )
        with CaptureQueriesContext(connection) as queries:
            result = reports.summary({'page': 2})
        self.assertLessEqual(len(queries), 8)
        self.assertEqual((result['count'], len(result['results']), result['summary']['projects']), (25, 5, 25))
        sized = self.report(page=2, page_size=10)
        self.assertEqual((sized['page_size'], len(sized['results'])), (10, 10))
        self.assertEqual(sized['summary'], result['summary'])
        self.assertEqual(self.report(status='draft')['count'], 24)
        self.assertEqual(self.report(search='R23')['count'], 1)
        self.assertEqual(self.report(risk='over_budget')['count'], 0)
        self.assertEqual(self.report(risk='unbudgeted')['count'], 25)
        empty = self.report(search='没有此项目')
        self.assertEqual(empty['summary']['actual_cost'], '0.00')
        self.assertEqual(empty['results'], [])
        for params in [{'page': 0}, {'page_size': 0}, {'page_size': 201}, {'status': 'unknown'}, {'risk': 'unknown'}]:
            self.assertEqual(self.clients['admin'].get('/api/business/reports/', params).status_code, 400)
        self.project.soft_delete(self.users['admin'])
        self.assertEqual(self.report()['summary']['contract_amount'], '0.00')

    def test_charts_cover_every_filtered_project_not_just_the_page(self):
        for i in range(12):
            Project.objects.create(
                code=f'C{i}', name=f'图表 {i}', customer=self.customer, manager=self.users['manager']
            )
        data = self.report(page=2, page_size=5)
        charts = data['charts']
        self.assertEqual(sum(charts['risk_counts'].values()), data['count'])
        self.assertEqual(sum(charts['status_counts'].values()), data['count'])
        self.assertEqual(charts['status_counts']['draft'], 12)
        # 只有签约项目有合同额，零合同额项目不进入合同额排行。
        self.assertEqual([row['id'] for row in charts['top_projects']], [self.project.pk])
        top = charts['top_projects'][0]
        self.assertEqual(top['contract_amount'], '10000.00')
        self.assertTrue(top['can_open'])
        self.assertEqual(
            set(top),
            {'id', 'code', 'name', 'contract_amount', 'actual_cost', 'gross_margin_pct', 'risk_level', 'can_open'},
        )
        filtered = self.report(search='C1')['charts']
        self.assertEqual(filtered['top_projects'], [])
        self.assertIsNone(reports.summary({}, export=True)['charts'])

    def test_attention_views_load_only_rows_that_can_be_listed(self):
        today = timezone.localdate()
        milestone = self.project.entries.get()  # 合同款到期日 TODAY 已过

        def entry(title, kind, amount, days):
            return Entry.objects.create(
                project=self.project, title=title, kind=kind, amount=amount, due_date=today + timedelta(days=days)
            )

        soon = entry('三十天内', 'receivable', 100, 10)
        entry('六十天后', 'receivable', 200, 60)
        settled = entry('已结清', 'receivable', 300, -5)
        Payment.objects.create(entry=settled, amount=300, date=today, reason='结清')
        overdue = entry('已逾期', 'payable', 400, -20)
        late = self.purchase(self.project, over_bom_reason='测试').lines.get()  # 未收货：应付无到期批次
        PurchaseLine.objects.filter(pk=self.purchase(self.project, over_bom_reason='测试').lines.get().pk).update(
            due_date=today + timedelta(days=5)
        )

        def listed(view):
            with mock.patch.object(attention, 'schedule', wraps=attention.schedule) as spy:
                result = attention.projection({'view': view, 'page_size': 200})
            return [row['id'] for row in result['results']], sorted(call.args[0].pk for call in spy.call_args_list)

        # Only entries with a batch due in the view are loaded and scheduled; rows still come from schedule().
        self.assertEqual(listed('aging'), ([milestone.pk, overdue.pk], sorted([milestone.pk, overdue.pk])))
        self.assertEqual(listed('cash30'), ([soon.pk], [soon.pk]))
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(
                [row['id'] for row in attention.projection({'view': 'late_purchase'})['results']], [late.pk]
            )
        self.assertIn('COALESCE("lean_purchase_line"."due_date", "lean_purchase"."due_date") <', queries[0]['sql'])

        Stock.objects.create(item=Item.objects.create(code='I2', name='常用件'), quantity=1)
        stale = Stock.objects.create(item=Item.objects.create(code='I3', name='呆滞件'), quantity=2)
        Stock.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(days=120))
        stale.refresh_from_db()
        with mock.patch.object(attention.timezone, 'localdate', wraps=timezone.localdate) as spy:
            rows = attention.projection({'view': 'stale_stock'})['results']
        self.assertEqual([(row['id'], row['amount']) for row in rows], [(stale.pk, '2.000')])
        # The 90-day test runs in SQL: the recently created balance is never loaded.
        self.assertEqual([call.args for call in spy.call_args_list if call.args], [(stale.created_at,)])
