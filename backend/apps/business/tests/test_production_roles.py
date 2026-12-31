import uuid
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.business.models import Delivery, Entry, Task, TimeDraft, TimeEntry
from apps.business.services.task_supervision import default_discipline
from apps.business.tests.support import force_status
from apps.core.models import ActionReceipt, AuditLog

from .test_commercial_chain import BusinessFixtures


class ProductionResponsibilityTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.other_project = self.active_project()
        self.production = self.users['production_manager']
        self.project.members.add(self.production)
        self.project.task_supervisors = {'production': self.production.pk, 'electrical': self.production.pk}
        self.project.save(update_fields=['task_supervisors'])
        self.today = timezone.localdate()
        self.users['member'].hourly_cost = Decimal('50.00')
        self.users['member'].save()

    def read(self, path, status=200):
        return self.get('production_manager', path, status=status)

    def task(self, kind='assembly', *, project=None, status='open', delivery=None):
        return Task.objects.create(
            project=project or self.project,
            kind=kind,
            discipline=default_discipline(kind),
            title=f'{kind}生产职责验收',
            assignee=self.users['member'],
            status=status,
            completed_at=timezone.now() if status == 'done' else None,
            delivery=delivery,
        )

    def delivery(self, *, accepted=False, expired=False):
        force_status(self.project, 'warranty' if accepted else 'delivering')
        return Delivery.objects.create(
            project=self.project,
            code=f'PROD-DEL-{self.project.pk}',
            quantity=1,
            shipped_date=self.today - timedelta(days=4),
            accepted_date=self.today - timedelta(days=3) if accepted else None,
            warranty_until=self.today + timedelta(days=-1 if expired else 30) if accepted else None,
        )

    def service_data(self, delivery, fee='0'):
        return {
            'delivery': delivery.pk,
            'date': str(self.today),
            'title': '生产经理售后协调',
            'assignee': self.users['member'].pk,
            'fee': fee,
        }

    def test_production_manager_creates_assembly_and_test_tasks_with_stage_prerequisites(self):
        project = self.read(f'projects/{self.project.pk}/')
        self.assertTrue(project['can_manage_production'])
        self.assertFalse(project['can_manage'])
        self.assertFalse(project['can_edit_bom'])
        self.assertNotIn('contract_amount', project)
        design = self.task('design')
        tasks = {}
        for kind in ('assembly', 'test'):
            tasks[kind] = self.post(
                'production_manager',
                'tasks/',
                {
                    'project': self.project.pk,
                    'kind': kind,
                    'title': f'生产新建{kind}',
                    'assignee': self.users['member'].pk,
                },
                status=201,
            )['id']
            detail = self.read(f'tasks/{tasks[kind]}/')
            self.assertTrue(detail['can_manage'])
            self.assertTrue(detail['can_cancel'])
            self.assertFalse(detail['can_reopen'])
        self.post('production_manager', f'tasks/{tasks["test"]}/complete/', {'reason': '调试可交叉推进'})
        self.post('production_manager', f'tasks/{tasks["assembly"]}/complete/', {'reason': '装配复核完成'})
        self.post('manager', f'tasks/{design.pk}/complete/', {'reason': '设计确认'})
        self.assertEqual(Task.objects.get(pk=tasks['assembly']).status, 'done')
        self.assertEqual(Task.objects.get(pk=tasks['test']).status, 'done')
        self.post('production_manager', f'tasks/{tasks["assembly"]}/reopen/', {'reason': '并行调整装配任务'})
        self.assertEqual(Task.objects.get(pk=tasks['assembly']).status, 'open')

    def test_production_manager_reassigns_cancels_and_reopens_production_tasks_only(self):
        for kind in ('assembly', 'test'):
            with self.subTest(kind=kind):
                task = self.task(kind)
                self.post(
                    'production_manager',
                    f'tasks/{task.pk}/assign/',
                    {'assignee': self.production.pk, 'reason': '生产经理接手协调'},
                )
                task.refresh_from_db()
                self.assertEqual(task.assignee_id, self.production.pk)
                self.post('production_manager', f'tasks/{task.pk}/cancel/', {'reason': '生产计划调整'})
                self.assertEqual(Task.objects.get(pk=task.pk).status, 'cancelled')
                self.assertTrue(self.read(f'tasks/{task.pk}/')['can_reopen'])
                self.post(
                    'production_manager',
                    f'tasks/{task.pk}/reopen/',
                    {'assignee': self.users['member'].pk, 'reason': '恢复生产任务'},
                )
                task.refresh_from_db()
                self.assertEqual(
                    (task.status, task.assignee_id, task.completed_at), ('open', self.users['member'].pk, None)
                )
        for kind in ('design', 'acceptance'):
            with self.subTest(denied_kind=kind):
                task = self.task(kind)
                detail = self.read(f'tasks/{task.pk}/')
                self.assertFalse(detail['can_manage'])
                self.assertFalse(detail['can_cancel'])
                self.assertFalse(detail['can_reopen'])
                before = ActionReceipt.objects.count()
                self.post(
                    'production_manager',
                    f'tasks/{task.pk}/assign/',
                    {'assignee': self.production.pk, 'reason': '不能管理设计验收'},
                    status=403,
                )
                self.post(
                    'production_manager', f'tasks/{task.pk}/complete/', {'reason': '不能代办设计验收'}, status=403
                )
                self.post('production_manager', f'tasks/{task.pk}/cancel/', {'reason': '不能取消设计验收'}, status=403)
                self.assertEqual(ActionReceipt.objects.count(), before)
                self.assertEqual(Task.objects.get(pk=task.pk).status, 'open')
        self.post(
            'production_manager',
            'tasks/',
            {
                'project': self.project.pk,
                'kind': 'design',
                'title': '不能创建设计任务',
                'assignee': self.users['member'].pk,
            },
            status=403,
        )

    def test_production_install_management_cannot_cancel_delivery_or_reverse_acceptance(self):
        delivery = self.delivery()
        install = self.task('install', delivery=delivery)
        acceptance = self.task('acceptance', delivery=delivery)
        self.assertTrue(self.read(f'tasks/{install.pk}/')['can_manage'])
        self.assertFalse(self.read(f'tasks/{install.pk}/')['can_cancel'])
        self.post('production_manager', f'tasks/{install.pk}/cancel/', {'reason': '安装任务随交付保留'}, status=409)
        self.post(
            'production_manager',
            f'tasks/{install.pk}/assign/',
            {'assignee': self.production.pk, 'reason': '安排安装负责人'},
        )
        self.post('production_manager', f'tasks/{install.pk}/complete/', {'reason': '现场安装完成'})
        self.post(
            'production_manager',
            f'deliveries/{delivery.pk}/accept/',
            {'date': str(self.today), 'reason': '生产不能代表验收'},
            status=403,
        )
        self.post(
            'manager', f'deliveries/{delivery.pk}/accept/', {'date': str(self.today), 'reason': '项目经理登记客户验收'}
        )
        self.assertEqual(Task.objects.get(pk=acceptance.pk).status, 'done')
        self.assertFalse(self.read(f'tasks/{install.pk}/')['can_reopen'])
        self.post('production_manager', f'tasks/{install.pk}/reopen/', {'reason': '不能撤回已验收事实'}, status=409)
        delivery.refresh_from_db()
        self.assertEqual(delivery.accepted_date, self.today)

    def test_post_shipment_stage_task_cancel_is_left_to_project_manager(self):
        before_shipment = self.task('assembly')
        delivery = self.delivery()
        mistaken = self.task('assembly')
        # 保证误建任务严格晚于首批发货，避免系统时钟精度导致两者同一时刻。
        Task.objects.filter(pk=mistaken.pk).update(created_at=delivery.created_at + timedelta(seconds=1))
        self.assertTrue(self.read(f'tasks/{mistaken.pk}/')['can_manage'])
        self.assertFalse(self.read(f'tasks/{mistaken.pk}/')['can_cancel'])
        before = ActionReceipt.objects.count(), AuditLog.objects.count()
        self.post(
            'production_manager', f'tasks/{mistaken.pk}/cancel/', {'reason': '生产不能取消发货后任务'}, status=403
        )
        self.post('production_manager', f'tasks/{before_shipment.pk}/cancel/', {'reason': '发货依据'}, status=409)
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), before)
        self.assertEqual(Task.objects.get(pk=mistaken.pk).status, 'open')
        self.post('manager', f'tasks/{mistaken.pk}/cancel/', {'reason': '项目经理确认误建'})
        self.assertEqual(Task.objects.get(pk=mistaken.pk).status, 'cancelled')

    def test_production_manager_team_hours_amend_preserves_cost_snapshot_and_hides_money(self):
        task = self.task()
        entry_id = self.post(
            'production_manager',
            f'tasks/{task.pk}/time/',
            {'user': self.users['member'].pk, 'date': str(self.today), 'hours': '2', 'reason': '代登记班组实际工时'},
        )['id']
        original = TimeEntry.objects.get(pk=entry_id)
        self.assertEqual(
            (original.hours, original.hourly_cost, original.cost), (Decimal('2'), Decimal('50'), Decimal('100'))
        )
        detail = self.read(f'time/{entry_id}/')
        self.assertTrue(detail['can_amend'])
        self.assertNotIn('hourly_cost', detail)
        self.assertNotIn('cost', detail)
        self.users['member'].hourly_cost = Decimal('90.00')
        self.users['member'].save()
        amended_id = self.post(
            'production_manager',
            f'time/{entry_id}/amend/',
            {'date': str(self.today), 'hours': '3', 'reason': '补齐漏记的一小时'},
        )['id']
        amended = TimeEntry.objects.get(pk=amended_id)
        original.refresh_from_db()
        reversal = TimeEntry.objects.get(reversal_of=original)
        self.assertEqual((original.hours, original.cost), (Decimal('2'), Decimal('100')))
        self.assertEqual((reversal.hours, reversal.cost), (Decimal('-2'), Decimal('-100')))
        self.assertEqual(
            (amended.hours, amended.hourly_cost, amended.cost), (Decimal('3'), Decimal('50'), Decimal('150'))
        )
        self.assertFalse(self.read(f'time/{entry_id}/')['can_amend'])
        self.assertTrue(self.read(f'time/{amended_id}/')['can_amend'])
        self.assertEqual(TimeEntry.objects.filter(task=task).count(), 3)
        design = self.task('design')
        own_design_time = self.post(
            'manager',
            f'tasks/{design.pk}/time/',
            {'user': self.users['member'].pk, 'date': str(self.today), 'hours': '1', 'reason': '设计工时'},
        )['id']
        self.assertFalse(self.read(f'time/{own_design_time}/')['can_amend'])
        self.post(
            'production_manager',
            f'time/{own_design_time}/amend/',
            {'date': str(self.today), 'hours': '2', 'reason': '不得更正设计团队工时'},
            status=403,
        )
        self.post(
            'production_manager',
            f'tasks/{design.pk}/time/',
            {'user': self.users['member'].pk, 'date': str(self.today), 'hours': '1', 'reason': '不得代记设计工时'},
            status=403,
        )

    def test_production_manager_can_create_and_cancel_free_in_warranty_service(self):
        delivery = self.delivery(accepted=True)
        self.assertTrue(self.read(f'projects/{self.project.pk}/')['can_register_service'])
        task_id = self.post('production_manager', f'projects/{self.project.pk}/service/', self.service_data(delivery))[
            'id'
        ]
        self.assertFalse(Entry.objects.filter(task_id=task_id).exists())
        self.assertTrue(self.read(f'tasks/{task_id}/')['can_cancel'])
        self.post('production_manager', f'tasks/{task_id}/cancel/', {'reason': '客户暂缓免费维修'})
        self.post('production_manager', f'tasks/{task_id}/reopen/', {'reason': '恢复免费维修'})
        self.post(
            'production_manager',
            f'tasks/{task_id}/assign/',
            {'assignee': self.production.pk, 'reason': '协调免费维修人员'},
        )
        self.post('production_manager', f'tasks/{task_id}/complete/', {'reason': '免费维修完成'})
        self.assertEqual(Task.objects.get(pk=task_id).status, 'done')
        self.assertFalse(Entry.objects.filter(task_id=task_id).exists())
        before = Task.objects.count(), Entry.objects.count(), ActionReceipt.objects.count()
        self.post(
            'production_manager', f'projects/{self.project.pk}/service/', self.service_data(delivery, '100'), status=403
        )
        # 质保期内收费需写明非质保责任原因，但仍只能由项目经理确认；生产经理写了原因也不能收费。
        self.post(
            'production_manager',
            f'projects/{self.project.pk}/service/',
            {**self.service_data(delivery, '100'), 'charge_reason': '客户误操作'},
            status=403,
        )
        self.assertEqual((Task.objects.count(), Entry.objects.count(), ActionReceipt.objects.count()), before)
        self.post(
            'manager',
            f'projects/{self.project.pk}/service/',
            {**self.service_data(delivery, '100'), 'charge_reason': '客户误操作'},
        )
        self.assertEqual(Entry.objects.count(), before[1] + 1)

    def test_production_manager_cannot_create_out_of_warranty_service_even_with_zero_fee(self):
        delivery = self.delivery(accepted=True, expired=True)
        before = Task.objects.count(), Entry.objects.count(), ActionReceipt.objects.count()
        for fee in ('100', '0'):
            with self.subTest(fee=fee):
                self.post(
                    'production_manager',
                    f'projects/{self.project.pk}/service/',
                    self.service_data(delivery, fee),
                    status=403,
                )
        self.assertEqual((Task.objects.count(), Entry.objects.count(), ActionReceipt.objects.count()), before)

    def test_charged_service_can_be_assigned_completed_but_financial_cancel_and_reopen_are_denied(self):
        delivery = self.delivery(accepted=True, expired=True)
        task_id = self.post('manager', f'projects/{self.project.pk}/service/', self.service_data(delivery, '100'))['id']
        entry = Entry.objects.get(task_id=task_id)
        self.assertEqual(entry.amount, 100)
        detail = self.read(f'tasks/{task_id}/')
        self.assertTrue(detail['can_manage'])
        self.assertFalse(detail['can_cancel'])
        self.post(
            'production_manager',
            f'tasks/{task_id}/assign/',
            {'assignee': self.production.pk, 'reason': '协调已收费维修'},
        )
        self.post('production_manager', f'tasks/{task_id}/complete/', {'reason': '现场维修完成'})
        self.assertFalse(self.read(f'tasks/{task_id}/')['can_reopen'])
        before = ActionReceipt.objects.count(), AuditLog.objects.count()
        self.post('production_manager', f'tasks/{task_id}/cancel/', {'reason': '不得自动抵减售后款'}, status=403)
        self.post('production_manager', f'tasks/{task_id}/reopen/', {'reason': '不得重置收费事实'}, status=403)
        entry.refresh_from_db()
        self.assertEqual((entry.amount, entry.credit_amount, entry.cancelled), (Decimal('100'), Decimal('0'), False))
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), before)
        self.post('manager', f'tasks/{task_id}/cancel/', {'reason': '项目经理确认取消并抵减收费'})
        entry.refresh_from_db()
        self.assertEqual((entry.credit_amount, entry.cancelled), (Decimal('100'), True))
        self.post('production_manager', f'tasks/{task_id}/reopen/', {'reason': '不得恢复已抵减的售后款'}, status=403)
        entry.refresh_from_db()
        self.assertEqual((entry.credit_amount, entry.cancelled), (Decimal('100'), True))

    def test_production_role_cannot_manage_project_budget_bom_purchase_approval_or_finance(self):
        purchase = self.purchase(self.project, approve=False)
        for path in (
            'sales/',
            'entries/',
            'payments/',
            'reconciliations/',
            'bank-records/',
            'reports/',
            f'projects/{self.project.pk}/cost/',
            f'projects/{self.project.pk}/cost-analysis/',
            f'projects/{self.project.pk}/cost-sources/',
        ):
            with self.subTest(path=path):
                self.read(path, status=403)
        before = ActionReceipt.objects.count()
        for path, payload in (
            (f'projects/{self.project.pk}/cancel/', {'reason': '生产不能取消项目'}),
            (
                f'projects/{self.project.pk}/budget/',
                {
                    'materials': '100',
                    'labor': '100',
                    'expenses': '100',
                    'expected_revision': 0,
                    'reason': '生产不能改预算',
                },
            ),
            (
                f'projects/{self.project.pk}/revise-bom/',
                {
                    'expected_revision': self.bom_version(self.project.pk),
                    'lines': [{'item': self.item.pk, 'quantity': '1'}],
                },
            ),
            (f'purchases/{purchase.pk}/approve/', {}),
            (
                'entries/expense/',
                {'project': self.project.pk, 'title': '生产不能入费用账', 'amount': '10', 'due_date': str(self.today)},
            ),
        ):
            with self.subTest(path=path):
                self.post('production_manager', path, payload, status=403)
        self.assertEqual(ActionReceipt.objects.count(), before)
        self.assertFalse(Entry.objects.filter(purchase=purchase).exists())
        self.assertEqual(self.read('projects/')['count'], 1)
        self.read(f'projects/{self.other_project.pk}/', status=404)

    def test_global_read_from_additional_roles_does_not_expand_production_task_or_time_write_scope(self):
        outside = self.task(project=self.other_project)
        original_time = TimeEntry.objects.create(
            task=outside,
            user=self.users['member'],
            date=self.today,
            hours=1,
            hourly_cost=50,
            cost=50,
            reason='外部项目原工时',
        )
        for additional in ('purchaser', 'purchase_manager', 'finance'):
            with self.subTest(additional=additional):
                self.production.additional_roles = [additional]
                self.production.save()
                project = self.read(f'projects/{self.other_project.pk}/')
                self.assertFalse(project['can_manage_production'])
                self.assertFalse(project['can_manage'])
                self.assertFalse(self.read(f'tasks/{outside.pk}/')['can_manage'])
                self.assertFalse(self.read(f'time/{original_time.pk}/')['can_amend'])
                before = ActionReceipt.objects.count()
                self.post(
                    'production_manager',
                    'tasks/',
                    {
                        'project': self.other_project.pk,
                        'kind': 'assembly',
                        'title': '跨项目生产新建应拒绝',
                        'assignee': self.users['member'].pk,
                    },
                    status=403,
                )
                self.post(
                    'production_manager',
                    f'tasks/{outside.pk}/assign/',
                    {'assignee': self.production.pk, 'reason': '采购全局读取不是生产授权'},
                    status=403,
                )
                self.post(
                    'production_manager',
                    f'tasks/{outside.pk}/time/',
                    {
                        'user': self.users['member'].pk,
                        'date': str(self.today),
                        'hours': '2',
                        'reason': '不可代记外部生产工时',
                    },
                    status=403,
                )
                self.post(
                    'production_manager',
                    f'time/{original_time.pk}/amend/',
                    {'date': str(self.today), 'hours': '2', 'reason': '不可更正外部工时'},
                    status=403,
                )
                self.assertEqual(ActionReceipt.objects.count(), before)
        self.assertEqual(Task.objects.get(pk=outside.pk).assignee_id, self.users['member'].pk)
        self.assertEqual(TimeEntry.objects.filter(task=outside).count(), 1)

    def test_role_revocation_and_project_removal_reject_successful_production_action_replay(self):
        task = self.task()
        payload = {'assignee': self.production.pk, 'reason': '生产经理首次派工'}
        key = str(uuid.uuid4())
        self.post('production_manager', f'tasks/{task.pk}/assign/', payload, key=key)
        self.production.role = 'member'
        self.production.save()
        before = ActionReceipt.objects.count()
        self.post('production_manager', f'tasks/{task.pk}/assign/', payload, key=key, status=403)
        self.assertEqual(ActionReceipt.objects.count(), before)
        self.production.role = 'production_manager'
        self.production.save()
        created_payload = {
            'project': self.project.pk,
            'kind': 'test',
            'title': '生产回放新任务',
            'assignee': self.users['member'].pk,
        }
        key = str(uuid.uuid4())
        self.post('production_manager', 'tasks/', created_payload, key=key, status=201)
        self.project.members.remove(self.production)
        before = ActionReceipt.objects.count(), Task.objects.count()
        self.post('production_manager', 'tasks/', created_payload, key=key, status=403)
        self.assertEqual((ActionReceipt.objects.count(), Task.objects.count()), before)

    def test_revoked_team_privilege_rechecks_cached_completion_time_and_amendment(self):
        self.task('design', status='done')
        for operation in ('complete', 'time', 'amend'):
            with self.subTest(operation=operation):
                self.project.task_supervisors = {'production': self.production.pk}
                self.project.save(update_fields=['task_supervisors'])
                self.production.role = 'production_manager'
                self.production.save()
                task = self.task()
                path = f'tasks/{task.pk}/{operation}/'
                payload = {'reason': '生产经理获授权时代班组操作'}
                if operation == 'time':
                    payload.update(user=self.users['member'].pk, date=str(self.today), hours='1')
                elif operation == 'amend':
                    source = TimeEntry.objects.create(
                        task=task,
                        user=self.users['member'],
                        date=self.today,
                        hours=1,
                        hourly_cost=50,
                        cost=50,
                        reason='原班组工时',
                    )
                    path = f'time/{source.pk}/amend/'
                    payload.update(date=str(self.today), hours='2')
                key = str(uuid.uuid4())
                self.post('production_manager', path, payload, key=key)
                self.production.role = 'member'
                self.production.save()
                before = ActionReceipt.objects.count(), TimeEntry.objects.count(), AuditLog.objects.count()
                # 撤销生产经理岗位并清空专业主管后立即失去确认和代录权限。
                self.project.task_supervisors = {}
                self.project.save(update_fields=['task_supervisors'])
                self.post('production_manager', path, payload, key=key, status=403)
                self.assertEqual(
                    (ActionReceipt.objects.count(), TimeEntry.objects.count(), AuditLog.objects.count()), before
                )

    def test_production_manager_defaults_to_confirming_production_tasks_without_project_supervisors(self):
        # 参与项目未配置任何专业主管（task_supervisors={}）时，生产经理默认可对装配/调试/安装/售后任务
        # 直接登记工时、更正工时、确认工时草稿及完成任务；非生产任务和未参与项目仍严格拒绝。
        self.project.task_supervisors = {}
        self.project.save(update_fields=['task_supervisors'])
        delivery = self.delivery(accepted=True)
        service_task_id = self.post(
            'production_manager', f'projects/{self.project.pk}/service/', self.service_data(delivery)
        )['id']
        prod_tasks = [
            self.task('assembly'),
            self.task('test'),
            self.task('install', delivery=delivery),
            Task.objects.get(pk=service_task_id),
        ]
        for idx, task in enumerate(prod_tasks, 1):
            detail = self.read(f'tasks/{task.pk}/')
            self.assertTrue(detail['can_confirm'], task.kind)
            self.assertTrue(detail['can_record_time'], task.kind)
            day = str(self.today - timedelta(days=idx))
            entry_id = self.post(
                'production_manager',
                f'tasks/{task.pk}/time/',
                {'user': self.users['member'].pk, 'date': day, 'hours': '2', 'reason': '默认生产工时登记'},
            )['id']
            self.assertTrue(self.read(f'time/{entry_id}/')['can_amend'])
            self.post(
                'production_manager',
                f'time/{entry_id}/amend/',
                {'date': day, 'hours': '3', 'reason': '默认生产工时更正'},
            )
            draft = TimeDraft.objects.create(
                task=task,
                user=self.users['member'],
                date=self.today - timedelta(days=idx + 10),
                hours=Decimal('4'),
                reason='自助提交生产工时',
            )
            drafts_data = self.read('time/self-drafts/?status=pending')
            draft_row = next(row for row in drafts_data['results'] if row['id'] == draft.pk)
            self.assertTrue(draft_row['can_confirm'])
            self.post(
                'production_manager',
                'time/confirm-batch/',
                {'ids': [draft.pk], 'action': 'confirm', 'note': '生产经理直接确认'},
            )
            draft.refresh_from_db()
            self.assertEqual(draft.status, 'confirmed')

        # 非生产任务（设计）和未参与项目的生产任务仍拒绝。
        design = self.task('design')
        self.assertFalse(self.read(f'tasks/{design.pk}/')['can_confirm'])
        self.post(
            'production_manager',
            f'tasks/{design.pk}/time/',
            {'user': self.users['member'].pk, 'date': str(self.today), 'hours': '1', 'reason': '不能代记设计'},
            status=403,
        )
        design_draft = TimeDraft.objects.create(
            task=design,
            user=self.users['member'],
            date=self.today - timedelta(days=20),
            hours=Decimal('2'),
            reason='设计工时草稿',
        )
        self.post(
            'production_manager',
            'time/confirm-batch/',
            {'ids': [design_draft.pk], 'action': 'confirm', 'note': '不能确认设计草稿'},
            status=403,
        )
        outside = self.task('assembly', project=self.other_project)
        self.production.additional_roles = ['purchaser']
        self.production.save(update_fields=['additional_roles'])
        self.assertFalse(self.read(f'tasks/{outside.pk}/')['can_confirm'])
        self.post(
            'production_manager',
            f'tasks/{outside.pk}/time/',
            {'user': self.users['member'].pk, 'date': str(self.today), 'hours': '1', 'reason': '跨项目不可代记'},
            status=403,
        )

    def test_multi_person_batch_time_and_workshop_auto_enrollment(self):
        # 装配车间 3 名纯 member 员工未提前加入项目成员，生产经理可直接在生产任务批量记工并自动入组。
        w1 = User.objects.create_user(
            username='ws_wang',
            password='x',
            role='member',
            display_name='王知鑫',
            department='装配车间',
            hourly_cost=Decimal('40.00'),
        )
        w2 = User.objects.create_user(
            username='ws_zhao',
            password='x',
            role='member',
            display_name='赵福民',
            department='装配车间',
            hourly_cost=Decimal('50.00'),
        )
        w3 = User.objects.create_user(
            username='ws_li',
            password='x',
            role='member',
            display_name='李鑫鑫',
            department='装配车间',
            hourly_cost=Decimal('60.00'),
        )
        directory = self.clients['production_manager'].get('/api/auth/directory/').data
        self.assertEqual(next(row['department'] for row in directory if row['id'] == w1.pk), '装配车间')

        # 非生产任务（设计）或非纯 member 角色（机械工程师/销售经理）未加入项目时仍严格拦截。
        assembly = self.task('assembly')
        design = self.task('design')
        self.post(
            'manager',
            f'tasks/{design.pk}/time/',
            {'users': [w1.pk], 'date': str(self.today), 'hours': '4', 'reason': '设计不可免加成员'},
            status=400,
        )
        self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {
                'users': [w1.pk, self.users['mechanical_engineer'].pk],
                'date': str(self.today),
                'hours': '8',
                'reason': '未入组工程师不可免加成员',
            },
            status=400,
        )
        self.assertFalse(self.project.members.filter(pk=w1.pk).exists())

        # 参数互斥/重复/非法分配方式/过小工时校验。
        self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {'user': w1.pk, 'users': [w1.pk], 'date': str(self.today), 'hours': '4'},
            status=400,
        )
        self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {'users': [w1.pk, w1.pk], 'date': str(self.today), 'hours': '4'},
            status=400,
        )
        self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {'users': [w1.pk, w2.pk], 'split_mode': 'bad', 'date': str(self.today), 'hours': '4'},
            status=400,
        )
        self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {'users': [w1.pk, w2.pk, w3.pk], 'split_mode': 'split', 'date': str(self.today), 'hours': '0.02'},
            status=400,
        )

        # 3 人 4 天共 24 小时按人数平摊 -> 每人每天 2.00 小时，共 12 条，按各自时薪核算成本并自动加入项目成员。
        start = self.today - timedelta(days=3)
        res = self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {
                'users': [w1.pk, w2.pk, w3.pk],
                'split_mode': 'split',
                'start_date': str(start),
                'date': str(self.today),
                'hours': '24',
                'reason': '电柜接线与总装',
            },
        )
        self.assertEqual(res['hours'], '24.00')
        self.assertEqual(res['people_count'], 3)
        self.assertEqual(res['split_mode'], 'split')
        self.assertEqual(res['per_person_hours'], '8.00')
        self.assertEqual(res['user_name'], '王知鑫、赵福民、李鑫鑫')
        self.assertEqual(set(res['auto_added_members']), {'王知鑫', '赵福民', '李鑫鑫'})
        self.assertEqual(len(res['entries']), 12)
        entries = list(TimeEntry.objects.filter(task=assembly).order_by('user_id', 'date'))
        self.assertEqual(len(entries), 12)
        self.assertTrue(all(e.hours == Decimal('2.00') for e in entries))
        self.assertEqual(sum(e.cost for e in entries), Decimal('1200.00'))
        self.assertEqual(self.project.members.filter(pk__in=[w1.pk, w2.pk, w3.pk]).count(), 3)
        self.assertTrue(
            AuditLog.objects.filter(
                operation='project.workshop_members', resource=f'project:{self.project.pk}'
            ).exists()
        )

        # each 模式：2 人各计 6 小时 -> 每人 6.00 小时，合计 12.00 小时；余数分摊：3 人分 10 小时 -> 3.34/3.33/3.33。
        each_day = self.today - timedelta(days=5)
        each_res = self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {
                'users': [w1.pk, w2.pk],
                'split_mode': 'each',
                'date': str(each_day),
                'hours': '6',
                'reason': '单机调试',
            },
        )
        self.assertEqual((each_res['hours'], each_res['per_person_hours']), ('12.00', '6.00'))
        rem_day = self.today - timedelta(days=6)
        self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {
                'users': [w1.pk, w2.pk, w3.pk],
                'split_mode': 'split',
                'date': str(rem_day),
                'hours': '10',
                'reason': '余数校验',
            },
        )
        self.assertEqual(
            [TimeEntry.objects.get(task=assembly, user=u, date=rem_day).hours for u in (w1, w2, w3)],
            [Decimal('3.34'), Decimal('3.33'), Decimal('3.33')],
        )

        # 任一人当天超出 24 小时 -> 整批原子回滚，不留半截工时，也不自动加入新车间成员。
        w4 = User.objects.create_user(
            username='ws_xiong',
            password='x',
            role='member',
            display_name='熊永晶',
            department='装配车间',
            hourly_cost=Decimal('45.00'),
        )
        overflow_day = self.today - timedelta(days=7)
        self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {'user': w1.pk, 'date': str(overflow_day), 'hours': '22', 'reason': '既有工时'},
        )
        before_count = TimeEntry.objects.count()
        conflict = self.post(
            'production_manager',
            f'tasks/{assembly.pk}/time/',
            {
                'users': [w4.pk, w1.pk],
                'split_mode': 'split',
                'date': str(overflow_day),
                'hours': '6',
                'reason': '将致王知鑫超 24h',
            },
            status=409,
        )
        self.assertIn('王知鑫', str(conflict))
        self.assertEqual(TimeEntry.objects.count(), before_count)
        self.assertFalse(self.project.members.filter(pk=w4.pk).exists())

        # 生产经理在新建/重新分配生产任务时同样可直接选未入组车间成员并自动入组。
        created = self.post(
            'production_manager',
            'tasks/',
            {
                'project': self.project.pk,
                'kind': 'assembly',
                'title': '电柜接线派工',
                'assignees': [self.production.pk, w4.pk],
                'due_date': str(self.today),
            },
            status=201,
        )
        self.assertTrue(self.project.members.filter(pk=w4.pk).exists())
        self.assertEqual(set(Task.objects.get(pk=created['id']).assigned_people()), {self.production, w4})
