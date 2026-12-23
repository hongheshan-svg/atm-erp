"""Atomic BOM import with server-resolved material identities and deferred numbering."""

import csv
import hashlib
import io
import uuid
from datetime import date, datetime
from decimal import Decimal

from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models.functions import Lower
from rest_framework.exceptions import ValidationError

from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import BOM_WRITERS, require_project

from ..models import BOMLine, Item
from . import bom, bom_import, layouts, masterdata
from .common import audit, project_action
from .import_feedback import feedback
from .import_guides import BOM_COLUMNS, guide

MATERIAL_FIELDS = (
    'name',
    'specification',
    'drawing_number',
    'drawing_revision',
    'product_category',
    'brand',
    'part_type',
    'unit',
)
HEADERS = [label for label, _ in BOM_COLUMNS]
# 末尾的「备注」「购买链接」「替换原编码」依次是 v1.8.89、v1.8.47、v1.8.44 加的；缺这些列的旧模板照常接受，按空处理。
PREVIOUS_HEADERS = [HEADERS[:-1], HEADERS[:-2], HEADERS[:-3]]
LINK_COLUMN = HEADERS.index('购买链接')
REMARK_COLUMN = HEADERS.index('备注')
REMARK_MAX = 500
SALT = 'lean-bom-material-import-v1'
BRAND_BACKFILLED = '沿用已有物料，补填品牌'
CREATED = {'自动新建物料', '按填写编码新建物料', '升版新建物料'}
MODEL_REUSED = '按型号复用已有物料'
UPGRADED = '升版新建物料'
REVISION_REUSED = '复用已有新版物料'
FIELD_LABELS = {key: label for label, key in BOM_COLUMNS}
# 品牌栏写的是购买渠道而不是厂家时，规格多为通用尺寸（M6、Φ6*18），同规格可能是垫片也可能是螺母，
# 不能凭「规格、品牌、单位相同」就认定是同一物料。
CHANNEL_BRANDS = {
    masterdata.comparison_key(name)
    for name in (
        '淘宝', '天猫', '京东', '拼多多', '1688', '阿里', '阿里巴巴', '闲鱼', '咸鱼', '网购', '网上', '电商',
        '外购', '市购', '市场', '五金店', '现货', '国产', '通用', '杂牌', '无', '无品牌', '其他', '其它', '不限',
    )
}  # fmt: skip


def differences(item, data):
    """文件填写的物料资料与系统现有资料不同的字段；文件留空的不算，比较忽略大小写、首尾及连续空白。"""
    return [
        field
        for field, value in data.items()
        if value and masterdata.normalized(getattr(item, field)).casefold() != masterdata.normalized(value).casefold()
    ]


def kept(item, fields):
    """提示以系统资料为准：逐项列出系统现值，核对的人不用再去查主数据。"""
    # 系统里本来就空着的资料（未分类、未填图号）没有可核对的内容，不提示。
    fields = [field for field in fields if getattr(item, field)]
    if not fields:
        return ''
    labels = dict(Item.ProductCategory.choices) | dict(Item.PartType.choices)
    values = '、'.join(
        f'{FIELD_LABELS[field]}「{labels.get(getattr(item, field), getattr(item, field)) or "空"}」' for field in fields
    )
    return f'本行所填与系统资料不同，已按系统为准：{values}。'


def row_data(row):
    from .transfers import ENUMS

    data = {field: str(value or '').strip() for field, value in zip(MATERIAL_FIELDS, row[7:15], strict=True)}
    for field in ('product_category', 'part_type'):
        data[field] = ENUMS[field].get(data[field], data[field])
    return data


def drawing_owner(data):
    """图号、版本与本行相同的现有物料（含已停用，与建料时的图号判重同一口径）；没填图号或没有返回 None。"""
    if not data['drawing_number']:
        return None
    return (
        Item.objects.annotate(drawing_key=Lower('drawing_number'), revision_key=Lower('drawing_revision'))
        .filter(drawing_key=data['drawing_number'].lower(), revision_key=data['drawing_revision'].lower())
        .first()
    )


def drawing_label(item):
    revision = f' {item.drawing_revision}版' if item.drawing_revision else ''
    return f'图号 {item.drawing_number}{revision}'


def same_name(item, data):
    return masterdata.comparison_key(item.name) == masterdata.comparison_key(data['name'])


def choose(items, data):
    """从相同物料里选定一个：名称一致的优先，其次最早建的；返回（物料，有多个时的提示）。全部停用则拦下。"""
    active = sorted((item for item in items if item.is_active), key=lambda item: (not same_name(item, data), item.pk))
    if not active:
        raise ValidationError(
            f'相同物料 {"、".join(item.code for item in items[:10])} 已停用，请先核对主数据，不能自动重复建码。'
        )
    if len(active) == 1:
        return active[0], ''
    codes = '、'.join(item.code for item in active[:10])
    return (
        active[0],
        f'系统中有 {len(active)} 个相同物料（{codes}），已使用 {active[0].code}；要用其他编码请在物料编码列填写。',
    )


def by_drawing(data, code):
    """一个图号版本只对应一个物料：名称一致就按系统编码沿用并写明；名称不同多半是图号填错，拦下并写出系统编码。"""
    owner = drawing_owner(data)
    if owner is None:
        return None
    label = drawing_label(owner)
    if not owner.is_active:
        raise ValidationError(
            f'{label}已是物料 {owner.code}「{owner.name}」，该物料已停用；请先核对主数据，不能重复建码。'
        )
    if data['name'] and not same_name(owner, data):
        fix = f'把编码改成 {owner.code}' if code else f'在物料编码列填写 {owner.code}'
        raise ValidationError(
            f'{label}已是物料 {owner.code}「{owner.name}」，与本行物料名称「{data["name"]}」不同；请核对图号，或{fix}。'
        )
    start = f'表中编码 {code} 系统里没有；' if code else ''
    note = f'{start}同图号同版本的物料是 {owner.code}，已按系统编码使用。'
    extra = kept(owner, [field for field in differences(owner, data) if field != 'name'])
    return owner, '按图号使用已有物料', f'{note}{extra}'


def lock_existing(records):
    """按主键顺序先锁住这批文件可能沿用或补填品牌的现有物料。

    逐行补填品牌会按文件行序加锁，随后保存 BOM 又按主键顺序锁物料；
    与其他按主键加锁的单据交错时会形成死锁，所以在逐行处理前一次锁齐。
    """
    codes, ids = {row[0].strip() for row in records} - {''}, set()
    known = set(Item.objects.filter(code__in=codes, is_active=True).values_list('code', flat=True))
    for row in records:
        if not any(row) or row[0].strip() in known:
            continue
        # 编码留空或系统里没有的行，会按图号、完整资料或型号沿用已有物料，并可能补填品牌和链接。
        data = row_data(row)
        owner = drawing_owner(data)
        if owner is not None:
            ids.add(owner.pk)
        ids.update(item.pk for item in masterdata.duplicates(data))
        if data['brand']:
            ids.update(item.pk for item in masterdata.duplicates({**data, 'brand': ''}))
        ids.update(item.pk for item in masterdata.suspected_duplicates(data, limit=None))
    ids.update(Item.objects.filter(code__in=codes).values_list('pk', flat=True))
    list(Item.objects.select_for_update().filter(pk__in=ids).order_by('pk').only('pk'))


def link_text(row):
    # 确认时的记录来自预览凭据；升级前生成的凭据没有链接列。
    return str(row[LINK_COLUMN] or '').strip() if len(row) > LINK_COLUMN else ''


def remark_text(row):
    return str(row[REMARK_COLUMN] or '').strip() if len(row) > REMARK_COLUMN else ''


def plan_remarks(project, records, lines):
    """给预览行标出要保存的备注，返回（{行号: 提示}，错误）；留空和没变化的行不动原备注。

    备注与 BOM 修订分开：只改备注的行仍是「不变」，不要求变更说明。同料同单元的多行合并时，备注依次拼接。
    """
    texts = {}
    for line in lines:
        value = line['remark'] = remark_text(records[line['row'] - 2])
        owned = texts.setdefault(line.get('merged_into', line['row']), [])
        if value and value not in owned:
            owned.append(value)
    current = {
        (item, unit): remark
        for item, unit, remark in BOMLine.objects.filter(project=project).values_list(
            'item_id', 'assembly_unit', 'remark'
        )
    }
    hints, errors = {}, []
    for line in lines:
        value = '；'.join(texts.get(line['row'], []))
        before = current.get((line['item'], line['assembly_unit']), '')
        if line['bom_action'] == 'merged' or not value or value == before:
            continue
        if len(value) > REMARK_MAX:
            errors.append({'row': line['row'], 'message': f'备注（含合并行）不能超过 {REMARK_MAX} 字符。'})
            continue
        line['save_remark'] = value
        if before:
            hints[line['row']] = f'备注由「{before}」改为「{value}」。'
        elif line['bom_action'] == 'unchanged':
            hints[line['row']] = '已补填备注。'
    return hints, errors


def save_remarks(user, project, lines):
    """BOM 保存后写备注；与页面改备注一致，只更新这一列并留审计。"""
    for row in lines:
        value = row.get('save_remark')
        if not value:
            continue
        line = BOMLine.objects.get(project=project, item_id=row['item'], assembly_unit=row['assembly_unit'])
        BOMLine.objects.filter(pk=line.pk).update(remark=value)
        audit(user, 'bom.remark', line, before=line.remark, after=value)


def apply_link(actor, item, row, new):
    """文件里的购买链接：物料原来没有链接就按文件保存，已有不同链接不覆盖。

    链接只是辅助资料，填错不挡住这一行的 BOM 用量：不保存链接并在预览提示。
    返回（物料，提示，是否给已有物料补填了链接）。
    """
    value = link_text(row)
    if not value:
        return item, '', False
    try:
        link = masterdata.purchase_link(value)
    except ValidationError:
        reason = (
            f'超过{masterdata.LINK_MAX}字符'
            if masterdata.LINK.search(value)
            else '不是以 http:// 或 https:// 开头的网址'
        )
        return item, f'购买链接{reason}，未保存；本行其余内容照常导入。', False
    if item.purchase_url == link:
        return item, '', False
    if item.purchase_url:
        return item, '购买链接与系统不同，已按系统为准；要换链接请到基础资料修改物料。', False
    item = masterdata.fill_purchase_link(actor, item, link)
    return item, '' if new else '已补填购买链接。', not new


def material(actor, row, created=None):
    """解析一行对应的物料，返回（物料，处理方式，需核对的提示）；created 为本文件前面各行新建的 {物料主键: 行号}。"""
    created = created or {}
    data = row_data(row)
    code = row[0].strip()
    if code:
        item = Item.objects.filter(code=code, is_active=True).first()
        if item:
            changed = differences(item, data)
            # 规格或图号明确不同，多半是编码填错了物料，仍然拦下；名称、品牌、单位、类别的写法差异
            # （拉手/把手、festo/费斯托、PCS/件）只提示，按系统资料使用，不覆盖主数据。
            wrong = [
                field
                for field in ('specification', 'drawing_number', 'drawing_revision')
                if field in changed
                and getattr(item, field)
                and masterdata.comparison_key(getattr(item, field)) != masterdata.comparison_key(data[field])
            ]
            if wrong:
                raise ValidationError(
                    f'编码 {code} 在系统中是「{item.name} {item.specification}」，与本行填写的'
                    f'{"、".join(FIELD_LABELS[field] for field in wrong)}不同，请核对编码是否填错。'
                    '确认是同一物料：清空本行物料名称到单位各列，只留编码；不是同一物料：改正编码，'
                    '或清空编码按新物料导入。导入不会覆盖物料主数据，只会补填原来为空的品牌。'
                )
            # 品牌原来为空时按文件补填（导出可回导模板、补品牌列再导回）；已有品牌和其他资料仍不覆盖。
            if 'brand' in changed and not masterdata.normalized(item.brand):
                changed.remove('brand')
                masterdata.masterdata(actor, str(uuid.uuid4()), Item, {'brand': data['brand']}, item.pk)
                item = Item.objects.get(pk=item.pk)
                return item, BRAND_BACKFILLED, kept(item, changed)
            return item, '使用已有编码', kept(item, changed)
        if Item.all_objects.filter(code=code).exists():
            raise ValidationError('填写的物料编码已停用或已删除，请先核对主数据，不能重复占用该编码。')
        found = by_drawing(data, code)
        if found:
            return found
    required = ('name', 'specification', 'unit') + (() if code else ('product_category',))
    errors = {field: '新增物料时必填。' for field in required if not data[field]}
    if data['product_category'] and data['product_category'] not in Item.ProductCategory.values:
        errors['product_category'] = '请按填写说明选择，例如“无图·标准件”（21）、“有图·机加”（11）、“有图·钣金”（12）。'
    if data['product_category'].startswith('1') and not data['drawing_number']:
        errors['drawing_number'] = '有图产品必须填写图号。'
    if data['part_type'] not in ('', *Item.PartType.values):
        errors['part_type'] = '请填写标准件或非标件，未分类可留空；机加、钣金属于产品编码类别。'
    if errors:
        raise ValidationError(errors)
    # 同一物料用在多个项目是正常情况：已有相同物料时直接沿用，不要求先到基础资料核对或填写独立建码原因。
    prefix = f'表中编码 {code} 系统里没有，' if code else ''
    matches = masterdata.duplicates(data)
    if matches:
        match, several = choose(matches, data)
        used = f'相同物料是 {match.code}，已按系统编码使用。' if code and match.pk not in created else ''
        return match, '复用相同物料', several or (prefix + used if used else '')
    if data['brand']:
        # 原始 BOM 表补上品牌、编码仍留空再导入：除品牌外完全相同、原来没有品牌的物料就是同一物料，
        # 补填品牌后复用，不另建一批重复物料（否则 BOM 会多出新行，需求量翻倍）。
        unbranded = masterdata.duplicates({**data, 'brand': ''})
        if unbranded:
            match, several = choose(unbranded, data)
            masterdata.masterdata(actor, str(uuid.uuid4()), Item, {'brand': data['brand']}, match.pk)
            return Item.objects.get(pk=match.pk), BRAND_BACKFILLED, several
    if not code:
        found = by_drawing(data, code)
        if found:
            return found
    # 型号、品牌、单位相同的已有物料（含本文件前面刚建的）就是同一物料的另一种写法：直接复用并在预览里
    # 标明差异。品牌栏是购买渠道时同规格可能是不同零件，名称也相同才复用，否则另建物料并提示。
    similar = masterdata.suspected_duplicates(data, limit=None)
    channel = masterdata.comparison_key(data['brand']) in CHANNEL_BRANDS
    same = [item for item in similar if not channel or same_name(item, data)]
    if same:
        match, several = choose(same, data)
        changed = differences(match, data)
        if match.pk in created:
            # 预览时本文件新建的物料编号尚未生成（预览整体回滚），提示里只能指行号。
            source = f'第 {created[match.pk]} 行'
            labels = '、'.join(FIELD_LABELS[field] for field in changed)
            hint = f'与{source}规格、品牌、单位相同，按同一物料处理'
            return match, MODEL_REUSED, hint + (f'；{labels}以{source}为准。' if labels else '。')
        used = f'{prefix}规格、品牌、单位相同的物料是 {match.code}，已按系统编码使用。' if code else ''
        return match, MODEL_REUSED, (several or used) + kept(match, changed)
    hint = ''
    if code:
        data['code'] = code
    if similar:
        other = similar[0]
        source = f'第 {created[other.pk]} 行' if other.pk in created else f'物料 {other.code}'
        hint = (
            f'规格、品牌、单位与{source}「{other.name}」相同但名称不同，品牌「{data["brand"]}」是购买渠道，已按不同物料新建；'
            '如果是同一物料，请把名称改成一致后重新预览。'
        )
        data['duplicate_reason'] = 'BOM 导入：品牌栏为购买渠道，同规格但名称不同，按不同物料建码'
    result = masterdata.masterdata(actor, str(uuid.uuid4()), Item, data)
    return Item.objects.get(pk=result['id']), '按填写编码新建物料' if code else '自动新建物料', hint


def revision_material(actor, row):
    """换版行编码留空、原物料有图号时按升版处理：只需填写新的图档版本，其余资料沿用原物料（名称、规格可改）。

    与 BOM「升版」同一规则：同图号新版本的在用物料已存在就复用，否则复制原物料资料新建；
    原物料没有图号（换型号）或本行写了别的图号时，按普通新增物料解析。
    """
    from .revisions import new_revision

    replaces = row[15].strip()
    if not replaces or row[0].strip():
        return None
    old = Item.objects.filter(code=replaces).first()
    data = row_data(row)
    if old is None or not old.drawing_number or data['drawing_number'] not in ('', old.drawing_number):
        return None
    if not data['drawing_revision']:
        raise ValidationError({'drawing_revision': '同图号升版请填写新的图档版本，或在物料编码列填写新版物料编码。'})
    fields = {'drawing_revision': data['drawing_revision']}
    fields.update({field: data[field] for field in ('name', 'specification') if data[field]})
    item, created = new_revision(actor, str(uuid.uuid4()), old, fields)
    return item, UPGRADED if created else REVISION_REUSED, ''


def resolve(actor, project, records, expected, *, collect_errors=False):
    if bom.revision(project) != expected:
        raise Conflict('BOM 已变化，请重新上传预览。')
    CodeRule.objects.select_for_update().get(key='item')
    lock_existing(records)
    output, actions, errors = [], [], []
    new_ids = {}
    for index, row in enumerate(records, 2):
        if not any(row):
            output.append([''] * 8)
            continue
        try:
            with transaction.atomic():
                item, action, hint = revision_material(actor, row) or material(actor, row, new_ids)
                item, link_hint, linked = apply_link(actor, item, row, action in CREATED)
        except ValidationError as exc:
            errors.append({'row': index, 'message': bom_import.message(exc.detail)})
            # Preserve source row numbers when validating the remaining BOM lines.
            output.append([''] * 8)
            continue
        if action in CREATED:
            new_ids[item.pk] = index
        output.append([item.code, *row[1:7], row[15]])
        hint = ' '.join(text for text in (hint, link_hint) if text)
        actions.append((index, action, item.pk in new_ids, hint, linked))
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(bom_import.REVISION_HEADERS)
    writer.writerows(output)
    result = bom_import.preview(project, SimpleUploadedFile('bom.csv', stream.getvalue().encode()))
    remark_hints, remark_errors = plan_remarks(project, records, result['lines'])
    result['errors'] += remark_errors
    if errors and not actions:
        result['errors'] = []  # Material errors already explain why there are no valid lines.
    if (
        errors
        or remark_hints
        or remark_errors
        or any(action == BRAND_BACKFILLED or linked for _, action, _, _, linked in actions)
    ):
        # 有物料问题时，「其余行与当前 BOM 一致」不是失败原因，不再另行提示；
        # 只补填品牌、购买链接或备注、BOM 用量不变时，这次导入照样有内容要保存。
        result['errors'] = [error for error in result['errors'] if not error.get('unchanged')]
    result['errors'] = sorted([*errors, *result['errors']], key=lambda error: error.get('row', 0))
    result['can_import'] = bool(result['lines']) and not result['errors']
    if not result['can_import'] and not collect_errors:
        raise ValidationError([f'第{error["row"]}行：{error["message"]}' for error in result['errors']])
    by_row = {index: (action, new, hint) for index, action, new, hint, _ in actions}
    for line in result['lines']:
        line['material_action'], line['new_material'], hint = by_row[line['row']]
        line['material_hint'] = ' '.join(text for text in (hint, remark_hints.get(line['row'], '')) if text)
    result['summary']['new_materials'] = len(new_ids)
    if collect_errors:
        resolved = {line['row']: line for line in result['lines']}
        issues = {error['row']: error['message'] for error in result['errors'] if 'row' in error}
        result['lines'] = [
            {
                **dict(zip((key for _, key in BOM_COLUMNS), row, strict=True)),
                'row': index,
                'item_code': row[0],
                'item_name': row[7],
                'material_action': '需修改',
                **resolved.get(index, {}),
                'validation_error': issues.get(index, ''),
            }
            for index, row in enumerate(records, 2)
            if any(row)
        ]
    return result


def recognise(actor, upload, mapping, original):
    """设计软件导出的明细、供应商清单等：先认列，再按系统模板的列顺序排好。"""
    fields = guide('bom', BOM_COLUMNS)['columns']
    return layouts.adapt(actor, 'bom', '物料清单（BOM）', fields, upload, mapping=mapping, original=original)


def read(actor, upload, mapping):
    """返回 (表头, 行, 认列结果)；系统模板的认列结果为 None。"""
    if mapping:
        adapted = recognise(actor, upload, mapping, None)
        return HEADERS, adapted.padded([key for _, key in BOM_COLUMNS]), adapted
    try:
        return (*_read_template(upload), None)
    except bom_import.UnknownFormat as exc:
        adapted = recognise(actor, upload, None, exc)
        return HEADERS, adapted.padded([key for _, key in BOM_COLUMNS]), adapted


def _read_template(upload):
    return bom_import.read_file(
        upload,
        HEADERS,
        [
            *PREVIOUS_HEADERS,
            bom_import.HEADERS,
            bom_import.PREVIOUS_HEADERS,
            bom_import.LEGACY_HEADERS,
            bom_import.LEGACY_HEADERS[:3],
        ],
        return_headers=True,
    )


def preview(actor, project, upload, *, mapping=None):
    require_project(actor, project, BOM_WRITERS)
    headers, records, adapted = read(actor, upload, mapping)
    if len(records) > 1000:
        raise ValidationError({'file': '一次最多导入 1000 行。'})
    if headers in PREVIOUS_HEADERS:
        # 旧模板补上缺少的末尾列；带问题标注的回传文件也换成新表头。
        missing = len(HEADERS) - len(headers)
        headers, records = HEADERS, [[*row, *[''] * missing] for row in records]
    if headers != HEADERS:
        upload.seek(0)
        result = bom_import.preview(project, upload)
        keys = (
            ['item_code', 'assembly_unit', 'quantity', 'change_note', 'required_date', 'application_date', 'applicant']
            if headers in (bom_import.HEADERS, bom_import.PREVIOUS_HEADERS)
            else ['item_code', 'quantity', 'change_note', 'assembly_unit']
        )
        columns = list(zip(headers, keys[: len(headers)], strict=True))
        resolved = {line['row']: line for line in result['lines']}
        result['lines'] = [
            {**dict(zip(keys[: len(row)], row, strict=True)), 'row': index, **resolved.get(index, {})}
            for index, row in enumerate(records, 2)
            if any(value not in (None, '') for value in row)
        ]
        return feedback(result, headers, records, columns, 'BOM')
    records = [
        [
            value.date().isoformat()
            if isinstance(value, datetime)
            else value.isoformat()
            if isinstance(value, date)
            else str(value).strip()
            if value is not None
            else ''
            for value in row
        ]
        for row in records
    ]
    expected = bom.revision(project)
    # 预览在回滚的保存点里实际走一遍确认时的解析（锁项目、物料编号规则和已有物料，按需建物料并写审计后整体撤销），
    # 预览与确认因此是同一套校验，且「预览不占用编号」。代价是预览期间同样持有这些锁：全公司新建物料
    # 和本项目的写入要等预览结束。改成只读校验需要把 material/masterdata 的建码与查重另写一套，暂不改。
    try:
        with transaction.atomic():
            result = project_action(
                actor,
                str(uuid.uuid4()),
                'bom.import.preview',
                project.pk,
                {},
                BOM_WRITERS,
                lambda user, locked: resolve(user, locked, records, expected, collect_errors=True),
            )
            transaction.set_rollback(True)
    except ValidationError as exc:
        return {
            'can_import': False,
            'lines': [],
            'errors': [{'message': bom_import.message(exc.detail)}],
            'expected_revision': expected,
            'recognized': adapted.info if adapted else None,
        }
    # 放在回滚之后：这时库里只有原有物料，本次试建的不会被当成“已有”。
    from . import material_match

    result['similar_hints'] = material_match.hints(
        (line['row'], row_data(records[line['row'] - 2])) for line in result['lines'] if line.get('new_material')
    )
    result['recognized'] = adapted.info if adapted else None
    result['note'] = (
        '预览不占用编号；自编编号原样保留，留空才在确认时自动生成。型号不会自动补全或改写。物料与BOM整批保存；完全相同或型号、品牌、单位相同的物料直接复用，同物料同单元的重复行合并数量；任一行失败全部撤销。'
    )
    for line in result['lines']:
        if line.get('new_material'):
            line['item_code'] = records[line['row'] - 2][0] or '确认时自动生成'
            line.pop('item', None)
    if result['can_import']:
        result['token'] = signing.dumps(
            {
                'actor': actor.pk,
                'project': project.pk,
                'revision': expected,
                'records': records,
                'layout': adapted.layout if adapted else None,
            },
            salt=SALT,
            compress=True,
        )
    return feedback(
        result,
        headers,
        records,
        [(label, {'code': 'item_code', 'name': 'item_name'}.get(key, key)) for label, key in BOM_COLUMNS],
        'BOM',
    )


def replace_row(user, project, row):
    """导入确认里的换版行：锁定原 BOM 行后与「替换物料」走同一换版逻辑。"""
    from django.shortcuts import get_object_or_404

    from ..models import BOMLine
    from .revisions import change_revision

    line = get_object_or_404(
        BOMLine.objects.select_for_update(of=('self',)).select_related('item'), pk=row['replaces_line'], project=project
    )
    item = Item.objects.get(pk=row['item'])
    details = {field: row[field] for field in ('required_date', 'application_date', 'applicant') if field in row}
    change, converted = change_revision(
        user, project, line, item, Decimal(row['quantity']), row['change_note'], details, operation='import'
    )
    return {'change': change.pk, 'row': row['row'], 'line': change.new_line_id, 'converted': converted}


def confirm(actor, project, data, *, max_age=1800):
    if not isinstance(data, dict) or set(data) != {'token'} or not isinstance(data['token'], str):
        raise ValidationError('请提交预览确认凭据。')
    try:
        payload = signing.loads(data['token'], salt=SALT, max_age=max_age)
    except signing.BadSignature as exc:
        raise ValidationError('预览已过期或无效，请重新上传。') from exc
    if payload['actor'] != actor.pk or payload['project'] != project.pk:
        raise ValidationError('此预览不属于当前用户或项目。')

    def execute(user, locked):
        result = resolve(user, locked, payload['records'], payload['revision'])
        fields = ('item', 'quantity', 'assembly_unit', 'change_note', 'required_date', 'application_date', 'applicant')
        # 与当前 BOM 完全一致的行不提交，不要求变更说明，也不写修订记录；换版行另走换版，不经 revise_bom。
        changed = [
            {field: row.get(field) for field in fields}
            for row in result['lines']
            if row.get('bom_action') not in ('unchanged', 'merged', 'replace')
        ]
        replacements = [row for row in result['lines'] if row.get('bom_action') == 'replace']
        if not changed and not replacements:
            # 只补填了品牌、购买链接或备注：物料主数据已在 resolve 里保存，BOM 本身没有修订。
            save_remarks(user, locked, result['lines'])
            return {'id': locked.pk, 'revision': bom.revision(locked), 'lines': result['lines']}
        saved = {'id': locked.pk}
        if changed:
            saved = bom.revise_bom(
                user,
                str(uuid.uuid4()),
                locked.pk,
                {'expected_revision': payload['revision'], 'lines': changed},
            )
        changes = [replace_row(user, locked, row) for row in replacements]
        save_remarks(user, locked, result['lines'])
        return {**saved, 'revision': bom.revision(locked), 'lines': result['lines'], 'changes': changes}

    result = project_action(
        actor,
        'bom-import-' + hashlib.sha256(data['token'].encode()).hexdigest(),
        'bom.import.confirm',
        project.pk,
        data,
        BOM_WRITERS,
        execute,
    )
    layouts.confirm(actor, payload.get('layout'))
    return result
