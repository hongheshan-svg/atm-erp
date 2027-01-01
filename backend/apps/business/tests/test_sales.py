import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.business.models import Document, Entry, Project, SalesOrder
from apps.core.models import ActionReceipt, AuditLog, CodeRule

from .test_commercial_chain import SUPPLIER_DETAILS, TODAY, BusinessFixtures, freeze_today


class SalesTests(BusinessFixtures, TestCase):
    def test_sales_member_cannot_be_removed_with_open_work(self):
        from apps.business.models import Task

        actor = self.users['sales_manager']
        actor.additional_roles = ['member']
        actor.save()
        project = self.active_project()
        project.members.add(actor)
        Task.objects.create(project=project, title='兼岗设计任务', kind='design', assignee=actor)
        self.post('manager', f'projects/{project.pk}/edit/', {'members': [], 'reason': '移除兼岗成员'}, status=409)
        self.assertTrue(project.members.filter(pk=actor.pk).exists())

    def test_quote_reason_is_optional_and_defaults_in_audit(self):
        own = self.sales_manager_order()
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '100'})
        self.assertEqual(AuditLog.objects.get(operation='sale.quote').detail['reason'], '报价')
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '120', 'reason': '  '})
        self.assertEqual(AuditLog.objects.filter(operation='sale.quote', detail__reason='报价').count(), 2)
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '130', 'reason': '客户议价'})
        self.assertEqual(SalesOrder.objects.get(pk=own).quote_amount, 130)

    def test_create_with_quote_saves_quoted_sale_in_one_step(self):
        base = {'name': '一步报价', 'customer': self.customer.pk, 'manager': self.users['sales_manager'].pk}
        sale_id = self.post('sales_manager', 'sales/', {**base, 'quote_amount': '380000'}, status=201)['id']
        sale = SalesOrder.objects.get(pk=sale_id)
        self.assertEqual((sale.status, sale.quote_amount, sale.estimate_materials), ('quoted', 380000, None))
        quote = AuditLog.objects.get(operation='sale.quote', resource=f'salesorder:{sale_id}')
        self.assertEqual((quote.detail['after'], quote.detail['reason']), ('380000.00', '新建时报价'))
        self.assertTrue(AuditLog.objects.filter(operation='sale.create', resource=f'salesorder:{sale_id}').exists())
        estimated = self.post(
            'sales_manager',
            'sales/',
            {
                **base,
                'quote_amount': '100',
                'estimate_materials': '40',
                'estimate_labor': '20',
                'estimate_expenses': '0',
            },
            status=201,
        )['id']
        sale = SalesOrder.objects.get(pk=estimated)
        self.assertEqual((sale.estimate_materials, sale.estimated_by), (40, self.users['sales_manager']))
        # 不填报价仍是需求中；只填测算不填报价、报价非正数、测算不全都拒绝且不建单。
        plain = self.post('sales_manager', 'sales/', {**base, 'quote_amount': ''}, status=201)['id']
        self.assertEqual(SalesOrder.objects.get(pk=plain).status, 'draft')
        count = SalesOrder.objects.count()
        for bad in [
            {'estimate_materials': '1', 'estimate_labor': '1', 'estimate_expenses': '1'},
            {'quote_amount': '0'},
            {'quote_amount': '100', 'estimate_materials': '1'},
        ]:
            self.post('sales_manager', 'sales/', {**base, **bad}, status=400)
        self.assertEqual(SalesOrder.objects.count(), count)

    def test_sales_purchaser_roles_union_without_sales_scope_leak(self):
        actor = self.users['sales_manager']
        actor.additional_roles = ['purchaser']
        actor.save()
        own = self.sales_manager_order()
        other = self.sale()
        client = self.clients['sales_manager']
        self.assertEqual(client.get('/api/business/sales/').data['count'], 1)
        self.assertEqual(client.get(f'/api/business/sales/{other.pk}/').status_code, 404)
        self.assertEqual(client.get('/api/business/purchases/').status_code, 200)
        self.assertEqual(client.get('/api/business/entries/').status_code, 403)
        self.post(
            'sales_manager', 'partners/', {**SUPPLIER_DETAILS, 'name': '兼岗供应商', 'kind': 'supplier'}, status=201
        )
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '100', 'reason': '兼岗报价'})
        work = client.get('/api/business/workbench/').data
        self.assertIn('sales', work)
        self.assertIn('drafts', work)
        actor.additional_roles = []
        actor.save()
        self.assertEqual(client.get('/api/business/purchases/').status_code, 403)

    def test_sales_member_project_scope_and_finance_write_scope(self):
        actor = self.users['sales_manager']
        actor.additional_roles = ['member']
        actor.save()
        project = self.active_project()
        client = self.clients['sales_manager']
        self.assertEqual(client.get(f'/api/business/projects/{project.pk}/').status_code, 404)
        project.members.add(actor)
        response = client.get(f'/api/business/projects/{project.pk}/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('contract_amount', response.data)
        other = self.sale()
        actor.additional_roles = ['finance']
        actor.save()
        self.assertEqual(client.get(f'/api/business/sales/{other.pk}/').status_code, 200)
        self.post('sales_manager', f'sales/{other.pk}/quote/', {'amount': '100', 'reason': '越权'}, status=403)

    def sales_manager_order(self):
        data = {'name': '销售经理订单', 'customer': self.customer.pk, 'manager': self.users['sales_manager'].pk}
        return self.post('sales_manager', 'sales/', data, status=201)['id']

    def test_sales_manager_scope_and_handoff(self):
        own = self.sales_manager_order()
        other = self.sale()
        client = self.clients['sales_manager']
        self.assertEqual(client.get('/api/business/sales/').data['count'], 1)
        self.assertEqual(client.get(f'/api/business/sales/{other.pk}/').status_code, 404)
        self.assertEqual(client.get(f'/api/business/sales/{other.pk}/progress/').status_code, 404)
        export = client.get('/api/business/sales/export/?file_format=csv')
        self.assertEqual(export.status_code, 200)
        self.assertNotIn(other.code, export.content.decode('utf-8-sig'))
        self.post('sales_manager', f'sales/{other.pk}/quote/', {'amount': '100', 'reason': '越权'}, status=404)
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '100', 'reason': '报价'})
        no_manager = {key: value for key, value in self.signing().items() if key != 'manager'}
        self.post('sales_manager', f'sales/{own}/sign/', no_manager, status=400)
        payload = {**self.signing(), 'manager': self.users['manager'].pk}
        result = self.post('sales_manager', f'sales/{own}/sign/', payload, key='sales-sign')
        self.assertEqual(result, self.post('sales_manager', f'sales/{own}/sign/', payload, key='sales-sign'))
        project = Project.objects.get(pk=result['project'])
        self.assertEqual(project.manager_id, self.users['manager'].pk)
        entry = Entry.objects.get(project=project)
        self.post('finance', f'entries/{entry.pk}/pay/', {'amount': '25', 'date': TODAY, 'reason': '回款'})
        detail = client.get(f'/api/business/sales/{own}/progress/').data
        self.assertEqual(detail['receivables'][0]['paid'], '25.00')
        self.assertEqual(detail['receivables'][0]['balance'], '75.00')
        self.assertNotIn('cost', detail)
        self.assertEqual(client.get('/api/business/workbench/').data['sales']['count'], 1)

    def test_sales_manager_cannot_access_operational_or_financial_interfaces(self):
        project = self.active_project()
        client = self.clients['sales_manager']
        for path in (
            'projects/',
            f'projects/{project.pk}/cost/',
            'bom/',
            'purchases/',
            'stocks/',
            'moves/',
            'entries/',
            'payments/',
            'tasks/',
            'time/',
            'deliveries/',
            'items/',
            'reports/',
        ):
            self.assertEqual(client.get('/api/business/' + path).status_code, 403, path)
        self.assertEqual(client.get('/api/business/documents/').data['count'], 0)
        self.post('sales_manager', 'purchases/', {}, status=403)
        self.post('sales_manager', 'entries/expense/', {}, status=403)
        self.post('sales_manager', 'projects/', {}, status=403)
        self.assertEqual(client.get('/api/auth/users/').status_code, 403)
        self.assertEqual(client.get('/api/core/upgrade/').status_code, 403)

    def test_sales_manager_cannot_assign_others_or_replay_after_transfer(self):
        from rest_framework.exceptions import PermissionDenied

        from apps.business.services import sales

        self.post(
            'sales_manager',
            'sales/',
            {'name': '越权', 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
            status=403,
        )
        own = self.sales_manager_order()
        payload = {'amount': '100', 'reason': '报价'}
        self.post('sales_manager', f'sales/{own}/quote/', payload, key='old-quote')
        SalesOrder.objects.filter(pk=own).update(manager=self.users['manager'])
        with self.assertRaises(PermissionDenied):
            sales.quote(self.users['sales_manager'], 'old-quote', own, payload)

    def test_sales_manager_customer_and_import_permissions(self):
        client = self.clients['sales_manager']
        self.assertEqual(client.get('/api/business/partners/').data['count'], 1)
        self.assertEqual(client.get(f'/api/business/partners/{self.supplier.pk}/').status_code, 404)
        self.post('sales_manager', 'partners/', {'name': '新增客户', 'kind': 'customer'}, status=201)
        self.post('sales_manager', 'partners/', {'name': '供应商', 'kind': 'supplier'}, status=403)
        for resource in ('sales', 'partners'):
            self.assertEqual(client.get(f'/api/business/{resource}/import-template/').status_code, 200)
        self.assertEqual(client.get('/api/business/projects/import-template/').status_code, 403)

    def test_supplier_details_follow_effective_kind_and_preserve_legacy_records(self):
        def edit(pk, data, status):
            response = self.clients['admin'].patch(
                f'/api/business/partners/{pk}/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
            )
            self.assertEqual(response.status_code, status, response.data)

        for kind in ('supplier', 'both'):
            data = {'name': '必填测试' + kind, 'kind': kind}
            for field in SUPPLIER_DETAILS:
                blank = {**data, **SUPPLIER_DETAILS, field: '  '}
                self.post('admin', 'partners/', blank, status=400)
            pk = self.post('admin', 'partners/', {**data, **SUPPLIER_DETAILS}, status=201)['id']
            edit(pk, {'contact': '新联系人'}, 200)
            for field in SUPPLIER_DETAILS:
                edit(pk, {field: ''}, 400)
                self.assertEqual(self.get('admin', f'partners/{pk}/')[field], SUPPLIER_DETAILS[field])
        customer = self.post('admin', 'partners/', {'name': '纯客户', 'kind': 'customer'}, status=201)
        edit(customer['id'], {'kind': 'both'}, 400)
        edit(customer['id'], {'kind': 'both', **SUPPLIER_DETAILS}, 200)
        edit(self.supplier.pk, {'is_active': False}, 200)
        edit(self.supplier.pk, {'is_active': True}, 400)
        edit(self.supplier.pk, {'is_active': True, **SUPPLIER_DETAILS}, 200)

    def test_service_supplier_writers_are_not_purchasers_or_customer_editors(self):
        from apps.business.models import Partner

        both = Partner.objects.create(code='B1', name='双用途单位', kind='both')
        for role, name in [('finance', '财务审计机构'), ('hr_admin', '培训及场地出租方')]:
            client = self.clients[role]

            def edit(pk, data):
                return client.patch(
                    f'/api/business/partners/{pk}/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
                ).status_code

            data = {**SUPPLIER_DETAILS, 'name': name, 'kind': 'supplier'}
            key = str(uuid.uuid4())
            created = self.post(role, 'partners/', data, key=key, status=201)
            self.assertEqual(self.post(role, 'partners/', data, key=key, status=201), created)
            supplier = Partner.objects.get(name=name)
            self.assertEqual(edit(supplier.pk, {'contact': '机构联系人'}), 200)
            self.assertEqual(self.get(role, 'partners/', {'search': name})['results'][0]['contact'], '机构联系人')
            self.get(role, f'partners/{both.pk}/')
            self.assertEqual(client.get('/api/business/partners/import-template/').status_code, 200)
            self.get(role, f'partners/{self.customer.pk}/', status=200 if role == 'finance' else 404)
            self.assertEqual(edit(self.customer.pk, {'kind': 'supplier'}), 403 if role == 'finance' else 404)
            self.assertEqual(edit(both.pk, {'kind': 'supplier'}), 403)
            for kind in ('customer', 'both'):
                self.post(role, 'partners/', {'name': '越权单位', 'kind': kind}, status=403)
                self.assertEqual(edit(supplier.pk, {'kind': kind}), 403)
            self.post(role, 'items/', {'name': '越权物料'}, status=403)
            self.post(role, 'purchases/', {}, status=403)
            supplier.refresh_from_db()
            self.assertEqual(supplier.kind, 'supplier')
        self.get('hr_admin', 'items/', status=403)
        self.assertFalse(Partner.objects.filter(name='越权单位').exists())

    def test_hr_and_sales_roles_maintain_separate_partner_types(self):
        actor = self.users['hr_admin']
        actor.additional_roles = ['sales_manager']
        actor.save()
        for kind in ('customer', 'supplier'):
            self.post('hr_admin', 'partners/', {**SUPPLIER_DETAILS, 'name': f'兼岗{kind}', 'kind': kind}, status=201)
        self.post('hr_admin', 'partners/', {'name': '双用途', 'kind': 'both'}, status=403)
        response = self.clients['hr_admin'].patch(
            f'/api/business/partners/{self.supplier.pk}/',
            {'kind': 'customer'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 403)

    def test_customer_records_hidden_from_purchasing_and_operation_roles(self):
        from apps.business.models import Partner

        both = Partner.objects.create(code='B1', name='客户兼供应商', kind='both', **SUPPLIER_DETAILS)

        def names(role):
            rows = self.clients[role].get('/api/business/partners/?page_size=100').data['results']
            return {row['name'] for row in rows}

        for role in (
            'purchaser',
            'purchase_manager',
            'warehouse',
            'member',
            'production_manager',
            'mechanical_engineer',
        ):
            self.assertNotIn('客户', names(role), role)
            self.assertTrue({'供应商', both.name} <= names(role), role)
            self.assertEqual(
                self.clients[role].get(f'/api/business/partners/{self.customer.pk}/').status_code, 404, role
            )
        for role in ('admin', 'manager', 'finance'):
            self.assertTrue({'客户', '供应商', both.name} <= names(role), role)
        self.assertEqual(names('sales_manager'), {'客户', both.name})
        # 采购只维护供应商：不能新建客户、不能把供应商改成客户；供应商与双用途照常维护。
        self.post('purchaser', 'partners/', {'name': '采购新建客户', 'kind': 'customer'}, status=403)

        def patch(pk, data):
            url = f'/api/business/partners/{pk}/'
            key = str(uuid.uuid4())
            return self.clients['purchaser'].patch(url, data, format='json', HTTP_IDEMPOTENCY_KEY=key).status_code

        self.assertEqual(patch(self.supplier.pk, {'kind': 'customer'}), 403)
        self.post('purchaser', 'partners/', {**SUPPLIER_DETAILS, 'name': '新供应商', 'kind': 'supplier'}, status=201)
        self.assertEqual(patch(both.pk, {'contact': '张三'}), 200)
        self.post('manager', 'partners/', {'name': '经理新建客户', 'kind': 'customer'}, status=201)

    def test_downgraded_sales_manager_cannot_replay_previous_supplier_or_assignment(self):
        from rest_framework.exceptions import PermissionDenied

        from apps.business.models import Partner
        from apps.business.services import masterdata, sales

        actor = self.users['general_manager']
        customer = {**SUPPLIER_DETAILS, 'name': '旧供应商', 'kind': 'supplier'}
        order = {'name': '转交订单', 'customer': self.customer.pk, 'manager': self.users['admin'].pk}
        masterdata.masterdata(actor, 'old-supplier', Partner, customer)
        sales.create(actor, 'old-assignment', order)
        actor.role = 'sales_manager'
        actor.save()
        with self.assertRaises(PermissionDenied):
            masterdata.masterdata(actor, 'old-supplier', Partner, customer)
        with self.assertRaises(PermissionDenied):
            sales.create(actor, 'old-assignment', order)

    def test_contract_number_unique_searchable_and_immutable_after_signing(self):
        first, second = self.sale(), self.sale()
        for sale in (first, second):
            self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '确认'})
        data = {**self.signing(), 'contract_number': ' HT-2026-001 '}
        self.post('general_manager', f'sales/{first.pk}/sign/', data, key='sign-custom')
        self.post('general_manager', f'sales/{first.pk}/sign/', data, key='sign-custom')
        self.post('general_manager', f'sales/{second.pk}/sign/', data, status=400)
        second.refresh_from_db()
        self.assertIsNone(second.project_id)
        self.assertEqual(Entry.objects.count(), 1)
        self.assertEqual(
            self.clients['general_manager'].get('/api/business/sales/?search=HT-2026-001').data['count'], 1
        )
        self.post('general_manager', f'sales/{first.pk}/sign/', {**data, 'contract_number': 'OTHER'}, status=409)
        first.refresh_from_db()
        self.assertEqual(first.contract_number, 'HT-2026-001')
        self.post('general_manager', f'sales/{second.pk}/sign/', self.signing())

    def setUp(self):
        self.setup_business()

    def sale(self):
        result = self.post(
            'general_manager',
            'sales/',
            {
                'name': '独立销售',
                'customer': self.customer.pk,
                'manager': self.users['general_manager'].pk,
            },
            status=201,
        )
        return SalesOrder.objects.get(pk=result['id'])

    def signing(self):
        # 签约时指定项目经理负责执行；不指定则由销售负责人（总经理）自任。
        return {
            'date': TODAY,
            'manager': self.users['manager'].pk,
            'milestones': [{'title': '合同款', 'amount': '100', 'due_date': TODAY}],
        }

    def test_sale_actions_read_and_lock_the_sale_once(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        sale = self.sale()

        def sale_reads(queries):
            return [q['sql'] for q in queries.captured_queries if 'FROM "lean_sales_order"' in q['sql']]

        with CaptureQueriesContext(connection) as queries:
            self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '确认'})
        # 视图取对象一次、授权时加锁一次；执行沿用同一把锁下的对象，不再重读重锁。
        self.assertEqual(len([sql for sql in sale_reads(queries) if 'FOR UPDATE' in sql]), 1)
        with CaptureQueriesContext(connection) as queries:
            result = self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing())
        locks = [sql for sql in sale_reads(queries) if 'FOR UPDATE' in sql]
        self.assertEqual(len(locks), 1, locks)
        self.post(
            'general_manager',
            f'sales/{sale.pk}/transfer/',
            {'manager': self.users['sales_manager'].pk, 'reason': '转交'},
        )
        sale.refresh_from_db()
        self.assertEqual(
            (sale.status, sale.project_id, sale.manager_id),
            ('signed', result['project'], self.users['sales_manager'].pk),
        )

    def test_progress_receivable_queries_do_not_grow_with_nodes(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        counts = []
        for nodes in (2, 10):
            sale = self.sale()
            self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': str(100 * nodes), 'reason': '确认'})
            milestones = [{'title': f'节点{i}', 'amount': '100', 'due_date': TODAY} for i in range(nodes)]
            result = self.post('general_manager', f'sales/{sale.pk}/sign/', {'date': TODAY, 'milestones': milestones})
            entries = Entry.objects.filter(project_id=result['project']).order_by('pk')
            for entry in entries[1:]:
                self.post('finance', f'entries/{entry.pk}/pay/', {'amount': '30', 'date': TODAY, 'reason': '回款'})
            with CaptureQueriesContext(connection) as queries:
                detail = self.clients['general_manager'].get(f'/api/business/sales/{sale.pk}/progress/').data
            amounts = [(row['title'], row['paid'], row['balance']) for row in detail['receivables']]
            expected = [(f'节点{i}', '30.00' if i else '0.00', '70.00' if i else '100.00') for i in range(nodes)]
            self.assertEqual(sorted(amounts), sorted(expected))
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1], counts)

    def test_edit_requires_requote_and_replay_does_not_invalidate_new_quote(self):
        sale = self.sale()
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '确认'})
        sale.refresh_from_db()
        payload = {'equipment_quantity': 2, 'reason': '数量更正', 'expected_updated_at': sale.updated_at.isoformat()}
        key = str(uuid.uuid4())
        result = self.post('general_manager', f'sales/{sale.pk}/edit/', payload, key=key)
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.equipment_quantity, sale.quote_amount), ('draft', 2, 0))
        self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing(), status=409)
        self.post('general_manager', f'sales/{sale.pk}/edit/', {**payload, 'equipment_quantity': 3}, status=409)
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '重新确认'})
        self.assertEqual(result, self.post('general_manager', f'sales/{sale.pk}/edit/', payload, key=key))
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.quote_amount), ('quoted', 100))
        result = self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing())
        self.assertEqual(Project.objects.get(pk=result['project']).equipment_quantity, 2)
        self.post('general_manager', f'sales/{sale.pk}/edit/', payload, status=409)

    def test_invalid_or_unauthorized_edit_leaves_quote_unchanged(self):
        sale = self.sale()
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '确认'})
        sale.refresh_from_db()
        payload = {'reason': '更正', 'expected_updated_at': sale.updated_at.isoformat()}
        for extra in [
            {'equipment_quantity': 0},
            {'quote_amount': '999'},
            {'manager': self.users['member'].pk},
            {'expected_updated_at': None},
            {},
        ]:
            self.post('general_manager', f'sales/{sale.pk}/edit/', {**payload, **extra}, status=400)
        self.post('finance', f'sales/{sale.pk}/edit/', {**payload, 'name': '越权修改'}, status=403)
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.quote_amount, sale.equipment_quantity), ('quoted', 100, 1))

    def test_legacy_project_receives_corrected_sales_details_on_sign(self):
        sale = self.sale()
        project = Project.objects.create(
            code='OLD-P', name='原项目', customer=self.customer, manager=self.users['manager']
        )
        project.members.add(self.users['member'])
        sale.project = project
        sale.save()
        self.post(
            'general_manager',
            f'sales/{sale.pk}/edit/',
            {
                'name': '更正项目',
                'equipment_quantity': 2,
                'reason': '更正',
                'expected_updated_at': sale.updated_at.isoformat(),
            },
        )
        project.refresh_from_db()
        self.assertEqual(project.name, '原项目')
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '确认'})
        legacy = {key: value for key, value in self.signing().items() if key != 'manager'}
        result = self.post('general_manager', f'sales/{sale.pk}/sign/', legacy)
        self.assertEqual(result['project'], project.pk)
        project.refresh_from_db()
        self.assertEqual((project.name, project.equipment_quantity), ('更正项目', 2))
        self.assertEqual(list(project.members.all()), [self.users['member']])

    def test_quote_is_independent_and_sign_handoff_is_idempotent(self):
        sale = self.sale()
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '确认'})
        self.assertFalse(Project.objects.exists())
        self.assertFalse(Entry.objects.exists())
        key = str(uuid.uuid4())
        result = self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing(), key=key)
        self.assertEqual(result, self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing(), key=key))
        self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing(), status=409)
        self.assertEqual((Project.objects.count(), Entry.objects.count()), (1, 1))
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.project_id), ('signed', result['project']))
        self.assertEqual(sale.project.contract_amount, sale.contract_amount)
        self.assertEqual(sale.project.status, 'active')
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '200', 'reason': '不允许改合同'}, status=409)

    def test_quote_estimate_carries_into_first_budget_on_signing(self):
        own = self.sales_manager_order()
        estimate = {'estimate_materials': '50', 'estimate_labor': '20', 'estimate_expenses': '10'}
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '100', 'estimate_materials': '50'}, status=400)
        self.assertEqual(SalesOrder.objects.get(pk=own).quote_amount, 0)
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '100', **estimate})
        detail = self.clients['sales_manager'].get(f'/api/business/sales/{own}/').data
        self.assertEqual((detail['estimate_total'], detail['estimated_margin']), ('80.00', '20.0'))
        # 不带测算的重新报价保留上次测算，毛利率按新报价重算。
        self.post('sales_manager', f'sales/{own}/quote/', {'amount': '160'})
        detail = self.clients['sales_manager'].get(f'/api/business/sales/{own}/').data
        self.assertEqual((detail['estimate_materials'], detail['estimated_margin']), ('50.00', '50.0'))
        result = self.post(
            'general_manager',
            f'sales/{own}/sign/',
            {
                'date': TODAY,
                'manager': self.users['manager'].pk,
                'milestones': [{'title': '合同款', 'amount': '160', 'due_date': TODAY}],
            },
        )
        project = Project.objects.get(pk=result['project'])
        self.assertEqual(
            (project.budget_materials, project.budget_labor, project.budget_expenses, project.budget_revision),
            (50, 20, 10, 1),
        )
        self.assertEqual(project.budget_changed_by, self.users['sales_manager'])
        log = AuditLog.objects.get(operation='project.budget')
        self.assertEqual(log.detail['reason'], '签约带入报价测算')
        report = self.clients['manager'].get(f'/api/business/projects/{project.pk}/cost-analysis/').data
        self.assertTrue(report['configured'])
        self.assertEqual(report['quote_estimate']['total'], '80.00')
        self.assertEqual(report['quote_estimate']['margin'], '50.0')
        self.assertEqual([row['estimate'] for row in report['quote_estimate']['rows']], ['50.00', '20.00', '10.00'])

    def test_sign_without_estimate_leaves_budget_unset(self):
        sale = self.sale()
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100'})
        result = self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing())
        project = Project.objects.get(pk=result['project'])
        self.assertIsNone(project.budget_materials)
        self.assertEqual(project.budget_revision, 0)
        self.assertIsNone(
            self.clients['manager'].get(f'/api/business/projects/{project.pk}/cost-analysis/').data['quote_estimate']
        )

    def signed_sale_of_sales_manager(self):
        sale_id = self.sales_manager_order()
        self.post('sales_manager', f'sales/{sale_id}/quote/', {'amount': '100', 'reason': '报价'})
        self.post('sales_manager', f'sales/{sale_id}/sign/', {**self.signing(), 'manager': self.users['manager'].pk})
        return SalesOrder.objects.get(pk=sale_id)

    def test_transfer_signed_sale_owner_changes_scope_and_audits(self):
        from apps.accounts.models import User

        sale = self.signed_sale_of_sales_manager()
        new_owner = User.objects.create_user(username='sm2', role='sales_manager')
        from rest_framework.test import APIClient

        new_client = APIClient()
        new_client.force_authenticate(new_owner)
        url = f'sales/{sale.pk}/transfer/'
        project_before = (sale.project_id, sale.project.manager_id, sale.contract_amount)
        self.assertEqual(new_client.get(f'/api/business/sales/{sale.pk}/').status_code, 404)
        payload = {'manager': new_owner.pk, 'reason': '负责人离岗，交接给同事'}
        self.post('manager', url, payload, status=403)
        result = self.post('general_manager', url, payload, key='transfer-1')
        self.assertEqual(result, self.post('general_manager', url, payload, key='transfer-1'))
        sale.refresh_from_db()
        self.assertEqual(sale.manager_id, new_owner.pk)
        self.assertEqual(sale.status, 'signed')
        self.assertEqual(project_before, (sale.project_id, sale.project.manager_id, sale.contract_amount))
        log = AuditLog.objects.get(operation='sale.transfer')
        self.assertEqual(
            (log.detail['before'], log.detail['after'], log.detail['reason']),
            (self.users['sales_manager'].pk, new_owner.pk, payload['reason']),
        )
        self.assertEqual(AuditLog.objects.filter(operation='sale.transfer').count(), 1)
        self.assertEqual(self.clients['sales_manager'].get(f'/api/business/sales/{sale.pk}/').status_code, 404)
        self.assertEqual(new_client.get(f'/api/business/sales/{sale.pk}/').status_code, 200)

    def test_transfer_rejections_leave_no_receipt_or_change(self):
        from apps.accounts.models import User

        sale = self.signed_sale_of_sales_manager()
        other = User.objects.create_user(username='sm2', role='sales_manager')
        inactive = User.objects.create_user(username='sm3', role='sales_manager', is_active=False)
        url = f'sales/{sale.pk}/transfer/'
        good = {'manager': other.pk, 'reason': '交接'}
        receipts = ActionReceipt.objects.count()
        self.post('sales_manager', url, good, status=403)
        self.post('member', url, good, status=403)
        self.post('manager', url, good, status=403)
        self.post('general_manager', url, {**good, 'manager': self.users['manager'].pk}, status=400)
        self.post('general_manager', url, {**good, 'manager': self.users['warehouse'].pk}, status=400)
        self.post('general_manager', url, {**good, 'manager': inactive.pk}, status=404)
        self.post('general_manager', url, {**good, 'manager': self.users['sales_manager'].pk}, status=400)
        self.post('general_manager', url, {**good, 'reason': ''}, status=400)
        self.post('general_manager', url, {**good, 'reason': 'x' * 501}, status=400)
        self.post('general_manager', url, {**good, 'extra': 1}, status=400)
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        sale.refresh_from_db()
        self.assertEqual(sale.manager_id, self.users['sales_manager'].pk)
        self.assertFalse(AuditLog.objects.filter(operation='sale.transfer').exists())

    def test_transfer_requires_signed_sale(self):
        from apps.accounts.models import User

        other = User.objects.create_user(username='sm2', role='sales_manager')
        sale = self.sale()
        self.post('general_manager', f'sales/{sale.pk}/transfer/', {'manager': other.pk, 'reason': '交接'}, status=409)
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '报价'})
        self.post('general_manager', f'sales/{sale.pk}/transfer/', {'manager': other.pk, 'reason': '交接'}, status=409)
        sale.refresh_from_db()
        self.assertEqual(sale.manager_id, self.users['general_manager'].pk)

    def test_transfer_limited_to_admin_or_general_manager_and_never_to_self(self):
        from rest_framework.test import APIClient

        from apps.accounts.models import User

        sale = self.signed_sale_of_sales_manager()
        other = User.objects.create_user(username='sm2', role='sales_manager')
        # 兼任销售经理的项目经理：即使负责该项目，也不能转交销售单，转给自己即可借负责人身份读到其他销售单。
        dual = User.objects.create_user(username='pm2', role='manager', additional_roles=['sales_manager'])
        self.clients['pm2'] = APIClient()
        self.clients['pm2'].force_authenticate(dual)
        url = f'sales/{sale.pk}/transfer/'
        receipts = ActionReceipt.objects.count()
        self.assertEqual(self.clients['pm2'].get(f'/api/business/sales/{sale.pk}/').status_code, 404)
        self.post('pm2', url, {'manager': dual.pk, 'reason': '转给自己'}, status=404)
        # 负责该项目的项目经理能看到销售单，但不能转交。
        self.assertFalse(self.clients['manager'].get(f'/api/business/sales/{sale.pk}/').data['can_transfer'])
        self.post('manager', url, {'manager': other.pk, 'reason': '代为交接'}, status=403)
        Project.objects.filter(pk=sale.project_id).update(manager=dual)
        row = self.clients['pm2'].get(f'/api/business/sales/{sale.pk}/').data
        self.assertEqual((row['amounts_visible'], row['can_transfer']), (True, False))
        self.post('pm2', url, {'manager': other.pk, 'reason': '代为交接'}, status=403)
        # 管理员、总经理兼任销售经理时也不能转给自己。
        for role in ('general_manager', 'admin'):
            self.users[role].additional_roles = ['sales_manager']
            self.users[role].save()
            self.assertTrue(self.clients[role].get(f'/api/business/sales/{sale.pk}/').data['can_transfer'])
            response = self.post(role, url, {'manager': self.users[role].pk, 'reason': '转给自己'}, status=400)
            self.assertIn('manager', response)
        self.assertEqual(ActionReceipt.objects.count(), receipts)
        sale.refresh_from_db()
        self.assertEqual(sale.manager_id, self.users['sales_manager'].pk)
        self.assertFalse(AuditLog.objects.filter(operation='sale.transfer').exists())
        # 管理员、总经理都可以转交；总经理降为项目经理后，旧请求回放被拒绝。
        self.post('admin', url, {'manager': other.pk, 'reason': '管理员交接'})
        payload = {'manager': self.users['sales_manager'].pk, 'reason': '交回原负责人'}
        self.post('general_manager', url, payload, key='transfer-back')
        self.users['general_manager'].role = 'manager'
        self.users['general_manager'].additional_roles = []
        self.users['general_manager'].save()
        self.post('general_manager', url, payload, key='transfer-back', status=403)
        sale.refresh_from_db()
        self.assertEqual(sale.manager_id, self.users['sales_manager'].pk)
        self.assertEqual(AuditLog.objects.filter(operation='sale.transfer').count(), 2)

    def test_failed_finance_handoff_rolls_back_project_sale_and_number(self):
        sale = self.sale()
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '确认'})
        key = str(uuid.uuid4())
        with patch('apps.business.services.sales.finance.record_contract', side_effect=ValidationError('交接失败')):
            self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing(), key=key, status=400)
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.project_id, sale.contract_date), ('quoted', None, None))
        self.assertFalse(Project.objects.exists())
        self.assertFalse(Entry.objects.exists())
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())
        self.assertEqual(CodeRule.objects.get(key='project').counter, 0)
        self.post('general_manager', f'sales/{sale.pk}/sign/', self.signing(), key=key)

    def test_sales_roles_and_replayed_request_reauthorize(self):
        sale = self.sale()
        key = str(uuid.uuid4())
        payload = {'amount': '100', 'reason': '确认'}
        self.post('general_manager', f'sales/{sale.pk}/quote/', payload, key=key)
        for role in ['member', 'purchaser', 'warehouse']:
            self.assertEqual(self.clients[role].get('/api/business/sales/').status_code, 403)
            self.assertEqual(self.clients[role].get(f'/api/business/sales/{sale.pk}/').status_code, 403)
        self.assertEqual(self.clients['finance'].get('/api/business/sales/').status_code, 200)
        self.post('finance', f'sales/{sale.pk}/sign/', self.signing(), status=403)
        # 项目经理不经手销售单：查看列表只含关联项目，写入一律拒绝。
        self.assertEqual(self.clients['manager'].get(f'/api/business/sales/{sale.pk}/').status_code, 404)
        self.post('manager', f'sales/{sale.pk}/quote/', payload, status=403)
        user = self.users['general_manager']
        user.role = 'member'
        user.save()
        self.post('general_manager', f'sales/{sale.pk}/quote/', payload, key=key, status=403)

    def test_standalone_project_and_sale_cancellation_do_not_create_finance(self):
        sale = self.sale()
        self.post('general_manager', f'sales/{sale.pk}/cancel/', {'reason': '需求撤回'})
        self.post('general_manager', f'sales/{sale.pk}/quote/', {'amount': '100', 'reason': '拒绝'}, status=409)
        self.post(
            'manager',
            'projects/',
            {
                'name': '内部项目',
                'customer': self.customer.pk,
                'manager': self.users['manager'].pk,
            },
            status=201,
        )
        project = Project.objects.get()
        self.assertEqual((project.status, project.contract_amount, project.contract_date), ('active', 0, None))
        self.assertFalse(Entry.objects.exists())
        self.assertEqual(SalesOrder.objects.count(), 1)


class SalesDateFactTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today())

    def quoted_sale(self):
        sale = self.post(
            'general_manager',
            'sales/',
            {'name': '日期校验', 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
            status=201,
        )['id']
        self.post('general_manager', f'sales/{sale}/quote/', {'amount': '100', 'reason': '确认'})
        return sale

    def test_future_contract_date_is_rejected_without_side_effects(self):
        sale = self.quoted_sale()
        future = (timezone.localdate() + timedelta(days=1)).isoformat()
        counts = (Project.objects.count(), Entry.objects.count(), ActionReceipt.objects.count())
        number = CodeRule.objects.get(key='project').counter
        result = self.post(
            'general_manager',
            f'sales/{sale}/sign/',
            {
                'date': future,
                'members': [self.users['member'].pk],
                'milestones': [{'title': '合同款', 'amount': '100', 'due_date': future}],
            },
            status=400,
        )
        self.assertIn('date', result)
        self.assertEqual((Project.objects.count(), Entry.objects.count(), ActionReceipt.objects.count()), counts)
        self.assertEqual(CodeRule.objects.get(key='project').counter, number)
        order = SalesOrder.objects.get(pk=sale)
        self.assertEqual((order.status, order.contract_date, order.project_id), ('quoted', None, None))

    def test_same_day_contract_allows_same_day_time_entry(self):
        today = timezone.localdate().isoformat()
        sale = self.quoted_sale()
        project_id = self.post(
            'general_manager',
            f'sales/{sale}/sign/',
            {
                'date': today,
                'manager': self.users['manager'].pk,
                'members': [self.users['member'].pk],
                'milestones': [{'title': '合同款', 'amount': '100', 'due_date': today}],
            },
        )['project']
        task = self.post(
            'manager',
            'tasks/',
            {'project': project_id, 'kind': 'design', 'title': '设计', 'assignee': self.users['member'].pk},
            status=201,
        )['id']
        self.post(
            'manager',
            f'tasks/{task}/time/',
            {'user': self.users['member'].pk, 'hours': '1', 'date': today, 'reason': '当天工作'},
        )

    def test_future_amendment_date_is_rejected(self):
        project = self.active_project()
        sale = project.sale
        doc = Document.objects.create(
            project=project, category='contract', original_name='a.pdf', size=1, sha256='a' * 64, file='t'
        )
        future = (timezone.localdate() + timedelta(days=1)).isoformat()
        audits = AuditLog.objects.count()
        receipts = ActionReceipt.objects.count()
        result = self.post(
            'general_manager',
            f'sales/{sale.pk}/amend/',
            {
                'expected_updated_at': sale.updated_at.isoformat(),
                'reason': '补充协议',
                'date': future,
                'document': doc.pk,
                'amount': '10000.00',
                'equipment_quantity': 1,
                'warranty_months': 12,
                'credits': [],
                'milestones': [],
            },
            status=400,
        )
        self.assertIn('date', result)
        self.assertFalse(sale.amendments.exists())
        self.assertEqual((AuditLog.objects.count(), ActionReceipt.objects.count()), (audits, receipts))

    def test_non_member_manager_cannot_operate_legacy_project_sale_and_sales_reads_company_and_directory(self):
        from rest_framework.test import APIClient

        from apps.accounts.models import User

        legacy_project = Project.objects.create(
            code='LEG-PRJ',
            name='历史未签约项目',
            customer=self.customer,
            manager=self.users['manager'],
            status='quoted',
        )
        legacy_sale = SalesOrder.objects.create(
            code='SO-LEG',
            name='历史销售单',
            customer=self.customer,
            manager=self.users['manager'],
            project=legacy_project,
            status='quoted',
            quote_amount=100,
        )
        outsider = User.objects.create_user(username='other-sale-pm', role='manager')
        client = APIClient()
        client.force_authenticate(outsider)
        signing = {'date': TODAY, 'milestones': [{'title': '合同款', 'amount': '100', 'due_date': TODAY}]}
        for suffix, body in [
            ('quote/', {'amount': '200', 'reason': '改价'}),
            ('sign/', signing),
            ('cancel/', {'reason': '取消'}),
            (
                'edit/',
                {'name': '越权修改', 'reason': '改名', 'expected_updated_at': legacy_sale.updated_at.isoformat()},
            ),
        ]:
            response = client.post(
                f'/api/business/sales/{legacy_sale.pk}/{suffix}',
                body,
                format='json',
                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            )
            self.assertEqual(response.status_code, 403, suffix)
        # 纯销售经理可读公司基础资料与员工目录，仍不能修改公司资料。
        sales_client = self.clients['sales_manager']
        self.assertEqual(sales_client.get('/api/core/company/').status_code, 200)
        self.assertEqual(sales_client.get('/api/auth/directory/').status_code, 200)
        self.assertEqual(
            sales_client.patch(
                '/api/core/company/1/', {'name': '越权'}, format='json', HTTP_IDEMPOTENCY_KEY='sm-co'
            ).status_code,
            403,
        )


class SalesUnsignTests(BusinessFixtures, TestCase):
    """撤销签约：管理员或项目经理退回已签约销售单，作废应收、项目回已报价，销售改完后沿用原项目重新签约。"""

    def setUp(self):
        self.setup_business()

    def signed(self, amount='100', contract_number='HT-001'):
        sale = self.post(
            'sales_manager',
            'sales/',
            {'name': '填错的合同', 'customer': self.customer.pk, 'manager': self.users['sales_manager'].pk},
            status=201,
        )['id']
        self.post('sales_manager', f'sales/{sale}/quote/', {'amount': amount})
        result = self.post(
            'sales_manager',
            f'sales/{sale}/sign/',
            {
                'date': TODAY,
                'contract_number': contract_number,
                'manager': self.users['manager'].pk,
                'milestones': [{'title': '合同款', 'amount': amount, 'due_date': TODAY}],
            },
        )
        return SalesOrder.objects.get(pk=sale), Project.objects.get(pk=result['project'])

    def test_manager_unsigns_and_sales_resigns_on_same_project(self):
        sale, project = self.signed()
        self.assertFalse(self.get('sales_manager', f'sales/{sale.pk}/')['can_unsign'])
        self.assertTrue(self.get('general_manager', f'sales/{sale.pk}/')['can_unsign'])
        self.post('sales_manager', f'sales/{sale.pk}/unsign/', {'reason': '金额填错'}, status=403)
        self.post('general_manager', f'sales/{sale.pk}/unsign/', {}, status=400)
        self.post('general_manager', f'sales/{sale.pk}/unsign/', {'reason': '金额填错'})

        sale.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual((sale.status, project.status, sale.contract_amount), ('quoted', 'quoted', 0))
        entry = Entry.objects.get(project=project, kind='receivable')
        self.assertTrue(entry.cancelled)
        self.assertEqual(entry.credit_amount, entry.amount)
        log = AuditLog.objects.get(operation='sale.unsign')
        self.assertEqual((log.detail['reason'], log.detail['contract_amount']), ('金额填错', '100.00'))

        # 销售负责人修改、重新报价、按原合同编号重新签约，沿用原项目，应收按新金额重新生成。
        sale.refresh_from_db()
        self.post(
            'sales_manager',
            f'sales/{sale.pk}/edit/',
            {'name': '改正后的合同', 'reason': '更正金额', 'expected_updated_at': sale.updated_at.isoformat()},
        )
        self.post('sales_manager', f'sales/{sale.pk}/quote/', {'amount': '120'})
        result = self.post(
            'sales_manager',
            f'sales/{sale.pk}/sign/',
            {
                'date': TODAY,
                'contract_number': 'HT-001',
                'milestones': [{'title': '合同款', 'amount': '120', 'due_date': TODAY}],
            },
        )
        self.assertEqual(result['project'], project.pk)
        project.refresh_from_db()
        self.assertEqual((project.status, project.name), ('active', '改正后的合同'))
        live = Entry.objects.get(project=project, kind='receivable', cancelled=False)
        self.assertEqual(str(live.amount), '120.00')

    def test_unsign_blocked_by_receipts(self):
        sale, project = self.signed()
        entry = Entry.objects.get(project=project, kind='receivable')
        self.post('finance', f'entries/{entry.pk}/pay/', {'amount': '40', 'date': TODAY, 'reason': '首款'})
        response = self.clients['admin'].post(
            f'/api/business/sales/{sale.pk}/unsign/',
            {'reason': '填错'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('已登记收款 40', str(response.data))
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'signed')
        self.assertFalse(Entry.objects.get(pk=entry.pk).cancelled)

    def test_unsign_blocked_by_invoice(self):
        sale, project = self.signed(contract_number='HT-002')
        self.post(
            'finance',
            'invoices/',
            {
                'direction': 'output',
                'invoice_number': 'INV-UNSIGN',
                'invoice_date': TODAY,
                'amount': '100',
                'sale': sale.pk,
            },
            status=201,
        )
        response = self.clients['general_manager'].post(
            f'/api/business/sales/{sale.pk}/unsign/',
            {'reason': '填错'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('INV-UNSIGN', str(response.data))


class ProjectManagerSalesBoundaryTests(BusinessFixtures, TestCase):
    """项目经理不改销售单：销售单的新建、编辑、报价、签约、取消、合同层面操作归管理员、总经理和销售经理（本人）；
    项目经理只读负责或参与项目关联的销售单。总经理拥有项目经理的全部权限且不限项目。"""

    def setUp(self):
        self.setup_business()

    def draft(self):
        return self.post(
            'sales_manager',
            'sales/',
            {'name': '销售经理的单', 'customer': self.customer.pk, 'manager': self.users['sales_manager'].pk},
            status=201,
        )['id']

    def signed(self):
        sale = self.draft()
        self.post('sales_manager', f'sales/{sale}/quote/', {'amount': '100'})
        result = self.post(
            'sales_manager',
            f'sales/{sale}/sign/',
            {
                'date': TODAY,
                'manager': self.users['manager'].pk,
                'milestones': [{'title': '合同款', 'amount': '100', 'due_date': TODAY}],
            },
        )
        return SalesOrder.objects.get(pk=sale), Project.objects.get(pk=result['project'])

    def test_project_manager_cannot_create_or_touch_unrelated_sales(self):
        self.post('manager', 'sales/', {'name': '越权', 'customer': self.customer.pk}, status=403)
        sale = self.draft()
        self.assertEqual(self.clients['manager'].get(f'/api/business/sales/{sale}/').status_code, 404)
        for action, payload in [
            ('quote', {'amount': '200'}),
            ('edit', {'name': '改名', 'reason': '越权'}),
            ('cancel', {'reason': '越权'}),
        ]:
            response = self.clients['manager'].post(
                f'/api/business/sales/{sale}/{action}/', payload, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
            )
            self.assertIn(response.status_code, (403, 404), action)
        self.assertEqual(self.clients['manager'].get('/api/business/sales/').data['count'], 0)
        order = SalesOrder.objects.get(pk=sale)
        self.assertEqual((order.status, order.name), ('draft', '销售经理的单'))

    def test_project_manager_reads_own_project_sale_but_cannot_write(self):
        sale, project = self.signed()
        row = self.get('manager', f'sales/{sale.pk}/')
        self.assertTrue(row['amounts_visible'])
        self.assertEqual(
            (row['can_transfer'], row['can_unsign'], row['can_correct'], row['can_delay'], row['can_upload_documents']),
            (False, False, False, False, False),
        )
        self.assertEqual(self.get('manager', 'sales/')['count'], 1)
        url = f'sales/{sale.pk}/'
        self.post('manager', url + 'info/', {'requirements': '新需求', 'reason': '越权'}, status=403)
        self.post('manager', url + 'unsign/', {'reason': '越权'}, status=403)
        self.post('manager', url + 'transfer/', {'manager': self.users['sales_manager'].pk, 'reason': 'x'}, status=403)
        self.post('manager', url + 'delay/', {'due_date': '2030-01-01', 'cause': 'internal', 'reason': 'x'}, status=403)
        self.assertEqual(self.clients['manager'].get(f'/api/business/{url}correct/').status_code, 403)
        # 编辑项目会回写销售单的名称、需求、交期：项目经理被拒，非共享字段（开工日期、成员）照常可改。
        self.post('manager', f'projects/{project.pk}/edit/', {'name': '项目改名', 'reason': 'x'}, status=403)
        self.post('manager', f'projects/{project.pk}/edit/', {'kickoff_date': TODAY, 'reason': '补开工日期'})
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.name, sale.requirements), ('signed', '销售经理的单', ''))

    def test_member_only_edit_never_syncs_unrelated_sale_differences(self):
        sale, project = self.signed()
        SalesOrder.objects.filter(pk=sale.pk).update(requirements='历史销售说明')
        actor = self.users['manager']
        actor.additional_roles = ['purchase_manager']
        actor.save(update_fields=['additional_roles'])
        installer = self.users['production_manager']
        url = f'projects/{project.pk}/edit/'
        data = {'members': [installer.pk], 'reason': '安排安装'}
        self.post('manager', url, {**data, 'name': project.name, 'requirements': '', 'due_date': None})
        self.assertTrue(project.members.filter(pk=installer.pk).exists())
        self.assertEqual(AuditLog.objects.get(operation='project.edit').detail['sale_synced'], [])
        self.post('manager', url, {**data, 'members': [], 'requirements': '历史销售说明'}, status=403)
        self.assertTrue(project.members.filter(pk=installer.pk).exists())
        self.post('general_manager', url, {'name': '新项目名称', 'reason': '更正名称'})
        sale.refresh_from_db()
        self.assertEqual((sale.name, sale.requirements), ('新项目名称', '历史销售说明'))

    def test_general_manager_handles_every_sale_without_project_membership(self):
        sale, project = self.signed()
        self.assertFalse(project.members.filter(pk=self.users['general_manager'].pk).exists())
        row = self.get('general_manager', f'sales/{sale.pk}/')
        self.assertEqual((row['amounts_visible'], row['can_transfer'], row['can_unsign']), (True, True, True))
        url = f'sales/{sale.pk}/'
        self.post('general_manager', url + 'info/', {'requirements': '总经理确认的需求', 'reason': '客户确认'})
        self.post(
            'general_manager', url + 'delay/', {'due_date': '2030-01-01', 'cause': 'internal', 'reason': '我方原因'}
        )
        self.post('general_manager', f'projects/{project.pk}/edit/', {'name': '总经理改名', 'reason': '更正'})
        sale.refresh_from_db()
        self.assertEqual(sale.name, '总经理改名')
        self.post('general_manager', url + 'unsign/', {'reason': '合同填错'})
        draft = self.draft()
        self.post('general_manager', f'sales/{draft}/quote/', {'amount': '300'})
        # 总经理默认可看经营报表，项目经理未获授权不可看。
        self.get('general_manager', 'reports/')
        self.get('manager', 'reports/', status=403)

    def test_project_manager_cannot_be_sales_owner(self):
        response = self.post(
            'general_manager',
            'sales/',
            {'name': '负责人错误', 'customer': self.customer.pk, 'manager': self.users['manager'].pk},
            status=400,
        )
        self.assertIn('manager', response)
