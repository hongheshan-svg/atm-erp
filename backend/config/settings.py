"""Fresh-install Lean ERP. Configuration comes only from process environment."""

import os
from datetime import timedelta
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
DEBUG = os.environ.get('DEBUG', 'false').lower() == 'true'
APP_ENVIRONMENT = os.environ.get('APP_ENVIRONMENT', 'production')
if APP_ENVIRONMENT not in ('development', 'production'):
    raise ImproperlyConfigured('APP_ENVIRONMENT 必须为 development 或 production。')
TESTING = False
OTA_AGENT_TOKEN = os.environ.get('OTA_AGENT_TOKEN', '')
OTA_MODE = os.environ.get('OTA_MODE', 'host')
SECRET_KEY = os.environ.get('SECRET_KEY', '')
if len(SECRET_KEY) < 32:
    raise ImproperlyConfigured('SECRET_KEY 必须配置为至少 32 字符的随机密钥。')
ALLOWED_HOSTS = [v.strip() for v in os.environ.get('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',') if v.strip()]
INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    # 认证只走 JWT，没装 SessionMiddleware。这个 app 保留是因为 schema_guard 会把
    # 已有安装里的 django_session 表判为外来表而拒绝启动，移除它等于阻断升级。
    'django.contrib.sessions',
    'rest_framework',
    'corsheaders',
    'django_filters',
    'apps.core',
    'apps.accounts',
    'apps.business',
]
MIDDLEWARE = [
    # 最外层：所有响应（含其他中间件生成的）都回写 X-Request-ID，日志在整个请求内可取到编号。
    'apps.core.request_id.RequestIDMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]
ROOT_URLCONF = 'config.urls'
ASGI_APPLICATION = 'config.asgi.application'
WSGI_APPLICATION = 'config.wsgi.application'
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get('DB_NAME', 'atm_erp_lean'),
        'USER': os.environ.get('DB_USER', 'atm_erp_lean'),
        'PASSWORD': os.environ.get('DB_PASSWORD', ''),
        'HOST': os.environ.get('DB_HOST', 'postgres'),
        'PORT': os.environ.get('DB_PORT', '5432'),
        'CONN_MAX_AGE': 60,
        'OPTIONS': {'connect_timeout': 5},
    }
}
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': os.environ.get('REDIS_URL', 'redis://redis:6379/0'),
    }
}
AUTH_USER_MODEL = 'accounts.User'
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 12}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': ['apps.accounts.authentication.RevocableJWTAuthentication'],
    'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.IsAuthenticated'],
    'DEFAULT_PAGINATION_CLASS': 'apps.core.api.Pagination',
    'PAGE_SIZE': 20,
    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.UserRateThrottle',
    ],
    # 按真实开销分档：导出一次最多序列化两万行，最贵；导入要解析整张表格，但
    # 「传错→改文件→重传」是正常节奏，放宽一些；取字段表和下模板只返回列定义，
    # 不单独限，和其余接口一样走 user 兜底，防的是脚本失控而不是人工操作。
    'DEFAULT_THROTTLE_RATES': {
        'login': '10/min',
        'refresh': '30/min',  # 已验签且仍有效的账号，允许多标签页续期，不共享办公室出口的登录桶。
        'refresh_invalid': '10/min',  # 无效、停用或已撤销的 refresh 按来源 IP 防滥用。
        'password': '10/min',
        'export': '12/min',
        'import': '30/min',
        'user': '600/min',
    },
    'EXCEPTION_HANDLER': 'apps.core.api.exception_handler',
    'DEFAULT_RENDERER_CLASSES': ['rest_framework.renderers.JSONRenderer'],
}
if APP_ENVIRONMENT == 'development':
    # 本地联调和浏览器自动化测试以远超人工的速度连续请求，每账号每分钟 600 次的兜底上限会把用例限流成随机失败。
    # 开发环境放宽十倍（仍拦得住失控循环），与登录限流只在生产生效一致；发布部署默认 production，不受影响。
    REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['user'] = '6000/min'
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=15),
    'REFRESH_TOKEN_LIFETIME': timedelta(hours=12),
    'CHECK_REVOKE_TOKEN': True,
    'UPDATE_LAST_LOGIN': False,
}
REMEMBER_REFRESH_TOKEN_LIFETIME = timedelta(days=30)
CORS_ALLOWED_ORIGINS = [v.strip() for v in os.environ.get('CORS_ALLOWED_ORIGINS', '').split(',') if v.strip()]
CORS_EXPOSE_HEADERS = ['X-Request-ID']
LANGUAGE_CODE = 'zh-hans'
TIME_ZONE = 'Asia/Shanghai'
USE_I18N = True
USE_TZ = True
MEDIA_ROOT = Path(os.environ.get('MEDIA_ROOT', str(BASE_DIR / 'uploads')))
# 网页数据备份目录：容器内放在 lean_runtime 卷（与附件分开，不经网页直接访问）；本机开发放在仓库外层 backups/。
BACKUP_ROOT = Path(
    os.environ.get('BACKUP_ROOT')
    or (
        '/app/runtime/backups'
        if os.environ.get('OTA_MODE', 'host') == 'container'
        else str(BASE_DIR.parent / 'backups')
    )
)
# 岗位助手每天自动查等后台巡查，随 ASGI 进程启动；设为 0 可关闭。
# 收件目录的服务器文件夹；不设置时只能在网页上传。
INBOX_DROP_ROOT = os.environ.get('INBOX_DROP_ROOT', '')
BACKGROUND_TASKS = os.environ.get('BACKGROUND_TASKS', '1') != '0'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
DATA_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
# Django 默认只把请求异常发给 ADMINS 邮件，没配邮件就等于丢弃 traceback。
# 容器里 supervisord 收集 stderr，写到这里 docker logs 就能看到，不引入外部依赖。
# 每行带请求编号与已登录用户 ID（请求外或未登录为 -），员工报出的错误编号可直接 grep。
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {'request': {'()': 'apps.core.request_id.RequestContextFilter'}},
    'formatters': {
        'plain': {
            'format': '[{asctime}] {levelname} {name} request_id={request_id} user_id={user_id}: {message}',
            'style': '{',
        }
    },
    'handlers': {'stderr': {'class': 'logging.StreamHandler', 'formatter': 'plain', 'filters': ['request']}},
    'loggers': {
        'django': {'handlers': ['stderr'], 'level': 'INFO', 'propagate': False},
        'django.request': {'handlers': ['stderr'], 'level': 'ERROR', 'propagate': False},
        'apps': {'handlers': ['stderr'], 'level': 'INFO', 'propagate': False},
    },
}
