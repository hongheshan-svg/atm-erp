import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase

from apps.business.models import (
    AcceptanceBill,
    BankMatch,
    BankRecord,
    BillMatch,
    CompanyExpense,
    Entry,
    Payment,
    Project,
)
from apps.business.services import bank_suggest, banking, bill_suggest, bills, smart_reconcile
from apps.core import ai
from apps.core.api import Conflict

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


class SmartReconcileTests(BusinessFixtures, TestCase):
    def setUp(self):
        # 收货和流水使用同一个业务日，避免测试随执行日期变成先付款后收货。
        self.enterContext(freeze_today(TODAY))
        self.setup_business()
        self.project = self.active_project()

    def _review_setting(self, role='finance', *, history=False, enabled=True, status=200):
        self.post(
            'admin',
            'auto-rules/fund_review/',
            {
                'enabled': enabled,
                'actor': self.users[role].pk,
                'options': {'history': history},
            },
            status=status,
        )

    def test_daily_review_scope_no_duplicate_model_or_booking_and_actor_only(self):
        from apps.business.models import ChatItem
        from apps.business.services.autopilot import runner
        from apps.business.services.chat import items

        user = self.users['finance']
        self._review_setting('member', status=400)
        old = self._bank(counterparty='旧单位')
        self._review_setting()
        bank = self._bank(
            counterparty='测试单位', amount=Decimal('37.13'), source={'counterparty_account': '622299991234'}
        )
        bill = self._bill(counterparty='第三方')
        self._bank(counterparty='待查单位', needs_review=True)
        with patch.object(ai, 'status', return_value={'ready': False}), patch.object(ai, 'ask') as model:
            runner.run()
            model.assert_not_called()
        answer = {'item_key': f'bank:{bank.pk}', 'kind': 'non_operating', 'non_operating_kind': 'interest'}
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(
                ai, 'ask', return_value=[{'results': [answer, {**answer, 'item_key': f'bank:{old.pk}'}]}]
            ) as model,
        ):
            runner.run()
            runner.run()
            model.assert_called_once()
            prompt = model.call_args.args[1][0]
            self.assertNotIn('622299991234', prompt)
            self.assertEqual(
                [r['item_key'] for r in json.loads(prompt)['待对账资金记录']], [f'bank:{bank.pk}', f'bill:{bill.pk}']
            )
        self.assertFalse(BankMatch.objects.exists())
        card = ChatItem.objects.get(user=user, kind='ai_reconcile')
        self.assertEqual(len(card.payload['items']), 1)
        settings = next(row for row in self.get('admin', 'auto-rules/')['rules'] if row['name'] == 'fund_review')
        self.assertIsNone(settings['suggested'])
        self.assertEqual(settings['last_analysis']['requested'], 2)
        self.assertEqual(settings['last_analysis']['offered'], 1)
        self.assertIsNone(items.press(self.users['admin'], card.pk, 'ok')[0])
        self.assertTrue(items.press(user, card.pk, 'ok')[2])
        self.assertIsNone(items.press(user, card.pk, 'ok')[0])
        self.assertEqual(BankMatch.objects.get(bank=bank).amount, Decimal('37.13'))
        self.assertFalse(Payment.objects.exists())
        with (
            freeze_today('2028-01-01'),
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', return_value=[{'results': []}]) as model,
        ):
            self._review_setting(history=True)
            runner.run()
            model.assert_called_once()
            self.assertEqual(
                [r['item_key'] for r in json.loads(model.call_args.args[1][0])['待对账资金记录']], [f'bank:{old.pk}']
            )

    def test_daily_review_blocks_outdated_card_and_does_not_bypass_history_setting(self):
        from apps.business.models import ChatItem
        from apps.business.services.autopilot import runner
        from apps.business.services.chat import items

        bank = self._bank(counterparty='测试单位', amount=Decimal('37.13'))
        self._review_setting(history=True)
        answer = {'item_key': f'bank:{bank.pk}', 'kind': 'non_operating', 'non_operating_kind': 'interest'}
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', return_value=[{'results': [answer]}]) as model,
        ):
            runner.run()
            self._bank(counterparty='新增单位')
            with freeze_today('2028-02-01'):
                runner.run()
            model.assert_called_once()
        user = self.users['finance']
        card = ChatItem.objects.get(user=user, kind='ai_reconcile')
        self.assertTrue(items.open_for(user).filter(pk=card.pk).exists())
        self._review_setting(history=False)
        self.assertFalse(items.open_for(user).filter(pk=card.pk).exists())
        self.assertIn('权限', items.press(user, card.pk, 'ok')[1])
        self.assertFalse(BankMatch.objects.exists())

    def test_daily_review_stops_if_source_changes_during_analysis(self):
        from apps.business.models import ChatItem
        from apps.business.services.autopilot import runner

        self._review_setting()
        bank = self._bank(counterparty='测试单位', amount=Decimal('37.13'))

        def changed(*args, **kwargs):
            bank.needs_review = True
            bank.save()
            return [
                {
                    'results': [
                        {'item_key': f'bank:{bank.pk}', 'kind': 'non_operating', 'non_operating_kind': 'interest'}
                    ]
                }
            ]

        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', side_effect=changed) as model,
        ):
            runner.run()
            model.assert_called_once()
        self.assertFalse(ChatItem.objects.filter(kind='ai_reconcile', status=ChatItem.Status.OPEN).exists())
        self.assertFalse(BankMatch.objects.exists())

    def test_daily_review_failure_no_charge_retry_and_no_card(self):
        from apps.business.models import ChatItem
        from apps.business.services.autopilot import runner

        self._review_setting()
        for _ in range(17):
            self._bank(counterparty='新单位')
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', return_value=[{}]) as model,
        ):
            runner.run()
            runner.run()
            model.assert_called_once()
            self.assertEqual(len(json.loads(model.call_args.args[1][0])['待对账资金记录']), 15)
        self.assertFalse(ChatItem.objects.filter(kind='ai_reconcile').exists())
        settings = next(row for row in self.get('admin', 'auto-rules/')['rules'] if row['name'] == 'fund_review')
        self.assertTrue(settings['last_analysis']['failed'])
        self.assertEqual(settings['last_analysis']['offered'], 0)

    def test_same_receivable_conflict_is_advisory_only_on_web_and_daily_card(self):
        from django.utils import timezone

        from apps.business.models import ChatItem
        from apps.business.services.autopilot import runner
        from apps.business.services.chat import items

        self._review_setting(history=True)
        user = self.users['finance']
        expired = items.offer(user, 'ai_reconcile', 'expired', '上次续查', payload={'cursor': 'old', 'items': []})
        ChatItem.objects.filter(pk=expired.pk).update(updated_at=timezone.now() - timedelta(hours=2))
        entry = self._receivable(self.project, '末期应收', 1100)
        bank = self._bank(counterparty='样例代付单位', amount=Decimal('700.00'))
        bill = self._bill(counterparty='背书第三方', amount=Decimal('650.00'))
        answers = [
            {
                'item_key': f'{kind}:{row.pk}',
                'kind': 'allocate',
                'confidence': 'high',
                'allocations': [{'target_id': entry.pk, 'amount': str(row.amount)}],
            }
            for kind, row in [('bank', bank), ('bill', bill)]
        ]
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', return_value=[{'results': answers}]) as model,
        ):
            result = self.post('finance', 'smart-reconcile/ai-analyze/', {})
            self.assertEqual(len(result['suggestions']), 2)
            for suggestion in result['suggestions']:
                self.assertFalse(suggestion['executable'])
                self.assertFalse(suggestion['default_checked'])
                self.assertIn('1350.00', suggestion['warnings'][-1])
            runner.run()
            self.assertEqual(model.call_count, 2)
        card = items.open_for(user).get(kind='ai_reconcile')
        self.assertIn('共用额度不足', card.detail)
        self.assertEqual([b[0] for b in card.buttons], ['no'])
        self.assertEqual(len(card.payload['review']), 2)
        self.assertTrue(items.press(user, card.pk, 'no')[2])
        self.assertFalse(Payment.objects.exists())

    def test_shared_payment_and_expense_limits_are_separate_and_exact_total_is_allowed(self):
        def suggestion(action, amount):
            return {
                'action': action,
                'target': 42,
                'amount_to_apply': amount,
                'items': [{'reconciliation': 42, 'amount': amount}] if action == 'batch' else [],
                'warnings': [],
                'label': '测试',
                'executable': True,
                'default_checked': True,
            }

        rows = [
            suggestion('batch', '30.01'),
            suggestion('company_expense', '45.01'),
            suggestion('batch', '70.00'),
            suggestion('company_expense', '54.99'),
        ]
        candidates = {name: {42: (None, Decimal('100'))} for name in ('reconciliations', 'expenses')}
        smart_reconcile._check_shared_balances(rows, candidates)
        self.assertEqual([row['executable'] for row in rows], [False, True, False, True])
        rows[-1]['amount_to_apply'] = '55.00'
        smart_reconcile._check_shared_balances(rows[1::2], candidates)
        self.assertFalse(rows[1]['default_checked'])
        self.assertFalse(rows[3]['executable'])

    def test_cross_batch_overdraw_rolls_back_connected_rows_but_keeps_independent_success(self):
        one = self._receivable(self.project, '首期测试', 100)
        two = self._receivable(self.project, '二期测试', 150)
        a = self._bank(counterparty='虚构甲', amount=Decimal('70.00'))
        b = self._bank(counterparty='虚构乙', amount=Decimal('100.00'))
        c = self._bill(counterparty='虚构丙', amount=Decimal('100.00'))
        d = self._bank(counterparty='虚构丁', amount=Decimal('37.13'))

        def receive(source, *parts):
            return {
                'source_id': source.pk,
                'source_kind': 'bill' if isinstance(source, AcceptanceBill) else 'bank',
                'remaining': str(source.amount),
                'action': 'allocate',
                'items': [{'entry': e.pk, 'amount': str(amt)} for e, amt in parts],
            }

        payload = {
            'items': [
                receive(a, (one, 70)),
                receive(c, (two, 100)),
                receive(b, (one, 30), (two, 70)),
                {
                    'source_id': d.pk,
                    'source_kind': 'bank',
                    'remaining': '37.13',
                    'action': 'non_operating',
                    'amount_to_apply': '37.13',
                    'kind': 'interest',
                },
            ]
        }
        path = 'smart-reconcile/apply-ai/'
        result = self.post('finance', path, payload)
        self.assertEqual(result['count'], 1, result)
        self.assertEqual(len(result['failed']), 3)
        self.assertTrue(all('共用' in r['reason'] for r in result['failed']))
        self.assertEqual(BankMatch.objects.get().bank_id, d.pk)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(BillMatch.objects.exists())
        payload['items'][1] = receive(c, (two, 80))
        payload['items'].pop()
        applied = self.post('finance', path, payload, key='group-ok')
        self.assertEqual(applied['count'], 3, applied)
        self.assertEqual(self.post('finance', path, payload, key='group-ok'), applied)
        self.assertEqual(bills.remaining(c), Decimal('20.00'))
        self.assertEqual(sum(row.amount for row in Payment.objects.filter(entry=two)), Decimal('150.00'))

    def test_ai_non_operating_preserves_amount_and_checks_direction_on_confirm(self):
        bank = self._bank(counterparty='测试单位', amount=Decimal('37.13'))
        response = {'item_key': f'bank:{bank.pk}', 'kind': 'non_operating', 'non_operating_kind': 'interest'}
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试模型'}),
            patch.object(ai, 'ask', return_value=[{'results': [response]}]),
        ):
            suggestions = self.post('finance', 'smart-reconcile/ai-analyze/', {'scope': 'bank'})['suggestions']
        self.assertEqual(len(suggestions), 1)
        row = suggestions[0]
        self.assertEqual(row['amount_to_apply'], '37.13')
        path = 'smart-reconcile/apply-ai/'
        for invalid in ({'kind': 'bank_fee'}, {'amount_to_apply': '37.12'}):
            self.assertEqual(self.post('finance', path, {'items': [{**row, **invalid}]})['count'], 0)
        self.assertEqual(self.post('finance', path, {'items': [row]})['count'], 1)
        self.assertEqual(self.post('finance', path, {'items': [row]})['count'], 0)
        self.assertEqual(BankMatch.objects.get(bank=bank).amount, Decimal('37.13'))

    def _bank(self, **kwargs):
        defaults = {
            'date': date.fromisoformat(TODAY),
            'account': '622200010001',
            'reference': f'REF-{uuid.uuid4().hex[:12]}',
            'counterparty': self.customer.name,
            'amount': Decimal('1000.00'),
            'reason': '测试流水',
            'created_by': self.users['finance'],
            'updated_by': self.users['finance'],
        }
        defaults.update(kwargs)
        return BankRecord.objects.create(**defaults)

    def _bill(self, **kwargs):
        defaults = {
            'bill_type': AcceptanceBill.BillType.BANK,
            'direction': AcceptanceBill.Direction.IN,
            'bill_no': f'539{uuid.uuid4().int % 10**27:027d}',
            'amount': Decimal('1000.00'),
            'trade_date': date.fromisoformat(TODAY),
            'counterparty': self.customer.name,
            'created_by': self.users['finance'],
            'updated_by': self.users['finance'],
        }
        defaults.update(kwargs)
        return AcceptanceBill.objects.create(**defaults)

    def _receivable(self, project, title, amount):
        return Entry.objects.create(
            project=project,
            kind='receivable',
            title=title,
            amount=Decimal(str(amount)),
            due_date=date.fromisoformat(TODAY),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )

    def _confirmed_payable(self, project, price='100', qty='5'):
        po = self.purchase(project, price=price, qty=qty)
        self.post(
            'warehouse',
            f'purchases/{po.pk}/receive/',
            {'lines': [{'line': po.lines.get().pk, 'quantity': qty}], 'reason': '收货核对'},
        )
        total = f'{Decimal(price) * Decimal(qty):.2f}'
        rec = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': po.entry.pk,
                'kind': 'settlement',
                'counterparty_balance': total,
                'approved_amount': total,
                'basis': '结算',
                'reason': '对账',
            },
            status=201,
        )
        self.post('finance', f'reconciliations/{rec["id"]}/confirm/', {'reason': '确认'})
        return po, rec['id']

    def _registered_parts(self, source, values=('300', '700')):
        bank = isinstance(source, BankRecord)
        rows = []
        for project, value in zip([self.project, self.active_project()], values, strict=True):
            entry = self._receivable(project, '分项目收款', value)
            result = self.post(
                'finance',
                f'entries/{entry.pk}/pay/',
                {
                    'amount': value,
                    'date': TODAY,
                    'reason': '财务先登记',
                    'method': 'bank' if bank else source.bill_type,
                    'account': source.account,
                    'reference': source.reference if bank else source.reference_code,
                },
            )
            rows.append(result['id'])
        return rows

    def test_one_transfer_matches_all_registered_projects_without_new_payments(self):
        bank = self._bank()
        ids = self._registered_parts(bank)
        found = bank_suggest.suggest(bank)
        self.assertEqual(found['action'], 'match_registered')
        self.assertIsNone(found['project'])
        self.assertEqual([row['payment'] for row in found['items']], ids)
        path = 'bank-records/confirm-suggestions/'
        self.post('purchaser', path, {'ids': [bank.pk]}, status=403)
        result = self.post('finance', path, {'ids': [bank.pk]})
        self.assertEqual(result['count'], 1, result)
        self.assertEqual(set(bank.matches.values_list('payment_id', flat=True)), set(ids))
        self.assertEqual(banking.remaining(bank), 0)
        self.assertFalse(self.post('finance', path, {'ids': [bank.pk]})['count'])
        self.assertEqual(Payment.objects.count(), 2)

    def test_group_same_summary_different_payment_cannot_be_confirmed_from_old_card(self):
        from apps.business.models import ChatItem
        from apps.business.services.chat import items, reconcile

        bank = self._bank()
        self._registered_parts(bank)
        user = self.users['finance']
        reconcile.request(user, '匹配银行流水')
        card = ChatItem.objects.get(user=user, kind='reconcile')
        found = bank_suggest.suggest(bank)
        swapped = {**found, 'items': [{**row, 'payment': row['payment'] + 1000} for row in found['items']]}
        with patch.object(bank_suggest, 'suggest', return_value=swapped):
            _, result, _ = items.press(user, card.pk, 'ok')
            self.assertIn('已经变化', result)
            actual = bank_suggest.auto_apply(
                user, 'changed', {'ids': [bank.pk]}, expected={bank.pk: card.payload['bank'][0][-1]}
            )
            self.assertIn('分摊发生变化', actual['failed'][0]['reason'])
        self.assertFalse(BankMatch.objects.exists())

    def test_bill_group_keeps_original_payments_and_rejects_ambiguous_subranges(self):
        bill = self._bill()
        ids = self._registered_parts(bill)
        self.assertEqual(bill_suggest.suggest(bill)['action'], 'match_registered')
        self._bill(bill_no=bill.bill_no, sub_range='1-2')
        self.assertIsNone(bill_suggest.suggest(bill))
        self.assertFalse(BillMatch.objects.exists())
        other = self._bill(sub_range='1-2')
        more = self._registered_parts(other)
        result = self.post('finance', 'acceptance-bills/confirm-suggestions/', {'ids': [other.pk]})
        self.assertEqual(result['count'], 1, result)
        self.assertEqual(set(other.matches.values_list('payment_id', flat=True)), set(more))
        self.assertEqual(bills.remaining(other), 0)
        self.assertEqual(set(Payment.objects.values_list('pk', flat=True)), set(ids + more))

    def test_group_rechecks_all_references_and_rolls_back_on_second_error(self):
        bank = self._bank()
        self._registered_parts(bank)
        found = bank_suggest.suggest(bank)
        original = banking.match
        calls = []

        def fail_second(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 2:
                raise Conflict('第二笔冲突')
            return original(*args, **kwargs)

        with patch.object(banking, 'match', side_effect=fail_second), self.assertRaises(Conflict):
            bank_suggest.apply(self.users['finance'], 'rolled-back', bank, found, '测试')
        self.assertEqual(len(calls), 2)
        self.assertFalse(BankMatch.objects.exists())
        self.assertEqual(Payment.objects.count(), 2)
        BankRecord.objects.filter(pk=bank.pk).update(project=self.project)
        with self.assertRaises(Conflict):
            bank_suggest.apply(self.users['finance'], 'stale', bank, found, '测试')
        self.assertFalse(BankMatch.objects.exists())

    def test_settled_supplier_payments_are_matched_without_paying_again(self):
        bank = self._bank(amount=Decimal('-1000'), counterparty=self.supplier.name)
        for project in [self.project, self.active_project()]:
            order, rec_id = self._confirmed_payable(project)
            self.post(
                'finance',
                f'entries/{order.entry.pk}/pay/',
                {
                    'date': TODAY,
                    'amount': '500',
                    'method': 'bank',
                    'account': bank.account,
                    'reference': bank.reference,
                    'reason': '已付款',
                    'reconciliation': rec_id,
                },
            )
        found = bank_suggest.suggest(bank)
        self.assertTrue(found['sure'])
        self.assertEqual(found['action'], 'match_registered')
        uncertain = self._bank(amount=Decimal('-200'), counterparty='其他')
        self.assertIsNone(bank_suggest.suggest(uncertain))
        bank_suggest.apply(self.users['finance'], 'registered-out', bank, found, '核对')
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(banking.remaining(bank), 0)

    def test_registered_mismatch_cannot_fall_through_to_ai_or_expenses(self):
        bank = self._bank()
        self._registered_parts(bank, ('300', '600'))
        self.assertIsNone(bank_suggest.suggest(bank))
        with patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}), patch.object(ai, 'ask') as model:
            report = self.post('finance', 'smart-reconcile/ai-analyze/', {'scope': 'bank'})
            model.assert_not_called()
        self.assertEqual(report['registered_review'], 1)
        result = self.post(
            'finance',
            'smart-reconcile/apply-ai/',
            {
                'items': [
                    {
                        'source_kind': 'bank',
                        'source_id': bank.pk,
                        'remaining': '1000',
                        'action': 'non_operating',
                        'amount_to_apply': '1000',
                        'kind': 'interest',
                    }
                ]
            },
        )
        self.assertEqual(result['count'], 0)
        self.assertFalse(BankMatch.objects.exists())

    def test_ai_prefers_matching_amount_before_limiting_the_candidate_pool(self):
        self._receivable(self.project, '旧款', '500')
        target = self._receivable(self.project, '本次回款', '750')
        source = {
            'incoming': True,
            'kind': 'bank',
            'project_id': None,
            'remaining': Decimal('750'),
            'counterparty': self.customer.name,
        }
        with patch.object(smart_reconcile, 'AI_MAX_CANDIDATES', 1):
            candidates = smart_reconcile._build_ai_candidates([source])
        self.assertEqual(list(candidates['receivables']), [target.pk])

    def test_wecom_never_confirms_hidden_allocations_or_truncated_suggestions(self):
        from apps.business.models import ChatItem
        from apps.business.services.chat import items, reconcile

        row = {
            'source_kind': 'bank',
            'source_id': 1,
            'action': 'allocate',
            'executable': True,
            'remaining': '400.00',
            'date': TODAY,
            'counterparty': '虚构客户',
            'confidence': 'medium',
            'match_type': '代付',
            'reason': '核对摘要',
            'warnings': ['请确认代付关系'],
            'items': [{'entry': n, 'amount': '100.00', 'label': f'第{n}个项目'} for n in range(1, 5)],
        }
        oversized = {**row, 'source_id': 2, 'items': [{'entry': 9, 'label': '明细' * 2100, 'amount': '400'}]}
        result = {'ai_ready': True, 'suggestions': [row, oversized], 'message': '测试'}
        user = self.users['finance']
        with patch.object(smart_reconcile, 'ai_analyze', return_value=result):
            reconcile.ai_request(user, '用AI对账')
        card = ChatItem.objects.get(user=user, kind='ai_reconcile')
        self.assertEqual([r['source_id'] for r in card.payload['items']], [1])
        self.assertIn('\n→ 第4个项目 · ¥100.00\n依据：', card.detail)
        self.assertIn('未包含在本次确认', card.detail)
        self.assertIn('第 1 笔（虚构客户）', items.format_wecom_markdown(card.detail, title=card.title))
        self.assertIn('1 笔', card.title)

    def test_chat_can_continue_without_creating_a_payment(self):
        from apps.business.models import ChatItem
        from apps.business.services.chat import inbound, items, reconcile

        user = self.users['finance']
        first = {'ai_ready': True, 'suggestions': [], 'message': '第一批', 'analyzed_count': 1, 'next_cursor': 'resume'}
        second = {**first, 'message': '第二批', 'next_cursor': ''}
        with patch.object(smart_reconcile, 'ai_analyze', side_effect=[first, second]) as analyze:
            reconcile.ai_request(user, '用AI对账银行流水')
            card = ChatItem.objects.get(user=user, kind='ai_reconcile')
            self.assertIsNone(items.press(self.users['purchaser'], card.pk, 'next')[0])
            item, _, done = items.press(user, card.pk, 'next')
            self.assertTrue(done)
            self.assertIn('第二批', inbound._after(user, item, 'next'))
            self.assertEqual(analyze.call_args.args[1]['cursor'], 'resume')
            self.assertEqual(analyze.call_args.args[1]['scope'], 'bank')
            self.assertIsNone(items.press(user, card.pk, 'next')[0])
            self.assertEqual(analyze.call_count, 2)
        self.assertFalse(Payment.objects.exists())

    def test_ai_pages_cover_bank_and_bills_with_scope_and_without_duplicates(self):
        banks = [self._bank(counterparty='代付公司') for _ in range(4)]
        bill = self._bill(counterparty='第三方')
        seen = []

        def answer(_, content, *args, **kwargs):
            page = json.loads(content[0])['待对账资金记录']
            seen.extend(r['item_key'] for r in page)
            return [{'results': []}]

        path = 'smart-reconcile/ai-analyze/'
        with (
            patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}),
            patch.object(ai, 'ask', side_effect=answer),
            patch.object(smart_reconcile, 'AUTO_LIMIT', 2),
        ):
            page = self.post('finance', path, {'limit': 2})
            self.assertEqual(seen, [f'bank:{banks[-1].pk}', f'bill:{bill.pk}'])
            for payload in [{'scope': 'bank'}, {'project': self.project.pk}]:
                self.post('finance', path, {**payload, 'cursor': page['next_cursor']}, status=400)
            self.post('purchaser', path, {'cursor': page['next_cursor']}, status=403)
            self.post('finance', path, {'cursor': page['next_cursor'] + 'X'}, status=400)
            for _ in range(4):
                if not page['next_cursor']:
                    break
                page = self.post('finance', path, {'limit': 2, 'cursor': page['next_cursor']})
        self.assertFalse(page['next_cursor'])
        self.assertEqual(len(seen), 5)
        self.assertSetEqual(set(seen), {f'bank:{row.pk}' for row in banks} | {f'bill:{bill.pk}'})

    def test_ai_duplicate_answers_and_permission_revocation_do_not_offer_a_match(self):
        bank = self._bank(counterparty='外部单位')
        answer = {'item_key': f'bank:{bank.pk}', 'kind': 'non_operating', 'non_operating_kind': 'interest'}
        path = 'smart-reconcile/ai-analyze/'

        def revoke(*args, **kwargs):
            user = self.users['finance']
            type(user).objects.filter(pk=user.pk).update(is_active=False)
            return [{'results': [answer]}]

        with patch.object(ai, 'status', return_value={'ready': True, 'name': '测试'}):
            with patch.object(ai, 'ask', return_value=[{'results': [answer, answer]}]):
                self.assertFalse(self.post('finance', path, {})['suggestions'])
            with patch.object(ai, 'ask', side_effect=revoke):
                self.post('finance', path, {}, status=403)
        self.assertFalse(BankMatch.objects.exists())

    def test_layer1_cross_project_receivable_and_pending_reconciliation_guidance(self):
        # 1) 同一客户跨两个项目的未结应收合计精确匹配（allocate_multi）
        project2 = Project.objects.create(
            code='P-CROSS-2',
            name='二期自动化产线',
            customer=self.customer,
            manager=self.users['manager'],
            status='active',
            created_by=self.users['manager'],
            updated_by=self.users['manager'],
        )
        e1 = self._receivable(self.project, '一期尾款', '1200.00')
        e2 = self._receivable(project2, '二期首付款', '1800.00')
        b_cross = self._bank(counterparty=self.customer.name, amount=Decimal('3000.00'), reason='两项目合并打款')

        # 2) 供应商采购应付尚未生成/确认对账单 → 只给待对账指引，绝不绕过「付款先对账」
        po_unrec = self.purchase(self.project, price='200', qty='4')
        self.post(
            'warehouse',
            f'purchases/{po_unrec.pk}/receive/',
            {'lines': [{'line': po_unrec.lines.get().pk, 'quantity': '4'}], 'reason': '收货核对'},
        )
        b_pending_po = self._bank(counterparty=self.supplier.name, amount=Decimal('-800.00'), reason='货款')

        # 3) 已有草稿对账单但尚未确认 → 给待确认对账单指引
        po_draft = self.purchase(self.project, price='150', qty='2')
        self.post(
            'warehouse',
            f'purchases/{po_draft.pk}/receive/',
            {'lines': [{'line': po_draft.lines.get().pk, 'quantity': '2'}], 'reason': '收货核对'},
        )
        self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': po_draft.entry.pk,
                'kind': 'settlement',
                'counterparty_balance': '300.00',
                'approved_amount': '300.00',
                'basis': '结算',
                'reason': '草稿对账',
            },
            status=201,
        )
        b_pending_draft = self._bank(counterparty=self.supplier.name, amount=Decimal('-300.00'), reason='货款2')

        preview = self.get('finance', 'bank-records/auto-apply/')
        self.assertEqual(preview['ready_count'], 1)
        self.assertEqual(preview['ready'][0]['id'], b_cross.pk)
        self.assertEqual(preview['ready'][0]['action'], 'allocate_multi')
        self.assertEqual(preview['pending_reconciliation_count'], 2)
        pending_ids = {row['id'] for row in preview['pending_reconciliation']}
        self.assertEqual(pending_ids, {b_pending_po.pk, b_pending_draft.pk})

        res = self.post('finance', 'bank-records/auto-apply/', {})
        self.assertEqual(res['count'], 1)
        self.assertEqual(banking.remaining(b_cross), Decimal('0.00'))
        self.assertEqual(Payment.objects.filter(entry=e1).count(), 1)
        self.assertEqual(Payment.objects.filter(entry=e2).count(), 1)
        # 未确认对账单的两笔支出必须保持未核销
        self.assertEqual(banking.remaining(b_pending_po), Decimal('800.00'))
        self.assertEqual(banking.remaining(b_pending_draft), Decimal('300.00'))

    def test_layer1_learned_counterparty_alias_from_confirmed_history(self):
        # 首次人工认领一笔「代付方」户名流水后，规则层自动学习该代付户名映射，后续流水和承兑汇票免 AI 直接命中
        e_old = self._receivable(self.project, '历史首付款', '500.00')
        b_old = self._bank(counterparty='客户集团财务结算中心', amount=Decimal('500.00'), reason='代付首付款')
        self.post(
            'finance',
            f'bank-records/{b_old.pk}/allocate/',
            {'entry': e_old.pk, 'amount': '500.00', 'reason': '人工确认代付'},
        )

        e_next = self._receivable(self.project, '二期进度款', '750.00')
        b_next = self._bank(counterparty='客户集团财务结算中心', amount=Decimal('750.00'), reason='代付进度款')
        found = bank_suggest.suggest(b_next)
        self.assertIsNotNone(found)
        self.assertEqual(found['action'], 'allocate')
        self.assertTrue(found['sure'])
        self.assertEqual(found['target'], e_next.pk)
        self.assertIn('曾认领/核销到', found['basis'])

        # 承兑汇票也能共享该历史户名学习结果
        e_bill = self._receivable(self.project, '三期票据款', '620.00')
        bl_next = self._bill(counterparty='客户集团财务结算中心', amount=Decimal('620.00'))
        bill_preview = self.get('finance', 'acceptance-bills/auto-apply/')
        self.assertEqual(bill_preview['ready_count'], 1)
        self.assertEqual(bill_preview['ready'][0]['id'], bl_next.pk)
        self.post('finance', 'acceptance-bills/auto-apply/', {})
        self.assertEqual(bills.remaining(bl_next), Decimal('0.00'))
        self.assertEqual(Payment.objects.filter(entry=e_bill).count(), 1)

    def test_joint_payment_before_receipt_is_never_auto_booked(self):
        self._confirmed_payable(self.project)
        self._bank(
            date=date.fromisoformat(TODAY) - timedelta(days=1),
            counterparty=self.supplier.name,
            amount=Decimal('-200.00'),
        )
        self._bill(direction=AcceptanceBill.Direction.OUT, counterparty=self.supplier.name, amount=Decimal('300.00'))
        combo = self.get('finance', 'smart-reconcile/overview/')['combos']
        self.assertEqual(combo['ready_count'], 0)
        self.assertIn('早于首次有效收货', combo['doubt'][0]['doubt'])
        self.assertEqual(self.post('finance', 'smart-reconcile/apply-combos/', {})['count'], 0)
        self.assertFalse(Payment.objects.exists())

    def test_joint_amount_may_be_one_or_several_receivables(self):
        for amount in ('10800', '5000', '5800'):
            self._receivable(self.project, '设备款', amount)
        self._bank(amount=Decimal('4800'))
        self._bill(amount=Decimal('6000'))
        self.assertEqual(self.post('finance', 'smart-reconcile/apply-combos/', {})['count'], 0)
        self.assertFalse(Payment.objects.exists())

    def test_joint_payment_cannot_reuse_registered_bill_or_bank_reference(self):
        self._receivable(self.project, '设备款', '10800')
        other = self._receivable(self.project, '往期收款', '700')
        bank = self._bank(amount=Decimal('4800'))
        bill = self._bill(amount=Decimal('6000'))
        for ref, method, account in [
            (bill.bill_no, bill.bill_type, bill.account),
            (bank.reference, 'transfer', bank.account),
        ]:
            with self.subTest(method=method), transaction.atomic():
                Payment.objects.create(
                    entry=other,
                    amount='200',
                    date=bank.date,
                    method=method,
                    account=account,
                    reference=ref,
                    reason='手工登记',
                    created_by=self.users['finance'],
                )
                self.assertEqual(self.post('finance', 'smart-reconcile/apply-combos/', {})['count'], 0)
                self.assertEqual(Payment.objects.count(), 1)
                transaction.set_rollback(True)

    def test_partial_candidate_window_cannot_prove_uniqueness(self):
        from apps.business.services import smart_reconcile

        self._receivable(self.project, '设备款', '10800')
        self._bank(amount=Decimal('4800'))
        self._bank(amount=Decimal('4800'))
        self._bill(amount=Decimal('6000'))
        result = smart_reconcile.combo_candidates(limit=1)
        self.assertFalse(result['ready'])
        self.assertIn('范围', result['doubt'][0]['doubt'])

    def test_layer1_joint_bank_and_bill_combo_for_receivable_and_payable(self):
        # 1) 销售应收：应收 10800 = 银行转入 4800 + 银承收票 6000（避免与默认 10000 合同款重额）
        e_sale = self._receivable(self.project, '设备发货款', '10800.00')
        b_in = self._bank(
            date=date.fromisoformat(TODAY) - timedelta(days=3),
            counterparty=self.customer.name,
            amount=Decimal('4800.00'),
            reason='现金部分',
        )
        bl_in = self._bill(
            direction=AcceptanceBill.Direction.IN,
            counterparty=self.customer.name,
            amount=Decimal('6000.00'),
            trade_date=date.fromisoformat(TODAY),
        )

        # 2) 采购应付：两张已确认对账单 500 + 300 = 800；银行付出 350 + 银承付票 450
        _, rec1 = self._confirmed_payable(self.project, price='100', qty='5')
        _, rec2 = self._confirmed_payable(self.project, price='100', qty='3')
        b_out = self._bank(counterparty=self.supplier.name, amount=Decimal('-350.00'), reason='付款现金部分')
        bl_out = self._bill(
            direction=AcceptanceBill.Direction.OUT,
            counterparty=self.supplier.name,
            amount=Decimal('450.00'),
        )

        # 非财务无权访问 smart-reconcile
        self.assertEqual(self.clients['purchaser'].get('/api/business/smart-reconcile/overview/').status_code, 403)
        self.post('purchaser', 'smart-reconcile/apply-combos/', {}, status=403)

        ov = self.get('finance', 'smart-reconcile/overview/')
        self.assertEqual(ov['combos']['ready_count'], 2)
        self.assertEqual(ov['combos']['doubt_count'], 0)
        directions = {c['direction'] for c in ov['combos']['ready']}
        self.assertEqual(directions, {'in', 'out'})

        # 银行流水预览也透出联合结算信息
        bank_preview = self.get('finance', 'bank-records/auto-apply/')
        self.assertEqual(bank_preview['combo_ready_count'], 2)

        # 一键执行联合结算核销
        applied = self.post('finance', 'smart-reconcile/apply-combos/', {})
        self.assertEqual(applied['count'], 2)
        self.assertEqual(applied['failed'], [])

        self.assertEqual(banking.remaining(b_in), Decimal('0.00'))
        self.assertEqual(bills.remaining(bl_in), Decimal('0.00'))
        self.assertEqual(banking.remaining(b_out), Decimal('0.00'))
        self.assertEqual(bills.remaining(bl_out), Decimal('0.00'))
        self.assertEqual(
            sum((p.amount for p in Payment.objects.filter(entry=e_sale)), Decimal('0.00')),
            Decimal('10800.00'),
        )
        self.assertEqual(
            sum((p.amount for p in Payment.objects.filter(reconciliation_id=rec1)), Decimal('0.00')),
            Decimal('500.00'),
        )
        self.assertEqual(
            sum((p.amount for p in Payment.objects.filter(reconciliation_id=rec2)), Decimal('0.00')),
            Decimal('300.00'),
        )

    def test_layer2_and_layer3_ai_analyze_validation_apply_and_feedback_learning(self):
        # 权限拦截
        self.post('sales_manager', 'smart-reconcile/ai-analyze/', {}, status=403)
        self.post('sales_manager', 'smart-reconcile/apply-ai/', {'items': []}, status=403)

        # 未启用 AI 时平滑降级返回 ai_ready=False
        with patch.object(
            ai, 'status', return_value={'ready': False, 'documents': False, 'name': '', 'document_name': ''}
        ):
            res_off = self.post('finance', 'smart-reconcile/ai-analyze/', {})
            self.assertFalse(res_off['ai_ready'])
            self.assertEqual(res_off['suggestions'], [])

        # 构造多类复杂实务场景：
        # A) 个人/子公司代付 + 部分收款拆分（到账 3000 拆分冲抵两笔应收 2000 + 1000，原应收2为 1500）
        e_r1 = self._receivable(self.project, '预付款', '2000.00')
        e_r2 = self._receivable(self.project, '发货款', '1500.00')
        b_alias = self._bank(
            counterparty='王总个人代付', amount=Decimal('3000.00'), reason='代付客户预付款及部分发货款'
        )

        # B) 承兑汇票背书转手（对手方为第三方，出票人是客户）
        e_r3 = self._receivable(self.project, '验收尾款', '4200.00')
        bl_endorsed = self._bill(
            direction=AcceptanceBill.Direction.IN,
            counterparty='背书中间贸易商',
            drawer=self.customer.name,
            amount=Decimal('4200.00'),
            note='客户验收尾款背书票',
        )

        # C) 采购应付已确认对账单，但银行实际付到与供应商档案尾号不同的账号 → 必须加风险提醒并降级默认不勾选
        self.supplier.bank_account = '622299991111'
        self.supplier.save(update_fields=['bank_account'])
        _, rec_id = self._confirmed_payable(self.project, price='250', qty='2')
        b_sup_wrong_acc = self._bank(
            counterparty='供应商简称办事处',
            amount=Decimal('-500.00'),
            reason='货款结算',
            source={'counterparty_account': '622288887777'},
        )

        # D) 采购应付尚未对账 → AI 给出 pending_reconciliation 指引（不可直接入账）
        po_unrec = self.purchase(self.project, price='300', qty='3')
        b_sup_unrec = self._bank(counterparty='供应商简称办事处2', amount=Decimal('-900.00'), reason='900元货款')

        # E) 公司费用 + 幻觉/超额/错误方向测试项
        exp = CompanyExpense.objects.create(
            category=CompanyExpense.Category.OFFICE,
            title='园区宽带年费',
            amount=Decimal('1200.00'),
            date=date.fromisoformat(TODAY),
            payee='电信宽带专户',
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        b_exp = self._bank(counterparty='中国电信苏州分公司', amount=Decimal('-1200.00'), reason='光纤宽带服务费')
        b_bad = self._bank(counterparty='未知单位', amount=Decimal('999.00'), reason='超额幻觉测试')

        mocked_ai_answer = [
            {
                'results': [
                    {
                        'item_key': f'bank:{b_alias.pk}',
                        'kind': 'allocate',
                        'partner_id': self.customer.pk,
                        'allocations': [
                            {'target_id': e_r1.pk, 'amount': '2000.00'},
                            {'target_id': e_r2.pk, 'amount': '1000.00'},
                        ],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '代付/部分收款拆分',
                        'reason': '摘要写明代付客户预付款及部分发货款，冲抵2000与1000',
                        'warnings': [],
                    },
                    {
                        'item_key': f'bill:{bl_endorsed.pk}',
                        'kind': 'allocate',
                        'partner_id': self.customer.pk,
                        'allocations': [{'target_id': e_r3.pk, 'amount': '4200.00'}],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '承兑背书识别',
                        'reason': '出票人为客户且备注写明验收尾款，金额一致',
                        'warnings': [],
                    },
                    {
                        'item_key': f'bank:{b_sup_wrong_acc.pk}',
                        'kind': 'batch',
                        'partner_id': self.supplier.pk,
                        'allocations': [{'target_id': rec_id, 'amount': '500.00'}],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '户名简称识别',
                        'reason': '户名为供应商简称且金额与已确认对账单一致',
                        'warnings': [],
                    },
                    {
                        'item_key': f'bank:{b_sup_unrec.pk}',
                        'kind': 'pending_reconciliation',
                        'partner_id': self.supplier.pk,
                        'allocations': [{'target_id': po_unrec.entry.pk, 'amount': '900.00'}],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '待先对账',
                        'reason': '对应采购单尚未确认付款对账单',
                        'warnings': [],
                    },
                    {
                        'item_key': f'bank:{b_exp.pk}',
                        'kind': 'company_expense',
                        'partner_id': None,
                        'allocations': [{'target_id': exp.pk, 'amount': '1200.00'}],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '公司费用识别',
                        'reason': '电信光纤年费对应宽带年费 1200 元',
                        'warnings': [],
                    },
                    # 幻觉/超额项：目标 ID 编造或超余额，第三层必须拦截丢弃！
                    {
                        'item_key': f'bank:{b_bad.pk}',
                        'kind': 'allocate',
                        'partner_id': self.customer.pk,
                        'allocations': [{'target_id': e_r1.pk, 'amount': '5000.00'}],
                        'non_operating_kind': '',
                        'confidence': 'high',
                        'match_type': '超额测试',
                        'reason': '超额',
                        'warnings': [],
                    },
                ]
            }
        ]

        with (
            patch.object(
                ai, 'status', return_value={'ready': True, 'documents': False, 'name': '测试模型', 'document_name': ''}
            ),
            patch.object(ai, 'ask', return_value=mocked_ai_answer),
        ):
            analyzed = self.post('finance', 'smart-reconcile/ai-analyze/', {'scope': 'both'})

        self.assertTrue(analyzed['ai_ready'])
        by_key = {row['key']: row for row in analyzed['suggestions']}
        # 幻觉/超额项必须被第三层完全过滤
        self.assertNotIn(f'ai:bank:{b_bad.pk}', by_key)
        self.assertEqual(len(by_key), 5)

        # A) 代付户名与客户不同 → 自动注入风险提示，默认不勾选（由财务核实后勾选）
        s_alias = by_key[f'ai:bank:{b_alias.pk}']
        self.assertTrue(s_alias['executable'])
        self.assertFalse(s_alias['default_checked'])
        self.assertTrue(any('代付' in w for w in s_alias['warnings']))

        # C) 供应商账号尾号不一致 → 降级为 medium 且默认不勾选，含尾号告警
        s_sup = by_key[f'ai:bank:{b_sup_wrong_acc.pk}']
        self.assertEqual(s_sup['confidence'], 'medium')
        self.assertFalse(s_sup['default_checked'])
        self.assertTrue(any('尾号 1111' in w for w in s_sup['warnings']))

        # D) 待对账指引 → executable=False，不能直接确认入账
        s_unrec = by_key[f'ai:bank:{b_sup_unrec.pk}']
        self.assertFalse(s_unrec['executable'])
        self.assertEqual(s_unrec['guidance_link'], '/finance?section=entries')

        # E) 即便模型高置信，收款户名不一致也不能默认勾选。
        s_exp = by_key[f'ai:bank:{b_exp.pk}']
        self.assertFalse(s_exp['default_checked'])
        self.assertIn('户名', ''.join(s_exp['warnings']))

        # 财务勾选 A、B、C、E 批量确认入账
        confirm_items = [
            {
                'source_kind': s['source_kind'],
                'source_id': s['source_id'],
                'remaining': s['remaining'],
                'action': s['action'],
                'target': s['target'],
                'kind': s.get('kind', ''),
                'amount_to_apply': s.get('amount_to_apply', ''),
                'items': s['items'],
                'reason': s['reason'],
            }
            for s in (s_alias, by_key[f'ai:bill:{bl_endorsed.pk}'], s_sup, s_exp)
        ]
        stale = {**confirm_items[0], 'remaining': '0.01'}
        denied = self.post('finance', 'smart-reconcile/apply-ai/', {'items': [stale]})
        self.assertEqual(denied['count'], 0)
        self.assertIn('余额', denied['failed'][0]['reason'])
        applied = self.post('finance', 'smart-reconcile/apply-ai/', {'items': confirm_items}, key='ai-once')
        replay = self.post('finance', 'smart-reconcile/apply-ai/', {'items': confirm_items}, key='ai-once')
        self.assertEqual(applied, replay)
        self.assertEqual(applied['count'], 4)
        self.assertEqual(applied['failed'], [])

        self.assertEqual(banking.remaining(b_alias), Decimal('0.00'))
        self.assertEqual(bills.remaining(bl_endorsed), Decimal('0.00'))
        self.assertEqual(banking.remaining(b_sup_wrong_acc), Decimal('0.00'))
        self.assertEqual(banking.remaining(b_exp), Decimal('0.00'))
        self.assertTrue(BankMatch.objects.filter(bank=b_exp, company_expense=exp).exists())
        self.assertTrue(BillMatch.objects.filter(bill=bl_endorsed).exists())
        # 确认后应收 e_r2 应正好剩 500.00（1500 - 1000）
        paid_r2 = sum((p.amount for p in Payment.objects.filter(entry=e_r2)), Decimal('0.00'))
        self.assertEqual(paid_r2, Decimal('1000.00'))

        # 闭环反哺学习：财务确认过「王总个人代付」后，下一笔 500 元尾款免 AI 直接命中规则层！
        b_alias_again = self._bank(counterparty='王总个人代付', amount=Decimal('500.00'), reason='余款')
        learned_found = bank_suggest.suggest(b_alias_again)
        self.assertIsNotNone(learned_found)
        self.assertTrue(learned_found['sure'])
        self.assertEqual(learned_found['action'], 'allocate')
        self.assertEqual(learned_found['target'], e_r2.pk)
