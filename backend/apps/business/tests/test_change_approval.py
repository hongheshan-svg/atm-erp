"""一个人就能改掉的重要事项送总经理批准：试办、存申请、批准后自动生效或再操作一次。"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.core.models import AuditLog, Company

from ..models import (
    BankRecord,
    BossApproval,
    Entry,
    HRCompensationProfile,
    HRCompOffAdjustment,
    HRLeaveQuota,
    Invoice,
    Item,
    Payment,
    PriceAgreement,
    Project,
)
from .test_boss_approval import BossFixtures


class ChangeTests(BossFixtures, TestCase):
    def turn_on(self, **values):
        return self.post('admin', 'procurement-rules/', values)

    def held(self, role, path, body, **kwargs):
        """提交后没有生效，只留下一条待批申请。"""
        before = BossApproval.objects.filter(status='pending').count()
        result = self.post(role, path, body, status=409, **kwargs)
        self.assertTrue(result['pending_approval'])
        self.assertEqual(BossApproval.objects.filter(status='pending').count(), before + 1)
        return self.pending()[0]

    def salary(self, person='member', base='9000', role='hr_admin', status=200):
        body = {'employee': self.users[person].pk, 'base_salary': base, 'note': '年度调薪'}
        return self.post(role, 'hr-compensation/', body, status=status)

    def test_off_by_default(self):
        self.salary()
        self.assertEqual(HRCompensationProfile.objects.get().base_salary, 9000)
        self.assertFalse(BossApproval.objects.exists())

    def test_salary_change_waits_and_takes_effect_when_approved(self):
        self.salary(base='8000')
        self.turn_on(boss_people=True)
        self.salary(base='9000', status=409)
        self.assertEqual(HRCompensationProfile.objects.get().base_salary, 8000)
        # 同样的申请不重复提交；填错的当场退回，不送总经理。
        self.salary(base='9000', status=409)
        self.salary(base='-1', status=400)
        row = self.pending()[0]
        self.assertEqual(BossApproval.objects.count(), 1)
        self.assertIn('底薪 8000.00 → 9000.00', row['detail'])
        self.assertEqual((row['amount'], row['kind_label']), ('', '重要改动'))
        # 财务看不到别人的调薪；申请人自己看得到进度。
        self.assertEqual(self.get('finance', 'boss-approvals/')['results'], [])
        self.assertEqual(self.get('hr_admin', 'approval-progress/')['results'][0]['steps'][1]['state'], 'now')
        self.approve(row)
        profile = HRCompensationProfile.objects.get()
        self.assertEqual((profile.base_salary, profile.updated_by), (9000, self.users['hr_admin']))
        self.assertIsNotNone(BossApproval.objects.get().used_at)

    def test_rejected_change_never_happens(self):
        self.turn_on(boss_people=True)
        self.salary(status=409)
        self.reject('先不调')
        self.assertFalse(HRCompensationProfile.objects.exists())

    def test_general_manager_acts_directly_and_admin_cannot_approve_or_stand_in(self):
        self.turn_on(boss_people=True)
        self.salary(role='admin', status=409)
        self.approve(role='admin', reason='老板同意', status=403)
        self.approve()
        self.salary(base='9500', status=409)
        # 管理员不具备审批与代批权限，别人的申请也不能代批。
        self.approve(role='admin', reason='老板电话同意', status=403)
        self.approve()
        self.assertEqual(HRCompensationProfile.objects.get().base_salary, 9500)

    def test_leave_and_comp_off(self):
        self.turn_on(boss_people=True)
        pk = self.users['hr_admin'].pk
        year = timezone.localdate().year
        row = self.held('hr_admin', 'hr-quotas/annual/', {'employee': pk, 'year': year, 'annual_days': '20'})
        self.assertIn('申请人改自己的', row['title'])
        self.approve(row)
        row = self.held(
            'hr_admin',
            'hr-quotas/comp-off-adjust/',
            {'employee': pk, 'kind': 'manual_add', 'hours': '8', 'reason': '补录'},
        )
        self.approve(row)
        self.assertEqual((HRLeaveQuota.objects.get().annual_days, HRCompOffAdjustment.objects.get().hours), (20, 8))

    def receivable(self):
        project = self.active_project()
        return Entry.objects.filter(project=project, kind='receivable').first()

    def move(self, entry, days, status=200):
        entry.refresh_from_db()
        body = {
            'due_date': str(entry.due_date + timedelta(days=days)),
            'expected_due_date': str(entry.due_date),
            'reason': '客户协商',
        }
        return self.post('finance', f'entries/{entry.pk}/adjust-due-date/', body, status=status)

    def test_only_later_due_dates_need_approval(self):
        self.turn_on(boss_due_date=True)
        entry = self.receivable()
        start = entry.due_date
        self.move(entry, -1)
        self.move(entry, 30, status=409)
        entry.refresh_from_db()
        self.assertEqual(entry.due_date, start - timedelta(days=1))
        # 等批期间日期又变过：按申请办不成，总经理看到原因，申请仍待批。
        self.move(entry, -1)
        refused = self.approve(status=409)
        self.assertIn('没有成功', str(refused))
        self.reject('核对后重提')
        self.move(entry, 10, status=409)
        self.approve()
        entry.refresh_from_db()
        self.assertEqual(entry.due_date, start + timedelta(days=8))

    def test_price_agreement_and_budget(self):
        self.turn_on(boss_price_agreement=True, boss_budget=True)
        body = {'supplier': self.supplier.pk, 'item': Item.objects.first().pk, 'unit_price': '12', 'valid_from': str(timezone.localdate())}  # fmt: skip
        row = self.held('purchase_manager', 'price-agreements/', body)
        self.assertFalse(PriceAgreement.objects.exists())
        self.approve(row)
        self.assertEqual(PriceAgreement.objects.get().unit_price, 12)
        project = self.active_project()

        def budget(materials, revision, status=200):
            data = {
                'materials': materials,
                'labor': '10',
                'expenses': '10',
                'expected_revision': revision,
                'reason': '调整',
            }
            return self.post('manager', f'projects/{project.pk}/budget/', data, status=status)

        revision = Project.objects.get(pk=project.pk).budget_revision
        budget('1000', revision)
        budget('900', revision + 1)
        budget('1500', revision + 2, status=409)
        self.assertEqual(Project.objects.get(pk=project.pk).budget_materials, 900)
        self.approve()
        self.assertEqual(Project.objects.get(pk=project.pk).budget_materials, 1500)

    def test_reversing_a_payment(self):
        self.turn_on(boss_reversal=True)
        entry = self.receivable()
        pay = {'amount': '100', 'date': str(timezone.localdate()), 'method': 'cash'}
        payment = self.post('finance', f'entries/{entry.pk}/pay/', pay)['id']
        self.held('finance', f'payments/{payment}/reverse/', {'date': pay['date'], 'reason': '登错'})
        self.assertEqual(Payment.objects.count(), 1)
        self.approve()
        self.assertEqual(sorted(Payment.objects.values_list('amount', flat=True)), [Decimal('-100'), Decimal('100')])

    def test_voiding_invoices_and_bank_records(self):
        self.turn_on(boss_reversal=True)
        today = str(timezone.localdate())
        invoice = {'direction': 'input', 'invoice_type': 'vat_special', 'invoice_number': '9001', 'invoice_date': today, 'amount': '113', 'tax_rate': '13', 'partner': self.supplier.pk}  # fmt: skip
        pk = self.post('finance', 'invoices/', invoice, status=201)['id']
        self.held('finance', f'invoices/{pk}/void/', {'reason': '开错'})
        self.assertEqual(Invoice.objects.get(pk=pk).void_reason, '')
        self.approve()
        self.assertEqual(Invoice.objects.get(pk=pk).void_reason, '开错')
        bank = {'amount': '100', 'date': today, 'account': 'A1', 'reference': 'R1', 'counterparty': '客户', 'reason': '到账'}  # fmt: skip
        pk = self.post('finance', 'bank-records/', bank, status=201)['id']
        self.held('finance', f'bank-records/{pk}/void/', {'reason': '重复'})
        self.approve()
        self.assertEqual(BankRecord.objects.get(pk=pk).void_reason, '重复')

    def test_customer_delay_moving_receivables(self):
        self.turn_on(boss_due_date=True)
        entry = self.receivable()
        sale = entry.project.sale
        start = timezone.localdate() + timedelta(days=30)
        type(sale).objects.filter(pk=sale.pk).update(due_date=start)
        due = start + timedelta(days=20)
        body = {'due_date': str(due), 'cause': 'customer', 'reason': '场地没好'}
        before = entry.due_date
        self.held('admin', f'sales/{sale.pk}/delay/', body)
        self.approve()
        entry.refresh_from_db()
        self.assertGreater(entry.due_date, before)


class AdminTests(ChangeTests):
    """管理员的重要操作。"""

    test_voiding_invoices_and_bank_records = None
    test_customer_delay_moving_receivables = None

    test_off_by_default = None
    test_salary_change_waits_and_takes_effect_when_approved = None
    test_rejected_change_never_happens = None
    test_general_manager_acts_directly_and_admin_cannot_approve_own_request = None
    test_leave_and_comp_off = None
    test_only_later_due_dates_need_approval = None
    test_price_agreement_and_budget = None
    test_reversing_a_payment = None

    def user_patch(self, person, data, status=200):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(self.users['admin'])
        response = client.patch(
            f'/api/auth/users/{self.users[person].pk}/', data, format='json', HTTP_IDEMPOTENCY_KEY=f'{timezone.now()}'
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_needs_a_general_manager_account(self):
        get_user_model().objects.filter(username='general_manager').update(is_active=False)
        self.assertIn('总经理账号', str(self.post('admin', 'procurement-rules/', {'boss_admin': True}, status=400)))

    def test_granting_power_waits_but_ordinary_edits_do_not(self):
        self.turn_on(boss_admin=True)
        self.user_patch('member', {'display_name': '小周', 'roles': ['warehouse']})
        self.user_patch('member', {'roles': ['general_manager']}, status=409)
        self.assertEqual(get_user_model().objects.get(username='member').role, 'warehouse')
        self.approve(role='admin', reason='自己批', status=403)
        self.approve()
        self.assertEqual(get_user_model().objects.get(username='member').role, 'general_manager')

    def test_general_manager_account_cannot_be_disabled_alone(self):
        self.turn_on(boss_admin=True)
        self.user_patch('general_manager', {'is_active': False}, status=409)
        self.user_patch('finance', {'password': 'Another-pass-1', 'roles': ['admin']}, status=409)
        self.assertEqual(BossApproval.objects.count(), 1)
        self.assertTrue(get_user_model().objects.get(username='general_manager').is_active)

    def test_a_reset_password_does_not_let_the_admin_approve_at_once(self):
        self.turn_on(boss_admin=True, boss_people=True)
        self.salary(status=409)
        self.user_patch('general_manager', {'password': 'Another-pass-1'})
        self.assertIn('24 小时', str(self.approve(status=409)))
        # 用总经理账号直接办也一样要等。
        self.post('general_manager', 'procurement-rules/', {'boss_people': False}, status=409)
        AuditLog.objects.filter(operation='user.update').update(created_at=timezone.now() - timedelta(hours=25))
        self.approve(self.pending()[-1])
        self.assertTrue(HRCompensationProfile.objects.exists())

    def test_admin_cannot_loosen_rules_alone(self):
        self.turn_on(boss_admin=True, boss_payment_amount='2000')
        self.turn_on(invoice_tolerance='3')
        self.post('admin', 'procurement-rules/', {'boss_payment_amount': '90000'}, status=409)
        self.assertEqual(Company.objects.get().procurement_rules['boss_payment_amount'], '2000.00')
        self.assertIn('2000.00 → 90000.00', self.pending()[0]['detail'])
        self.approve()
        self.assertEqual(Company.objects.get().procurement_rules['boss_payment_amount'], '90000.00')
        # 总经理自己也能改。
        self.post('general_manager', 'procurement-rules/', {'boss_payment_amount': '3000'})

    def test_reopening_a_locked_period(self):
        self.turn_on(boss_admin=True)
        day = timezone.localdate() - timedelta(days=40)

        def lock(date, status=200):
            revision = Company.objects.get().period_revision
            body = {'locked_through': date and str(date), 'expected_revision': revision, 'reason': '补录'}
            return self.client_for('admin').post(
                '/api/core/company/1/period-lock/', body, format='json', HTTP_IDEMPOTENCY_KEY=f'{timezone.now()}'
            )

        self.assertEqual(lock(day).status_code, 200)
        self.assertEqual(lock(None).status_code, 409)
        self.assertEqual(Company.objects.get().locked_through, day)
        self.approve()
        self.assertIsNone(Company.objects.get().locked_through)

    def client_for(self, role):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(self.users[role])
        return client

    def test_deleting_is_repeated_after_approval(self):
        self.turn_on(boss_admin=True)
        item = Item.objects.create(code='DEL-1', name='多余物料', unit='个')
        body = {'resource': 'items', 'ids': [item.pk], 'reason': '重复'}
        self.held('admin', 'record-deletions/', body)
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())
        self.assertFalse(AuditLog.objects.filter(operation='record.delete').exists())
        self.approve()
        # 内容不一样不算批准过；一样的办一次就用掉。
        self.held('admin', 'record-deletions/', {**body, 'reason': '别的原因'})
        self.post('admin', 'record-deletions/', body)
        self.assertFalse(Item.objects.filter(pk=item.pk).exists())
