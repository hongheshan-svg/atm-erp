import io
import uuid
from datetime import timedelta

from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.accounts.models import User
from apps.core.models import AuditLog, Company

PASSWORD = 'Test-Accounts-Only-982'


class KeyedClient(APIClient):
    """用户维护与业务写入同走幂等链路：写请求没有显式操作标识时，每次带一个新的 Idempotency-Key。"""

    def generic(self, method, path, *args, **extra):
        if method in ('POST', 'PATCH') and 'HTTP_IDEMPOTENCY_KEY' not in extra:
            extra['HTTP_IDEMPOTENCY_KEY'] = str(uuid.uuid4())
        return super().generic(method, path, *args, **extra)


class AuthenticationTests(TestCase):
    @override_settings(APP_ENVIRONMENT='production')
    def test_forwarding_headers_cannot_rotate_direct_client_throttle(self):
        for i in range(12):
            response = self.client.post(
                '/api/auth/login/',
                {'username': 'missing', 'password': 'wrong'},
                REMOTE_ADDR='198.51.100.10',
                HTTP_X_FORWARDED_FOR=f'203.0.113.{i}',
                HTTP_X_REAL_IP=f'203.0.113.{i}',
            )
            self.assertEqual(response.status_code, 401 if i < 10 else 429)

    @override_settings(APP_ENVIRONMENT='production')
    def test_trusted_proxy_uses_single_canonical_address_and_rejects_chains(self):
        from rest_framework.test import APIRequestFactory

        from apps.accounts.api import LoginThrottle

        factory = APIRequestFactory()
        throttle = LoginThrottle()
        for value in ['not-an-ip', '203.0.113.1, 203.0.113.2', '', '::ffff:192.0.2.1, bad']:
            self.assertEqual(
                throttle.get_ident(factory.get('/', REMOTE_ADDR='127.0.0.1', HTTP_X_FORWARDED_FOR=value)), '127.0.0.1'
            )
        self.assertEqual(
            throttle.get_ident(factory.get('/', REMOTE_ADDR='127.0.0.1', HTTP_X_FORWARDED_FOR='2001:0db8::1')),
            '2001:db8::1',
        )
        for address in ['203.0.113.1', '203.0.113.2']:
            for i in range(11):
                response = self.client.post(
                    '/api/auth/refresh/', {'refresh': 'invalid'}, REMOTE_ADDR='127.0.0.1', HTTP_X_FORWARDED_FOR=address
                )
                self.assertEqual(response.status_code, 401 if i < 10 else 429)

    def setUp(self):
        cache.clear()
        Company.objects.create(pk=1)
        self.users = {
            role: User.objects.create_user(username=role, password=PASSWORD, role=role) for role in User.Role.values
        }
        self.client = KeyedClient()

    def login(self, role='admin', *, remote_addr='127.0.0.1'):
        response = self.client.post(
            '/api/auth/login/', {'username': role, 'password': PASSWORD}, REMOTE_ADDR=remote_addr
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {response.data["access"]}')
        return response.data

    def test_fixed_roles_login_and_read_safe_profile(self):
        # These are distinct users' clients, not eleven attempts from one IP.
        # Production's ten-attempt throttle is independently exercised below.
        for index, role in enumerate(User.Role.values, 1):
            self.login(role, remote_addr=f'198.51.100.{index}')
            response = self.client.get('/api/auth/me/')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['role'], role)
            self.assertEqual(response.data['roles'], [role])
            self.assertEqual(
                set(response.data),
                {'id', 'username', 'display_name', 'role', 'roles', 'management_reports', 'setup_required', 'company'},
            )
            # 品牌信息只含公司名称和是否有 Logo，不带地址、税号、银行账户。
            self.assertEqual(set(response.data['company']), {'name', 'has_logo'})

    def test_logout_revokes_access_and_refresh_tokens_for_owner_only(self):
        member_tokens = self.login('member')
        other_client = KeyedClient()
        other_login = other_client.post('/api/auth/login/', {'username': 'warehouse', 'password': PASSWORD})
        self.assertEqual(other_login.status_code, 200)
        other_tokens = other_login.data

        # 不能用自己的退出接口吊销他人的 refresh token。
        response = self.client.post('/api/auth/logout/', {'refresh': other_tokens['refresh']}, format='json')
        self.assertEqual(response.status_code, 200)
        # 自身 access token 已立即吊销。
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)
        # 他人 refresh token 仍可正常刷新。
        self.assertEqual(
            other_client.post('/api/auth/refresh/', {'refresh': other_tokens['refresh']}, format='json').status_code,
            200,
        )

        # 正常退出携带本人 refresh token：access 与 refresh 同时失效。
        fresh = self.login('member')
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 200)
        self.assertEqual(
            self.client.post('/api/auth/logout/', {'refresh': fresh['refresh']}, format='json').status_code, 200
        )
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)
        self.assertEqual(
            self.client.post('/api/auth/refresh/', {'refresh': fresh['refresh']}, format='json').status_code, 401
        )
        self.assertEqual(
            self.client.post('/api/auth/refresh/', {'refresh': member_tokens['refresh']}, format='json').status_code,
            200,
        )

    def test_logout_after_access_expired_still_revokes_refresh_token(self):
        tokens = self.login('member')
        member = User.objects.get(username='member')
        expired = AccessToken.for_user(member)
        expired.set_exp(lifetime=-timedelta(minutes=1))
        # 闲置超过 access 有效期后点退出：access 已过期，refresh 仍要被吊销。
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {expired}')
        response = self.client.post('/api/auth/logout/', {'refresh': tokens['refresh']}, format='json')
        self.assertEqual(response.status_code, 200)
        self.client.credentials()
        self.assertEqual(
            self.client.post('/api/auth/refresh/', {'refresh': tokens['refresh']}, format='json').status_code, 401
        )

        # 不带 access、只带 refresh 也能退出；伪造或无效的令牌不报错也不影响他人。
        other = self.login('member')
        self.client.credentials()
        self.assertEqual(
            self.client.post('/api/auth/logout/', {'refresh': other['refresh']}, format='json').status_code, 200
        )
        self.assertEqual(
            self.client.post('/api/auth/refresh/', {'refresh': other['refresh']}, format='json').status_code, 401
        )
        self.client.credentials(HTTP_AUTHORIZATION='Bearer not-a-token')
        self.assertEqual(
            self.client.post('/api/auth/logout/', {'refresh': 'not-a-token'}, format='json').status_code, 200
        )

    def test_all_fixed_roles_can_be_assigned_and_unknown_roles_are_rejected(self):
        self.login()
        # 老的“采购员”只保留给已有账号，不能再选。
        selected = [name for name in User.Role.values if name != 'purchaser']
        self.assertEqual(
            dict(User.Role.choices),
            {
                'admin': '管理员',
                'general_manager': '总经理',
                'manager': '项目经理',
                'production_manager': '生产经理',
                'sales_manager': '销售经理',
                'purchase_manager': '采购经理',
                'standard_purchaser': '标准采购员',
                'custom_purchaser': '非标采购员',
                'purchaser': '采购员（未分类）',
                'warehouse': '仓管',
                'finance': '财务',
                'hr_admin': '人事行政',
                'mechanical_engineer': '机械工程师',
                'electrical_engineer': '电气工程师',
                'member': '普通成员',
            },
        )
        response = self.client.post(
            '/api/auth/users/', {'username': 'all-fixed-roles', 'roles': selected, 'password': PASSWORD}, format='json'
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['roles'], sorted(selected))
        created = User.objects.get(pk=response.data['id'])
        self.assertEqual(created.additional_roles, selected[1:])
        self.assertNotIn('password', response.data)
        before = User.objects.count()
        audits = AuditLog.objects.count()
        for invalid in [
            selected + ['admin'],
            ['purchaser'],
            ['mechanical_engineer', 'unlisted'],
            ['purchase_manager'] * 2,
        ]:
            with self.subTest(roles=invalid):
                response = self.client.post(
                    '/api/auth/users/',
                    {'username': 'invalid-roles', 'roles': invalid, 'password': PASSWORD},
                    format='json',
                )
                self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(User.objects.count(), before)
        self.assertEqual(AuditLog.objects.count(), audits)
        updated = self.client.patch(
            f'/api/auth/users/{created.pk}/',
            {'roles': ['electrical_engineer', 'mechanical_engineer']},
            format='json',
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        created.refresh_from_db()
        self.assertEqual(created.role, 'electrical_engineer')
        self.assertEqual(created.additional_roles, ['mechanical_engineer'])

    def test_specialist_roles_appear_in_directory_and_secondary_role_filters(self):
        self.login()
        selected = ['mechanical_engineer', 'purchase_manager', 'electrical_engineer', 'production_manager']
        response = self.client.post(
            '/api/auth/users/',
            {'username': 'combined-specialist', 'roles': selected, 'password': PASSWORD},
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        identity = response.data['id']
        for role in selected:
            response = self.client.get('/api/auth/users/', {'role': role, 'is_active': 'true'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual({row['id'] for row in response.data['results']}, {identity, self.users[role].pk})
        directory = self.client.get('/api/auth/directory/')
        account = next(row for row in directory.data if row['id'] == identity)
        self.assertEqual(account['roles'], sorted(selected))
        self.assertEqual(set(account), {'id', 'display_name', 'username', 'role', 'roles', 'department'})
        self.assertEqual(self.client.patch(f'/api/auth/users/{identity}/', {'is_active': False}).status_code, 200)
        self.assertNotIn(identity, [row['id'] for row in self.client.get('/api/auth/directory/').data])

    def test_specialist_roles_do_not_implicitly_gain_management_reports(self):
        self.login()
        for role in [
            'purchase_manager',
            'mechanical_engineer',
            'electrical_engineer',
            'production_manager',
            'hr_admin',
        ]:
            response = self.client.patch(
                f'/api/auth/users/{self.users[role].pk}/', {'management_reports': True}, format='json'
            )
            self.assertEqual(response.status_code, 400, response.data)
        for role in [
            'purchase_manager',
            'mechanical_engineer',
            'electrical_engineer',
            'production_manager',
            'hr_admin',
        ]:
            self.login(role)
            self.assertEqual(self.client.get('/api/business/reports/').status_code, 403)
            self.assertFalse(self.client.get('/api/auth/me/').data['management_reports'])
        self.login()
        response = self.client.patch(
            f'/api/auth/users/{self.users["purchase_manager"].pk}/',
            {'roles': ['purchase_manager', 'manager'], 'management_reports': True},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.login('purchase_manager')
        self.assertEqual(self.client.get('/api/business/reports/').status_code, 200)

    def test_fixed_primary_role_database_constraint_rejects_unlisted_role(self):
        before = list(User.objects.values('id', 'role', 'additional_roles'))
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(pk=self.users['admin'].pk).update(role='unlisted')
        self.assertEqual(list(User.objects.values('id', 'role', 'additional_roles')), before)

    def test_setup_accepts_specialist_team_without_granting_management_reports(self):
        self.login()
        Company.objects.filter(pk=1).update(setup_required=True)
        selected = ['purchase_manager', 'mechanical_engineer', 'electrical_engineer', 'production_manager']
        response = self.client.post(
            '/api/core/setup/',
            {
                'display_name': '安装管理员',
                'old_password': PASSWORD,
                'new_password': 'Ready-Specialist-Team-2026-only',
                'company': {'name': '角色验证自动化公司', 'address': '测试园区', 'phone': '010-12345678'},
                'team': [{'username': f'setup-{role}', 'roles': [role], 'password': PASSWORD} for role in selected],
                'codes': [],
                'confirmed': True,
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY='specialist-team-setup',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Company.objects.get(pk=1).setup_required)
        for role in selected:
            created = User.objects.get(username=f'setup-{role}')
            self.assertEqual((created.role, created.additional_roles, created.management_reports), (role, [], False))
            self.assertEqual(
                AuditLog.objects.get(operation='user.create', resource=f'user:{created.pk}').detail,
                {'roles': [role], 'management_reports': False},
            )

    def test_report_access_requires_explicit_admin_grant_and_revokes_immediately(self):
        self.login('admin')
        url = f'/api/auth/users/{self.users["manager"].pk}/'
        self.assertEqual(self.client.patch(url, {'management_reports': True}, format='json').status_code, 200)
        member_url = f'/api/auth/users/{self.users["member"].pk}/'
        self.assertEqual(self.client.patch(member_url, {'management_reports': True}, format='json').status_code, 400)
        self.login('manager')
        self.assertEqual(self.client.get('/api/business/reports/').status_code, 200)
        self.assertEqual(self.client.patch(url, {'management_reports': True}, format='json').status_code, 403)
        User.objects.filter(pk=self.users['manager'].pk).update(management_reports=False)
        self.assertEqual(self.client.get('/api/business/reports/').status_code, 403)
        detail = AuditLog.objects.filter(operation='user.update').latest('id').detail
        self.assertEqual(detail['management_reports'], {'before': False, 'after': True})

    def test_only_admin_can_manage_users_or_read_rates(self):
        for index, role in enumerate(User.Role.values, 1):
            self.login(role, remote_addr=f'198.51.100.{index}')
            response = self.client.get('/api/auth/users/')
            self.assertEqual(response.status_code, 200 if role == 'admin' else 403)
            directory = self.client.get('/api/auth/directory/')
            self.assertEqual(directory.status_code, 200)
        self.assertTrue(
            all(set(row) == {'id', 'display_name', 'username', 'role', 'roles', 'department'} for row in directory.data)
        )

    def test_directory_exposes_name_and_account_for_disambiguation_but_not_private_fields(self):
        first, second = self.users['member'], self.users['mechanical_engineer']
        for user in (first, second):
            user.display_name = '同名员工'
            user.save()
        self.assertEqual(self.client.get('/api/auth/directory/').status_code, 401)
        self.login('member')
        directory = self.client.get('/api/auth/directory/').data
        matches = [row for row in directory if row['display_name'] == '同名员工']
        self.assertEqual({row['username'] for row in matches}, {first.username, second.username})
        self.assertEqual({row['id'] for row in matches}, {first.pk, second.pk})
        for row in matches:
            self.assertEqual(set(row), {'id', 'display_name', 'username', 'role', 'roles', 'department'})
        second.is_active = False
        second.save()
        self.assertNotIn(second.pk, [row['id'] for row in self.client.get('/api/auth/directory/').data])

    def test_deactivated_user_loses_access_and_refresh(self):
        tokens = self.login('member')
        User.objects.filter(pk=self.users['member'].pk).update(is_active=False)
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)
        self.assertEqual(self.client.post('/api/auth/refresh/', {'refresh': tokens['refresh']}).status_code, 401)

    def test_password_change_revokes_access_and_refresh(self):
        tokens = self.login('member')
        response = self.client.post(
            '/api/auth/password/', {'old_password': PASSWORD, 'new_password': 'Changed-Only-For-Tests-893'}
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 401)
        self.assertEqual(self.client.post('/api/auth/refresh/', {'refresh': tokens['refresh']}).status_code, 401)
        self.assertNotIn('Changed-Only', str(list(AuditLog.objects.values('detail'))))

    def test_wrong_original_password_does_not_change_password(self):
        self.login('member')
        response = self.client.post(
            '/api/auth/password/', {'old_password': 'incorrect', 'new_password': 'Changed-Only-For-Tests-893'}
        )
        self.assertEqual(response.status_code, 400)
        self.users['member'].refresh_from_db()
        self.assertTrue(self.users['member'].check_password(PASSWORD))

    def test_password_rejects_non_object_json_without_changing_credentials(self):
        self.login('member')
        self.client.raise_request_exception = False
        before = self.users['member'].password
        for payload in [[], ['invalid'], 'invalid', 123, True]:
            with self.subTest(payload=payload):
                response = self.client.post('/api/auth/password/', payload, format='json')
                self.assertEqual(response.status_code, 400)
        self.users['member'].refresh_from_db()
        self.assertEqual(self.users['member'].password, before)
        self.assertFalse(AuditLog.objects.filter(operation='user.password').exists())

    def test_password_endpoint_is_throttled_per_user(self):
        # 改密要先校验原密码；不限流等于给已登录会话一个无限次的口令猜测入口。
        from unittest.mock import patch

        from apps.accounts.api import PasswordThrottle

        self.login('member')
        wrong = {'old_password': 'incorrect', 'new_password': 'Changed-Only-For-Tests-893'}
        with patch.dict(PasswordThrottle.THROTTLE_RATES, {'password': '3/min'}):
            for _ in range(3):
                self.assertEqual(self.client.post('/api/auth/password/', wrong).status_code, 400)
            self.assertEqual(self.client.post('/api/auth/password/', wrong).status_code, 429)
            # 只挡改密，不连累本人的其他接口。
            self.assertEqual(self.client.get('/api/auth/me/').status_code, 200)
        self.users['member'].refresh_from_db()
        self.assertTrue(self.users['member'].check_password(PASSWORD))

    def test_last_admin_cannot_be_demoted_or_deactivated(self):
        self.login()
        url = f'/api/auth/users/{self.users["admin"].pk}/'
        for data in ({'role': 'member'}, {'is_active': False}):
            response = self.client.patch(url, data)
            self.assertEqual(response.status_code, 400, response.data)
        self.users['admin'].refresh_from_db()
        self.assertTrue(self.users['admin'].is_active)
        self.assertEqual(self.users['admin'].role, 'admin')

    def test_user_create_and_password_validation(self):
        self.login()
        response = self.client.post(
            '/api/auth/users/', {'username': 'new', 'role': 'member', 'password': PASSWORD, 'is_superuser': True}
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn('password', response.data)
        self.assertFalse(User.objects.get(username='new').is_superuser)

    def test_user_writes_replay_by_operation_key_without_storing_password(self):
        from apps.core.models import ActionReceipt

        self.login()
        bare = APIClient()
        bare.force_authenticate(self.users['admin'])
        data = {'username': 'retried', 'role': 'member', 'password': PASSWORD}
        response = bare.post('/api/auth/users/', data, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('Idempotency-Key', response.data)
        self.assertFalse(User.objects.filter(username='retried').exists())
        key = str(uuid.uuid4())
        first = self.client.post('/api/auth/users/', data, HTTP_IDEMPOTENCY_KEY=key)
        # 网络重试带同一操作标识：回放首次的 201 和同一用户，而不是报「用户名已存在」。
        retry = self.client.post('/api/auth/users/', data, HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual((first.status_code, retry.status_code), (201, 201), retry.data)
        self.assertEqual(retry.data['id'], first.data['id'])
        self.assertEqual(User.objects.filter(username='retried').count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(operation='user.create', resource=f'user:{first.data["id"]}').count(), 1
        )
        changed = self.client.post('/api/auth/users/', {**data, 'password': 'other'}, HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(changed.status_code, 409, changed.data)
        receipt = ActionReceipt.objects.get(key=key)
        self.assertNotIn(PASSWORD, str(receipt.result) + receipt.fingerprint)
        self.assertNotIn('password', receipt.result)

        target = User.objects.get(username='retried')
        key = str(uuid.uuid4())
        url = f'/api/auth/users/{target.pk}/'
        for _ in range(2):
            response = self.client.patch(url, {'display_name': '重试改名'}, HTTP_IDEMPOTENCY_KEY=key)
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(AuditLog.objects.filter(operation='user.update', resource=f'user:{target.pk}').count(), 1)
        self.assertEqual(self.client.patch(url, {'display_name': '另一个'}, HTTP_IDEMPOTENCY_KEY=key).status_code, 409)
        self.assertEqual(bare.patch(url, {'display_name': '缺标识'}, format='json').status_code, 400)
        target.refresh_from_db()
        self.assertEqual(target.display_name, '重试改名')

    def test_admin_can_assign_short_common_numeric_and_custom_passwords(self):
        self.login()
        for index, password in enumerate(('x', 'password', '123456', '  自定义密码  ', 'a' * 160)):
            with self.subTest(index=index):
                response = self.client.post(
                    '/api/auth/users/',
                    {
                        'username': f'initial-{index}',
                        'role': 'member',
                        'password': password,
                    },
                )
                self.assertEqual(response.status_code, 201, response.data)
                target = User.objects.get(pk=response.data['id'])
                self.assertTrue(target.check_password(password))
                self.assertNotEqual(target.password, password)
                self.assertNotIn('password', response.data)
                response = self.client.patch(f'/api/auth/users/{target.pk}/', {'password': '1'})
                self.assertEqual(response.status_code, 200, response.data)
                target.refresh_from_db()
                self.assertTrue(target.check_password('1'))
                self.assertNotIn('password', response.data)
        self.assertNotIn('password', str(list(AuditLog.objects.values_list('detail', flat=True))))

    def test_admin_password_is_required_on_create_and_omitted_edit_preserves_it(self):
        self.login()
        for data in ({}, {'password': ''}, {'password': None}):
            response = self.client.post('/api/auth/users/', {'username': 'missing-password', **data}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('密码', str(response.data))
        target = self.users['member']
        response = self.client.patch(f'/api/auth/users/{target.pk}/', {'display_name': '只改姓名'})
        self.assertEqual(response.status_code, 200, response.data)
        target.refresh_from_db()
        self.assertTrue(target.check_password(PASSWORD))

    def test_only_admin_can_create_or_reset_initial_passwords(self):
        for name, actor in self.users.items():
            if name == 'admin':
                continue
            self.client.force_authenticate(actor)
            self.assertEqual(
                self.client.post('/api/auth/users/', {'username': 'unauthorized', 'password': '1'}).status_code, 403
            )
            self.assertEqual(self.client.patch(f'/api/auth/users/{actor.pk}/', {'password': '1'}).status_code, 403)
            actor.refresh_from_db()
            self.assertTrue(actor.check_password(PASSWORD))

    def test_self_service_password_errors_are_chinese_and_keep_strength_checks(self):
        from django.utils.translation import override

        self.login('member')
        with override('en'):
            response = self.client.post('/api/auth/password/', {'old_password': PASSWORD, 'new_password': '123456'})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(
            set(map(str, response.data)),
            {
                '密码至少需要 12 个字符。',
                '这个密码太常见了，请换一个密码。',
                '密码不能只包含数字。',
            },
        )
        response = self.client.post('/api/auth/password/', {'old_password': PASSWORD, 'new_password': 'member'})
        self.assertIn('密码不能与用户名、姓名等个人信息过于相似。', list(map(str, response.data)))
        self.users['member'].refresh_from_db()
        self.assertTrue(self.users['member'].check_password(PASSWORD))

    def test_public_uploads_and_removed_endpoints_do_not_exist(self):
        self.login()
        for url in ['/media/a.pdf', '/api/ai/chat/', '/api/oa/', '/api/production/', '/admin/']:
            self.assertEqual(self.client.get(url).status_code, 404)

    @override_settings(APP_ENVIRONMENT='production')
    def test_login_is_throttled(self):
        for _ in range(10):
            response = self.client.post('/api/auth/login/', {'username': 'member', 'password': 'incorrect'})
            self.assertEqual(response.status_code, 401)
        self.assertEqual(
            self.client.post('/api/auth/login/', {'username': 'member', 'password': PASSWORD}).status_code, 429
        )

    def attempt(self, username, password, address):
        return self.client.post(
            '/api/auth/login/', {'username': username, 'password': password}, REMOTE_ADDR=address
        ).status_code

    @override_settings(APP_ENVIRONMENT='production')
    def test_password_guessing_from_rotating_addresses_locks_only_that_account(self):
        """换来源 IP 轮番猜同一账号：失败 10 次后暂停该账号密码登录（密码正确也拒绝），不影响其他账号。"""
        for i in range(10):
            self.assertEqual(self.attempt('member', 'incorrect', f'198.51.100.{i}'), 401)
        self.assertEqual(self.attempt('member', PASSWORD, '198.51.100.50'), 429)
        self.assertEqual(self.attempt('admin', PASSWORD, '198.51.100.51'), 200)
        # 不存在的账号同样计数并给出相同响应，不暴露账号是否存在。
        for i in range(10):
            self.assertEqual(self.attempt('ghost', 'incorrect', f'203.0.113.{i}'), 401)
        locked = self.client.post(
            '/api/auth/login/', {'username': 'ghost', 'password': 'x'}, REMOTE_ADDR='203.0.113.50'
        )
        self.assertEqual(locked.status_code, 429)
        self.assertIn('连续登录失败', str(locked.data))
        cache.clear()
        self.assertEqual(self.attempt('member', PASSWORD, '198.51.100.52'), 200)

    @override_settings(APP_ENVIRONMENT='production')
    def test_username_variants_share_one_failure_count(self):
        """登录按去掉首尾空白后的用户名认证：前后加空格、数字写法都算同一账号，不能借此另起计数。"""
        member = self.users['member']
        member.username = '1001'
        member.save(update_fields=['username'])
        variants = [' 1001', '1001 ', '  1001', '1001\t', 1001, ' 1001 ', '\n1001', '1001  ', '   1001', 1001]
        for i, username in enumerate(variants):
            response = self.client.post(
                '/api/auth/login/',
                {'username': username, 'password': 'incorrect'},
                format='json',
                REMOTE_ADDR=f'198.51.100.{i}',
            )
            self.assertEqual(response.status_code, 401, (username, response.data))
        self.assertEqual(self.attempt('1001', PASSWORD, '198.51.100.60'), 429)

    def lock(self, username, network='198.51.100'):
        for i in range(10):
            self.assertEqual(self.attempt(username, 'incorrect', f'{network}.{i}'), 401)
        self.assertEqual(self.attempt(username, PASSWORD, f'{network}.200'), 429)

    @override_settings(APP_ENVIRONMENT='production')
    def test_admin_sees_and_lifts_a_login_lock(self):
        """有人故意输错锁住账号时，管理员在用户管理看到锁定并解除，原密码立即可用；同一操作重试只记一次。"""
        self.lock('member')
        self.login('admin', remote_addr='192.0.2.10')
        rows = {row['username']: row for row in self.client.get('/api/auth/users/').data['results']}
        self.assertIsNotNone(rows['member']['login_locked_until'])
        self.assertIsNone(rows['finance']['login_locked_until'])
        url = f'/api/auth/users/{self.users["member"].pk}/unlock-login/'
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, HTTP_IDEMPOTENCY_KEY='unlock-member-1')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['login_locked_until'])
        self.assertEqual(self.client.post(url, HTTP_IDEMPOTENCY_KEY='unlock-member-1').data, response.data)
        logs = AuditLog.objects.filter(operation='user.unlock_login', resource=f'user:{self.users["member"].pk}')
        self.assertEqual([log.detail for log in logs], [{'locked': True}])
        self.assertIsNone(self.client.get(f'/api/auth/users/{self.users["member"].pk}/').data['login_locked_until'])
        self.assertEqual(self.attempt('member', PASSWORD, '198.51.100.201'), 200)

    @override_settings(APP_ENVIRONMENT='production')
    def test_only_admins_can_lift_a_login_lock(self):
        self.lock('member')
        for role in ('hr_admin', 'manager'):
            self.login(role, remote_addr=f'192.0.2.{20 + len(role)}')
            response = self.client.post(f'/api/auth/users/{self.users["member"].pk}/unlock-login/')
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.attempt('member', PASSWORD, '198.51.100.202'), 429)
        self.assertFalse(AuditLog.objects.filter(operation='user.unlock_login').exists())

    @override_settings(APP_ENVIRONMENT='production')
    def test_login_reset_lifts_the_login_lock(self):
        """锁定提示让用户找管理员重设密码：网页重设、本人修改、服务器 changepassword 都经 User.save，提交后同时解除。"""
        self.lock('member')
        self.login('admin', remote_addr='192.0.2.30')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f'/api/auth/users/{self.users["member"].pk}/', {'password': 'Brand-new-member-2026'}
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['login_locked_until'])
        self.assertEqual(self.attempt('member', 'Brand-new-member-2026', '198.51.100.203'), 200)
        self.lock('finance', network='203.0.113')
        finance = self.users['finance']
        with self.captureOnCommitCallbacks(execute=True):
            finance.set_password('Finance-reset-2026')
            finance.save()
        self.assertEqual(self.attempt('finance', 'Finance-reset-2026', '203.0.113.201'), 200)
        # 只改姓名等不涉及密码的保存不解除锁定。
        self.lock('warehouse', network='192.0.2')
        warehouse = self.users['warehouse']
        with self.captureOnCommitCallbacks(execute=True):
            warehouse.display_name = '仓库'
            warehouse.save()
        self.assertEqual(self.attempt('warehouse', PASSWORD, '192.0.2.201'), 429)

    @override_settings(APP_ENVIRONMENT='production')
    def test_unlock_login_command_frees_a_locked_admin(self):
        """管理员本人被锁、无法登录网页时，在服务器执行 unlock_login 立即解除，不改密码。"""
        self.lock('admin')
        out = io.StringIO()
        call_command('unlock_login', ' admin ', stdout=out)
        self.assertIn('已解除 admin 的登录暂停', out.getvalue())
        self.assertEqual(self.attempt('admin', PASSWORD, '198.51.100.204'), 200)
        log = AuditLog.objects.get(operation='user.unlock_login')
        self.assertEqual(
            (log.resource, log.detail), (f'user:{self.users["admin"].pk}', {'locked': True, 'via': 'command'})
        )
        out = io.StringIO()
        call_command('unlock_login', 'admin', stdout=out)
        self.assertIn('当前没有登录暂停', out.getvalue())

    @override_settings(APP_ENVIRONMENT='production')
    def test_successful_login_resets_the_account_failure_count(self):
        for i in range(9):
            self.assertEqual(self.attempt('member', 'incorrect', f'192.0.2.{i}'), 401)
        self.assertEqual(self.attempt('member', PASSWORD, '192.0.2.20'), 200)
        for i in range(9):
            self.assertEqual(self.attempt('member', 'incorrect', f'192.0.2.{30 + i}'), 401)
        self.assertEqual(self.attempt('member', PASSWORD, '192.0.2.60'), 200)

    @override_settings(APP_ENVIRONMENT='development')
    def test_development_login_does_not_lock_accounts(self):
        for i in range(12):
            self.assertEqual(self.attempt('member', 'incorrect', f'198.51.100.{i}'), 401)
        self.assertEqual(self.attempt('member', PASSWORD, '198.51.100.99'), 200)

    @override_settings(APP_ENVIRONMENT='development')
    def test_development_login_does_not_throttle(self):
        for _ in range(12):
            response = self.client.post('/api/auth/login/', {'username': 'member', 'password': 'incorrect'})
            self.assertEqual(response.status_code, 401)
        self.assertEqual(
            self.client.post('/api/auth/login/', {'username': 'member', 'password': PASSWORD}).status_code, 200
        )

    def test_development_relaxes_only_the_per_account_api_limit(self):
        """浏览器测试与联调以 development 运行：每账号接口上限放宽十倍，其余限流与生产一致。"""
        import json
        import os
        import subprocess
        import sys

        from django.conf import settings

        script = "import json; from config import settings as s; print(json.dumps(s.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']))"
        rates = {}
        for environment in ('production', 'development'):
            env = {**os.environ, 'APP_ENVIRONMENT': environment}
            env.pop('DJANGO_SETTINGS_MODULE', None)
            output = subprocess.check_output([sys.executable, '-c', script], cwd=settings.BASE_DIR, env=env, text=True)
            rates[environment] = json.loads(output)
        self.assertEqual(rates['production']['user'], '600/min')
        self.assertEqual(rates['development']['user'], '6000/min')
        self.assertEqual(
            {k: v for k, v in rates['development'].items() if k != 'user'},
            {k: v for k, v in rates['production'].items() if k != 'user'},
        )

    @override_settings(APP_ENVIRONMENT='production')
    def test_office_refreshes_have_independent_account_buckets_and_do_not_consume_login(self):
        from rest_framework_simplejwt.tokens import RefreshToken

        for index in range(50):
            user = User.objects.create_user(username=f'office-{index}', role='member')
            response = self.client.post('/api/auth/refresh/', {'refresh': str(RefreshToken.for_user(user))})
            self.assertEqual(response.status_code, 200, response.data)
        # All fifty refreshes used the same IP; production login still permits exactly ten attempts.
        self.test_login_is_throttled()
        token = str(RefreshToken.for_user(self.users['member']))
        self.assertEqual(self.client.post('/api/auth/refresh/', {'refresh': token}).status_code, 200)

    @override_settings(APP_ENVIRONMENT='production')
    def test_refresh_limit_follows_account_across_tokens_and_ips(self):
        from rest_framework_simplejwt.tokens import RefreshToken

        tokens = [str(RefreshToken.for_user(self.users['member'])) for _ in range(2)]
        for index in range(31):
            response = self.client.post(
                '/api/auth/refresh/', {'refresh': tokens[index % 2]}, REMOTE_ADDR=f'198.51.100.{index + 1}'
            )
            self.assertEqual(response.status_code, 200 if index < 30 else 429, response.data)
        other = str(RefreshToken.for_user(self.users['manager']))
        self.assertEqual(self.client.post('/api/auth/refresh/', {'refresh': other}).status_code, 200)

    @override_settings(APP_ENVIRONMENT='production')
    def test_invalid_refresh_has_separate_ip_limit_and_cannot_consume_account_bucket(self):
        from rest_framework_simplejwt.tokens import RefreshToken

        token = str(RefreshToken.for_user(self.users['member']))
        # A genuine payload with a forged signature must never identify the account for throttling.
        forged = token.rsplit('.', 1)[0] + '.' + 'A' * 43
        for index in range(11):
            response = self.client.post(
                '/api/auth/refresh/',
                {'refresh': forged if index % 2 else 'invalid'},
                REMOTE_ADDR='198.51.100.10',
                HTTP_X_FORWARDED_FOR=f'203.0.113.{index}',
            )
            self.assertEqual(response.status_code, 401 if index < 10 else 429, response.data)
        for _ in range(30):
            self.assertEqual(
                self.client.post('/api/auth/refresh/', {'refresh': token}, REMOTE_ADDR='198.51.100.10').status_code, 200
            )
        self.assertEqual(
            self.client.post(
                '/api/auth/login/', {'username': 'member', 'password': PASSWORD}, REMOTE_ADDR='198.51.100.10'
            ).status_code,
            200,
        )

    @override_settings(APP_ENVIRONMENT='production')
    def test_refresh_rechecks_disabled_password_and_roles_after_successful_refresh(self):
        from rest_framework_simplejwt.tokens import RefreshToken

        user = self.users['admin']
        token = str(RefreshToken.for_user(user))
        self.assertEqual(self.client.post('/api/auth/refresh/', {'refresh': token}).status_code, 200)
        User.objects.filter(pk=user.pk).update(role='member')
        response = self.client.post('/api/auth/refresh/', {'refresh': token})
        self.assertEqual(response.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {response.data["access"]}')
        self.assertEqual(self.client.get('/api/auth/users/').status_code, 403)
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.assertEqual(self.client.post('/api/auth/refresh/', {'refresh': token}).status_code, 401)
        user.is_active = True
        user.set_password('Changed-Only-For-Test-982')
        user.save(update_fields=['is_active', 'password'])
        self.assertEqual(self.client.post('/api/auth/refresh/', {'refresh': token}).status_code, 401)

    def test_remember_login_extends_refresh_lifetime_and_still_revokes(self):
        default_tokens = self.login('member')
        default_refresh = RefreshToken(default_tokens['refresh'])
        default_access = AccessToken(default_tokens['access'])
        # 签发与到期分两次取当前时间，恰好跨秒时相差 1 秒。
        self.assertAlmostEqual(
            default_refresh['exp'] - default_refresh['iat'], int(timedelta(hours=12).total_seconds()), delta=1
        )
        self.assertAlmostEqual(
            default_access['exp'] - default_access['iat'], int(timedelta(minutes=15).total_seconds()), delta=1
        )

        remember_response = self.client.post(
            '/api/auth/login/',
            {'username': 'member', 'password': PASSWORD, 'remember': True},
            format='json',
        )
        self.assertEqual(remember_response.status_code, 200, remember_response.data)
        remember_refresh = RefreshToken(remember_response.data['refresh'])
        remember_access = AccessToken(remember_response.data['access'])
        self.assertAlmostEqual(
            remember_refresh['exp'] - remember_refresh['iat'], int(timedelta(days=30).total_seconds()), delta=1
        )
        self.assertAlmostEqual(
            remember_access['exp'] - remember_access['iat'], int(timedelta(minutes=15).total_seconds()), delta=1
        )

        # 长期刷新令牌可正常续期，且退出后立即吊销。
        self.assertEqual(
            self.client.post(
                '/api/auth/refresh/', {'refresh': remember_response.data['refresh']}, format='json'
            ).status_code,
            200,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {remember_response.data["access"]}')
        self.assertEqual(
            self.client.post(
                '/api/auth/logout/', {'refresh': remember_response.data['refresh']}, format='json'
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                '/api/auth/refresh/', {'refresh': remember_response.data['refresh']}, format='json'
            ).status_code,
            401,
        )

    @override_settings(APP_ENVIRONMENT='production')
    def test_malformed_refresh_requests_share_invalid_bucket(self):
        for index in range(11):
            data = [{}, {'refresh': None}, {'refresh': []}, ['invalid']][index % 4]
            response = self.client.post('/api/auth/refresh/', data, format='json')
            self.assertEqual(response.status_code, 400 if index < 10 else 429, response.data)

    def test_environment_defaults_to_production_and_rejects_typos(self):
        import os
        import subprocess
        import sys

        env = dict(os.environ)
        env.pop('APP_ENVIRONMENT', None)
        for value, expected in [(None, 'production'), ('development', 'development'), ('develpment', None)]:
            current = env if value is None else {**env, 'APP_ENVIRONMENT': value}
            result = subprocess.run(
                [sys.executable, '-c', 'from config.settings import APP_ENVIRONMENT; print(APP_ENVIRONMENT)'],
                env=current,
                capture_output=True,
                text=True,
            )
            if expected:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)
            else:
                self.assertNotEqual(result.returncode, 0)
