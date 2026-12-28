"""企业微信智能机器人长连接：收员工发来的话、照片和文件，回话、发带按钮的卡片。

由本系统主动连出去，不需要公网地址。协议与官方 @wecom/aibot-node-sdk 1.0.7 一致：
{cmd, headers: {req_id}, body} 的 JSON 帧；认证、心跳和发送的回执没有 cmd，靠 req_id 对应。
同一个机器人只能有一条连接，所以用数据库锁保证多个应用进程里只有一个在连。
"""

import base64
import hashlib
import json
import logging
import queue
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import websocket
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.utils import timezone
from django.utils.module_loading import import_string
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .actions import perform, receipt_data
from .crypto import decrypt_secret, encrypt_secret
from .mail import NotSent, Uncertain
from .models import AuditLog, Company
from .permissions import ADMIN, PermissionMixin, require_role

logger = logging.getLogger(__name__)
URL = 'wss://openws.work.weixin.qq.com'
LOCK = 731960915
HEARTBEAT = 30
ACK_TIMEOUT = 8
MAX_FILE = 10 * 1024 * 1024
STATE = 'wecom-bot:state'
HANDLER = 'apps.business.services.chat.inbound.receive'
FLUSH = 'apps.business.services.chat.outgoing.flush'
WATCH = 'apps.business.services.chat.watch.run'
TALKING = 'apps.business.services.chat.watch.talking'
FLUSH_EVERY, WATCH_EVERY, CONFIG_EVERY = 5, 120, 15


# ---- 设置 ----


def _config(company=None):
    company = company or Company.objects.filter(pk=1).first()
    saved = (company.wecom_bot if company else None) or {}
    return {
        'enabled': bool(saved.get('enabled')),
        'bot_id': saved.get('bot_id', ''),
        'secret': decrypt_secret(company.wecom_bot_secret_encrypted, 'wecom-bot', '企业微信机器人密钥')
        if company
        else '',
    }


def ready():
    config = _config()
    return config if config['enabled'] and config['bot_id'] and config['secret'] else None


def reports_on():
    """报表里有金额，发到个人手机上收不回来，要管理员单独打开才自动发。"""
    company = Company.objects.filter(pk=1).only('wecom_bot').first()
    return bool(company and (company.wecom_bot or {}).get('reports'))


def settings_snapshot(company=None):
    config = _config(company)
    state = cache.get(STATE) or {} if config['enabled'] else {}
    return {
        'enabled': config['enabled'],
        'bot_id': config['bot_id'],
        'reports': bool(company.wecom_bot.get('reports')) if company else reports_on(),
        'secret_configured': bool(config['secret']),
        'connected': bool(state.get('connected')),
        'message': state.get('message', ''),
        'unbound': _unbound(),
    }


def _unbound():
    """还没绑定企业微信的在职员工：绑定之前机器人不认识他们。"""
    people = get_user_model().objects.filter(is_active=True, wecom_userid='').order_by('pk')
    return [person.display_name or person.username for person in people]


def outside_chat(users):
    """聊天助手连着时，和它说过话的人会收到带按钮的卡片，这里去掉他们，免得同一件事响两次。"""
    if not (ready() and (cache.get(STATE) or {}).get('connected')):
        return users
    talking = import_string(TALKING)()
    return [user for user in users or () if getattr(user, 'pk', user) not in talking]


def update_settings(actor, key, data):
    if not isinstance(data, dict) or set(data) - {'enabled', 'bot_id', 'secret', 'reports'}:
        raise ValidationError('请提交机器人 ID、密钥和是否启用。')

    def execute(user):
        company = Company.objects.select_for_update().filter(pk=1).first()
        if company is None:
            raise ValidationError('公司资料尚未初始化，请先完成公司资料。')
        saved = _config(company)
        enabled = data.get('enabled', saved['enabled'])
        bot_id = str(data.get('bot_id', saved['bot_id']) or '').strip()
        secret = data.get('secret') or ''
        reports = data.get('reports', bool((company.wecom_bot or {}).get('reports')))
        if not isinstance(reports, bool):
            raise ValidationError({'reports': '必须为布尔值。'})
        if not isinstance(enabled, bool):
            raise ValidationError({'enabled': '必须为布尔值。'})
        if not re.fullmatch(r'[\w@.\-]{0,128}', bot_id):
            raise ValidationError({'bot_id': '机器人 ID 格式不正确。'})
        if not isinstance(secret, str) or len(secret) > 200:
            raise ValidationError({'secret': '密钥格式不正确。'})
        if secret:
            company.wecom_bot_secret_encrypted = encrypt_secret(secret.strip(), 'wecom-bot')
        elif bot_id != saved['bot_id']:
            company.wecom_bot_secret_encrypted = ''
        company.wecom_bot = {'enabled': enabled, 'bot_id': bot_id, 'reports': reports}
        if enabled and not (bot_id and _config(company)['secret']):
            raise ValidationError('启用前请填写机器人 ID 和密钥；换了机器人须重新填写密钥。')
        company.save(update_fields=['wecom_bot', 'wecom_bot_secret_encrypted'])
        AuditLog.objects.create(
            actor=user,
            operation='company.wecom_bot',
            resource=f'company:{company.pk}',
            detail={'enabled': enabled, 'reports': reports, 'secret_changed': bool(secret)},
        )
        return settings_snapshot(company)

    return perform(
        actor=actor,
        key=key,
        operation='company.wecom_bot',
        payload=receipt_data(data),
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


class WeComBotSettingsView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        return Response(settings_snapshot())

    def post(self, request):
        return Response(update_settings(request.user, request.headers.get('Idempotency-Key'), request.data))


# ---- 文件 ----


def decrypt(content, key):
    """AES-256-CBC，IV 是密钥前 16 字节，按 32 字节补齐。"""
    raw = base64.b64decode(key + '=' * (-len(key) % 4))
    if len(raw) != 32 or not content or len(content) % 16:
        raise ValueError('文件或密钥长度不对')
    decryptor = Cipher(algorithms.AES(raw), modes.CBC(raw[:16])).decryptor()
    plain = decryptor.update(content) + decryptor.finalize()
    size = plain[-1]
    if not 1 <= size <= 32 or plain[-size:] != bytes([size]) * size:
        raise ValueError('文件解密后校验不通过')
    return plain[:-size]


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith('https://'):
            raise urllib.error.URLError('下载地址不是 https')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, key):
    """返回 (内容, 文件名)；地址五分钟内有效。"""
    if not str(url).startswith('https://'):
        raise NotSent('文件地址不正确，请重新发送')
    try:
        with urllib.request.build_opener(_HttpsOnly).open(url, timeout=20) as response:
            content = response.read(MAX_FILE + 33)
            header = response.headers.get('Content-Disposition') or ''
    except (OSError, ValueError) as exc:
        raise NotSent('没有取到文件，请重新发送') from exc
    if len(content) > MAX_FILE + 32:
        raise NotSent('文件超过 10 MB，请压缩后再发')
    if key:
        try:
            content = decrypt(content, key)
        except ValueError as exc:
            raise NotSent('文件没有解开，请重新发送') from exc
    name = re.search(r"filename\*=(?:UTF-8|utf-8)''([^;]+)", header)
    plain = re.search(r'filename="?([^";]+)', header)
    name = urllib.parse.unquote(name[1] if name else plain[1] if plain else '')
    return content, name.replace('\\', '/').rsplit('/', 1)[-1][:200]


# ---- 连接 ----


class Closed(Exception):
    """连接断开，等一会儿重连。"""


class Replaced(Closed):
    """同一个机器人在别处连上了。"""


def _request_id(prefix):
    return f'{prefix}_{uuid.uuid4().hex}'


class Bot:
    def __init__(self, config, url=None):
        self.config = config
        self.url = url or URL
        self.socket = None
        self.closed = False
        self.waiting = {}
        self.guard = threading.Lock()
        self.unanswered = 0

    def connect(self):
        options = {'cert_reqs': ssl.CERT_REQUIRED} if self.url.startswith('wss') else {}
        self.socket = websocket.create_connection(
            self.url, timeout=15, sslopt=options, enable_multithread=True, redirect_limit=0
        )
        number = _request_id('aibot_subscribe')
        self._send('aibot_subscribe', number, {'bot_id': self.config['bot_id'], 'secret': self.config['secret']})
        until = time.monotonic() + 15
        while time.monotonic() < until:
            frame = self._read()
            if frame and frame.get('headers', {}).get('req_id') == number:
                if frame.get('errcode') != 0:
                    raise Closed(f'企业微信拒绝连接：{frame.get("errmsg") or frame.get("errcode")}')
                self.socket.settimeout(1)
                return
        raise Closed('企业微信没有回应')

    def close(self):
        self.closed = True
        if self.socket is not None:
            self.socket.close()
        with self.guard:
            for box in self.waiting.values():
                box.put(None)

    def _send(self, command, number, body=None):
        frame = {'cmd': command, 'headers': {'req_id': number}}
        if body is not None:
            frame['body'] = body
        self.socket.send(json.dumps(frame, ensure_ascii=False))

    def _read(self):
        try:
            raw = self.socket.recv()
        except websocket.WebSocketTimeoutException:
            return None
        except (websocket.WebSocketException, OSError) as exc:
            raise Closed('连接断开') from exc
        if not raw:
            raise Closed('连接断开')
        try:
            frame = json.loads(raw, strict=False)
        except ValueError:
            return None
        return frame if isinstance(frame, dict) else None

    def ping(self):
        if self.unanswered >= 2:
            raise Closed('企业微信没有回应')
        self.unanswered += 1
        try:
            self._send('ping', _request_id('ping'))
        except (websocket.WebSocketException, OSError) as exc:
            raise Closed('连接断开') from exc

    def next(self):
        """读一帧；是消息或事件就返回，回执就地交给等它的线程。"""
        frame = self._read()
        if not frame:
            return None
        if frame.get('cmd') in {'aibot_msg_callback', 'aibot_event_callback'}:
            body = frame.get('body') or {}
            if (body.get('event') or {}).get('eventtype') == 'disconnected_event':
                raise Replaced('这个机器人在别处连上了')
            return frame
        number = str((frame.get('headers') or {}).get('req_id') or '')
        if number.startswith('ping'):
            self.unanswered = 0
            return None
        with self.guard:
            box = self.waiting.get(number)
        if box:
            box.put(frame)
        return None

    def ask(self, command, number, body):
        """发一帧并等回执。没发出去抛 NotSent，没等到回执抛 Uncertain。"""
        box = queue.Queue()
        with self.guard:
            self.waiting[number] = box
        try:
            try:
                self._send(command, number, body)
            except (websocket.WebSocketException, OSError, AttributeError) as exc:
                raise NotSent('企业微信连接断开') from exc
            try:
                frame = box.get(timeout=ACK_TIMEOUT)
            except queue.Empty:
                frame = None
            if frame is None:
                raise Uncertain
            if frame.get('errcode'):
                raise NotSent(f'企业微信没有接受（{frame.get("errmsg") or frame["errcode"]}）')
            return frame.get('body') or {}
        finally:
            with self.guard:
                self.waiting.pop(number, None)

    def stream(self, number, stream, content, *, finish, card=None):
        text = content.encode()[:20000].decode(errors='ignore')
        body = {'msgtype': 'stream', 'stream': {'id': stream, 'finish': finish, 'content': text}}
        if card is not None:
            body.update(msgtype='stream_with_template_card', template_card=card)
        self.ask('aibot_respond_msg', number, body)

    def reply_card(self, number, card, *, welcome=False):
        command = 'aibot_respond_welcome_msg' if welcome else 'aibot_respond_msg'
        self.ask(command, number, {'msgtype': 'template_card', 'template_card': card})

    def welcome(self, number, content):
        self.ask('aibot_respond_welcome_msg', number, {'msgtype': 'text', 'text': {'content': content}})

    def text(self, person, content):
        text = content.encode()[:20000].decode(errors='ignore')
        self.ask(
            'aibot_send_msg',
            _request_id('aibot_send_msg'),
            {'chatid': person, 'msgtype': 'markdown', 'markdown': {'content': text}},
        )

    def card(self, person, card):
        self.ask(
            'aibot_send_msg',
            _request_id('aibot_send_msg'),
            {'chatid': person, 'msgtype': 'template_card', 'template_card': card},
        )

    def file(self, person, filename, content):
        """先分片上传成临时素材，再发给本人。上传没完成都算没发出。"""
        size = 512 * 1024
        chunks = [content[start : start + size] for start in range(0, len(content), size)]
        try:
            upload = self.ask(
                'aibot_upload_media_init',
                _request_id('aibot_upload_media_init'),
                {
                    'type': 'file',
                    'filename': filename,
                    'total_size': len(content),
                    'total_chunks': len(chunks),
                    'md5': hashlib.md5(content, usedforsecurity=False).hexdigest(),
                },
            ).get('upload_id')
            for index, chunk in enumerate(chunks):
                self.ask(
                    'aibot_upload_media_chunk',
                    _request_id('aibot_upload_media_chunk'),
                    {'upload_id': upload, 'chunk_index': index, 'base64_data': base64.b64encode(chunk).decode()},
                )
            media = self.ask(
                'aibot_upload_media_finish', _request_id('aibot_upload_media_finish'), {'upload_id': upload}
            ).get('media_id')
        except Uncertain as exc:
            raise NotSent('文件没有上传成功') from exc
        if not media:
            raise NotSent('文件没有上传成功')
        self.ask(
            'aibot_send_msg',
            _request_id('aibot_send_msg'),
            {'chatid': person, 'msgtype': 'file', 'file': {'media_id': media}},
        )

    def update_card(self, number, card):
        self.ask('aibot_respond_update_msg', number, {'response_type': 'update_template_card', 'template_card': card})


# ---- 后台线程 ----


def _job(path, *args):
    close_old_connections()
    try:
        import_string(path)(*args)
    except Exception:
        logger.exception('企业微信机器人 %s 失败', path)
    finally:
        connection.close()


def _report(connected, message=''):
    cache.set(STATE, {'connected': connected, 'message': message, 'at': timezone.now().isoformat()}, timeout=120)


def serve(bot, stop, pool):
    """连上以后一直读，直到断开、被顶掉、停用或改了设置。"""
    now = time.monotonic()
    due = {'ping': now + HEARTBEAT, 'config': now + CONFIG_EVERY, 'flush': now, 'watch': now}
    running = {}
    _report(True)
    while not stop.is_set():
        frame = bot.next()
        if frame:
            pool.submit(_job, HANDLER, bot, frame)
        now = time.monotonic()
        if now >= due['ping']:
            bot.ping()
            _report(True)
            due['ping'] = now + HEARTBEAT
        if now >= due['config']:
            if ready() != bot.config:
                return
            due['config'] = now + CONFIG_EVERY
        for name, path, every in (('flush', FLUSH, FLUSH_EVERY), ('watch', WATCH, WATCH_EVERY)):
            if now >= due[name] and (name not in running or running[name].done()):
                running[name] = pool.submit(_job, path, bot)
                due[name] = now + every


_online = threading.Condition()
_connected = None


def reply_connection(original, timeout=14):
    """耗时查询若跨越一次重连，只能用同一配置的新连接补发明确失败的回复。"""
    if not isinstance(original, Bot) or not original.closed:
        return original
    with _online:
        _online.wait_for(lambda: _connected is not None and _connected is not original, timeout)
        if _connected and _connected.config == original.config and not _connected.closed:
            return _connected
    raise NotSent('企业微信连接尚未恢复或机器人配置已更改')


def _loop(stop):
    global _connected
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='erp-wecom-bot')
    failures, wait = 0, CONFIG_EVERY
    while not stop.wait(wait):
        wait = CONFIG_EVERY
        bot = None
        try:
            close_old_connections()
            config = ready()
            if not config:
                continue
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock(%s)', [LOCK])
                if not cursor.fetchone()[0]:
                    continue
            bot = Bot(config)
            bot.connect()
            with _online:
                _connected = bot
                _online.notify_all()
            failures = 0
            serve(bot, stop, pool)
            wait = 1
        except Replaced as exc:
            _report(False, f'{exc}，请确认没有别的程序在用它')
            wait = 60
        except Exception as exc:
            failures += 1
            wait = min(300, 5 * 2 ** min(failures, 6))
            message = str(exc) if isinstance(exc, Closed) else '连不上企业微信，请检查服务器能否访问外网'
            _report(False, message)
            logger.warning('企业微信机器人断开：%s', exc)
        finally:
            if bot:
                with _online:
                    _connected = None
                bot.close()
            # 关闭数据库连接即释放锁。
            connection.close()
    pool.shutdown(wait=False, cancel_futures=True)


def start():
    if not settings.BACKGROUND_TASKS:
        return None
    stop = threading.Event()
    threading.Thread(target=_loop, args=(stop,), name='erp-wecom-bot', daemon=True).start()
    return stop
