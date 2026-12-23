"""假的企业微信长连接服务：真的走 WebSocket 握手和帧，记下收到的内容。"""

import base64
import hashlib
import json
import socket
import struct
import threading


class FakeWeCom:
    def __init__(self, *, reject=False, silent=()):
        self.reject, self.silent = reject, set(silent)
        self.frames, self.connection = [], None
        self.ready = threading.Event()
        self.socket = socket.create_server(('127.0.0.1', 0))

    @property
    def url(self):
        return f'ws://127.0.0.1:{self.socket.getsockname()[1]}'

    def __enter__(self):
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.socket.close()
        if self.connection:
            self.connection.close()

    def _serve(self):
        try:
            self.connection, _ = self.socket.accept()
            head = b''
            while b'\r\n\r\n' not in head:
                head += self.connection.recv(4096)
            key = next(
                line.split(b':', 1)[1].strip()
                for line in head.split(b'\r\n')
                if line.lower().startswith(b'sec-websocket-key')
            )
            accept = base64.b64encode(hashlib.sha1(key + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
            self.connection.sendall(
                b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                b'Sec-WebSocket-Accept: ' + accept + b'\r\n\r\n'
            )
            while True:
                frame = self._read()
                if frame is None:
                    return
                self.frames.append(frame)
                if frame['cmd'] in self.silent:
                    continue
                wrong = self.reject and frame['cmd'] == 'aibot_subscribe'
                body = {
                    'aibot_upload_media_init': {'upload_id': 'up-1'},
                    'aibot_upload_media_finish': {'media_id': 'media-1'},
                }
                self.send(
                    {
                        'headers': frame['headers'],
                        'errcode': 1 if wrong else 0,
                        'errmsg': '密钥错误' if wrong else 'ok',
                        'body': body.get(frame['cmd'], {}),
                    }
                )
                self.ready.set()
        except OSError:
            pass

    def _exactly(self, size):
        data = b''
        while len(data) < size:
            part = self.connection.recv(size - len(data))
            if not part:
                raise OSError
            data += part
        return data

    def _read(self):
        first, second = self._exactly(2)
        size = second & 127
        if size == 126:
            size = struct.unpack('>H', self._exactly(2))[0]
        elif size == 127:
            size = struct.unpack('>Q', self._exactly(8))[0]
        mask = self._exactly(4)
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(self._exactly(size)))
        return None if first & 15 == 8 else json.loads(data)

    def send(self, frame):
        data = json.dumps(frame, ensure_ascii=False).encode()
        head = bytes([0x81, len(data)]) if len(data) < 126 else b'\x81\x7e' + struct.pack('>H', len(data))
        self.connection.sendall(head + data)
