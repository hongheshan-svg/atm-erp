import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    BOMLine,
    Entry,
    Item,
    Partner,
    Payment,
    Project,
    PurchaseOrder,
    SalesOrder,
    Stock,
    StockMove,
)
from apps.core.models import ActionReceipt, AuditLog, CodeRule

TODAY = '2026-09-09'


def freeze_today(day=None):
    """固定“今天”：直接替换 django.utils.timezone.localdate，被测服务和用例自己的调用一起固定，带参数的调用也返回 day。

    day 缺省取调用时的真实日期（先取“今天”再发请求的用例跨过零点也不会前后不一致）。可用作 with 块，
    或在 setUp/用例开头 self.enterContext(freeze_today(...)) 固定到用例结束。
    """
    if day is None:
        day = timezone.localdate()
    elif isinstance(day, str):
        day = date.fromisoformat(day)
    return patch('django.utils.timezone.localdate', return_value=day)


SUPPLIER_DETAILS = {'phone': '0755-12345678', 'email': 'orders@example.com', 'tax_id': '001234567890123456'}


class BusinessFixtures:
    """业务用例的公共数据与请求辅助。

    用户、编号规则、往来单位和物料：TestCase 在 setUpTestData 中每个类建一次（每个用例访问到的是独立的深拷贝，
    写库随用例事务回滚）；TransactionTestCase 不调用 setUpTestData 且每个用例后清库，由 setup_business() 逐个重建。
    """

    CODE_RULES = (
        ('project', 'PRJ'),
        ('sale', 'SO'),
        ('purchase', 'PO'),
        ('delivery', 'DEL'),
        ('item', 'MAT'),
        ('partner', 'PTY'),
        ('issue_slip', 'LL'),
        ('hr_request', 'HR'),
        ('expense_claim', 'BX'),
    )

    @classmethod
    def business_data(cls):
        users = {role: User.objects.create_user(username=role, role=role) for role in User.Role.values}
        for key, prefix in cls.CODE_RULES:
            CodeRule.objects.create(key=key, prefix=prefix)
        return {
            'users': users,
            'customer': Partner.objects.create(code='C1', name='客户', kind='customer'),
            'supplier': Partner.objects.create(code='S1', name='供应商', kind='supplier'),
            'item': Item.objects.create(code='I1', name='伺服电机'),
        }

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for name, value in cls.business_data().items():
            setattr(cls, name, value)

    @classmethod
    def api_fixture(cls):
        """在 setUpTestData 中经接口建类级数据：返回一个已备好客户端的本类实例，可调用 post、active_project 等。"""
        fixture = cls()
        fixture.setup_business()
        return fixture

    def reconciliation_data(self, entry, *, prepayment=False):
        """Explicitly prepare authorization through the same API: purchase entries go through purchasing first."""
        from apps.business.services.finance import balance

        entry = Entry.objects.get(pk=entry.pk if isinstance(entry, Entry) else entry)
        remaining = balance(entry)
        kind = 'refund' if remaining < 0 else 'prepayment' if prepayment else 'settlement'
        creator = 'purchase_manager' if entry.purchase_id else 'finance'
        result = self.post(
            creator,
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': kind,
                'counterparty_balance': str(remaining),
                'approved_amount': str(abs(remaining)),
                'basis': '合同 HT-TEST 约定预付',
                'reason': '核对原始业务',
            },
            status=201,
        )
        self.post(
            'manager' if kind == 'prepayment' else 'finance',
            f'reconciliations/{result["id"]}/confirm/',
            {'reason': '核对完成'},
        )
        return {'reconciliation': result['id']}

    def bom_version(self, project_id):
        response = self.clients['manager'].get(f'/api/business/projects/{project_id}/demand/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['revision']

    def setup_business(self):
        if not isinstance(self, TestCase):
            for name, value in self.business_data().items():
                setattr(self, name, value)
        self.clients = {}
        for role, user in self.users.items():
            client = APIClient()
            client.force_authenticate(user)
            self.clients[role] = client

    def get(self, role, path, params=None, status=200):
        """GET 并断言状态码，返回响应数据；path 相对 /api/business/，以 / 开头时为完整路径。"""
        url = path if path.startswith('/') else '/api/business/' + path
        response = self.clients[role].get(url, params or {})
        self.assertEqual(response.status_code, status, getattr(response, 'data', response))
        return response.data

    def post(self, role, url, data=None, *, key=None, status=200):
        response = self.clients[role].post(
            '/api/business/' + url, data or {}, format='json', HTTP_IDEMPOTENCY_KEY=key or str(uuid.uuid4())
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def check_month(self, month, supplier=None):
        """采购发起供应商月度对账并经采购经理复核通过：财务确认月结的前提。"""
        path, pk = 'reconciliations/supplier-monthly/', (supplier or self.supplier).pk
        row = next(row for row in self.get('purchaser', path, {'month': month})['rows'] if row['supplier'] == pk)
        data = {'supplier': pk, 'month': month, 'expected_snapshot': row['check_hash'], 'reason': '发票次月开具'}
        sent = self.post('purchaser', path + 'check/', data)
        data['review_token'] = sent['review_token']
        return self.post(
            'purchase_manager',
            path + 'review/',
            {
                'review_token': sent['review_token'],
                'supplier': pk,
                'month': month,
                'expected_snapshot': row['check_hash'],
                'reason': '采购经理复核通过',
            },
        )

    def active_project(self, amount='10000.00', equipment=1, warranty=12):
        # 销售单由总经理建立并签约，签约时指定项目经理负责执行项目；项目经理不经手销售单。
        sale = self.post(
            'general_manager',
            'sales/',
            {
                'name': '自动装配线',
                'customer': self.customer.pk,
                'manager': self.users['general_manager'].pk,
                'equipment_quantity': equipment,
                'warranty_months': warranty,
            },
            status=201,
        )
        self.post('general_manager', f'sales/{sale["id"]}/quote/', {'amount': amount, 'reason': '双方确认方案'})
        result = self.post(
            'general_manager',
            f'sales/{sale["id"]}/sign/',
            {
                'date': TODAY,
                'manager': self.users['manager'].pk,
                'members': [self.users['member'].pk],
                'milestones': [{'title': '合同款', 'amount': amount, 'due_date': TODAY}],
            },
        )
        return Project.objects.get(pk=result['project'])

    def purchase(self, project, qty='5.000', price='100.00', *, approve=True, over_bom_reason=None):
        payload = {
            'project': project.pk,
            'supplier': self.supplier.pk,
            'due_date': TODAY,
            'lines': [{'item': self.item.pk, 'quantity': qty, 'unit_price': price}],
        }
        # 超出项目 BOM 缺口的手工采购须写明原因（SYS-01），用到超量采购的用例显式传入。
        if over_bom_reason:
            payload['over_bom_reason'] = over_bom_reason
        data = self.post('purchaser', 'purchases/', payload, status=201)
        purchase = PurchaseOrder.objects.get(pk=data['id'])
        self.post('purchaser', f'purchases/{purchase.pk}/submit/')
        if approve:
            self.post('manager', f'purchases/{purchase.pk}/approve/')
        purchase.refresh_from_db()
        return purchase


class ConcurrencyHelpers:
    """真实 PostgreSQL 多会话用例（TransactionTestCase）的公共辅助，与 BusinessFixtures 一起使用。"""

    def together(self, requests):
        """[(角色, 路径, 数据)] 每项一个线程和会话，同时起跑 POST，返回 [(状态码, 数据)]；线程内重新读取用户。"""
        barrier = Barrier(len(requests))

        def perform(spec):
            role, url, data = spec
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=self.users[role].pk))
                barrier.wait(timeout=10)
                response = client.post(
                    '/api/business/' + url, data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
                )
                return response.status_code, response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            return list(pool.map(perform, requests))

    def wait_for_lock(self, pid):
        """等到数据库会话 pid 进入锁等待，8 秒内未等到即失败。"""
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute('SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s', [pid])
                if cursor.fetchone() == ('Lock',):
                    return
            time.sleep(0.02)
        self.fail('并发会话未进入预期的数据库锁等待。')


class CommercialChainTests(BusinessFixtures, TestCase):
    def test_project_finance_summary_totals_without_per_entry_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        project = self.active_project()
        receivable = Entry.objects.get(project=project, kind='receivable')
        self.post('finance', f'entries/{receivable.pk}/pay/', {'amount': '4000', 'date': TODAY, 'reason': '首款'})
        self.purchase(project, over_bom_reason='备件')
        url = f'/api/business/projects/{project.pk}/finance-summary/'

        def summary():
            with CaptureQueriesContext(connection) as queries:
                response = self.clients['manager'].get(url)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data, len(queries.captured_queries)

        data, before = summary()
        self.assertEqual(
            {key: data['receivable'][key] for key in ('total', 'settled', 'outstanding', 'refund', 'count')},
            {'total': '10000.00', 'settled': '4000.00', 'outstanding': '6000.00', 'refund': '0.00', 'count': 1},
        )
        self.assertEqual(
            (data['payable']['total'], data['payable']['outstanding'], data['payable']['count']),
            ('500.00', '500.00', 1),
        )
        # 多一张采购应付不多查：已收付和到货来源随款项一次带出。
        self.purchase(project, over_bom_reason='备件')
        data, after = summary()
        self.assertEqual((data['payable']['total'], data['payable']['count']), ('1000.00', 2))
        self.assertEqual(after, before)

    def test_unsettled_filter_keeps_refunds_and_uses_actual_net_payments(self):
        project = self.active_project()
        entry = Entry.objects.create(
            project=project, title='筛选测试合同款', kind='receivable', amount='100', due_date=TODAY
        )
        url = '/api/business/entries/'
        query = {'search': '筛选测试合同款', 'unsettled': 'true'}
        self.assertEqual(self.clients['finance'].get(url, query).data['count'], 1)
        Payment.objects.create(entry=entry, amount='100', date=TODAY, reason='筛选测试付款')
        self.assertEqual(self.clients['finance'].get(url, query).data['count'], 0)
        entry.credit_amount = Decimal('20')
        entry.save()
        result = self.clients['finance'].get(url, query)
        self.assertEqual(result.data['count'], 1)
        self.assertEqual(Decimal(result.data['results'][0]['balance']), Decimal('-20'))
        self.assertEqual(self.clients['member'].get(url, query).status_code, 403)

    def setUp(self):
        self.setup_business()

    def test_purchase_contract_preview_uses_source_values_and_blocks_sensitive_roles(self):
        purchase = self.purchase(self.active_project(), approve=False)
        path = f'/api/business/purchases/{purchase.pk}/contract-preview/'
        for role in ['admin', 'manager', 'purchaser', 'finance']:
            response = self.clients[role].get(path)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data['draft'])
            self.assertEqual(response.data['total'], '500.00')
            self.assertEqual(response.data['lines'][0]['code'], self.item.code)
            self.assertEqual(response.data['supplier']['name'], self.supplier.name)
        for role in ['warehouse', 'member', 'sales_manager']:
            self.assertEqual(self.clients[role].get(path).status_code, 403)
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.assertFalse(self.clients['purchaser'].get(path).data['draft'])
        self.post('purchaser', f'purchases/{purchase.pk}/cancel-remainder/', {'reason': '取消未收货'})
        response = self.clients['purchaser'].get(path)
        self.assertEqual(response.data['status'], 'cancelled')
        self.assertEqual(response.data['cancelled_amount'], '500.00')

    def test_fractional_purchase_price_through_contract_receipts_and_settlement(self):
        project = self.active_project()
        payload = {
            'project': project.pk,
            'supplier': self.supplier.pk,
            'due_date': TODAY,
            'lines': [{'item': self.item.pk, 'quantity': '5', 'unit_price': '3.5240001'}],
        }
        self.post('purchaser', 'purchases/', payload, status=400)
        self.assertFalse(PurchaseOrder.objects.exists())
        order = self.purchase(project, qty='5', price='3.524')
        line = order.lines.get()
        self.assertEqual(line.unit_price, Decimal('3.524'))
        path = f'/api/business/purchases/{order.pk}/'
        self.assertEqual(self.clients['purchaser'].get(path).data['lines'][0]['unit_price'], '3.524')
        contract = self.clients['purchaser'].get(path + 'contract-preview/').data
        self.assertEqual(contract['lines'][0]['unit_price'], '3.524')
        self.assertEqual(contract['total'], '17.62')
        entry = Entry.objects.get(purchase=order)
        self.assertEqual(entry.amount, Decimal('17.62'))
        for qty in ('1', '1', '3'):
            self.post(
                'warehouse',
                f'purchases/{order.pk}/receive/',
                {'lines': [{'line': line.pk, 'quantity': qty}], 'reason': '分批到货'},
            )
        self.assertEqual(Stock.objects.get(item=self.item).value, entry.amount)
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '17.62', 'date': TODAY, 'reason': '已核对', **self.reconciliation_data(entry)},
        )
        self.assertEqual(Decimal(self.clients['finance'].get(f'/api/business/entries/{entry.pk}/').data['balance']), 0)

    def test_quote_contract_bom_purchase_receipt_and_settlement(self):
        project = self.active_project()
        self.assertEqual(project.contract_amount, Decimal('10000.00'))
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '5.000'}]},
        )
        bom = BOMLine.objects.get(project=project)
        demand = self.clients['purchaser'].get(f'/api/business/projects/{project.pk}/demand/').data
        self.assertEqual(Decimal(demand['lines'][0]['shortage']), Decimal('5'))
        result = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'from_demand': True,
                'lines': [{'item': self.item.pk, 'bom_line': bom.pk, 'quantity': '5', 'unit_price': '100'}],
            },
            status=201,
        )
        purchase = PurchaseOrder.objects.get(pk=result['id'])
        self.post('purchaser', f'purchases/{purchase.pk}/submit/')
        approve_key = str(uuid.uuid4())
        self.post('manager', f'purchases/{purchase.pk}/approve/', key=approve_key)
        self.post('manager', f'purchases/{purchase.pk}/approve/', key=approve_key)
        self.assertEqual(Entry.objects.filter(purchase=purchase).count(), 1)
        line = purchase.lines.get()
        receipt_key = str(uuid.uuid4())
        payload = {'lines': [{'line': line.pk, 'quantity': '2'}], 'reason': '第一批到货'}
        self.post('warehouse', f'purchases/{purchase.pk}/receive/', payload, key=receipt_key)
        self.post('warehouse', f'purchases/{purchase.pk}/receive/', payload, key=receipt_key)
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': line.pk, 'quantity': '3'}], 'reason': '第二批到货'},
        )
        stock = Stock.objects.get(item=self.item)
        self.assertEqual((stock.quantity, stock.value), (Decimal('5'), Decimal('500')))
        self.assertEqual(StockMove.objects.count(), 2)
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'received')
        payable = Entry.objects.get(purchase=purchase)
        receivable = Entry.objects.get(project=project, kind='receivable')
        for entry in (payable, receivable):
            self.post(
                'finance',
                f'entries/{entry.pk}/pay/',
                {
                    'amount': str(entry.amount),
                    'date': TODAY,
                    'reason': '银行已确认',
                    **(self.reconciliation_data(entry) if entry.purchase_id else {}),
                },
            )
            response = self.clients['finance'].get(f'/api/business/entries/{entry.pk}/')
            self.assertEqual(Decimal(response.data['balance']), 0)
        self.assertEqual(Payment.objects.count(), 2)
        cost = self.clients['finance'].get(f'/api/business/projects/{project.pk}/cost/').data
        self.assertEqual(cost['total'], '0.00', '库存尚未领用，采购付款不能重复算为项目成本')

    def test_masterdata_creation_and_edit_generate_codes_without_privilege_fields(self):
        item_id = self.post('purchaser', 'items/', {'name': '气缸', 'unit': '件'}, status=201)['id']
        self.assertEqual(Item.objects.get(pk=item_id).code, 'MAT000001')
        response = self.clients['purchaser'].patch(
            f'/api/business/items/{item_id}/',
            {'is_active': False},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.post('member', 'items/', {'name': '非法新建'}, status=403)
        self.post('purchaser', 'items/', {'name': '非法字段', 'created_by': 1}, status=400)

    def test_manual_item_codes_reserve_automatic_numbers_and_cannot_be_edited(self):
        manual = self.post('purchaser', 'items/', {'name': '企业物料', 'code': ' MAT000001 '}, status=201)
        self.post('purchaser', 'items/', {'name': '重复', 'code': 'MAT000001'}, status=400)
        auto = self.post('purchaser', 'items/', {'name': '自动编码'}, status=201)
        self.assertEqual(Item.objects.get(pk=auto['id']).code, 'MAT000002')
        obj = Item.objects.get(pk=manual['id'])
        obj.soft_delete(self.users['purchaser'])
        self.post('purchaser', 'items/', {'name': '已删除编码仍占用', 'code': 'MAT000001'}, status=400)
        response = self.clients['purchaser'].patch(
            f'/api/business/items/{auto["id"]}/',
            {'code': 'CHANGED'},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Item.objects.get(pk=auto['id']).code, 'MAT000002')

    def test_contract_node_mismatch_rolls_back_and_same_key_can_retry(self):
        project = SalesOrder.objects.create(
            code='P0',
            name='测试',
            customer=self.customer,
            manager=self.users['manager'],
            status='quoted',
            quote_amount=100,
        )
        key = str(uuid.uuid4())
        self.post(
            'general_manager',
            f'sales/{project.pk}/sign/',
            {'date': TODAY, 'milestones': [{'title': '首款', 'amount': '99', 'due_date': TODAY}]},
            key=key,
            status=400,
        )
        self.assertFalse(Entry.objects.exists())
        self.assertFalse(ActionReceipt.objects.filter(key=key).exists())
        project.refresh_from_db()
        self.assertEqual(project.status, 'quoted')
        self.post(
            'general_manager',
            f'sales/{project.pk}/sign/',
            {'date': TODAY, 'milestones': [{'title': '首款', 'amount': '100', 'due_date': TODAY}]},
            key=key,
        )

    def test_numeric_inputs_reject_nan_precision_negative_and_overflow(self):
        project = self.active_project()
        for value in ['NaN', 'Infinity', '-1', '1.0000001', '10000000000000000', True]:
            with self.subTest(value=value):
                self.post(
                    'purchaser',
                    'purchases/',
                    {
                        'project': project.pk,
                        'supplier': self.supplier.pk,
                        'due_date': TODAY,
                        'lines': [{'item': self.item.pk, 'quantity': '1', 'unit_price': value}],
                    },
                    status=400,
                )
        self.assertFalse(PurchaseOrder.objects.exists())
        self.assertEqual(CodeRule.objects.get(key='purchase').counter, 0)

    def test_roles_scope_and_sensitive_fields(self):
        project = self.active_project()
        purchase = self.purchase(project)
        unrelated = Project.objects.create(
            code='HIDDEN', name='无关项目', customer=self.customer, manager=self.users['manager']
        )
        response = self.clients['member'].get('/api/business/projects/')
        self.assertEqual([row['id'] for row in response.data['results']], [project.pk])
        self.assertNotIn('contract_amount', response.data['results'][0])
        self.assertEqual(self.clients['member'].get(f'/api/business/projects/{unrelated.pk}/').status_code, 404)
        self.assertEqual(self.clients['member'].get(f'/api/business/projects/{unrelated.pk}/demand/').status_code, 404)
        self.assertEqual(self.clients['warehouse'].get('/api/business/entries/').status_code, 403)
        warehouse = self.clients['warehouse'].get(f'/api/business/purchases/{purchase.pk}/').data
        self.assertNotIn('unit_price', warehouse['lines'][0])
        self.post('purchaser', f'purchases/{purchase.pk}/approve/', status=403)
        self.post('manager', f'purchases/{purchase.pk}/receive/', {'reason': '越权', 'lines': []}, status=403)

    def test_partial_receipt_cancellation_and_overpaid_refund(self):
        project = self.active_project()
        purchase = self.purchase(project)
        entry = Entry.objects.get(purchase=purchase)
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '500', 'date': TODAY, 'reason': '预付', **self.reconciliation_data(entry, prepayment=True)},
        )
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'lines': [{'line': purchase.lines.get().pk, 'quantity': '2'}], 'reason': '到货两件'},
        )
        self.post('purchaser', f'purchases/{purchase.pk}/cancel-remainder/', {'reason': '供应商无法提供剩余三件'})
        entry.refresh_from_db()
        self.assertEqual(entry.amount, Decimal('500'))
        self.assertEqual(entry.credit_amount, Decimal('300'))
        self.assertEqual(self.clients['finance'].get(f'/api/business/entries/{entry.pk}/').data['balance'], '-300.00')
        self.post(
            'finance', f'entries/{entry.pk}/refund/', {'amount': '301', 'date': TODAY, 'reason': '超额'}, status=409
        )
        self.post(
            'finance',
            f'entries/{entry.pk}/refund/',
            {'amount': '300', 'date': TODAY, 'reason': '退款到账', **self.reconciliation_data(entry)},
        )
        self.assertEqual(Decimal(self.clients['finance'].get(f'/api/business/entries/{entry.pk}/').data['balance']), 0)
        self.assertEqual(Stock.objects.get().quantity, Decimal('2'))

    def test_receipts_preserve_fractional_cent_total(self):
        project = self.active_project()
        purchase = self.purchase(project, qty='0.003', price='3.33')
        line = purchase.lines.get()
        for _ in range(3):
            self.post(
                'warehouse',
                f'purchases/{purchase.pk}/receive/',
                {'lines': [{'line': line.pk, 'quantity': '0.001'}], 'reason': '分批称量'},
            )
        self.assertEqual(Entry.objects.get(purchase=purchase).amount, Decimal('0.01'))
        self.assertEqual(Stock.objects.get().value, Decimal('0.01'))
        self.assertEqual(sum(StockMove.objects.values_list('value', flat=True)), Decimal('0.01'))

    def test_receipt_overflow_and_foreign_line_are_atomic(self):
        project = self.active_project()
        first = self.purchase(project)
        second = self.purchase(project)
        self.post(
            'warehouse',
            f'purchases/{first.pk}/receive/',
            {'reason': '错误单行', 'lines': [{'line': second.lines.get().pk, 'quantity': '1'}]},
            status=400,
        )
        self.post(
            'warehouse',
            f'purchases/{first.pk}/receive/',
            {'reason': '超收', 'lines': [{'line': first.lines.get().pk, 'quantity': '6'}]},
            status=409,
        )
        self.assertFalse(Stock.objects.exists())
        self.assertFalse(StockMove.objects.exists())

    def test_bom_revision_cannot_erase_ordered_quantity_or_use_stale_version(self):
        project = self.active_project()
        stale = self.clients['manager'].get(f'/api/business/projects/{project.pk}/demand/').data['revision']
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '5'}]},
        )
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': stale, 'lines': [{'item': self.item.pk, 'quantity': '6', 'change_note': '旧预览'}]},
            status=409,
        )
        self.purchase(project)
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {
                'expected_revision': self.bom_version(project.pk),
                'lines': [{'item': self.item.pk, 'quantity': '4', 'change_note': '减少'}],
            },
            status=409,
        )
        self.assertEqual(BOMLine.objects.get().quantity, Decimal('5'))

    def test_bom_requires_valid_version_without_partial_writes(self):
        project = self.active_project()
        payload = {'lines': [{'item': self.item.pk, 'quantity': '5'}]}
        self.post('manager', f'projects/{project.pk}/revise-bom/', payload, status=400)
        for version in [None, '', 123, 'invalid']:
            key = str(uuid.uuid4())
            self.post(
                'manager',
                f'projects/{project.pk}/revise-bom/',
                {**payload, 'expected_revision': version},
                key=key,
                status=400,
            )
            self.assertFalse(ActionReceipt.objects.filter(key=key).exists())
        self.assertFalse(BOMLine.objects.exists())
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {**payload, 'expected_revision': self.bom_version(project.pk)},
        )
        self.assertEqual(BOMLine.objects.get().quantity, Decimal('5'))

    def test_pay_reversal_expense_cancel_and_refund_keep_history(self):
        project = self.active_project()
        expense_id = self.post(
            'finance',
            'entries/expense/',
            {'project': project.pk, 'title': '安装交通费', 'amount': '100', 'due_date': TODAY},
            status=201,
        )['id']
        payment_id = self.post(
            'finance', f'entries/{expense_id}/pay/', {'amount': '100', 'date': TODAY, 'reason': '已付'}
        )['id']
        reverse_id = self.post('finance', f'payments/{payment_id}/reverse/', {'date': TODAY, 'reason': '付款录错'})[
            'id'
        ]
        history = self.clients['finance'].get('/api/business/payments/', {'entry': expense_id})
        self.assertEqual(history.status_code, 200)
        records = {row['id']: row for row in history.data['results']}
        self.assertEqual(records[payment_id]['reversed_by'], reverse_id)
        self.assertIsNone(records[reverse_id]['reversed_by'])
        self.assertEqual(records[reverse_id]['reversal_of'], payment_id)
        self.assertEqual(records[payment_id]['amount'], '100.00')
        self.post('finance', f'payments/{payment_id}/reverse/', {'date': TODAY, 'reason': '不能再冲'}, status=409)
        self.assertEqual(Payment.objects.count(), 2)
        self.post('finance', f'entries/{expense_id}/pay/', {'amount': '100', 'date': TODAY, 'reason': '重新登记'})
        self.post('finance', f'entries/{expense_id}/cancel-expense/', {'reason': '交通取消并退款'})
        self.post(
            'finance',
            f'entries/{expense_id}/refund/',
            {'amount': '100', 'date': TODAY, 'reason': '退回银行', **self.reconciliation_data(expense_id)},
        )
        self.assertEqual(
            self.clients['finance'].get(f'/api/business/projects/{project.pk}/cost/').data['expenses'], '0.00'
        )
        self.assertEqual(Payment.objects.count(), 4)

    def test_expense_paid_on_the_spot_records_payment_in_one_step(self):
        from apps.business.services.finance import balance

        project = self.active_project()
        base = {'project': project.pk, 'title': '现场打车', 'amount': '86', 'due_date': TODAY}
        expense_id = self.post('finance', 'entries/expense/', {**base, 'paid': True, 'method': 'cash'}, status=201)[
            'id'
        ]
        entry = Entry.objects.get(pk=expense_id)
        payment = Payment.objects.get(entry=entry)
        self.assertEqual((payment.amount, payment.method, payment.reason), (entry.amount, 'cash', '费用当场支付'))
        self.assertEqual(str(payment.date), str(TODAY))
        self.assertEqual(balance(entry), 0)
        self.assertEqual(
            AuditLog.objects.get(operation='expense.create', resource=f'entry:{expense_id}').detail, {'paid': True}
        )
        self.assertTrue(AuditLog.objects.filter(operation='entry.pay', resource=f'entry:{expense_id}').exists())
        count = (Entry.objects.count(), Payment.objects.count())
        future = (timezone.localdate() + timedelta(days=1)).isoformat()
        for bad in [
            {'paid': True},
            {'paid': True, 'method': 'cheque'},
            {'paid': True, 'method': 'cash', 'due_date': future},
            {'paid': 'yes', 'method': 'cash'},
            {'method': 'cash'},
        ]:
            self.post('finance', 'entries/expense/', {**base, **bad}, status=400)
        self.assertEqual((Entry.objects.count(), Payment.objects.count()), count)
        # 未勾选时仍只建费用，付款照旧另行登记。
        unpaid = self.post('finance', 'entries/expense/', {**base, 'due_date': future}, status=201)['id']
        self.assertFalse(Payment.objects.filter(entry_id=unpaid).exists())

    def test_refund_must_be_reversed_before_original_payment(self):
        from apps.business.services.finance import balance, paid

        project = self.active_project()
        purchase = self.purchase(project)
        entry = Entry.objects.get(purchase=purchase)
        payment = self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '500', 'date': TODAY, 'reason': '预付款', **self.reconciliation_data(entry, prepayment=True)},
        )['id']
        self.post('purchaser', f'purchases/{purchase.pk}/cancel-remainder/', {'reason': '订单取消'})
        refund = self.post(
            'finance',
            f'entries/{entry.pk}/refund/',
            {'amount': '500', 'date': TODAY, 'reason': '已退款', **self.reconciliation_data(entry)},
        )['id']
        count = ActionReceipt.objects.count()
        self.post('finance', f'payments/{payment}/reverse/', {'date': TODAY, 'reason': '顺序错误'}, status=409)
        self.assertEqual(ActionReceipt.objects.count(), count)
        self.assertEqual(Payment.objects.filter(entry=entry).count(), 2)
        entry.refresh_from_db()
        self.assertEqual((paid(entry), balance(entry)), (Decimal('0'), Decimal('0')))
        key = str(uuid.uuid4())
        for _ in range(2):
            self.post('finance', f'payments/{refund}/reverse/', {'date': TODAY, 'reason': '退款录错'}, key=key)
        self.assertEqual(Payment.objects.filter(entry=entry).count(), 3)
        self.assertEqual(balance(entry), Decimal('-500'))
        self.post('finance', f'payments/{payment}/reverse/', {'date': TODAY, 'reason': '付款录错'})
        self.assertEqual(Payment.objects.filter(entry=entry).count(), 4)
        self.assertEqual((paid(entry), balance(entry)), (Decimal('0'), Decimal('0')))
        self.assertEqual(Payment.objects.get(pk=payment).amount, Decimal('500'))
        self.assertEqual(Payment.objects.get(pk=refund).amount, Decimal('-500'))

    def test_missing_idempotency_key_rejected_before_any_write(self):
        response = self.clients['manager'].post('/api/business/projects/', {'name': '未提供标识'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Project.objects.exists())

    def test_duplicate_operation_with_changed_payload_conflicts(self):
        key = str(uuid.uuid4())
        self.post('purchaser', 'items/', {'name': '原物料'}, key=key, status=201)
        self.post('purchaser', 'items/', {'name': '不同物料'}, key=key, status=409)
        self.assertEqual(Item.objects.count(), 2)

    def test_non_object_json_returns_validation_error_without_writes(self):
        for url in ('projects/', 'purchases/', 'stocks/issue/', 'entries/expense/'):
            for body in ([], [1], 'not-an-object'):
                with self.subTest(url=url, body=body):
                    response = self.clients['admin'].post(
                        '/api/business/' + url, body, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
                    )
                    self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Project.objects.exists())
        self.assertFalse(ActionReceipt.objects.exists())

    def test_successful_action_replay_rechecks_current_role(self):
        project = self.active_project()
        purchase = self.purchase(project, approve=False)
        key = str(uuid.uuid4())
        self.post('manager', f'purchases/{purchase.pk}/approve/', key=key)
        User.objects.filter(pk=self.users['manager'].pk).update(role='member')
        self.post('manager', f'purchases/{purchase.pk}/approve/', key=key, status=403)
        self.assertEqual(Entry.objects.filter(purchase=purchase).count(), 1)
