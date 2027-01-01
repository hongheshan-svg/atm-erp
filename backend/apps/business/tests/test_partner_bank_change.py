"""供应商收款账号改动须由第二个人核实后才生效。数据均为虚构。"""

from django.test import TestCase

from apps.business.models import Partner, PartnerBankChange
from apps.core.models import AuditLog

from .test_commercial_chain import SUPPLIER_DETAILS, BusinessFixtures


class PartnerBankChangeTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.partner = Partner.objects.create(
            code='BANK-S',
            name='账号测试供应商',
            kind='supplier',
            email=SUPPLIER_DETAILS['email'],
            tax_id=SUPPLIER_DETAILS['tax_id'],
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
            'purchaser',
            'partners/',
            {**SUPPLIER_DETAILS, 'name': '新供应商', 'kind': 'supplier', 'bank_account': '123'},
            status=201,
        )
        self.assertEqual(Partner.objects.get(pk=made['id']).bank_account, '123')
        self.assertEqual(PartnerBankChange.objects.count(), 0)
        self.assertEqual(self.clients['warehouse'].get('/api/business/partner-bank-changes/').status_code, 403)

    def test_changed_file_blocks_confirmation(self):
        change = self.edit(bank_account='999')['bank_change']
        Partner.objects.filter(pk=self.partner.pk).update(bank_account='000')
        self.decide('finance', change, 'confirm', status=409, note='核实过')
        self.assertTrue(AuditLog.objects.filter(operation='partner_bank_change.request').exists())

    def test_batch_confirm_and_reject_with_permissions_and_atomicity(self):
        p2 = Partner.objects.create(
            code='BANK-S2',
            name='账号测试供应商2',
            kind='supplier',
            email=SUPPLIER_DETAILS['email'],
            tax_id=SUPPLIER_DETAILS['tax_id'],
            contact='老李',
            phone='1390000',
            bank_name='',
            bank_account='',
        )
        p3 = Partner.objects.create(
            code='BANK-S3',
            name='账号测试供应商3',
            kind='supplier',
            email=SUPPLIER_DETAILS['email'],
            tax_id=SUPPLIER_DETAILS['tax_id'],
            contact='老张',
            phone='1370000',
            bank_name='',
            bank_account='',
        )
        c1 = self.edit('purchaser', bank_name='新行1', bank_account='1001')['bank_change']
        c2 = self.patch('purchaser', f'partners/{p2.pk}/', {'bank_name': '新行2', 'bank_account': '2002'})[
            'bank_change'
        ]
        c3_own = self.patch('finance', f'partners/{p3.pk}/', {'bank_name': '新行3', 'bank_account': '3003'})[
            'bank_change'
        ]

        # 非财务（含纯管理员、采购）均无权批量确认/驳回；缺少说明拦截。
        for bad_role in ('admin', 'purchaser', 'purchase_manager', 'manager'):
            self.post(
                bad_role,
                'partner-bank-changes/batch/confirm/',
                {'ids': [c1, c2], 'note': '越权批量确认'},
                status=403,
            )
            self.post(
                bad_role,
                'partner-bank-changes/batch/reject/',
                {'ids': [c1, c2], 'note': '越权批量驳回'},
                status=403,
            )
        self.post('finance', 'partner-bank-changes/batch/confirm/', {'ids': [c1, c2], 'note': ''}, status=400)
        self.post('finance', 'partner-bank-changes/batch/confirm/', {'ids': [], 'note': '空列表'}, status=400)

        # 只要勾选包含财务本人登记的改动，整批原子拒绝（403），其他记录不生效。
        self.post(
            'finance',
            'partner-bank-changes/batch/confirm/',
            {'ids': [c1, c3_own], 'note': '夹带本人登记'},
            status=403,
        )
        self.assertEqual(self.account(), '111 222')
        self.assertEqual(PartnerBankChange.objects.get(pk=c1).status, 'pending')

        # 财务批量确认别人登记的两条记录，全部原子生效并写审计。
        res = self.post(
            'finance',
            'partner-bank-changes/batch/confirm/',
            {'ids': [c1, c2], 'note': '核对历史合同与历史付款回单无误'},
        )
        self.assertEqual(res['count'], 2)
        self.assertEqual(sorted(res['ids']), sorted([c1, c2]))
        self.assertEqual((self.account(), self.partner.bank_name), ('1001', '新行1'))
        p2.refresh_from_db()
        self.assertEqual((p2.bank_account, p2.bank_name), ('2002', '新行2'))
        self.assertEqual(
            AuditLog.objects.filter(operation='partner_bank_change.confirm', detail__batch=True).count(), 2
        )

        # 重复批量确认已生效记录拦截 409。
        self.post(
            'finance',
            'partner-bank-changes/batch/confirm/',
            {'ids': [c1], 'note': '重复确认'},
            status=409,
        )

        # 批量驳回测试：采购再次提交两条改动后，财务可一键批量驳回，原账号保持不变。
        c1_b = self.edit('purchaser', bank_account='9001')['bank_change']
        c2_b = self.patch('purchaser', f'partners/{p2.pk}/', {'bank_account': '9002'})['bank_change']
        rej = self.post(
            'finance',
            'partner-bank-changes/batch/reject/',
            {'ids': [c1_b, c2_b], 'note': '批号有误请重新核对'},
        )
        self.assertEqual(rej['count'], 2)
        self.assertEqual(self.account(), '1001')
        p2.refresh_from_db()
        self.assertEqual(p2.bank_account, '2002')
        self.assertEqual(PartnerBankChange.objects.get(pk=c1_b).status, 'rejected')
        self.assertEqual(PartnerBankChange.objects.get(pk=c2_b).status, 'rejected')
