import base64
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core import ai
from apps.core.models import ActionReceipt, AuditLog, Company
from apps.core.tests.ai_server import FakeAI, claude_reply, configure, openai_reply

SCHEMA = {
    'type': 'object',
    'properties': {
        'name': {'type': 'string'},
        'rows': {'type': 'array', 'items': {'type': 'integer'}},
        'note': {'type': ['string', 'null']},
    },
    'required': ['name', 'rows', 'note'],
    'additionalProperties': False,
}
GOOD = {'name': '甲', 'rows': [1, 2], 'note': None}


class AIFixtures(TestCase):
    def setUp(self):
        cache.clear()
        pause = patch.object(ai, 'PAUSE', 0)
        pause.start()
        self.addCleanup(pause.stop)
        self.admin = User.objects.create_user('ai-admin', password='test-pass', role='admin')
        self.finance = User.objects.create_user('ai-finance', password='test-pass', role='finance')
        Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def save(self, data, key='ai-save', user=None):
        return self.client_for(user or self.admin).post(
            '/api/core/ai/settings/', data, format='json', HTTP_IDEMPOTENCY_KEY=key
        )

    def ask(self, **options):
        return ai.ask('系统说明', ['问题'], SCHEMA, actor=self.admin, purpose='unit', source='表.xlsx', **options)[0]


class AISettingsTests(AIFixtures):
    def test_only_an_admin_can_read_or_change_the_provider(self):
        for user in (self.finance, User.objects.create_user('ai-manager', password='test-pass', role='manager')):
            client = self.client_for(user)
            self.assertEqual(client.get('/api/core/ai/settings/').status_code, 403)
            for name in ('settings', 'models', 'test'):
                self.assertEqual(client.post(f'/api/core/ai/{name}/', {}, format='json').status_code, 403)

    def test_every_built_in_provider_has_a_usable_address_and_can_be_chosen(self):
        rows = self.client_for(self.admin).get('/api/core/ai/settings/').data['providers']
        regions = {row['region'] for row in rows}
        self.assertEqual(regions, {'cn', 'global', 'custom'})
        for number, row in enumerate(rows):
            with self.subTest(provider=row['key']):
                address = row['base_url'].replace('<资源名>', 'demo').replace('<地域>', 'us-east-1')
                response = self.save(
                    {
                        'enabled': True,
                        'provider': row['key'],
                        'base_url': address or 'https://ai.example.com/v1',
                        'model': 'some-model',
                        'api_key': 'sk-one',
                    },
                    key=f'ai-each-{number}',
                )
                self.assertEqual(response.status_code, 200, response.data)
                self.assertTrue(ai.status()['ready'])

    def test_priority_is_opt_in_and_survives_a_legacy_save(self):
        data = {'enabled': True, 'provider': 'deepseek', 'model': 'deepseek-flash', 'api_key': 'synthetic-test'}
        self.assertFalse(self.save(data).data['agent_priority'])
        self.assertTrue(self.save({**data, 'agent_priority': True}, key='opt-in').data['agent_priority'])
        self.assertTrue(self.save(data, key='old-client').data['agent_priority'])
        self.assertTrue(ai.priority_enabled())
        self.assertEqual(self.save({**data, 'agent_priority': 'yes'}, key='bad-flag').status_code, 400)

    def test_the_key_is_encrypted_and_never_comes_back(self):
        secret = 'sk-very-secret-value'
        response = self.save({'enabled': True, 'provider': 'deepseek', 'model': 'deepseek-flash', 'api_key': secret})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['key_configured'])
        self.assertEqual(response.data['base_url'], 'https://api.deepseek.com')
        company = Company.objects.get(pk=1)
        self.assertTrue(company.ai_key_encrypted.startswith('enc:v1:'))
        page = self.client_for(self.admin).get('/api/core/ai/settings/')
        for text in (
            json.dumps(response.data),
            json.dumps(page.data),
            company.ai_key_encrypted,
            json.dumps(list(AuditLog.objects.values('detail', 'resource')), default=str),
            json.dumps(list(ActionReceipt.objects.values('result', 'fingerprint', 'operation')), default=str),
        ):
            self.assertNotIn(secret, text)

    def test_a_saved_key_is_never_sent_to_a_new_address(self):
        self.save({'enabled': True, 'provider': 'deepseek', 'model': 'deepseek-flash', 'api_key': 'sk-one'}, key='a')
        for number, change in enumerate(
            ({'provider': 'moonshot', 'model': 'kimi-k3'}, {'base_url': 'https://elsewhere.example.com/v1'})
        ):
            response = self.save(change, key=f'b{number}')
            self.assertEqual(response.status_code, 400)
            self.assertIn('重新填写密钥', str(response.data))
            self.assertTrue(ai._key(Company.objects.get(pk=1)))
        # 先停用再换地址可以保存，但旧密钥随之清除。
        response = self.save({'enabled': False, 'base_url': 'https://elsewhere.example.com/v1'}, key='c')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['key_configured'])
        # 取模型列表同样不会拿已保存的密钥去问新地址。
        self.save({'enabled': True, 'provider': 'deepseek', 'model': 'deepseek-flash', 'api_key': 'sk-one'}, key='d')
        response = self.client_for(self.admin).post(
            '/api/core/ai/models/', {'provider': 'deepseek', 'base_url': 'https://elsewhere.example.com'}, format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('请先填写密钥', str(response.data))

    def test_unsafe_or_unfinished_addresses_are_refused(self):
        for number, (address, words) in enumerate(
            (
                ('http://api.example.com/v1', 'https'),
                ('ftp://api.example.com', 'https'),
                ('https://<资源名>.openai.azure.com/openai/v1', '换成自己的'),
                ('https://user:pass@api.example.com', '不能带账号'),
                ('https://api.example.com:99999/v1', 'https'),
                ('api.example.com', 'https'),
            )
        ):
            with self.subTest(address=address):
                response = self.save({'provider': 'custom', 'base_url': address, 'model': 'm'}, key=f'bad{number}')
                self.assertEqual(response.status_code, 400)
                self.assertIn(words, str(response.data))
        for number, address in enumerate(
            ('http://127.0.0.1:11434/v1', 'http://192.168.1.9:8000/v1', 'http://ollama:11434')
        ):
            response = self.save(
                {'enabled': True, 'provider': 'custom', 'base_url': address, 'model': 'm'}, key=f'local{number}'
            )
            self.assertEqual(response.status_code, 200, response.data)

    def test_the_model_list_comes_from_the_provider(self):
        with FakeAI(lambda body, path: (200, {'data': [{'id': 'b-model'}, {'id': 'a-model'}]})) as server:
            response = self.client_for(self.admin).post(
                '/api/core/ai/models/',
                {'provider': 'custom', 'base_url': f'{server.url}/v1', 'api_key': 'sk-once'},
                format='json',
            )
            self.assertEqual(response.data, {'models': ['a-model', 'b-model']})
            self.assertEqual(server.requests[0]['path'], '/v1/models')
            self.assertEqual(server.requests[0]['headers']['Authorization'], 'Bearer sk-once')
        self.assertEqual(Company.objects.get(pk=1).ai_key_encrypted, '')


class AICallTests(AIFixtures):
    def test_the_answer_must_follow_the_structure_and_every_call_is_recorded(self):
        with FakeAI(lambda body, path: {**GOOD, 'extra': 'x'}) as server:
            configure(f'{server.url}/v1')
            self.assertEqual(self.ask(), GOOD)
            sent = server.requests[0]
        self.assertEqual(sent['path'], '/v1/chat/completions')
        self.assertEqual(sent['headers']['Authorization'], 'Bearer sk-test-secret')
        self.assertEqual(sent['body']['response_format']['json_schema']['schema'], SCHEMA)
        self.assertEqual(sent['body']['messages'][1], {'role': 'user', 'content': '问题'})
        log = AuditLog.objects.get(operation='ai.ask')
        self.assertEqual(log.actor, self.admin)
        self.assertEqual(log.resource, 'ai:unit')
        self.assertEqual(
            {name: log.detail[name] for name in ('provider', 'model', 'file', 'images', 'tokens_in', 'tokens_out')},
            {
                'provider': 'custom',
                'model': 'test-model',
                'file': '表.xlsx',
                'images': 0,
                'tokens_in': 11,
                'tokens_out': 7,
            },
        )
        self.assertNotIn('问题', json.dumps(log.detail, ensure_ascii=False))

    def test_providers_without_structured_output_fall_back_once_and_are_remembered(self):
        def answer(body, path):
            kind = (body.get('response_format') or {}).get('type')
            if kind == 'json_schema':
                return 400, {'error': {'message': 'response_format json_schema is not supported'}}
            return (
                '<think>想一想 {"name": 1}</think>\n```json\n'
                + json.dumps({'name': '甲', 'rows': ['1', 2.0]})
                + '\n```'
            )

        with FakeAI(answer) as server:
            configure(f'{server.url}/v1')
            self.assertEqual(self.ask(), GOOD)
            self.assertEqual(self.ask(), GOOD)
            kinds = [request['body'].get('response_format', {}).get('type') for request in server.requests]
            system = server.requests[1]['body']['messages'][0]['content']
        self.assertEqual(kinds, ['json_schema', 'json_object', 'json_object'])
        self.assertIn('JSON', system)
        self.assertIn('"rows"', system)

    def test_a_malformed_answer_is_asked_again_only_once(self):
        answers = ['没有结果', {'name': '甲', 'rows': [1, 2]}]
        with FakeAI(lambda body, path: answers.pop(0)) as server:
            configure(f'{server.url}/v1')
            self.assertEqual(self.ask(), GOOD)
            self.assertEqual(len(server.requests), 2)
        with FakeAI(lambda body, path: {'name': '甲', 'rows': ['一']}) as server:
            configure(f'{server.url}/v1')
            with self.assertRaises(ai.AIError) as caught:
                self.ask()
            self.assertEqual(len(server.requests), 2)
        self.assertIn('不符合要求的格式', caught.exception.message)
        self.assertTrue(AuditLog.objects.filter(operation='ai.ask', detail__has_key='error').exists())

    def test_failures_are_explained_and_never_reveal_the_key(self):
        cases = {
            401: '不认可密钥',
            402: '余额不足',
            404: '地址或模型名称不对',
            413: '太大',
            429: '限制了调用次数',
            500: '暂时不可用',
            400: '没有接受这次请求',
        }
        for status, words in cases.items():
            with self.subTest(status=status):
                cache.clear()
                reply = (status, {'error': {'message': 'bad key sk-test-secret given'}})
                with FakeAI(lambda body, path, reply=reply: reply) as server:
                    configure(f'{server.url}/v1')
                    with self.assertRaises(ai.AIError) as caught:
                        self.ask()
                self.assertIn(words, caught.exception.message)
                self.assertNotIn('sk-test-secret', caught.exception.detail + caught.exception.message)
                self.assertIn('***', caught.exception.detail)
        self.assertNotIn('sk-test-secret', json.dumps(list(AuditLog.objects.values_list('detail', flat=True))))

    def test_long_answers_and_refusals_are_not_treated_as_results(self):
        for reply, words in (
            (openai_reply(GOOD, 'length'), '没有输出完'),
            (openai_reply('', 'content_filter'), '拒绝处理'),
            ({'message': 'hello'}, '不是兼容 OpenAI'),
        ):
            with self.subTest(words=words), FakeAI(lambda body, path, reply=reply: (200, reply)) as server:
                configure(f'{server.url}/v1')
                with self.assertRaises(ai.AIError) as caught:
                    self.ask()
                self.assertIn(words, caught.exception.message)

    def test_a_redirect_is_not_followed_with_the_key(self):
        with FakeAI(lambda body, path: GOOD) as target:
            for provider in ('custom', 'anthropic'):
                with FakeAI(lambda body, path: (307, {}, {'Location': f'{target.url}{path}'})) as server:
                    configure(server.url, provider=provider, model='claude-opus-5-6')
                    with self.assertRaises(ai.AIError) as caught:
                        self.ask()
                    self.assertIn('跳转', caught.exception.message)
            self.assertEqual(target.requests, [])

    def test_cost_is_estimated_and_the_monthly_limit_stops_new_calls(self):
        answers = [{'name': '甲', 'rows': ['一']}, GOOD, GOOD]
        with FakeAI(lambda body, path: answers.pop(0)) as server:
            configure(f'{server.url}/v1')
            company = Company.objects.get(pk=1)
            company.ai_settings.update(price_in='1000', price_out='2000', monthly_limit='0.0001')
            company.save()
            self.ask()
            self.assertEqual(len(server.requests), 2)
            log = AuditLog.objects.filter(operation='ai.ask').get()
            # 答非所问的那一次也算钱。
            single = ai._cost(company.ai_settings, log.detail['tokens_in'] // 2, log.detail['tokens_out'] // 2)
            self.assertGreater(single, 0)
            self.assertEqual(Decimal(log.detail['cost']), single * 2)
            with self.assertRaisesMessage(ai.AIError, '已到上限 0.0001 元'):
                self.ask()
            self.assertEqual(len(server.requests), 2)
            log.created_at = timezone.now() - timedelta(days=40)
            log.save()
            self.ask()
        now = self.client_for(self.admin).get('/api/core/ai/usage/').data
        self.assertEqual((now['total']['calls'], now['reached'], now['by_person'][0]['label']), (1, True, 'ai-admin'))
        past = self.client_for(self.admin).get(f'/api/core/ai/usage/?month={log.created_at:%Y-%m}').data
        self.assertEqual(past['total']['calls'], 1)
        self.assertEqual(self.client_for(self.admin).get('/api/core/ai/usage/?month=x').status_code, 400)
        self.assertEqual(self.client_for(self.finance).get('/api/core/ai/usage/').status_code, 403)

    def test_a_limit_needs_prices(self):
        configure('https://a.example.com/v1')
        self.assertEqual(self.save({'monthly_limit': '100'}).status_code, 400)
        self.assertEqual(self.save({'monthly_limit': '-1'}, 'k2').status_code, 400)
        saved = self.save({'monthly_limit': '100', 'price_in': '2', 'price_out': '8.5'}, 'k3')
        self.assertEqual((saved.status_code, saved.data['monthly_limit'], saved.data['price_out']), (200, '100', '8.5'))
        self.assertEqual(self.save({'monthly_limit': ''}, 'k4').data['monthly_limit'], '')

    def test_retries_stop_before_the_proxy_gives_up(self):
        configure('http://127.0.0.1:1/v1')
        with patch.object(ai, 'TOTAL', 1), self.assertRaisesMessage(ai.AIError, '用时太长'):
            self.ask()

    def test_a_silent_or_unreachable_service_is_reported(self):
        configure('http://127.0.0.1:9/v1')
        with self.assertRaises(ai.AIError) as caught:
            self.ask()
        self.assertIn('连接不上', caught.exception.message)
        with FakeAI(lambda body, path: GOOD) as server:
            configure(f'{server.url}/v1')
            with patch.object(ai._OPENER, 'open', side_effect=TimeoutError), self.assertRaises(ai.AIError) as caught:
                self.ask(timeout=3)
        self.assertIn('3 秒内没有回答', caught.exception.message)

    def test_nothing_is_sent_when_ai_is_off(self):
        with FakeAI(lambda body, path: GOOD) as server:
            configure(f'{server.url}/v1', enabled=False)
            with self.assertRaises(ai.AIError) as caught:
                self.ask()
            self.assertEqual(server.requests, [])
        self.assertIn('还没有启用', caught.exception.message)

    def test_claude_goes_through_the_official_sdk(self):
        with FakeAI(lambda body, path: GOOD) as server:
            configure(server.url, provider='anthropic', model='claude-opus-5-6', key='sk-ant-test')
            self.assertEqual(self.ask(images=[[('image/png', b'png-bytes')]]), GOOD)
            configure(server.url, provider='anthropic', model='claude-haiku-5-5', key='sk-ant-test')
            self.assertEqual(self.ask(), GOOD)
            configure(server.url, provider='anthropic', model='claude-sonnet-4-5', key='sk-ant-test')
            self.assertEqual(self.ask(), GOOD)
        first, haiku, older = server.requests
        headers = {name.lower(): value for name, value in first['headers'].items()}
        self.assertTrue(first['path'].startswith('/v1/messages'))
        self.assertEqual(headers['authorization'], 'Bearer sk-ant-test')
        self.assertIn('server-side-fallback-2026-07-01', headers['anthropic-beta'])
        self.assertEqual(first['body']['fallbacks'], 'default')
        self.assertEqual(
            first['body']['output_config'],
            {'format': {'type': 'json_schema', 'schema': SCHEMA}, 'effort': 'medium'},
        )
        image, text = first['body']['messages'][0]['content']
        self.assertEqual(base64.b64decode(image['source']['data']), b'png-bytes')
        self.assertEqual(text['text'], '问题')
        self.assertNotIn('fallbacks', haiku['body'])
        self.assertEqual(haiku['body']['output_config']['effort'], 'medium')
        self.assertNotIn('effort', older['body']['output_config'])

    def test_claude_stop_reasons_and_errors(self):
        cases = (
            ((200, claude_reply('', 'refusal')), '拒绝处理', 1),
            ((200, claude_reply('{', 'max_tokens')), '没有输出完', 1),
            ((200, claude_reply('', 'schema_enforcement_failed')), '不符合要求的格式', 2),
            ((401, {'type': 'error', 'error': {'type': 'authentication_error', 'message': 'x'}}), '不认可密钥', 1),
            ((529, {'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'x'}}), '暂时不可用', 2),
        )
        for reply, words, calls in cases:
            with self.subTest(words=words), FakeAI(lambda body, path, reply=reply: reply) as server:
                configure(server.url, provider='anthropic', model='claude-opus-5-6')
                with self.assertRaises(ai.AIError) as caught:
                    self.ask()
                self.assertIn(words, caught.exception.message)
                self.assertEqual(len(server.requests), calls)

    def test_several_questions_keep_their_order(self):
        def answer(body, path):
            return {**GOOD, 'name': body['messages'][1]['content']}

        with FakeAI(answer) as server:
            configure(f'{server.url}/v1')
            questions = [f'第{number}页' for number in range(9)]
            answers = ai.ask('系统', questions, SCHEMA, actor=self.admin, purpose='unit')
        self.assertEqual([row['name'] for row in answers], questions)
        self.assertEqual(AuditLog.objects.filter(operation='ai.ask').count(), 1)
        self.assertEqual(AuditLog.objects.get(operation='ai.ask').detail['tokens_in'], 99)


class AIRetryTests(AIFixtures):
    def test_a_busy_provider_is_asked_once_more(self):
        for status in (429, 503):
            replies = [(status, {'error': {'message': 'busy'}}), GOOD]
            with self.subTest(status=status), FakeAI(lambda body, path, replies=replies: replies.pop(0)) as server:
                configure(f'{server.url}/v1')
                self.assertEqual(self.ask(), GOOD)
                self.assertEqual(len(server.requests), 2)

    def test_a_wrong_key_is_not_asked_again(self):
        with FakeAI(lambda body, path: (401, {'error': {'message': 'no'}})) as server:
            configure(f'{server.url}/v1')
            with self.assertRaises(ai.AIError):
                self.ask()
            self.assertEqual(len(server.requests), 1)

    def test_tokens_of_unusable_answers_are_counted(self):
        for reply in (openai_reply('{', 'length'), openai_reply('', 'content_filter')):
            with FakeAI(lambda body, path, reply=reply: (200, reply)) as server:
                configure(f'{server.url}/v1')
                with self.assertRaises(ai.AIError):
                    self.ask()
        with FakeAI(lambda body, path: (200, claude_reply('{', 'max_tokens'))) as server:
            configure(server.url, provider='anthropic', model='claude-opus-5-6')
            with self.assertRaises(ai.AIError):
                self.ask()
        used = [log.detail['tokens_in'] for log in AuditLog.objects.filter(operation='ai.ask').order_by('pk')]
        self.assertEqual(used, [11, 11, 21])


class AIDocumentModelTests(AIFixtures):
    PHOTO = [[('image/png', b'png-bytes')]]

    def document(self, url, **extra):
        return {'provider': 'custom', 'base_url': url, 'model': 'see-1', **extra}

    def test_whole_files_go_only_to_the_model_chosen_for_them(self):
        with FakeAI(lambda body, path: GOOD) as main, FakeAI(lambda body, path: GOOD) as other:
            configure(f'{main.url}/v1')
            response = self.save(
                {
                    'price_in': '1',
                    'price_out': '1',
                    'document': self.document(f'{other.url}/v1', api_key='sk-files', price_in='1000', price_out='1000'),
                }
            )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data['document']['key_configured'])
            self.ask()
            self.ask(images=self.PHOTO)
            self.ask(document=True)
            self.assertEqual((len(main.requests), len(other.requests)), (1, 2))
            self.assertEqual(other.requests[0]['headers']['Authorization'], 'Bearer sk-files')
            self.assertEqual(other.requests[0]['body']['model'], 'see-1')
            self.assertEqual(main.requests[0]['headers']['Authorization'], 'Bearer sk-test-secret')
        costs = list(AuditLog.objects.filter(operation='ai.ask').order_by('pk').values_list('detail__cost', flat=True))
        self.assertEqual(costs, ['0.0000', '0.0180', '0.0180'])
        for text in (
            json.dumps(response.data),
            json.dumps(list(AuditLog.objects.values('detail')), default=str),
            json.dumps(list(ActionReceipt.objects.values('result', 'fingerprint')), default=str),
        ):
            self.assertNotIn('sk-files', text)

    def test_the_main_key_is_shared_only_with_the_same_address(self):
        with FakeAI(lambda body, path: GOOD) as server:
            configure(f'{server.url}/v1')
            response = self.save({'document': self.document(f'{server.url}/v1')}, key='same')
            self.assertEqual(response.status_code, 200, response.data)
            self.ask(images=self.PHOTO)
            self.assertEqual(server.requests[0]['headers']['Authorization'], 'Bearer sk-test-secret')
        document = {'provider': 'moonshot', 'model': 'see-1'}
        response = self.save({'document': document}, key='elsewhere')
        self.assertEqual(response.status_code, 400)
        self.assertIn('请填写密钥', str(response.data))
        self.assertEqual(self.save({'document': {**document, 'api_key': 'sk-files'}}, key='own').status_code, 200)
        # 文件识别换地址后，原来那把密钥也不跟过去。
        moved = {**document, 'base_url': 'https://elsewhere.example.com/v1'}
        self.assertEqual(self.save({'document': moved}, key='moved').status_code, 400)
        response = self.client_for(self.admin).post('/api/core/ai/models/', {**moved, 'document': True}, format='json')
        self.assertIn('请先填写密钥', str(response.data))
        # 改其他设置不影响；取消另选时密钥一并清除。
        self.assertEqual(self.save({'documents': False}, key='keep').data['document']['model'], 'see-1')
        self.assertIsNone(self.save({'document': None}, key='off').data['document'])
        self.assertEqual(Company.objects.get(pk=1).ai_document_key_encrypted, '')

    def test_a_limit_needs_both_prices_and_bad_input_names_the_part(self):
        configure('https://a.example.com/v1')
        document = self.document('https://b.example.com/v1', api_key='sk-files')
        prices = {'price_in': '1', 'price_out': '1', 'monthly_limit': '10'}
        response = self.save({**prices, 'document': document}, key='a')
        self.assertIn('文件识别模型的也要填', str(response.data))
        document |= {'price_in': '2', 'price_out': '3'}
        self.assertEqual(self.save({**prices, 'document': document}, key='b').status_code, 200)
        for number, bad in enumerate(({'model': ''}, {'provider': 'x'}, {'price_in': '-1'}, {'secret': 1})):
            response = self.save({'document': {**document, **bad}}, key=f'bad{number}')
            self.assertEqual(response.status_code, 400)
            self.assertIn('文件识别模型', str(response.data))

    def test_the_connection_test_checks_each_model_for_its_own_work(self):
        with FakeAI(lambda body, path: {'answer': '数量'}) as main:
            with FakeAI(lambda body, path: {'answer': '4827'}) as other:
                configure(f'{main.url}/v1')
                self.save({'document': self.document(f'{other.url}/v1', api_key='sk-files')})
                result = self.client_for(self.admin).post('/api/core/ai/test/', {}, format='json').data
                self.assertEqual((result['text'], result['vision'], result['error']), (True, True, ''))
                self.assertEqual((len(main.requests), len(other.requests)), (1, 1))
            result = self.client_for(self.admin).post('/api/core/ai/test/', {}, format='json').data
        self.assertEqual((result['text'], result['vision']), (True, False))
        self.assertIn('文件识别模型：连接不上', result['error'])


class AIConnectionTestTests(AIFixtures):
    def run_test(self, answer):
        with FakeAI(answer) as server:
            configure(f'{server.url}/v1', enabled=False)
            response = self.client_for(self.admin).post('/api/core/ai/test/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Company.objects.get(pk=1).ai_settings['tested'], response.data)
        return response.data

    def test_it_reports_whether_the_model_can_really_see(self):
        def sees(body, path):
            return {'answer': '4827' if isinstance(body['messages'][1]['content'], list) else '数量'}

        result = self.run_test(sees)
        self.assertEqual((result['text'], result['vision'], result['error']), (True, True, ''))

        def blind(body, path):
            if isinstance(body['messages'][1]['content'], list):
                return 400, {'error': {'message': 'image not supported'}}
            return {'answer': '数量'}

        result = self.run_test(blind)
        self.assertEqual((result['text'], result['vision'], result['error']), (True, False, ''))

    def test_a_wrong_key_is_shown_with_the_providers_own_words(self):
        result = self.run_test(lambda body, path: (401, {'error': {'message': 'Invalid token'}}))
        self.assertFalse(result['text'])
        self.assertIn('不认可密钥', result['error'])
        self.assertIn('Invalid token', result['error'])

    def test_changing_the_model_clears_the_old_test_result(self):
        self.run_test(lambda body, path: {'answer': '数量 4827'})
        response = self.save({'model': 'another-model'})
        self.assertIsNone(response.data['tested'])

    def test_fast_model_routes_light_purposes_while_deep_purposes_stay_on_main_model(self):
        with FakeAI(lambda body, path: GOOD) as main_srv, FakeAI(lambda body, path: GOOD) as fast_srv:
            configure(f'{main_srv.url}/v1')
            response = self.save(
                {
                    'fast': {
                        'provider': 'custom',
                        'base_url': f'{fast_srv.url}/v1',
                        'model': 'fast-mini',
                        'api_key': 'sk-fast',
                    }
                },
                key='fast-cfg',
            )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['fast']['model'], 'fast-mini')
            self.assertTrue(response.data['fast']['key_configured'])

            # 高频轻任务（chat / data-question / data-insight）自动路由到 fast 模型
            ai.ask('系统', ['你好'], SCHEMA, actor=self.admin, purpose='chat')
            self.assertEqual((len(fast_srv.requests), len(main_srv.requests)), (1, 0))
            last_log = AuditLog.objects.filter(operation='ai.ask', resource='ai:chat').latest('id')
            self.assertEqual((last_log.detail['tier'], last_log.detail['model']), ('fast', 'fast-mini'))

            # 重推理任务（bank-triage / budget-draft）仍走主模型
            ai.ask('系统', ['研判'], SCHEMA, actor=self.admin, purpose='bank-triage')
            self.assertEqual((len(fast_srv.requests), len(main_srv.requests)), (1, 1))
            deep_log = AuditLog.objects.filter(operation='ai.ask', resource='ai:bank-triage').latest('id')
            self.assertEqual(deep_log.detail['tier'], 'main')

            # 关闭 fast 模型后自动回退主模型
            off = self.save({'fast': None}, key='fast-off')
            self.assertEqual(off.status_code, 200, off.data)
            self.assertIsNone(off.data['fast'])
            ai.ask('系统', ['再问'], SCHEMA, actor=self.admin, purpose='chat')
            self.assertEqual(len(main_srv.requests), 2)
