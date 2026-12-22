"""用 SECRET_KEY 派生的密钥加密保存第三方服务的密钥；任何接口都只告诉页面“是否已配置”，不回显明文。"""

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)
ENC_PREFIX = 'enc:v1:'


def _fernet(purpose):
    # 用途写进派生串：不同服务的密文不能互相替换。
    key = hashlib.sha256(f'{settings.SECRET_KEY}:{purpose}-secret-v1'.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_secret(secret, purpose='wecom'):
    if not secret:
        return ''
    return ENC_PREFIX + _fernet(purpose).encrypt(secret.encode()).decode('ascii')


def decrypt_secret(stored, purpose='wecom', label='企业微信应用密钥'):
    if not stored:
        return ''
    if not stored.startswith(ENC_PREFIX):
        return stored
    try:
        return _fernet(purpose).decrypt(stored[len(ENC_PREFIX) :].encode('ascii')).decode()
    except InvalidToken:
        logger.warning('%s无法用当前 SECRET_KEY 解密，请管理员重新配置。', label)
        return ''
