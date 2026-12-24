from django.test import TestCase

from apps.business.models import Delivery, Partner, SalesOrder
from apps.core.models import AuditLog

from .test_commercial_chain import TODAY, BusinessFixtures

ADDRESS = {
    'receiver_company': '星辰新能源二厂',
    'receiver_name': '李工',
    'receiver_phone': '13900000000',
    'receiver_address': '苏州市虚构路 8 号 3 号门',
}


class DeliveryNoteTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        customer = Partner.objects.get(pk=self.project.customer_id)
        customer.contact, customer.phone, customer.address = '王经理', '0512-1', '客户档案地址'
        customer.tax_id, customer.bank_account = 'TAX-SECRET', 'BANK-SECRET'
        customer.save()
        self.customer_name = customer.name
        self.sale = SalesOrder.objects.get(project=self.project)
        self.sale.contract_number, self.sale.manager = 'HT-2026-08', self.users['sales_manager']
        self.sale.save()
        self.delivery = self.batch('JF-1', material_requirements=[{'item': self.item.pk, 'quantity': '2.000'}])

    def batch(self, code, project=None, **values):
        return Delivery.objects.create(
            code=code, project=project or self.project, quantity=1, shipped_date=TODAY, **values
        )

    def note(self, role='warehouse', delivery=None, **extra):
        return self.get(role, f'delivery-notes/{(delivery or self.delivery).pk}/', **extra)

    def change(self, role='warehouse', status=200, version=None, **values):
        data = {**ADDRESS, 'expected_updated_at': version or self.note('admin')['updated_at'], **values}
        return self.post(role, f'delivery-notes/{self.delivery.pk}/', data, status=status)

    def test_note_carries_customer_and_order_without_money(self):
        note = self.note()
        self.assertEqual(
            (note['customer_name'], note['sale_code'], note['contract_number'], note['project_code']),
            (self.customer_name, self.sale.code, 'HT-2026-08', self.project.code),
        )
        self.assertEqual(note['receiver']['source'], 'customer')
        self.assertEqual(
            (note['receiver']['receiver_name'], note['receiver']['receiver_address']), ('王经理', '客户档案地址')
        )
        self.assertEqual(
            [(line['item_code'], line['quantity']) for line in note['materials']], [(self.item.code, '2.000')]
        )
        for hidden in ('SECRET', 'amount', 'price', 'tax_id'):
            self.assertNotIn(hidden, str(note))

    def test_receiver_is_edited_on_the_note_and_reused_by_the_next_batch(self):
        for role in ('warehouse', 'sales_manager', 'manager'):
            self.change(role, receiver_name=f'收货人 {role}')
            self.assertEqual(self.note()['receiver']['receiver_name'], f'收货人 {role}')
        self.assertEqual(self.note()['receiver']['source'], 'saved')
        self.assertEqual(Partner.objects.get(pk=self.project.customer_id).address, '客户档案地址')
        log = AuditLog.objects.filter(operation='delivery.receiver').latest('pk').detail
        self.assertEqual(
            (log['before']['receiver_name'], log['after']['receiver_name']), ('收货人 sales_manager', '收货人 manager')
        )
        following = self.note(delivery=self.batch('JF-2'))
        self.assertEqual(
            (following['receiver']['source'], following['receiver']['receiver_address']),
            ('previous', ADDRESS['receiver_address']),
        )
        self.assertFalse(following['confirmed'])

    def test_invalid_stale_and_cancelled_changes_are_refused(self):
        version = self.note()['updated_at']
        self.change(status=400, receiver_address=' ')
        self.change(status=400, receiver_name='长' * 81)
        self.change(status=400, shipped_date=TODAY)
        self.change(version=version)
        self.change(version=version, status=409)
        type(self.project).objects.filter(pk=self.project.pk).update(status='cancelled')
        self.assertFalse(self.note()['can_edit'])
        self.change(status=409)

    def test_roles_only_reach_their_own_notes(self):
        for role in ('finance', 'purchaser', 'member'):
            self.get(role, 'delivery-notes/', status=403)
            self.change(role, status=403)
        type(self.sale).objects.filter(pk=self.sale.pk).update(manager=self.users['admin'])
        self.assertEqual(self.get('sales_manager', 'delivery-notes/')['count'], 0)
        self.note('sales_manager', status=404)
        self.change('sales_manager', status=404)

    def test_list_is_searched_by_contract_customer_and_receiver(self):
        self.change()
        for word in ('HT-2026', self.customer_name, '二厂', self.project.code, 'JF-1'):
            [row] = self.get('warehouse', 'delivery-notes/', {'search': word})['results']
            self.assertEqual((row['code'], row['confirmed']), ('JF-1', True))
        self.assertEqual(self.get('warehouse', 'delivery-notes/', {'search': '没有这个'})['count'], 0)
