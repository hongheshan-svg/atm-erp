import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from unittest.mock import patch

from django.db import close_old_connections, connection, connections, transaction
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import (
    Delivery,
    Document,
    Entry,
    Payment,
    Project,
    PurchaseLine,
    PurchaseOrder,
    SalesOrder,
    Stock,
    StockMove,
    Task,
    TimeEntry,
)
from apps.business.services import amendments, corrections, documents, finance, sales, supply

from .test_commercial_chain import TODAY, BusinessFixtures, ConcurrencyHelpers, freeze_today
from .test_layouts import RecognitionFixtures


class InboxClaimConcurrencyTests(ConcurrencyHelpers, RecognitionFixtures, TransactionTestCase):
    def test_same_short_ticket_in_two_folders_creates_just_one_claim(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.business.models import ExpenseClaim, InboxFile
        from apps.core.models import Company

        from .test_layouts import pdf
        from .test_paper_reading import ticket

        tax = '91310000TEST00001X'
        Company.objects.filter(pk=1).update(tax_id=tax)
        self.answer = {'tickets': [ticket(number='12345678', buyer_tax_id=tax)]}
        jobs = []
        for i in range(2):
            folder = self.folder('ticket', roles=['member'])
            content = pdf(['Invoice 12345678', 'Total 39.50 yuan', f'Buyer {tax}', f'Copy {i}'])
            file = self.put(folder, SimpleUploadedFile('receipt.pdf', content), role='member')
            data = {'files': [file['id']]}
            preview = self.post('member', 'inbox/claims/', data)
            jobs.append(
                ('member', 'inbox/claims/', dict(data, review_id=preview['review_id'], project=None, title='出差'))
            )
        results = self.together(jobs)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(ExpenseClaim.objects.count(), 1)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(InboxFile.objects.filter(status='done').count(), 1)


class BusinessConcurrencyTests(ConcurrencyHelpers, BusinessFixtures, TransactionTestCase):
    def test_parallel_daily_reviews_only_send_one_batch_without_booking(self):
        from threading import Barrier

        from apps.business.models import AutoRule, BankMatch, BankRecord
        from apps.business.services import smart_reconcile
        from apps.business.services.autopilot import fund_review
        from apps.core import ai
        from apps.core.models import AuditLog

        setting = AutoRule.objects.create(
            name='fund_review', actor=self.users['finance'], enabled=True, options={'history': True}
        )
        BankRecord.objects.create(
            date=TODAY,
            account='622200010001',
            reference='TEST-AI-DAY',
            counterparty='测试单位',
            amount=Decimal('37.13'),
            reason='测试流水',
        )
        gate = Barrier(2)
        original = smart_reconcile._build_ai_candidates

        def together(*args, **kwargs):
            candidates = original(*args, **kwargs)
            gate.wait(timeout=15)
            return candidates

        def run():
            close_old_connections()
            try:
                rule = AutoRule.objects.select_related('actor').get(pk=setting.pk)
                fund_review.run(rule)
            finally:
                connections.close_all()

        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(smart_reconcile, '_build_ai_candidates', side_effect=together),
            patch.object(ai, 'ask', return_value=[{'results': []}]) as model,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            jobs = [pool.submit(run) for _ in range(2)]
            for job in jobs:
                job.result(timeout=30)
            model.assert_called_once()
        self.assertEqual(AuditLog.objects.filter(operation=fund_review.SCAN).count(), 1)
        self.assertEqual(AuditLog.objects.filter(operation=fund_review.RESULT).count(), 1)
        self.assertFalse(BankMatch.objects.exists())

    def test_parallel_filing_scans_commit_one_original_invoice_link(self):
        self._parallel_filing(False)

    def test_parallel_grouped_filing_never_splits_or_repeats_a_batch(self):
        self._parallel_filing(True)

    def _parallel_filing(self, grouped):
        from threading import Barrier

        from apps.business.models import AutoRecord, AutoRule, Invoice
        from apps.business.services.autopilot import filing
        from apps.core.models import AuditLog

        setting = AutoRule.objects.create(
            name='invoice_filing',
            actor=self.users['finance'],
            enabled=True,
            options={'history': True, 'grouped': grouped},
        )
        invoice = Invoice.objects.create(
            partner=self.customer,
            direction='output',
            invoice_number='RUN-1',
            invoice_date=TODAY,
            amount=self.project.sale.contract_amount / (2 if grouped else 1),
            note=self.project.sale.code,
        )
        if grouped:
            Invoice.objects.create(
                partner=self.customer,
                direction='output',
                invoice_number='RUN-2',
                invoice_date=TODAY,
                amount=invoice.amount,
                note=self.project.sale.code,
            )
        gate = Barrier(2)

        def run():
            close_old_connections()
            try:
                rule = AutoRule.objects.select_related('actor').get(pk=setting.pk)
                plan = filing.plan(rule.actor, grouped=grouped)
                gate.wait(timeout=10)
                return filing._file(rule, plan[0], None)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(run) for _ in range(2)]
            self.assertTrue(all(job.result(timeout=30) for job in results))
        invoice.refresh_from_db()
        self.assertEqual(invoice.sale, self.project.sale)
        expected = 2 if grouped else 1
        self.assertEqual(Invoice.objects.filter(sale=self.project.sale).count(), expected)
        self.assertEqual(AutoRecord.objects.filter(rule='invoice_filing', done=True).count(), expected)
        self.assertEqual(AuditLog.objects.filter(operation='invoice.link').count(), expected)
        self.assertFalse(Payment.objects.exists())

    def test_concurrent_claims_on_the_same_full_invoice_pay_only_once_without_invoice_row(self):
        from apps.business.models import CompanyExpense, ExpenseClaim

        ids = []
        for i in range(2):
            pk = self.post(
                'member',
                'expense-claims/',
                {
                    'category': 'office',
                    'expense_date': TODAY,
                    'title': f'费用{i}',
                    'amount': '39.50',
                    'detail': '发票号码 26319000000000000001',
                },
                status=201,
            )['id']
            self.post('hr_admin', f'expense-claims/{pk}/approve/')
            ids.append(pk)
        responses = self.together([('finance', f'expense-claims/{pk}/pay/', {'pay_date': TODAY}) for pk in ids])
        self.assertEqual(sorted(status for status, _ in responses), [200, 409], responses)
        self.assertEqual(ExpenseClaim.objects.filter(status='paid').count(), 1)
        self.assertEqual(CompanyExpense.objects.count(), 1)

    def test_invoice_desk_and_assistant_confirm_the_same_history_only_once(self):
        from apps.business.models import Invoice
        from apps.business.services import invoice_ai, invoices
        from apps.core.models import AuditLog

        for n in range(2):
            Invoice.objects.create(
                partner=self.customer,
                direction='output',
                invoice_number=f'PAST-{n}',
                invoice_date=TODAY,
                amount=Decimal('150.00'),
            )
        links = [invoices.suggested_link(row) for row in self.get('finance', 'invoices/match/')['results']]
        proposals = self.post('finance', 'invoices/ai-match/', {'use_ai': False})['results']
        items = [{**invoice_ai.confirm_item(row), 'preview': row['preview']} for row in reversed(proposals)]
        self.assertEqual((len(links), len(items)), (2, 2))
        results = self.together(
            [
                ('finance', 'invoices/match/', {'links': links, 'only_unlinked': True}),
                ('finance', 'invoices/ai-apply/', {'items': items}),
            ]
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Invoice.objects.filter(sale=self.project.sale).count(), 2)
        self.assertEqual(AuditLog.objects.filter(operation='invoice.link').count(), 2)
        self.assertFalse(Payment.objects.exists())

    def test_two_presales_cannot_reserve_one_quote(self):
        owner = self.users['sales_manager'].pk
        sale = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '设备',
                'customer': self.customer.pk,
                'manager': owner,
                'quote_amount': '800',
            },
            status=201,
        )['id']
        data = {'sale_code': SalesOrder.objects.get(pk=sale).code, 'reason': '按设计任务关联'}
        projects = [
            self.post(
                'manager',
                'projects/',
                {
                    'name': name,
                    'manager': self.users['manager'].pk,
                    'project_type': 'presale',
                    'members': [owner],
                },
                status=201,
            )['id']
            for name in ('甲', '乙')
        ]
        results = self.together([('manager', f'projects/{pk}/pending-sale/', data) for pk in projects])
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Project.objects.filter(pending_sale_id=sale).count(), 1)
        self.assertIsNone(SalesOrder.objects.get(pk=sale).project_id)

    def test_cross_project_bank_operations_wait_for_manual_payment_and_recheck_funds(self):
        """Hold the first real validation open, and observe the competing PG session waiting for a lock."""
        from apps.business.models import BankOffset, BankRecord
        from apps.business.services.banking import remaining

        other = self.active_project().entries.get()
        entry = self.project.entries.get()
        for action in ['pay', 'allocate', 'return-unclaimed', 'split']:
            with self.subTest(action=action):
                reference = f'CROSS-{action}'
                bank_amount = '200' if action == 'split' else '100'
                source = self.post(
                    'finance',
                    'bank-records/',
                    {
                        'amount': bank_amount,
                        'date': TODAY,
                        'account': 'AUDIT-BANK',
                        'reference': reference,
                        'counterparty': '客户',
                        'reason': '实际到账',
                    },
                    status=201,
                )['id']
                manual_data = {
                    'amount': '100',
                    'date': TODAY,
                    'method': 'bank',
                    'account': 'AUDIT-BANK',
                    'reference': reference,
                    'reason': '实际收款',
                }
                if action in ['pay', 'split']:
                    competing_path, competing_data = f'entries/{other.pk}/pay/', manual_data
                elif action == 'allocate':
                    competing_path = f'bank-records/{source}/allocate/'
                    competing_data = {'entry': other.pk, 'amount': '100', 'reason': '认领'}
                else:
                    returned = self.post(
                        'finance',
                        'bank-records/',
                        {
                            'amount': '-100',
                            'date': TODAY,
                            'account': 'AUDIT-BANK',
                            'reference': f'RETURN-{reference}',
                            'counterparty': '客户',
                            'reason': '实际退款',
                        },
                        status=201,
                    )['id']
                    competing_path = f'bank-records/{source}/return-unclaimed/'
                    competing_data = {'returned': returned, 'amount': '100', 'reason': '未认领退回'}
                checked, release, started = Event(), Event(), Event()
                backend = {}
                original = finance.duplicate_bank_payment

                def hold_first(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[0].pk == entry.pk:
                        checked.set()
                        if not release.wait(12):
                            raise AssertionError('主线程没有释放首笔收款。')
                    return result

                def request(path, data, competing=False):
                    close_old_connections()
                    try:
                        if competing:
                            with connection.cursor() as cursor:
                                cursor.execute('SELECT pg_backend_pid()')
                                backend['pid'] = cursor.fetchone()[0]
                            started.set()
                        client = APIClient()
                        client.force_authenticate(self.users['finance'])
                        result = client.post(
                            '/api/business/' + path, data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
                        )
                        return result.status_code, result.data
                    finally:
                        close_old_connections()

                before = Payment.objects.count()
                with (
                    patch.object(finance, 'duplicate_bank_payment', hold_first),
                    ThreadPoolExecutor(max_workers=2) as pool,
                ):
                    first = pool.submit(request, f'entries/{entry.pk}/pay/', manual_data)
                    try:
                        self.assertTrue(checked.wait(8))
                        second = pool.submit(request, competing_path, competing_data, True)
                        self.assertTrue(started.wait(8))
                        self.wait_for_lock(backend['pid'])
                    finally:
                        release.set()
                    self.assertEqual(first.result(timeout=10)[0], 200)
                    status, detail = second.result(timeout=10)
                    self.assertEqual(status, 200 if action == 'split' else 409, detail)
                count = 2 if action == 'split' else 1
                self.assertEqual(Payment.objects.count(), before + count)
                self.assertEqual(
                    list(Payment.objects.filter(reference=reference).values_list('amount', flat=True)),
                    [Decimal('100')] * count,
                )
                self.assertEqual(remaining(BankRecord.objects.get(pk=source)), Decimal(bank_amount))
                self.assertFalse(BankOffset.objects.filter(source_id=source).exists())
                self.assertEqual(finance.balance(other), 9900 if action == 'split' else 10000)

    def test_concurrent_bank_allocations_cannot_overclaim(self):
        from apps.business.models import BankMatch, BankRecord
        from apps.business.services.banking import remaining

        bank = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '500',
                'date': TODAY,
                'account': 'BANK-A',
                'reference': 'B-001',
                'counterparty': '客户',
                'reason': '实际到账',
            },
            status=201,
        )['id']
        entry = self.project.entries.get(kind='receivable')
        payload = {'entry': entry.pk, 'amount': '400', 'reason': '并发认领'}
        results = self.together([('finance', f'bank-records/{bank}/allocate/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(BankMatch.objects.count(), 1)
        self.assertEqual(remaining(BankRecord.objects.get(pk=bank)), 100)

    def test_concurrent_bank_matches_cannot_match_same_payment_twice(self):
        from apps.business.models import BankMatch

        bank = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '1000',
                'date': TODAY,
                'account': 'BANK-A',
                'reference': 'B-002',
                'counterparty': '客户',
                'reason': '实际到账',
            },
            status=201,
        )['id']
        entry = self.project.entries.get(kind='receivable')
        payment = self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {
                'amount': '400',
                'date': TODAY,
                'method': 'bank',
                'account': 'BANK-A',
                'reference': 'B-002',
                'reason': '已登记收款',
            },
        )['id']
        results = self.together(
            [('finance', f'bank-records/{bank}/match/', {'payment': payment, 'reason': '并发匹配'})] * 2
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(BankMatch.objects.count(), 1)

    def test_concurrent_manual_receipt_and_bank_allocation_record_one_payment(self):
        from apps.business.models import BankMatch

        bank = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '3000',
                'date': TODAY,
                'account': 'A1',
                'reference': 'R1',
                'counterparty': '客户',
                'reason': '实际到账',
            },
            status=201,
        )['id']
        entry = self.project.entries.get(kind='receivable')
        manual = {
            'amount': '3000',
            'date': TODAY,
            'method': 'bank',
            'account': 'A1',
            'reference': 'R1',
            'reason': '手工登记到账',
        }
        claim = {'entry': entry.pk, 'amount': '3000', 'reason': '认领到账'}
        results = self.together(
            [('finance', f'entries/{entry.pk}/pay/', manual), ('finance', f'bank-records/{bank}/allocate/', claim)]
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Payment.objects.get(entry=entry).amount, Decimal('3000'))
        self.assertLessEqual(BankMatch.objects.count(), 1)
        results = self.together([('finance', f'entries/{entry.pk}/pay/', {**manual, 'amount': '1000'})] * 2)
        self.assertEqual([status for status, _ in results], [409, 409], results)
        self.assertEqual(Payment.objects.filter(entry=entry).count(), 1)

    def test_concurrent_payments_cannot_overrun_confirmed_limit(self):
        entry = self.purchase(self.project).entry
        statement = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'prepayment',
                'counterparty_balance': '500',
                'approved_amount': '100',
                'basis': '合同预付20%',
                'reason': '预付核准',
            },
            status=201,
        )['id']
        self.post('manager', f'reconciliations/{statement}/confirm/', {'reason': '按合同确认'})
        payload = {'amount': '80', 'date': TODAY, 'reason': '并发付款', 'reconciliation': statement}
        results = self.together([('finance', f'entries/{entry.pk}/pay/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Payment.objects.get().amount, 80)

    def test_concurrent_quarantine_release_cannot_double_stock(self):
        purchase = self.purchase(self.project, qty='1')
        line = purchase.lines.get()
        self.post(
            'warehouse',
            f'purchases/{purchase.pk}/receive/',
            {
                'location': '主仓',
                'reason': '隔离',
                'lines': [{'line': line.pk, 'quantity': '0', 'pending_quantity': '1'}],
            },
        )
        payload = {'location': '主仓', 'reason': '复检合格', 'lines': [{'line': line.pk, 'quantity': '1'}]}
        results = self.together([('warehouse', f'purchases/{purchase.pk}/quality-accept/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Stock.objects.get().quantity, 1)

    def test_concurrent_contract_amendments_preserve_one_version(self):
        from apps.business.models import ContractAmendment, Document

        sale = self.project.sale
        doc = Document.objects.create(
            project=self.project,
            category='contract',
            original_name='agreement.pdf',
            file='test',
            size=1,
            sha256='a' * 64,
        )
        payload = {
            'expected_updated_at': sale.updated_at.isoformat(),
            'reason': '追加设备费用',
            'date': TODAY,
            'document': doc.pk,
            'amount': '10100',
            'equipment_quantity': 1,
            'warranty_months': 12,
            'milestones': [{'title': '追加', 'amount': '100', 'due_date': TODAY}],
        }
        results = self.together([('general_manager', f'sales/{sale.pk}/amend/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(ContractAmendment.objects.count(), 1)
        self.assertEqual(Entry.objects.filter(title='追加').count(), 1)

    def test_concurrent_import_confirmation_creates_one_batch(self):
        # 经 HTTP 视图把 Idempotency-Key 传给导入确认（不锁项目的物料导入）；服务层带项目锁的款项导入
        # 同类竞争见 test_import_concurrency 的 test_same_token_concurrent_requests_with_different_keys_return_one_batch。
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.business.models import Item
        from apps.business.services.transfers import preview

        batch = preview(
            self.users['admin'],
            'items',
            SimpleUploadedFile('items.csv', '物料编码,名称,规格,单位\nBATCH1,批量物料,,件\n'.encode()),
        )
        results = self.together([('admin', 'items/import-confirm/', {'token': batch['token']})] * 2)
        self.assertEqual([status for status, _ in results], [200, 200], results)
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(Item.objects.filter(code='BATCH1').count(), 1)

    def setUp(self):
        self.assertEqual(connection.vendor, 'postgresql')
        self.setup_business()
        self.project = self.active_project()
        self.enterContext(freeze_today(TODAY))

    def while_project_locked(self, project, waiting, competing):
        """主线程先锁项目（project_action 的第一步），另一会话进入锁等待后，主线程再执行完整的项目内操作。

        锁序与“项目 → 单据”相反的一方会在真实 PostgreSQL 上形成锁环（40P01），两边结果都原样返回。
        """
        ready, context, outcome = Event(), {}, {}

        def session():
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '12s'")
                    cursor.execute('SELECT pg_backend_pid()')
                    context['pid'] = cursor.fetchone()[0]
                ready.set()
                return waiting()
            except Exception as exc:  # Keep the real database error as test evidence.
                return exc
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Project.objects.select_for_update().get(pk=project.pk)
                future = pool.submit(session)
                self.assertTrue(ready.wait(5))
                self.wait_for_lock(context['pid'])
                try:
                    with transaction.atomic():
                        outcome['main'] = competing()
                except Exception as exc:  # Keep the real database error as test evidence.
                    outcome['main'] = exc
            outcome['other'] = future.result(timeout=30)
        return outcome['main'], outcome['other']

    def attachment(self, user, category='other', **owner):
        return Document.objects.create(
            **owner,
            category=category,
            original_name='误传附件.pdf',
            file='test',
            size=1,
            sha256=uuid.uuid4().hex * 2,
            created_by=user,
            updated_by=user,
        )

    def remove_attachment(self, user, document):
        return lambda: documents.remove(
            User.objects.get(pk=user.pk), str(uuid.uuid4()), document.pk, {'reason': '传错文件'}
        )

    def test_purchase_attachment_removal_and_submit_lock_project_first(self):
        purchaser = self.users['purchaser']
        purchase = PurchaseOrder.objects.create(
            project=self.project, supplier=self.supplier, code='LOCK-PO', status='draft', due_date=TODAY
        )
        PurchaseLine.objects.create(purchase=purchase, item=self.item, quantity=1, unit_price=1)
        document = self.attachment(purchaser, purchase=purchase)
        submitted, removed = self.while_project_locked(
            self.project,
            self.remove_attachment(purchaser, document),
            lambda: supply.submit(purchaser, str(uuid.uuid4()), purchase.pk, {}),
        )
        self.assertIsInstance(submitted, dict, repr(submitted))
        self.assertIsInstance(removed, dict, repr(removed))
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        self.assertTrue(Document.all_objects.get(pk=document.pk).is_deleted)

    def test_sale_attachment_removal_and_amendment_lock_project_first(self):
        manager = self.users['general_manager']
        sale = self.project.sale
        contract = self.attachment(manager, project=self.project, category='contract')
        document = self.attachment(manager, sale=sale)
        payload = {
            'expected_updated_at': sale.updated_at.isoformat(),
            'reason': '追加设备费用',
            'date': TODAY,
            'document': contract.pk,
            'amount': '10100',
            'equipment_quantity': 1,
            'warranty_months': 12,
            'milestones': [{'title': '追加', 'amount': '100', 'due_date': TODAY}],
        }
        amended, removed = self.while_project_locked(
            self.project,
            self.remove_attachment(manager, document),
            lambda: amendments.amend(manager, str(uuid.uuid4()), sale.pk, payload),
        )
        self.assertIsInstance(amended, dict, repr(amended))
        self.assertIsInstance(removed, dict, repr(removed))
        sale.refresh_from_db()
        self.assertEqual(sale.contract_amount, Decimal('10100'))
        self.assertTrue(Document.all_objects.get(pk=document.pk).is_deleted)

    def test_historical_project_signing_and_project_edit_lock_project_first(self):
        manager = self.users['manager']
        project = Project.objects.create(
            code='LEGACY-LOCK', name='历史未签约项目', customer=self.customer, manager=manager, status='quoted'
        )
        sale = SalesOrder.objects.create(
            code='OLD-LOCK',
            name=project.name,
            customer=self.customer,
            manager=self.users['general_manager'],
            project=project,
            status='quoted',
            quote_amount=100,
        )
        edited, signed = self.while_project_locked(
            project,
            lambda: sales.sign(
                User.objects.get(pk=self.users['general_manager'].pk),
                str(uuid.uuid4()),
                sale.pk,
                {'date': TODAY, 'milestones': [{'title': '合同款', 'amount': '100', 'due_date': TODAY}]},
            ),
            lambda: corrections.edit_project(
                manager,
                str(uuid.uuid4()),
                project.pk,
                {'members': [self.users['member'].pk], 'reason': '补充执行成员'},
            ),
        )
        self.assertIsInstance(edited, dict, repr(edited))
        self.assertIsInstance(signed, dict, repr(signed))
        project.refresh_from_db()
        sale.refresh_from_db()
        self.assertEqual((project.status, sale.status), ('active', 'signed'))
        self.assertEqual(list(project.members.values_list('pk', flat=True)), [self.users['member'].pk])

    def test_two_sales_cannot_convert_the_same_presale_project(self):
        project = Project.objects.create(
            code='PRE-1', name='试制', manager=self.users['manager'], project_type='presale', status='active'
        )
        requests = []
        for code in ('SO-PRE-1', 'SO-PRE-2'):
            sale = SalesOrder.objects.create(
                code=code,
                name='合同设备',
                customer=self.customer,
                manager=self.users['general_manager'],
                status='quoted',
                quote_amount=100,
            )
            requests.append(
                (
                    'general_manager',
                    f'sales/{sale.pk}/sign/',
                    {
                        'date': TODAY,
                        'presale_project': project.pk,
                        'milestones': [{'title': '合同款', 'amount': '100', 'due_date': TODAY}],
                    },
                )
            )
        results = self.together(requests)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(SalesOrder.objects.filter(project=project, status='signed').count(), 1)
        self.assertEqual(project.entries.filter(kind='receivable').count(), 1)

    def test_concurrent_approvals_create_one_payable(self):
        purchase = self.purchase(self.project, approve=False)
        results = self.together([('manager', f'purchases/{purchase.pk}/approve/', {})] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Entry.objects.filter(purchase=purchase).count(), 1)

    def test_manual_and_automatic_material_codes_cannot_collide(self):
        from apps.business.models import Item

        results = self.together(
            [
                ('purchaser', 'items/', {'name': '手工', 'code': 'MAT000001'}),
                ('purchaser', 'items/', {'name': '自动'}),
            ]
        )
        self.assertIn(sorted(status for status, _ in results), [[201, 201], [201, 400]])
        codes = list(Item.objects.filter(name__in=['手工', '自动']).values_list('code', flat=True))
        self.assertEqual(len(codes), len(set(codes)))
        self.assertTrue(Item.objects.filter(name='自动').exists())

    def test_two_sales_cannot_sign_with_same_contract_number(self):
        from apps.business.models import SalesOrder

        sales = [
            self.post(
                'general_manager',
                'sales/',
                {'name': name, 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
                status=201,
            )
            for name in ['合同甲', '合同乙']
        ]
        for sale in sales:
            self.post('general_manager', f'sales/{sale["id"]}/quote/', {'amount': '100', 'reason': '确认'})
        data = {
            'date': TODAY,
            'contract_number': 'HT-CONCURRENT',
            'milestones': [{'title': '款项', 'amount': '100', 'due_date': TODAY}],
        }
        results = self.together([('general_manager', f'sales/{sale["id"]}/sign/', data) for sale in sales])
        self.assertEqual(sorted(status for status, _ in results), [200, 400])
        self.assertEqual(SalesOrder.objects.filter(contract_number='HT-CONCURRENT').count(), 1)

    def test_two_purchase_approvals_cannot_both_consume_remaining_budget(self):
        self.post(
            'manager',
            f'projects/{self.project.pk}/budget/',
            {'materials': '500', 'labor': '0', 'expenses': '0', 'expected_revision': 0, 'reason': '限额'},
        )
        purchases = [self.purchase(self.project, qty='3', approve=False) for _ in range(2)]
        results = self.together([('manager', f'purchases/{p.pk}/approve/', {}) for p in purchases])
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Entry.objects.filter(purchase__in=purchases).count(), 1)

    def test_concurrent_bom_revisions_do_not_overwrite_same_snapshot(self):
        from apps.business.models import BOMLine

        version = self.bom_version(self.project.pk)
        results = self.together(
            [
                (
                    'manager',
                    f'projects/{self.project.pk}/revise-bom/',
                    {'expected_revision': version, 'lines': [{'item': self.item.pk, 'quantity': quantity}]},
                )
                for quantity in ['1', '2']
            ]
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(BOMLine.objects.count(), 1)

    def test_concurrent_sales_edits_reject_stale_version(self):
        from apps.business.models import SalesOrder

        result = self.post(
            'general_manager',
            'sales/',
            {'name': '原需求', 'customer': self.customer.pk, 'manager': self.users['general_manager'].pk},
            status=201,
        )
        sale = SalesOrder.objects.get(pk=result['id'])
        payload = {'expected_updated_at': sale.updated_at.isoformat(), 'reason': '更正'}
        results = self.together(
            [('general_manager', f'sales/{sale.pk}/edit/', {**payload, 'name': name}) for name in ['需求甲', '需求乙']]
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        sale.refresh_from_db()
        self.assertIn(sale.name, ['需求甲', '需求乙'])

    def test_concurrent_signing_creates_one_project_and_receivable(self):
        sale = self.post(
            'general_manager',
            'sales/',
            {
                'name': '并发签约',
                'customer': self.customer.pk,
                'manager': self.users['general_manager'].pk,
            },
            status=201,
        )
        self.post('general_manager', f'sales/{sale["id"]}/quote/', {'amount': '100', 'reason': '确认'})
        payload = {'date': TODAY, 'milestones': [{'title': '首款', 'amount': '100', 'due_date': TODAY}]}
        results = self.together([('general_manager', f'sales/{sale["id"]}/sign/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        project_id = next(data['project'] for status, data in results if status == 200)
        self.assertEqual(Entry.objects.filter(project_id=project_id).count(), 1)
        self.assertEqual(self.project.__class__.objects.count(), 2)

    def test_concurrent_receipts_cannot_exceed_purchase(self):
        purchase = self.purchase(self.project)
        payload = {'lines': [{'line': purchase.lines.get().pk, 'quantity': '4'}], 'reason': '并发收货'}
        results = self.together([('warehouse', f'purchases/{purchase.pk}/receive/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Stock.objects.get().quantity, Decimal('4'))
        self.assertEqual(StockMove.objects.count(), 1)

    def test_concurrent_payments_cannot_exceed_balance(self):
        purchase = self.purchase(self.project)
        entry = Entry.objects.get(purchase=purchase)
        payload = {
            'amount': '400',
            'date': TODAY,
            'reason': '并发付款',
            **self.reconciliation_data(entry, prepayment=True),
        }
        results = self.together([('finance', f'entries/{entry.pk}/pay/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Payment.objects.get(entry=entry).amount, Decimal('400'))

    def test_concurrent_refunds_cannot_exceed_overpayment(self):
        from apps.business.services.finance import balance, paid

        purchase = self.purchase(self.project)
        entry = Entry.objects.get(purchase=purchase)
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {'amount': '500', 'date': TODAY, 'reason': '预付款', **self.reconciliation_data(entry, prepayment=True)},
        )
        self.post('purchaser', f'purchases/{purchase.pk}/cancel-remainder/', {'reason': '供应商取消'})
        payload = {'amount': '500', 'date': TODAY, 'reason': '退款到账', **self.reconciliation_data(entry)}
        results = self.together([('finance', f'entries/{entry.pk}/refund/', payload)] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        entry.refresh_from_db()
        self.assertEqual((paid(entry), balance(entry)), (Decimal('0'), Decimal('0')))
        self.assertEqual(
            list(Payment.objects.filter(entry=entry).order_by('id').values_list('amount', flat=True)),
            [Decimal('500'), Decimal('-500')],
        )

    def test_receipts_from_different_projects_share_stock_safely(self):
        second_project = self.active_project()
        first = self.purchase(self.project)
        second = self.purchase(second_project, price='20')
        requests = [
            (
                'warehouse',
                f'purchases/{purchase.pk}/receive/',
                {'lines': [{'line': purchase.lines.get().pk, 'quantity': '5'}], 'reason': '不同项目并发入库'},
            )
            for purchase in (first, second)
        ]
        results = self.together(requests)
        self.assertEqual([status for status, _ in results], [200, 200], results)
        stock = Stock.objects.get()
        self.assertEqual((stock.quantity, stock.value), (Decimal('10'), Decimal('600')))

    def test_issues_from_different_projects_cannot_make_stock_negative(self):
        second_project = self.active_project()
        self.post(
            'admin', 'stocks/opening/', {'item': self.item.pk, 'quantity': '5', 'unit_cost': '20', 'reason': '共享库存'}
        )
        stock = Stock.objects.get()
        for project in (self.project, second_project):
            self.post(
                'manager',
                f'projects/{project.pk}/revise-bom/',
                {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '5'}]},
            )
        requests = [
            (
                'warehouse',
                'stocks/issue/',
                {'project': project.pk, 'stock': stock.pk, 'quantity': '4', 'reason': '并发领料'},
            )
            for project in (self.project, second_project)
        ]
        results = self.together(requests)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        stock.refresh_from_db()
        self.assertEqual((stock.quantity, stock.value), (Decimal('1'), Decimal('20')))

    def test_time_across_projects_cannot_exceed_daily_person_limit(self):
        second = self.active_project()
        tasks = [
            self.post(
                'manager',
                'tasks/',
                {'project': project.pk, 'kind': 'design', 'title': '跨项目设计', 'assignee': self.users['member'].pk},
                status=201,
            )['id']
            for project in (self.project, second)
        ]
        results = self.together(
            [
                (
                    'manager',
                    f'tasks/{task}/time/',
                    {'user': self.users['member'].pk, 'date': TODAY, 'hours': '15', 'reason': '并发填报'},
                )
                for task in tasks
            ]
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(sum(TimeEntry.objects.values_list('hours', flat=True)), Decimal('15'))

    def test_concurrent_shipments_cannot_exceed_equipment_quantity(self):
        for kind in ('design', 'assembly', 'test'):
            task = self.post(
                'manager',
                'tasks/',
                {'project': self.project.pk, 'kind': kind, 'title': kind, 'assignee': self.users['member'].pk},
                status=201,
            )['id']
            self.post('manager', f'tasks/{task}/complete/', {'reason': '检查完成'})
        self.post(
            'manager',
            f'projects/{self.project.pk}/revise-bom/',
            {
                'expected_revision': self.bom_version(self.project.pk),
                'lines': [{'item': self.item.pk, 'quantity': '1'}],
            },
        )
        self.post(
            'admin', 'stocks/opening/', {'item': self.item.pk, 'quantity': '1', 'unit_cost': '20', 'reason': '期初'}
        )
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': self.project.pk, 'stock': Stock.objects.get().pk, 'quantity': '1', 'reason': '领料'},
        )
        results = self.together([('manager', f'projects/{self.project.pk}/ship/', {'quantity': 1, 'date': TODAY})] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(Delivery.objects.count(), 1)
        self.assertEqual(Task.objects.filter(kind__in=['install', 'acceptance']).count(), 2)

    def test_concurrent_time_corrections_reverse_original_once(self):
        task = self.post(
            'manager',
            'tasks/',
            {'project': self.project.pk, 'kind': 'design', 'title': '设计', 'assignee': self.users['member'].pk},
            status=201,
        )['id']
        entry = self.post(
            'manager',
            f'tasks/{task}/time/',
            {'user': self.users['member'].pk, 'date': TODAY, 'hours': '3', 'reason': '原填报'},
        )['id']
        results = self.together(
            [('manager', f'time/{entry}/amend/', {'date': TODAY, 'hours': '2', 'reason': '并发更正'})] * 2
        )
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual(TimeEntry.objects.count(), 3)
        self.assertEqual(sum(TimeEntry.objects.values_list('hours', flat=True)), Decimal('2'))
