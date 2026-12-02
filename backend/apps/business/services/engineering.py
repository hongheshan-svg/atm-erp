"""工程协同：采购单图纸打包下载、从历史项目克隆 BOM。"""

import io
import re
import zipfile
from decimal import Decimal

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound, ValidationError

from apps.core.api import Conflict
from apps.core.permissions import BOM_WRITERS, ENGINEERS, MANAGERS, PURCHASERS, require_project, require_role

from ..models import BOMLine, Document, Project
from .bom import BOM_STATES, revision
from .common import ZERO, audit, fields, identity, number, project_action, save, state, text

BUNDLE_READERS = PURCHASERS | ENGINEERS | MANAGERS
MAX_BUNDLE_FILES = 300
MAX_BUNDLE_BYTES = 300 * 1024 * 1024
UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def safe_part(value):
    return UNSAFE.sub('_', str(value or '')).strip(' ._') or ''


def drawing_bundle(user, purchase):
    """采购单全部明细物料的最新图纸打包（每个物料优先取「图纸」分类，没有时取其他技术资料）。"""
    require_role(user, BUNDLE_READERS)
    require_project(user, purchase.project, BUNDLE_READERS)
    items = {}
    for line in purchase.lines.select_related('item').order_by('pk'):
        items.setdefault(line.item_id, line.item)
    if not items:
        raise ValidationError('采购单没有明细，无法打包图纸。')
    documents = {}
    for document in Document.objects.filter(item_id__in=list(items)).order_by('-created_at', '-pk'):
        current = documents.get(document.item_id)
        if current is None or (current.category != 'drawing' and document.category == 'drawing'):
            documents[document.item_id] = document
    if not documents:
        raise NotFound('本采购单的物料尚未上传图纸，请先在「基础资料 · 物料」里为物料上传图纸。')
    if len(documents) > MAX_BUNDLE_FILES:
        raise ValidationError(f'图纸超过 {MAX_BUNDLE_FILES} 份，请拆分采购单后再下载。')
    buffer = io.BytesIO()
    total = 0
    missing = []
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        used = set()
        for item_id, item in items.items():
            document = documents.get(item_id)
            if document is None:
                missing.append(f'{item.code} {item.name}')
                continue
            total += document.size
            if total > MAX_BUNDLE_BYTES:
                raise ValidationError('图纸总大小超过 300 MB，请拆分采购单后再下载。')
            try:
                with document.file.open('rb') as handle:
                    content = handle.read()
            except (OSError, ValueError):
                missing.append(f'{item.code} {item.name}（文件不可用）')
                continue
            parts = [safe_part(item.code), safe_part(item.drawing_number), safe_part(item.drawing_revision)]
            name = '_'.join(part for part in parts if part) + '_' + (safe_part(document.original_name) or 'file')
            base, index = name, 2
            while name in used:
                name = f'{index}_{base}'
                index += 1
            used.add(name)
            archive.writestr(name, content)
        if missing:
            archive.writestr('缺少图纸的物料.txt', '\n'.join(missing).encode('utf-8'))
    audit(user, 'purchase.drawing_bundle', purchase, files=len(used), missing=len(missing))
    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    filename = f'{safe_part(purchase.code) or "purchase"}-drawings.zip'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def clone_bom(actor, key, project_id, data):
    """从可见的历史项目按倍数复制 BOM：同物料同单元的行合并累加，其余新增；每行留修订审计。"""

    def execute(user, project):
        fields(data, {'source_project', 'multiplier', 'unit_prefix', 'skip_inactive', 'reason', 'expected_revision'})
        state(project, BOM_STATES)
        if project.is_stock_pool:
            raise Conflict('公共备库项目不维护 BOM。')
        source_id = identity(data.get('source_project'), 'source_project')
        if source_id == project.pk:
            raise ValidationError({'source_project': '不能从本项目克隆 BOM。'})
        source = get_object_or_404(Project.objects, pk=source_id)
        require_project(user, source)
        expected = data.get('expected_revision')
        if expected is not None and expected != revision(project):
            raise Conflict('BOM 已改变，请刷新后重新克隆。')
        multiplier = number(data.get('multiplier', '1'), 'multiplier', 3, positive=True)
        if multiplier > Decimal('1000'):
            raise ValidationError({'multiplier': '倍数不能超过 1000。'})
        prefix = text(data, 'unit_prefix', default='', maximum=40)
        skip_inactive = data.get('skip_inactive', True)
        if not isinstance(skip_inactive, bool):
            raise ValidationError({'skip_inactive': '必须为布尔值。'})
        reason = text(data, 'reason', default='') or f'从项目 {source.code} 克隆 BOM'
        source_lines = list(BOMLine.objects.filter(project=source).select_related('item').order_by('pk'))
        if not source_lines:
            raise Conflict(f'项目 {source.code} 没有 BOM 明细可克隆。')
        existing = {(line.item_id, line.assembly_unit): line for line in BOMLine.objects.filter(project=project)}
        created = merged = skipped = 0
        for line in source_lines:
            if skip_inactive and not line.item.is_active:
                skipped += 1
                continue
            unit = (f'{prefix}{line.assembly_unit}' if prefix else line.assembly_unit)[:100]
            qty = (line.quantity * multiplier).quantize(Decimal('0.001'))
            if qty <= ZERO:
                skipped += 1
                continue
            target = existing.get((line.item_id, unit))
            before = None
            if target is None:
                target = BOMLine(project=project, item=line.item, quantity=qty, assembly_unit=unit, change_note=reason)
                existing[(line.item_id, unit)] = target
                created += 1
            else:
                before = str(target.quantity)
                target.quantity += qty
                merged += 1
            save(target, user)
            audit(
                user,
                'bom.revise',
                target,
                before=before,
                after=str(target.quantity),
                before_unit=unit if before is not None else None,
                after_unit=unit,
                reason=reason,
            )
        if not created and not merged:
            raise Conflict('源项目 BOM 的物料均已停用，没有可克隆的行。')
        audit(
            user,
            'bom.clone',
            project,
            source=source.pk,
            multiplier=str(multiplier),
            created=created,
            merged=merged,
            skipped=skipped,
            reason=reason,
        )
        return {
            'id': project.pk,
            'created': created,
            'merged': merged,
            'skipped': skipped,
            'revision': revision(project),
        }

    return project_action(actor, key, 'bom.clone', project_id, data, BOM_WRITERS, execute)
