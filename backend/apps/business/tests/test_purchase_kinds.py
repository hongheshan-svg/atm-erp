"""采购分工：标准采购员和非标采购员各下各的单、各对各的账，互相看不到对方的单据和价格。"""

import importlib
import re
import uuid
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    AgentSuggestion,
    BOMLine,
    Entry,
    InboxFolder,
    Inquiry,
    Invoice,
    Item,
    MailMessage,
    Partner,
    PriceAgreement,
    PurchaseOrder,
    Stock,
    StockMove,
    SupplierStatement,
)
from apps.business.services import buy_kinds, exceptions_radar, workbench
from apps.core.models import Company

from .agent_fixtures import AgentFixtures
from .test_commercial_chain import freeze_today

MONTHLY = 'reconciliations/supplier-monthly/'
HIDDEN = '机密加工厂'
ODD = '7351.37'


class PurchaseKindFixtures(AgentFixtures):
    def setUp(self):
        self.enterContext(freeze_today())
        Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})
        self.setup_business()
        self.project = self.active_project()
        self.plate = Item.objects.create(code='JG-1', name='安装板', part_type='custom', drawing_number='A01-01')
        self.month = str(self.today())[:7]

    def buy(self, role, *items, supplier=None, price='100', project=None, status=201, **extra):
        data = {
            'project': (project or self.project).pk,
            'supplier': (supplier or self.supplier).pk,
            'due_date': str(self.today()),
            'lines': [{'item': item.pk, 'quantity': '2', 'unit_price': price} for item in items],
            **extra,
        }
        return self.post(role, 'purchases/', data, status=status)

    def received(self, role, item, **extra):
        order = PurchaseOrder.objects.get(pk=self.buy(role, item, **extra)['id'])
        self.post(role, f'purchases/{order.pk}/submit/')
        self.post('manager', f'purchases/{order.pk}/approve/', {'reason': '批准'})
        lines = [{'line': order.lines.get().pk, 'quantity': '2'}]
        self.post('warehouse', f'purchases/{order.pk}/receive/', {'lines': lines})
        return order

    def supplier_rows(self, role):
        return self.get(role, MONTHLY, {'month': self.month})['rows']

    def reconcile(self, role, status=200, review=True):
        rows = [row for row in self.supplier_rows(role) if row['supplier'] == self.supplier.pk]
        data = {
            'supplier': self.supplier.pk,
            'month': self.month,
            'kind': rows[0]['kind'],
            'expected_snapshot': rows[0]['check_hash'],
            'reason': '供应商次月开票',
        }
        res = self.post(role, MONTHLY + 'check/', data, status=status)
        if status == 200 and role != 'purchase_manager' and review:
            return self.post(
                'purchase_manager',
                MONTHLY + 'review/',
                {
                    'review_token': res['review_token'],
                    'supplier': self.supplier.pk,
                    'month': self.month,
                    'kind': rows[0]['kind'],
                    'expected_snapshot': rows[0]['check_hash'],
                    'reason': '采购经理复核通过',
                },
            )
        return res


class PurchaseKindTests(PurchaseKindFixtures, TestCase):
    def test_item_kind_rule_is_the_same_in_python_and_in_the_database(self):
        for part, category, drawing, kind in (
            ('standard', '12', 'X', 'standard'),
            ('custom', '21', '', 'custom'),
            ('', '12', '', 'custom'),
            ('', '21', 'X', 'standard'),
            ('', '', 'X', 'custom'),
            ('', '', '', 'standard'),
        ):
            item = Item.objects.create(
                code=str(uuid.uuid4())[:20],
                name='料',
                part_type=part,
                product_category=category,
                drawing_number=drawing,
            )
            row = Item.objects.annotate(found=buy_kinds.item_kind_expression()).get(pk=item.pk)
            self.assertEqual((buy_kinds.item_kind(item), row.found), (kind, kind))

    def test_one_order_holds_one_kind_and_a_mixed_one_is_split(self):
        made = self.buy('purchase_manager', self.item, self.plate)
        orders = PurchaseOrder.objects.order_by('pk')
        self.assertEqual([order.kind for order in orders], ['standard', 'custom'])
        self.assertEqual([row['id'] for row in made['split']], [order.pk for order in orders])
        self.assertNotIn('split', self.buy('standard_purchaser', self.item, over_bom_reason='测试'))
        line = orders[1].lines.get()
        data = {
            'supplier': self.supplier.pk,
            'due_date': str(self.today()),
            'lines': [
                {'id': line.pk, 'item': self.plate.pk, 'quantity': '2', 'unit_price': '1'},
                {'item': self.item.pk, 'quantity': '1', 'unit_price': '1'},
            ],
        }
        response = self.clients['purchase_manager'].post(
            f'/api/business/purchases/{orders[1].pk}/edit/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(orders[1].lines.count(), 1)

    def test_a_buyer_orders_only_his_kind(self):
        refused = self.buy('standard_purchaser', self.plate, status=403)
        self.assertIn('由非标采购员下单', str(refused))
        self.buy('custom_purchaser', self.item, self.plate, status=403)
        self.assertFalse(PurchaseOrder.objects.exists())
        self.buy('custom_purchaser', self.plate)
        order = PurchaseOrder.objects.get()
        for role, status in (('standard_purchaser', 404), ('custom_purchaser', 200), ('purchase_manager', 200)):
            self.get(role, f'purchases/{order.pk}/', status=status)
        self.post('standard_purchaser', f'purchases/{order.pk}/submit/', status=404)
        self.post('custom_purchaser', f'purchases/{order.pk}/submit/')

    def test_who_is_limited(self):
        def person(*names):
            return User.objects.create_user(
                username='who-' + '-'.join(names), role=names[0], additional_roles=list(names[1:])
            )

        for names, kind in (
            (('standard_purchaser',), 'standard'),
            (('custom_purchaser', 'warehouse'), 'custom'),
            (('standard_purchaser', 'custom_purchaser'), None),
            (('standard_purchaser', 'purchase_manager'), None),
            (('custom_purchaser', 'finance'), None),
            (('warehouse', 'manager'), None),
        ):
            self.assertEqual(buy_kinds.limited(person(*names)), kind, names)
        # 兼项目经理的，自己项目里两类都能看，但只能办自己那一类。
        both = person('standard_purchaser', 'manager')
        order = PurchaseOrder.objects.get(pk=self.buy('custom_purchaser', self.plate)['id'])
        self.assertFalse(buy_kinds.sees(both, order))
        type(self.project).objects.filter(pk=self.project.pk).update(manager=both)
        self.assertTrue(buy_kinds.sees(both, order))
        self.assertIn(order, buy_kinds.scope(both, PurchaseOrder.objects.all()))
        self.assertTrue(buy_kinds.Viewer(both).sees('custom', self.project.pk))

    def test_new_accounts_choose_a_kind_and_old_ones_keep_both(self):
        def save(method, url, roles):
            data = {'username': 'new-buyer', 'password': 'Buyer-2026-x', 'roles': roles}
            return getattr(self.clients['admin'], method)(
                url, data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
            )

        self.assertEqual(save('post', '/api/auth/users/', ['purchaser']).status_code, 400)
        self.assertEqual(save('post', '/api/auth/users/', ['custom_purchaser']).status_code, 201)
        old = f'/api/auth/users/{self.users["purchaser"].pk}/'
        change = {'roles': ['purchaser', 'warehouse']}
        response = self.clients['admin'].patch(old, change, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200)
        self.received('custom_purchaser', self.plate)
        self.received('standard_purchaser', self.item)
        self.assertEqual({row['kind'] for row in self.supplier_rows('purchaser')}, {'standard', 'custom'})

    def test_each_buyer_reconciles_his_own_amount_and_gets_his_own_invoices(self):
        standard = self.received('standard_purchaser', self.item)
        custom = self.received('custom_purchaser', self.plate, price='150')
        for role, kind, amount in (
            ('standard_purchaser', 'standard', '200.00'),
            ('custom_purchaser', 'custom', '300.00'),
        ):
            (row,) = self.supplier_rows(role)
            self.assertEqual((row['kind'], row['received']), (kind, amount))
            detail = self.get(role, MONTHLY, {'month': self.month, 'supplier': self.supplier.pk})
            self.assertEqual((detail['kind'], detail['totals']['received']), (kind, amount))
        self.assertEqual(len(self.supplier_rows('finance')), 2)
        self.get('standard_purchaser', MONTHLY, {'month': self.month, 'supplier': self.supplier.pk, 'kind': 'custom'}, status=403)  # fmt: skip
        self.reconcile('standard_purchaser')
        states = {row['kind']: bool(row['checked_by']) for row in self.supplier_rows('finance')} if 'checked_by' in self.supplier_rows('finance')[0] else None  # fmt: skip
        self.assertIn(states, (None, {'standard': True, 'custom': False}))
        self.assertEqual(list(SupplierStatement.objects.values_list('kind', flat=True)), ['standard'])
        self.reconcile('custom_purchaser')
        for number, amount, order in (('FP-S', '200.00', standard), ('FP-C', '300.00', custom)):
            data = {'direction': 'input', 'invoice_date': str(self.today()), 'invoice_number': number}
            self.post('finance', 'invoices/', {**data, 'amount': amount, 'partner': self.supplier.pk}, status=201)
            invoice = Invoice.objects.get(invoice_number=number)
            linked = invoice.purchase_id or invoice.allocations.get().entry.purchase_id
            self.assertEqual(linked, order.pk)
        for role, number in (('standard_purchaser', 'FP-S'), ('custom_purchaser', 'FP-C')):
            rows = self.get(role, 'invoices/')['results']
            self.assertEqual([row['invoice_number'] for row in rows], [number])

    def test_inquiries_are_split_and_awarded_by_their_own_buyer(self):
        lines = [{'item': item.pk, 'quantity': '1'} for item in (self.item, self.plate)]
        data = {'project': self.project.pk, 'title': '询价', 'lines': lines}
        self.post('standard_purchaser', 'inquiries/', data, status=403)
        made = self.post('purchaser', 'inquiries/', data, status=201)
        self.assertEqual(len(made['split']), 2)
        for role, kind in (('standard_purchaser', 'standard'), ('custom_purchaser', 'custom')):
            self.assertEqual([row['kind'] for row in self.get(role, 'inquiries/')], [kind])
        other = Inquiry.objects.get(kind='custom')
        self.get('standard_purchaser', f'inquiries/{other.pk}/', status=403)
        self.post('standard_purchaser', f'inquiries/{other.pk}/cancel/', {'reason': '不要'}, status=403)

    def test_assistant_gives_each_buyer_his_own_work(self):
        self.enable(role='standard_purchaser')
        User.objects.filter(role='purchaser').update(is_active=False)
        for item in (self.item, self.plate):
            Item.objects.filter(pk=item.pk).update(lead_days=10)
            self.shortage(self.project, item=item)
            self.agreement(item=item)
        self.check('standard_purchaser')
        rows = {row.buy_kind: row for row in AgentSuggestion.objects.filter(kind='order_shortage')}
        self.assertEqual({kind: row.owner.role for kind, row in rows.items()},
                         {'standard': 'standard_purchaser', 'custom': 'custom_purchaser'})  # fmt: skip
        for role in ('standard_purchaser', 'custom_purchaser'):
            shown = [row for row in self.mine(role)['items'] if row['kind'] == 'order_shortage']
            self.assertEqual([row['id'] for row in shown], [rows[role.partition('_')[0]].pk])
        url = f'agents/suggestions/{rows["custom"].pk}/confirm/'
        self.post('standard_purchaser', url, {'digest': rows['custom'].digest}, status=404)
        self.post('custom_purchaser', url, {'digest': rows['custom'].digest})
        self.assertEqual(PurchaseOrder.objects.get().kind, 'custom')

    def test_admin_is_told_when_nobody_buys_one_kind(self):
        self.enable(role='standard_purchaser')
        User.objects.filter(role__in=['custom_purchaser', 'purchaser', 'purchase_manager']).update(is_active=False)
        self.assertIn('没有在职的非标采购员', str(self.mine('admin')['alerts']))

    def test_messages_to_buyers_are_counted_by_kind(self):
        groups = buy_kinds.audiences([user.pk for user in self.users.values()])
        self.assertEqual(groups['standard'], [self.users['standard_purchaser'].pk])
        self.assertEqual(groups['custom'], [self.users['custom_purchaser'].pk])
        self.assertIn(self.users['finance'].pk, groups[None])

    def test_backfill_puts_history_into_one_kind(self):
        old = {}
        for name, items in (('S', [self.item]), ('C', [self.plate]), ('MIX', [self.item, self.plate])):
            order = self.order(self.project, code=f'PO-{name}', item=items[0], price='10', status='received')
            for item in items[1:]:
                order.lines.create(item=item, quantity=5, unit_price=Decimal('99'))
            old[name] = order
        PurchaseOrder.objects.update(kind='standard')
        statement = SupplierStatement.objects.create(supplier=self.supplier, month=self.month)
        folder = InboxFolder.objects.create(name='报价', flow='quote', roles=['purchaser'])
        migration = importlib.import_module('apps.business.migrations.0082_fill_purchase_kinds')
        with connection.cursor() as cursor:
            for sql in migration.Migration.operations[0].sql:
                cursor.execute(sql)
        kinds = {name: PurchaseOrder.objects.get(pk=order.pk).kind for name, order in old.items()}
        self.assertEqual(kinds, {'S': 'standard', 'C': 'custom', 'MIX': 'custom'})
        statement.refresh_from_db()
        self.assertEqual(statement.kind, '')
        folder.refresh_from_db()
        self.assertEqual(folder.roles, ['purchaser', 'standard_purchaser', 'custom_purchaser'])


class PurchaseKindSweepTests(PurchaseKindFixtures, TestCase):
    """逐个调用全部读取接口：另一类的单号、供应商和价格一处都不能出现。"""

    # 往来单位档案两类采购员共用，供应商名称在这里能看到。
    SHARED = re.compile(r'/partners/|/search/')

    def setUp(self):
        super().setUp()
        self.hidden = Partner.objects.create(code='HID', name=HIDDEN, kind='supplier', email='hid@example.com')
        for item in (self.item, self.plate):
            Item.objects.filter(pk=item.pk).update(safety_stock=50, lead_days=10)
            BOMLine.objects.create(project=self.project, item=item, quantity=9, required_date=self.today(), assembly_unit='U1')  # fmt: skip
            self.agreement(price=ODD if item == self.plate else '55', item=item, supplier=self.hidden if item == self.plate else None)  # fmt: skip
        self.enable(role='purchaser')
        self.order_seen = self.received('standard_purchaser', self.item)
        self.order_hidden = self.received(
            'custom_purchaser', self.plate, supplier=self.hidden, price=ODD, code='SECRET-PO', note='机密说明'
        )
        self.waiting = PurchaseOrder.objects.get(
            pk=self.buy('custom_purchaser', self.plate, supplier=self.hidden, price=ODD, code='SECRET-W')['id']
        )
        PurchaseOrder.objects.filter(pk=self.waiting.pk).update(status='approved', due_date=self.today(-9))
        self.waiting.lines.update(due_date=self.today(-9))
        self.buy('custom_purchaser', self.plate, supplier=self.hidden, price=ODD, code='SECRET-D')
        self.inquiry = Inquiry.objects.get(
            pk=self.post(
                'custom_purchaser',
                'inquiries/',
                {'project': self.project.pk, 'title': '机密询价', 'lines': [{'item': self.plate.pk, 'quantity': '1'}]},
                status=201,
            )['id']
        )
        data = {'direction': 'input', 'invoice_date': str(self.today()), 'invoice_number': 'SECRET-FP'}
        self.post(
            'finance',
            'invoices/',
            {**data, 'amount': '100', 'partner': self.hidden.pk, 'purchase': self.order_hidden.pk},
            status=201,
        )
        MailMessage.objects.create(number='<m1>', received_at='2026-01-01T00:00Z', sender='hid@example.com', partner=self.hidden, subject='SECRET-MAIL')  # fmt: skip
        self.check('purchaser')
        self.markers = [HIDDEN, 'SECRET', '机密', ODD, '14702.74']

    def leaks(self, text):
        return [marker for marker in self.markers if marker in text]

    def paths(self):
        found = []

        def walk(patterns, prefix):
            for entry in patterns:
                if isinstance(entry, URLResolver):
                    walk(entry.url_patterns, prefix + str(entry.pattern))
                elif isinstance(entry, URLPattern):
                    found.append(prefix + str(entry.pattern))

        walk(get_resolver().url_patterns, '/')
        return found

    def urls(self):
        ids = {
            row.pk
            for row in (
                self.order_seen, self.order_hidden, self.waiting, self.inquiry, self.project, self.plate, self.hidden,
                Stock.objects.get(item=self.plate), StockMove.objects.filter(stock__item=self.plate).first(),
                BOMLine.objects.get(item=self.plate), PriceAgreement.objects.get(item=self.plate),
                Invoice.objects.get(invoice_number='SECRET-FP'), self.order_hidden.lines.get(),
            )
        }  # fmt: skip
        ids |= set(Entry.objects.values_list('pk', flat=True))
        for pattern in self.paths():
            path = re.sub(r'\(\?P<format>.*', '', pattern).replace('^', '').replace('$', '').replace('\\', '')
            if 'media' in path or 'format' in pattern:
                continue
            slots = re.findall(r'\(\?P<\w+>[^)]*\)|<[^>]+>', path)
            if not slots:
                yield path
            elif len(slots) == 1:
                yield from (path.replace(slots[0], str(pk)) for pk in sorted(ids))

    def sweep(self, role):
        """返回能读的接口，以及出现了对方内容的接口（路径里的编号换成 #）。"""
        params = {'supplier': self.hidden.pk, 'project': self.project.pk, 'item': self.plate.pk, 'month': self.month}
        params |= {'resource': f'purchaseorder:{self.order_hidden.pk}', 'q': 'SECRET', 'category': 'purchases'}
        client = APIClient()
        client.force_authenticate(self.users[role])
        answered, found = set(), {}
        for url in self.urls():
            if self.SHARED.search(url):
                continue
            for query in ({}, params, {'file_format': 'csv'} if 'export' in url else {'project': self.project.pk}):
                try:
                    response = client.get(url, query)
                except TypeError as error:
                    # 只能提交的地址和列表共用一个视图，没有读取方法。
                    self.assertIn('argument', str(error), url)
                    continue
                if response.status_code != 200:
                    continue
                name = re.sub(r'\d+', '#', url)
                answered.add(name)
                body = b''.join(response.streaming_content) if response.streaming else response.content
                if marks := self.leaks(body.decode('utf-8-sig', 'replace').replace('"query":"SECRET"', '')):
                    found[name] = (url, query, marks)
        return answered, found

    def test_nothing_of_the_other_kind_is_returned_anywhere(self):
        answered, found = self.sweep('standard_purchaser')
        self.assertGreater(len(answered), 60)
        self.assertEqual(found, {})
        # 同样的扫描换成非标采购员必须查得到，说明扫描本身有效。
        _, found = self.sweep('custom_purchaser')
        self.assertGreater(len(found), 15)

    def test_quantities_stay_visible(self):
        text = str(self.get('standard_purchaser', f'projects/{self.project.pk}/demand/'))
        self.assertIn('JG-1', text)
        (row,) = [row for row in self.get('standard_purchaser', 'stocks/')['results'] if row['item'] == self.plate.pk]
        self.assertEqual(Decimal(row['quantity']), 2)
        self.assertNotIn('value', row)
        (row,) = self.get('standard_purchaser', 'material-tracking/', {'search': 'JG-1'})['results']
        self.assertEqual(Decimal(row['received']), 2)
        self.assertEqual((row['purchase_codes'], row['suppliers'], row['unit_prices'], row['amount']), ('', '', '', ''))
        self.assertIn('value', self.get('custom_purchaser', 'stocks/', {'item': self.plate.pk})['results'][0])
        # 查得到物料，看不到价格。
        self.get('standard_purchaser', f'items/{self.plate.pk}/price-history/', status=403)
        self.get('custom_purchaser', f'items/{self.plate.pk}/price-history/')
        found = self.get('standard_purchaser', 'search/', {'q': 'SECRET-PO'})['groups']
        self.assertEqual(found, [])

    def test_background_reads_are_scoped_too(self):
        user = self.users['standard_purchaser']
        self.assertEqual(self.leaks(str(exceptions_radar.radar(user))), [])
        self.assertTrue(self.leaks(str(exceptions_radar.radar(self.users['custom_purchaser']))))
        self.assertEqual([row['shortage_lines'] for row in workbench.shortage_projects(user)], [1])
