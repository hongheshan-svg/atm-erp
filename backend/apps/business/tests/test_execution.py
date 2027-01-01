import hashlib
import io
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from openpyxl import Workbook
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    BOMLine,
    Delivery,
    Entry,
    ExpenseClaim,
    Item,
    Project,
    PurchaseOrder,
    SalesOrder,
    Stock,
    StockMove,
    Task,
    TimeEntry,
)
from apps.business.services import execution, transfers
from apps.business.tests.support import force_status
from apps.core.models import ActionReceipt, AuditLog
from apps.core.permissions import MONEY_READERS

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


class ExecutionFixtures(BusinessFixtures):
    def setup_execution(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))
        User.objects.filter(pk=self.users['member'].pk).update(hourly_cost=50)

    def task(self, project, kind='design', title=None):
        task_id = self.post(
            'manager',
            'tasks/',
            {'project': project.pk, 'kind': kind, 'title': title or kind, 'assignee': self.users['member'].pk},
            status=201,
        )['id']
        return Task.objects.get(pk=task_id)

    def complete(self, task, status=200):
        return self.post('manager', f'tasks/{task.pk}/complete/', {'reason': '检查完成'}, status=status)

    def time(self, task, hours='1', when=TODAY, status=200):
        return self.post(
            'manager',
            f'tasks/{task.pk}/time/',
            {'user': self.users['member'].pk, 'hours': hours, 'date': when, 'reason': '实际工作'},
            status=status,
        )

    def ready_project(self, *, equipment=1, warranty=12):
        project = self.active_project(equipment=equipment, warranty=warranty)
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '4'}]},
        )
        for kind in ('design', 'assembly', 'test'):
            self.complete(self.task(project, kind))
        return project

    def stock_and_issue(self, project, quantity='4'):
        self.post(
            'admin', 'stocks/opening/', {'item': self.item.pk, 'quantity': '5', 'unit_cost': '100', 'reason': '期初'}
        )
        stock = Stock.objects.get()
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'quantity': quantity, 'reason': '领料'},
        )
        return stock

    def deliver(self, project, *, quantity=1):
        result = self.post(
            'manager',
            f'projects/{project.pk}/ship/',
            {
                'date': TODAY,
                'quantity': quantity,
                'installer': self.users['member'].pk,
                'acceptor': self.users['manager'].pk,
            },
        )
        return Delivery.objects.get(pk=result['id'])

    def accept(self, delivery):
        self.complete(delivery.tasks.get(kind='install'))
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY, 'reason': '客户确认验收'})
        delivery.refresh_from_db()


class ProjectTypeTests(ExecutionFixtures, TestCase):
    def setUp(self):
        self.setup_execution()

    def create(self, kind, **extra):
        data = {
            'name': '样机',
            'manager': self.users['manager'].pk,
            'project_type': kind,
            'members': [self.users['member'].pk],
            **extra,
        }
        return Project.objects.get(pk=self.post('manager', 'projects/', data, status=201)['id'])

    def test_close_and_reopen_without_delivery(self):
        for kind in ('research', 'trial', 'self_use', 'presale'):
            project = self.create(kind)
            path = f'projects/{project.pk}/'
            self.assertEqual(self.get('manager', path)['customer_name'], '')
            self.assertFalse(self.get('manager', path)['requires_delivery'])
            self.assertEqual(self.get('manager', 'projects/', {'project_type': kind})['count'], 1)
            self.post('manager', path + 'ship/', {'quantity': 1}, status=409)
            task = self.task(project)
            checks = self.get('manager', path + 'readiness/')
            self.assertEqual(checks['ship'], [])
            self.assertNotIn('deliveries', [check['key'] for check in checks['close']])
            self.post('manager', path + 'close/', {'reason': '尚未完成'}, status=409)
            self.complete(task)
            self.post('member', path + 'close/', {'reason': '越权'}, status=403)
            self.post('manager', path + 'close/', {'reason': '内部确认完成'})
            self.assertEqual(self.get('manager', path)['status'], 'closed')
            self.post('manager', path + 'reopen/', {'reason': '补充设计'})
            self.assertEqual(self.get('manager', path)['status'], 'active')
        self.assertFalse(Delivery.objects.exists())
        self.assertFalse(Entry.objects.exists())

    def test_manager_links_quoted_sale_without_amending_it_and_sales_signs_on_same_project(self):
        owner = self.users['sales_manager'].pk
        project = self.create('presale', members=[owner], kickoff_date='2025-01-01', due_date='2027-02-28')
        other = self.create('presale', members=[owner])
        sale_id = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '报价设备',
                'customer': self.customer.pk,
                'manager': owner,
                'quote_amount': '800',
                'due_date': '2027-03-15',
            },
            status=201,
        )['id']
        before = SalesOrder.objects.values().get(pk=sale_id)
        path = f'projects/{project.pk}/'
        url = path + 'pending-sale/'
        data = {'sale_code': before['code'], 'reason': '对应前期设计'}
        sales_url = f'sales/{sale_id}/'
        self.post('member', url, data, status=403)
        self.post('manager', url, {**data, 'quote_amount': '15'}, status=400)
        self.post('manager', url, data, key='presale-link')
        self.post('manager', url, data, key='presale-link')
        self.assertEqual(SalesOrder.objects.values().get(pk=sale_id), before)
        self.assertFalse(Entry.objects.exists())
        self.assertEqual(self.get('manager', path)['pending_sale_code'], data['sale_code'])
        self.assertFalse(self.get('manager', path)['has_sale'])
        self.get('manager', sales_url, status=404)
        self.assertEqual(self.get('sales_manager', sales_url)['pending_project'], project.pk)
        self.post('manager', f'projects/{other.pk}/pending-sale/', data, status=409)
        for action in ('close', 'cancel'):
            self.post('manager', path + action + '/', {'reason': '不允许跳过关联'}, status=409)
        self.post('manager', path + 'edit/', {'members': [], 'reason': '去掉销售'}, status=409)
        self.post('sales_manager', sales_url + 'cancel/', {'reason': '尚未解除关联'}, status=409)
        sign = {'date': TODAY, 'milestones': [{'title': '合同款', 'amount': '800', 'due_date': TODAY}]}
        self.post('manager', sales_url + 'sign/', sign, status=403)
        self.post('sales_manager', sales_url + 'sign/', {**sign, 'presale_project': other.pk}, status=409)
        self.post('sales_manager', sales_url + 'sign/', {**sign, 'manager': project.manager_id}, status=409)
        self.post('manager', url, {**data, 'unlink': True})
        self.post('sales_manager', sales_url + 'sign/', {**sign, 'expected_pending_project': project.pk}, status=409)
        self.assertFalse(Entry.objects.exists())
        self.post('manager', url, data)
        signed = self.post('sales_manager', sales_url + 'sign/', sign, key='presale-sign')
        self.assertEqual(signed, self.post('sales_manager', sales_url + 'sign/', sign, key='presale-sign'))
        self.assertEqual(signed['project'], project.pk)
        project.refresh_from_db()
        self.assertIsNone(project.pending_sale_id)
        self.assertEqual(project.project_type, 'sales')
        self.assertEqual(project.entries.get().amount, Decimal('800'))
        self.assertEqual(project.kickoff_date, date(2025, 1, 1))
        self.assertEqual(project.due_date, date(2027, 2, 28))
        self.assertEqual(self.get('manager', path)['contract_due_date'], '2027-03-15')
        self.post('manager', path + 'edit/', {'due_date': '2027-04-02', 'reason': '现场延期'})
        project.refresh_from_db()
        self.assertEqual(project.due_date, date(2027, 4, 2))
        self.assertEqual(project.entries.get().due_date, date.fromisoformat(TODAY))
        self.assertEqual(SalesOrder.objects.get(pk=sale_id).due_date, date(2027, 3, 15))
        history = self.get('sales_manager', sales_url + 'change-history/')
        self.assertNotIn('project.edit', {event['operation'] for event in history['events']})
        self.post('manager', url, {**data, 'unlink': True}, status=409)
        self.post('manager', f'projects/{other.pk}/pending-sale/', data, status=409)
        self.post('manager', path + 'edit/', {'requirements': '改合同', 'reason': '越权'}, status=403)
        self.assertEqual(SalesOrder.objects.get(pk=sale_id).requirements, before['requirements'])

    def test_pending_sale_rejects_wrong_customer_missing_salesperson_draft_and_other_project(self):
        from apps.business.models import Partner

        owner = self.users['sales_manager'].pk
        sale = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '测试',
                'customer': self.customer.pk,
                'manager': owner,
            },
            status=201,
        )['id']
        data = {'sale_code': SalesOrder.objects.get(pk=sale).code, 'reason': '核对'}
        project = self.create('presale', members=[owner])
        url = f'projects/{project.pk}/pending-sale/'
        self.post('manager', url, data, status=409)
        self.post('sales_manager', f'sales/{sale}/quote/', {'amount': '50'})
        other = Partner.objects.create(code='OTHER', kind='customer', name='不同客户')
        for item in [
            self.create('presale'),
            self.create('presale', members=[owner], customer=other.pk),
            self.create('trial', members=[owner]),
        ]:
            self.post('manager', f'projects/{item.pk}/pending-sale/', data, status=409)
        Project.objects.filter(pk=project.pk).update(manager=self.users['general_manager'])
        self.post('manager', url, data, status=404)
        self.assertFalse(Project.objects.filter(pending_sale_id=sale).exists())

    def test_delivery_nodes_are_not_scheduled_until_conversion(self):
        project = self.create('presale', members=[self.users['sales_manager'].pk])
        params = {'project': project.pk}
        template = self.get('manager', 'tasks/milestone-template/', params)
        self.assertEqual([stage['value'] for stage in template['stages']], ['design', 'purchase', 'assembly', 'test'])
        self.assertFalse(any(node['system_managed'] for node in template['nodes']))
        summary = self.get('manager', 'tasks/milestone-summary/', params)
        self.assertEqual(summary['missing'], len(template['nodes']))
        self.post(
            'manager',
            'tasks/',
            {**params, 'kind': 'shipping', 'milestone': 'shipping_dispatch', 'assignee': project.manager_id},
            status=400,
        )
        sale = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '合同设备',
                'customer': self.customer.pk,
                'manager': self.users['sales_manager'].pk,
                'quote_amount': '800',
                'estimate_materials': '100',
                'estimate_labor': '20',
                'estimate_expenses': '30',
            },
            status=201,
        )['id']
        Project.objects.filter(pk=project.pk).update(budget_materials=50, budget_labor=60, budget_expenses=70)
        data = {
            'date': TODAY,
            'presale_project': project.pk,
            'milestones': [{'title': '合同款', 'amount': '800', 'due_date': TODAY}],
        }
        choices = f'sales/{sale}/presale-projects/'
        self.assertEqual(self.get('sales_manager', choices + f'{project.pk}/')['id'], project.pk)
        self.get('sales_manager', f'projects/{project.pk}/', status=403)
        self.post('sales_manager', f'sales/{sale}/sign/', data)
        project.refresh_from_db()
        self.assertEqual((project.budget_materials, project.budget_labor, project.budget_expenses), (50, 60, 70))
        self.assertEqual(len(self.get('manager', 'tasks/milestone-template/', params)['stages']), 6)
        self.assertTrue(self.get('manager', f'projects/{project.pk}/readiness/')['ship'])
        self.post('admin', f'sales/{sale}/unsign/', {'reason': '更正合同'})
        self.post('sales_manager', f'sales/{sale}/sign/', {k: v for k, v in data.items() if k != 'presale_project'})
        self.assertEqual(project.entries.filter(cancelled=False, kind='receivable').count(), 1)
        self.assertEqual(Project.objects.count(), 1)

    def test_customer_mismatch_and_completed_projects_cannot_convert(self):
        from apps.business.models import Partner

        other = Partner.objects.create(code='P2', kind='customer', name='其他客户')
        project = self.create('presale', customer=other.pk)
        closed = self.create('presale')
        self.post('manager', f'projects/{closed.pk}/close/', {'reason': '项目终止'})
        sale = self.post(
            'admin',
            'sales/',
            {
                'name': '合同设备',
                'customer': self.customer.pk,
                'manager': self.users['admin'].pk,
                'quote_amount': '800',
            },
            status=201,
        )['id']
        self.assertEqual(self.get('admin', f'sales/{sale}/presale-projects/')['count'], 0)
        for candidate in (project, closed, self.create('trial')):
            self.post(
                'admin',
                f'sales/{sale}/sign/',
                {
                    'date': TODAY,
                    'presale_project': candidate.pk,
                    'milestones': [{'title': '合同款', 'amount': '800', 'due_date': TODAY}],
                },
                status=409,
            )
        self.assertFalse(Entry.objects.exists())

    def test_type_edit_and_boundaries(self):
        for kind in ('sales', 'unknown'):
            self.post(
                'manager',
                'projects/',
                {'name': '未填客户', 'manager': self.users['manager'].pk, 'project_type': kind},
                status=400,
            )
        old = self.create('sales', customer=self.customer.pk)
        self.post('manager', f'projects/{old.pk}/close/', {'reason': '跳过交付'}, status=409)
        self.post(
            'manager',
            f'projects/{old.pk}/edit/',
            {'reason': '确认内部研发', 'project_type': 'research', 'customer': None},
        )
        old.refresh_from_db()
        self.assertIsNone(old.customer_id)
        self.post('manager', f'projects/{old.pk}/edit/', {'reason': '缺客户', 'project_type': 'sales'}, status=400)
        signed = self.active_project()
        self.post('manager', f'projects/{signed.pk}/edit/', {'reason': '跳过交付', 'project_type': 'trial'}, status=409)
        self.post('manager', f'projects/{signed.pk}/close/', {'reason': '跳过交付'}, status=409)

    def test_presale_sign_preserves_execution_facts_and_creates_receivable_once(self):
        from unittest.mock import patch

        from apps.business.services import finance

        project = self.create('presale', requirements='保留设计说明')
        path = f'projects/{project.pk}/'
        self.post(
            'manager',
            path + 'revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '4'}]},
        )
        task = self.task(project)
        self.time(task)
        self.complete(task)
        purchase = self.purchase(project, qty='4')
        self.post('manager', path + 'close/', {'reason': '采购未完成'}, status=409)
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '4'}], 'reason': '试制收货'},
        )
        stock = Stock.objects.get()
        self.post(
            'warehouse', 'stocks/issue/', {'project': project.pk, 'stock': stock.pk, 'quantity': 2, 'reason': '领料'}
        )
        self.post('manager', path + 'close/', {'reason': '应付未清'}, status=409)

        def facts():
            return (
                project.code,
                project.manager_id,
                list(project.members.values_list('pk', flat=True)),
                list(BOMLine.objects.filter(project=project).values()),
                list(project.purchases.values()),
                list(StockMove.objects.filter(project=project).order_by('pk').values()),
                list(Stock.objects.values()),
                list(project.entries.filter(kind='payable').values()),
                finance.cost(project),
            )

        before = facts()
        self.assertGreater(Decimal(before[-1]['materials']), 0)
        sale = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '合同设备',
                'customer': self.customer.pk,
                'manager': self.users['sales_manager'].pk,
                'quote_amount': '800',
            },
            status=201,
        )['id']
        url = f'sales/{sale}/'
        data = {
            'date': TODAY,
            'presale_project': project.pk,
            'milestones': [{'title': '合同款', 'amount': '800', 'due_date': TODAY}],
        }
        choices = url + 'presale-projects/'
        self.assertEqual(self.get('sales_manager', choices)['count'], 0)
        self.post('sales_manager', url + 'sign/', data, status=409)
        self.post('manager', url + 'sign/', data, status=403)
        self.assertEqual(
            self.get('admin', choices, {'search': project.code})['results'],
            [{'id': project.pk, 'code': project.code, 'name': project.name}],
        )
        self.post('admin', url + 'sign/', {**data, 'project_code': 'NEW'}, status=400)
        with (
            patch.object(finance, 'record_contract', side_effect=RuntimeError('应收失败')),
            self.assertRaises(RuntimeError),
        ):
            self.post('admin', url + 'sign/', data)
        project.refresh_from_db()
        self.assertEqual(project.project_type, 'presale')
        self.assertFalse(AuditLog.objects.filter(operation='project.convert_presale').exists())
        self.assertEqual(before, facts())
        result = self.post('admin', url + 'sign/', data, key='convert-presale')
        self.assertEqual(result, self.post('admin', url + 'sign/', data, key='convert-presale'))
        project.refresh_from_db()
        self.assertEqual((result['project'], project.project_type, project.status), (project.pk, 'sales', 'active'))
        self.assertEqual((project.customer, project.requirements), (self.customer, '保留设计说明'))
        self.assertEqual(before, facts())
        self.assertEqual(Project.objects.count(), 1)
        self.assertEqual(project.entries.get(kind='receivable').amount, 800)
        self.assertEqual(self.get('admin', choices)['count'], 0)
        self.post('manager', path + 'close/', {'reason': '转正后必须验收'}, status=409)


class ExecutionTests(ExecutionFixtures, TestCase):
    def test_task_time_receipt_and_net_history_survive_correction_and_archiving(self):
        project = self.active_project()
        task = self.task(project)
        self.complete(task)
        receipt = self.time(task, '9')
        self.assertEqual(receipt['task'], task.pk)
        self.assertEqual(Decimal(receipt['hours']), Decimal('9'))
        self.assertEqual(receipt['date'], TODAY)
        self.post('manager', f'time/{receipt["id"]}/amend/', {'hours': '2.5', 'date': TODAY, 'reason': '核对更正'})
        self.post('admin', 'record-deletions/', {'resource': 'time', 'ids': [receipt['id']], 'reason': '归档原记录'})
        self.post(
            'manager',
            f'tasks/{task.pk}/time/',
            {'user': self.users['manager'].pk, 'date': TODAY, 'hours': '1', 'reason': '经理协同'},
        )
        other = self.task(project, title='另一任务')
        self.time(other, '3')
        response = self.clients['member'].get(f'/api/business/tasks/{task.pk}/time-records/', {'page_size': 2})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 4)
        self.assertEqual(len(response.data['results']), 2)
        self.assertEqual(Decimal(response.data['summary']['logged_hours']), Decimal('3.5'))
        self.assertEqual(Decimal(response.data['summary']['my_hours']), Decimal('2.5'))
        own = self.clients['member'].get(f'/api/business/tasks/{task.pk}/time-records/', {'mine': 'true'})
        self.assertEqual(own.data['count'], 3)
        self.assertTrue(all(row['user'] == self.users['member'].pk for row in own.data['results']))
        archived = next(row for row in own.data['results'] if row['id'] == receipt['id'])
        self.assertTrue(archived['archived'])
        self.assertIsNotNone(archived['reversed_by'])
        self.assertNotIn('hourly_cost', archived)
        self.assertNotIn('cost', archived)
        detail = self.clients['member'].get(f'/api/business/tasks/{task.pk}/').data
        self.assertEqual(detail['logged_hours'], '3.50')
        self.assertEqual(detail['time_entry_count'], 4)
        listed = self.clients['member'].get('/api/business/tasks/', {'project': project.pk}).data['results']
        self.assertEqual(next(row['logged_hours'] for row in listed if row['id'] == task.pk), '3.50')
        exported = self.clients['member'].get('/api/business/tasks/export/', {'project': project.pk})
        self.assertEqual(exported.status_code, 200)
        self.assertIn('已登记净工时（小时）', exported.content.decode('utf-8-sig'))
        self.assertIn('3.50', exported.content.decode('utf-8-sig'))

    def test_task_time_history_empty_and_project_scope(self):
        task = self.task(self.active_project())
        response = self.clients['member'].get(f'/api/business/tasks/{task.pk}/time-records/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['results'], [])
        self.assertEqual(Decimal(response.data['summary']['logged_hours']), 0)
        receipt_key = str(uuid.uuid4())
        body = {'hours': '1.5', 'date': TODAY, 'reason': '回执核对'}
        receipt = self.post('manager', f'tasks/{task.pk}/time/', body, key=receipt_key)
        self.assertEqual(self.post('manager', f'tasks/{task.pk}/time/', body, key=receipt_key), receipt)
        self.assertEqual(TimeEntry.objects.filter(task=task).count(), 1)
        outside = Project.objects.create(
            code='PRIVATE', name='未参与项目', customer=self.customer, manager=self.users['admin'], status='active'
        )
        hidden = Task.objects.create(project=outside, kind='design', title='不可见任务', assignee=self.users['admin'])
        self.assertEqual(self.clients['member'].get(f'/api/business/tasks/{hidden.pk}/time-records/').status_code, 404)
        self.assertEqual(
            self.clients['member'].get(f'/api/business/tasks/{task.pk}/time-records/', {'mine': 'other'}).status_code,
            400,
        )

    def test_task_list_filters_open_projects_and_several_kinds(self):
        engineer = self.users['mechanical_engineer']
        # 报价项目先建、排在前面：主管代录入口只看第一条时会被它的 can_confirm=False 误导。
        quoted = Project.objects.create(
            code='QUOTED', name='报价项目', customer=self.customer, manager=self.users['manager'], status='quoted'
        )
        active = self.active_project()
        for project in (quoted, active):
            project.members.add(engineer)
            project.task_supervisors = {'mechanical': engineer.pk}
            project.save(update_fields=['task_supervisors'])
        early = Task.objects.create(
            project=quoted, kind='design', discipline='mechanical', title='报价期设计', assignee=self.users['member']
        )
        running = Task.objects.create(
            project=active, kind='design', discipline='mechanical', title='执行期设计', assignee=self.users['member']
        )
        url = '/api/business/tasks/'
        client = self.clients['mechanical_engineer']
        supervised = client.get(url, {'supervisor': engineer.pk}).data['results']
        self.assertEqual(supervised[0]['id'], early.pk)
        self.assertFalse(supervised[0]['can_confirm'])
        opened = client.get(url, {'supervisor': engineer.pk, 'project_open': 'true', 'page_size': 1}).data
        self.assertEqual(opened['results'][0]['project'], active.pk)
        self.assertTrue(opened['results'][0]['can_confirm'])
        self.assertIn(running.pk, [row['id'] for row in client.get(url, {'project_open': 'true'}).data['results']])
        others = client.get(url, {'supervisor': engineer.pk, 'project_open': 'false'}).data['results']
        self.assertEqual([row['id'] for row in others], [early.pk])
        Task.objects.create(project=active, kind='assembly', title='整机装配', assignee=self.users['member'])
        Task.objects.create(project=active, kind='service', title='售后维修', assignee=self.users['member'])
        kinds = self.clients['manager'].get(url, {'project': active.pk, 'kind__in': 'assembly,service'}).data
        self.assertEqual(sorted(row['kind'] for row in kinds['results']), ['assembly', 'service'])
        single = self.clients['manager'].get(url, {'project': active.pk, 'kind': 'design'}).data['results']
        self.assertTrue(single and all(row['kind'] == 'design' for row in single))

    def test_manager_only_change_rejects_when_old_manager_has_open_task(self):
        project = self.active_project()
        old = self.users['manager']
        new = User.objects.create_user(username='manager2', role='manager')
        task_id = self.post(
            'manager',
            'tasks/',
            {'project': project.pk, 'kind': 'design', 'title': '经理自领设计', 'assignee': old.pk},
            status=201,
        )['id']
        before_members = set(project.members.values_list('pk', flat=True))
        audits = AuditLog.objects.count()
        result = self.clients['admin'].post(
            f'/api/business/projects/{project.pk}/edit/',
            {'manager': new.pk, 'reason': '负责人交接'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(result.status_code, 409, result.data)
        self.assertIn('原负责人', str(result.data))
        project.refresh_from_db()
        self.assertEqual(project.manager_id, old.pk)
        self.assertEqual(set(project.members.values_list('pk', flat=True)), before_members)
        self.assertEqual(AuditLog.objects.count(), audits)
        self.assertEqual(Task.objects.get(pk=task_id).assignee_id, old.pk)

    def test_manager_only_change_allows_old_manager_kept_as_member_or_task_done(self):
        project = self.active_project()
        old = self.users['manager']
        new = User.objects.create_user(username='manager2', role='manager')
        task_id = self.post(
            'manager',
            'tasks/',
            {'project': project.pk, 'kind': 'design', 'title': '经理自领设计', 'assignee': old.pk},
            status=201,
        )['id']
        # Kept as member in the same request: allowed.
        self.post(
            'admin',
            f'projects/{project.pk}/edit/',
            {'manager': new.pk, 'members': [self.users['member'].pk, old.pk], 'reason': '保留为成员'},
        )
        self.assertTrue(project.members.filter(pk=old.pk).exists())
        # Already a member: swapping back and forth by manager only is allowed too.
        self.post('admin', f'projects/{project.pk}/edit/', {'manager': old.pk, 'reason': '换回'})
        self.post('manager', f'tasks/{task_id}/complete/', {'reason': '完成'})
        # Task done: a manager-only change without membership is allowed.
        self.post('admin', f'projects/{project.pk}/edit/', {'members': [self.users['member'].pk], 'reason': '清理成员'})
        self.post('admin', f'projects/{project.pk}/edit/', {'manager': new.pk, 'reason': '负责人交接'})
        project.refresh_from_db()
        self.assertEqual(project.manager_id, new.pk)

    def setUp(self):
        self.setup_execution()

    def test_standalone_project_cannot_change_delivery_terms_after_shipping(self):
        project = Project.objects.create(
            code='INTERNAL',
            name='内部设备',
            customer=self.customer,
            manager=self.users['manager'],
            status='delivering',
            equipment_quantity=2,
        )
        Delivery.objects.create(code='INTERNAL-D', project=project, quantity=2, shipped_date=TODAY)
        self.assertIsNone(project.contract_date)
        for field, value in [('equipment_quantity', 1), ('warranty_months', 0), ('customer', self.customer.pk)]:
            self.post(
                'manager', f'projects/{project.pk}/edit/', {field: value, 'reason': '不应覆盖交付约定'}, status=409
            )
        project.refresh_from_db()
        self.assertEqual((project.equipment_quantity, project.warranty_months), (2, 12))
        self.post('manager', f'projects/{project.pk}/edit/', {'requirements': '补充说明', 'reason': '记录执行情况'})
        project.refresh_from_db()
        self.assertEqual(project.requirements, '补充说明')

    def test_full_api_chain_from_sales_to_two_deliveries_and_after_sales(self):
        project = self.ready_project(equipment=2, warranty=0)
        design = project.tasks.get(kind='design')
        original = self.time(design, '3')['id']
        self.post('manager', f'time/{original}/amend/', {'hours': '2', 'date': TODAY, 'reason': '更正误记'})
        for kind in ('assembly', 'test'):
            self.time(project.tasks.get(kind=kind))
        purchase = self.purchase(project, over_bom_reason='备件随整线一并采购')
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '5'}], 'reason': '全部收货'},
        )
        stock = Stock.objects.get()
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'quantity': '4', 'reason': '两台设备生产领料'},
        )
        deliveries = []
        for _ in range(2):
            delivery = self.deliver(project)
            self.time(delivery.tasks.get(kind='install'))
            self.accept(delivery)
            deliveries.append(delivery)
        project.refresh_from_db()
        self.assertEqual(project.status, 'warranty')
        self.assertTrue(all(d.warranty_until == date.fromisoformat(TODAY) for d in deliveries))
        service_payload = {
            'delivery': deliveries[0].pk,
            'date': TODAY,
            'title': '质保换件',
            'assignee': self.users['member'].pk,
        }
        free_id = self.post('manager', f'projects/{project.pk}/service/', service_payload)['id']
        free_task = Task.objects.get(pk=free_id)
        self.assertFalse(Entry.objects.filter(task=free_task).exists())
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'task': free_id, 'quantity': '1', 'reason': '售后换件'},
        )
        self.time(free_task)
        self.post('manager', f'projects/{project.pk}/close/', {'reason': '尚有售后任务'}, status=409)
        self.complete(free_task)
        tomorrow = date.fromisoformat(TODAY) + timedelta(days=1)
        with freeze_today(tomorrow):
            paid_id = self.post(
                'manager',
                f'projects/{project.pk}/service/',
                {**service_payload, 'date': tomorrow.isoformat(), 'title': '质保外维护', 'fee': '300'},
            )['id']
            paid_task = Task.objects.get(pk=paid_id)
            self.time(paid_task, when=tomorrow.isoformat())
            self.complete(paid_task)
        self.assertEqual(Entry.objects.get(task_id=paid_id).amount, Decimal('300'))
        self.post(
            'finance',
            'entries/expense/',
            {'project': project.pk, 'title': '现场差旅', 'amount': '50', 'due_date': TODAY},
            status=201,
        )
        self.post('manager', f'projects/{project.pk}/close/', {'reason': '还未结清款项'}, status=409)
        entries = self.clients['finance'].get('/api/business/entries/', {'project': project.pk}).data['results']
        self.assertEqual(sum(Decimal(e['amount']) for e in entries if e['kind'] == 'receivable'), Decimal('10300'))
        for entry in entries:
            self.post(
                'finance',
                f'entries/{entry["id"]}/pay/',
                {
                    'amount': entry['balance'],
                    'date': TODAY,
                    'reason': '银行到账确认',
                    **(self.reconciliation_data(entry['id']) if entry['purchase'] else {}),
                },
            )
        result = self.clients['finance'].get(f'/api/business/projects/{project.pk}/cost/').data
        self.assertEqual(
            result,
            {
                'materials': '500.00',
                'purchase_return_variance': '0.00',
                'auxiliary': '0.00',
                'labor': '400.00',
                'expenses': '50.00',
                'service_materials': '100.00',
                'service_labor': '100.00',
                'service_expenses': '0.00',
                'service_total': '200.00',
                'delivery_total': '750.00',
                'total': '950.00',
            },
        )
        close_key = str(uuid.uuid4())
        self.post('manager', f'projects/{project.pk}/close/', {'reason': '全部履约并结清'}, key=close_key)
        self.post('manager', f'projects/{project.pk}/close/', {'reason': '全部履约并结清'}, key=close_key)
        project.refresh_from_db()
        self.assertEqual(project.status, 'closed')
        self.post('manager', f'projects/{project.pk}/reopen/', {'reason': '后续仍可登记售后'})
        project.refresh_from_db()
        self.assertEqual(project.status, 'warranty')
        self.assertEqual(self.clients['finance'].get(f'/api/business/projects/{project.pk}/cost/').data, result)

    def test_stage_gates_shipping_and_acceptance(self):
        project = self.active_project()
        assembly = self.task(project, 'assembly')
        self.complete(assembly)  # 阶段可交叉推进，发货仍校验所有必需阶段。
        design = self.task(project)
        self.complete(design)
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.complete(self.task(project, 'test'))
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '4'}]},
        )
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        acceptance = delivery.tasks.get(kind='acceptance')
        self.post('manager', f'tasks/{acceptance.pk}/complete/', {'reason': '不能直接验收'}, status=409)
        # 推进检查只提示安装未点完成，不拦截验收；验收时安装任务随之完成，完成日期取验收日期。
        readiness = self.clients['manager'].get(f'/api/business/projects/{project.pk}/readiness/').data['accept']
        install_check = next(item for item in readiness if item['key'] == 'install')
        self.assertEqual((install_check['ok'], install_check['blocking']), (False, False))
        install = delivery.tasks.get(kind='install')
        Task.objects.filter(pk=install.pk).update(started_date=date.fromisoformat(TODAY) + timedelta(days=1))
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY}, status=400)
        Task.objects.filter(pk=install.pk).update(started_date=None)
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY})
        install.refresh_from_db()
        self.assertEqual((install.status, str(install.completed_date)), ('done', TODAY))
        self.assertEqual(
            AuditLog.objects.get(operation='task.complete', resource=f'task:{install.pk}').detail['reason'],
            '随交付验收完成',
        )
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)

    def test_complete_task_can_log_own_hours_in_the_same_step(self):
        project = self.active_project()
        task = self.task(project)
        before = TimeEntry.objects.count()
        self.post('manager', f'tasks/{task.pk}/complete/', {'completed_date': TODAY, 'work': '只写内容'}, status=400)
        # 超过 24 小时须有开始日期才能按天拆分。
        self.post('manager', f'tasks/{task.pk}/complete/', {'completed_date': TODAY, 'hours': '25'}, status=400)
        task.refresh_from_db()
        self.assertEqual((task.status, TimeEntry.objects.count()), ('open', before))
        result = self.post(
            'manager', f'tasks/{task.pk}/complete/', {'completed_date': TODAY, 'hours': '3.5', 'work': '出图'}
        )
        task.refresh_from_db()
        entry = TimeEntry.objects.get(task=task)
        self.assertEqual(task.status, 'done')
        self.assertEqual(
            (entry.user, str(entry.date), entry.hours, entry.reason),
            (self.users['manager'], TODAY, Decimal('3.5'), '出图'),
        )
        self.assertEqual(result['time']['hours'], '3.50')
        # 不填工时与以前一样只完成任务。
        other = self.task(project, 'assembly')
        self.complete(other)
        self.assertFalse(TimeEntry.objects.filter(task=other).exists())

    def test_time_over_several_days_is_split_evenly_per_day(self):
        project = self.active_project()
        task = self.task(project)
        end = date.fromisoformat(TODAY)
        start = end - timedelta(days=2)
        self.assertGreater(project.contract_date, start)
        self.post('manager', f'projects/{project.pk}/edit/', {'kickoff_date': start.isoformat(), 'reason': '前期设计'})
        project.refresh_from_db()
        self.assertEqual((project.kickoff_date, project.contract_date), (start, end))
        before = TimeEntry.objects.count()
        base = {'user': self.users['manager'].pk, 'start_date': start.isoformat(), 'date': TODAY}
        # 开始晚于结束、超过最长天数、合计不足每天 0.01 小时都拒绝，不留半截记录。
        self.post(
            'manager',
            f'tasks/{task.pk}/time/',
            {**base, 'start_date': TODAY, 'date': start.isoformat(), 'hours': '8'},
            status=400,
        )
        self.post(
            'manager',
            f'tasks/{task.pk}/time/',
            {**base, 'start_date': (end - timedelta(days=62)).isoformat(), 'hours': '100'},
            status=400,
        )
        self.post('manager', f'tasks/{task.pk}/time/', {**base, 'hours': '0.02'}, status=400)
        # 某一天拆分后超过 24 小时：整笔回滚。
        self.post('manager', f'tasks/{task.pk}/time/', {**base, 'hours': '73'}, status=409)
        self.assertEqual(TimeEntry.objects.count(), before)
        result = self.post('manager', f'tasks/{task.pk}/time/', {**base, 'hours': '40', 'reason': '三维画图'})
        entries = list(TimeEntry.objects.filter(task=task).order_by('date'))
        self.assertEqual(
            [(e.date, e.hours) for e in entries],
            [(start, Decimal('13.34')), (start + timedelta(days=1), Decimal('13.33')), (end, Decimal('13.33'))],
        )
        self.assertTrue(all(e.reason == '三维画图' for e in entries))
        self.assertEqual(sum(e.hours for e in entries), Decimal('40'))
        self.assertEqual(result['hours'], '40.00')
        self.assertIn('3 天', result['date'])
        # 完成任务填写超过 24 小时：按实际开始至完成日期拆分。
        other = self.task(project, 'assembly')
        self.post(
            'manager',
            f'tasks/{other.pk}/complete/',
            {'started_date': start.isoformat(), 'completed_date': TODAY, 'hours': '25.5', 'work': '装配'},
        )
        self.assertEqual(
            [e.hours for e in TimeEntry.objects.filter(task=other).order_by('date')], [Decimal('8.50')] * 3
        )

    def test_ship_writes_optional_install_and_acceptance_deadlines(self):
        project = self.ready_project(equipment=2)
        self.stock_and_issue(project)
        shipped = date.fromisoformat(TODAY)
        base = {
            'date': TODAY,
            'quantity': 1,
            'installer': self.users['member'].pk,
            'acceptor': self.users['manager'].pk,
        }
        before = Delivery.objects.count(), Task.objects.count(), ActionReceipt.objects.count()
        for key in ('install_due_date', 'acceptance_due_date'):
            with self.subTest(key=key):
                early = (shipped - timedelta(days=1)).isoformat()
                denied = self.post('manager', f'projects/{project.pk}/ship/', {**base, key: early}, status=400)
                self.assertIn('不能早于发货日期', str(denied[key]))
                self.post('manager', f'projects/{project.pk}/ship/', {**base, key: '2026/09/30'}, status=400)
        self.assertEqual((Delivery.objects.count(), Task.objects.count(), ActionReceipt.objects.count()), before)
        install_due, acceptance_due = shipped + timedelta(days=3), shipped + timedelta(days=10)
        result = self.post(
            'manager',
            f'projects/{project.pk}/ship/',
            {**base, 'install_due_date': install_due.isoformat(), 'acceptance_due_date': acceptance_due.isoformat()},
        )
        delivery = Delivery.objects.get(pk=result['id'])
        self.assertEqual(
            dict(delivery.tasks.values_list('kind', 'due_date')), {'install': install_due, 'acceptance': acceptance_due}
        )

        def progress_due():
            rows = (
                self.clients['manager']
                .get(f'/api/business/projects/{project.pk}/progress/', {'category': 'deliveries'})
                .data['results']
            )
            return next(str(row['due_date']) for row in rows if row['title'] == delivery.code)

        # 流程进度交付行按未完成的安装任务取期限，安装完成后改看验收期限。
        self.assertEqual(progress_due(), install_due.isoformat())
        self.complete(delivery.tasks.get(kind='install'))
        self.assertEqual(progress_due(), acceptance_due.isoformat())
        # 期限可与发货同日；留空保持原样（不设期限）。
        second = Delivery.objects.get(
            pk=self.post(
                'manager',
                f'projects/{project.pk}/ship/',
                {**base, 'install_due_date': TODAY, 'acceptance_due_date': ''},
            )['id']
        )
        self.assertEqual(dict(second.tasks.values_list('kind', 'due_date')), {'install': shipped, 'acceptance': None})

    def test_partial_delivery_requires_proportional_materials(self):
        project = self.ready_project(equipment=2)
        stock = self.stock_and_issue(project, quantity='2')
        self.deliver(project)
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'quantity': '2', 'reason': '第二台补足领料'},
        )
        self.deliver(project)
        self.assertEqual(project.deliveries.count(), 2)

    def test_zero_rate_correction_keeps_net_hours_and_rejects_replay(self):
        from django.utils import timezone

        from apps.business.services import reports

        project = self.active_project()
        person = self.users['member']
        User.objects.filter(pk=person.pk).update(hourly_cost=0)
        entry_id = self.time(self.task(project), '3')['id']
        original = TimeEntry.objects.get(pk=entry_id)
        path = f'time/{entry_id}/amend/'
        data = {'hours': '3', 'date': str(original.date), 'reason': '核对原标准', 'verified_hourly_cost': '50'}
        self.assertIn('labor_rate', [r['key'] for r in reports.data_health(timezone.localdate())['issues']])
        self.post('manager', path, data, status=403)
        self.post('admin', path, data, status=409)
        User.objects.filter(pk=person.pk).update(hourly_cost=50)
        self.post('admin', path, data)
        self.post('admin', path, data, status=409)
        self.assertEqual(sum(TimeEntry.objects.values_list('hours', flat=True)), 3)
        self.assertEqual(sum(TimeEntry.objects.values_list('cost', flat=True)), 150)
        self.assertNotIn('labor_rate', [r['key'] for r in reports.data_health(timezone.localdate())['issues']])

    def test_time_amend_keeps_original_rate_and_rejects_repeat(self):
        project = self.active_project()
        task = self.task(project)
        time_id = self.time(task, '3')['id']
        User.objects.filter(pk=self.users['member'].pk).update(hourly_cost=100)
        actual = (project.contract_date - timedelta(days=1)).isoformat()
        changed_id = self.post('manager', f'time/{time_id}/amend/', {'hours': '2', 'date': actual, 'reason': '更正'})[
            'id'
        ]
        changed = TimeEntry.objects.get(pk=changed_id)
        self.assertEqual((str(changed.date), changed.cost), (actual, Decimal('100')))
        self.assertEqual(sum(TimeEntry.objects.values_list('hours', flat=True)), Decimal('2'))
        self.assertEqual(sum(TimeEntry.objects.values_list('cost', flat=True)), Decimal('100'))
        self.post(
            'manager', f'time/{time_id}/amend/', {'hours': '1', 'date': TODAY, 'reason': '原记录已更正'}, status=409
        )
        response = self.clients['member'].get('/api/business/time/', {'task__project': project.pk})
        self.assertEqual(response.data['count'], 3)
        records = {row['id']: row for row in response.data['results']}
        reverse_id = records[time_id]['reversed_by']
        self.assertEqual(records[reverse_id]['reversal_of'], time_id)
        self.assertIsNone(records[changed_id]['reversed_by'])
        self.assertTrue(all('cost' not in row and 'hourly_cost' not in row for row in response.data['results']))

    def test_daily_time_limit_and_permission(self):
        project = self.active_project()
        task = self.task(project)
        self.time(task, '23')
        self.time(task, '2', status=409)
        self.post(
            'member',
            f'tasks/{task.pk}/time/',
            {'user': self.users['manager'].pk, 'hours': '1', 'date': TODAY, 'reason': '冒记他人工时'},
            status=403,
        )
        self.post('finance', f'tasks/{task.pk}/complete/', {'reason': '不是负责人'}, status=403)
        future = (date.fromisoformat(TODAY) + timedelta(days=1)).isoformat()
        self.time(task, '1', when=future, status=400)

    def test_project_member_change_cannot_strand_open_tasks(self):
        project = self.active_project()
        task = self.task(project)
        self.post('manager', f'projects/{project.pk}/edit/', {'members': [], 'reason': '移除人员'}, status=409)
        self.post('manager', f'tasks/{task.pk}/assign/', {'assignee': self.users['manager'].pk, 'reason': '经理接手'})
        self.post('manager', f'projects/{project.pk}/edit/', {'members': [], 'reason': '交接完成'})
        self.assertEqual(self.clients['member'].get(f'/api/business/tasks/{task.pk}/').status_code, 404)
        self.assertEqual(self.clients['member'].get(f'/api/business/projects/{project.pk}/').status_code, 404)
        self.post(
            'manager',
            f'projects/{project.pk}/edit/',
            {'equipment_quantity': 2, 'reason': '不能直接改已签约数量'},
            status=409,
        )

    def test_cancel_project_refund_and_reopen_preserve_contract_and_cost(self):
        project = self.active_project()
        task = self.task(project)
        self.time(task)
        entry = project.entries.get(kind='receivable')
        self.post('finance', f'entries/{entry.pk}/pay/', {'amount': '500', 'date': TODAY, 'reason': '预收'})
        self.post('manager', f'projects/{project.pk}/cancel/', {'reason': '客户取消'})
        task.refresh_from_db()
        self.assertEqual(task.status, 'cancelled')
        entry.refresh_from_db()
        self.assertEqual(entry.credit_amount, Decimal('10000'))
        self.post(
            'finance',
            f'entries/{entry.pk}/refund/',
            {'amount': '500', 'date': TODAY, 'reason': '预收款退还', **self.reconciliation_data(entry)},
        )
        self.post('manager', f'projects/{project.pk}/reopen/', {'reason': '客户恢复项目'})
        self.assertEqual(project.entries.count(), 1)
        entry.refresh_from_db()
        self.assertEqual((entry.amount, entry.credit_amount), (Decimal('10000'), Decimal('0')))
        self.post('manager', f'tasks/{task.pk}/reopen/', {'reason': '恢复原设计任务'})
        self.assertEqual(
            self.clients['finance'].get(f'/api/business/projects/{project.pk}/cost/').data['labor'], '50.00'
        )

    def test_remove_bom_replay_keeps_soft_deleted_history(self):
        project = self.active_project()
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '4'}]},
        )
        line = BOMLine.objects.get()
        key = str(uuid.uuid4())
        self.post('manager', f'bom/{line.pk}/remove/', {'reason': '不再使用'}, key=key)
        self.post('manager', f'bom/{line.pk}/remove/', {'reason': '不再使用'}, key=key)
        self.assertFalse(BOMLine.objects.exists())
        self.assertTrue(BOMLine.all_objects.get(pk=line.pk).is_deleted)
        self.assertEqual(ActionReceipt.objects.filter(key=key).count(), 1)

    def test_service_fee_cancellation_and_reopening_restore_same_entry(self):
        project = self.ready_project(warranty=0)
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        self.accept(delivery)
        tomorrow = date.fromisoformat(TODAY) + timedelta(days=1)
        with freeze_today(tomorrow):
            task_id = self.post(
                'manager',
                f'projects/{project.pk}/service/',
                {
                    'delivery': delivery.pk,
                    'date': tomorrow.isoformat(),
                    'title': '收费检修',
                    'fee': '300',
                    'assignee': self.users['member'].pk,
                },
            )['id']
        entry = Entry.objects.get(task_id=task_id)
        self.post('manager', f'tasks/{task_id}/cancel/', {'reason': '客户暂缓'})
        entry.refresh_from_db()
        self.assertEqual(entry.credit_amount, Decimal('300'))
        self.post('manager', f'tasks/{task_id}/reopen/', {'reason': '客户确认继续'})
        entry.refresh_from_db()
        self.assertEqual(entry.credit_amount, Decimal('0'))
        self.assertEqual(Entry.objects.filter(task_id=task_id).count(), 1)

    def test_service_date_and_fee_are_validated_by_server(self):
        project = self.ready_project(warranty=0)
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        payload = {'delivery': delivery.pk, 'date': TODAY, 'title': '维修', 'assignee': self.users['member'].pk}
        self.post('manager', f'projects/{project.pk}/service/', payload, status=409)
        self.accept(delivery)
        self.post('manager', f'projects/{project.pk}/service/', {**payload, 'fee': '1'}, status=400)
        tomorrow = date.fromisoformat(TODAY) + timedelta(days=1)
        with freeze_today(tomorrow):
            self.post(
                'manager',
                f'projects/{project.pk}/service/',
                {**payload, 'date': tomorrow.isoformat(), 'fee': '0'},
                status=400,
            )

    def test_prior_year_delivery_warranty_purchase_and_issue_is_service_cost(self):
        previous = date.fromisoformat(TODAY) - timedelta(days=300)
        with (
            freeze_today(previous),
            patch('apps.business.tests.test_commercial_chain.TODAY', previous.isoformat()),
            patch('apps.business.tests.test_execution.TODAY', previous.isoformat()),
        ):
            project = self.ready_project(warranty=24)
            stock = self.stock_and_issue(project)
            delivery = self.deliver(project)
            self.accept(delivery)
        task = self.post(
            'manager',
            f'projects/{project.pk}/service/',
            {
                'delivery': delivery.pk,
                'date': TODAY,
                'title': '保内换件',
                'assignee': self.users['member'].pk,
            },
        )['id']
        row = {
            'group': 'W1',
            'project': project.code,
            'supplier': self.supplier.code,
            'item': self.item.code,
            'quantity': '1',
            'unit_price': '100',
            'order_date': TODAY,
            'due_date': TODAY,
            'over_bom_reason': '原项目质保补买',
        }
        columns = transfers.SCHEMAS['purchases'][1]
        book = Workbook()
        book.active.append([label for label, _ in columns])
        book.active.append([row.get(key, '') for _, key in columns])
        stream = io.BytesIO()
        book.save(stream)
        preview = self.clients['purchaser'].post(
            '/api/business/purchases/import-file/',
            {'file': SimpleUploadedFile('warranty.xlsx', stream.getvalue())},
            format='multipart',
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertTrue(preview.data['can_import'], preview.data)
        self.assertFalse(PurchaseOrder.objects.filter(project=project).exists())
        self.post('purchaser', 'purchases/import-confirm/', {'token': preview.data['token']})
        po = PurchaseOrder.objects.get(project=project)
        self.post('purchaser', f'purchases/{po.pk}/submit/')
        self.post('manager', f'purchases/{po.pk}/approve/')
        self.post(
            'warehouse',
            f'purchases/{po.pk}/receive/',
            {'lines': [{'line': po.lines.get().pk, 'quantity': '1'}], 'reason': '保修采购收货'},
        )
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'task': task, 'quantity': '1', 'reason': '保修领料'},
        )
        move = StockMove.objects.get(kind='issue', task_id=task)
        self.assertEqual(move.project_id, project.pk)
        self.assertEqual(project.entries.filter(kind='payable').count(), 1)
        self.assertEqual(project.entries.filter(kind='receivable').count(), 1)
        from apps.business.services.finance import costs

        self.assertEqual(Decimal(costs([project.pk])[project.pk]['service_total']), 100)

    def test_in_warranty_chargeable_service_requires_non_warranty_reason(self):
        project = self.ready_project()
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        self.accept(delivery)
        payment_due = date.fromisoformat(TODAY) + timedelta(days=30)
        payload = {
            'delivery': delivery.pk,
            'date': TODAY,
            'title': '客户误操作撞机维修',
            'assignee': self.users['member'].pk,
            'fee': '800',
            'fee_due_date': payment_due.isoformat(),
        }
        before = Task.objects.count(), Entry.objects.count(), ActionReceipt.objects.count()
        for reason in (None, '  '):
            with self.subTest(reason=reason):
                data = payload if reason is None else {**payload, 'charge_reason': reason}
                denied = self.post('manager', f'projects/{project.pk}/service/', data, status=400)
                self.assertIn('非质保责任原因', str(denied['charge_reason']))
        self.assertEqual((Task.objects.count(), Entry.objects.count(), ActionReceipt.objects.count()), before)
        task_id = self.post(
            'manager', f'projects/{project.pk}/service/', {**payload, 'charge_reason': '客户误操作撞机，非质保责任'}
        )['id']
        entry = Entry.objects.get(task_id=task_id)
        self.assertEqual((entry.kind, entry.amount, entry.due_date), ('receivable', Decimal('800'), payment_due))
        log = AuditLog.objects.get(operation='service.create', resource=f'task:{task_id}')
        self.assertEqual(log.detail['charge_reason'], '客户误操作撞机，非质保责任')
        self.assertEqual(Decimal(log.detail['fee']), Decimal('800'))
        free = {key: value for key, value in payload.items() if key not in {'fee', 'fee_due_date'}}
        free_id = self.post('manager', f'projects/{project.pk}/service/', {**free, 'title': '质保换件'})['id']
        self.assertFalse(Entry.objects.filter(task_id=free_id).exists())
        self.assertEqual(
            AuditLog.objects.get(operation='service.create', resource=f'task:{free_id}').detail['charge_reason'], ''
        )

    def test_installed_and_accepted_tasks_cannot_be_deleted_or_reopened(self):
        project = self.ready_project()
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        install = delivery.tasks.get(kind='install')
        self.post('manager', f'tasks/{install.pk}/cancel/', {'reason': '不能移除必经步骤'}, status=409)
        self.accept(delivery)
        self.post('manager', f'tasks/{install.pk}/reopen/', {'reason': '不能倒退已验收事实'}, status=409)

    def test_delivered_materials_cannot_be_returned_as_unused_stock(self):
        project = self.ready_project()
        stock = self.stock_and_issue(project)
        self.deliver(project)
        original = StockMove.objects.get(kind='issue')
        self.post(
            'warehouse',
            f'moves/{original.pk}/return-material/',
            {'quantity': '1', 'reason': '不能退回设备内材料'},
            status=409,
        )
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, Decimal('1'))
        self.assertEqual(
            self.clients['finance'].get(f'/api/business/projects/{project.pk}/cost/').data['materials'], '400.00'
        )

    def test_reopening_cancelled_task_requires_valid_assignee(self):
        project = self.active_project()
        task = self.task(project)
        self.post('manager', f'tasks/{task.pk}/cancel/', {'reason': '暂缓'})
        self.post('manager', f'projects/{project.pk}/edit/', {'members': [], 'reason': '人员调离'})
        # 被拒的是原执行人而不是操作者，所以报错落在 assignee 字段上，而不是一句「无权访问此项目」。
        denied = self.post('manager', f'tasks/{task.pk}/reopen/', {'reason': '原成员已不在项目'}, status=400)
        self.assertIn('assignee', denied)
        self.assertIn('不是该项目的负责人或成员', str(denied['assignee']))
        self.post('manager', f'tasks/{task.pk}/reopen/', {'reason': '经理接手', 'assignee': self.users['manager'].pk})
        task.refresh_from_db()
        self.assertEqual((task.status, task.assignee_id), ('open', self.users['manager'].pk))

    def test_unstarted_stage_task_created_after_first_shipment_can_be_cancelled_by_manager(self):
        project = self.ready_project(equipment=2)
        self.stock_and_issue(project)
        self.deliver(project)
        original = project.tasks.get(kind='test')
        mistaken = self.task(project, 'test', '二批调试返工（误建）')
        flags = {
            row['id']: row['can_cancel']
            for row in self.clients['manager'].get('/api/business/tasks/', {'project': project.pk}).data['results']
        }
        self.assertEqual((flags[original.pk], flags[mistaken.pk]), (False, True))
        self.assertTrue(self.clients['manager'].get(f'/api/business/tasks/{mistaken.pk}/').data['can_cancel'])
        # 首批发货前的阶段任务是已发货批次的依据，仍然不能取消。
        self.post('manager', f'tasks/{original.pk}/cancel/', {'reason': '不能撤销已发货依据'}, status=409)
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.post('manager', f'tasks/{mistaken.pk}/cancel/', {}, status=400)
        self.post('manager', f'tasks/{mistaken.pk}/cancel/', {'reason': '误建的返工任务'})
        mistaken.refresh_from_db()
        self.assertEqual(mistaken.status, 'cancelled')
        self.assertFalse(mistaken.is_deleted)
        log = AuditLog.objects.get(operation='task.cancel', resource=f'task:{mistaken.pk}')
        self.assertEqual(log.detail['reason'], '误建的返工任务')
        self.assertFalse(self.clients['manager'].get(f'/api/business/tasks/{mistaken.pk}/').data['can_reopen'])
        self.post('manager', f'tasks/{mistaken.pk}/reopen/', {'reason': '已有交付不能重开'}, status=409)
        self.deliver(project)
        self.assertEqual(project.deliveries.count(), 2)

    def test_started_or_done_stage_task_after_first_shipment_stays_locked(self):
        project = self.ready_project(equipment=2)
        stock = self.stock_and_issue(project, quantity='2')
        self.deliver(project)
        timed = self.task(project, 'assembly', '二批装配')
        self.time(timed)
        reversed_time = self.task(project, 'assembly', '二批装配更正')
        entry = self.time(reversed_time)['id']
        self.post('manager', f'time/{entry}/amend/', {'hours': '0', 'date': TODAY, 'reason': '误记撤销'})
        picked = self.task(project, 'assembly', '二批领料')
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'task': picked.pk, 'quantity': '1', 'reason': '二批领料'},
        )
        done = self.task(project, 'design', '二批设计')
        self.complete(done)
        listed = self.clients['manager'].get('/api/business/tasks/', {'project': project.pk}).data['results']
        flags = {row['id']: row['can_cancel'] for row in listed}
        for task, status in ((timed, 'open'), (reversed_time, 'open'), (picked, 'open'), (done, 'done')):
            with self.subTest(task=task.title):
                self.assertFalse(flags[task.pk])
                denied = self.post('manager', f'tasks/{task.pk}/cancel/', {'reason': '试图取消已开工任务'}, status=409)
                self.assertIn('工时', str(denied))
                self.assertEqual(Task.objects.get(pk=task.pk).status, status)

    def test_multi_batch_delivery_tasks_do_not_block_earlier_batch_and_allow_reopen_before_shipping(self):
        project = self.ready_project(equipment=2)
        self.stock_and_issue(project)
        # 为第 2 批提前建好装配与调试任务（batch_no=2）
        b2_asm = self.post(
            'manager',
            'tasks/',
            {
                'project': project.pk,
                'kind': 'assembly',
                'title': '二批机台装配',
                'assignee': self.users['member'].pk,
                'batch_no': 2,
            },
            status=201,
        )
        b2_test = self.post(
            'manager',
            'tasks/',
            {
                'project': project.pk,
                'kind': 'test',
                'title': '二批机台调试',
                'assignee': self.users['member'].pk,
                'batch_no': 2,
            },
            status=201,
        )
        # 1) 第 1 批发货（发 1/2 台）不被 batch_no=2 的未完成任务阻塞
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY})
        self.assertEqual(project.deliveries.count(), 1)
        # 2) 第 2 批尚未发货，其已完成任务允许重新打开；通用任务仍受锁不可重开
        b2_task = Task.objects.get(pk=b2_asm['id'])
        self.complete(b2_task)
        self.assertTrue(self.clients['manager'].get(f'/api/business/tasks/{b2_task.pk}/').data['can_reopen'])
        self.post(
            'manager',
            f'tasks/{b2_task.pk}/reopen/',
            {'reason': '二批尚未发货返修调整', 'assignee': self.users['member'].pk},
        )
        # 3) 第 2 批（最后一批）发货前，必须完成 batch_no=2 的全部任务
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.complete(b2_task)
        self.complete(Task.objects.get(pk=b2_test['id']))
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY})
        self.assertEqual(project.deliveries.count(), 2)


class ProjectTaskProgressTests(ExecutionFixtures, TestCase):
    def setUp(self):
        self.setup_execution()

    def test_project_list_and_detail_report_task_progress_without_cancelled_or_deleted(self):
        project = self.active_project()
        base = Task.objects.filter(project=project).exclude(status='cancelled')
        total, done = base.count(), base.filter(status='done').count()
        finished, dropped, removed = (self.task(project, title=name) for name in ('完成项', '取消项', '删除项'))
        self.task(project, title='进行项')
        self.complete(finished)
        self.post('manager', f'tasks/{dropped.pk}/cancel/', {'reason': '不再需要'})
        Task.objects.filter(pk=removed.pk).update(is_deleted=True)

        listed = self.clients['manager'].get('/api/business/projects/').data
        rows = listed['results'] if isinstance(listed, dict) else listed
        row = next(row for row in rows if row['id'] == project.pk)
        self.assertEqual((row['task_total'], row['task_done']), (total + 2, done + 1))
        detail = self.clients['manager'].get(f'/api/business/projects/{project.pk}/').data
        self.assertEqual((detail['task_total'], detail['task_done']), (total + 2, done + 1))


class ProjectReadinessTests(ExecutionFixtures, TestCase):
    """推进检查只读复用发货、验收、结项的同一组判断；不满足的项与实际动作的拒绝一致。"""

    def setUp(self):
        self.setup_execution()

    def readiness(self, project, role='manager', status=200):
        response = self.clients[role].get(f'/api/business/projects/{project.pk}/readiness/')
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def items(self, result, group='ship'):
        return {item['key']: item for item in result[group]}

    def test_cancel_checks_list_every_gap_and_match_cancel(self):
        project = self.active_project()
        items = self.items(self.readiness(project), 'cancel')
        self.assertEqual(list(items), ['deliveries', 'purchases', 'materials', 'payables'])
        self.assertTrue(all(item['ok'] for item in items.values()))
        self.assertNotIn('message', items['purchases'])
        PurchaseOrder.objects.create(
            code='PO-CANCEL-1',
            project=project,
            supplier=self.supplier,
            due_date=project.created_at.date(),
            status='approved',
        )
        items = self.items(self.readiness(project), 'cancel')
        self.assertFalse(items['purchases']['ok'])
        self.assertEqual(items['purchases']['detail'], '还有 1 单未处理完成')
        self.assertEqual(items['purchases']['target'], {'tab': 'purchases'})
        denied = self.post('manager', f'projects/{project.pk}/cancel/', {'reason': '客户取消'}, status=409)
        # 执行时报错原文与改造前一致
        self.assertIn('请先完成采购或取消未收余量。', str(denied))
        project.refresh_from_db()
        self.assertEqual(project.status, 'active')
        # 交付中及之后的项目不能取消，推进检查也不再返回取消项
        force_status(project, 'delivering')
        self.assertEqual(self.readiness(project)['cancel'], [])

    def test_ship_checks_list_every_gap_before_submitting_and_match_ship(self):
        project = self.active_project(equipment=2)
        self.complete(self.task(project, 'design'))
        self.task(project, 'assembly')
        shipping = self.task(project, 'shipping', title='客户预验收')
        before = AuditLog.objects.count()
        items = self.items(self.readiness(project))
        self.assertEqual(AuditLog.objects.count(), before)
        self.assertTrue(items['stage_design']['ok'])
        self.assertEqual(items['stage_design']['detail'], '已完成 1 / 1')
        self.assertEqual((items['stage_assembly']['ok'], items['stage_assembly']['detail']), (False, '已完成 0 / 1'))
        self.assertEqual(items['stage_assembly']['target'], {'tab': 'tasks', 'phase': 'assembly'})
        self.assertEqual((items['stage_test']['ok'], items['stage_test']['detail']), (False, '尚未建立调试阶段任务'))
        self.assertFalse(items['follow_up']['ok'])
        self.assertIn('客户预验收', items['follow_up']['detail'])
        self.assertEqual((items['bom']['ok'], items['bom']['detail']), (False, '尚未登记 BOM'))
        self.assertTrue(items['quantity']['ok'])
        self.assertNotIn('materials', items)
        self.assertFalse(items['receivable']['blocking'])
        self.assertTrue(all(item['blocking'] for key, item in items.items() if key != 'receivable'))
        self.assertTrue(all('message' not in item for item in items.values()))
        # 发货时仍按同样顺序逐条拒绝，报错写明差几项。
        denied = self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.assertIn('装配阶段', str(denied))
        self.assertIn('还有 1 项未完成', str(denied))
        self.complete(project.tasks.get(kind='assembly'))
        denied = self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.assertIn('尚未建立调试阶段任务', str(denied))
        self.complete(self.task(project, 'test'))
        denied = self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.assertIn('采购跟进、客户预验收和整改', str(denied))
        self.complete(shipping)
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '4'}]},
        )
        items = self.items(self.readiness(project))
        self.assertEqual(items['materials']['ok'], False)
        self.assertIn('1 种物料领料不足', items['materials']['detail'])
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        stock = self.stock_and_issue(project, quantity='2')
        items = self.items(self.readiness(project))
        self.assertTrue(all(item['ok'] for item in items.values() if item['blocking']), items)
        self.deliver(project)
        # 第二台是最后一台，须覆盖剩余 BOM：领料只够一半时提示不足，与发货拒绝一致。
        project.refresh_from_db()
        result = self.readiness(project)
        items = self.items(result)
        self.assertEqual(items['quantity']['detail'], '已发货 1 / 2 台，还可发 1 台')
        self.assertFalse(items['materials']['ok'])
        self.assertIn('最后一台', items['materials']['detail'])
        self.assertEqual([item['key'] for item in result['accept']], ['install', 'acceptance', 'punch_items'])
        self.assertFalse(self.items(result, 'accept')['install']['ok'])
        self.post('manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409)
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'quantity': '2', 'reason': '第二台领料'},
        )
        self.assertTrue(self.items(self.readiness(project))['materials']['ok'])
        self.deliver(project)
        result = self.readiness(project)
        # 全部发货后不再列发货条件，只剩验收进度。
        self.assertEqual(result['ship'], [])
        self.assertEqual(self.items(result, 'accept')['acceptance']['detail'], '已验收 0 / 2 批')

    def test_material_checks_read_issued_quantities_once(self):
        """推进检查与发货核对领料时按物料一次分组读取已领量，查询数不随 BOM 物料数增长。"""

        def scenario(size):
            project = self.ready_project()
            items = Item.objects.bulk_create([Item(code=f'QX{project.pk}-{i}', name=f'配套件{i}') for i in range(size)])
            BOMLine.objects.bulk_create([BOMLine(project=project, item=item, quantity=2) for item in items])
            stocks = Stock.objects.bulk_create(
                [Stock(item=item, location=f'P{project.pk}', quantity=5, value=5) for item in [self.item, *items]]
            )
            issued = [Decimal('4'), Decimal('1')] + [Decimal('2')] * (size - 1)
            StockMove.objects.bulk_create(
                [
                    StockMove(stock=stock, project=project, kind='issue', quantity=-qty, value=-qty, reason='领料')
                    for stock, qty in zip(stocks, issued, strict=True)
                ]
            )
            counts = []
            with CaptureQueriesContext(connection) as queries:
                materials = self.items(self.readiness(project))['materials']
            counts.append(len(queries))
            self.assertEqual(
                (materials['ok'], materials['detail']),
                (False, '按发 1 台核算，还有 1 种物料领料不足（最后一台须覆盖剩余 BOM）'),
            )
            with CaptureQueriesContext(connection) as queries:
                result = self.post(
                    'manager', f'projects/{project.pk}/ship/', {'quantity': 1, 'date': TODAY}, status=409
                )
            counts.append(len(queries))
            self.assertIn('累计领料不足以支持本批交付', str(result))
            StockMove.objects.create(
                stock=stocks[1], project=project, kind='issue', quantity=-1, value=-1, reason='补领'
            )
            with CaptureQueriesContext(connection) as queries:
                delivery = self.deliver(project)
            counts.append(len(queries))
            self.assertEqual(len(delivery.material_requirements), size + 1)
            return counts

        small, large = scenario(3), scenario(30)
        self.assertEqual(small, large, f'3/30 种物料查询数: {small} / {large}')

    def test_close_checks_match_close_and_scope_is_project_manager(self):
        project = self.ready_project()
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        self.accept(delivery)
        project.refresh_from_db()
        self.assertEqual(project.status, 'warranty')
        result = self.readiness(project)
        self.assertEqual((result['ship'], result['accept']), ([], []))
        items = self.items(result, 'close')
        self.assertEqual(
            list(items), ['tasks', 'deliveries', 'punch_items', 'purchases', 'entries', 'expense_claims', 'banking']
        )
        self.assertTrue(items['tasks']['ok'])
        self.assertTrue(items['deliveries']['ok'])
        self.assertFalse(items['entries']['ok'])
        self.assertEqual(items['entries']['detail'], '还有 1 笔未结清或待退款')
        self.assertTrue(items['banking']['ok'])
        self.assertTrue(items['expense_claims']['ok'])
        claim = ExpenseClaim.objects.create(
            code='BX-CLOSE-1',
            applicant=self.users['member'],
            project=project,
            expense_date=project.created_at.date(),
            amount=Decimal('120.00'),
            title='现场差旅',
            status=ExpenseClaim.Status.APPROVED,
        )
        items = self.items(self.readiness(project), 'close')
        self.assertEqual(items['expense_claims']['detail'], '还有 1 张报销待审核或待核付')
        ExpenseClaim.objects.filter(pk=claim.pk).update(status=ExpenseClaim.Status.REJECTED)
        denied = self.post('manager', f'projects/{project.pk}/close/', {'reason': '尝试结项'}, status=409)
        self.assertIn('未结清款项', str(denied))
        project.members.add(self.users['production_manager'])
        for role in ('member', 'production_manager', 'finance', 'purchaser'):
            with self.subTest(role=role):
                self.readiness(project, role, status=403)
        outside = Project.objects.create(
            code='OUT-1', name='未参与项目', customer=self.customer, manager=self.users['admin'], status='active'
        )
        self.readiness(outside, status=404)

    def warranty_with_banks(self):
        """质保期项目：合同款经「基本户」认领结清，另有一笔「一般户」未认领流水挡住结项。"""
        project = self.ready_project()
        self.stock_and_issue(project)
        self.accept(self.deliver(project))
        entry = project.entries.get(kind='receivable')

        def bank(account, amount, **extra):
            data = {
                'amount': amount,
                'date': TODAY,
                'account': account,
                'reference': str(uuid.uuid4()),
                'counterparty': '客户',
                'reason': '银行实际记录',
                **extra,
            }
            return self.post('finance', 'bank-records/', data, status=201)['id']

        claimed = bank('基本户', str(entry.amount))
        self.post(
            'finance',
            f'bank-records/{claimed}/allocate/',
            {'entry': entry.pk, 'amount': str(entry.amount), 'reason': '认领合同款'},
        )
        stray = bank('一般户', '100', project=project.pk)
        return project, stray

    BANK_BLOCKER = '项目还有未认领或未匹配的银行款项，请处理后结项。'

    def test_banking_readiness_is_a_plain_read_with_the_close_wording(self):
        project, stray = self.warranty_with_banks()
        with CaptureQueriesContext(connection) as queries:
            banking = self.items(self.readiness(project), 'close')['banking']
        self.assertEqual((banking['ok'], banking['detail']), (False, self.BANK_BLOCKER))
        # 只读检查不锁银行流水或账户，不会排在长时间导入之后，也不参与锁序。
        locks = [q['sql'] for q in queries.captured_queries if 'FOR UPDATE' in q['sql'] or 'pg_advisory' in q['sql']]
        self.assertEqual(locks, [])
        denied = self.post('manager', f'projects/{project.pk}/close/', {'reason': '尝试结项'}, status=409)
        self.assertIn(self.BANK_BLOCKER, str(denied))
        self.post('finance', f'bank-records/{stray}/void/', {'reason': '误录'})
        banking = self.items(self.readiness(project), 'close')['banking']
        self.assertEqual((banking['ok'], banking['detail']), (True, '没有待确认对账单或未匹配的银行款项'))

    def test_close_locks_bank_accounts_before_bank_rows(self):
        project, stray = self.warranty_with_banks()
        with CaptureQueriesContext(connection) as queries:
            denied = self.post('manager', f'projects/{project.pk}/close/', {'reason': '尝试结项'}, status=409)
        self.assertIn(self.BANK_BLOCKER, str(denied))
        sql = [q['sql'] for q in queries.captured_queries]
        rows = [i for i, statement in enumerate(sql) if 'FOR UPDATE' in statement and '"lean_bank_record"' in statement]
        self.assertTrue(rows)
        # bank_identity 锁序：项目/款项 → 排序后的账户 → 银行流水行；与导入、认领相同，避免反向等待。
        taken = [
            int(found.group(1))
            for statement in sql[: rows[0]]
            if (found := re.fullmatch(r'SELECT pg_advisory_xact_lock\(\s*(-?\d+)\)', statement))
        ]
        expected = sorted(
            int.from_bytes(hashlib.sha256(f'lean-bank-account:{account}'.encode()).digest()[:8], signed=True)
            for account in ('基本户', '一般户')
        )
        self.assertEqual(taken, expected)
        self.post('finance', f'bank-records/{stray}/void/', {'reason': '误录'})
        self.post('manager', f'projects/{project.pk}/close/', {'reason': '全部履约并结清'})
        project.refresh_from_db()
        self.assertEqual(project.status, 'closed')

    def test_receivable_status_is_a_hint_and_never_blocks_shipping(self):
        project = self.ready_project()
        self.stock_and_issue(project)
        entry = project.entries.get(kind='receivable')
        Entry.objects.filter(pk=entry.pk).update(due_date=date.fromisoformat(TODAY) - timedelta(days=5))
        items = self.items(self.readiness(project))
        receivable = items['receivable']
        self.assertEqual((receivable['ok'], receivable['blocking']), (False, False))
        self.assertIn('已逾期 1 笔 ¥10,000.00', receivable['detail'])
        self.assertTrue(all(item['ok'] for item in items.values() if item['blocking']))
        self.assertIn('已逾期，到期', receivable['detail'])
        self.assertIn(
            f'¥10,000.00（已逾期，到期 {(date.fromisoformat(TODAY) - timedelta(days=5)).isoformat()}）',
            receivable['detail'],
        )
        self.deliver(project)

    def test_ship_result_lists_open_receivables_for_money_roles_only(self):
        project = self.ready_project()
        self.stock_and_issue(project)
        entry = project.entries.get(kind='receivable')
        late = date.fromisoformat(TODAY) - timedelta(days=5)
        Entry.objects.filter(pk=entry.pk).update(due_date=late)
        result = self.post(
            'manager',
            f'projects/{project.pk}/ship/',
            {'date': TODAY, 'quantity': 1, 'installer': self.users['member'].pk, 'acceptor': self.users['manager'].pk},
        )
        rows = result['receivables']
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0]['outstanding'], rows[0]['due_date'], rows[0]['overdue']), ('10000.00', late.isoformat(), True)
        )

    def test_ship_result_hides_receivables_without_money_visibility(self):
        from unittest import mock

        project = self.ready_project()
        self.stock_and_issue(project)
        real = execution.project_allowed
        with mock.patch.object(
            execution,
            'project_allowed',
            side_effect=lambda user, p, *roles: False if roles == (MONEY_READERS,) else real(user, p, *roles),
        ):
            result = self.post(
                'manager',
                f'projects/{project.pk}/ship/',
                {
                    'date': TODAY,
                    'quantity': 1,
                    'installer': self.users['member'].pk,
                    'acceptor': self.users['manager'].pk,
                },
            )
        self.assertNotIn('receivables', result)
        self.assertNotIn('10000', str(result))

    def test_ship_result_has_no_receivables_when_all_collected(self):
        project = self.ready_project()
        self.stock_and_issue(project)
        entry = project.entries.get(kind='receivable')
        self.post('finance', f'entries/{entry.pk}/pay/', {'amount': str(entry.amount), 'date': TODAY, 'reason': '到账'})
        items = self.items(self.readiness(project))
        self.assertTrue(items['receivable']['ok'])
        self.assertEqual(items['receivable']['detail'], '应收款项已结清或尚无应收')
        result = self.post(
            'manager',
            f'projects/{project.pk}/ship/',
            {'date': TODAY, 'quantity': 1, 'installer': self.users['member'].pk, 'acceptor': self.users['manager'].pk},
        )
        self.assertEqual(result['receivables'], [])


class TaskEditAndDailyNoteTests(ExecutionFixtures, TestCase):
    """正向日常登记的说明选填并缺省为动作名；纠错与逆向动作仍须写明原因。"""

    def setUp(self):
        self.setup_execution()
        self.project = self.active_project()

    def last_audit(self, operation):
        return AuditLog.objects.filter(operation=operation).latest('pk')

    def test_edit_task_changes_only_title_and_requirements_with_audit(self):
        task = self.task(self.project)
        self.project.members.add(self.users['production_manager'])
        self.post('manager', f'tasks/{task.pk}/edit/', {'title': '3D画图', 'description': '明确图档版本'}, status=400)
        self.post('member', f'tasks/{task.pk}/edit/', {'title': '3D画图', 'reason': '越权'}, status=403)
        self.post('production_manager', f'tasks/{task.pk}/edit/', {'title': '3D画图', 'reason': '越权'}, status=403)
        self.post('manager', f'tasks/{task.pk}/edit/', {'title': task.title, 'reason': '没改'}, status=400)
        self.post('manager', f'tasks/{task.pk}/edit/', {'title': '', 'reason': '清空'}, status=400)
        self.post(
            'manager', f'tasks/{task.pk}/edit/', {'title': 'x', 'due_date': TODAY, 'reason': '多字段'}, status=400
        )
        self.post(
            'manager',
            f'tasks/{task.pk}/edit/',
            {'title': '3D画图', 'description': '完成布局并明确图档版本 V2', 'reason': '补充完成要求'},
        )
        task.refresh_from_db()
        self.assertEqual((task.title, task.description), ('3D画图', '完成布局并明确图档版本 V2'))
        record = self.last_audit('task.edit')
        self.assertEqual(record.detail['before'], {'title': 'design', 'description': ''})
        self.assertEqual(record.detail['reason'], '补充完成要求')
        detail = self.clients['member'].get(f'/api/business/tasks/{task.pk}/').data
        self.assertEqual(detail['description'], '完成布局并明确图档版本 V2')
        self.complete(task)
        self.post('manager', f'tasks/{task.pk}/edit/', {'title': '3D画图（定稿）', 'reason': '完成后更正名称'})
        self.post('manager', f'tasks/{task.pk}/cancel/', {'reason': '退出计划'})
        self.post('manager', f'tasks/{task.pk}/edit/', {'title': '已取消', 'reason': '不可改'}, status=409)
        node = Task.objects.create(
            project=self.project,
            kind='shipping',
            milestone='shipping_dispatch',
            title='发货',
            assignee=self.users['manager'],
        )
        self.post('manager', f'tasks/{node.pk}/edit/', {'title': '改名', 'reason': '汇总节点'}, status=409)

    def test_start_complete_and_time_notes_default_to_action_names(self):
        task = self.task(self.project)
        self.post('manager', f'tasks/{task.pk}/start/', {'started_date': TODAY})
        self.assertEqual(self.last_audit('task.start').detail['reason'], '开始任务')
        self.post('manager', f'tasks/{task.pk}/complete/', {'completed_date': TODAY})
        self.assertEqual(self.last_audit('task.complete').detail['reason'], '完成任务')
        other = self.task(self.project, title='另一任务')
        self.post('manager', f'tasks/{other.pk}/complete/', {'reason': '  '})
        self.assertEqual(self.last_audit('task.complete').detail['reason'], '完成任务')
        receipt = self.post(
            'manager', f'tasks/{task.pk}/time/', {'user': self.users['member'].pk, 'hours': '2', 'date': TODAY}
        )
        self.assertEqual(TimeEntry.objects.get(pk=receipt['id']).reason, '登记工时')
        self.post('manager', f'tasks/{task.pk}/time/', {'hours': '1', 'date': TODAY, 'reason': '画装配图'})
        self.assertEqual(TimeEntry.objects.latest('pk').reason, '画装配图')

    def test_corrections_and_reverse_actions_still_require_reason(self):
        task = self.task(self.project)
        self.post('manager', f'tasks/{task.pk}/start/', {'started_date': TODAY})
        self.post(
            'manager',
            f'tasks/{task.pk}/start-date/',
            {'started_date': TODAY, 'expected_started_date': TODAY},
            status=400,
        )
        self.complete(task)
        self.post(
            'manager',
            f'tasks/{task.pk}/completion-date/',
            {'completed_date': TODAY, 'expected_completed_date': TODAY},
            status=400,
        )
        receipt = self.time(task, '2')
        self.post('manager', f'time/{receipt["id"]}/amend/', {'hours': '1', 'date': TODAY}, status=400)
        self.post('manager', f'tasks/{task.pk}/reopen/', {}, status=400)
        other = self.task(self.project, title='待取消')
        self.post('manager', f'tasks/{other.pk}/cancel/', {}, status=400)
        self.post('manager', f'tasks/{other.pk}/assign/', {'assignees': [self.users['member'].pk]}, status=400)
        self.assertEqual(Task.objects.get(pk=other.pk).status, 'open')
        self.assertEqual(Task.objects.get(pk=task.pk).status, 'done')
        # 首次设置预算说明选填；调整已有预算仍须写明原因。
        self.post(
            'manager',
            f'projects/{self.project.pk}/budget/',
            {'materials': '1', 'labor': '1', 'expenses': '1', 'expected_revision': 0},
        )
        self.post(
            'manager',
            f'projects/{self.project.pk}/budget/',
            {'materials': '2', 'labor': '1', 'expenses': '1', 'expected_revision': 1},
            status=400,
        )

    def test_reschedule_changes_only_due_date_with_reason_and_audit(self):
        task = self.task(self.project)
        self.project.members.add(self.users['production_manager'])
        later = (date.fromisoformat(TODAY) + timedelta(days=10)).isoformat()
        path = f'tasks/{task.pk}/reschedule/'
        self.post('manager', path, {'due_date': later}, status=400)
        self.post('manager', path, {'due_date': '', 'reason': '清空'}, status=400)
        self.post('manager', path, {'due_date': later, 'reason': '多字段', 'assignees': [1]}, status=400)
        self.post('member', path, {'due_date': later, 'reason': '越权'}, status=403)
        key = str(uuid.uuid4())
        first = self.post('manager', path, {'due_date': later, 'reason': '客户推迟评审'}, key=key)
        self.assertEqual(self.post('manager', path, {'due_date': later, 'reason': '客户推迟评审'}, key=key), first)
        task.refresh_from_db()
        self.assertEqual((task.due_date.isoformat(), task.assignee), (later, self.users['member']))
        record = AuditLog.objects.filter(operation='task.reschedule').latest('pk')
        self.assertEqual(
            (record.detail['previous_due_date'], record.detail['due_date'], record.detail['reason']),
            (None, later, '客户推迟评审'),
        )
        self.assertEqual(AuditLog.objects.filter(operation='task.reschedule').count(), 1)
        self.post('manager', path, {'due_date': later, 'reason': '同一天'}, status=400)
        self.complete(task)
        self.post('manager', path, {'due_date': TODAY, 'reason': '已完成'}, status=409)

    def test_project_detail_lists_member_names_and_whether_a_sale_exists(self):
        self.project.members.add(self.users['member'], self.users['production_manager'])
        detail = self.clients['manager'].get(f'/api/business/projects/{self.project.pk}/').data
        self.assertTrue(detail['has_sale'])
        people = sorted((self.users['member'], self.users['production_manager']), key=lambda user: user.pk)
        self.assertEqual(detail['member_names'], [user.display_name or user.username for user in people])
        standalone = Project.objects.create(
            code='SOLO', name='独立项目', customer=self.customer, manager=self.users['manager'], status='active'
        )
        row = self.clients['manager'].get(f'/api/business/projects/{standalone.pk}/').data
        self.assertEqual((row['has_sale'], row['member_names'], row['contract_date']), (False, [], None))

    def test_acceptance_forecast_and_supervisors_notes_are_optional(self):
        project = self.ready_project()
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        self.complete(delivery.tasks.get(kind='install'))
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY})
        self.assertEqual(self.last_audit('delivery.accept').detail['reason'], '交付验收')
        self.post(
            'manager',
            f'projects/{project.pk}/forecast/',
            {'remaining_labor': '0', 'remaining_expenses': '0', 'expected_revision': project.forecast_revision},
        )
        self.assertEqual(self.last_audit('project.forecast').detail['reason'], '更新完工估算')
        project.refresh_from_db()
        self.post(
            'manager',
            f'projects/{project.pk}/task-supervisors/',
            {'supervisors': {'mechanical': self.users['member'].pk}, 'expected_revision': project.supervisor_revision},
        )
        self.assertEqual(self.last_audit('project.supervisors').detail['reason'], '设置专业主管')


class ProjectRiskListTests(ExecutionFixtures, TestCase):
    """项目列表的逾期任务数、只看有逾期和排序；任务的进行中筛选与交付批次进度。"""

    def setUp(self):
        self.setup_execution()

    def rows(self, role='manager', **params):
        response = self.clients[role].get('/api/business/projects/', params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['results']

    def test_overdue_count_filter_and_ordering(self):
        late, calm, past = (self.active_project() for _ in range(3))
        today = date.fromisoformat(TODAY)
        Project.objects.filter(pk=late.pk).update(due_date=today + timedelta(days=60))
        Project.objects.filter(pk=calm.pk).update(due_date=today + timedelta(days=30))
        Project.objects.filter(pk=past.pk).update(due_date=today - timedelta(days=3))
        overdue = [self.task(late, title=f'逾期{index}') for index in range(3)]
        Task.objects.filter(pk__in=[task.pk for task in overdue]).update(due_date=today - timedelta(days=1))
        self.complete(overdue[0])
        self.post('manager', f'tasks/{overdue[1].pk}/cancel/', {'reason': '不再需要'})
        Task.objects.filter(pk=self.task(calm, title='明天到期').pk).update(due_date=today + timedelta(days=1))
        Task.objects.filter(pk=self.task(calm, title='今天到期').pk).update(due_date=today)
        counts = {row['id']: row['task_overdue'] for row in self.rows()}
        self.assertEqual((counts[late.pk], counts[calm.pk], counts[past.pk]), (1, 0, 0))
        detail = self.clients['manager'].get(f'/api/business/projects/{late.pk}/').data
        self.assertEqual(detail['task_overdue'], 1)
        self.assertEqual({row['id'] for row in self.rows(overdue='true')}, {late.pk, past.pk})
        self.assertEqual([row['id'] for row in self.rows(ordering='due_date')], [past.pk, calm.pk, late.pk])
        self.assertEqual([row['id'] for row in self.rows(ordering='-due_date')], [late.pk, calm.pk, past.pk])
        self.assertEqual(self.rows(ordering='-task_overdue')[0]['id'], late.pk)
        self.assertEqual([row['id'] for row in self.rows()], [past.pk, calm.pk, late.pk])
        Project.objects.filter(pk=past.pk).update(status='warranty')
        self.assertEqual({row['id'] for row in self.rows(overdue='true')}, {late.pk})
        for params in ({'ordering': 'name'}, {'overdue': 'yes'}):
            with self.subTest(params=params):
                self.assertEqual(self.clients['manager'].get('/api/business/projects/', params).status_code, 400)

    def test_bom_project_phases_are_scoped_and_sorted_before_pagination(self):
        today = date.fromisoformat(TODAY)
        projects = {}
        for status in Project.Status.values:
            project = Project.objects.create(
                code=f'PH-{status}',
                name='阶段筛选',
                customer=self.customer,
                manager=self.users['manager'],
                due_date=today if status in ('warranty', 'closed', 'cancelled') else today + timedelta(days=1),
            )
            project.members.add(self.users['member'])
            projects[status] = force_status(project, status)
        ongoing = ['delivering', 'active', 'quoted', 'draft']
        completed = ['closed', 'warranty']
        expected = ongoing + completed + ['cancelled']
        for phase, statuses in (
            ('', expected),
            ('ongoing', ongoing),
            ('completed', completed),
            ('cancelled', ['cancelled']),
        ):
            rows = self.rows('member', phase=phase, ordering='phase')
            self.assertEqual([row['status'] for row in rows], statuses)
        self.assertEqual(self.rows(ordering='phase', page_size=2, page=3)[0]['id'], projects['closed'].pk)
        projects['closed'].members.clear()
        self.assertEqual(self.rows('member', phase='completed', search='PH-closed'), [])
        self.assertEqual(self.rows('manager', phase='completed', search='PH-closed')[0]['id'], projects['closed'].pk)
        self.assertEqual(self.clients['manager'].get('/api/business/projects/', {'phase': 'bad'}).status_code, 400)

    def test_started_filter_and_delivery_stage(self):
        project = self.ready_project()
        started, waiting = self.task(project, title='已开工'), self.task(project, title='未开工')
        self.post('manager', f'tasks/{started.pk}/start/', {'started_date': TODAY})

        def ids(value):
            response = self.clients['manager'].get('/api/business/tasks/', {'project': project.pk, 'started': value})
            return {row['id'] for row in response.data['results']}

        self.assertEqual(ids('true'), {started.pk})
        self.assertIn(waiting.pk, ids('false'))
        self.assertNotIn(started.pk, ids('false'))
        self.assertTrue(all(Task.objects.get(pk=pk).status == 'open' for pk in ids('false')))
        self.complete(started)
        self.complete(waiting)
        self.stock_and_issue(project)
        delivery = self.deliver(project)
        row = self.clients['manager'].get('/api/business/deliveries/', {'project': project.pk}).data['results'][0]
        self.assertEqual(
            (row['stage'], row['installer_name'], row['acceptor_name']), ('installing', 'member', 'manager')
        )
        self.complete(delivery.tasks.get(kind='install'))
        row = self.clients['manager'].get(f'/api/business/deliveries/{delivery.pk}/').data
        self.assertEqual(row['stage'], 'awaiting_acceptance')
        self.post('manager', f'deliveries/{delivery.pk}/accept/', {'date': TODAY, 'reason': '客户签字'})
        self.assertEqual(
            self.clients['manager'].get(f'/api/business/deliveries/{delivery.pk}/').data['stage'], 'accepted'
        )


class ReceivableTriggerTests(ExecutionFixtures, TestCase):
    """收款节点按交付事件起算：签约填预计日期，事件发生后到期日 = 事件日期 + 天数；未起算不计逾期。"""

    def setUp(self):
        self.setup_execution()

    def signed(self, milestones, *, equipment=2):
        sale = self.post(
            'general_manager',
            'sales/',
            {
                'name': '分批交付设备',
                'customer': self.customer.pk,
                'manager': self.users['general_manager'].pk,
                'equipment_quantity': equipment,
            },
            status=201,
        )
        total = sum((Decimal(row['amount']) for row in milestones), Decimal('0'))
        self.post('general_manager', f'sales/{sale["id"]}/quote/', {'amount': str(total)})
        result = self.post(
            'general_manager',
            f'sales/{sale["id"]}/sign/',
            {
                'date': TODAY,
                'manager': self.users['manager'].pk,
                'members': [self.users['member'].pk],
                'milestones': milestones,
            },
        )
        return Project.objects.get(pk=result['project'])

    def ready(self, project):
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '4'}]},
        )
        for kind in ('design', 'assembly', 'test'):
            self.complete(self.task(project, kind))
        self.stock_and_issue(project)

    def entry(self, title):
        return Entry.objects.get(kind='receivable', title=title)

    def test_milestones_start_on_signing_shipping_acceptance_and_warranty(self):
        project = self.signed(
            [
                {'title': '预付款', 'amount': '300', 'due_date': TODAY, 'trigger': 'signed', 'trigger_days': 5},
                {
                    'title': '发货款',
                    'amount': '300',
                    'due_date': '2026-09-01',
                    'trigger': 'first_shipment',
                    'trigger_days': 30,
                },
                {'title': '到齐款', 'amount': '100', 'due_date': '2026-09-01', 'trigger': 'all_shipped'},
                {
                    'title': '验收款',
                    'amount': '200',
                    'due_date': '2026-09-20',
                    'trigger': 'all_accepted',
                    'trigger_days': 15,
                },
                {
                    'title': '质保金',
                    'amount': '100',
                    'due_date': '2027-06-01',
                    'trigger': 'warranty_end',
                    'trigger_days': 0,
                },
            ]
        )
        signed_on = date.fromisoformat(TODAY)
        advance = self.entry('预付款')
        self.assertEqual((advance.triggered_on, advance.due_date), (signed_on, signed_on + timedelta(days=5)))
        shipment = self.entry('发货款')
        self.assertTrue(shipment.awaiting_trigger)
        self.assertEqual((shipment.planned_date, shipment.due_date), (date(2026, 9, 1), date(2026, 9, 1)))
        # 预计日期已过但起算事件未发生：列表显示待起算，汇总、报表都不计逾期。
        rows = {row['title']: row for row in self.clients['finance'].get('/api/business/entries/').data['results']}
        self.assertEqual(rows['发货款']['status'], 'awaiting')
        self.assertEqual(rows['发货款']['trigger_label'], '首批发货')
        self.assertEqual(rows['发货款']['due_amount'], '0.00')
        summary = self.clients['finance'].get('/api/business/entries/summary/', {'project': project.pk}).data
        self.assertEqual(Decimal(summary['overdue_receivable']), Decimal('0'))
        aging = self.clients['admin'].get('/api/business/reports/', {'view': 'aging'}).data
        self.assertFalse([row for row in aging['results'] if row['source'] in {'发货款', '到齐款', '验收款'}])
        # 销售经理的「逾期应收」催收清单同样不含待起算节点。
        SalesOrder.objects.filter(project=project).update(manager=self.users['sales_manager'])
        work = self.clients['sales_manager'].get('/api/business/workbench/').data
        self.assertEqual([row['title'] for row in work['sale_receivables']['results']], [])
        forecast = self.clients['admin'].get('/api/business/reports/', {'view': 'cash30'}).data['results']
        self.assertEqual([row['status'] for row in forecast if row['source'] == '验收款'], ['预计待收 · 待全部终验收'])

        self.ready(project)
        first = self.deliver(project)
        shipment.refresh_from_db()
        self.assertEqual(shipment.triggered_on, first.shipped_date)
        self.assertEqual(shipment.due_date, first.shipped_date + timedelta(days=30))
        self.assertTrue(self.entry('到齐款').awaiting_trigger)
        second = self.deliver(project)
        self.assertEqual(self.entry('到齐款').due_date, second.shipped_date)
        self.accept(first)
        self.assertTrue(self.entry('验收款').awaiting_trigger)
        self.accept(second)
        acceptance = self.entry('验收款')
        self.assertEqual(acceptance.due_date, second.accepted_date + timedelta(days=15))
        self.assertEqual(self.entry('质保金').due_date, second.warranty_until)
        self.assertEqual(self.entry('质保金').planned_date, date(2027, 6, 1))
        self.assertEqual(AuditLog.objects.filter(operation='entry.trigger').count(), 5)

    def shipped_with_terms(self):
        """10 天前签约、分两批、今天登记首批发货的合同；发货款首批发货后 30 天，到齐款全部发货当天。"""
        project = self.signed(
            [
                {
                    'title': '发货款',
                    'amount': '600',
                    'due_date': '2026-12-01',
                    'trigger': 'first_shipment',
                    'trigger_days': 30,
                },
                {'title': '到齐款', 'amount': '400', 'due_date': '2026-12-01', 'trigger': 'all_shipped'},
            ]
        )
        self.signed_on = date.fromisoformat(TODAY) - timedelta(days=10)
        SalesOrder.objects.filter(project=project).update(contract_date=self.signed_on)
        project = Project.objects.get(pk=project.pk)
        self.ready(project)
        return project, self.deliver(project)

    def correct(self, delivery, value, *, status=200, who='manager', **extra):
        delivery.refresh_from_db()
        body = {'date': value.isoformat(), 'expected_date': delivery.shipped_date.isoformat(), 'reason': '日期填错'}
        return self.post(who, f'deliveries/{delivery.pk}/ship-date/', {**body, **extra}, status=status)

    def test_ship_date_correction_keeps_due_dates_unless_confirmed(self):
        project, first = self.shipped_with_terms()
        today = date.fromisoformat(TODAY)
        path = f'deliveries/{first.pk}/ship-date/'
        check = self.get('manager', path)
        self.assertEqual(check['earliest'], {'date': self.signed_on, 'label': '签约日期'})
        self.assertIsNone(check['latest'])
        self.assertEqual([(row['title'], row['adjusted']) for row in check['entries']], [('发货款', False)])
        actual = today - timedelta(days=4)
        self.assertEqual(self.correct(first, actual)['entries'], [])
        first.refresh_from_db()
        self.assertEqual((first.shipped_date, first.quantity), (actual, 1))
        self.assertEqual(self.entry('发货款').due_date, today + timedelta(days=30))
        log = AuditLog.objects.get(operation='delivery.ship_date')
        self.assertEqual(
            (log.detail['before'], log.detail['after'], log.detail['reason']), (TODAY, actual.isoformat(), '日期填错')
        )
        # 第一次没勾选，之后仍可勾选重算；未起算的到齐款不受影响。
        moved = today - timedelta(days=5)
        result = self.correct(first, moved, adjust_due_dates=True)
        shipment = self.entry('发货款')
        self.assertEqual((shipment.triggered_on, shipment.due_date), (moved, moved + timedelta(days=30)))
        self.assertEqual([row['title'] for row in result['entries']], ['发货款'])
        self.assertTrue(self.entry('到齐款').awaiting_trigger)
        # 首批仍是最早一批时，更正第二批只影响按全部发货起算的款项。
        second = self.deliver(project)
        result = self.correct(second, today - timedelta(days=2), adjust_due_dates=True)
        self.assertEqual([row['title'] for row in result['entries']], ['到齐款'])
        self.assertEqual(self.entry('到齐款').due_date, today - timedelta(days=2))
        self.assertEqual(self.entry('发货款').due_date, moved + timedelta(days=30))

    def test_ship_date_correction_keeps_finance_adjusted_due_date(self):
        _, first = self.shipped_with_terms()
        entry = self.entry('发货款')
        agreed = entry.due_date + timedelta(days=20)
        self.post(
            'finance',
            f'entries/{entry.pk}/adjust-due-date/',
            {'due_date': agreed.isoformat(), 'expected_due_date': entry.due_date.isoformat(), 'reason': '客户协商'},
        )
        self.assertTrue(self.get('manager', f'deliveries/{first.pk}/ship-date/')['entries'][0]['adjusted'])
        result = self.correct(first, date.fromisoformat(TODAY) - timedelta(days=3), adjust_due_dates=True)
        self.assertEqual(result['entries'], [])
        self.assertEqual(self.entry('发货款').due_date, agreed)

    def test_ship_date_correction_that_delays_payment_waits_for_the_general_manager(self):
        _, first = self.shipped_with_terms()
        today = date.fromisoformat(TODAY)
        self.post('admin', 'procurement-rules/', {'boss_due_date': True})
        self.correct(first, today - timedelta(days=5), adjust_due_dates=True)
        self.correct(first, today - timedelta(days=2), adjust_due_dates=True, status=409)
        first.refresh_from_db()
        self.assertEqual(first.shipped_date, today - timedelta(days=5))
        approval = self.get('general_manager', 'boss-approvals/')['results'][0]['id']
        self.post('general_manager', f'boss-approvals/{approval}/approve/', {})
        first.refresh_from_db()
        self.assertEqual(first.shipped_date, today - timedelta(days=2))
        self.assertEqual(self.entry('发货款').due_date, today + timedelta(days=28))

    def test_missed_due_date_recalculation_can_be_done_later(self):
        _, first = self.shipped_with_terms()
        today = date.fromisoformat(TODAY)
        path = f'deliveries/{first.pk}/ship-date/'
        self.assertIsNone(self.get('manager', path)['entries'][0]['pending_due_date'])
        # 日期没变、到期日也一致时没有可补算的内容。
        self.assertIn('无需重算', str(self.correct(first, today, status=400, adjust_due_dates=True)))
        actual = today - timedelta(days=4)
        self.correct(first, actual)
        due = actual + timedelta(days=30)
        self.assertEqual(self.get('manager', path)['entries'][0]['pending_due_date'], due)
        self.correct(first, actual, status=400)
        result = self.correct(first, actual, adjust_due_dates=True)
        self.assertEqual([row['after'] for row in result['entries']], [due.isoformat()])
        shipment = self.entry('发货款')
        self.assertEqual((shipment.triggered_on, shipment.due_date), (actual, due))
        first.refresh_from_db()
        self.assertEqual(first.shipped_date, actual)
        self.assertIsNone(self.get('manager', path)['entries'][0]['pending_due_date'])
        self.correct(first, actual, status=400, adjust_due_dates=True)

    def test_ship_date_correction_limits_and_roles(self):
        project, first = self.shipped_with_terms()
        today = date.fromisoformat(TODAY)
        self.assertIn('签约日期', str(self.correct(first, self.signed_on - timedelta(days=1), status=400)))
        self.correct(first, today + timedelta(days=1), status=400)
        self.correct(first, today, status=400)
        self.correct(first, today - timedelta(days=1), status=400, reason='')
        self.correct(first, today - timedelta(days=1), status=400, adjust_due_dates='yes')
        self.correct(first, today - timedelta(days=1), status=409, expected_date=self.signed_on.isoformat())
        for who in ('member', 'finance', 'warehouse'):
            self.correct(first, today - timedelta(days=1), status=403, who=who)
            self.assertEqual(self.clients[who].get(f'/api/business/deliveries/{first.pk}/ship-date/').status_code, 403)
        self.correct(first, today - timedelta(days=6))
        # 安装、验收已经登记后，发货日期不能晚于这些事实，质保期不受影响。
        install = first.tasks.get(kind='install')
        self.post(
            'manager', f'tasks/{install.pk}/complete/', {'completed_date': (today - timedelta(days=5)).isoformat()}
        )
        self.assertIn('实际完成日期', str(self.correct(first, today - timedelta(days=4), status=400)))
        self.post('manager', f'deliveries/{first.pk}/accept/', {'date': (today - timedelta(days=3)).isoformat()})
        first.refresh_from_db()
        warranty = first.warranty_until
        self.correct(first, today - timedelta(days=5))
        first.refresh_from_db()
        self.assertEqual((first.warranty_until, first.accepted_date), (warranty, today - timedelta(days=3)))
        listed = self.get('manager', f'deliveries/{first.pk}/')
        self.assertTrue(listed['can_correct_ship_date'])
        force_status(project, 'closed')
        self.correct(first, today - timedelta(days=7), status=409)
        self.assertFalse(self.get('manager', f'deliveries/{first.pk}/')['can_correct_ship_date'])

    def test_started_milestone_keeps_finance_adjustment_and_awaiting_adjusts_plan(self):
        project = self.signed(
            [
                {
                    'title': '发货款',
                    'amount': '600',
                    'due_date': '2026-12-01',
                    'trigger': 'first_shipment',
                    'trigger_days': 10,
                },
                {
                    'title': '验收款',
                    'amount': '400',
                    'due_date': '2027-01-01',
                    'trigger': 'all_accepted',
                    'trigger_days': 0,
                },
            ],
            equipment=1,
        )
        acceptance = self.entry('验收款')
        self.post(
            'finance',
            f'entries/{acceptance.pk}/adjust-due-date/',
            {'due_date': '2027-02-01', 'expected_due_date': '2027-01-01', 'reason': '客户排产推迟'},
        )
        acceptance.refresh_from_db()
        self.assertEqual((acceptance.planned_date, acceptance.due_date), (date(2027, 2, 1), date(2027, 2, 1)))
        self.ready(project)
        delivery = self.deliver(project)
        shipment = self.entry('发货款')
        self.post(
            'finance',
            f'entries/{shipment.pk}/adjust-due-date/',
            {
                'due_date': '2026-10-31',
                'expected_due_date': (delivery.shipped_date + timedelta(days=10)).isoformat(),
                'reason': '合同约定月底付款',
            },
        )
        self.accept(delivery)
        shipment.refresh_from_db()
        self.assertEqual(shipment.due_date, date(2026, 10, 31))
        acceptance.refresh_from_db()
        self.assertEqual(acceptance.due_date, delivery.accepted_date)

    def test_invalid_trigger_rows_are_rejected_without_side_effects(self):
        sale = self.post(
            'general_manager',
            'sales/',
            {'name': '校验', 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
            status=201,
        )
        self.post('general_manager', f'sales/{sale["id"]}/quote/', {'amount': '100'})
        base = {'title': '合同款', 'amount': '100', 'due_date': TODAY}
        for row in (
            {**base, 'trigger': 'delivered'},
            {**base, 'trigger_days': 30},
            {**base, 'trigger': 'all_shipped', 'trigger_days': 366},
            {**base, 'trigger': 'all_shipped', 'trigger_days': -1},
        ):
            self.post('general_manager', f'sales/{sale["id"]}/sign/', {'date': TODAY, 'milestones': [row]}, status=400)
        self.assertFalse(Entry.objects.exists())
        self.assertFalse(Project.objects.exists())


class ProjectAttentionTests(ExecutionFixtures, TestCase):
    """项目待办聚合接口与各列表及 BOM 缺口口径一致，按岗位严格裁剪采购计数。"""

    def setUp(self):
        self.setup_execution()

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def attention(self, project, role='manager', status=200, client=None):
        response = (client or self.clients[role]).get(f'/api/business/projects/{project.pk}/attention/')
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_attention_aggregates_counts_and_scopes_by_role(self):
        project = self.active_project(equipment=2)
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {
                'expected_revision': self.bom_version(project.pk),
                'lines': [
                    {'item': self.item.pk, 'assembly_unit': 'U1', 'quantity': '4'},
                    {'item': self.item.pk, 'assembly_unit': 'U2', 'quantity': '4'},
                ],
            },
        )
        # 两个单元缺料按稳定 BOM 明细行计，不按物料合并成 1：U1 关联 3 件采购仍缺 1，U2 关联 2 件仍缺 2 -> 共 2 行缺料。
        u1 = BOMLine.objects.get(project=project, assembly_unit='U1')
        u2 = BOMLine.objects.get(project=project, assembly_unit='U2')
        self.task(project, 'design', '结构出图')
        self.task(project, 'assembly', '整机装配')
        draft = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'bom_line': u1.pk, 'quantity': '1', 'unit_price': '10'}],
            },
            status=201,
        )
        submitted = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'bom_line': u1.pk, 'quantity': '1', 'unit_price': '10'}],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{submitted["id"]}/submit/', {})
        approved = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'bom_line': u1.pk, 'quantity': '1', 'unit_price': '10'}],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{approved["id"]}/submit/', {})
        self.post('manager', f'purchases/{approved["id"]}/approve/', {'reason': '核准'})
        partial = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'bom_line': u2.pk, 'quantity': '2', 'unit_price': '10'}],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{partial["id"]}/submit/', {})
        self.post('manager', f'purchases/{partial["id"]}/approve/', {'reason': '核准部分到货'})
        partial_line = self.clients['admin'].get(f'/api/business/purchases/{partial["id"]}/').data['lines'][0]['id']
        self.post(
            'warehouse',
            f'purchases/{partial["id"]}/receive/',
            {'received_date': TODAY, 'lines': [{'line': partial_line, 'quantity': '1'}]},
        )
        self.assertTrue(draft['id'])

        # 管理员和本项目经理看到全部 7 类待办（两个单元行均有缺口，shortage = 2）。
        expected_full = {
            'tasks': 2,
            'shortage': 2,
            'acceptance': 0,
            'drafts': 1,
            'approvals': 1,
            'receipts': 1,
            'partial': 1,
        }
        self.assertEqual(self.attention(project, 'admin'), expected_full)
        self.assertEqual(self.attention(project, 'manager'), expected_full)

        # 采购员和仓管看到采购读写进度，但不含待批准采购。
        expected_reader = {k: v for k, v in expected_full.items() if k != 'approvals'}
        self.assertEqual(self.attention(project, 'purchaser'), expected_reader)
        self.assertEqual(self.attention(project, 'warehouse'), expected_reader)

        # 普通成员仅看到技术与任务事项，不返回任何采购计数。
        expected_member = {'tasks': 2, 'shortage': 2, 'acceptance': 0}
        self.assertEqual(self.attention(project, 'member'), expected_member)

        # 未参与该项目的项目经理兼采购员：因采购员全局可读看到收货/草稿，但不因外部项目经理身份获得 approvals。
        outsider_dual = User.objects.create_user(
            username='dual_outside',
            password='x',
            role='manager',
            additional_roles=['purchaser'],
        )
        dual_client = self.client_for(outsider_dual)
        self.assertEqual(self.attention(project, client=dual_client), expected_reader)

        # 未参与该项目的普通项目经理与销售经理均被拒绝。
        outsider_pm = User.objects.create_user(username='pm_outside', password='x', role='manager')
        self.attention(project, client=self.client_for(outsider_pm), status=404)
        self.attention(project, 'sales_manager', status=403)


class HistoryTraceTests(ExecutionFixtures, TestCase):
    def setUp(self):
        self.setup_execution()

    def test_trace_exact_unit_and_legacy_delivery_without_extra_posting(self):
        project = self.ready_project()
        po = self.purchase(project, '2')
        line = po.lines.get()
        po.lines.update(bom_line=None)
        path = f'purchases/{po.pk}/trace-links/'
        original = (Entry.objects.count(), StockMove.objects.count())
        self.get('warehouse', path, status=403)
        unit = self.get('manager', path)['lines'][0]['units'][0]['id']
        link = {'line': line.pk, 'bom_line': unit, 'reason': '凭原图确认'}
        self.post('manager', path, {**link, 'bom_line': unit + 1}, status=409)
        self.post('manager', path, link)
        self.post('manager', path, link, status=409)
        line.refresh_from_db()
        self.assertEqual(line.bom_line_id, unit)
        history = f'projects/{project.pk}/carry_delivery/'
        data = {
            'quantity': 1,
            'shipped_date': '2025-09-01',
            'accepted_date': '2025-10-01',
            'warranty_until': '2027-10-01',
            'historical_reference': 'FH-25',
            'serial_numbers': 'SN-1',
            'reason': '原验收单',
        }
        self.post('manager', history, data, status=403)
        self.post('admin', history, data)
        self.post('admin', history, {**data, 'historical_reference': 'ＦＨ-25'}, status=409)
        delivery = project.deliveries.get()
        task = self.post(
            'manager',
            f'projects/{project.pk}/service/',
            {'delivery': delivery.pk, 'date': TODAY, 'title': '质保换件', 'assignee': self.users['member'].pk},
        )['id']
        detail = self.get('manager', f'projects/{project.pk}/')
        self.assertEqual(
            [
                detail[k]
                for k in ('shipped_units', 'accepted_units', 'engineering_done', 'engineering_total', 'service_open')
            ],
            [1, 1, 3, 3, 1],
        )
        self.assertEqual((Entry.objects.count(), StockMove.objects.count()), original)
        spare = self.purchase(project, '1', over_bom_reason='售后')
        spare.lines.update(bom_line=None)
        path = f'purchases/{spare.pk}/trace-links/'
        self.post('manager', path, {'line': spare.lines.get().pk, 'service_task': task, 'reason': '保内更换'})
        self.assertEqual(spare.lines.get().service_task_id, task)
        ledger = self.get('manager', 'deliveries/ledger/', {'search': 'FH-25'})['results']
        self.assertEqual(len(ledger), 1)
        self.assertEqual((ledger[0]['service_lines'], ledger[0]['service_count']), (1, 1))
        self.post('manager', f'tasks/{task}/cancel/', {'reason': '取消已有采购的售后'}, status=409)
        from apps.business.services import bom, finance

        self.assertEqual(bom.incoming(project, self.item.pk), 2)
        self.assertEqual(finance.cost(project)['service_materials'], '0.00')
        self.post(
            'admin', 'stocks/opening/', {'item': self.item.pk, 'quantity': '2', 'unit_cost': '85', 'reason': '历史库存'}
        )
        self.post(
            'warehouse',
            'stocks/issue/',
            {
                'project': project.pk,
                'stock': Stock.objects.get().pk,
                'task': task,
                'quantity': '1',
                'reason': '售后换件',
            },
        )
        self.assertEqual(finance.cost(project)['service_materials'], '85.00')
        self.assertEqual(bom.issued(project, self.item.pk), 0)

    def test_existing_batch_keeps_identity_and_balance(self):
        p = self.active_project(equipment=2)
        delivery = Delivery.objects.create(
            project=p, code='LH025', quantity=1, shipped_date='2025-01-01', accepted_date='2025-02-01'
        )
        data = {
            'delivery': delivery.pk,
            'quantity': 1,
            'shipped_date': '2025-01-01',
            'accepted_date': '2025-02-01',
            'warranty_until': '2027-01-01',
            'historical_reference': 'YS-25',
            'reason': '补历史质保',
        }
        url = f'projects/{p.pk}/carry_delivery/'
        self.post('admin', url, data)
        self.post('admin', url, data, status=409)
        self.assertEqual(p.deliveries.get().pk, delivery.pk)
        self.assertEqual(p.deliveries.get().historical_reference, 'YS-25')
