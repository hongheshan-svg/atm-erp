"""生成前端用的接口字段表：每个用序列化器描述的列表接口返回哪些字段。

只收录 ViewSet 的标准 list 动作——它们的响应由序列化器定义，描述准确；自定义动作和直接返回字典的
接口不收录，免得生成错误的字段。前端测试用这份表核对各模块的列名，后端改名或删字段时立刻失败。

    python scripts/ci/api_fields.py            # 重新生成 frontend/src/api/fields.json
    python scripts/ci/api_fields.py --check    # 核对已提交的文件是否最新（checks 阶段）

依赖开发工具 drf-spectacular（requirements-dev.txt，其中运行时依赖按 constraints.txt 固定），生产运行时不安装。
"""

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'frontend' / 'src' / 'api' / 'fields.json'


def list_endpoints_only(endpoints, **kwargs):
    kept = []
    for path, path_regex, method, callback in endpoints:
        actions = getattr(callback, 'actions', None) or {}
        if method == 'GET' and actions.get('get') == 'list':
            kept.append((path, path_regex, method, callback))
    return kept


def build():
    sys.path[:0] = [str(ROOT / 'backend'), str(ROOT)]
    os.environ['DJANGO_SETTINGS_MODULE'] = 'config.schema_settings'
    import django

    django.setup()
    from django.conf import settings
    from drf_spectacular.generators import SchemaGenerator

    settings.SPECTACULAR_SETTINGS['PREPROCESSING_HOOKS'] = ['scripts.ci.api_fields.list_endpoints_only']
    schema = SchemaGenerator().get_schema(request=None, public=True)
    components = schema.get('components', {}).get('schemas', {})

    def resolve(node):
        while isinstance(node, dict) and '$ref' in node:
            node = components[node['$ref'].rsplit('/', 1)[1]]
        return node

    result = {}
    for path, operations in sorted(schema['paths'].items()):
        body = resolve(
            operations['get']['responses'].get('200', {}).get('content', {}).get('application/json', {}).get('schema')
        )
        if body and 'results' in body.get('properties', {}):
            body = resolve(body['properties']['results'])
        if body and body.get('type') == 'array':
            body = resolve(body.get('items'))
        properties = (body or {}).get('properties')
        if properties:
            result[path.removeprefix('/api')] = sorted(properties)
    return json.dumps(result, ensure_ascii=False, indent=1) + '\n'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    content = build()
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text(encoding='utf-8') != content:
            sys.exit(
                'frontend/src/api/fields.json 与后端序列化器不一致：运行 python scripts/ci/api_fields.py 重新生成并提交。'
            )
        return
    OUTPUT.write_text(content, encoding='utf-8')
    print(f'wrote {OUTPUT.relative_to(ROOT)} ({len(json.loads(content))} endpoints)')


if __name__ == '__main__':
    main()
