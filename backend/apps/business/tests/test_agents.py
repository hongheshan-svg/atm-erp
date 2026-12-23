"""岗位助手框架：负责人、数据范围、去重失效、确认执行和运行隔离。"""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.business.models import AgentRun, AgentSetting, AgentSuggestion, PurchaseOrder
from apps.business.services.agents import registry, runner
from apps.business.services.agents.base import Suggestion
from apps.core.models import AuditLog

from .agent_fixtures import AgentFixtures
from .test_commercial_chain import ConcurrencyHelpers


def reminder(**values):
    return Suggestion(**{'kind': 'chase', 'key': 'k1', 'title': '提醒', 'reason': '原因', **values})


def collecting(name, *items, error=None):
    """把某个助手的取数换成固定结果。"""

    def collect(user, today):
        if error:
            raise error
        return list(items)

    return patch.dict(registry.AGENTS, {name: replace(registry.AGENTS[name], collect=collect)})


class AgentFrameworkTests(AgentFixtures, TestCase):
    def setUp(self):
        self.setup_business()

    def test_disabled_by_default_and_owner_must_hold_the_role(self):
        self.assertFalse(self.mine()['enabled'])
        self.check(status=403)
        rows = {row['name']: row for row in self.get('admin', 'agents/settings/')['agents']}
        self.assertFalse(rows['purchasing']['enabled'])
        self.assertIn(self.users['purchaser'].pk, [c['id'] for c in rows['purchasing']['candidates']])
        self.assertNotIn(self.users['warehouse'].pk, [c['id'] for c in rows['purchasing']['candidates']])
        self.enable(role='warehouse', status=400)
        self.enable(role='admin', status=400)
        self.post('admin', 'agents/settings/nothing/', {'enabled': False, 'owner': None}, status=404)
        for role in ('purchaser', 'manager', 'general_manager'):
            self.get(role, 'agents/settings/', status=403)
            self.post(role, 'agents/settings/purchasing/', {'enabled': True}, status=403)

    def test_only_the_owner_sees_and_handles_suggestions(self):
        self.enable()
        with collecting('purchasing', reminder()):
            self.check()
        row = self.suggestion('chase')
        self.assertEqual(len(self.mine()['items']), 1)
        for role in ('purchase_manager', 'admin', 'manager'):
            self.assertEqual(self.mine(role)['items'], [])
            self.act(row, 'dismiss', role, status=404)
            self.act(row, 'done', role, status=404)
            self.act(row, 'confirm', role, status=404)
        # 管理员看得到数量，看不到内容。
        overview = self.get('admin', 'agents/settings/')
        self.assertNotIn(row.reason, str(overview))
        stats = next(a for a in overview['agents'] if a['name'] == 'purchasing')
        self.assertEqual((stats['stats']['open'], stats['last_run']['count']), (1, 1))

    def test_one_suggestion_per_key_refreshed_and_expired_when_gone(self):
        self.enable()
        with collecting('purchasing', reminder(reason='逾期 1 天'), reminder(key='k2')):
            self.check()
        with collecting('purchasing', reminder(reason='逾期 2 天')):
            self.check()
        self.assertEqual(AgentSuggestion.objects.count(), 2)
        self.assertEqual(self.suggestion('chase').reason, '逾期 2 天')
        self.assertEqual(AgentSuggestion.objects.get(key='k2').status, 'expired')

    def test_same_key_in_two_kinds_are_two_things(self):
        self.enable()
        with collecting('purchasing', reminder(), reminder(kind='low_stock')):
            self.check()
        self.assertEqual(AgentSuggestion.objects.filter(status='open').count(), 2)

    def test_day_counts_changing_never_bring_a_dismissed_suggestion_back(self):
        self.enable()
        first = reminder(
            title='已过 3 天未到', reason='逾期 3 天', facts=(('逾期', '3 天'),), message='已逾期 3 天', urgent=True
        )
        next_day = replace(
            first, title='已过 4 天未到', reason='逾期 4 天', facts=(('逾期', '4 天'),), message='已逾期 4 天'
        )
        with collecting('purchasing', first):
            self.check()
        self.act(self.suggestion('chase'), 'dismiss')
        with collecting('purchasing', next_day):
            self.check()
        self.assertEqual(self.mine()['items'], [])
        self.assertEqual(AgentSuggestion.objects.get().status, 'dismissed')

    def test_open_suggestion_is_only_refreshed_from_day_to_day(self):
        self.enable()
        with collecting('purchasing', reminder(title='已过 3 天')):
            self.check()
        with collecting('purchasing', reminder(title='已过 4 天')):
            self.check()
        row = self.suggestion('chase')
        self.assertEqual((row.title, AgentSuggestion.objects.count()), ('已过 4 天', 1))

    def test_dismissed_returns_once_when_urgent_or_after_it_went_away(self):
        self.enable()
        first = reminder(facts=(('数量', '5'),))
        with collecting('purchasing', first):
            self.check()
        self.act(self.suggestion('chase'), 'dismiss', data={'reason': '已电话确认'})
        with collecting('purchasing', replace(first, reason='又过了一天')):
            self.check()
        self.assertEqual(self.mine()['items'], [])
        with collecting('purchasing', replace(first, urgent=True)):
            self.check()
        self.act(self.suggestion('chase'), 'dismiss')
        # 紧急状态来回变、数据变化都不再提醒。
        with collecting('purchasing', first):
            self.check()
        with collecting('purchasing', replace(first, urgent=True, facts=(('数量', '8'),))):
            self.check()
        self.assertEqual(self.mine()['items'], [])
        # 条件消失过，再出现就是新的事。
        with collecting('purchasing'):
            self.check()
        with collecting('purchasing', first):
            self.check()
        self.act(self.suggestion('chase'), 'done')
        counts = next(a for a in self.get('admin', 'agents/settings/')['agents'] if a['name'] == 'purchasing')['stats']
        self.assertEqual((counts['dismissed'], counts['adopted'], counts['open']), (2, 1, 0))

    def test_new_document_under_a_dismissed_group_is_reported(self):
        self.enable()
        with collecting('purchasing', reminder(members=('1', '2'), urgent=True)):
            self.check()
        self.act(self.suggestion('chase'), 'dismiss')
        with collecting('purchasing', reminder(members=('2',), urgent=True)):
            self.check()
        self.assertEqual(self.mine()['items'], [])
        with collecting('purchasing', reminder(members=('2', '3'), urgent=True)):
            self.check()
        self.assertEqual(len(self.mine()['items']), 1)

    def test_handled_but_unresolved_is_reported_again_after_a_week(self):
        self.enable()
        with collecting('purchasing', reminder()):
            self.check()
            row = self.suggestion('chase')
            self.act(row, 'done')
            for days, shown in ((6, 0), (7, 1)):
                AgentSuggestion.objects.filter(pk=row.pk).update(handled_at=timezone.now() - timedelta(days=days))
                self.check()
                self.assertEqual(len(self.mine()['items']), shown)

    def test_leaving_or_moving_owner_stops_the_agent_and_warns_admin(self):
        self.enable()
        with collecting('purchasing', reminder()):
            self.check()
        row = self.suggestion('chase')
        User.objects.filter(pk=self.users['purchaser'].pk).update(role='warehouse')
        self.act(row, 'done', status=403)
        self.assertEqual(self.mine()['items'], [])
        self.assertIn('已换岗', self.mine('admin')['alerts'][0])
        AgentRun.objects.all().update(day=self.today(-1))
        with collecting('purchasing', reminder()):
            call_command('run_agents', verbosity=0)
        row.refresh_from_db()
        self.assertEqual((row.status, AgentRun.objects.count()), ('expired', 1))
        User.objects.filter(pk=self.users['purchaser'].pk).update(is_active=False)
        self.assertIn('停用', self.mine('admin')['alerts'][0])

    def test_changing_owner_or_disabling_expires_open_suggestions(self):
        self.enable()
        with collecting('purchasing', reminder()):
            self.check()
        self.enable(role='purchase_manager')
        self.assertEqual(AgentSuggestion.objects.get().status, 'expired')
        self.assertTrue(self.mine('purchase_manager')['due'])
        self.enable(role='purchase_manager', enabled=False)
        self.assertFalse(self.mine('purchase_manager')['enabled'])

    def test_one_failing_agent_does_not_stop_the_others(self):
        self.enable()
        self.enable('finance', 'finance')
        with (
            collecting('purchasing', error=RuntimeError('secret traceback')),
            collecting('finance', reminder(key='f1')),
            self.assertLogs('apps.business.services.agents.runner', 'ERROR'),
        ):
            call_command('run_agents', verbosity=0)
        self.assertEqual(AgentSuggestion.objects.get().agent, 'finance')
        failed = AgentRun.objects.get(agent='purchasing')
        self.assertEqual(failed.error, runner.FAILED)
        self.assertNotIn('secret', str(self.mine()))

    def test_daily_run_is_idempotent_and_auto_check_runs_once(self):
        self.enable()
        self.assertTrue(self.mine()['due'])
        with collecting('purchasing', reminder()):
            self.assertEqual(self.post('purchaser', 'agents/check/', {'auto': True})['checked'], 1)
            self.assertEqual(self.post('purchaser', 'agents/check/', {'auto': True})['checked'], 0)
            call_command('run_agents', verbosity=0)
            self.assertFalse(self.mine()['due'])
            self.assertEqual(AgentRun.objects.count(), 1)
            self.assertEqual(self.check()['checked'], 1)
        self.assertEqual(AgentSuggestion.objects.count(), 1)

    def test_reminder_cannot_be_confirmed(self):
        self.enable()
        with collecting('purchasing', reminder()):
            self.check()
        self.act(self.suggestion('chase'), 'confirm', status=400)
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_confirm_reruns_the_checks_and_refuses_stale_data(self):
        self.enable()
        _, line = self.shortage()
        agreement = self.agreement()
        self.check()
        row = self.suggestion('order_shortage')
        self.act(row, 'confirm', data={'digest': 'x' * 64}, status=409)
        agreement.unit_price = '99'
        agreement.save()
        result = self.act(row, 'confirm')
        self.assertFalse(result['done'])
        row.refresh_from_db()
        self.assertEqual((row.status, row.payload['lines'][0]['unit_price']), ('open', '99.00'))
        line.required_date = self.today(90)
        line.save()
        self.assertFalse(self.act(row, 'confirm')['done'])
        row.refresh_from_db()
        self.assertEqual(row.status, 'expired')
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_confirm_twice_creates_one_draft(self):
        self.enable()
        self.shortage()
        self.agreement()
        self.check()
        row = self.suggestion('order_shortage')
        first = self.act(row, 'confirm', key='same')
        self.assertEqual(self.act(row, 'confirm', key='same'), first)
        self.act(row, 'confirm', status=409)
        self.assertEqual(PurchaseOrder.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(operation='agent.confirm').count(), 1)

    def test_original_service_validation_still_applies(self):
        self.enable()
        self.shortage()
        self.agreement()
        self.check()
        row = self.suggestion('order_shortage')
        self.supplier.is_active = False
        self.supplier.save()
        # 供应商停用后依据失效：不下单。
        self.assertFalse(self.act(row, 'confirm')['done'])
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_settings_survive_as_one_row_per_agent(self):
        self.enable()
        self.enable(role='purchase_manager')
        self.assertEqual(AgentSetting.objects.count(), 1)


class ConcurrentConfirmTests(AgentFixtures, ConcurrencyHelpers, TransactionTestCase):
    def test_simultaneous_confirms_create_one_draft(self):
        self.setup_business()
        self.enable()
        self.shortage()
        self.agreement()
        self.check()
        row = self.suggestion('order_shortage')
        url = f'agents/suggestions/{row.pk}/confirm/'
        results = self.together([('purchaser', url, {'digest': row.digest})] * 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409])
        self.assertEqual(PurchaseOrder.objects.count(), 1)


class AgentPurgeTests(AgentFixtures, TestCase):
    def test_module_purge_drops_copied_suggestions_but_keeps_the_settings(self):
        self.setup_business()
        self.enable()
        self.shortage()
        self.check()
        admin = self.users['admin']
        admin.set_password('admin-password-123')
        admin.save()
        data = {
            'modules': ['finance'],
            'confirmed_modules': ['finance'],
            'reason': '清空试用数据',
            'confirm_text': '确认清空',
            'password': 'admin-password-123',
        }
        self.post('admin', 'module-purge/', data)
        self.assertEqual((AgentSuggestion.all_objects.count(), AgentRun.all_objects.count()), (0, 0))
        self.assertTrue(AgentSetting.objects.get().enabled)
