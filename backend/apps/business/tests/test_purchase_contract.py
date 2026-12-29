import copy
import json
from unittest.mock import patch

from django.core.serializers.json import DjangoJSONEncoder
from django.test import TestCase

from apps.business.models import Document, Entry, Item, PurchaseContractVersion, PurchaseLine, PurchaseOrder, StockMove
from apps.business.services.contract_clauses import clauses
from apps.core.models import ActionReceipt, AuditLog, Company

from .test_commercial_chain import TODAY, BusinessFixtures


class PurchaseContractTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.purchase_order = self.purchase(self.project)
        self.url = f'purchases/{self.purchase_order.pk}/'
        Company.objects.create(pk=1, name='采购方', address='采购方地址', phone='123')
        self.supplier.address, self.supplier.phone = '供应商地址', '456'
        self.supplier.save()

    def preview(self, version='current', role='purchaser', status=200):
        response = self.clients[role].get('/api/business/' + self.url + 'contract-preview/', {'version': version})
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def document(self):
        return Document.objects.create(
            purchase=self.purchase_order,
            category='contract',
            original_name='签署合同.pdf',
            file='fixture',
            size=1,
            sha256='a' * 64,
        )

    def test_contract_project_code_and_buyer_are_editable_per_order(self):
        current = self.preview()
        self.assertEqual(current['project_code'], self.project.code)
        self.assertEqual((current['buyer']['contact'], current['buyer']['phone']), ('', '123'))
        data = {
            'project_code': 'HT-外部-01',
            'buyer_name': '采购方',
            'buyer_address': '分公司地址',
            'buyer_contact': '采购联系人',
            'buyer_phone': '13800000000',
        }
        self.post('purchaser', self.url + 'contract-info/', data)
        changed = self.preview()
        self.assertEqual(changed['project_code'], 'HT-外部-01')
        self.assertEqual(changed['buyer']['address'], '分公司地址')
        self.assertEqual((changed['buyer']['contact'], changed['buyer']['phone']), ('采购联系人', '13800000000'))
        self.assertEqual(changed['contact_default'], {'contact': '采购联系人', 'phone': '13800000000'})
        self.assertNotEqual(changed['snapshot_hash'], current['snapshot_hash'])
        # 与公司资料相同的项不另存，公司资料更新后合同跟随；项目和公司资料本身不变。
        self.purchase_order.refresh_from_db()
        self.assertNotIn('buyer_name', self.purchase_order.contract_info)
        self.project.refresh_from_db()
        self.assertNotEqual(self.project.code, 'HT-外部-01')
        self.assertEqual(Company.objects.get(pk=1).phone, '123')
        log = AuditLog.objects.get(operation='purchase.contract_info')
        self.assertEqual(log.detail['after']['buyer_phone'], '13800000000')
        # 留空恢复默认。
        self.post('purchaser', self.url + 'contract-info/', dict.fromkeys(data, ''))
        restored = self.preview()
        self.assertEqual((restored['project_code'], restored['buyer']['phone']), (self.project.code, '123'))

    def test_contract_number_order_date_and_supplier_contact_follow_the_original_contract(self):
        entry_title = f'采购 {self.purchase_order.code}'
        entry = Entry.objects.get(purchase=self.purchase_order)
        self.assertEqual(entry.title, entry_title)
        old = self.purchase_order.code
        url = self.url + 'contract-info/'
        self.post(
            'purchaser',
            url,
            {
                'code': ' HT-2026-018 ',
                'order_date': '2026-03-18',
                'supplier_contact': '李工',
                'supplier_phone': '13900000000',
            },
        )
        changed = self.preview()
        self.assertEqual((changed['code'], str(changed['date'])), ('HT-2026-018', '2026-03-18'))
        self.assertEqual((changed['supplier']['contact'], changed['supplier']['phone']), ('李工', '13900000000'))
        entry.refresh_from_db()
        self.assertEqual(entry.title, '采购 HT-2026-018')
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.phone, '456')
        log = AuditLog.objects.filter(operation='purchase.contract_info').first()
        self.assertEqual((log.detail['before']['code'], log.detail['after']['code']), (old, 'HT-2026-018'))
        # 补录收货：不早于原下单日期就不用再写补录原因。
        self.purchase_order.refresh_from_db()
        line = self.purchase_order.lines.get()
        receive = {'received_date': '2026-03-20', 'lines': [{'line': line.pk, 'quantity': '1'}]}
        self.post('warehouse', self.url + 'receive/', receive)
        self.post('warehouse', self.url + 'receive/', {**receive, 'received_date': '2026-03-17'}, status=400)
        # 空号、未来日期、重号、别的采购单改掉的旧号都拒绝；同号重存不报重复。
        other = self.purchase(self.project)
        other_url = f'purchases/{other.pk}/contract-info/'
        self.post('purchaser', url, {'code': 'HT-2026-018'})
        for data in (
            {'code': ''},
            {'code': 'HT-2026-018'},
            {'code': old},
            {'code': 'X' * 31},
            {'order_date': '2099-01-01'},
        ):
            self.post('purchaser', other_url, data, status=400)

    def test_changing_the_contract_number_keeps_confirmed_payment_authority(self):
        self.post(
            'warehouse',
            self.url + 'receive/',
            {'lines': [{'line': self.purchase_order.lines.get().pk, 'quantity': '1'}]},
        )
        entry = Entry.objects.get(purchase=self.purchase_order)
        created = self.post(
            'purchase_manager',
            'reconciliations/',
            {'entry': entry.pk, 'counterparty_balance': str(entry.amount), 'approved_amount': '10.00'},
            status=201,
        )
        self.post('finance', f'reconciliations/{created["id"]}/confirm/', {})
        self.post('purchaser', self.url + 'contract-info/', {'code': 'HT-1'})
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '10.00', 'date': TODAY, 'reason': '付款', 'reconciliation': created['id']},
        )

    def test_contract_info_rejects_other_roles_unknown_fields_and_cancelled_orders(self):
        url = self.url + 'contract-info/'
        for role in ('warehouse', 'finance', 'member'):
            response = self.clients[role].post('/api/business/' + url, {}, format='json', HTTP_IDEMPOTENCY_KEY=role)
            self.assertIn(response.status_code, (403, 404), role)
        self.post('purchaser', url, {'supplier_name': '改乙方'}, status=400)
        self.post('purchaser', url, {'buyer_phone': '1' * 51}, status=400)
        self.post('purchaser', self.url + 'cancel-remainder/', {'reason': '整单取消'})
        self.purchase_order.refresh_from_db()
        self.assertEqual(self.purchase_order.status, 'cancelled')
        self.post('purchaser', url, {'buyer_phone': '1'}, status=409)

    def test_archived_contract_keeps_old_buyer_and_reports_changed_buyer_name(self):
        self.post(
            'purchaser',
            self.url + 'archive-contract/',
            {
                'expected_snapshot': self.preview()['snapshot_hash'],
                'document': self.document().pk,
                'delivery_address': '收货地点',
                'confirmed': True,
            },
            status=201,
        )
        self.post('purchaser', self.url + 'contract-info/', {'buyer_phone': '999'})
        self.assertEqual(self.preview()['changes_since_archive'], [])
        self.post('purchaser', self.url + 'contract-info/', {'buyer_name': '采购方分公司'})
        self.assertEqual(self.preview()['changes_since_archive'], ['甲方名称 采购方 → 采购方分公司'])
        # 只提交一项时其余已填的项保留；已归档版本不变。
        self.assertEqual(self.preview()['buyer']['phone'], '999')
        self.assertEqual(self.preview('1')['buyer']['name'], '采购方')

    def test_current_template_contains_automation_terms_and_order_warranty(self):
        self.purchase_order.warranty_months = 24
        self.purchase_order.save()
        current = self.preview()
        self.assertEqual(current['template_version'], 2)
        self.assertEqual(set(current['clauses']), {'technical', 'quality', 'automation', 'liability'})
        self.assertIn('验收合格之日起24个月', ''.join(current['clauses']['quality']))
        for subject in ['图纸', '公差', '关键工艺', '替代型号']:
            self.assertIn(subject, ''.join(current['clauses']['technical']))
        for subject in ['节拍', '精度', '变更', '参数备份', '现场安全']:
            self.assertIn(subject, ''.join(current['clauses']['automation']))
        # Each preview gets its own clause collection, never mutating the shared template.
        current['clauses']['technical'].clear()
        self.assertTrue(clauses(12)['technical'])

    def test_legacy_snapshot_keeps_its_exact_terms_and_version(self):
        legacy = copy.deepcopy(self.preview())
        for key in ['snapshot_hash', 'archived_version', 'signed_document', 'versions']:
            legacy.pop(key, None)
        legacy['template_version'] = 1
        legacy['clauses'] = {'quality': ['已签署旧版质量条款'], 'liability': ['已签署旧版责任条款']}
        archived = PurchaseContractVersion.objects.create(
            purchase=self.purchase_order,
            version=1,
            document=self.document(),
            reason='历史归档夹具',
            snapshot=json.loads(json.dumps(legacy, cls=DjangoJSONEncoder)),
        )
        for version in ['', '1']:
            current = self.preview(version)
            self.assertEqual(current['clauses'], legacy['clauses'])
            self.assertEqual(current['template_version'], 1)
        self.assertTrue(self.preview()['clauses']['technical'])
        archived.refresh_from_db()
        self.assertEqual(archived.snapshot['clauses'], legacy['clauses'])

    def test_new_signed_snapshot_freezes_industry_terms_and_stale_template_is_rejected(self):
        current = self.preview()
        data = {
            'expected_snapshot': current['snapshot_hash'],
            'document': self.document().pk,
            'delivery_address': '确认的交付地点',
            'reason': '双方签署完整合同',
            'confirmed': True,
        }
        self.post('purchaser', self.url + 'archive-contract/', data, status=201)
        with patch('apps.business.services.purchase_contract.clauses', return_value={'quality': ['后来条款']}):
            self.assertEqual(self.preview('1')['clauses'], current['clauses'])
            self.post('purchaser', self.url + 'archive-contract/', data, status=409)
        self.assertEqual(PurchaseContractVersion.objects.count(), 1)

    def test_preview_preserves_all_lines_long_details_and_has_no_business_writes(self):
        order = PurchaseOrder.objects.create(
            code='PO-LONG',
            supplier=self.supplier,
            project=self.project,
            due_date=TODAY,
            note='长补充约定\n' * 60,
        )
        items = Item.objects.bulk_create(
            [
                Item(
                    code=f'CONTRACT-{i}',
                    name=f'非标零件{i}',
                    specification='详细材质与公差' * 20,
                    drawing_number=f'DRW-{i}',
                    drawing_revision='B',
                )
                for i in range(32)
            ]
        )
        PurchaseLine.objects.bulk_create(
            [PurchaseLine(purchase=order, item=item, quantity=1, unit_price=10) for item in items]
        )
        self.url = f'purchases/{order.pk}/'
        before = (AuditLog.objects.count(), ActionReceipt.objects.count(), Entry.objects.count())
        detail = self.preview()
        self.assertEqual(len(detail['lines']), 32)
        self.assertEqual({row['code'] for row in detail['lines']}, {item.code for item in items})
        self.assertEqual(detail['lines'][-1]['drawing_revision'], 'B')
        self.assertEqual(detail['note'], order.note)
        self.assertEqual(detail['total'], '320.00')
        self.assertEqual((AuditLog.objects.count(), ActionReceipt.objects.count(), Entry.objects.count()), before)
        self.assertFalse(StockMove.objects.exists())
        self.preview(role='warehouse', status=403)
        self.preview(role='member', status=403)
