"""BOM 文件：工程师发来，先按页面同一套规则预览，没有问题点一下导入；有问题把标好红的表发回去。"""

import base64
from datetime import timedelta

from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.core.permissions import BOM_WRITERS, project_allowed

from ...models import Project
from .. import bom_material_import, field_notes
from ..bom import BOM_STATES
from . import which
from .items import offer, register
from .reports import Attachment

KEEP = timedelta(days=1)
BOM = 'bom'


def _projects(user):
    return [
        p
        for p in field_notes._visible_projects(user)
        if p.status in BOM_STATES and project_allowed(user, p, BOM_WRITERS)
    ]


def _match(words, projects):
    return field_notes._match_project(words, projects)[0]


def _change(line):
    name = f'{line.get("item_name") or line.get("name") or ""} {line.get("specification") or ""}'.strip()
    unit = f'（{line["assembly_unit"]}）' if line.get('assembly_unit') else ''
    if line['bom_action'] == 'create':
        return f'新增 {name}{unit} × {line["quantity"]}'
    if line['bom_action'] == 'replace':
        return f'换版 {line["replaces"]} → {name}{unit} × {line["quantity"]}'
    return f'改数量 {name}{unit}：{line["before_quantity"]} → {line["quantity"]}'


@which.handler(BOM, _projects, _match, '个项目')
def _read(user, message, project):
    from .papers import upload_of

    result = bom_material_import.preview(user, project, upload_of(message))
    label = f'{project.code} {project.name}'
    if not result['can_import']:
        errors = result['errors']
        lines = [f'第 {row["row"]} 行：{row["message"]}' if row.get('row') else row['message'] for row in errors[:8]]
        more = [f'……共 {len(errors)} 处'] if len(errors) > 8 else []
        reply = Attachment('\n'.join([f'{label} 的 BOM 还不能导入：', *lines, *more, '改好后重新发给我。']))
        marked = result.get('error_file')
        if marked:
            reply.filename, reply.content = marked['name'], base64.b64decode(marked['content'])
        return reply
    changes = [line for line in result['lines'] if line.get('bom_action') in {'create', 'update', 'replace'}]
    merged = sum(line.get('bom_action') == 'merged' for line in result['lines'])
    new = sum(bool(line.get('new_material')) for line in result['lines'])
    facts = [f'项目：{label}', f'共 {len(result["lines"])} 行，改动 {len(changes)} 行，新建物料 {new} 种']
    facts += [f'• {_change(line)}' for line in changes[:15]]
    facts += [f'另有 {len(changes) - 15} 行改动，要逐行核对请到系统里导入。'] if len(changes) > 15 else []
    facts += [f'注意：{merged} 行与前面的物料相同，数量已合并'] if merged else []
    facts += [
        f'注意：第 {row["row"]} 行可能已有相同物料，请核对'
        for row in (result.get('similar_hints') or [])[:5]
        if row.get('row')
    ]
    facts += ['注意：这不是系统模板，列是自动认出来的，请核对名称和数量'] if result.get('recognized') else []
    offer(
        user,
        'bom',
        f'bom:{message.pk}:{project.pk}',
        f'导入 BOM：{project.name}'[:120],
        '\n'.join(facts),
        buttons=[['ok', '导入', 1], ['no', '不导入', 2]],
        payload={'project': project.pk, 'token': result['token'], 'at': timezone.now().isoformat()},
        link=f'/projects/{project.pk}?tab=bom',
        again=True,
    )
    return 'BOM 读好了，请核对卡片，没有问题点“导入”。'


def _fresh(user, item):
    return timezone.now() - timezone.datetime.fromisoformat(item.payload['at']) < KEEP


@register(
    'bom', waiting=_fresh, visible=lambda user, item: any(p.pk == item.payload.get('project') for p in _projects(user))
)
def _bom(user, item, button, words, key):
    if button == 'no':
        return '好的，没有导入。'
    project = get_object_or_404(Project, pk=item.payload['project'])
    # 导入时按当时的数据整批重新校验；BOM 在这期间改过会被拒绝。
    result = bom_material_import.confirm(user, project, {'token': item.payload['token']}, max_age=KEEP.total_seconds())
    return f'已导入 {project.name} 的 BOM，共 {len(result["lines"])} 行。'
