"""出入库补录：领料、退料等可填过去的日期，报表、单据和反审判断都按业务日期。"""

from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from apps.business.models import IssueSlip, Stock, StockMove
from apps.business.services import transfers
from apps.core.models import AuditLog, Company

from .test_commercial_chain import freeze_today
from .test_document_reversal import ReversalFixtures


class StockBackdatingTests(ReversalFixtures, TestCase):
    def setUp(self):
        self.enterContext(freeze_today())
        super().setUp()
        self.today = timezone.localdate()
        self.opened = self.today - timedelta(days=400)
        self.past = self.today - timedelta(days=300)
        self.later = self.today - timedelta(days=200)
        self.open_stock()

    def open_stock(self, **extra):
        data = {'item': self.item.pk, 'quantity': '10', 'unit_cost': '20', 'date': str(self.opened), **extra}
        return self.post('admin', 'stocks/opening/', data)

    def issue(self, status=200, **extra):
        stock = Stock.objects.get(item=self.item, location='主仓')
        data = {'project': self.project.pk, 'lines': [{'stock': stock.pk, 'quantity': '4'}], 'date': str(self.past)}
        return self.post('warehouse', 'stocks/bom-issue/', {**data, **extra}, status=status)

    def summary(self, start, end):
        rows = self.get('warehouse', 'stock-summary/', {'start': str(start), 'end': str(end)})['rows']
        return next(row for row in rows if row['item'] == self.item.pk)

    def test_issue_is_booked_on_the_chosen_day_everywhere(self):
        result = self.issue()
        move = StockMove.objects.get(kind='issue')
        self.assertEqual(move.received_date, self.past)
        slip = self.get('warehouse', f'issue-slips/{result["slip"]}/')
        self.assertEqual(str(slip['issued_on']), str(self.past))
        day = {'date_from': str(self.past), 'date_to': str(self.past)}
        self.assertEqual(self.get('warehouse', 'issue-slips/', day)['count'], 1)
        self.assertEqual(self.get('warehouse', 'issue-slips/', {'date_from': str(self.today)})['count'], 0)
        rows = self.get('warehouse', 'moves/', day)['results']
        self.assertEqual(
            [(row['kind'], row['business_date'], row['received_date']) for row in rows],
            [('issue', str(self.past), None)],
        )
        before = self.summary(self.past - timedelta(days=1), self.past - timedelta(days=1))
        after = self.summary(self.past, self.past)
        self.assertEqual(Decimal(before['closing_quantity']), Decimal('10'))
        self.assertEqual(
            (Decimal(after['out_quantity']), Decimal(after['closing_quantity'])), (Decimal('4'), Decimal('6'))
        )
        tracked = self.get('warehouse', 'material-tracking/', {'project': self.project.pk})['results'][0]
        self.assertEqual(tracked['last_issued_date'], str(self.past))
        self.assertEqual(AuditLog.objects.get(operation='stock.issue').detail['date'], str(self.past))

    def test_single_issue_accepts_a_date_and_defaults_to_the_entry_day(self):
        stock = Stock.objects.get(item=self.item)
        data = {'project': self.project.pk, 'stock': stock.pk, 'quantity': '1'}
        self.post('warehouse', 'stocks/issue/', {**data, 'date': str(self.past)})
        self.post('warehouse', 'stocks/issue/', data)
        self.assertEqual(
            [
                str(slip['issued_on'])
                for slip in self.get('warehouse', 'issue-slips/', {'ordering': 'issued_on'})['results']
            ],
            [str(self.past), str(self.today)],
        )

    def test_future_invalid_and_locked_days_are_rejected_without_side_effects(self):
        self.issue(status=400, date=str(self.today + timedelta(days=1)))
        self.issue(status=400, date='2025/1/1')
        Company.objects.update_or_create(pk=1, defaults={'locked_through': self.past})
        self.issue(status=409)
        self.assertFalse(IssueSlip.objects.exists())
        self.assertEqual(self.stock()[0], Decimal('10'))
        self.issue(date=str(self.past + timedelta(days=1)))

    def test_returns_take_a_date_not_before_the_issue(self):
        self.issue()
        move = StockMove.objects.get(kind='issue')
        path, data = f'moves/{move.pk}/return-material/', {'quantity': '1', 'reason': '余料'}
        early = str(self.past - timedelta(days=1))
        self.assertIn('date', self.post('warehouse', path, {**data, 'date': early}, status=400))
        self.post('warehouse', path, {**data, 'date': str(self.later)})
        batch = {'project': self.project.pk, 'reason': '余料', 'lines': [{'move': move.pk, 'quantity': '1'}]}
        self.post('warehouse', 'stocks/return-batch/', {**batch, 'date': early}, status=400)
        self.post('warehouse', 'stocks/return-batch/', {**batch, 'date': str(self.later)})
        self.assertEqual(
            set(StockMove.objects.filter(kind='return').values_list('received_date', flat=True)), {self.later}
        )

    def test_purchase_return_transfer_outsourcing_and_register_take_a_date(self):
        purchase = self.purchase(self.project)
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {
                'received_date': str(self.past),
                'backfill_reason': '补录',
                'lines': [{'line': purchase.lines.get().pk, 'quantity': '2'}],
            },
        )
        receipt = StockMove.objects.get(kind='receipt')
        back = {'quantity': '1', 'reason': '不良', 'confirm_shared': True}
        path = f'moves/{receipt.pk}/return-purchase/'
        self.post('warehouse', path, {**back, 'date': str(self.past - timedelta(days=1))}, status=400)
        self.post('warehouse', path, {**back, 'date': str(self.later)})
        stock = Stock.objects.get(item=self.item)
        day = str(self.later)
        self.post(
            'warehouse',
            'stocks/transfer/',
            {'stock': stock.pk, 'quantity': '1', 'target_location': '余料仓', 'new_location': True, 'date': day},
            status=201,
        )
        outsource = {'partner': self.supplier.pk, 'quantity': '1', 'date': day}
        self.post('warehouse', 'stocks/outsource-issue/', {**outsource, 'stock': stock.pk}, status=201)
        self.post(
            'warehouse', 'stocks/outsource-return/', {**outsource, 'item': self.item.pk, 'location': '主仓'}, status=201
        )
        line = self.project.bom_lines.get()
        self.post(
            'warehouse',
            'stocks/register/',
            {
                'bom_line': line.pk,
                'location': '主仓',
                'quantity': '1',
                'unit_cost': '20',
                'reason': '清点',
                'date': day,
            },
        )
        kinds = ['purchase_return', 'transfer', 'outsource_issue', 'outsource_return', 'count']
        moves = StockMove.objects.filter(kind__in=kinds)
        self.assertEqual(moves.count(), 6)
        self.assertEqual(set(moves.values_list('received_date', flat=True)), {self.later})

    def upload(self, resource, columns, row):
        text = ','.join(label for label, _ in columns) + '\n' + ','.join(row.get(key, '') for _, key in columns)
        file = SimpleUploadedFile('rows.csv', text.encode())
        preview = self.clients['admin'].post(
            f'/api/business/{resource}/import-file/', {'file': file}, format='multipart'
        )
        self.assertTrue(preview.data['can_import'], preview.data)
        self.post('admin', f'{resource}/import-confirm/', {'token': preview.data['token']})

    def test_opening_and_issue_templates_take_an_optional_date(self):
        stock = Stock.objects.get(item=self.item)
        row = {'stock': str(stock.pk), 'quantity': '1', 'project': self.project.code}
        self.upload('moves', transfers.SCHEMAS['moves'][1], {**row, 'date': str(self.past)})
        # 以前下载的模板没有日期列，照常导入，按导入当天计。
        self.upload('moves', transfers.PREVIOUS_SCHEMAS['moves'], {**row, 'quantity': '2'})
        opening = {'item': self.item.code, 'location': '二号仓', 'quantity': '3', 'unit_cost': '5'}
        self.upload('stocks', transfers.SCHEMAS['stocks'][1], {**opening, 'date': str(self.opened)})
        self.assertEqual(
            list(StockMove.objects.order_by('pk').values_list('kind', 'received_date')),
            [('opening', self.opened), ('issue', self.past), ('issue', None), ('opening', self.opened)],
        )

    def test_backdated_slip_from_another_month_is_red_flushed(self):
        slip = self.issue()['slip']
        check = self.get('admin', f'issue-slips/{slip}/reverse-check/')
        self.assertEqual((check['mode'], check['mode_reasons']), ('red', ['单据不在本月']))
