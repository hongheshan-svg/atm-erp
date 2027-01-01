"""财务、人事、项目三个助手的检查内容：直接调用 collect。数据均为虚构。"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.business.models import (
    BankAccount,
    BankRecord,
    BOMLine,
    Delivery,
    DeliveryPunchItem,
    Entry,
    HRAttendancePeriod,
    HRAttendanceRecord,
    HRLeaveQuota,
    HRPayrollItem,
    HRPayrollPeriod,
    Partner,
    Project,
    Task,
)
from apps.business.services.agents.registry import AGENTS

from .test_commercial_chain import BusinessFixtures, freeze_today

User = get_user_model()


class AgentFixtures(BusinessFixtures):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today())
        self.today = timezone.localdate()
        self.week = f'week:{self.today - timedelta(days=self.today.weekday())}'

    def ago(self, days):
        return self.today - timedelta(days=days)

    def collect(self, agent, role):
        found = AGENTS[agent].collect(self.users[role], self.today)
        for row in found:
            self.assertIn(row.kind, AGENTS[agent].kinds)
        self.assertEqual(len({(row.kind, row.key) for row in found}), len(found))
        return {(row.kind, row.key): row for row in found}

    def kinds(self, found, kind):
        return [row for (name, _), row in found.items() if name == kind]

    def queries(self, agent, role):
        with CaptureQueriesContext(connection) as captured:
            self.collect(agent, role)
        return len(captured.captured_queries)

    def project(self, name, *, manager='manager', customer=None, **values):
        return Project.objects.create(
            code=f'PRJ-{Project.objects.count() + 1:03d}',
            name=name,
            customer=customer or self.customer,
            manager=self.users[manager],
            status='active',
            **values,
        )

    def receivable(self, project, amount, days, **values):
        return Entry.objects.create(
            project=project,
            kind='receivable',
            title='内部备注-勿外传',
            amount=amount,
            due_date=self.ago(days),
            **values,
        )


class FinanceAgentTests(AgentFixtures, TestCase):
    def test_overdue_receivables_are_merged_by_customer_with_a_polite_message(self):
        first, second = self.project('装配线一'), self.project('装配线二')
        entry = self.receivable(first, '1000', 40)
        self.receivable(second, '2500', 5)
        self.receivable(second, '9999', -3)
        self.receivable(second, '8888', 3, trigger='all_accepted')
        found = self.collect('finance', 'finance')
        [row] = self.kinds(found, 'overdue_receivable')
        self.assertEqual(row.key, f'customer:{self.customer.pk}')
        self.assertTrue(row.urgent)
        self.assertIn(('逾期合计', '¥3,500.00'), row.facts)
        self.assertIn('合计 ¥3,500.00', row.message)
        for secret in ('内部备注', 'PRJ-', '9,999', '8,888'):
            self.assertNotIn(secret, row.message)
        entry.amount = Decimal('1001')
        entry.save()
        self.assertEqual(self.kinds(self.collect('finance', 'finance'), 'overdue_receivable')[0].key, row.key)

    def test_payables_due_within_a_week_are_compared_with_available_funds(self):
        project = self.active_project()
        purchase = self.purchase(project, qty='1', price='500', over_bom_reason='备件')
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '1'}]},
        )
        BankAccount.objects.create(account='62220001', opening_balance='100', opening_date=self.ago(1))
        found = self.collect('finance', 'finance')
        due = found[('payable_due', f'supplier:{self.supplier.pk}')]
        self.assertIn(('本供应商到期合计', '¥500.00'), due.facts)
        self.assertIn(('账户可用资金', '¥100.00'), due.facts)
        gap = found[('cash_gap', self.week)]
        self.assertIn(('缺口', '¥400.00'), gap.facts)
        BankAccount.objects.update(opening_balance='100000')
        self.assertNotIn(('cash_gap', self.week), self.collect('finance', 'finance'))
        bank = BankRecord.objects.create(
            amount='-500',
            date=self.ago(2),
            account='A',
            reference='POSSIBLE',
            counterparty=self.supplier.name,
            reason='历史货款',
        )
        risk = self.collect('finance', 'finance')[('payable_due', f'supplier:{self.supplier.pk}')]
        self.assertIn('勿重复付款', risk.reason)
        self.assertIn(f'#{bank.pk}', str(risk.facts))
        self.assertTrue(risk.urgent)

    def test_old_unclaimed_bank_lines_missing_invoices_and_differences(self):
        def bank(reference, days, amount='300'):
            return BankRecord.objects.create(
                amount=amount, date=self.ago(days), account='A', reference=reference, counterparty='客户', reason='货款'
            )

        bank('R1', 9)
        bank('R2', 6)
        bank('R3', 1)
        project = self.active_project()
        purchase = self.purchase(project, qty='1', price='500', over_bom_reason='备件')
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '1'}]},
        )
        self.assertNotIn(('missing_invoice', f'supplier:{self.supplier.pk}'), self.collect('finance', 'finance'))
        # 流水不可改日期：把“今天”往后拨 45 天。
        received, self.today = self.today, self.today + timedelta(days=45)
        self.enterContext(freeze_today(self.today))
        statement = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': purchase.entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '450',
                'approved_amount': '450',
                'basis': '对方账单',
                'reason': '月底核对',
            },
            status=201,
        )
        found = self.collect('finance', 'finance')
        self.assertIn(f'{received} 收货', found[('missing_invoice', f'supplier:{self.supplier.pk}')].message)
        [unclaimed] = self.kinds(found, 'unclaimed_bank')
        self.assertIn('3 笔', unclaimed.reason)
        self.assertIn('客户「客户」', unclaimed.reason)
        self.assertIn(('未认领合计', '¥900.00'), unclaimed.facts)
        missing = found[('missing_invoice', f'supplier:{self.supplier.pk}')]
        self.assertIn(purchase.code, missing.message)
        self.assertIn(('未收发票合计', '¥500.00'), missing.facts)
        difference = found[('reconciliation_diff', f'statement:{statement["id"]}')]
        self.assertIn(('差额', '¥-50.00'), difference.facts)

    def test_only_finance_and_query_count_does_not_grow(self):
        def add(number):
            customer = Partner.objects.create(code=f'CX{number}', name=f'虚构客户{number}', kind='customer')
            self.receivable(self.project(f'线{number}', customer=customer), '100', 10)
            BankRecord.objects.create(
                amount='1',
                date=self.ago(10),
                account='A',
                reference=f'N{number}',
                counterparty=f'方{number}',
                reason='x',
            )

        add(1)
        self.assertEqual(AGENTS['finance'].collect(self.users['manager'], self.today), [])
        before = self.queries('finance', 'finance')
        for number in range(2, 6):
            add(number)
        # 每条未认领流水要查一次同笔已登记收付款，一次最多核对 500 条；其余不随数量增长。
        self.assertEqual(self.queries('finance', 'finance'), before + 4)


class HRAgentTests(BusinessFixtures, TestCase):
    collect = AgentFixtures.collect
    kinds = AgentFixtures.kinds
    queries = AgentFixtures.queries

    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today('2026-12-22'))
        self.today = timezone.localdate()
        self.week = f'week:{self.today - timedelta(days=self.today.weekday())}'

    def person(self, username, **values):
        return User.objects.create_user(username=username, role='member', **values)

    def test_expiring_contracts_and_probation(self):
        soon = self.person('甲', contract_end_date=self.today + timedelta(days=5))
        lapsed = self.person('乙', contract_end_date=self.today - timedelta(days=90))
        trial = self.person('丙', probation_end_date=self.today + timedelta(days=20))
        self.person('丁', probation_end_date=self.today - timedelta(days=90))
        self.person('戊', contract_end_date=self.today + timedelta(days=60))
        found = self.collect('hr', 'hr_admin')
        self.assertEqual(
            {row.key for row in self.kinds(found, 'contract')},
            {f'user:{soon.pk}:2026-12-27', f'user:{lapsed.pk}:2026-09-23'},
        )
        [probation] = self.kinds(found, 'probation')
        self.assertIn(str(trial.probation_end_date), probation.message)
        self.assertFalse(probation.urgent)

    def test_attendance_payroll_and_leave_without_salary_amounts(self):
        employee = self.person('己')
        period = HRAttendancePeriod.objects.create(month='2026-10')
        HRAttendanceRecord.objects.create(
            period=period, employee=employee, review_status='pending_review', annual_leave_days='2'
        )
        payroll = HRPayrollPeriod.objects.create(month='2026-10', status='finance_review')
        HRPayrollItem.objects.create(period=payroll, employee=employee, net_pay='12345.67', gross_pay='15000')
        HRPayrollPeriod.objects.filter(pk=payroll.pk).update(submitted_at=timezone.now() - timedelta(days=4000))
        HRLeaveQuota.objects.create(employee=employee, year=2026, annual_days='1')
        found = self.collect('hr', 'hr_admin')
        self.assertIn(('attendance_missing', 'month:2026-11'), found)
        self.assertEqual(found[('attendance_pending', 'month:2026-10')].facts, (('待核销人员', '己'),))
        stuck = found[('payroll_stuck', f'payroll:{payroll.pk}:finance_review')]
        self.assertIn('等财务复核', stuck.title)
        self.assertIn('年假超休', found[('leave_balance', f'user:{employee.pk}:2026')].title)
        for row in found.values():
            text = f'{row.title}{row.reason}{row.message}{row.facts}'
            self.assertNotIn('12345', text.replace(',', ''))
            self.assertNotIn('15000', text.replace(',', ''))

    def test_only_hr_and_query_count_does_not_grow(self):
        period = HRAttendancePeriod.objects.create(month='2026-10')

        def add(number):
            person = self.person(f'员工{number}', contract_end_date=self.today + timedelta(days=number))
            HRAttendanceRecord.objects.create(
                period=period, employee=person, review_status='pending_review', annual_leave_days='3'
            )

        add(1)
        self.assertEqual(AGENTS['hr'].collect(self.users['finance'], self.today), [])
        before = self.queries('hr', 'hr_admin')
        for number in range(2, 6):
            add(number)
        self.assertEqual(self.queries('hr', 'hr_admin'), before)


class ProjectAgentTests(AgentFixtures, TestCase):
    def task(self, project, title, days, *, assignee='member', **values):
        values.setdefault('kind', 'design')
        return Task.objects.create(
            project=project, title=title, assignee=self.users[assignee], due_date=self.ago(days), **values
        )

    def test_milestones_overdue_tasks_budget_and_delivery_follow_up(self):
        project = self.project('产线甲', budget_materials='100', budget_labor='0', budget_expenses='0')
        self.task(project, '画夹具图', 10, milestone='design_3d')
        self.task(project, '整理清单', 2)
        self.task(project, '我自己的事', 2, assignee='manager')
        self.task(project, '调试', -3, kind='test', milestone='test_io')
        entry_project = self.project(
            '产线乙', due_date=self.ago(1), budget_materials='0', budget_labor='0', budget_expenses='0'
        )
        Entry.objects.create(project=entry_project, kind='expense', title='差旅', amount='50', due_date=self.today)
        delivery = Delivery.objects.create(code='DEL-1', project=project, quantity=2, shipped_date=self.ago(20))
        punch = DeliveryPunchItem.objects.create(delivery=delivery, title='防护罩松动')
        DeliveryPunchItem.objects.filter(pk=punch.pk).update(created_at=timezone.now() - timedelta(days=20))
        found = self.collect('project', 'manager')

        milestone = found[('milestone_risk', f'project:{project.pk}:design_3d')]
        self.assertIn('目前卡在设计阶段，该阶段还有 3 项未完成，其中逾期 3 项', milestone.reason)
        self.assertTrue(milestone.urgent)
        [overdue] = self.kinds(found, 'overdue_tasks')
        self.assertEqual(overdue.key, f'user:{self.users["member"].pk}:{self.users["manager"].pk}')
        self.assertIn('画夹具图', overdue.message)
        self.assertIn('整理清单', overdue.message)
        self.assertNotIn('我自己的事', overdue.message)
        self.assertIn(('over_budget', f'project:{entry_project.pk}'), found)
        self.assertIn(('stale_forecast', f'project:{project.pk}'), found)
        self.assertIn('2 台', found[('pending_acceptance', f'delivery:{delivery.pk}')].reason)
        self.assertIn(('防护罩松动', '未指定负责人'), found[('punch_overdue', f'project:{project.pk}')].facts)

    def test_shortage_that_blocks_assembly(self):
        project = self.project('产线丙')
        BOMLine.objects.create(project=project, item=self.item, quantity='3')
        self.assertNotIn(('assembly_shortage', f'project:{project.pk}'), self.collect('project', 'manager'))
        self.task(project, '机械装配', -5, kind='assembly')
        row = self.collect('project', 'manager')[('assembly_shortage', f'project:{project.pk}')]
        self.assertIn(('缺料行数', '1'), row.facts)
        self.assertTrue(row.urgent)

    def test_managers_only_see_their_own_projects_and_extra_roles_do_not_widen(self):
        mine, other = self.project('我的'), self.project('别人的', manager='general_manager')
        for project in (mine, other):
            self.task(project, '图纸', 3, milestone='design_3d')
        keys = {key for _, key in self.collect('project', 'manager') if key.startswith('project:')}
        self.assertEqual(keys, {f'project:{mine.pk}:design_3d', f'project:{mine.pk}'} & keys)
        self.assertNotIn(f'project:{other.pk}:design_3d', keys)
        self.users['manager'].additional_roles = ['purchaser']
        self.users['manager'].save()
        self.assertNotIn(('milestone_risk', f'project:{other.pk}:design_3d'), self.collect('project', 'manager'))
        everyone = self.collect('project', 'general_manager')
        self.assertIn(('milestone_risk', f'project:{other.pk}:design_3d'), everyone)
        self.assertEqual(AGENTS['project'].collect(self.users['finance'], self.today), [])

    def test_query_count_does_not_grow(self):
        def add(number):
            project = self.project(f'线{number}', budget_materials='0', budget_labor='0', budget_expenses='0')
            self.task(project, '任务', 3, milestone='design_3d')
            BOMLine.objects.create(project=project, item=self.item, quantity='1')
            self.task(project, '装配', -2, kind='assembly')
            Delivery.objects.create(code=f'D{number}', project=project, quantity=1, shipped_date=self.ago(20))

        add(1)
        before = self.queries('project', 'manager')
        for number in range(2, 6):
            add(number)
        self.assertEqual(self.queries('project', 'manager'), before)
