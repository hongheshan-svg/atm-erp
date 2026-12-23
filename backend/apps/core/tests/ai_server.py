"""测试用的假 AI 服务：在本机起一个真的 HTTP 端口，让请求走完整的网络代码，不连任何外部服务。"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from apps.core.crypto import encrypt_secret
from apps.core.models import Company


class FakeAI:
    """answer(body, path) 返回要回答的内容：dict 为 AI 的结构化答案，(状态码, 正文, 响应头) 为原样响应。"""

    def __init__(self, answer):
        self.answer, self.requests = answer, []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                owner.requests.append({'path': self.path, 'headers': dict(self.headers.items()), 'body': body})
                result = owner.answer(body, self.path)
                status, headers = 200, {}
                if isinstance(result, tuple):
                    status, result, *rest = result
                    headers = rest[0] if rest else {}
                elif self.path.endswith('/messages'):
                    result = claude_reply(result)
                elif self.path.endswith('/chat/completions'):
                    result = openai_reply(result)
                raw = result.encode() if isinstance(result, str) else json.dumps(result).encode()
                self.send_response(status)
                for name, value in {'Content-Type': 'application/json', **headers}.items():
                    self.send_header(name, value)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _handle

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_address[1]}'

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def openai_reply(content, finish='stop'):
    return {
        'choices': [
            {
                'finish_reason': finish,
                'message': {
                    'role': 'assistant',
                    'content': content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                },
            }
        ],
        'usage': {'prompt_tokens': 11, 'completion_tokens': 7},
    }


def claude_reply(content, stop='end_turn'):
    return {
        'id': 'msg_test',
        'type': 'message',
        'role': 'assistant',
        'model': 'claude-opus-5-6',
        'stop_reason': stop,
        'stop_sequence': None,
        'content': [
            {
                'type': 'text',
                'text': content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
            }
        ],
        'usage': {'input_tokens': 21, 'output_tokens': 9},
    }


def configure(url, *, provider='custom', model='test-model', key='sk-test-secret', documents=True, enabled=True):
    company, _ = Company.objects.get_or_create(pk=1)
    company.ai_settings = {
        'enabled': enabled,
        'provider': provider,
        'base_url': url,
        'model': model,
        'documents': documents,
        'tested': None,
    }
    company.ai_key_encrypted = encrypt_secret(key, 'ai')
    company.save(update_fields=['ai_settings', 'ai_key_encrypted'])
    return company
