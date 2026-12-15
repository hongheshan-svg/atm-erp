"""Permission flags and sensitive projections stay scoped without per-row membership queries."""

from contextlib import ExitStack
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.business.models import (
    BOMLine,
    Document,
    Item,
    Project,
    PurchaseLine,
    PurchaseOrder,
    SalesOrder,
    Stock,
    StockMove,
    Task,
)

from .test_commercial_chain import BusinessFixtures


def counted_queries(run, *writers, sql=None):
    """运行 run()，返回 (写入辅助函数之外的查询数, 总查询数)；传入列表 sql 时追加本次全部 SQL。

    writers 是要扣除的逐行写入入口（如 'apps.business.services.supply.save'，或 (类, '方法名')）：
    每行落库、校验和审计本来就随行数增长，扣掉后剩下的读取查询不应随行数增长。
    """
    inside, depth = [0], [0]

    def wrap(original):
        def counted(*args, **kwargs):
            depth[0] += 1
            start = len(connection.queries_log)
            try:
                return original(*args, **kwargs)
            finally:
                depth[0] -= 1
                if not depth[0]:
                    inside[0] += len(connection.queries_log) - start

        return counted

    with ExitStack() as stack:
        for writer in writers:
            if isinstance(writer, str):
                module, name = writer.rsplit('.', 1)
                owner = __import__(module, fromlist=[name])
            else:
                owner, name = writer
            stack.enter_context(mock.patch.object(owner, name, wrap(getattr(owner, name))))
        connection.queries_log.clear()
        with CaptureQueriesContext(connection) as captured:
            run()
    assert len(captured) < connection.queries_log.maxlen, '查询日志已满，计数不可靠'
    if sql is not None:
        sql.extend(query['sql'] for query in captured.captured_queries)
    return len(captured) - inside[0], len(captured)


class PermissionQueryTests(BusinessFixtures, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.projects = Project.objects.bulk_create(
            [
                Project(
                    code=f'QUERY{i}',
                    name=f'查询测试{i}',
                    customer=cls.customer,
                    manager=cls.users['admin'],
                    status='active',
                )
                for i in range(200)
            ]
        )
        Project.members.through.objects.bulk_create(
            [
                Project.members.through(project_id=project.pk, user_id=cls.users[role].pk)
                for project in cls.projects
                for role in ('manager', 'mechanical_engineer', 'production_manager')
            ]
        )
        cls.outside = Project.objects.create(
            code='OUTSIDE', name='未参与项目', customer=cls.customer, manager=cls.users['admin'], status='active'
        )

    def setUp(self):
        self.setup_business()

    def assert_bounded(self, resource, role='manager', flag=None):
        counts = []
        for size in (20, 200):
            with CaptureQueriesContext(connection) as queries:
                response = self.clients[role].get(f'/api/business/{resource}/', {'page_size': size})
            self.assertEqual(response.status_code, 200, response.data)
            rows = response.data['results']
            self.assertEqual(len(rows), size)
            self.assertEqual(response.data['count'], 200)
            if flag:
                self.assertTrue(all(row[flag] for row in rows))
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1], f'{resource} 20/200行查询数: {counts}')

    def test_project_membership_and_money_are_bounded(self):
        self.assert_bounded('projects', flag='can_manage')
        self.assert_bounded('projects', 'production_manager', 'can_manage_production')

    def test_bom_membership_is_bounded(self):
        BOMLine.objects.bulk_create(
            [BOMLine(project=p, item=self.item, quantity=1) for p in [*self.projects, self.outside]]
        )
        self.assert_bounded('bom', 'mechanical_engineer', 'can_edit_bom')

    def test_document_membership_is_bounded(self):
        Document.objects.bulk_create(
            [
                Document(
                    project=p,
                    category='other',
                    file='protected/query.txt',
                    original_name='query.txt',
                    size=1,
                    sha256='0' * 64,
                    created_by=self.users['admin'],
                )
                for p in [*self.projects, self.outside]
            ]
        )
        self.assert_bounded('documents', flag='can_remove')

    def test_sales_money_scope_is_bounded(self):
        def create(projects, prefix):
            SalesOrder.objects.bulk_create(
                [
                    SalesOrder(
                        code=f'{prefix}{p.pk}',
                        name='查询销售',
                        customer=self.customer,
                        manager=self.users['admin'],
                        project=p,
                        status='signed',
                        quote_amount=100,
                        contract_amount=100,
                    )
                    for p in projects
                ]
            )

        create([*self.projects, self.outside], 'SQ')
        counts = []
        inside = {p.pk for p in self.projects}
        for size in (20, 200):
            with CaptureQueriesContext(connection) as queries:
                response = self.clients['manager'].get('/api/business/sales/', {'page_size': size})
            self.assertEqual(len(response.data['results']), size)
            counts.append(len(queries))
            # 项目经理只看到负责或参与项目关联的销售单，金额随项目范围可见；其他项目的销售单不出现在列表中。
            self.assertEqual(response.data['count'], len(inside))
            for row in response.data['results']:
                self.assertIn(row['project'], inside)
                self.assertTrue(row['amounts_visible'])
                self.assertIn('contract_amount', row)
        self.assertEqual(counts[0], counts[1], f'sales 20/200行查询数: {counts}')
        response = self.clients['manager'].get(f'/api/business/sales/{self.outside.sale.pk}/')
        self.assertEqual(response.status_code, 404)
        outside = self.clients['general_manager'].get(f'/api/business/sales/{self.outside.sale.pk}/').data
        self.assertEqual((outside['amounts_visible'], 'contract_amount' in outside), (True, True))

        exports = []
        for extra in range(2):
            with CaptureQueriesContext(connection) as queries:
                response = self.clients['manager'].get('/api/business/sales/export/', {'file_format': 'csv'})
            self.assertEqual(response.status_code, 200)
            exports.append(len(queries))
            more = [
                Project(code=f'MORE{extra}-{i}', name='追加', customer=self.customer, manager=self.users['admin'])
                for i in range(30)
            ]
            create(Project.objects.bulk_create(more), f'SM{extra}-')
        self.assertEqual(exports[0], exports[1], f'sales 导出查询数: {exports}')

    def test_purchase_membership_and_prices_are_bounded(self):
        purchases = PurchaseOrder.objects.bulk_create(
            [
                PurchaseOrder(code=f'PQ{i}', project=p, supplier=self.supplier, due_date=timezone.localdate())
                for i, p in enumerate([*self.projects, self.outside])
            ]
        )
        PurchaseLine.objects.bulk_create(
            [PurchaseLine(purchase=p, item=self.item, quantity=1, unit_price=1) for p in purchases]
        )
        self.assert_bounded('purchases', flag='can_manage')

    def test_stock_last_receipt_date_is_bounded(self):
        items = Item.objects.bulk_create([Item(code=f'QS{i}', name=f'库存查询{i}') for i in range(200)])
        stocks = Stock.objects.bulk_create([Stock(item=item, quantity=2, value=2) for item in items])
        today = timezone.localdate()
        StockMove.objects.bulk_create(
            [
                StockMove(stock=stock, kind='receipt', quantity=1, value=1, received_date=today, reason='入库')
                for stock in stocks
                for _ in range(2)
            ]
        )
        self.assert_bounded('stocks', 'warehouse')
        rows = self.clients['warehouse'].get('/api/business/stocks/', {'page_size': 5}).data['results']
        self.assertTrue(all(row['last_received_date'] == today.isoformat() for row in rows))

    def test_purchase_detail_receipts_are_bounded(self):
        counts = []
        today = timezone.localdate()
        for size in (2, 40):
            items = Item.objects.bulk_create([Item(code=f'QD{size}-{i}', name='明细查询') for i in range(size)])
            order = PurchaseOrder.objects.create(
                code=f'PD{size}', project=self.projects[0], supplier=self.supplier, due_date=today, status='partial'
            )
            lines = PurchaseLine.objects.bulk_create(
                [PurchaseLine(purchase=order, item=item, quantity=3, unit_price=1) for item in items]
            )
            stocks = Stock.objects.bulk_create([Stock(item=item, quantity=2, value=2) for item in items])
            StockMove.objects.bulk_create(
                [
                    StockMove(
                        stock=stock,
                        purchase_line=line,
                        kind='receipt',
                        quantity=1,
                        value=1,
                        received_date=today,
                        reason='r',
                    )
                    for line, stock in zip(lines, stocks, strict=True)
                    for _ in range(2)
                ]
            )
            with CaptureQueriesContext(connection) as queries:
                response = self.clients['warehouse'].get(f'/api/business/purchases/{order.pk}/')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(all(len(line['receipts']) == 2 for line in response.data['lines']))
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1], f'采购详情 2/40 行查询数: {counts}')

    def test_task_membership_is_bounded(self):
        Task.objects.bulk_create(
            [
                Task(project=p, kind='assembly', title='装配任务', assignee=self.users['member'])
                for p in [*self.projects, self.outside]
            ]
        )
        self.assert_bounded('tasks', 'production_manager', 'can_manage')
