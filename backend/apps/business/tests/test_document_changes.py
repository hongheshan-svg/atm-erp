from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase

from apps.business.models import Entry, Payment, PurchaseLine
from apps.core.models import AuditLog

from .test_commercial_chain import TODAY, BusinessFixtures
from .test_sales import SalesUnsignTests


class PurchaseAmendTests(BusinessFixtures, TestCase):
    """已批准采购改单价：只改未收货明细，应付同步且不低于已付款；调高由审批人办理并复核预算。"""

    def setUp(self):
        self.setup_business()
        self.project = self.active_project()
        self.order = self.purchase(self.project)
        self.line = self.order.lines.get()
        self.url = f'purchases/{self.order.pk}/amend/'

    def amend(self, price, role='purchaser', status=200, reason='供应商调价'):
        form = self.get(role, self.url)
        return self.post(
            role,
            self.url,
            {
                'expected_updated_at': form['expected_updated_at'],
                'reason': reason,
                'lines': [{'id': self.line.pk, 'unit_price': price}],
            },
            status=status,
        )

    def test_purchaser_lowers_price_and_payable_follows(self):
        form = self.get('purchaser', self.url)
        self.assertEqual((form['payable'], form['minimum'], form['can_increase']), ('500.00', '0', False))
        self.assertEqual(form['lines'][0]['blocked'], '')
        self.amend('90')
        self.line.refresh_from_db()
        self.assertEqual(self.line.unit_price, Decimal('90'))
        self.assertEqual(Entry.objects.get(purchase=self.order).amount, Decimal('450'))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'approved')
        history = self.get('purchaser', f'purchases/{self.order.pk}/handling-history/')['results']
        row = next(item for item in history if item['operation'] == 'purchase.amend')
        self.assertEqual((row['before_payable'], row['after_payable']), ('500.00', '450.00'))
        self.assertEqual((row['lines'][0]['before_price'], row['lines'][0]['after_price']), ('100.00', '90.00'))
        warehouse = self.get('warehouse', f'purchases/{self.order.pk}/handling-history/')['results']
        hidden = next(item for item in warehouse if item['operation'] == 'purchase.amend')
        self.assertIsNone(hidden['after_payable'])
        self.assertNotIn('after_price', hidden['lines'][0])

    def test_raise_needs_approver_and_budget(self):
        self.amend('120', status=403)
        self.amend('120', role='manager')
        self.assertEqual(Entry.objects.get(purchase=self.order).amount, Decimal('600'))
        self.assertTrue(AuditLog.objects.get(operation='purchase.amend').detail['increase'])
        self.project.budget_materials = Decimal('550')
        self.project.budget_labor = self.project.budget_expenses = Decimal('0')
        self.project.save(update_fields=['budget_materials', 'budget_labor', 'budget_expenses'])
        result = self.amend('130', role='manager', status=409)
        self.assertIn('超预算', str(result))
        self.line.refresh_from_db()
        self.assertEqual(self.line.unit_price, Decimal('120'))

    def test_received_line_and_paid_floor_are_blocked(self):
        entry = Entry.objects.get(purchase=self.order)
        # 采购付款须先对账核准；这里只验证改价下限，直接登记一笔已付款事实。
        Payment(entry=entry, amount=Decimal('480'), date=TODAY, reason='预付').save()
        result = self.amend('90', status=409)
        self.assertIn('已付款 480.00', str(result))
        PurchaseLine.objects.filter(pk=self.line.pk).update(received_quantity=Decimal('1'))
        self.assertEqual(self.get('purchaser', self.url)['lines'][0]['blocked'], '已有收货或隔离')
        result = self.amend('110', role='manager', status=409)
        self.assertIn('反审', str(result))

    def test_stale_form_and_no_change_are_rejected(self):
        form = self.get('purchaser', self.url)
        self.amend('95')
        self.post(
            'purchaser',
            self.url,
            {
                'expected_updated_at': form['expected_updated_at'],
                'reason': '重复',
                'lines': [{'id': self.line.pk, 'unit_price': '80'}],
            },
            status=409,
        )
        self.amend('95', status=400)

    def test_note_is_editable_after_approval(self):
        self.post('purchaser', f'purchases/{self.order.pk}/note/', {'note': '送货前电话联系'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.note, '送货前电话联系')
        self.post('purchaser', f'purchases/{self.order.pk}/note/', {'note': '送货前电话联系'}, status=400)
        self.post('warehouse', f'purchases/{self.order.pk}/note/', {'note': '仓库改'}, status=403)
        history = self.get('purchaser', f'purchases/{self.order.pk}/handling-history/')['results']
        row = next(item for item in history if item['operation'] == 'purchase.note')
        self.assertEqual((row['before_note'], row['after_note']), ('', '送货前电话联系'))

    def test_draft_purchase_cannot_use_amend(self):
        draft = self.purchase(self.project, approve=False)
        self.get('purchaser', f'purchases/{draft.pk}/amend/', status=409)


class SaleChangeHistoryTests(BusinessFixtures, TestCase):
    """销售合同变更记录：签约、更正、补充说明、调整工期按时间排列，签约和更正各生成一版合同。"""

    def setUp(self):
        self.setup_business()

    signed = SalesUnsignTests.signed

    def test_project_schedule_stays_out_of_contract_history_but_historical_sync_remains(self):
        sale, project = self.signed()
        AuditLog.objects.create(
            operation='project.edit',
            resource=f'project:{project.pk}',
            actor=self.users['general_manager'],
            detail={'before': {'due_date': None}, 'after': {'due_date': '2027-01-15'}, 'sale_synced': ['due_date']},
        )
        self.post(
            'manager',
            f'projects/{project.pk}/edit/',
            {'kickoff_date': '2025-02-01', 'due_date': '2027-01-28', 'reason': '内部计划变动'},
        )
        events = self.get('sales_manager', f'sales/{sale.pk}/change-history/')['events']
        edits = [event for event in events if event['operation'] == 'project.edit']
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]['changes'], [{'field': '交期', 'before': None, 'after': '2027-01-15'}])

    def test_timeline_versions_and_requirement_edit(self):
        sale, project = self.signed()
        form = self.get('general_manager', f'sales/{sale.pk}/correct/')
        entry = Entry.objects.get(project=project, kind='receivable')
        self.post(
            'general_manager',
            f'sales/{sale.pk}/correct/',
            {
                'expected_updated_at': form['updated_at'],
                'reason': '合同号填错',
                'date': form['date'],
                'contract_number': 'HT-001-改',
                'milestones': [{'entry': entry.pk, 'title': '预付款', 'amount': '100', 'due_date': TODAY}],
            },
        )
        self.post('sales_manager', f'sales/{sale.pk}/info/', {'requirements': '增加一台上料机'})
        project.refresh_from_db()
        self.assertEqual(project.requirements, '增加一台上料机')
        self.post('sales_manager', f'sales/{sale.pk}/info/', {'requirements': '增加一台上料机'}, status=400)
        due = (date.fromisoformat(TODAY) + timedelta(days=60)).isoformat()
        self.post(
            'sales_manager', f'sales/{sale.pk}/delay/', {'due_date': due, 'cause': 'customer', 'reason': '客户场地推迟'}
        )

        history = self.get('sales_manager', f'sales/{sale.pk}/change-history/')
        self.assertEqual(history['current_version'], 2)
        labels = [event['label'] for event in history['events']]
        self.assertEqual(labels, ['签约', '更正合同', '修改需求说明', '调整工期'])
        self.assertEqual([event['version'] for event in history['events']], [1, 2, None, None])
        correct = history['events'][1]
        self.assertIn({'field': '合同编号', 'before': 'HT-001', 'after': 'HT-001-改'}, correct['changes'])
        self.assertEqual(history['events'][2]['changes'][0]['after'], '增加一台上料机')
        self.assertEqual(history['events'][3]['changes'][0]['after'], due)
