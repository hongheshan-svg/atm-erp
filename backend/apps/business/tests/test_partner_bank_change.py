"""供应商收款账号改动须由第二个人核实后才生效。数据均为虚构。"""

from django.test import TestCase

from apps.business.models import Partner, PartnerBankChange
from apps.core.models import AuditLog

from .test_commercial_chain import BusinessFixtures


class PartnerBankChangeTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.partner = Partner.objects.create(
            code='BANK-S',
            name='账号测试供应商',
            kind='supplier',
            contact='老王',
            phone='1380000',
            bank_name='甲行',
            bank_account='111 222',
        )

    def edit(self, role='purchaser', status=200, **data):
        return self.patch(role, f'partners/{self.partner.pk}/', data, status=status)

    def patch(self, role, url, data, status=200):
        import uuid

        response = self.clients[role].patch(
            f'/api/business/{url}', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def account(self):
        self.partner.refresh_from_db()
        return self.partner.bank_account

    def decide(self, role, pk, name, status=200, **data):
        return self.post(role, f'partner-bank-changes/{pk}/{name}/', data, status=status)

    def changes(self, role, **params):
        return self.clients[role].get('/api/business/partner-bank-changes/', params).data['results']

    def test_change_takes_effect_only_after_a_second_person_confirms(self):
        change = self.edit(bank_account='999', address='新地址', bank_name='乙行')['bank_change']
        self.assertEqual((self.account(), self.partner.address), ('111 222', '新地址'))
        shown = self.clients['finance'].get(f'/api/business/partners/{self.partner.pk}/').data
        self.assertEqual((shown['bank_account'], shown['bank_change_pending']), ('111 222', True))
        self.assertFalse(self.changes('purchaser')[0]['can_decide'])
        self.decide('purchaser', change, 'confirm', status=403, note='x')
        self.decide('finance', change, 'confirm', status=400)
        row = self.changes('finance')[0]
        self.assertEqual((row['can_decide'], row['phone'], row['phone_changed']), (True, '1380000', False))
        card = self.clients['finance'].get('/api/business/workbench/').data['partner_bank_changes']
        self.assertEqual(card['count'], 1)
        self.decide('finance', change, 'confirm', note='打 1380000 找老王核实')
        self.assertEqual((self.account(), self.partner.bank_name), ('999', '乙行'))
        self.decide('finance', change, 'reject', status=409, note='晚了')
        self.assertEqual(self.changes('finance', partner=self.partner.pk)[0]['status'], 'confirmed')

    def test_requester_cannot_confirm_even_as_finance_or_admin(self):
        for role in ('finance', 'admin'):
            change = self.edit(role, bank_account=f'8-{role}')['bank_change']
            self.decide(role, change, 'confirm', status=403, note='自己确认')
            self.decide(role, change, 'cancel')
        self.assertEqual(self.account(), '111 222')

    def test_one_pending_change_and_form_resubmission(self):
        self.assertNotIn('bank_change', self.edit(bank_account='111222', bank_name='甲行'))
        change = self.edit(bank_account='999')['bank_change']
        # 表单总是带上全部字段：没动账号的保存、同样的改动再提交，都不再登记。
        self.assertNotIn('bank_change', self.edit(bank_account='999', contact='小李'))
        self.assertNotIn('bank_change', self.edit(bank_account=self.account(), contact='小张'))
        self.edit(bank_account='777', status=409)
        self.decide('finance', change, 'cancel', status=403)
        self.decide('finance', change, 'reject', note='电话里说没改过')
        self.assertIn('bank_change', self.edit(bank_account='777'))
        self.assertEqual(self.account(), '111222')

    def test_phone_changed_together_keeps_the_old_number_and_warns(self):
        self.edit(bank_account='999', phone='1999999')
        row = self.changes('finance')[0]
        self.assertEqual((row['phone'], row['phone_changed']), ('1380000', True))

    def test_filling_an_empty_account_and_turning_a_customer_into_a_supplier(self):
        Partner.objects.filter(pk=self.partner.pk).update(bank_account='', bank_name='')
        change = self.edit(bank_account='555')['bank_change']
        self.assertEqual(self.account(), '')
        self.decide('admin', change, 'reject', status=403, note='管理员无权驳回')
        self.decide('finance', change, 'reject', note='先不填')
        # 先改成客户、改好账号再改回来，同样要核实。
        self.edit('admin', kind='customer')
        self.assertNotIn('bank_change', self.edit('admin', bank_account='666'))
        self.assertIn('bank_change', self.edit('admin', kind='both'))
        self.assertEqual(self.account(), '')

    def test_new_supplier_needs_no_confirmation_and_outsiders_see_nothing(self):
        made = self.post(
            'purchaser', 'partners/', {'name': '新供应商', 'kind': 'supplier', 'bank_account': '123'}, status=201
        )
        self.assertEqual(Partner.objects.get(pk=made['id']).bank_account, '123')
        self.assertEqual(PartnerBankChange.objects.count(), 0)
        self.assertEqual(self.clients['warehouse'].get('/api/business/partner-bank-changes/').status_code, 403)

    def test_changed_file_blocks_confirmation(self):
        change = self.edit(bank_account='999')['bank_change']
        Partner.objects.filter(pk=self.partner.pk).update(bank_account='000')
        self.decide('finance', change, 'confirm', status=409, note='核实过')
        self.assertTrue(AuditLog.objects.filter(operation='partner_bank_change.request').exists())
