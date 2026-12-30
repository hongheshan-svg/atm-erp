"""企业微信自建应用集成：扫码登录（OAuth/SSO）与非阻塞审批/到期卡片推送。

应用密钥使用基于 SECRET_KEY 派生的 Fernet 对称加密存放在 Company.wecom_secret_encrypted，
任何接口都不回显明文；推送统一经 transaction.on_commit 触发，未启用或网络异常时静默跳过，绝不阻断业务事务。
"""

import hashlib
import html
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import AuthenticationFailed, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .actions import perform, receipt_data
from .crypto import decrypt_secret, encrypt_secret
from .models import AuditLog, Company
from .permissions import ADMIN, PermissionMixin, require_role

logger = logging.getLogger(__name__)
WECOM_API = 'https://qyapi.weixin.qq.com/cgi-bin'
WECOM_SSO_URL = 'https://login.work.weixin.qq.com/wwlogin/sso/login'
TOKEN_TTL = 6000


def _company():
    return Company.objects.filter(pk=1).first()


def _normalize_base_url(value):
    url = str(value or '').strip().rstrip('/')
    if not url:
        return ''
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        raise ValidationError({'base_url': '请填写以 http:// 或 https:// 开头的 ERP 访问地址。'})
    return url


def _is_ready(company):
    return bool(
        company
        and company.wecom_enabled
        and company.wecom_corp_id.strip()
        and company.wecom_agent_id.strip()
        and decrypt_secret(company.wecom_secret_encrypted)
    )


def config_public(redirect_uri=''):
    """登录页公开配置：只返回是否启用与扫码跳转参数，绝不返回应用密钥。"""
    company = _company()
    if not _is_ready(company):
        return {'enabled': False, 'corp_id': '', 'agent_id': '', 'authorize_url': ''}
    callback = (redirect_uri or '').strip()
    if not callback and company.wecom_base_url:
        base = company.wecom_base_url.rstrip('/')
        callback = base if base.endswith('/login') else f'{base}/login'
    params = {
        'login_type': 'CorpApp',
        'appid': company.wecom_corp_id.strip(),
        'agentid': company.wecom_agent_id.strip(),
        'state': 'erp_wecom_sso',
    }
    if callback:
        params['redirect_uri'] = callback
    authorize_url = f'{WECOM_SSO_URL}?{urllib.parse.urlencode(params)}'
    return {
        'enabled': True,
        'corp_id': company.wecom_corp_id.strip(),
        'agent_id': company.wecom_agent_id.strip(),
        'authorize_url': authorize_url,
    }


def settings_snapshot(company=None):
    company = company or _company()
    if not company:
        return {
            'enabled': False,
            'corp_id': '',
            'agent_id': '',
            'base_url': '',
            'secret_configured': False,
        }
    return {
        'enabled': bool(company.wecom_enabled),
        'corp_id': company.wecom_corp_id,
        'agent_id': company.wecom_agent_id,
        'base_url': company.wecom_base_url,
        'secret_configured': bool(decrypt_secret(company.wecom_secret_encrypted)),
    }


def update_settings(actor, key, data):
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    allowed = {'enabled', 'corp_id', 'agent_id', 'secret', 'clear_secret', 'base_url'}
    extra = set(data) - allowed
    if extra:
        raise ValidationError({field: '不支持的字段。' for field in sorted(extra)})
    # 幂等负载绝不落库保存明文密钥，只记是否更新。
    safe_payload = {k: ('<updated>' if k == 'secret' and v else v) for k, v in receipt_data(data).items()}

    def execute(user):
        company = Company.objects.select_for_update().filter(pk=1).first()
        if not company:
            raise ValidationError('公司资料尚未初始化，请先在设置中完成公司资料。')
        changed = []
        if 'corp_id' in data:
            val = str(data['corp_id'] or '').strip()
            if len(val) > 100:
                raise ValidationError({'corp_id': '企业 ID 最多 100 字。'})
            company.wecom_corp_id = val
            changed.append('wecom_corp_id')
        if 'agent_id' in data:
            val = str(data['agent_id'] or '').strip()
            if val and (not val.isdigit() or len(val) > 50):
                raise ValidationError({'agent_id': '应用 AgentId 须为数字。'})
            company.wecom_agent_id = val
            changed.append('wecom_agent_id')
        if 'base_url' in data:
            company.wecom_base_url = _normalize_base_url(data['base_url'])
            changed.append('wecom_base_url')
        if data.get('clear_secret') is True:
            company.wecom_secret_encrypted = ''
            changed.append('wecom_secret_encrypted')
        elif data.get('secret') not in (None, ''):
            raw_secret = str(data['secret']).strip()
            if len(raw_secret) > 200:
                raise ValidationError({'secret': '应用 Secret 长度异常。'})
            company.wecom_secret_encrypted = encrypt_secret(raw_secret)
            changed.append('wecom_secret_encrypted')
        if 'enabled' in data:
            if not isinstance(data['enabled'], bool):
                raise ValidationError({'enabled': '必须为布尔值。'})
            company.wecom_enabled = data['enabled']
            changed.append('wecom_enabled')
        if company.wecom_enabled and not _is_ready(company):
            raise ValidationError('启用企业微信集成前，请完整填写企业 ID、应用 AgentId 和应用 Secret。')
        company.save()
        # 密钥或企业号变更后清理旧 token 缓存。
        if any(f in changed for f in ('wecom_corp_id', 'wecom_secret_encrypted')):
            cache.delete(_token_cache_key(company.wecom_corp_id, company.wecom_agent_id))
        AuditLog.objects.create(
            actor=user,
            operation='company.wecom',
            resource=f'company:{company.pk}',
            detail={'fields': sorted(set(changed)), 'enabled': company.wecom_enabled},
        )
        return settings_snapshot(company)

    return perform(
        actor=actor,
        key=key,
        operation='company.wecom',
        payload=safe_payload,
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


def _token_cache_key(corp_id, agent_id):
    digest = hashlib.sha256(f'{corp_id}:{agent_id}'.encode()).hexdigest()[:16]
    return f'wecom:token:{digest}'


def _http_json(url, payload=None, *, timeout=5):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {'Content-Type': 'application/json'} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method='POST' if data is not None else 'GET')
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode('utf-8'))


def get_access_token(company):
    corp_id = company.wecom_corp_id.strip()
    secret = decrypt_secret(company.wecom_secret_encrypted)
    if not corp_id or not secret:
        raise ValueError('企业微信应用未配置完整。')
    ckey = _token_cache_key(corp_id, company.wecom_agent_id.strip())
    cached = cache.get(ckey)
    if cached:
        return cached
    url = f'{WECOM_API}/gettoken?{urllib.parse.urlencode({"corpid": corp_id, "corpsecret": secret})}'
    body = _http_json(url)
    if body.get('errcode', 0) != 0 or not body.get('access_token'):
        raise ValueError(f'获取企业微信凭据失败：{body.get("errmsg") or body.get("errcode")}')
    token = str(body['access_token'])
    cache.set(ckey, token, timeout=min(TOKEN_TTL, int(body.get('expires_in') or TOKEN_TTL)))
    return token


CHECKIN_ERRORS = {
    48002: '这个应用没有读取打卡数据的权限：请在企业微信管理后台“打卡 → 可调用接口的应用”里加上它',
    60020: '企业微信没有放行这台服务器的 IP：请在应用的“企业可信 IP”里加上它',
    45009: '企业微信接口调用太频繁，请稍后再试',
}


class WeComError(Exception):
    """企业微信没有给出数据，原因可以给人看。"""


def checkin_month(userids, first, last):
    """打卡月报：first、last 是当月第一天和最后一天零点的时间戳；接口一次最多查 100 人。"""
    company = _company()
    if not _is_ready(company):
        raise WeComError('还没有启用企业微信应用，请管理员在“设置 → 公司资料”里填写')
    found = []
    try:
        for start in range(0, len(userids), 100):
            payload = {'starttime': first, 'endtime': last, 'useridlist': userids[start : start + 100]}
            for again in (True, False):
                query = urllib.parse.urlencode({'access_token': get_access_token(company)})
                body = _http_json(f'{WECOM_API}/checkin/getcheckin_monthdata?{query}', payload, timeout=30)
                code = body.get('errcode', 0)
                if code in {40014, 42001} and again:
                    cache.delete(_token_cache_key(company.wecom_corp_id.strip(), company.wecom_agent_id.strip()))
                    continue
                break
            if code != 0:
                raise WeComError(
                    CHECKIN_ERRORS.get(code) or f'企业微信返回错误 {code}：{str(body.get("errmsg"))[:200]}'
                )
            found += body.get('datas') or []
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning('读取企业微信打卡数据失败: %s', type(exc).__name__)
        raise WeComError('连不上企业微信，请稍后再试') from exc
    except ValueError as exc:
        raise WeComError(str(exc)[:300] or '企业微信返回的内容读不了') from exc
    return found


def exchange_code(code):
    """使用企业微信扫码/OAuth 授权码换取企微 UserId。"""
    code_text = str(code or '').strip()
    if not code_text or len(code_text) > 256:
        raise ValidationError({'code': '请提供有效的企业微信授权码。'})
    company = _company()
    if not _is_ready(company):
        raise AuthenticationFailed('当前未启用企业微信登录，请联系管理员配置。')
    try:
        token = get_access_token(company)
        url = f'{WECOM_API}/auth/getuserinfo?{urllib.parse.urlencode({"access_token": token, "code": code_text})}'
        body = _http_json(url)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.warning('企业微信授权码校验失败: %s', exc)
        raise AuthenticationFailed('无法连接企业微信验证身份，请稍后重试或改用账号密码登录。') from exc
    if body.get('errcode', 0) != 0:
        raise AuthenticationFailed(
            f'企业微信授权已过期或无效（{body.get("errmsg") or body.get("errcode")}），请重新扫码。'
        )
    userid = str(body.get('userid') or body.get('UserId') or '').strip()
    if not userid:
        raise AuthenticationFailed('该扫码账号不是本企业内部成员，无法登录 ERP。')
    return userid


def _resolve_wecom_userids(users):
    from apps.accounts.models import User

    ids = set()
    direct = set()
    for item in users or ():
        if isinstance(item, int):
            ids.add(item)
        elif hasattr(item, 'wecom_userid'):
            if getattr(item, 'is_active', True) and item.wecom_userid:
                direct.add(item.wecom_userid.strip())
        elif isinstance(item, str) and item.strip():
            direct.add(item.strip())
    if ids:
        for uid in (
            User.objects.filter(pk__in=ids, is_active=True)
            .exclude(wecom_userid='')
            .values_list('wecom_userid', flat=True)
        ):
            if uid and uid.strip():
                direct.add(uid.strip())
    return sorted(direct)


def users_with_roles(allowed_roles, *, exclude_ids=()):
    """返回具备任一指定角色且已绑定企微 UserId 的启用用户 ID 列表。"""
    from apps.accounts.models import User

    role_list = sorted(allowed_roles)
    predicate = Q(role__in=role_list) | Q(additional_roles__overlap=role_list)
    if 'admin' in allowed_roles:
        predicate |= Q(is_superuser=True)
    qs = User.objects.filter(is_active=True).filter(predicate).exclude(wecom_userid='')
    if exclude_ids:
        qs = qs.exclude(pk__in=exclude_ids)
    return list(qs.values_list('pk', flat=True).distinct())


_TEXTCARD_HIGHLIGHT = (
    '⚠️',
    '注意：',
    '警告',
    '风险',
    '逾期',
    '超期',
    '超预算',
    '超时',
    '已晚',
    '驳回',
    '退回',
    '拒绝',
    '未通过',
    '高风险',
    '滞留',
    '不足',
    '补批',
    '¥',
    '金额：',
    '总额：',
    '欠款',
)
_TEXTCARD_GRAY = (
    '申请人：',
    '提交人：',
    '操作人：',
    '登记人：',
    '时间：',
    '日期：',
    '说明：',
    '提示：',
    '备注：',
    '如果您收到此卡片',
    '请登录',
    '请点击',
    '点击',
)
_APPROVAL_TITLES = ('待批', '审批', '复核', '核实', '反审', '修改申请')
_VIEW_TITLES = ('简报', '日报', '周报', '月报', '预警', '已通过', '已拒绝', '已退回', '测试')


def format_textcard_html(description, *, limit=512):
    """将纯文本转为企业微信 textcard 语义高亮 HTML（highlight/normal/gray），严格防截断标签。"""
    raw = str(description or '').strip()
    if not raw:
        return ''
    if '<div ' in raw:
        return raw[:limit]
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return ''
    # 风险/告警行置顶，保证手机端第一眼可见重点。
    alerts, regular = [], []
    for line in lines:
        if line.startswith(('⚠️', '注意：', '风险提醒：', '警告：')):
            alerts.append(line)
        else:
            regular.append(line)
    ordered = [*alerts, *regular]
    blocks = []
    for line in ordered:
        escaped = html.escape(line, quote=False)
        if any(token in line for token in _TEXTCARD_HIGHLIGHT):
            cls = 'highlight'
        elif line.startswith(_TEXTCARD_GRAY):
            cls = 'gray'
        else:
            cls = 'normal'
        blocks.append(f'<div class="{cls}">{escaped}</div>')
    joined = ''.join(blocks)
    if len(joined) <= limit:
        return joined
    kept = []
    suffix = '<div class="gray">…详情请点击下方查看</div>'
    budget = limit - len(suffix)
    used = 0
    for block in blocks:
        if used + len(block) <= budget:
            kept.append(block)
            used += len(block)
        else:
            break
    if kept:
        return ''.join(kept) + suffix
    # 单行过长时做安全截断，避免破坏 HTML 标签或实体编码。
    cls = 'highlight' if any(token in ordered[0] for token in _TEXTCARD_HIGHLIGHT) else 'normal'
    prefix, tail = f'<div class="{cls}">', '…</div>'
    room = max(0, limit - len(prefix) - len(tail))
    raw_head = ordered[0][:room]
    escaped = html.escape(raw_head, quote=False)
    while len(escaped) > room and raw_head:
        raw_head = raw_head[:-1]
        escaped = html.escape(raw_head, quote=False)
    return f'{prefix}{escaped}{tail}'


def _textcard_btntxt(title):
    text = str(title or '')
    if any(token in text for token in _APPROVAL_TITLES):
        return '前往审批'
    if any(token in text for token in _VIEW_TITLES):
        return '前往查看'
    return '前往处理'


def send_card(users, title, description, path=''):
    """发送企业微信应用文本卡片消息；未启用、无目标或网络失败时静默跳过，绝不抛出异常阻断业务。"""
    company = _company()
    if not _is_ready(company):
        return {'sent': 0, 'skipped': True, 'reason': 'disabled'}
    targets = _resolve_wecom_userids(users)
    if not targets:
        return {'sent': 0, 'skipped': True, 'reason': 'no_targets'}
    base = (company.wecom_base_url or '').rstrip('/')
    if base and path:
        target_url = f'{base}{path if path.startswith("/") else "/" + path}'
    elif base:
        target_url = base
    else:
        target_url = 'https://work.weixin.qq.com/'
    agent_id = int(company.wecom_agent_id) if company.wecom_agent_id.isdigit() else company.wecom_agent_id
    payload = {
        'touser': '|'.join(targets[:1000]),
        'msgtype': 'textcard',
        'agentid': agent_id,
        'textcard': {
            'title': str(title)[:128],
            'description': format_textcard_html(description),
            'url': target_url,
            'btntxt': _textcard_btntxt(title),
        },
    }
    try:
        token = get_access_token(company)
        url = f'{WECOM_API}/message/send?{urllib.parse.urlencode({"access_token": token})}'
        body = _http_json(url, payload)
        if body.get('errcode', 0) != 0:
            logger.warning('企业微信卡片推送返回错误: errcode=%s errmsg=%s', body.get('errcode'), body.get('errmsg'))
            return {'sent': 0, 'skipped': False, 'error': str(body.get('errmsg') or body.get('errcode'))}
        return {'sent': len(targets), 'skipped': False, 'targets': targets}
    except Exception as exc:  # noqa: BLE001
        logger.warning('企业微信卡片推送异常（已跳过）: %s', exc)
        return {'sent': 0, 'skipped': False, 'error': str(exc)}


def notify_on_commit(users, title, description, path='', *, in_chat=False):
    """在当前数据库事务提交成功后异步/非阻塞发送企业微信卡片，事务回滚不发送。

    in_chat：聊天助手也会为这件事发带按钮的卡片，能收到那张的人不再发这张。
    """
    if in_chat:
        from .wecom_bot import outside_chat

        users = outside_chat(users)
    targets = _resolve_wecom_userids(users)
    if not targets:
        return
    company = _company()
    if not _is_ready(company):
        return
    transaction.on_commit(lambda: send_card(targets, title, description, path))


class WeComSettingsView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        return Response(settings_snapshot())

    def post(self, request):
        return Response(update_settings(request.user, request.headers.get('Idempotency-Key'), request.data))


class WeComTestView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def post(self, request):
        user_id = request.data.get('user_id') if isinstance(request.data, dict) else None
        target = [int(user_id)] if str(user_id or '').isdigit() else [request.user]
        result = send_card(
            target,
            'ERP 企业微信集成测试',
            f'操作人：{request.user.display_name or request.user.username}\n如果您收到此卡片，说明企业微信应用推送已打通。',
            '/workbench',
        )
        return Response(result)
