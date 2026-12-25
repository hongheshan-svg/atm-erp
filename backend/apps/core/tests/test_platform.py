import io
import uuid
from datetime import date, timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.codes import configure
from apps.core.models import ActionReceipt, AuditLog, CodeRule, Company, SchemaVersion
from apps.core.permissions import ADMIN, require_role
from apps.core.schema_guard import check_schema


class ChineseErrorTests(SimpleTestCase):
    def test_framework_error_details_are_chinese_and_keep_status_and_codes(self):
        from django.http import Http404
        from rest_framework.exceptions import NotAuthenticated, ParseError, Throttled

        from apps.core.api import exception_handler

        cases = [
            (Http404('No Project matches the given query.'), 404, '记录不存在'),
            (NotAuthenticated('Authentication credentials were not provided.'), 401, '请先登录'),
            (ParseError('JSON parse error - Expecting value'), 400, '提交内容格式不正确'),
            (Throttled(wait=12, detail='Request was throttled.'), 429, '操作过于频繁'),
        ]
        for exc, status, text in cases:
            with self.subTest(status=status):
                response = exception_handler(exc, {})
                self.assertEqual(response.status_code, status)
                self.assertIn(text, response.data['detail'])
                if isinstance(exc, Throttled):
                    self.assertEqual(response['Retry-After'], '12')
                    self.assertEqual(response.data['detail'].code, 'throttled')

    def test_model_validation_preserves_field_keys_limits_and_business_messages(self):
        from django.core.exceptions import ValidationError as ModelValidationError
        from django.core.validators import MaxLengthValidator

        from apps.core.api import exception_handler
        from apps.core.error_messages import validation_detail

        try:
            MaxLengthValidator(3)('12345')
        except ModelValidationError as exc:
            length_error = exc
        exc = ModelValidationError(
            {
                'code': ModelValidationError('Item with this Code already exists.', code='unique'),
                'kind': ModelValidationError('Value standard is not a valid choice.', code='invalid_choice'),
                'name': length_error,
                'project': ModelValidationError(
                    '%(model)s instance with %(field)s %(value)s does not exist.',
                    code='invalid',
                    params={'model': 'project', 'field': 'id', 'value': 999},
                ),
                'assignee': '登录用户名“wuxingguang”已停用。',
            }
        )
        detail = validation_detail(exc)
        response = exception_handler(exc, {})
        self.assertEqual(set(response.data), {'code', 'kind', 'name', 'project', 'assignee'})
        self.assertIn('已存在', detail['code'][0])
        self.assertIn('有效选项', detail['kind'][0])
        self.assertIn('3', detail['name'][0])
        self.assertIn('5', detail['name'][0])
        self.assertEqual(detail['project'][0], '关联记录不存在，请重新选择。')
        self.assertIn('wuxingguang', response.data['assignee'][0])


class IntegrityConflictTests(TestCase):
    def test_unique_error_becomes_409_and_rolls_back_business_write_and_receipt(self):
        from types import SimpleNamespace

        from apps.core.api import exception_handler

        actor = User.objects.create_user(username='integrity', role='purchaser')

        def execute(user):
            Company.objects.create(pk=1, name='must roll back')
            User.objects.create_user(username=user.username, role='purchaser')

        with self.assertRaises(IntegrityError) as caught:
            perform(
                actor=actor,
                key='integrity-1',
                operation='test.integrity',
                payload={},
                authorize=lambda user: None,
                execute=execute,
            )
        self.assertFalse(ActionReceipt.objects.filter(key='integrity-1').exists())
        self.assertFalse(Company.objects.filter(pk=1).exists())
        self.assertEqual(caught.exception.__cause__.pgcode, '23505')
        with self.assertLogs('apps.core.api', level='WARNING') as logs:
            response = exception_handler(
                caught.exception, {'view': SimpleNamespace(basename='project', kwargs={'pk': 7})}
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn('请刷新后重试', str(response.data['detail']))
        self.assertEqual(response.data['actions'][0]['path'], '/projects/7')
        self.assertNotIn('lean_user', str(response.data))
        self.assertNotIn('duplicate key', str(response.data))
        self.assertIs(logs.records[0].exc_info[1], caught.exception)

    def test_other_real_integrity_errors_are_not_reported_as_retryable_conflicts(self):
        from apps.core.api import exception_handler

        actor = User.objects.create_user(username='non-unique-integrity', role='purchaser')
        failures = {
            '23514': lambda: User.objects.filter(pk=actor.pk).update(hourly_cost=-1),
            '23502': lambda: Company.objects.create(name=None),
            '23503': lambda: AuditLog.objects.create(actor_id=actor.pk + 100000, operation='missing.actor'),
        }
        for sqlstate, fail in failures.items():
            with self.subTest(sqlstate=sqlstate):

                def execute(user):
                    Company.objects.create(pk=1, name='must roll back')
                    fail()
                    # PostgreSQL foreign keys are deferred until transaction exit.
                    with connection.cursor() as cursor:
                        cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')

                with self.assertRaises(IntegrityError) as caught:
                    perform(
                        actor=actor,
                        key=sqlstate,
                        operation='test.integrity',
                        payload={},
                        authorize=lambda user: None,
                        execute=execute,
                    )
                self.assertEqual(caught.exception.__cause__.pgcode, sqlstate)
                self.assertFalse(Company.objects.exists())
                self.assertFalse(ActionReceipt.objects.filter(key=sqlstate).exists())
                self.assertIsNone(exception_handler(caught.exception, {}))
                actor.refresh_from_db()
                self.assertEqual(actor.hourly_cost, 0)

    def test_unique_constraint_inside_view_transaction_rolls_back_before_response(self):
        from rest_framework.test import APIRequestFactory
        from rest_framework.views import APIView

        User.objects.create_user(username='view-conflict')

        class ConflictingView(APIView):
            authentication_classes = permission_classes = throttle_classes = []

            def post(self, request):
                with transaction.atomic():
                    Company.objects.create(pk=1)
                    User.objects.create_user(username='view-conflict')

        with self.assertLogs('apps.core.api', level='WARNING'):
            response = ConflictingView.as_view()(APIRequestFactory().post('/'))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Company.objects.exists())

    def test_other_exceptions_are_not_swallowed(self):
        from apps.core.api import exception_handler

        self.assertIsNone(exception_handler(RuntimeError('boom'), {}))


class PlatformTests(TestCase):
    def test_user_search_filters_include_secondary_roles_without_widening_access(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(self.actor)
        dual = User.objects.create_user(
            username='ui_dual', display_name='采购兼仓库', role='purchaser', additional_roles=['warehouse']
        )
        User.objects.create_user(username='ui_disabled', display_name='停用仓管', role='warehouse', is_active=False)
        result = client.get('/api/auth/users/', {'role': 'warehouse', 'is_active': 'true', 'search': '采购兼仓库'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual([row['id'] for row in result.data['results']], [dual.pk])
        self.assertEqual(client.get('/api/auth/users/', {'role': 'unknown'}).status_code, 400)
        client.force_authenticate(dual)
        self.assertEqual(client.get('/api/auth/users/', {'search': 'ui_'}).status_code, 403)

    def test_removed_additional_role_cannot_replay_receipt(self):
        self.actor.role = 'member'
        self.actor.additional_roles = ['admin']
        self.actor.save()
        self.action(key='dual-admin')
        User.objects.filter(pk=self.actor.pk).update(additional_roles=[])
        with self.assertRaises(PermissionDenied):
            self.action(key='dual-admin')
        self.assertEqual(ActionReceipt.objects.count(), 1)
        self.assertEqual(CodeRule.objects.get(key='project').counter, 1)

    def test_multiple_roles_api_validation_audit_and_last_admin(self):
        from rest_framework.test import APIClient

        from apps.core.permissions import roles

        Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})
        client = APIClient()
        client.force_authenticate(self.actor)
        url = f'/api/auth/users/{self.actor.pk}/'

        def patch(data):
            return client.patch(url, data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))

        for selected in [[], ['unknown'], ['admin', 'admin']]:
            self.assertEqual(patch({'roles': selected}).status_code, 400)
        result = patch({'roles': ['standard_purchaser', 'admin']})
        self.assertEqual(result.status_code, 200, result.data)
        self.actor.refresh_from_db()
        self.assertEqual(roles(self.actor), {'standard_purchaser', 'admin'})
        self.assertEqual(set(client.get('/api/auth/me/').data['roles']), {'standard_purchaser', 'admin'})
        self.assertEqual(patch({'roles': ['standard_purchaser']}).status_code, 400)
        self.assertEqual(patch({'is_active': False}).status_code, 400)
        log = AuditLog.objects.filter(operation='user.update').last()
        self.assertEqual(log.detail['roles']['after'], ['admin', 'standard_purchaser'])
        self.assertEqual(client.get('/api/auth/users/').status_code, 200)

    def test_multiple_roles_reports_and_legacy_replacement(self):
        from rest_framework.test import APIClient

        from apps.core.permissions import require_reports, roles

        Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})
        client = APIClient()
        client.force_authenticate(self.actor)
        target = User.objects.create_user(username='dual', role='purchaser')
        url = f'/api/auth/users/{target.pk}/'

        def patch(data):
            return client.patch(url, data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))

        result = patch({'roles': ['finance', 'manager'], 'management_reports': True})
        self.assertEqual(result.status_code, 200, result.data)
        target.refresh_from_db()
        require_reports(target)
        self.assertEqual(patch({'roles': ['finance']}).status_code, 400)
        result = patch({'role': 'member', 'management_reports': False})
        self.assertEqual(result.status_code, 200, result.data)
        target.refresh_from_db()
        self.assertEqual(roles(target), {'member'})
        with self.assertRaises(PermissionDenied):
            require_reports(target)

    def test_number_configuration_endpoint_rejects_nonadmin_and_counter_writes(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(self.actor)
        rule = CodeRule.objects.get(key='project')
        url = f'/api/core/codes/{rule.pk}/configure/'
        data = dict(prefix='XM', date_format='', padding=6, reset_cycle='never', reason='规范编号', expected_revision=0)
        response = client.post(url, data, format='json', HTTP_IDEMPOTENCY_KEY='configure-api')
        self.assertEqual(response.status_code, 200, response.data)
        response = client.post(url, {**data, 'counter': 0}, format='json', HTTP_IDEMPOTENCY_KEY='counter-api')
        self.assertEqual(response.status_code, 400, response.data)
        self.actor.role = 'manager'
        self.actor.save()
        self.assertEqual(client.post(url, data, format='json', HTTP_IDEMPOTENCY_KEY='configure-api').status_code, 403)
        self.assertEqual(client.get('/api/core/codes/').status_code, 403)

    def test_number_configuration_version_permissions_and_replay(self):
        rule = CodeRule.objects.get(key='project')
        CodeRule.generate_code('project')
        payload = dict(
            prefix='XM-',
            date_format='YYYYMM',
            padding=4,
            reset_cycle='month',
            reason='采用企业编号',
            expected_revision=0,
        )
        result = configure(self.actor, 'config-1', str(rule.pk), payload)
        self.assertEqual(configure(self.actor, 'config-1', str(rule.pk), payload), result)
        with self.assertRaises(Conflict):
            configure(self.actor, 'config-2', str(rule.pk), payload)
        rule.refresh_from_db()
        self.assertEqual((rule.counter, rule.revision), (1, 1))
        self.assertEqual(AuditLog.objects.filter(operation='code.configure').count(), 1)
        for bad in [dict(reset_cycle='day'), dict(padding=0), dict(prefix='x' * 11), dict(counter=0), dict(reason='')]:
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                configure(self.actor, 'invalid', str(rule.pk), {**payload, 'expected_revision': 1, **bad})
        User.objects.filter(pk=self.actor.pk).update(role='manager')
        with self.assertRaises(PermissionDenied):
            configure(self.actor, 'config-1', str(rule.pk), payload)

    def test_number_reset_boundaries_and_no_reset_default(self):
        rule = CodeRule.objects.get(key='project')
        for cycle, fmt, period, same, next_day in [
            ('year', 'YYYY', '2026', date(2026, 12, 31), date(2027, 1, 1)),
            ('month', 'YYYYMM', '202609', date(2026, 9, 30), date(2026, 10, 1)),
            ('day', 'YYYYMMDD', '20260909', date(2026, 9, 9), date(2026, 9, 10)),
        ]:
            CodeRule.objects.filter(pk=rule.pk).update(
                date_format=fmt, reset_cycle=cycle, period=period, padding=3, counter=8
            )
            with patch('django.utils.timezone.localdate', return_value=same):
                self.assertEqual(CodeRule.generate_code('project'), f'PRJ{same.strftime("%Y%m%d")[: len(fmt)]}009')
            with patch('django.utils.timezone.localdate', return_value=next_day):
                self.assertEqual(CodeRule.generate_code('project'), f'PRJ{next_day.strftime("%Y%m%d")[: len(fmt)]}001')
        CodeRule.objects.filter(pk=rule.pk).update(
            date_format='', reset_cycle='never', period='', padding=2, counter=99
        )
        self.assertEqual(CodeRule.generate_code('project'), 'PRJ100')

    def setUp(self):
        self.actor = User.objects.create_user(username='admin', password='Foundation-Tests-672', role='admin')
        CodeRule.objects.create(key='project', prefix='PRJ')

    def action(self, key='one', payload=None, execute=None):
        return perform(
            actor=self.actor,
            key=key,
            operation='project.code',
            payload=payload or {},
            authorize=lambda user: require_role(user, ADMIN),
            execute=execute or (lambda user: {'code': CodeRule.generate_code('project')}),
        )

    def test_company_update_requires_operation_key_and_replays_once(self):
        from rest_framework.test import APIClient

        Company.objects.create(pk=1, name='旧名称')
        client = APIClient()
        client.force_authenticate(self.actor)
        url = '/api/core/company/1/'
        missing = client.patch(url, {'name': '缺标识'}, format='json')
        self.assertEqual(missing.status_code, 400, missing.data)
        self.assertIn('Idempotency-Key', missing.data)
        for _ in range(2):
            response = client.patch(url, {'name': '新名称'}, format='json', HTTP_IDEMPOTENCY_KEY='company-edit')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['name'], '新名称')
        self.assertEqual(AuditLog.objects.filter(operation='company.update').count(), 1)
        changed = client.patch(url, {'name': '别的名称'}, format='json', HTTP_IDEMPOTENCY_KEY='company-edit')
        self.assertEqual(changed.status_code, 409, changed.data)
        self.assertEqual(Company.objects.get(pk=1).name, '新名称')
        User.objects.filter(pk=self.actor.pk).update(role='manager')
        replay = client.patch(url, {'name': '新名称'}, format='json', HTTP_IDEMPOTENCY_KEY='company-edit')
        self.assertEqual(replay.status_code, 403, replay.data)

    def test_anonymous_requests_are_unauthenticated_not_forbidden(self):
        from rest_framework.test import APIClient

        client = APIClient()
        for url in ('/api/business/stocks/', '/api/business/projects/', '/api/core/company/', '/api/auth/users/'):
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 401)
        self.assertEqual(client.post('/api/business/tasks/', {}, format='json').status_code, 401)

    def test_replay_does_not_generate_second_code(self):
        first = self.action()
        self.assertEqual(first, self.action())
        self.assertEqual(CodeRule.objects.get(key='project').counter, 1)
        self.assertEqual(ActionReceipt.objects.count(), 1)

    def test_long_term_receipt_replays_without_reexecuting_or_accepting_changed_payload(self):
        first = self.action(payload={'value': 1})
        old = timezone.now() - timedelta(days=3650)
        ActionReceipt.objects.filter(actor=self.actor, key='one').update(created_at=old)

        def unexpected_write(user):
            self.fail('长期凭据重放不得再次执行业务写入。')

        self.assertEqual(self.action(payload={'value': 1}, execute=unexpected_write), first)
        with self.assertRaises(Conflict):
            self.action(payload={'value': 2}, execute=unexpected_write)
        receipt = ActionReceipt.objects.get(actor=self.actor, key='one')
        self.assertEqual(receipt.created_at, old)
        self.assertEqual(receipt.result, first)
        self.assertEqual(ActionReceipt.objects.count(), 1)
        self.assertEqual(CodeRule.objects.get(key='project').counter, 1)

    def test_long_term_receipt_rechecks_removed_role_and_disabled_account(self):
        self.action()
        ActionReceipt.objects.filter(actor=self.actor, key='one').update(
            created_at=timezone.now() - timedelta(days=3650)
        )
        for role, active in [('member', True), ('admin', False)]:
            with self.subTest(role=role, active=active):
                User.objects.filter(pk=self.actor.pk).update(role=role, is_active=active)
                with self.assertRaises(PermissionDenied):
                    self.action()
        self.assertEqual(ActionReceipt.objects.count(), 1)
        self.assertEqual(CodeRule.objects.get(key='project').counter, 1)

    def test_same_key_cannot_change_payload(self):
        self.action(payload={'value': 1})
        with self.assertRaises(Conflict):
            self.action(payload={'value': 2})

    def test_replay_rechecks_persisted_role(self):
        self.action()
        User.objects.filter(pk=self.actor.pk).update(role='member')
        with self.assertRaises(PermissionDenied):
            self.action()

    def test_replay_rechecks_active_status(self):
        self.action()
        User.objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self.action()

    def test_action_failure_rolls_back_receipt_and_business_write(self):
        def fail(user):
            CodeRule.generate_code('project')
            raise ValidationError('模拟校验失败')

        with self.assertRaises(ValidationError):
            self.action(execute=fail)
        self.assertFalse(ActionReceipt.objects.exists())
        self.assertEqual(CodeRule.objects.get(key='project').counter, 0)
        self.assertEqual(self.action()['code'], 'PRJ000001')

    def test_action_key_is_required(self):
        for key in ['', ' ', 'x' * 129, None]:
            with self.subTest(key=key), self.assertRaises(ValidationError):
                self.action(key=key)

    def test_schema_accepts_migrated_database(self):
        SchemaVersion.objects.update_or_create(pk=1, defaults={'generation': 'lean-erp-v1'})
        check_schema()

    def test_schema_rejects_legacy_table_without_dropping_it(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE legacy_sales_order (id integer)')
        with self.assertRaises(CommandError):
            check_schema(migrating=True)
        self.assertIn('legacy_sales_order', connection.introspection.table_names())

    def test_schema_allows_table_dropped_by_pending_migration_only_while_migrating(self):
        # 下线功能升级时：新代码已删除模型，但表仍在、由本次迁移删除（v1.8.62 删除问题反馈表即此情形）。
        from django.apps import apps as django_apps

        from apps.core.models import UpgradeJob

        SchemaVersion.objects.update_or_create(pk=1, defaults={'generation': 'lean-erp-v1'})
        models = [model for model in django_apps.get_models(include_auto_created=True) if model is not UpgradeJob]
        with patch('apps.core.schema_guard.apps.get_models', return_value=models):
            check_schema(migrating=True)
            with self.assertRaises(CommandError):
                check_schema()

    def test_schema_rejects_wrong_marker(self):
        SchemaVersion.objects.update_or_create(pk=1, defaults={'generation': 'old-version'})
        for migrating in (False, True):
            with self.subTest(migrating=migrating), self.assertRaises(CommandError):
                check_schema(migrating=migrating)

    def test_schema_rejects_legacy_migration_history(self):
        from django.db.migrations.recorder import MigrationRecorder

        MigrationRecorder(connection).record_applied('sales', '0099_legacy')
        with self.assertRaises(CommandError):
            check_schema(migrating=True)

    def test_schema_requires_marker_for_runtime(self):
        SchemaVersion.objects.all().delete()
        with self.assertRaises(CommandError):
            check_schema()

    @override_settings(TESTING=False)
    def test_migrate_refuses_fake_and_targeted_commands(self):
        for options in (
            {'fake': True},
            {'fake_initial': True},
            {'prune': True},
            {'app_label': 'accounts'},
            {'run_syncdb': True},
        ):
            with self.subTest(options=options), self.assertRaises(CommandError):
                call_command('migrate', stdout=io.StringIO(), **options)

    @override_settings(TESTING=False)
    def test_flush_is_forbidden_outside_test_settings(self):
        with self.assertRaises(CommandError):
            call_command('flush', interactive=False, stdout=io.StringIO())


class InitializationTests(TestCase):
    def test_requires_password_and_rolls_back_all_initial_records(self):
        SchemaVersion.objects.update_or_create(pk=1, defaults={'generation': 'lean-erp-v1'})
        with patch.dict('os.environ', {'ADMIN_PASSWORD': ''}), self.assertRaises(CommandError):
            call_command('init_system', stdout=io.StringIO())
        self.assertFalse(User.objects.exists())
        self.assertFalse(Company.objects.exists())
        self.assertFalse(CodeRule.objects.exists())

    def test_initialization_is_repeatable_without_resetting_password(self):
        SchemaVersion.objects.update_or_create(pk=1, defaults={'generation': 'lean-erp-v1'})
        with patch.dict('os.environ', {'ADMIN_PASSWORD': 'Fresh-Install-Tests-782'}):
            call_command('init_system', stdout=io.StringIO())
        user = User.objects.get(username='admin')
        first_hash = user.password
        self.assertTrue(Company.objects.get(pk=1).setup_required)
        self.assertTrue(user.check_password('Fresh-Install-Tests-782'))
        from django.utils import timezone

        self.assertEqual(CodeRule.generate_code('project'), 'ATM' + timezone.localdate().strftime('%y') + '01')
        with patch.dict('os.environ', {'ADMIN_PASSWORD': 'Another-Install-Tests-899'}):
            call_command('init_system', stdout=io.StringIO())
        user.refresh_from_db()
        self.assertEqual(user.password, first_hash)
        self.assertEqual(CodeRule.objects.count(), 10)
        self.assertEqual(CodeRule.objects.get(key='reconciliation').prefix, 'DZ')
        self.assertEqual(CodeRule.objects.get(key='issue_slip').prefix, 'LL')
        self.assertEqual(CodeRule.objects.get(key='hr_request').prefix, 'HR')
        self.assertEqual(CodeRule.objects.get(key='expense_claim').prefix, 'BX')
        self.assertEqual(CodeRule.objects.get(key='project').counter, 1)
        self.assertEqual(AuditLog.objects.count(), 1)


class RequestIDTests(TestCase):
    """员工报出错误编号后，管理员要能在日志里找到同一请求、操作人和异常堆栈。"""

    def setUp(self):
        import logging

        from rest_framework.test import APIClient

        self.client = APIClient()
        self.client.raise_request_exception = False
        # 断言实际部署的 LOGGING 配置（格式与过滤器都挂在 stderr 处理器上），不替换成测试专用处理器。
        handler = logging.getLogger('django.request').handlers[0]
        self.log = io.StringIO()
        previous = handler.setStream(self.log)
        self.addCleanup(handler.setStream, previous)

    def test_safe_inbound_id_is_echoed_and_missing_id_is_generated(self):
        response = self.client.get('/api/health/', HTTP_X_REQUEST_ID='nginx-0f3a_9.B')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['X-Request-ID'], 'nginx-0f3a_9.B')
        first = self.client.get('/api/health/')['X-Request-ID']
        second = self.client.get('/api/health/')['X-Request-ID']
        self.assertRegex(first, r'^[0-9a-f]{32}$')
        self.assertNotEqual(first, second)
        # 4xx 不改文案，但同样回写编号，方便按编号核对。
        denied = self.client.get('/api/auth/me/', HTTP_X_REQUEST_ID='a' * 64)
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(denied['X-Request-ID'], 'a' * 64)
        self.assertEqual(denied.json(), {'detail': '身份认证信息未提供。'})

    def test_unsafe_inbound_ids_are_replaced(self):
        for value in ['', 'a' * 65, 'bad id', 'x\nforged log line', '<script>', 'id;rm', '编号']:
            with self.subTest(value=value):
                response = self.client.get('/api/health/', HTTP_X_REQUEST_ID=value)
                self.assertRegex(response['X-Request-ID'], r'^[0-9a-f]{32}$')

    def test_server_error_reports_same_id_in_body_header_and_log_without_credentials(self):
        from rest_framework_simplejwt.tokens import AccessToken

        user = User.objects.create_user(username='request-id-user', password='Request-Id-Old-Pass-731', role='member')
        token = str(AccessToken.for_user(user))
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        self.client.cookies['sessionid'] = 'cookie-secret-value-882'
        body = {'old_password': 'Request-Id-Old-Pass-731', 'new_password': 'Request-Id-New-Pass-492'}
        with patch.object(User, 'check_password', side_effect=RuntimeError('request-id-probe')):
            response = self.client.post('/api/auth/password/', body, format='json', HTTP_X_REQUEST_ID='probe-500-id')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(
            response.json(), {'detail': '服务器处理失败，请稍后重试或联系管理员。', 'request_id': 'probe-500-id'}
        )
        self.assertEqual(response['X-Request-ID'], 'probe-500-id')
        output = self.log.getvalue()
        line = next(text for text in output.splitlines() if 'ERROR django.request' in text)
        self.assertIn('request_id=probe-500-id', line)
        self.assertIn(f'user_id={user.pk}', line)
        self.assertIn('Traceback', output)
        self.assertIn('RuntimeError: request-id-probe', output)
        for secret in (
            token,
            'Bearer',
            'cookie-secret-value-882',
            'Request-Id-Old-Pass-731',
            'Request-Id-New-Pass-492',
        ):
            self.assertNotIn(secret, output)

    def test_anonymous_server_error_logs_placeholder_user(self):
        with patch('apps.core.views.Response', side_effect=RuntimeError('health-probe')):
            response = self.client.get('/api/health/')
        self.assertEqual(response.status_code, 500)
        request_id = response.json()['request_id']
        self.assertEqual(response['X-Request-ID'], request_id)
        line = next(text for text in self.log.getvalue().splitlines() if 'ERROR django.request' in text)
        self.assertIn(f'request_id={request_id} user_id=-', line)

    async def test_asgi_path_carries_id_into_view_logs_and_server_error(self):
        # 正式部署走 Daphne（ASGI），视图内的业务日志靠上下文变量取得编号。
        import logging

        from django.test import AsyncClient
        from rest_framework.response import Response

        def logged(*args, **kwargs):
            logging.getLogger('apps.core.views').info('inside-view')
            return Response(*args, **kwargs)

        client = AsyncClient(raise_request_exception=False)
        with patch('apps.core.views.Response', side_effect=logged):
            ok = await client.get('/api/health/', headers={'X-Request-ID': 'asgi-ok'})
        self.assertEqual(ok['X-Request-ID'], 'asgi-ok')
        self.assertIn('request_id=asgi-ok user_id=-: inside-view', self.log.getvalue())
        with patch('apps.core.views.Response', side_effect=RuntimeError('asgi-probe')):
            failed = await client.get('/api/health/', headers={'X-Request-ID': 'asgi-500'})
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.json()['request_id'], 'asgi-500')
        self.assertEqual(failed['X-Request-ID'], 'asgi-500')
        self.assertIn('request_id=asgi-500 user_id=-: Internal Server Error', self.log.getvalue())
        logging.getLogger('apps.core.views').info('after-request')
        self.assertIn('request_id=- user_id=-: after-request', self.log.getvalue())

    def test_framework_server_error_keeps_message_and_adds_request_id(self):
        from rest_framework.exceptions import APIException
        from rest_framework.test import APIRequestFactory
        from rest_framework.views import APIView

        class BrokenView(APIView):
            authentication_classes = permission_classes = throttle_classes = []

            def get(self, request):
                raise APIException('上游服务处理失败。')

        request = APIRequestFactory().get('/')
        request.request_id = 'drf-5xx-id'
        with self.assertLogs('apps.core.api', level='ERROR') as logs:
            response = BrokenView.as_view()(request)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.data['detail'], '上游服务处理失败。')
        self.assertEqual(response.data['request_id'], 'drf-5xx-id')
        self.assertIsNotNone(logs.records[0].exc_info)
