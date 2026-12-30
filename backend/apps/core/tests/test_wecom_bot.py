"""企业微信聊天助手的连接：认证、收发、回执、断开，以及设置和文件解密。"""

import base64
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from apps.business.tests.test_commercial_chain import BusinessFixtures
from apps.core import wecom, wecom_bot
from apps.core.mail import NotSent, Uncertain
from apps.core.models import AuditLog, Company
from apps.core.wecom_bot import Bot

from .bot_server import FakeWeCom

CONFIG = {'enabled': True, 'bot_id': 'bot-1', 'secret': 'secret-1'}


def encrypt(content, key):
    size = 32 - len(content) % 32
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return encryptor.update(content + bytes([size]) * size) + encryptor.finalize()


class ConnectionTests(SimpleTestCase):
    def connected(self, server):
        bot = Bot(CONFIG, server.url)
        self.addCleanup(bot.close)
        bot.connect()
        return bot

    def reading(self, bot):
        """像后台线程那样一直读，回执才能交到发送的人手里。"""
        got, stop = [], threading.Event()

        def loop():
            while not stop.is_set():
                try:
                    frame = bot.next()
                except wecom_bot.Closed:
                    return
                if frame:
                    got.append(frame)

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(stop.set)
        return got

    def test_login_send_and_receive(self):
        with FakeWeCom() as server:
            bot = self.connected(server)
            self.assertEqual(server.frames[0]['cmd'], 'aibot_subscribe')
            self.assertEqual(server.frames[0]['body'], {'bot_id': 'bot-1', 'secret': 'secret-1'})
            got = self.reading(bot)
            bot.text('zhang', '你好')
            bot.stream('req-9', 's1', '好的', finish=True)
            self.assertEqual(server.frames[1]['body']['chatid'], 'zhang')
            self.assertEqual(server.frames[2]['headers']['req_id'], 'req-9')
            server.send({'cmd': 'aibot_msg_callback', 'headers': {'req_id': 'x'}, 'body': {'msgid': '1'}})
            until = time.monotonic() + 3
            while not got and time.monotonic() < until:
                time.sleep(0.01)
            self.assertEqual(got[0]['body'], {'msgid': '1'})

    def test_replies_follow_only_the_same_robot_after_reconnection(self):
        original = Bot({'bot_id': 'one'})
        self.assertIs(wecom_bot.reply_connection(original), original)
        original.close()
        replacement = Bot({'bot_id': 'one'})
        with patch.object(wecom_bot, '_connected', replacement):
            self.assertIs(wecom_bot.reply_connection(original, timeout=0), replacement)
            replacement.config = {'bot_id': 'another'}
            with self.assertRaises(wecom_bot.NotSent):
                wecom_bot.reply_connection(original, timeout=0)

    def test_ai_stream_finishes_with_one_business_card(self):
        with FakeWeCom() as server:
            bot = self.connected(server)
            self.reading(bot)
            card = {'card_type': 'button_interaction', 'task_id': 'erp_1_1_1'}
            bot.stream('req', 's1', '请核对', finish=True, card=card)
            body = server.frames[-1]['body']
            self.assertEqual(body['msgtype'], 'stream_with_template_card')
            self.assertEqual(body['template_card'], card)
            self.assertEqual(body['stream'], {'id': 's1', 'finish': True, 'content': '请核对'})

    def test_passive_menu_and_welcome_cards_use_the_original_request(self):
        with FakeWeCom() as server:
            bot = self.connected(server)
            self.reading(bot)
            card = {'card_type': 'button_interaction', 'task_id': 'desk_1'}
            bot.reply_card('one', card, welcome=True)
            bot.reply_card('two', card)
            self.assertEqual(server.frames[1]['cmd'], 'aibot_respond_welcome_msg')
            self.assertEqual(server.frames[2]['cmd'], 'aibot_respond_msg')
            self.assertEqual(server.frames[2]['headers']['req_id'], 'two')
            self.assertEqual(server.frames[2]['body'], {'msgtype': 'template_card', 'template_card': card})

    def test_file_is_uploaded_in_parts_and_sent(self):
        with FakeWeCom() as server:
            bot = self.connected(server)
            self.reading(bot)
            content = os.urandom(600 * 1024)
            bot.file('zhang', '报表.xlsx', content)
            start, *parts, finish, sent = server.frames[1:]
            self.assertEqual((start['body']['total_chunks'], start['body']['total_size']), (2, len(content)))
            self.assertEqual(b''.join(base64.b64decode(part['body']['base64_data']) for part in parts), content)
            self.assertEqual(finish['body'], {'upload_id': 'up-1'})
            self.assertEqual(sent['body'], {'chatid': 'zhang', 'msgtype': 'file', 'file': {'media_id': 'media-1'}})

    def test_wrong_secret_is_reported(self):
        with FakeWeCom(reject=True) as server, self.assertRaisesMessage(wecom_bot.Closed, '密钥错误'):
            self.connected(server)

    def test_missing_answer_is_uncertain_and_closed_connection_is_not_sent(self):
        with FakeWeCom(silent={'aibot_send_msg'}) as server, patch.object(wecom_bot, 'ACK_TIMEOUT', 0.2):
            bot = self.connected(server)
            self.reading(bot)
            with self.assertRaises(Uncertain):
                bot.text('zhang', '你好')
            bot.close()
            with self.assertRaises(NotSent):
                bot.text('zhang', '你好')

    def test_being_replaced_elsewhere_stops_this_connection(self):
        with FakeWeCom() as server:
            bot = self.connected(server)
            body = {'event': {'eventtype': 'disconnected_event'}}
            server.send({'cmd': 'aibot_event_callback', 'headers': {'req_id': 'x'}, 'body': body})
            with self.assertRaises(wecom_bot.Replaced):
                for _ in range(5):
                    bot.next()

    def test_no_heartbeat_answer_means_closed(self):
        with FakeWeCom(silent={'ping'}) as server:
            bot = self.connected(server)
            bot.ping()
            bot.ping()
            with self.assertRaises(wecom_bot.Closed):
                bot.ping()


class FileTests(SimpleTestCase):
    def test_file_is_decrypted_and_tampering_is_noticed(self):
        key = os.urandom(32)
        text = base64.b64encode(key).decode().rstrip('=')
        for content in (b'', b'a' * 31, b'b' * 32, '送货单'.encode()):
            self.assertEqual(wecom_bot.decrypt(encrypt(content, key), text), content)
        with self.assertRaises(ValueError):
            wecom_bot.decrypt(encrypt(b'abc', key)[:-1], text)
        with self.assertRaises(ValueError):
            wecom_bot.decrypt(encrypt(b'abc', key), base64.b64encode(os.urandom(32)).decode())

    def test_only_https_addresses_are_fetched(self):
        for url in ('http://example.com/a', 'file:///etc/passwd', ''):
            with self.assertRaises(NotSent):
                wecom_bot.download(url, '')


class ServeTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        Company.objects.get_or_create(pk=1)
        cache.clear()

    def save(self, status=200, **data):
        response = self.clients['admin'].post(
            '/api/core/wecom/bot/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_settings_hide_the_secret_and_need_it_before_enabling(self):
        self.save(enabled=True, bot_id='bot-1', status=400)
        result = self.save(enabled=True, bot_id='bot-1', secret='top-secret')
        self.assertNotIn('top-secret', str(result))
        self.assertTrue(result['secret_configured'])
        company = Company.objects.get(pk=1)
        self.assertNotIn('top-secret', company.wecom_bot_secret_encrypted)
        self.assertNotIn('top-secret', str(AuditLog.objects.filter(operation='company.wecom_bot').first().detail))
        self.assertEqual(wecom_bot.ready(), {'enabled': True, 'bot_id': 'bot-1', 'secret': 'top-secret'})
        self.assertFalse(result['reports'])
        self.assertTrue(self.save(reports=True)['reports'])
        self.assertTrue(self.save(enabled=True)['reports'])
        # 换了机器人，旧密钥不能跟过去。
        self.save(enabled=True, bot_id='bot-2', status=400)
        self.get('manager', '/api/core/wecom/bot/', status=403)

    def test_serving_hands_messages_over_and_stops_when_disabled(self):
        self.save(enabled=True, bot_id='bot-1', secret='secret-1')
        jobs = []
        with (
            FakeWeCom() as server,
            patch.object(wecom_bot, '_job', side_effect=lambda path, *args: jobs.append(path)),
            patch.object(wecom_bot, 'CONFIG_EVERY', 0.1),
            patch.object(wecom_bot, 'ready', side_effect=[CONFIG, None]),
            ThreadPoolExecutor(2) as pool,
        ):
            bot = Bot(CONFIG, server.url)
            bot.connect()
            server.send({'cmd': 'aibot_msg_callback', 'headers': {'req_id': 'x'}, 'body': {'msgid': '1'}})
            wecom_bot.serve(bot, threading.Event(), pool)
            bot.close()
        self.assertEqual(set(jobs), {wecom_bot.HANDLER, wecom_bot.FLUSH, wecom_bot.WATCH})

    def test_every_job_exists_and_the_switch_works(self):
        for path in (wecom_bot.HANDLER, wecom_bot.FLUSH, wecom_bot.WATCH):
            self.assertTrue(callable(wecom_bot.import_string(path)))
        self.assertIsNone(wecom_bot.start())
        with override_settings(BACKGROUND_TASKS=True), patch.object(wecom_bot, '_loop') as loop:
            stop = wecom_bot.start()
        loop.assert_called_once_with(stop)

    def test_people_in_the_chat_do_not_get_the_same_notice_twice(self):
        user, other = self.users['manager'], self.users['admin']
        self.save(enabled=True, bot_id='bot-1', secret='secret-1')
        with patch.object(wecom_bot, 'import_string', return_value=lambda: {user.pk}):
            self.assertEqual(wecom_bot.outside_chat([user.pk, other.pk]), [user.pk, other.pk])
            cache.set(wecom_bot.STATE, {'connected': True})
            self.assertEqual(wecom_bot.outside_chat([user.pk, other.pk]), [other.pk])


class WeComTextCardFormatTests(SimpleTestCase):
    def test_textcard_html_highlights_risks_escapes_html_and_respects_limit(self):
        html_body = wecom.format_textcard_html(
            '项目：A2605 <精密&线>\n金额：¥12,500.00\n申请人：张三\n注意：超预算 15%'
        )
        # 告警行置顶并高亮，HTML 字符安全转义，元信息置灰。
        self.assertTrue(html_body.startswith('<div class="highlight">注意：超预算 15%</div>'))
        self.assertIn('<div class="normal">项目：A2605 &lt;精密&amp;线&gt;</div>', html_body)
        self.assertIn('<div class="highlight">金额：¥12,500.00</div>', html_body)
        self.assertIn('<div class="gray">申请人：张三</div>', html_body)
        self.assertLessEqual(len(html_body), 512)

        # 超长内容不会截断 HTML 标签或实体。
        long_html = wecom.format_textcard_html('&'.join(['超长提醒'] * 120))
        self.assertLessEqual(len(long_html), 512)
        self.assertTrue(long_html.endswith('</div>'))
        self.assertNotIn('&amp</div>', long_html)

    def test_textcard_btntxt_matches_context(self):
        self.assertEqual(wecom._textcard_btntxt('待审批采购单 PO001'), '前往审批')
        self.assertEqual(wecom._textcard_btntxt('经营预警简报'), '前往查看')
        self.assertEqual(wecom._textcard_btntxt('项目任务提醒'), '前往处理')
