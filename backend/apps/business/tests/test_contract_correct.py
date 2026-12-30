import uuid
from datetime import date, timedelta

from django.test import TestCase
from django.utils import timezone

from apps.business.models import Entry, Invoice, Partner, Payment, SalesOrder, Task
from apps.core.models import AuditLog

from .test_commercial_chain import TODAY, BusinessFixtures
from .test_sales import SalesUnsignTests


class Signed(BusinessFixtures):
    def setUp(self):
        self.setup_business()

    signed = SalesUnsignTests.signed


class ContractCorrectionTests(Signed, TestCase):
    """更正合同：签约内容填错时原地修改，已收款留在原节点，只拦会推翻已发生事实的那一处。"""

    def correction(self, sale, actor='general_manager'):
        return self.get(actor, f'sales/{sale.pk}/correct/')

    def correct(self, sale, milestones, status=200, **extra):
        form = self.correction(sale)
        return self.post(
            'general_manager',
            f'sales/{sale.pk}/correct/',
            {
                'expected_updated_at': form['updated_at'],
                'reason': '合同金额与节点填错',
                'date': form['date'],
                'contract_number': form['contract_number'],
                'milestones': milestones,
                **extra,
            },
            status=status,
        )

    def test_precontract_design_time_allows_later_contract_date(self):
        sale, project = self.signed()
        task = Task.objects.create(project=project, kind='design', title='方案设计', assignee=project.manager)
        work_date = (sale.contract_date - timedelta(days=3)).isoformat()
        self.post('manager', f'tasks/{task.pk}/time/', {'hours': '4', 'date': work_date})
        corrected = sale.contract_date - timedelta(days=1)
        entry = Entry.objects.get(project=project, kind='receivable')
        self.correct(
            sale,
            [{'entry': entry.pk, 'title': '合同款', 'amount': '100', 'due_date': TODAY}],
            date=corrected.isoformat(),
        )
        sale.refresh_from_db()
        self.assertEqual(sale.contract_date, corrected)
        self.assertEqual(str(task.time_entries.get().date), work_date)

    def test_awaiting_node_expected_date_follows_correction(self):
        """待起算节点改了预计日期后，客户对账单上的「预计收款日」跟着变。"""
        sale, project = self.signed()
        entry = Entry.objects.get(project=project, kind='receivable')
        later = (date.fromisoformat(TODAY) + timedelta(days=40)).isoformat()
        self.correct(
            sale,
            [
                {
                    'entry': entry.pk,
                    'title': '验收款',
                    'amount': '100',
                    'due_date': later,
                    'trigger': 'all_accepted',
                    'trigger_days': 30,
                }
            ],
        )
        entry.refresh_from_db()
        self.assertEqual((entry.triggered_on, str(entry.planned_date), str(entry.due_date)), (None, later, later))

    def test_cancel_and_reopen_keeps_removed_and_unsigned_nodes_voided(self):
        """取消再恢复项目只还原本次取消作废的节点；更正删除、撤销签约作废的节点不复活。"""
        sale, project = self.signed()
        entry = Entry.objects.get(project=project, kind='receivable')
        self.correct(
            sale,
            [
                {'entry': entry.pk, 'title': '预付款', 'amount': '60', 'due_date': TODAY},
                {'title': '尾款', 'amount': '40', 'due_date': TODAY},
            ],
        )
        tail = Entry.objects.get(project=project, kind='receivable', title='尾款')
        self.correct(sale, [{'entry': entry.pk, 'title': '预付款', 'amount': '60', 'due_date': TODAY}])
        self.post('manager', f'projects/{project.pk}/cancel/', {'reason': '客户暂停'})
        self.post('manager', f'projects/{project.pk}/reopen/', {'reason': '客户恢复'})
        live = set(
            Entry.objects.filter(project=project, kind='receivable', cancelled=False).values_list('pk', flat=True)
        )
        self.assertEqual(live, {entry.pk})
        entry.refresh_from_db()
        self.assertEqual(entry.credit_amount, 0)

        self.post('general_manager', f'sales/{sale.pk}/unsign/', {'reason': '合同重签'})
        self.post('manager', f'projects/{project.pk}/cancel/', {'reason': '暂缓'})
        self.post('manager', f'projects/{project.pk}/reopen/', {'reason': '继续报价'})
        project.refresh_from_db()
        self.assertEqual(project.status, 'quoted')
        self.assertFalse(Entry.objects.filter(project=project, kind='receivable', cancelled=False).exists())
        tail.refresh_from_db()
        self.assertTrue(tail.cancelled)

    def test_paid_node_is_corrected_in_place_and_contract_amount_follows(self):
        sale, project = self.signed()
        entry = Entry.objects.get(project=project, kind='receivable')
        self.post('finance', f'entries/{entry.pk}/pay/', {'amount': '34', 'date': TODAY, 'reason': '预付款'})
        self.assertTrue(self.get('general_manager', f'sales/{sale.pk}/')['can_correct'])
        self.assertFalse(self.get('sales_manager', f'sales/{sale.pk}/')['can_correct'])
        form = self.correction(sale)
        self.assertEqual((form['milestones'][0]['paid'], form['milestones'][0]['minimum']), ('34.00', '34.00'))

        self.correct(
            sale,
            [
                {'entry': entry.pk, 'title': '预付款', 'amount': '40', 'due_date': TODAY},
                {'title': '验收款', 'amount': '80', 'due_date': TODAY},
            ],
            contract_number='HT-001-改',
        )
        sale.refresh_from_db()
        entry.refresh_from_db()
        self.assertEqual(
            (str(sale.contract_amount), sale.contract_number, sale.status), ('120.00', 'HT-001-改', 'signed')
        )
        self.assertEqual((entry.title, str(entry.amount)), ('预付款', '40.00'))
        self.assertEqual(Payment.objects.get(entry=entry).amount, 34)
        live = Entry.objects.filter(project=project, kind='receivable', cancelled=False)
        self.assertEqual(sorted(str(row.amount) for row in live), ['40.00', '80.00'])
        log = AuditLog.objects.get(operation='sale.correct')
        self.assertEqual(
            (log.detail['before']['contract_amount'], log.detail['after']['contract_amount']), ('100.00', '120.00')
        )

    def test_only_the_conflicting_node_is_blocked(self):
        sale, project = self.signed()
        entry = Entry.objects.get(project=project, kind='receivable')
        self.post('finance', f'entries/{entry.pk}/pay/', {'amount': '34', 'date': TODAY, 'reason': '预付款'})
        below = self.correct(
            sale, [{'entry': entry.pk, 'title': '预付款', 'amount': '30', 'due_date': TODAY}], status=409
        )
        self.assertIn('已收款 34.00 元', str(below))
        removed = self.correct(sale, [{'title': '新节点', 'amount': '100', 'due_date': TODAY}], status=409)
        self.assertIn('不能删除', str(removed))
        self.post('sales_manager', f'sales/{sale.pk}/correct/', {'reason': 'x'}, status=403)
        sale.refresh_from_db()
        self.assertEqual(str(sale.contract_amount), '100.00')

    def test_unpaid_node_can_be_removed_and_unsign_points_to_correction(self):
        sale, project = self.signed()
        entry = Entry.objects.get(project=project, kind='receivable')
        self.correct(
            sale,
            [
                {'title': '预付款', 'amount': '30', 'due_date': TODAY},
                {'title': '尾款', 'amount': '70', 'due_date': TODAY},
            ],
        )
        entry.refresh_from_db()
        self.assertTrue(entry.cancelled)
        first = Entry.objects.get(project=project, kind='receivable', cancelled=False, title='预付款')
        self.post('finance', f'entries/{first.pk}/pay/', {'amount': '30', 'date': TODAY, 'reason': '预付款'})
        response = self.clients['admin'].post(
            f'/api/business/sales/{sale.pk}/unsign/',
            {'reason': '填错'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('更正合同', str(response.data))

    def test_only_admin_can_correct_signed_contract_customer_and_syncs_project(self):
        sale, project = self.signed()
        branch_b = Partner.objects.create(code='CUST-B', name='华东分公司', kind='customer')
        supplier_only = Partner.objects.create(code='SUP-ONLY', name='纯供应商', kind='supplier')
        entry = Entry.objects.get(project=project, kind='receivable')
        milestones = [{'entry': entry.pk, 'title': entry.title, 'amount': str(entry.amount), 'due_date': TODAY}]

        # 总经理查看更正表单不能改客户，直接提交更换客户被 403 拒绝。
        gm_form = self.correction(sale, actor='general_manager')
        self.assertFalse(gm_form['can_change_customer'])
        self.correct(sale, milestones, status=403, customer=branch_b.pk)

        # 管理员查看表单可改客户，但若已有有效销项发票则拦截。
        admin_form = self.correction(sale, actor='admin')
        self.assertTrue(admin_form['can_change_customer'])
        self.assertEqual(admin_form['customer'], sale.customer_id)
        inv = Invoice.objects.create(
            direction=Invoice.Direction.OUTPUT,
            partner=sale.customer,
            sale=sale,
            project=project,
            entry=entry,
            invoice_number='INV-CUST-01',
            invoice_date=TODAY,
            amount='50.00',
            tax_amount='5.75',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        blocked = self.post(
            'admin',
            f'sales/{sale.pk}/correct/',
            {
                'expected_updated_at': admin_form['updated_at'],
                'reason': '销售选错分公司',
                'date': admin_form['date'],
                'contract_number': admin_form['contract_number'],
                'customer': branch_b.pk,
                'milestones': milestones,
            },
            status=409,
        )
        self.assertIn('销项发票', str(blocked))

        # 作废原发票后，纯供应商仍拒绝；换为有效客户分公司成功并同步项目与变更记录。
        inv.void_reason = '重开发票'
        inv.voided_at = timezone.now()
        inv.save(update_fields=['void_reason', 'voided_at'])
        self.post(
            'admin',
            f'sales/{sale.pk}/correct/',
            {
                'expected_updated_at': admin_form['updated_at'],
                'reason': '不能选纯供应商',
                'date': admin_form['date'],
                'contract_number': admin_form['contract_number'],
                'customer': supplier_only.pk,
                'milestones': milestones,
            },
            status=404,
        )
        old_name = sale.customer.name
        self.post(
            'admin',
            f'sales/{sale.pk}/correct/',
            {
                'expected_updated_at': admin_form['updated_at'],
                'reason': '销售选错分公司客户',
                'date': admin_form['date'],
                'contract_number': admin_form['contract_number'],
                'customer': branch_b.pk,
                'milestones': milestones,
            },
            status=200,
        )
        sale.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual((sale.customer_id, project.customer_id), (branch_b.pk, branch_b.pk))
        hist = self.get('admin', f'sales/{sale.pk}/change-history/')
        correct_evt = next(ev for ev in hist['events'] if ev['operation'] == 'sale.correct')
        self.assertIn({'field': '客户', 'before': old_name, 'after': '华东分公司'}, correct_evt['changes'])


class ScheduleDelayTests(Signed, TestCase):
    """调整工期：记录客户 / 我方原因，未完成任务顺延；销售负责人只能登记客户原因。"""

    def test_sales_records_customer_delay_and_tasks_shift(self):
        sale, project = self.signed()
        sale.due_date = date(2026, 12, 31)
        sale.save(update_fields=['due_date'])
        project.due_date = date(2026, 12, 15)
        project.save(update_fields=['due_date'])
        open_task = Task.objects.create(
            project=project, title='装配', kind='assembly', assignee=self.users['manager'], due_date=date(2026, 12, 10)
        )
        done = Task.objects.create(
            project=project,
            title='设计',
            kind='design',
            assignee=self.users['manager'],
            due_date=date(2026, 11, 10),
            status='done',
        )
        self.assertTrue(self.get('sales_manager', f'sales/{sale.pk}/')['can_delay'])
        self.post(
            'sales_manager',
            f'sales/{sale.pk}/delay/',
            {'due_date': '2027-01-20', 'cause': 'internal', 'reason': '我方装配延误'},
            status=403,
        )
        self.post(
            'sales_manager',
            f'sales/{sale.pk}/delay/',
            {'due_date': '2027-01-20', 'cause': 'customer', 'reason': '客户场地未就绪', 'shift_tasks': True},
        )
        project.refresh_from_db()
        open_task.refresh_from_db()
        done.refresh_from_db()
        self.assertEqual(project.due_date, date(2026, 12, 15))
        self.assertEqual(SalesOrder.objects.get(pk=sale.pk).due_date, date(2027, 1, 20))
        self.assertEqual(open_task.due_date, date(2026, 12, 10) + timedelta(days=20))
        self.assertEqual(done.due_date, date(2026, 11, 10))
        # 客户原因默认顺延未收清的固定日期收款节点，避免被算成逾期应收。
        entry = Entry.objects.get(project=project, kind='receivable')
        self.assertEqual(entry.due_date, date.fromisoformat(TODAY) + timedelta(days=20))

        self.post(
            'general_manager',
            f'sales/{sale.pk}/delay/',
            {'due_date': '2027-01-25', 'cause': 'internal', 'reason': '外协件晚到'},
        )
        open_task.refresh_from_db()
        self.assertEqual(open_task.due_date, date(2026, 12, 30))
        # 我方原因默认不动合同收款日。
        self.assertEqual(Entry.objects.get(pk=entry.pk).due_date, entry.due_date)
        history = self.get('general_manager', f'sales/{sale.pk}/delay/')
        self.assertEqual(str(history['due_date']), '2027-01-25')
        self.assertEqual(history['totals'], {'customer': 20, 'internal': 5})
        self.assertEqual([row['cause_label'] for row in history['results']], ['我方原因', '客户原因'])
        self.post(
            'general_manager',
            f'sales/{sale.pk}/delay/',
            {'due_date': '2027-01-25', 'cause': 'customer', 'reason': 'x'},
            status=400,
        )


class ProjectCodeChangeTests(Signed, TestCase):
    """签约后更正项目号：各单据按关联显示新号；新号不能与其他项目或其改掉的旧号重复。"""

    def change(self, role, code, project=None, reason='合同项目号更正'):
        project = project or self.project
        return self.clients[role].post(
            f'/api/business/projects/{project.pk}/change-code/',
            {'code': code, 'reason': reason},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

    def setUp(self):
        super().setUp()
        self.project = self.active_project()

    def test_change_code_follows_everywhere_and_audited(self):
        old = self.project.code
        self.assertEqual(self.change('member', 'XM-2026-001').status_code, 403)
        self.assertEqual(self.change('manager', 'XM-2026-001', reason='').status_code, 400)
        response = self.change('manager', '  XM-2026-001 ')
        self.assertEqual(response.status_code, 200, response.data)
        self.project.refresh_from_db()
        self.assertEqual(self.project.code, 'XM-2026-001')
        sale = SalesOrder.objects.get(project=self.project)
        self.assertEqual(self.get('general_manager', f'sales/{sale.pk}/')['project_code'], 'XM-2026-001')
        log = AuditLog.objects.get(operation='project.change_code')
        self.assertEqual((log.detail['before'], log.detail['after']), (old, 'XM-2026-001'))
        self.assertEqual(self.change('manager', 'XM-2026-001').status_code, 400)  # 与原号相同

    def test_code_must_be_unique_and_old_codes_not_reused(self):
        other = self.active_project()
        taken = self.change('manager', other.code)
        self.assertEqual(taken.status_code, 400)
        self.assertIn('已被其他项目使用', str(taken.data))
        old = self.project.code
        self.assertEqual(self.change('manager', 'XM-NEW').status_code, 200)
        reused = self.change('manager', old, project=other)
        self.assertEqual(reused.status_code, 400)
        self.assertIn('曾被其他项目使用后改掉', str(reused.data))
        # 本项目改回自己的旧号是允许的
        self.assertEqual(self.change('manager', old).status_code, 200)
        self.assertEqual(self.change('manager', 'bad\tcode').status_code, 400)
        self.assertEqual(self.change('manager', 'X' * 31).status_code, 400)
