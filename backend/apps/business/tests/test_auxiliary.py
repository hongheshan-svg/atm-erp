import csv
import io
from datetime import date, timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.business.models import AuxiliaryPurchase, Entry, StockMove
from apps.business.services import auxiliary, finance
from apps.core.models import Company

from .test_commercial_chain import BusinessFixtures

PATH = 'auxiliary-purchases/'
MARCH, APRIL = date(2026, 3, 10), date(2026, 4, 10)


class DivideTests(SimpleTestCase):
    def test_shares_always_add_up_to_the_cent(self):
        weights = {1: Decimal('1'), 2: Decimal('1'), 3: Decimal('1')}
        shares = auxiliary._divide(Decimal('100.00'), weights)
        self.assertEqual(sorted(shares.values()), [Decimal('33.33'), Decimal('33.33'), Decimal('33.34')])
        self.assertEqual(sum(auxiliary._divide(Decimal('0.01'), weights).values()), Decimal('0.01'))
        self.assertEqual(auxiliary._divide(Decimal('5.00'), {}), {})


class AuxiliaryTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.first, self.second = self.active_project(), self.active_project()
        self.stock = self.opening()

    def opening(self):
        self.post(
            'admin',
            'stocks/opening/',
            {'item': self.item.pk, 'location': '主仓', 'quantity': '1000', 'unit_cost': '10', 'reason': '期初'},
        )
        from apps.business.models import Stock

        return Stock.objects.get(item=self.item)

    def use(self, project, value, when, kind='issue'):
        return StockMove.objects.create(
            stock=self.stock,
            project=project,
            kind=kind,
            quantity=-Decimal(value) / 10,
            value=-Decimal(value),
            received_date=when,
            reason='领料',
            created_by=self.users['warehouse'],
        )

    def buy(self, amount, when, role='purchaser', status=201, **values):
        return self.post(role, PATH, {'date': str(when), 'name': '扎带', 'amount': amount, **values}, status=status)

    def share(self, project):
        return finance.cost(project)['auxiliary']

    def test_month_is_shared_by_material_cost_and_joins_project_cost(self):
        self.use(self.first, '300', MARCH)
        self.use(self.second, '100', MARCH)
        self.use(self.second, '500', APRIL)
        self.buy('80.00', MARCH)
        self.assertEqual((self.share(self.first), self.share(self.second)), ('60.00', '20.00'))
        cost = finance.cost(self.first)
        self.assertEqual((cost['materials'], cost['total']), ('300.00', '360.00'))
        # 只计成本：不产生应付、费用。
        self.assertFalse(Entry.objects.filter(kind__in=['payable', 'expense']).exists())

        report = self.get('manager', f'projects/{self.first.pk}/cost-analysis/')
        self.assertEqual(report['rows'][0]['actual'], '360.00')
        parts = {row['key']: row['actual'] for row in report['materials_split']['rows']}
        self.assertEqual((parts['auxiliary'], parts['normal']), ('60.00', '300.00'))
        source = self.get('manager', f'projects/{self.first.pk}/cost-sources/?category=auxiliary')
        self.assertEqual(source['results'][0]['amount'], '60.00')
        self.assertIn('75.0%', source['results'][0]['description'])

    def test_late_moves_and_returns_change_the_shares(self):
        self.use(self.first, '100', MARCH)
        self.buy('50.00', MARCH)
        self.assertEqual(self.share(self.first), '50.00')
        self.use(self.second, '100', MARCH)
        self.assertEqual(self.share(self.first), '25.00')
        self.use(self.second, '-100', MARCH, kind='return')
        self.assertEqual((self.share(self.first), self.share(self.second)), ('50.00', '0.00'))

    def test_month_without_usage_stays_unallocated(self):
        self.use(self.first, '100', MARCH)
        self.buy('30.00', APRIL)
        self.assertEqual(self.share(self.first), '0.00')
        data = self.get('purchaser', PATH + 'allocation/?year=2026')
        self.assertEqual((data['total'], data['unallocated']), ('30.00', '30.00'))
        self.assertEqual(data['months'][0]['month'], '2026-04')

    def test_cancel_keeps_the_record_and_removes_the_share(self):
        self.use(self.first, '100', MARCH)
        ids = [self.buy('30.00', MARCH)['id'], self.buy('20.00', MARCH)['id']]
        self.post('warehouse', PATH + 'cancel/', {'ids': ids, 'reason': '传错'}, status=403)
        self.assertEqual(self.post('purchaser', PATH + 'cancel/', {'ids': ids, 'reason': '传错'})['amount'], '50.00')
        self.assertEqual(self.share(self.first), '0.00')
        self.post('purchaser', PATH + 'cancel/', {'ids': ids, 'reason': '传错'}, status=409)
        self.assertEqual(self.get('purchaser', PATH + '?year=2026')['count'], 0)
        self.assertEqual(self.get('purchaser', PATH + '?year=2026&include_cancelled=true')['count'], 2)

    def test_roles_dates_and_locked_months(self):
        self.buy('10.00', MARCH, role='warehouse', status=403)
        self.buy('10.00', timezone.localdate() + timedelta(days=1), status=400)
        self.buy('0', MARCH, status=400)
        self.assertEqual(self.clients['member'].get('/api/business/' + PATH).status_code, 403)
        Company.objects.update_or_create(pk=1, defaults={'locked_through': date(2026, 3, 31)})
        self.buy('10.00', MARCH, status=409)
        self.buy('10.00', APRIL)

    def upload(self, rows):
        stream = io.StringIO()
        csv.writer(stream).writerows([auxiliary.COLUMNS, *rows])
        file = SimpleUploadedFile('fuliao.csv', stream.getvalue().encode())
        response = self.clients['purchaser'].post(f'/api/business/{PATH}import-file/', {'file': file})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_a_year_is_imported_once(self):
        rows = [
            ['2026-03-05', '尼龙扎带', '4×200', '10', '包', '80.00', '某某五金店', ''],
            ['2026-04-06', '螺纹胶', '243', '', '', '35.50', '', '装配'],
        ]
        preview = self.upload(rows)
        self.assertTrue(preview['can_import'], preview['errors'])
        done = self.post('purchaser', PATH + 'import-confirm/', {'token': preview['token']})
        self.assertEqual(done['count'], 2)
        self.assertEqual(AuxiliaryPurchase.objects.get(name='螺纹胶').amount, Decimal('35.50'))
        # 同一份再传一次：都标成疑似重复，默认不导入。
        again = self.upload(rows)
        self.assertEqual({row['kind'] for row in again['duplicate_rows']}, {'suspect'})
        self.post('purchaser', PATH + 'import-confirm/', {'token': again['token']}, status=409)
        self.assertEqual(AuxiliaryPurchase.objects.count(), 2)

    def test_export_lists_the_filtered_rows(self):
        self.buy('12.00', MARCH, name='焊丝')
        self.buy('13.00', APRIL)
        response = self.clients['finance'].get(f'/api/business/{PATH}export/?year=2026&month=3&file_format=csv')
        body = response.content.decode('utf-8-sig')
        self.assertIn('焊丝', body)
        self.assertNotIn('扎带', body)
