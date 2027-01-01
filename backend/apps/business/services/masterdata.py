import re
import unicodedata

from django.db.models import Q
from django.db.models.functions import Lower
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import (
    ITEM_WRITERS,
    PARTNER_WRITERS,
    PURCHASERS,
    has_role,
    partner_write_kinds,
    require_role,
)

from ..models import Item, Partner, comparison_expression
from . import partner_bank_changes
from .common import (
    audit,
    fields,
    identity,
    integer,
    number,
    save,
    text,
)


def normalized(value):
    return ' '.join(unicodedata.normalize('NFKC', value).split())


# 淘宝、京东 App「分享」复制出来的是一段文字（【淘宝】… https://m.tb.cn/h.xxx?tk=… 「商品名」点击链接直接打开），
# 只保留其中第一个 http(s) 链接；链接到空白或中文标点为止。
LINK = re.compile(r'https?://[^\s<>"\'「」『』【】（）《》，。；：！？、]+', re.IGNORECASE)
LINK_MAX = Item._meta.get_field('purchase_url').max_length


def purchase_link(value):
    """物料购买链接：空串表示清除；否则只接受 http(s) 链接，存入前去掉分享文字和结尾标点。"""
    if not isinstance(value, str):
        raise ValidationError({'purchase_url': '购买链接必须是文本。'})
    if not value.strip():
        return ''
    match = LINK.search(value)
    if not match:
        raise ValidationError(
            {
                'purchase_url': '请填写以 http:// 或 https:// 开头的商品链接；可直接粘贴淘宝、京东的分享文字，'
                '系统只保留其中的链接。表格里只显示“链接”等文字的单元格，请复制实际链接地址。'
            }
        )
    link = match.group().rstrip('.,;:!?')
    if len(link) > LINK_MAX:
        raise ValidationError(
            {'purchase_url': f'购买链接最长{LINK_MAX}字符，请改用 App 里“分享 → 复制链接”得到的短链接。'}
        )
    return link


def fill_purchase_link(actor, item, link):
    """BOM 导入给已有或刚建的物料补填购买链接：只改这一项，不重走名称、规格查重。

    链接不参与物料身份；按原因独立建码的相似物料补链接时，不应再被要求填写独立建码原因。
    """
    item = Item.objects.select_for_update().get(pk=item.pk)
    item.purchase_url = link
    save(item, actor)
    audit(actor, 'item.save', item, fields=['purchase_url'], source='bom.import')
    return item


def comparison_key(value):
    """用于查找候选，绝不写回供应商型号或名称。"""
    return ''.join(normalized(str(value)).split()).casefold()


def candidates():
    return Item.objects.annotate(
        comparison_name=comparison_expression('name'),
        comparison_specification=comparison_expression('specification'),
    )


def similar(data):
    name, specification = comparison_key(data.get('name', '')), comparison_key(data.get('specification', ''))
    query = Q(comparison_name__contains=name) if name else Q(pk__in=[])
    if specification:
        query |= Q(comparison_specification=specification)
    return candidates().filter(query).order_by('code')[:10]


def duplicates(data, exclude=None):
    name = normalized(str(data.get('name', '')))
    if not name:
        return []
    items = candidates().filter(comparison_name=comparison_key(name)).exclude(pk=exclude)
    keys = (
        'name',
        'specification',
        'brand',
        'unit',
        'part_type',
        'product_category',
        'drawing_number',
        'drawing_revision',
    )
    return [
        item
        for item in items
        if all(
            normalized(getattr(item, key)).casefold()
            == normalized(str(data.get(key, '件' if key == 'unit' else ''))).casefold()
            for key in keys
        )
    ]


def suspected_duplicates(data, exclude=None, limit=10):
    """相似只阻止未经核对的新建，不用于 BOM 自动复用。"""
    specification = comparison_key(data.get('specification', ''))
    if not specification:
        return duplicates(data, exclude)
    items = candidates().filter(comparison_specification=specification).exclude(pk=exclude)
    result = []
    for item in items:
        if comparison_key(item.unit) != comparison_key(data.get('unit', '件')):
            continue
        brand = comparison_key(data.get('brand', ''))
        if comparison_key(item.brand) != brand:
            continue
        if comparison_key(item.name) != comparison_key(data.get('name', '')) and not brand:
            continue
        # 图号或版本明确不同时，按不同图档处理。
        if any(
            data.get(key) and getattr(item, key) and comparison_key(data[key]) != comparison_key(getattr(item, key))
            for key in ('drawing_number', 'drawing_revision')
        ):
            continue
        result.append(item)
        if limit and len(result) == limit:
            break
    return result


IDENTITY_FIELDS = {'unit': '单位', 'specification': '规格', 'drawing_number': '图号', 'drawing_revision': '图档版本'}


def referenced(item):
    """物料是否已被 BOM、采购或库存引用（含已移除的历史行）。"""
    from ..models import BOMLine, PurchaseLine, Stock

    return (
        BOMLine.all_objects.filter(item=item).exists()
        or PurchaseLine.all_objects.filter(item=item).exists()
        or Stock.all_objects.filter(item=item).exists()
    )


def check_referenced_identity(item, data):
    """已被业务引用的物料不能改写单位、规格和图档，否则历史数量和采购内容会被悄悄改义；空值允许补填。"""
    changed = [
        label
        for field, label in IDENTITY_FIELDS.items()
        if isinstance(data.get(field), str)
        and normalized(getattr(item, field))
        and normalized(data[field]).casefold() != normalized(getattr(item, field)).casefold()
    ]
    if changed and referenced(item):
        raise ValidationError(
            f'物料已被 BOM、采购或库存引用，不能改写已有的{"、".join(changed)}；'
            '需要不同单位、规格或图档时请新建物料编码并修订 BOM。'
        )


def masterdata(actor, key, model, data, object_id=None):
    def authorize(user):
        require_role(user, ITEM_WRITERS if model is Item else PARTNER_WRITERS)
        if model is Item:
            return
        current = model.objects.select_for_update().get(pk=identity(object_id)) if object_id else None
        kind = data.get('kind', current.kind if current else None)
        # 同时检查原档和目标类型，不能借改类型覆盖另一岗位的档案。
        if kind not in Partner.Kind.values:
            raise ValidationError({'kind': '请选择客户、供应商或客户及供应商。'})
        permitted = partner_write_kinds(user)
        if kind not in permitted or (current and current.kind not in permitted):
            raise PermissionDenied('当前岗位不能维护该类型的往来单位。')
        if current and current.kind != kind and not has_role(user, PURCHASERS):
            raise PermissionDenied('当前岗位不能变更往来单位类型。')

    allowed = {'name', 'is_active'} | (
        {
            'specification',
            'unit',
            'brand',
            'part_type',
            'product_category',
            'drawing_number',
            'drawing_revision',
            'purchase_url',
            'safety_stock',
            'lead_days',
        }
        if model is Item
        else {
            'kind',
            'contact',
            'phone',
            'email',
            'address',
            'tax_id',
            'bank_name',
            'bank_account',
            'invoice_type',
            'payment_term',
            'payment_days',
        }
    )
    if not object_id:
        allowed.add('code')
    if model is Item:
        allowed.add('duplicate_reason')

    def execute(user):
        fields(data, allowed)
        errors = {}
        if (
            model is Item
            and 'part_type' in data
            and (not isinstance(data['part_type'], str) or data['part_type'] not in {'', *Item.PartType.values})
        ):
            # 同一行互相独立的字段问题先收集，稍后一次性报告；校验条件本身不变。
            errors['part_type'] = '请选择标准件或非标件，未分类可留空。'
        if model is Item:
            # 建料、改料与 BOM 物料导入共用一个锁序：先物料编码规则、后物料行（导入经 revise_bom 锁物料）。
            # 先锁物料再锁编码规则会与导入确认形成锁环；物料行在锁后读取，下面的校验都基于最新数据。
            CodeRule.objects.select_for_update().get(key='item')
        obj = model.objects.select_for_update().get(pk=identity(object_id)) if object_id else model()
        if object_id:
            from .deletions import visible_rows

            # 管理员停用归档的资料不在列表里；直接改回启用会得到一条在用却看不到的资料。
            if not visible_rows(model.objects.filter(pk=obj.pk)).exists():
                raise Conflict('该资料已移入“已删除记录”，请先由管理员在已删除记录中恢复，再编辑或启用。')
        # 收款账号要不要等人核实、电话有没有改过，都和保存前的档案比。
        before = (
            {field: getattr(obj, field) for field in ('kind', 'contact', 'phone', 'bank_name', 'bank_account')}
            if model is Partner and object_id
            else None
        )
        category = ''
        if model is Item:
            category = data.get('product_category', obj.product_category)
            if category not in ('', *Item.ProductCategory.values):
                # 规格、图号的要求取决于类别；类别无效时无法判断，只报类别（及已收集的其他问题）。
                errors['product_category'] = '请选择规范中的产品编码类别。'
                raise ValidationError(errors)
            if (
                not errors  # 已有 part_type 问题时它本就优先报告，不让这里的整体拒绝掩盖它
                and object_id
                and obj.product_category
                and any(
                    field in data and data[field] != getattr(obj, field)
                    for field in ('product_category', 'specification', 'drawing_number', 'drawing_revision')
                )
            ):
                raise ValidationError('已编码产品的类别、型号或图档版本不能覆盖；版本升级请新增物料编码并修订 BOM。')
            if object_id and not errors:
                check_referenced_identity(obj, data)
            for field, maximum, required, message in (
                ('specification', 2000, bool(category), '规范要求所有产品填写型号/规格。'),
                ('drawing_number', 100, category.startswith('1'), '有图产品必须填写图号。'),
            ):
                if required:
                    try:
                        if not text(data, field, default=getattr(obj, field), maximum=maximum):
                            errors[field] = message
                    except ValidationError as exc:
                        errors.update(exc.detail)
            if not object_id or 'name' in data:
                try:
                    text(data, 'name', maximum=obj._meta.get_field('name').max_length, default=None)
                except ValidationError as exc:
                    errors.update(exc.detail)
            if errors:
                raise ValidationError(errors)
        if not object_id:
            obj.code = CodeRule.generate_code(
                'item' if model is Item else 'partner',
                product_category=category,
                custom=text(data, 'code', default='', maximum=30),
            )
        if model is Partner:
            if 'invoice_type' in data and (
                not isinstance(data['invoice_type'], str) or data['invoice_type'] not in Partner.InvoiceType.values
            ):
                raise ValidationError({'invoice_type': '请选择有效的默认发票类型。'})
            from .payment_terms import terms

            values = terms(data, obj)
            if data.get('kind', obj.kind) == 'customer' and values['payment_term'] != 'manual':
                raise ValidationError({'payment_term': '采购账期仅适用于供应商。'})
            for field, value in values.items():
                setattr(obj, field, value)
        for field in allowed - {
            'is_active',
            'code',
            'payment_term',
            'payment_days',
            'duplicate_reason',
            'purchase_url',
            'safety_stock',
            'lead_days',
        }:
            if field in data or (not object_id and field in {'name', 'kind'}):
                setattr(
                    obj,
                    field,
                    text(
                        data,
                        field,
                        maximum=obj._meta.get_field(field).max_length,
                        default=None if field in {'name', 'kind', 'unit'} else '',
                    ),
                )
        if 'purchase_url' in data:
            obj.purchase_url = purchase_link(data['purchase_url'])
        if 'safety_stock' in data:
            raw_ss = data['safety_stock']
            obj.safety_stock = 0 if raw_ss in (None, '') else number(raw_ss, 'safety_stock', 3)
        if 'lead_days' in data:
            obj.lead_days = (
                0 if data['lead_days'] in (None, '') else integer(data, 'lead_days', 0, minimum=0, maximum=365)
            )
        if 'is_active' in data:
            if not isinstance(data['is_active'], bool):
                raise ValidationError({'is_active': '必须为布尔值。'})
            obj.is_active = data['is_active']
        if model is Partner and obj.kind in (Partner.Kind.SUPPLIER, Partner.Kind.BOTH):
            # 不阻止单独停用旧档。按锁内合并后的实际值检查，局部修改无需重传已填资料。
            if not (object_id and data == {'is_active': False}):
                missing = {
                    key: f'供应商必须填写{label}。'
                    for key, label in (('phone', '电话'), ('email', '邮箱'), ('tax_id', '税号'))
                    if not getattr(obj, key).strip()
                }
                if missing:
                    raise ValidationError(missing)
        duplicate_reason = ''
        if model is Item:
            # 图号判重同样在 CodeRule('item') 锁内，建料和改料不会并发占用同一图号版本。
            # 停用物料仍占用图号；管理员删除的物料只能是未被引用的误建记录，且不可见、不可恢复，
            # 不再占用图号版本（物料编码仍按含软删除的全局唯一，见上方 code 校验与自动取号）。
            owner = (
                # 与 lean_item_drawing_key 函数索引同一套表达式；iexact 生成的 UPPER(col::text) 用不上索引。
                Item.objects.annotate(drawing_key=Lower('drawing_number'), revision_key=Lower('drawing_revision'))
                .filter(drawing_key=obj.drawing_number.lower(), revision_key=obj.drawing_revision.lower())
                .exclude(pk=obj.pk)
                .first()
                if obj.drawing_number
                else None
            )
            if owner is not None:
                # 写出占用者的编码和名称，填表的人不用再去基础资料里查是哪一个。
                stopped = '（已停用）' if not owner.is_active else ''
                raise ValidationError(
                    {
                        'drawing_number': f'此图号及版本已由物料 {owner.code}「{owner.name}」{stopped}使用；'
                        '请复用该物料，图档升级需填写新版本并新建编码。'
                    }
                )
            repeated = suspected_duplicates(
                {
                    field: getattr(obj, field)
                    for field in (
                        'name',
                        'specification',
                        'brand',
                        'unit',
                        'part_type',
                        'product_category',
                        'drawing_number',
                        'drawing_revision',
                    )
                },
                obj.pk,
            )
            if repeated:
                duplicate_reason = text(data, 'duplicate_reason', default='')
                if not duplicate_reason:
                    raise ValidationError(
                        {
                            'duplicate_reason': f'名称、规格、品牌、单位和类别与现有物料 {", ".join(item.code for item in repeated[:10])} 相同或相似（已忽略空格及全角差异）。请核对厂家完整型号后优先复用；确需独立编码请在基础资料中说明差异原因。'
                        }
                    )
        change = partner_bank_changes.hold(obj, before, user) if model is Partner else None
        save(obj, user)
        extra = {'phone_before': before['phone']} if before and before['phone'] != obj.phone else {}
        result = audit(
            user, f'{model._meta.model_name}.save', obj, fields=sorted(data), duplicate_reason=duplicate_reason, **extra
        )
        return {**result, 'bank_change': partner_bank_changes.register(change, user).pk} if change else result

    return perform(
        actor=actor,
        key=key,
        operation=f'{model._meta.model_name}.save',
        payload={'id': object_id, 'data': data},
        authorize=authorize,
        execute=execute,
    )


MAX_EMAIL_LINES = 500


def fill_emails(actor, key, data):
    """从表格里粘贴“单位名称或编码、邮箱”两列，一次填好；有一行不对就都不保存。"""
    from django.core.exceptions import ValidationError as InvalidEmail
    from django.core.validators import validate_email

    fields(data, {'rows'})
    lines = [line.strip() for line in text(data, 'rows', maximum=100_000).splitlines() if line.strip()]
    if len(lines) > MAX_EMAIL_LINES:
        raise ValidationError({'rows': f'一次最多 {MAX_EMAIL_LINES} 行。'})

    def parse(line, partners):
        name, _, email = line.replace('，', ',').replace('\t', ',').rpartition(',')
        name, email = name.strip().strip(','), email.strip()
        if not name:
            return None, None, '要有单位和邮箱两列'
        try:
            validate_email(email)
        except InvalidEmail:
            return None, None, f'邮箱“{email}”不对'
        if len(email) > Partner._meta.get_field('email').max_length:
            return None, None, '邮箱太长'
        found = partners.get(normalized(name), [])
        if len(found) != 1:
            return None, None, f'“{name}”{"有几家同名，请改用编码" if found else "在你能修改的往来单位里没有找到"}'
        return found[0], email, ''

    def execute(user):
        partners = {}
        kinds = partner_write_kinds(user)
        for partner in Partner.objects.select_for_update().filter(is_active=True, kind__in=kinds).order_by('pk'):
            for name in {normalized(partner.name), normalized(partner.code)}:
                partners.setdefault(name, []).append(partner)
        chosen, problems = {}, []
        for index, line in enumerate(lines, 1):
            partner, email, problem = parse(line, partners)
            if not problem and chosen.get(partner, email) != email:
                problem = f'“{partner.name}”写了两个不同的邮箱'
            if problem:
                problems.append(f'第 {index} 行：{problem}')
            else:
                chosen[partner] = email
        if problems:
            more = f'；共 {len(problems)} 处' if len(problems) > 10 else ''
            raise ValidationError({'rows': '；'.join(problems[:10]) + more})
        changed = 0
        for partner, email in chosen.items():
            if partner.email == email:
                continue
            before, partner.email = partner.email, email
            save(partner, user)
            audit(user, 'partner.email', partner, before=before, after=email)
            changed += 1
        return {'changed': changed, 'same': len(chosen) - changed}

    return perform(
        actor=actor,
        key=key,
        operation='partner.emails',
        payload=data,
        authorize=lambda user: require_role(user, PARTNER_WRITERS),
        execute=execute,
    )
