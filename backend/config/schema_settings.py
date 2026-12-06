"""只用于生成接口描述（OpenAPI）的设置：在测试设置上加载 drf-spectacular，生产运行时不安装也不加载它。"""

from .test_settings import *  # noqa: F403

INSTALLED_APPS = [*INSTALLED_APPS, 'drf_spectacular']  # noqa: F405
REST_FRAMEWORK = {**REST_FRAMEWORK, 'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema'}  # noqa: F405
SPECTACULAR_SETTINGS = {
    'TITLE': 'ATM ERP API',
    'VERSION': '',
    'SERVE_INCLUDE_SCHEMA': False,
    'COMPONENT_SPLIT_REQUEST': True,
    'SCHEMA_PATH_PREFIX': r'/api/',
    'DISABLE_ERRORS_AND_WARNINGS': False,
}
