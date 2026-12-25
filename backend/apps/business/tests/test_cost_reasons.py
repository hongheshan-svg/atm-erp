from decimal import Decimal

from django.test import SimpleTestCase, TestCase

from apps.business.models import Item, PurchaseLine, PurchaseOrder, StockMove
from apps.business.services.cost_reasons import effective, recognise
from apps.core.models import AuditLog

from .test_commercial_chain import TODAY, BusinessFixtures


class RecogniseTests(SimpleTestCase):
    def test_only_explicit_wording_counts(self):
        for words, expected in {
            '客户要求增加一套夹具': 'customer',
            '甲方后期追加': 'customer',
            '客户变更，设计修改': 'customer',
            '设计变更换型号': 'design',
            '改图后补买': 'design',
            '图纸错误重做': 'design',
            '按客户要求送货': '',
            '设计确认后发货': '',
            '备件损耗': '',
            '装配时损坏，重新买': 'loss',
            '丢失补买': 'loss',
            '车间加工报废': 'loss',
            '运输损坏补买': '',
            '包装牢固，防止损坏': '',
            '': '',
        }.items():
            self.assertEqual(recognise(words), expected, words)

    def test_rework_is_design_change_unless_marked(self):
        self.assertEqual(effective('rework_stock', ''), 'design')
        self.assertEqual(effective('rework_issued', 'normal'), 'normal')
        self.assertEqual(effective('converted', ''), 'normal')


class CostReasonTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()

    def order(self, qty='5.000', price='100.00', *, line=None, approve=True, **values):
        data = self.post(
            'purchaser',
            'purchases/',
            {
                'project': self.project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'quantity': qty, 'unit_price': price, **(line or {})}],
                **values,
            },
            status=201,
        )
        if approve:
            self.post('purchaser', f'purchases/{data["id"]}/submit/')
            self.post('manager', f'purchases/{data["id"]}/approve/')
        return PurchaseOrder.objects.get(pk=data['id'])

    def receive(self, purchase, qty):
        line = purchase.lines.get()
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {'location': '主仓', 'reason': '收货', 'lines': [{'line': line.pk, 'quantity': qty}]},
        )
        return StockMove.objects.filter(purchase_line=line, kind='receipt').latest('pk').stock_id

    def issue(self, stock, qty):
        self.post(
            'warehouse',
            'stocks/issue/',
            {
                'project': self.project.pk,
                'stock': stock,
                'quantity': qty,
                'reason': '领料',
                'allow_over_bom': True,
                'over_bom_reason': '调试',
            },
        )

    def split(self):
        report = self.get('manager', f'projects/{self.project.pk}/cost-analysis/')
        rows = {row['key']: row for row in report['materials_split']['rows']}
        for field in ('actual', 'committed', 'occupied'):
            self.assertEqual(
                sum(Decimal(row[field]) for row in rows.values()), Decimal(report['rows'][0][field]), field
            )
        return rows, report['materials_split']

    def mark(self, line, value, before='', role='purchaser', status=200):
        return self.post(
            role,
            f'projects/{self.project.pk}/cost-reasons/',
            {'lines': [{'id': line.pk, 'before': before, 'cost_reason': value}]},
            status=status,
        )

    def test_material_cost_is_split_by_reason_and_always_adds_up(self):
        normal, customer = self.order('5'), self.order('3', '99.99', cost_reason='customer')
        design = self.order('2', '50', line={'cost_reason': 'design'}, cost_reason='customer')
        self.assertEqual(design.lines.get().cost_reason, 'design')
        rows, _ = self.split()
        self.assertEqual(
            [rows[k]['committed'] for k in ('normal', 'design', 'customer')], ['500.00', '100.00', '299.97']
        )
        self.receive(normal, '5')
        stock = self.receive(customer, '3')
        rows, _ = self.split()
        self.assertEqual(rows['customer']['committed'], '0.00')
        self.issue(stock, '4')
        rows, _ = self.split()
        # 领 4 个：到货 5 个正常、3 个客户新增，按 3/8 分摊。
        self.assertEqual(rows['customer']['actual'], '150.00')
        self.assertEqual(rows['design']['actual'], '0.00')

    def test_loss_in_production_is_its_own_part(self):
        self.order('5')
        lost = self.order('2', '50', cost_reason='loss')
        rows, split = self.split()
        self.assertEqual((rows['normal']['committed'], rows['loss']['committed']), ('500.00', '100.00'))
        self.assertEqual([row['label'] for row in split['rows']], ['采购物料', '设计更改', '客户更改', '生产丢失/损坏'])
        stock = self.receive(lost, '2')
        self.issue(stock, '2')
        rows, _ = self.split()
        self.assertEqual((rows['loss']['actual'], rows['normal']['actual']), ('100.00', '0.00'))

    def test_stock_beyond_project_receipts_is_normal_cost(self):
        self.receive(self.order('2', cost_reason='customer'), '2')
        other = self.project
        self.project = self.active_project()
        stock = self.receive(self.order('6'), '6')
        self.project = other
        self.issue(stock, '8')
        rows, _ = self.split()
        self.assertEqual((rows['customer']['actual'], rows['normal']['actual']), ('200.00', '600.00'))

    def test_wording_is_recognised_but_an_explicit_choice_wins(self):
        self.assertEqual(self.order(note='客户新增一台设备', approve=False).lines.get().cost_reason, 'customer')
        self.assertEqual(self.order(line={'remark': '设计变更补买'}, approve=False).lines.get().cost_reason, 'design')
        chosen = self.order(note='客户新增一台设备', cost_reason='normal', approve=False)
        self.assertEqual(chosen.lines.get().cost_reason, 'normal')
        self.post(
            'purchaser',
            'purchases/',
            {
                'project': self.project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'cost_reason': 'other',
                'lines': [{'item': self.item.pk, 'quantity': '1', 'unit_price': '1'}],
            },
            status=400,
        )

    def test_order_note_does_not_classify_every_line_of_a_longer_order(self):
        extra = [Item.objects.create(code=f'X{n}', name=f'零件{n}') for n in range(2)]
        lines = [{'item': item.pk, 'quantity': '1', 'unit_price': '10'} for item in (self.item, *extra)]
        lines[1]['remark'] = '设计变更补买'
        data = self.post(
            'purchaser',
            'purchases/',
            {
                'project': self.project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'note': '客户新增一台设备',
                'lines': lines,
            },
            status=201,
        )
        saved = PurchaseLine.objects.filter(purchase=data['id']).order_by('pk')
        self.assertEqual([line.cost_reason for line in saved], ['', 'design', ''])
        form = self.get('purchaser', f'projects/{self.project.pk}/cost-reasons/')
        self.assertEqual(
            {row['id']: row['cost_reason'] for row in form['lines']}, {saved[0].pk: 'customer', saved[2].pk: 'customer'}
        )

    def test_received_orders_are_reclassified_without_touching_money(self):
        purchase = self.order(note='按图采购')
        self.issue(self.receive(purchase, '5'), '5')
        line = purchase.lines.get()
        before = PurchaseLine.objects.filter(pk=line.pk).values('quantity', 'unit_price', 'received_quantity').get()
        self.assertEqual(self.split()[1]['unmarked'], 1)
        self.assertEqual(self.mark(line, 'design')['count'], 1)
        rows, split = self.split()
        self.assertEqual((rows['design']['actual'], rows['normal']['actual'], split['unmarked']), ('500.00', '0.00', 0))
        self.assertEqual(
            PurchaseLine.objects.filter(pk=line.pk).values('quantity', 'unit_price', 'received_quantity').get(), before
        )
        log = AuditLog.objects.get(operation='purchase.cost_reason')
        self.assertEqual(log.detail['lines'], [{'line': line.pk, 'before_reason': '', 'after_reason': 'design'}])
        history = self.get('purchaser', f'purchases/{purchase.pk}/handling-history/')['results']
        self.assertIn('purchase.cost_reason', [row['operation'] for row in history])
        self.mark(line, 'customer', status=409)
        self.mark(line, 'design', before='design', status=400)
        for role in ('warehouse', 'finance', 'member'):
            self.mark(line, 'customer', before='design', role=role, status=403)

    def test_lines_of_other_projects_are_refused(self):
        line = self.order(approve=False).lines.get()
        self.project = self.active_project()
        self.mark(line, 'design', status=409)
        line.refresh_from_db()
        self.assertEqual(line.cost_reason, '')

    def test_earlier_orders_are_suggested_for_confirmation(self):
        found, plain = self.order(note='客户追加'), self.order()
        PurchaseLine.objects.update(cost_reason='')
        self.assertEqual(self.split()[1]['suggested'], 1)
        path = f'projects/{self.project.pk}/cost-reasons/'
        form = self.get('purchaser', path)
        self.assertEqual(
            [(row['id'], row['cost_reason'], row['suggested']) for row in form['lines']],
            [(found.lines.get().pk, 'customer', True)],
        )
        self.assertNotIn('price', str(form))
        one = self.get('purchaser', path, {'purchase': plain.pk})['lines']
        self.assertEqual([(row['cost_reason'], row['suggested']) for row in one], [('normal', False)])
        self.get('warehouse', path, status=403)

    def test_draft_edit_keeps_or_changes_the_reason(self):
        purchase = self.order(cost_reason='customer', approve=False)
        line = purchase.lines.get()

        def edit(**values):
            purchase.refresh_from_db()
            row = {'id': line.pk, 'quantity': '5', 'unit_price': '100', 'due_date': TODAY, **values}
            self.post(
                'purchaser',
                f'purchases/{purchase.pk}/edit/',
                {
                    'expected_updated_at': purchase.updated_at.isoformat(),
                    'due_date': TODAY,
                    'reason': '核对',
                    'lines': [row],
                },
            )
            line.refresh_from_db()
            return line.cost_reason

        self.assertEqual(edit(remark='加急'), 'customer')
        self.assertEqual(edit(cost_reason='design'), 'design')


class ChosenInBOMTests(SimpleTestCase):
    def test_reason_chosen_in_bom_wins_over_words_in_the_note(self):
        for note, expected in {
            '设计更改：客户要求新增安全门': 'design',
            '客户更改': 'customer',
            '生产丢失/损坏：装配时摔坏': 'loss',
            '新增用料': '',
            '其他：整体延期': '',
        }.items():
            self.assertEqual(recognise(note), expected, note)
