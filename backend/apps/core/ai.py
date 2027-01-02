"""AI 识别：服务商设置与统一调用。

这里只负责把文字或图片交给管理员选定的服务商，拿回一份符合给定结构的结果；认什么、怎么用由业务模块决定。
Claude 用官方 SDK，其余各家走 OpenAI 兼容接口。密钥加密落库，任何接口都不回显；换服务商或地址必须重填密钥，
否则改一下地址就能把已保存的密钥发到别处。
"""

import base64
import hashlib
import ipaddress
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import BigIntegerField, Count, DecimalField, Q, Sum, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .actions import perform, receipt_data
from .crypto import decrypt_secret, encrypt_secret
from .models import AuditLog, Company
from .permissions import ADMIN, PermissionMixin, require_role

logger = logging.getLogger(__name__)
TIMEOUT = 120
TOTAL = 270  # 一次识别（几页、重试加在一起）的总时长；反向代理 300 秒断开，要在那之前给出答复
MAX_RESPONSE = 8 * 1024 * 1024
PAUSE = 3  # 服务商繁忙或连接中断时，隔几秒再试一次
OPENAI, ANTHROPIC = 'openai', 'anthropic'
CLOSED = '官方支持的地区不含中国大陆、香港和澳门。'


@dataclass(frozen=True)
class Provider:
    key: str
    name: str
    region: str  # cn 国内 / global 境外 / custom 自填地址
    base_url: str = ''
    models: tuple = ()  # 官方文档里出现过的模型名，只作填写建议；其余用“获取模型”从服务商取
    docs: str = ''
    note: str = ''
    kind: str = OPENAI
    header: str = 'Authorization'


# 地址、密钥写法与模型名取自各服务商官方文档，核对日期 2026-12-22；新增一家只需加一行。
PROVIDERS = {
    provider.key: provider
    for provider in (
        Provider(
            'aliyun',
            '阿里云百炼（通义千问）',
            'cn',
            'https://dashscope.aliyuncs.com/compatible-mode/v1',
            ('qwen4-max', 'qwen3-vl-plus'),
            'https://help.aliyun.com/zh/model-studio/compatibility-of-openai-with-dashscope',
            '也可以填写业务空间专属地址。',
        ),
        Provider(
            'deepseek',
            'DeepSeek',
            'cn',
            'https://api.deepseek.com',
            ('deepseek-flash', 'deepseek-v4-pro'),
            'https://api-docs.deepseek.com/zh-cn/',
        ),
        Provider(
            'volcengine',
            '火山方舟（豆包）',
            'cn',
            'https://ark.cn-beijing.volces.com/api/v3',
            ('doubao-seed-2-2-turbo-261215',),
            'https://docs.volcengine.com/docs/82379/1330626',
        ),
        Provider(
            'tencent',
            '腾讯云 TokenHub（混元）',
            'cn',
            'https://tokenhub.tencentmaas.com/v1',
            ('hy4', 'hy4-flash'),
            'https://cloud.tencent.com/document/product/1729/111007',
        ),
        Provider(
            'zhipu',
            '智谱 GLM',
            'cn',
            'https://open.bigmodel.cn/api/paas/v4',
            ('glm-5.3-flash',),
            'https://docs.bigmodel.cn/cn/guide/develop/openai/introduction',
        ),
        Provider(
            'moonshot',
            '月之暗面 Kimi',
            'cn',
            'https://api.moonshot.cn/v1',
            ('kimi-k3', 'kimi-k3.1-pro', 'kimi-k2.6'),
            'https://platform.kimi.com/docs/api/chat',
        ),
        Provider(
            'baidu',
            '百度千帆（文心）',
            'cn',
            'https://qianfan.baidubce.com/v2',
            (),
            'https://cloud.baidu.com/doc/qianfan-api/s/3m7of64lb',
        ),
        Provider(
            'huawei',
            '华为云 MaaS',
            'cn',
            'https://api.modelarts-maas.com/openai/v1',
            (),
            'https://support.huaweicloud.com/model-call-maas/model-call-021.html',
            '地址以控制台显示的为准。',
        ),
        Provider(
            'minimax',
            'MiniMax',
            'cn',
            'https://api.minimax.cn/v1',
            (),
            'https://platform.minimax.cn/docs/api-reference/text-openai-api',
        ),
        Provider(
            'stepfun',
            '阶跃星辰',
            'cn',
            'https://api.stepfun.com/v1',
            (),
            'https://platform.stepfun.com/docs/zh/api-reference/chat/chat-completion-create',
        ),
        Provider(
            'iflytek',
            '讯飞星火',
            'cn',
            'https://spark-api-open.xf-yun.com/v1',
            (),
            'https://www.xfyun.cn/doc/spark/HTTP%E8%B0%83%E7%94%A8%E6%96%87%E6%A1%A3.html',
            '密钥填写控制台的 APIPassword；官方文档只写了文字输入，图片可能不支持。',
        ),
        Provider(
            'siliconflow',
            '硅基流动',
            'cn',
            'https://api.siliconflow.cn/v1',
            (),
            'https://docs.siliconflow.cn/cn/api-reference/chat-completions/chat-completions',
        ),
        Provider(
            'openai',
            'OpenAI',
            'global',
            'https://api.openai.com/v1',
            (),
            'https://developers.openai.com/api/docs/guides/structured-outputs',
            CLOSED,
        ),
        Provider(
            'anthropic',
            'Anthropic Claude',
            'global',
            'https://api.anthropic.com',
            ('claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5'),
            'https://platform.claude.com/docs/en/home',
            CLOSED + '由上述地区的公司直接或间接控股的企业也不能使用。',
            kind=ANTHROPIC,
        ),
        Provider(
            'gemini',
            'Google Gemini',
            'global',
            'https://generativelanguage.googleapis.com/v1beta/openai',
            (),
            'https://aistudio.google.com/docs/openai',
            CLOSED,
        ),
        Provider(
            'azure',
            'Azure OpenAI',
            'global',
            'https://<资源名>.openai.azure.com/openai/v1',
            (),
            'https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle',
            '把地址中的资源名换成自己的；模型填写部署名称。',
            header='api-key',
        ),
        Provider(
            'bedrock',
            'Amazon Bedrock',
            'global',
            'https://bedrock-runtime.<地域>.amazonaws.com/openai/v1',
            (),
            'https://docs.aws.amazon.com/bedrock/latest/userguide/bedrock-mantle.html',
            '把地址中的地域换成自己的，密钥用 Bedrock API key；这个地址不提供模型列表，模型名请手填。',
        ),
        Provider(
            'xai',
            'xAI Grok',
            'global',
            'https://api.grok.com/v1',
            (),
            'https://docs.grok.com/docs/guides/structured-outputs',
        ),
        Provider('mistral', 'Mistral', 'global', 'https://api.mistral.ai/v1', (), 'https://docs.mistral.ai/api'),
        Provider(
            'openrouter',
            'OpenRouter',
            'global',
            'https://openrouter.ai/api/v1',
            (),
            'https://openrouter.ai/docs/quickstart',
            '聚合平台，一个密钥可用多家模型。',
        ),
        Provider(
            'groq', 'Groq', 'global', 'https://api.groq.com/openai/v1', (), 'https://console.groq.com/docs/openai'
        ),
        Provider(
            'together',
            'Together AI',
            'global',
            'https://api.together.ai/v1',
            (),
            'https://docs.together.ai/docs/openai-api-compatibility',
        ),
        Provider(
            'cohere',
            'Cohere',
            'global',
            'https://api.cohere.ai/compatibility/v1',
            (),
            'https://docs.cohere.com/docs/compatibility-api',
        ),
        Provider(
            'custom',
            '其他或自建（兼容 OpenAI 接口）',
            'custom',
            note='列表里没有的服务商，或公司自己部署的 Ollama、vLLM 等，填写它的接口地址即可；自建服务可以不填密钥。',
        ),
    )
}


class AIError(Exception):
    """AI 没有给出可用结果。message 可以直接给使用者看；detail 是服务商原话，只给管理员看。"""

    def __init__(self, message, detail=''):
        super().__init__(message)
        self.message, self.detail, self.tokens = message, detail, (0, 0)

    def after(self, tokens_in, tokens_out):
        """没有成功，但前面已经用掉的 token 照样要付钱。"""
        self.tokens = (tokens_in, tokens_out)
        return self


class _Again(AIError):
    """服务商繁忙、连接中断或回答残缺，马上再试一次多半就好；wait 为先等几秒。"""

    def __init__(self, message, detail='', wait=0):
        super().__init__(message, detail)
        self.wait = wait


class _Refused(AIError):
    """服务商不接受这次请求的写法（400 / 422），可以换一种输出格式再试。"""


@dataclass(frozen=True)
class Config:
    provider: Provider
    base_url: str
    model: str
    key: str
    prices: dict = field(default_factory=dict, compare=False)


def _company():
    return Company.objects.filter(pk=1).first() or Company()


def _key(company, document=False, fast=False):
    if fast:
        stored = (company.ai_settings or {}).get('fast_key_encrypted', '')
    elif document:
        stored = company.ai_document_key_encrypted
    else:
        stored = company.ai_key_encrypted
    return decrypt_secret(stored, 'ai', 'AI 服务商密钥')


def _configured(company, document=False, fast=False):
    """填写完整时返回调用配置；没有启用也可以拿来测试。

    document：整页文件（PDF、照片、Word、OFD）用的配置。
    fast：高频轻任务（对话意图、问数据转查询、填表单、认表头）用的快速模型；未另选时回退主模型。
    另选的地址和主设置相同时可以不填密钥，沿用主设置的，密钥仍只发往原来的地址。
    """
    main = company.ai_settings or {}
    own = main.get('document') if document else (main.get('fast') if fast else None)
    saved = own or main
    provider = PROVIDERS.get(saved.get('provider'))
    key = _key(company, document=bool(own and document), fast=bool(own and fast))
    if own and not key and _place(own) == _place(main):
        key = _key(company)
    if not provider or not saved.get('base_url') or not saved.get('model') or not (key or provider.key == 'custom'):
        return None
    return Config(provider, saved['base_url'], saved['model'], key, {name: saved.get(name, '') for name in PRICES})


def _place(saved):
    return saved.get('provider'), saved.get('base_url')


def current(company=None, document=False, fast=False):
    company = company or _company()
    return _configured(company, document=document, fast=fast) if (company.ai_settings or {}).get('enabled') else None


def priority_enabled():
    saved = _company().ai_settings or {}
    return bool(saved.get('enabled') and saved.get('agent_priority'))


def status(company=None):
    """给业务页面用：现在能不能识别、能不能交 PDF 和图片、内容会发给谁。"""
    company = company or _company()
    config, whole = current(company), current(company, document=True)
    return {
        'ready': bool(config),
        'documents': bool(config and whole and company.ai_settings.get('documents')),
        'name': config.provider.name if config else '',
        'document_name': whole.provider.name if whole else '',
    }


# ---- 用量和费用 ----

PURPOSES = {
    'columns': '认表格的列',
    'table': '抄录 PDF、照片里的表格',
    'invoice': '识别发票',
    'data-question': '问数据',
    'business-tools': '跨模块业务分析',
    'agent-priority': '岗位风险研判',
    'field-note': '现场速记',
    'requirements': '整理客户技术要求',
    'supplier-reply': '识别供应商回复',
    'supplier-quote': '识别供应商报价',
    'supplier-statement': '识别供应商对账单',
    'delivery-note': '识别送货单',
    'signed-receipt': '识别客户签收单',
    'expense-ticket': '识别报销票据',
    'payment-voucher': '识别付款凭证',
    'reconcile-match': '智能对账匹配',
    'sales-contract': '核对销售合同',
    'material-match': '判断相似物料',
    'title-block': '识别图纸标题栏',
    'weekly_report': '周报润色',
    'chat': '听懂助手里说的话',
    'chat-photo': '分辨发给助手的照片',
    'inbox-sort': '收件目录智能分拣',
    'guide': '按使用手册回答操作问题',
    'forms': '按一句话填表单',
    'skills': '把公司制度整理成技能',
    'bank-triage': '银行流水批量归类',
    'invoice-match': '发票智能关联',
    'budget-draft': '生成项目预算草案',
    'data-insight': '数据异动归因',
    'test': '连接测试',
}
# 高频短文本任务：优先路由到管理员配置的轻量快速模型（fast），未配置时自动回退主模型。
FAST_PURPOSES = frozenset({'chat', 'data-question', 'data-insight', 'forms', 'guide', 'columns'})
MILLION = Decimal(1_000_000)
PRICES = ('price_in', 'price_out')
AMOUNTS = {'price_in': '输入单价', 'price_out': '输出单价', 'monthly_limit': '每月上限'}


def _amount(value, name):
    text = str(value if value is not None else '').strip()
    if not text:
        return ''
    if not re.fullmatch(r'\d{1,7}(\.\d{1,4})?', text):
        raise ValidationError({name: f'{AMOUNTS[name]}请填写不超过 4 位小数的正数，不限制就留空。'})
    return text


def _cost(saved, tokens_in, tokens_out):
    """按填写的单价（元/百万 token）估算；没填单价返回 None。"""
    if not saved.get('price_in') or not saved.get('price_out'):
        return None
    total = tokens_in * Decimal(saved['price_in']) + tokens_out * Decimal(saved['price_out'])
    return (total / MILLION).quantize(Decimal('0.0001'))


def _priced(saved):
    """主设置和另选的文件识别/快速模型都填了单价，费用才算得全。"""
    parts = (saved, saved.get('document') or saved, saved.get('fast') or saved)
    return all(part.get(name) for part in parts for name in PRICES)


def _month_logs(day=None):
    start = (day or timezone.localtime()).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    return AuditLog.objects.filter(operation='ai.ask', created_at__gte=start, created_at__lt=end)


def _number(name, output):
    return Coalesce(Sum(Cast(KeyTextTransform(name, 'detail'), output)), Value(0), output_field=output)


def _totals():
    money = DecimalField(max_digits=18, decimal_places=4)
    return {
        'calls': Count('pk'),
        'failed': Count('pk', filter=Q(detail__has_key='error')),
        'tokens_in': _number('tokens_in', BigIntegerField()),
        'tokens_out': _number('tokens_out', BigIntegerField()),
        'cost': _number('cost', money),
    }


def _require_budget(saved):
    limit = saved.get('monthly_limit')
    if limit and _month_logs().aggregate(**_totals())['cost'] >= Decimal(limit):
        raise AIError(
            f'本月 AI 费用已到上限 {limit} 元，暂停识别。请手工处理，或请管理员在“设置 → AI 识别”里调整上限。'
        )


def usage(month=''):
    """一个月用了多少：按用途、模型、人分别合计。费用是调用当时按单价估算的，以服务商账单为准。"""
    day = timezone.localtime()
    if month:
        try:
            day = timezone.make_aware(datetime.strptime(month, '%Y-%m'))
        except ValueError as exc:
            raise ValidationError({'month': '月份格式为 YYYY-MM。'}) from exc
    logs, saved = _month_logs(day), _company().ai_settings or {}

    def plain(row):
        return {**row, 'cost': str(row['cost'])}

    def grouped(field, label):
        rows = logs.order_by().values(field).annotate(**_totals()).order_by('-cost', '-tokens_in', field)[:50]
        return [{'label': label(row.pop(field)), **plain(row)} for row in rows]

    people = {
        pk: display or username
        for pk, username, display in get_user_model()
        .objects.filter(pk__in=logs.order_by().values('actor'))
        .values_list('pk', 'username', 'display_name')
    }
    total = logs.aggregate(**_totals())
    limit = saved.get('monthly_limit', '')
    return {
        'month': day.strftime('%Y-%m'),
        'priced': _priced(saved),
        'unpriced_calls': logs.filter(detail__tokens_in__gt=0).exclude(detail__has_key='cost').count(),
        'limit': limit,
        'reached': bool(limit) and total['cost'] >= Decimal(limit),
        'near': bool(limit) and total['cost'] >= Decimal(limit) * Decimal('0.8'),
        'total': plain(total),
        'by_purpose': grouped('resource', lambda value: PURPOSES.get(value.removeprefix('ai:'), value)),
        'by_model': grouped('detail__model', lambda value: value or ''),
        'by_person': grouped('actor', lambda value: people.get(value, '')),
    }


def _private(host):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return '.' not in host or host.endswith(('.local', '.internal', '.lan'))
    return address.is_private or address.is_loopback


def _address(value):
    url = str(value or '').strip().rstrip('/')
    if re.search(r'[<>]', url):
        raise ValidationError({'base_url': '请把地址里 <> 标出的部分换成自己的。'})
    try:
        parsed = urllib.parse.urlsplit(url)
        usable = parsed.scheme in {'http', 'https'} and parsed.hostname and (parsed.port or True)
    except ValueError:
        usable = False
    if not usable or parsed.query or parsed.fragment or re.search(r'\s', url):
        raise ValidationError({'base_url': '请填写以 https:// 开头的接口地址。'})
    if parsed.username or parsed.password:
        raise ValidationError({'base_url': '地址里不能带账号或密码，密钥请填在密钥栏。'})
    if parsed.scheme == 'http' and not _private(parsed.hostname):
        raise ValidationError({'base_url': '公网地址必须用 https，否则密钥和文件内容会以明文传输。'})
    return url


def settings_snapshot(company=None):
    company = company or _company()
    saved = company.ai_settings or {}
    return {
        'enabled': bool(saved.get('enabled')),
        'provider': saved.get('provider', ''),
        'base_url': saved.get('base_url', ''),
        'model': saved.get('model', ''),
        'documents': bool(saved.get('documents')),
        'report_polish': bool(saved.get('report_polish')),
        'agent_priority': bool(saved.get('agent_priority')),
        **{name: saved.get(name, '') for name in AMOUNTS},
        'tested': saved.get('tested'),
        'key_configured': bool(_key(company)),
        # 没有另选时为 None：整页文件或快速轻任务与主设置用同一个模型。
        'document': {**saved['document'], 'key_configured': bool(_key(company, document=True))}
        if saved.get('document')
        else None,
        'fast': {**saved['fast'], 'key_configured': bool(_key(company, fast=True))} if saved.get('fast') else None,
        'providers': [
            {
                'key': provider.key,
                'name': provider.name,
                'region': provider.region,
                'base_url': provider.base_url,
                'models': list(provider.models),
                'docs': provider.docs,
                'note': provider.note,
            }
            for provider in PROVIDERS.values()
        ],
    }


def _choice(data, saved):
    """核对服务商和地址；返回 (服务商, 地址, 已保存的密钥还能不能用)。"""
    provider = PROVIDERS.get(str(data.get('provider', saved.get('provider', '')) or ''))
    if not provider:
        raise ValidationError({'provider': '请选择 AI 服务商。'})
    same = provider.key == saved.get('provider')
    typed = data.get('base_url')
    base_url = _address(typed or (saved.get('base_url') if same else '') or provider.base_url)
    return provider, base_url, same and base_url == saved.get('base_url')


def _text_field(data, name, label, limit):
    value = str(data.get(name) or '').strip()
    if len(value) > limit or not value.isprintable():
        raise ValidationError({name: f'{label}最多 {limit} 字，不能包含换行或不可见字符。'})
    return value


def _sub_model(data, saved, field_key='document', label='文件识别模型'):
    """另选的子模型（文件识别或快速轻任务）；返回 (设置, 新密钥, 原密钥还能不能用)。"""
    if not isinstance(data, dict) or set(data) - {'provider', 'base_url', 'model', 'api_key', *PRICES}:
        raise ValidationError({field_key: f'{label}的设置格式不对。'})
    try:
        provider, base_url, same_place = _choice(data, saved)
        model = _text_field(data, 'model', '模型名称', 200)
        if not model:
            raise ValidationError({'model': '请填写模型名称。'})
        return (
            {
                'provider': provider.key,
                'base_url': base_url,
                'model': model,
                **{name: _amount(data.get(name), name) for name in PRICES},
            },
            _text_field(data, 'api_key', '密钥', 1000),
            same_place,
        )
    except ValidationError as exc:
        reason = next(iter(exc.detail.values()))
        raise ValidationError({field_key: f'{label}：{reason[0] if isinstance(reason, list) else reason}'}) from exc


def _document(data, saved):
    return _sub_model(data, saved, 'document', '文件识别模型')


def _fast_model(data, saved):
    return _sub_model(data, saved, 'fast', '快速轻任务模型')


def update_settings(actor, key, data):
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    allowed = {
        'enabled',
        'provider',
        'base_url',
        'model',
        'documents',
        'report_polish',
        'agent_priority',
        'api_key',
        'clear_key',
        'document',
        'fast',
        *AMOUNTS,
    }
    unknown = set(data) - allowed
    if unknown:
        raise ValidationError({name: '不支持的字段。' for name in sorted(unknown)})
    for name in ('enabled', 'documents', 'report_polish', 'agent_priority', 'clear_key'):
        if name in data and not isinstance(data[name], bool):
            raise ValidationError({name: '必须为布尔值。'})
    api_key = _text_field(data, 'api_key', '密钥', 1000)
    # 幂等回执不保存明文密钥，只记有没有更新。
    payload = {**receipt_data(data), **({'api_key': '<updated>'} if api_key else {})}
    if isinstance(data.get('document'), dict) and data['document'].get('api_key'):
        payload['document'] = {**payload['document'], 'api_key': '<updated>'}
    if isinstance(data.get('fast'), dict) and data['fast'].get('api_key'):
        payload['fast'] = {**payload['fast'], 'api_key': '<updated>'}

    def execute(user):
        company = Company.objects.select_for_update().filter(pk=1).first()
        if not company:
            raise ValidationError('公司资料尚未初始化，请先在设置中完成公司资料。')
        saved = company.ai_settings or {}
        provider, base_url, same_place = _choice(data, saved)
        model = _text_field(data, 'model', '模型名称', 200) if 'model' in data else saved.get('model', '')
        if api_key:
            company.ai_key_encrypted = encrypt_secret(api_key, 'ai')
        elif data.get('clear_key') or not same_place:
            company.ai_key_encrypted = ''
        unchanged = same_place and model == saved.get('model') and not api_key
        document = saved.get('document')
        fast = saved.get('fast')
        fast_key_encrypted = '' if data.get('clear_key') else saved.get('fast_key_encrypted', '')
        if data.get('clear_key'):
            company.ai_document_key_encrypted = ''
        if 'document' in data:
            document, document_key, document_same = (
                _document(data['document'], document or {}) if data['document'] else (None, '', False)
            )
            if document_key:
                company.ai_document_key_encrypted = encrypt_secret(document_key, 'ai')
            elif not document_same:
                company.ai_document_key_encrypted = ''
            before = saved.get('document') or {}
            unchanged = (
                unchanged
                and not document_key
                and (_place(document or {}), (document or {}).get('model')) == (_place(before), before.get('model'))
            )
        if 'fast' in data:
            fast, fast_key, fast_same = _fast_model(data['fast'], fast or {}) if data['fast'] else (None, '', False)
            if fast_key:
                fast_key_encrypted = encrypt_secret(fast_key, 'ai')
            elif not fast_same:
                fast_key_encrypted = ''
            before_fast = saved.get('fast') or {}
            unchanged = (
                unchanged
                and not fast_key
                and (_place(fast or {}), (fast or {}).get('model')) == (_place(before_fast), before_fast.get('model'))
            )
        preserved_mappings = saved.get('learned_mappings')
        company.ai_settings = {
            'enabled': data.get('enabled', bool(saved.get('enabled'))),
            'provider': provider.key,
            'base_url': base_url,
            'model': model,
            'documents': data.get('documents', bool(saved.get('documents'))),
            # 周报润色会把项目名称、客户名称和金额发出去，单独开关，默认关闭。
            'report_polish': data.get('report_polish', bool(saved.get('report_polish'))),
            'agent_priority': data.get('agent_priority', bool(saved.get('agent_priority'))),
            **{name: _amount(data.get(name, saved.get(name)), name) for name in AMOUNTS},
            'document': document,
            'fast': fast,
            **({'fast_key_encrypted': fast_key_encrypted} if fast_key_encrypted else {}),
            **({'learned_mappings': preserved_mappings} if preserved_mappings else {}),
            'tested': saved.get('tested') if unchanged else None,
        }
        if company.ai_settings['monthly_limit'] and not _priced(company.ai_settings):
            extra_notes = [label for flag, label in ((document, '文件识别模型'), (fast, '快速轻任务模型')) if flag]
            suffix = f'（{"、".join(extra_notes)}的也要填）' if extra_notes else ''
            raise ValidationError({'monthly_limit': f'设每月上限前，请先填写输入和输出单价{suffix}，否则算不出费用。'})
        if company.ai_settings['enabled'] and not _configured(company):
            raise ValidationError(
                '启用前请填写模型名称和密钥。'
                if same_place or not saved.get('provider')
                else '换了服务商或地址，请重新填写密钥：原来的密钥不会发给新地址。'
            )
        if company.ai_settings['enabled'] and not _configured(company, document=True):
            raise ValidationError(
                {'document': '文件识别模型：请填写密钥。只有服务商和地址都与上面相同时，才能沿用上面的密钥。'}
            )
        if company.ai_settings['enabled'] and fast and not _configured(company, fast=True):
            raise ValidationError(
                {'fast': '快速轻任务模型：请填写密钥。只有服务商和地址都与主模型相同时，才能沿用主模型的密钥。'}
            )
        company.save(update_fields=['ai_settings', 'ai_key_encrypted', 'ai_document_key_encrypted'])
        AuditLog.objects.create(
            actor=user,
            operation='company.ai',
            resource=f'company:{company.pk}',
            detail={
                'fields': sorted(set(data)),
                **{
                    name: company.ai_settings.get(name)
                    for name in (
                        'enabled',
                        'provider',
                        'model',
                        'documents',
                        'report_polish',
                        'agent_priority',
                        'document',
                        'fast',
                        *AMOUNTS,
                    )
                },
            },
        )
        return settings_snapshot(company)

    return perform(
        actor=actor,
        key=key,
        operation='company.ai',
        payload=payload,
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """跟随跳转会把密钥和文件内容带到管理员没有填写的地址。"""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _failure(status_code, detail):
    if status_code in {401, 403}:
        return AIError('AI 服务商不认可密钥，或账号没有这个模型的权限，请管理员在“设置 → AI 识别”核对。', detail)
    if status_code == 402:
        return AIError('AI 服务商账户余额不足，请管理员充值。', detail)
    if status_code == 404:
        return AIError('AI 接口地址或模型名称不对，请管理员在“设置 → AI 识别”核对。', detail)
    if status_code == 413:
        return AIError('文件内容太大，AI 服务商不接收，请拆成小一些的文件。', detail)
    if status_code == 429:
        return _Again('AI 服务商限制了调用次数或额度已用完，请稍后再试。', detail, PAUSE)
    if status_code in {400, 422}:
        return _Refused('AI 服务商没有接受这次请求，可能是模型不支持图片，或模型名称不对。', detail)
    if 300 <= status_code < 400:
        return AIError('AI 接口地址发生跳转，已停止发送；请管理员填写跳转后的正式地址。', detail)
    return _Again('AI 服务商暂时不可用，请稍后再试。', detail, PAUSE)


def _hide(text, key):
    """服务商报错时可能把密钥原样带回来。"""
    text = str(text or '')
    return (text.replace(key, '***') if key else text)[:300]


def _provider_error(raw, key):
    try:
        body = json.loads(raw)
    except ValueError:
        return _hide(re.sub(r'<[^>]+>|\s+', ' ', raw).strip(), key)
    error = body.get('error', body) if isinstance(body, dict) else body
    if isinstance(error, dict):
        error = error.get('message') or error.get('msg') or json.dumps(error, ensure_ascii=False)
    return _hide(error, key)


def _http(config, path, body=None, timeout=TIMEOUT):
    headers = {'Accept': 'application/json', 'User-Agent': 'lean-erp'}
    if config.key:
        headers[config.provider.header] = (
            f'Bearer {config.key}' if config.provider.header == 'Authorization' else config.key
        )
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(config.base_url + path, data=data, headers=headers)
    deadline = time.monotonic() + timeout
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            chunks, size = [], 0
            # 有的服务商排队时不断发送空行保持连接，单次读取不会超时，所以另外核对总时长。
            while chunk := response.read1(65536):
                size += len(chunk)
                if size > MAX_RESPONSE:
                    raise AIError('AI 返回的内容过大，已停止读取。')
                if time.monotonic() > deadline:
                    raise TimeoutError
                chunks.append(chunk)
    except urllib.error.HTTPError as exc:
        with exc:
            raise _failure(exc.code, _provider_error(exc.read(20000).decode('utf-8', 'replace'), config.key)) from None
    except TimeoutError:
        raise AIError(f'AI 服务商在 {timeout:.0f} 秒内没有回答，请稍后再试。') from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, 'reason', exc)
        if isinstance(reason, TimeoutError):
            raise AIError(f'AI 服务商在 {timeout:.0f} 秒内没有回答，请稍后再试。') from None
        raise _Again('连接不上 AI 服务商，请检查服务器能否访问外网和接口地址。', str(reason)[:300], PAUSE) from None
    try:
        return json.loads(b''.join(chunks))
    except ValueError:
        raise AIError('AI 接口返回的不是 JSON，地址可能不对。') from None


GARBLED = 'AI 的回答不符合要求的格式，请重试；多次出现请管理员换一个模型。'

# 依次尝试：按结构输出 → 只保证是 JSON → 不带格式参数。各家支持程度不同，记住能用的那一种。
MODES = ('json_schema', 'json_object', 'text')


def _openai(config, system, content, images, schema, timeout):
    parts = content
    if images:
        parts = [
            *(
                {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{base64.b64encode(raw).decode()}'}}
                for mime, raw in images
            ),
            {'type': 'text', 'text': content},
        ]
    remember = hashlib.sha256(f'{config.base_url}|{config.model}'.encode()).hexdigest()[:24]
    known = cache.get(f'ai:mode:{remember}')
    modes = MODES[MODES.index(known) :] if known in MODES else MODES
    refused = None
    for mode in modes:
        prompt = system
        body = {'model': config.model, 'stream': False}
        if mode == 'json_schema':
            body['response_format'] = {
                'type': 'json_schema',
                'json_schema': {'name': 'result', 'strict': True, 'schema': schema},
            }
        else:
            prompt += '\n\n只输出一个 JSON 对象，不要输出其他文字，结构必须符合：\n' + json.dumps(
                schema, ensure_ascii=False
            )
            if mode == 'json_object':
                body['response_format'] = {'type': 'json_object'}
        body['messages'] = [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': parts}]
        try:
            result = _http(config, '/chat/completions', body, timeout)
        except _Refused as exc:
            refused = refused or exc
            continue
        if mode != known:
            cache.set(f'ai:mode:{remember}', mode, 7 * 86400)
        return _openai_answer(result)
    raise refused


def _openai_answer(result):
    try:
        choice = result['choices'][0]
        message = choice['message']
    except (KeyError, IndexError, TypeError):
        raise AIError('AI 接口返回的格式不对，地址可能不是兼容 OpenAI 的接口。') from None
    usage = result.get('usage') or {}
    used = usage.get('prompt_tokens') or 0, usage.get('completion_tokens') or 0
    if choice.get('finish_reason') == 'length':
        raise AIError('内容太多，AI 没有输出完，请拆成小一些的文件。').after(*used)
    if choice.get('finish_reason') == 'content_filter' or message.get('refusal'):
        raise AIError('AI 服务商拒绝处理这份内容。', str(message.get('refusal') or '')[:300]).after(*used)
    text = message.get('content') or ''
    if isinstance(text, list):
        text = ''.join(part.get('text', '') for part in text if isinstance(part, dict))
    return text, *used


def _claude(config, system, content, images, schema, timeout):
    import anthropic

    client = anthropic.Anthropic(
        api_key=config.key,
        base_url=config.base_url,
        timeout=timeout,
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(follow_redirects=False),
    )
    options, output = {}, {'format': {'type': 'json_schema', 'schema': schema}}
    if re.match(r'claude-(opus|sonnet|fable|haiku)-5', config.model):
        output['effort'] = 'medium'
        if 'haiku' not in config.model:
            # 安全分类器误拒时由官方自动换一个模型重试；Haiku 不支持这个参数。
            options = {'betas': ['server-side-fallback-2026-07-01'], 'fallbacks': 'default'}
    try:
        with client:
            response = client.beta.messages.create(
                model=config.model,
                max_tokens=16000,
                system=system,
                messages=[
                    {
                        'role': 'user',
                        'content': [
                            *(
                                {
                                    'type': 'image',
                                    'source': {
                                        'type': 'base64',
                                        'media_type': mime,
                                        'data': base64.b64encode(raw).decode(),
                                    },
                                }
                                for mime, raw in images
                            ),
                            {'type': 'text', 'text': content},
                        ],
                    }
                ],
                output_config=output,
                **options,
            )
    except anthropic.APITimeoutError:
        raise AIError(f'AI 服务商在 {timeout:.0f} 秒内没有回答，请稍后再试。') from None
    except anthropic.APIConnectionError as exc:
        raise _Again(
            '连接不上 AI 服务商，请检查服务器能否访问外网和接口地址。', _hide(exc, config.key), PAUSE
        ) from None
    except anthropic.APIStatusError as exc:
        raise _failure(exc.status_code, _hide(exc.message, config.key)) from None
    used = response.usage.input_tokens, response.usage.output_tokens
    if response.stop_reason == 'refusal':
        raise AIError('AI 服务商拒绝处理这份内容。').after(*used)
    if response.stop_reason == 'max_tokens':
        raise AIError('内容太多，AI 没有输出完，请拆成小一些的文件。').after(*used)
    if response.stop_reason != 'end_turn':
        raise _Again(GARBLED, response.stop_reason).after(*used)
    text = next((block.text for block in reversed(response.content) if block.type == 'text'), '')
    return text, *used


EMPTY = {'array': list, 'object': dict, 'string': str, 'integer': int, 'number': int, 'boolean': bool}


def fit(value, schema):
    """按结构核对 AI 的回答，去掉多余字段；对不上抛 ValueError。只支持本系统用到的几种写法。"""
    kinds = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
    if value is None and 'null' in kinds:
        return None
    kind = next(name for name in kinds if name != 'null')
    if kind == 'object':
        fields = schema['properties']
        if not isinstance(value, dict) or not (set(fields) & set(value) or not fields):
            raise ValueError('object')
        return {
            # 不强制结构的服务商常常省略空字段，按空值处理，由业务规则判断够不够用。
            name: fit(value[name], rule)
            if value.get(name) is not None
            else (None if 'null' in rule['type'] else EMPTY[rule['type']]())
            for name, rule in fields.items()
        }
    if kind == 'array':
        if not isinstance(value, list):
            raise ValueError('array')
        return [fit(item, schema['items']) for item in value]
    if kind == 'string':
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            raise ValueError('string')
        value = str(value)
    elif kind == 'integer':
        if isinstance(value, bool) or not re.fullmatch(r'-?\d+(\.0+)?', str(value).strip()):
            raise ValueError('integer')
        value = int(float(value))
    elif kind == 'boolean' and not isinstance(value, bool):
        raise ValueError('boolean')
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError('enum')
    return value


def _parsed(text, schema):
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.S)
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end < start:
        raise ValueError('no json')
    return fit(json.loads(text[start : end + 1]), schema)


@dataclass(frozen=True)
class ToolTurn:
    messages: list
    tools: list


def _tool_turn(config, turn, timeout):
    # 只解析调用请求。工具白名单、参数、数据范围和结果呈现由业务端控制。
    if config.provider.key != 'deepseek':
        raise AIError('当前模型不支持这组业务工具。')
    body = {
        'model': config.model,
        'stream': False,
        'thinking': {'type': 'disabled'},
        'messages': turn.messages,
        'tools': turn.tools,
        'tool_choice': 'required',
        'max_tokens': 1800,
    }
    result = _http(config, '/chat/completions', body, timeout)
    _, used_in, used_out = _openai_answer(result)
    calls = result['choices'][0]['message'].get('tool_calls') or []
    if not isinstance(calls, list):
        raise AIError('工具调用格式无效。').after(used_in, used_out)
    return calls, used_in, used_out


def _call(config, system, content, images, schema, timeout, until):
    """一次调用；不访问数据库，可以放进线程。返回 (结果, 输入 token, 输出 token)。"""
    if isinstance(content, ToolTurn):
        return _tool_turn(config, content, timeout)
    send = _claude if config.provider.kind == ANTHROPIC else _openai
    used_in = used_out = 0
    for attempt in (1, 2):
        left = until - time.monotonic()
        if left < 5:
            raise AIError('AI 识别用时太长，已停止。请拆成页数少一些的文件，或换一个快一些的模型。').after(
                used_in, used_out
            )
        try:
            text, tokens_in, tokens_out = send(config, system, content, images, schema, min(timeout, left))
            # 答非所问的那一次也要付钱，一并计入。
            used_in, used_out = used_in + tokens_in, used_out + tokens_out
            return _parsed(text, schema), used_in, used_out
        except ValueError:
            failed = _Again(GARBLED)
        except AIError as exc:
            used_in, used_out = used_in + exc.tokens[0], used_out + exc.tokens[1]
            failed = exc
        # 只再试一次；密钥不对、余额不足、超时等再试也没用的，直接说明原因。
        if attempt == 2 or not isinstance(failed, _Again):
            raise failed.after(used_in, used_out) from None
        time.sleep(failed.wait)


def _outcome(job):
    try:
        return _call(*job)
    except AIError as exc:
        return exc


def ask(
    system, contents, schema, *, actor, purpose, source='', images=None, timeout=TIMEOUT, config=None, document=False
):
    """问一次或同时问多次，按顺序返回结果；contents 为文字列表，images 为与之对应的图片列表。

    带图片或 document=True（整份文件的文字）时，用管理员为文件识别选的模型；
    高频短文本任务（purpose 属于 FAST_PURPOSES）优先路由到快速轻任务模型（fast），未配置时自动回退主模型。
    每次提问都写审计：谁、为哪个文件、发给哪家、用了多少。不记录发送的内容。
    """
    use_doc = document or any(images or ())
    use_fast = not use_doc and purpose in FAST_PURPOSES
    saved = _company().ai_settings or {}
    config = config or current(document=use_doc, fast=use_fast)
    if not config:
        raise AIError('还没有启用 AI 识别，请管理员在“设置 → AI 识别”里选择服务商。')
    images = images or [()] * len(contents)
    _require_budget(saved)
    started = time.monotonic()
    tier = 'document' if use_doc else ('fast' if use_fast and saved.get('fast') else 'main')
    detail = {
        'provider': config.provider.key,
        'model': config.model,
        'tier': tier,
        'file': source,
        'images': sum(len(group) for group in images),
    }
    try:
        jobs = [
            (config, system, content, group, schema, timeout, started + TOTAL)
            for content, group in zip(contents, images, strict=True)
        ]
        if len(jobs) == 1:
            outcomes = [_outcome(jobs[0])]
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(_outcome, jobs))
        # 几页里有一页失败，其他页用掉的也要计入。
        spent = [outcome.tokens if isinstance(outcome, AIError) else outcome[1:] for outcome in outcomes]
        detail.update(tokens_in=sum(pair[0] for pair in spent), tokens_out=sum(pair[1] for pair in spent))
        for outcome in outcomes:
            if isinstance(outcome, AIError):
                raise outcome
        if purpose == 'business-tools' and isinstance(contents[0], ToolTurn):
            allowed = {tool['function']['name'] for tool in contents[0].tools}
            detail['tools'] = [
                name if isinstance(name, str) and name in allowed else 'invalid'
                for call in outcomes[0][0][:6]
                if isinstance(call, dict) and isinstance(call.get('function'), dict)
                for name in [call['function'].get('name')]
            ]
        return [outcome[0] for outcome in outcomes]
    except AIError as exc:
        detail['error'] = exc.detail or exc.message
        logger.warning('AI 识别失败（%s %s）：%s', config.provider.key, config.model, detail['error'])
        raise
    finally:
        detail['seconds'] = round(time.monotonic() - started, 1)
        cost = _cost(config.prices, detail.get('tokens_in', 0), detail.get('tokens_out', 0))
        if cost is not None:
            detail['cost'] = str(cost)
        AuditLog.objects.create(actor=actor, operation='ai.ask', resource=f'ai:{purpose}', detail=detail)


def list_models(config):
    if config.provider.kind == ANTHROPIC:
        import anthropic

        client = anthropic.Anthropic(
            api_key=config.key,
            base_url=config.base_url,
            timeout=20,
            max_retries=0,
            http_client=anthropic.DefaultHttpxClient(follow_redirects=False),
        )
        try:
            with client:
                return [model.id for model in client.models.list(limit=100)]
        except anthropic.APIConnectionError as exc:
            raise AIError('连接不上 AI 服务商，请检查服务器能否访问外网。', _hide(exc, config.key)) from None
        except anthropic.APIStatusError as exc:
            raise _failure(exc.status_code, _hide(exc.message, config.key)) from None
    body = _http(config, '/models', timeout=20)
    rows = body.get('data') if isinstance(body, dict) else body
    names = {str(row['id']) for row in rows or [] if isinstance(row, dict) and row.get('id')}
    if not names:
        raise AIError('服务商没有返回模型列表，请在它的控制台查看模型名称后手工填写。')
    return sorted(names)[:1000]


# 一张写着 4827 的小图：连接测试时用来确认模型真的能看图，而不是只看它自己怎么说。
VISION_ANSWER = '4827'
VISION_SAMPLE = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAUAAAACCCAAAAAASrE59AAABCklEQVR42u3aOQ6AMAxFQd//0tBRBURkx2KZV0OA6b5EbEoVCAACBAhQ'
    'AAECBCiAAAECFECAAAEKIECAAAUQIECAAggQIECVA8bR/B2jOk6J6QACBAgQIECAAAECBPgEwMxLZ66rflrROwMECBAgQIAAAQIECHAh4OjA'
    'XsB1AzM1TgECBAgQIECAAAECBFgOWDOurmdgzQf3sgEECBAgQIAAAQIECLAHMPMz2PcmH0CAAAECBAgQIECAAFcC9n5w9XAECBAgQIAAAQIE'
    'CBDgnwHvTsOOWQkQIECAAAECBAgQIMC3AwogQIAAAQogQIAABRAgQIACCBAgQAEECBCgAAIECFAAAQIEqJN2PnG36vdz1d0AAAAASUVORK5C'
    'YII='
)


def _answer_schema():
    return {
        'type': 'object',
        'properties': {'answer': {'type': 'string'}},
        'required': ['answer'],
        'additionalProperties': False,
    }


def test_connection(actor):
    company = _company()
    config, whole = _configured(company), _configured(company, document=True)
    if not config or not whole:
        raise ValidationError('请先填写服务商、模型名称和密钥并保存。')
    started = time.monotonic()
    result = {
        'at': timezone.now().isoformat(),
        'model': config.model,
        'document_model': whole.model,
        'text': False,
        'vision': False,
        'error': '',
    }
    questions = (
        ('text', '把“客户名称、数量、单价”中的第二个词原样填进 answer。', None, '数量', config),
        ('vision', '图片里写着一个四位数字，把它填进 answer。', [[('image/png', VISION_SAMPLE)]], VISION_ANSWER, whole),
    )
    for name, question, images, expected, used in questions:
        try:
            answer = ask(
                '你是连接测试程序，按要求回答。',
                [question],
                _answer_schema(),
                actor=actor,
                purpose='test',
                images=images,
                timeout=60,
                config=used,
            )[0]['answer']
            result[name] = expected in answer
            if not result[name] and name == 'text':
                result['error'] = f'接口能连上，但回答不对：{answer[:50]}'
        except AIError as exc:
            reason = exc.message + (f'（服务商返回：{exc.detail}）' if exc.detail else '')
            if name == 'text':
                result['error'] = reason
                if whole == config:
                    break
            elif whole != config:
                # 另选的模型连不上，要说清是哪一个；同一个模型看不了图只是能力问题，不算出错。
                result['error'] = '；'.join(filter(None, (result['error'], f'文件识别模型：{reason}')))
    result['seconds'] = round(time.monotonic() - started, 1)
    with transaction.atomic():
        company = Company.objects.select_for_update().get(pk=1)
        # 测试期间别人改了设置，这次的结果就不属于新设置。
        if (_configured(company), _configured(company, document=True)) == (config, whole):
            company.ai_settings = {**company.ai_settings, 'tested': result}
            company.save(update_fields=['ai_settings'])
    return result


class AISettingsView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        return Response(settings_snapshot())

    def post(self, request):
        return Response(update_settings(request.user, request.headers.get('Idempotency-Key'), request.data))


class AIUsageView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def get(self, request):
        return Response(usage(request.query_params.get('month', '')))


class AIModelsView(PermissionMixin, APIView):
    """取服务商的模型列表，填写设置时用；带来的密钥只用这一次，不保存。"""

    read_roles = write_roles = ADMIN

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        company = _company()
        saved = company.ai_settings or {}
        is_doc = data.get('document') is True
        is_fast = data.get('fast') is True and not is_doc
        own = (saved.get('document') or {}) if is_doc else ((saved.get('fast') or {}) if is_fast else saved)
        provider, base_url, same_place = _choice(data, own)
        key = _text_field(data, 'api_key', '密钥', 1000)
        if not key and same_place:
            key = _key(company, document=is_doc, fast=is_fast)
        if not key and (provider.key, base_url) == _place(saved):
            key = _key(company)
        if not key and provider.key != 'custom':
            raise ValidationError({'api_key': '请先填写密钥。'})
        try:
            return Response({'models': list_models(Config(provider, base_url, '', key))})
        except AIError as exc:
            raise ValidationError(exc.message + (f'（服务商返回：{exc.detail}）' if exc.detail else '')) from exc


class AITestView(PermissionMixin, APIView):
    read_roles = write_roles = ADMIN

    def post(self, request):
        return Response(test_connection(request.user))
