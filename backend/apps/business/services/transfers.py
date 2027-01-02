from ..task_milestones import NODES, PHASES

"""Batch creation through existing services, with rollback-only preview and signed confirmation."""

import re
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

from django.core import signing
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import transaction
from django.db.models import Q, prefetch_related_objects
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.error_messages import validation_detail
from apps.core.permissions import (
    ADMIN,
    ALL_ROLES,
    FINANCE,
    ITEM_WRITERS,
    MANAGERS,
    PARTNER_WRITERS,
    PRODUCTION_MANAGERS,
    PURCHASERS,
    SALES,
    SALES_ADMINS,
    SUPPLIER_CHECKERS,
    WAREHOUSE,
    has_role,
    partner_write_kinds,
    project_allowed,
    require_project,
    require_role,
    task_management_roles,
)

from ..models import (
    Document,
    Entry,
    Item,
    Partner,
    PaymentTerm,
    Project,
    PurchaseOrder,
    Reconciliation,
    SalesOrder,
    Stock,
    Task,
)
from . import (
    auxiliary,
    cost_reasons,
    execution,
    finance,
    inventory,
    invoices,
    layouts,
    logistics,
    masterdata,
    material_match,
    projects,
    reconciliation,
    sales,
    supply,
    tax_invoices,
)
from .bom_import import UnknownFormat, message, read_file
from .common import day, identity, number, purchase_price, rounded
from .import_dedup import (
    DUPLICATE_MESSAGE,
    ROW_DEDUP,
    SKIPPED,
    SUSPECT,
    content_digest,
    imported,
    normalized_record,
    receipt_payload,
    row_duplicates,
)
from .import_feedback import feedback, locate
from .import_guides import RESOURCES, guide, template_document
from .import_locks import lock_batch, lock_content

# Label -> service field. Human-readable references resolve at preview and confirmation.
DETAIL = [
    ('名称', 'name'),
    ('客户编码', 'customer'),
    ('负责人账号', 'manager'),
    ('需求说明', 'requirements'),
    ('计划交期', 'due_date'),
    ('设备数量', 'equipment_quantity'),
    ('质保月数', 'warranty_months'),
]
LEGACY_SCHEMAS = {
    'items': (
        ITEM_WRITERS,
        [
            ('物料编码', 'code'),
            ('名称', 'name'),
            ('规格', 'specification'),
            ('单位', 'unit'),
            ('品牌', 'brand'),
            ('物料类别', 'part_type'),
            ('独立建码原因', 'duplicate_reason'),
        ],
    ),
    'partners': (
        PARTNER_WRITERS,
        [
            ('名称', 'name'),
            ('类型', 'kind'),
            ('联系人', 'contact'),
            ('电话', 'phone'),
            ('地址', 'address'),
            ('采购账期', 'payment_term'),
            ('自定义月结天数', 'payment_days'),
        ],
    ),
    'sales': (SALES, DETAIL),
    'projects': (MANAGERS, DETAIL + [('成员账号（分号分隔）', 'members')]),
    'purchases': (
        PURCHASERS,
        [
            ('分组号', 'group'),
            ('项目编号', 'project'),
            ('供应商编码', 'supplier'),
            ('交期', 'due_date'),
            ('说明', 'note'),
            ('物料编码', 'item'),
            ('数量', 'quantity'),
            ('含税单价', 'unit_price'),
            ('明细交期', 'line_due_date'),
            ('付款到期日', 'payment_due_date'),
            ('采购账期', 'payment_term'),
            ('自定义月结天数', 'payment_days'),
        ],
    ),
    'tasks': (
        PRODUCTION_MANAGERS,
        [
            ('项目编号', 'project'),
            ('阶段', 'kind'),
            ('任务名称', 'title'),
            ('说明', 'description'),
            ('执行人账号', 'assignee'),
            ('期限', 'due_date'),
        ],
    ),
    'stocks': (
        ADMIN,
        [
            ('物料编码', 'item'),
            ('库位', 'location'),
            ('数量', 'quantity'),
            ('单位成本', 'unit_cost'),
            ('原因', 'reason'),
        ],
    ),
    'entries': (FINANCE, [('项目编号', 'project'), ('费用名称', 'title'), ('金额', 'amount'), ('到期日', 'due_date')]),
    'payments': (
        FINANCE,
        [
            ('款项ID', 'entry'),
            ('金额', 'amount'),
            ('日期', 'date'),
            ('原因', 'reason'),
            ('结算方式（bank/cash/other）', 'method'),
            ('账户标识', 'account'),
            ('银行流水号', 'reference'),
            ('凭证ID', 'document'),
            ('对账单ID', 'reconciliation'),
        ],
    ),
    'time': (
        ALL_ROLES,
        [('任务ID', 'task'), ('人员账号', 'user'), ('日期', 'date'), ('工时', 'hours'), ('说明', 'reason')],
    ),
    'deliveries': (
        MANAGERS,
        [
            ('项目编号', 'project'),
            ('设备数量', 'quantity'),
            ('日期', 'date'),
            ('安装人账号', 'installer'),
            ('验收人账号', 'acceptor'),
            ('说明', 'note'),
        ],
    ),
    'moves': (
        WAREHOUSE,
        [('项目编号', 'project'), ('库存ID', 'stock'), ('任务ID', 'task'), ('数量', 'quantity'), ('原因', 'reason')],
    ),
}
LEGACY_SCHEMAS['invoices'] = (
    FINANCE,
    [
        ('方向', 'direction'),
        ('发票类型', 'invoice_type'),
        ('发票号码', 'invoice_number'),
        ('开票日期', 'invoice_date'),
        ('含税金额', 'amount'),
        ('税率(%)', 'tax_rate'),
        ('税额', 'tax_amount'),
        ('销售单号', 'sale'),
        ('采购单号', 'purchase'),
        ('收付款节点ID', 'entry'),
        ('往来单位编码', 'partner'),
        ('项目编号', 'project'),
        ('备注', 'note'),
    ],
)
LEGACY_SCHEMAS['auxiliary-purchases'] = (
    PURCHASERS,
    [
        ('购买日期', 'date'),
        ('辅料名称', 'name'),
        ('规格', 'specification'),
        ('数量', 'quantity'),
        ('单位', 'unit'),
        ('含税金额', 'amount'),
        ('供应商', 'vendor'),
        ('备注', 'note'),
    ],
)
LEGACY_SCHEMAS['logistics-expenses'] = (
    SUPPLIER_CHECKERS,
    [
        ('寄件日期', 'ship_date'),
        ('费用类型', 'kind'),
        ('快递/物流公司', 'carrier'),
        ('运单号', 'waybill_no'),
        ('项目编号', 'project'),
        ('含税金额', 'amount'),
        ('事由', 'description'),
        ('账期月份', 'billing_month'),
        ('备注', 'note'),
    ],
)
LEGACY_SCHEMAS['reconciliations'] = (
    FINANCE,
    [
        ('对账单号', 'code'),
        ('款项ID', 'entry'),
        ('对账类型', 'kind'),
        ('对方确认余额', 'counterparty_balance'),
        ('核准金额', 'approved_amount'),
        ('合同及核对依据', 'basis'),
        ('附件ID', 'document'),
        ('核对说明', 'reason'),
        ('结算月份', 'settlement_month'),
    ],
)
# Keep old downloads readable by their original headers, never by the new column position.
LABEL_OVERRIDES = {
    'items': {'name': '物料名称'},
    'partners': {'name': '往来单位'},
    'sales': {'name': '销售名称'},
    'projects': {'name': '项目名称'},
    'stocks': {'quantity': '库存数量'},
    'entries': {'title': '款项', 'amount': '原金额', 'due_date': '最近待付期限'},
    'payments': {'reason': '说明', 'method': '结算方式'},
    'deliveries': {'date': '发货日'},
    'moves': {'reason': '说明'},
}
ORDERS = {
    'items': [
        'code',
        'name',
        'specification',
        'drawing_number',
        'drawing_revision',
        'product_category',
        'brand',
        'part_type',
        'unit',
        'duplicate_reason',
    ],
    'partners': ['name', 'kind', 'contact', 'phone', 'payment_term', 'payment_days', 'address'],
    'projects': [
        'name',
        'customer',
        'manager',
        'due_date',
        'requirements',
        'equipment_quantity',
        'warranty_months',
        'members',
    ],
    'purchases': [
        'group',
        'project',
        'supplier',
        'payment_term',
        'payment_days',
        'due_date',
        'payment_due_date',
        'note',
        'item',
        'quantity',
        'unit_price',
        'line_due_date',
    ],
    'tasks': ['title', 'kind', 'assignee', 'due_date', 'project', 'description'],
    'moves': ['stock', 'quantity', 'reason', 'project', 'task'],
}
PERSON_LABELS = {
    'manager': '负责人姓名或账号',
    'members': '成员姓名或账号（分号分隔）',
    'assignee': '执行人姓名或账号',
    'user': '人员姓名或账号',
    'installer': '安装人姓名或账号',
    'acceptor': '验收人姓名或账号',
}
SCHEMAS = {}
PREVIOUS_SCHEMAS = {}
PREVIOUS_ITEM_COLUMNS = [
    ('物料编码', 'code'),
    ('物料名称', 'name'),
    ('规格', 'specification'),
    ('品牌', 'brand'),
    ('物料类别', 'part_type'),
    ('单位', 'unit'),
    ('独立建码原因', 'duplicate_reason'),
]
for resource, (roles, old_columns) in LEGACY_SCHEMAS.items():
    labels = {key: LABEL_OVERRIDES.get(resource, {}).get(key, label) for label, key in old_columns}
    if resource == 'items':
        labels.update(drawing_number='图号', drawing_revision='图档版本', product_category='产品编码类别')
    previous = [(labels[key], key) for key in ORDERS.get(resource, list(labels))]
    PREVIOUS_SCHEMAS[resource] = previous
    SCHEMAS[resource] = (roles, [(PERSON_LABELS.get(key, label), key) for label, key in previous])

PREVIOUS_TASK_COLUMNS = SCHEMAS['tasks'][1][:]
# 物料模板末尾加「购买链接」（v1.8.47）；之前下载的模板即 PREVIOUS_SCHEMAS['items']，照常接受，链接留空。
SCHEMAS['items'][1].append(('购买链接', 'purchase_url'))
SCHEMAS['tasks'][1].append(('里程碑节点', 'milestone'))

MANUAL_CODE_LABELS = {
    'partners': '往来单位编码',
    'sales': '销售单号',
    'projects': '项目编号',
    'purchases': '采购单号',
    'deliveries': '交付单号',
}
PREVIOUS_CODE_COLUMNS = {resource: SCHEMAS[resource][1][:] for resource in MANUAL_CODE_LABELS}
for resource, label in MANUAL_CODE_LABELS.items():
    SCHEMAS[resource][1].append((label, 'code'))

# 新模板紧邻项目名称选择类型，旧版含项目编号的表头仍按原列顺序解析。
PREVIOUS_PROJECT_COLUMNS = SCHEMAS['projects'][1][:]
SCHEMAS['projects'][1].insert(1, ('项目类型', 'project_type'))

# 超 BOM 原因列加在最后；不含此列的上一版采购模板仍可导入，未超出缺口时无需填写。
PREVIOUS_PURCHASE_COLUMNS = SCHEMAS['purchases'][1][:]
SCHEMAS['purchases'][1].append(('超 BOM 采购原因', 'over_bom_reason'))
# 下单日期列加在最后；不含此列的上一版模板仍可导入，按导入当天计。
PREVIOUS_OVER_BOM_COLUMNS = SCHEMAS['purchases'][1][:]
SCHEMAS['purchases'][1].append(('下单日期', 'order_date'))
# 明细备注列加在最后；不含此列的上一版模板仍可导入，明细备注留空。
PREVIOUS_ORDER_DATE_COLUMNS = SCHEMAS['purchases'][1][:]
SCHEMAS['purchases'][1].append(('备注', 'remark'))
# 变更原因列加在最后；不含此列的上一版模板仍可导入，按备注识别。
PREVIOUS_REMARK_COLUMNS = SCHEMAS['purchases'][1][:]
SCHEMAS['purchases'][1].append(('变更原因', 'cost_reason'))
# 业务日期列加在最后，补录以前的期初和领料时填写；之前下载的模板即 PREVIOUS_SCHEMAS，照常接受，按导入当天计。
SCHEMAS['stocks'][1].append(('入库日期', 'date'))
SCHEMAS['moves'][1].append(('领料日期', 'date'))

# 保留两个旧版表头。纯客户可继续使用，供应商缺项由建档服务逐行提示。
PREVIOUS_PARTNER_COLUMNS = SCHEMAS['partners'][1][:]
SCHEMAS['partners'][1].append(('邮箱', 'email'))
PARTNER_EMAIL_COLUMNS = SCHEMAS['partners'][1][:]
SCHEMAS['partners'][1].append(('税号', 'tax_id'))

TABLE_KEYS = {
    'item': ['item_code', 'item_name'],
    'project': ['project_name'],
    'customer': ['customer_name'],
    'supplier': ['supplier_name'],
    'manager': ['manager_name'],
    'assignee': ['assignee_name'],
    'user': ['user_name'],
    'task': ['task_title'],
    'entry': ['entry_title'],
    'stock': ['item_name', 'location'],
}
ENUMS = {
    'project_type': {label: value for value, label in Project.Type.choices},
    'product_category': {
        **{label: value for value, label in Item.ProductCategory.choices},
        '机加': '11',
        '机加件': '11',
        '钣金': '12',
        '特殊工艺': '13',
        '标准件': '21',
        '耗材辅料': '22',
        '办公用品': '23',
    },
    'method': {
        '银行转账': 'bank',
        '银行承兑': 'bank_acceptance',
        '银行承兑汇票': 'bank_acceptance',
        '银承': 'bank_acceptance',
        '商业承兑': 'commercial_acceptance',
        '商业承兑汇票': 'commercial_acceptance',
        '商承': 'commercial_acceptance',
        '现金': 'cash',
        '其他': 'other',
    },
    'direction': {'销项开票': 'output', '进项收票': 'input', '销项': 'output', '进项': 'input'},
    'invoice_type': {
        '增值税专票': 'vat_special',
        '增值税普票': 'vat_normal',
        '其他票据': 'other',
        '增值税专用发票': 'vat_special',
        '增值税普通发票': 'vat_normal',
        '专票': 'vat_special',
        '普票': 'vat_normal',
    },
    'part_type': {'标准件': 'standard', '非标件': 'custom'},
    'cost_reason': {
        **{label: value for value, label in cost_reasons.LABELS.items()},
        '正常采购': 'normal',
        '设计变更': 'design',
        '客户变更': 'customer',
        '客户新增': 'customer',
        '生产丢失': 'loss',
        '生产损坏': 'loss',
    },
    'payment_term': {
        '指定日期': 'manual',
        '现付': 'cash',
        '月结30天': 'month30',
        '月结60天': 'month60',
        '月结90天': 'month90',
        '月结120天': 'month120',
        '自定义月结': 'custom',
    },
}
NOTES = {resource: metadata[2] for resource, metadata in RESOURCES.items()}


def schema(actor, resource):
    if resource not in SCHEMAS:
        raise ValidationError('此资源不支持批量新增。')
    roles, columns = SCHEMAS[resource]
    require_role(actor, roles)
    return columns


def layout(actor, resource):
    result = guide(resource, schema(actor, resource))
    if resource == 'partners':
        kinds = partner_write_kinds(actor)
        labels = [label for kind, label in Partner.Kind.choices if kind in kinds]
        if len(labels) < len(Partner.Kind.choices):
            options = '、'.join(labels)
            kind_column = next(column for column in result['columns'] if column['key'] == 'kind')
            kind_column.update(
                options=labels, example=labels[0], hint=f'可导入类型为{options}。', source='按实际用途从下拉列表选择。'
            )
            result['note'] = f'当前岗位可导入{options}。编号可手填或留空自动生成。'
            result['quick_start'] = {
                'prepare': '按合同或发票核对单位全称，先搜索已有档案，避免重复建档。',
                'minimum': f'填写往来单位和类型，可选{options}。',
                'example': f'例如新增{labels[0]}，填写单位全称，类型选择“{labels[0]}”。',
            }
            if kinds == {'supplier'}:
                result['entry'] = '基础资料 → 供应商资料或客户与供应商 → 导入导出 → 导入'
                result['quick_start']['example'] = '审计机构、培训机构、出租方均选“供应商”，有约定账期时按合同填写。'
        if 'supplier' in kinds or 'both' in kinds:
            result['quick_start']['minimum'] += '类型为“供应商”或“客户及供应商”时，电话、邮箱、税号必填。'
        for column in result['columns']:
            if column['key'] in {'phone', 'email', 'tax_id'}:
                if kinds == {'supplier'}:
                    column['required'] = '必填'
                elif kinds == {'customer'}:
                    column['required'] = '可空'
    if resource == 'tasks' and not has_role(actor, MANAGERS):
        result['quick_start']['prepare'] = '生产经理仅可导入本人参与项目的装配、调试任务；执行人员须已加入该项目。'
        result['quick_start']['example'] = (
            '例如装配任务：名称填机械装配，阶段选装配，执行人填真实姓名，项目编号从参与项目复制。'
        )
        for column in result['columns']:
            if column['key'] == 'kind':
                column.update(
                    options=['装配', '调试'],
                    example='装配',
                    hint='生产经理仅可选择装配、调试（兼容assembly/test）；不能导入设计任务。',
                    source='Excel下拉选择装配或调试。',
                )
    if resource == 'tasks' and not has_role(actor, MANAGERS):
        for column in result['columns']:
            if column['key'] == 'milestone':
                column['options'] = [title for _, kind, title, _ in NODES if kind in {'assembly', 'test'}]
    for column in result['columns']:
        key = column['key']
        column['table_keys'] = (
            ['shipped_date'] if resource == 'deliveries' and key == 'date' else TABLE_KEYS.get(key, [key])
        )
    return result


def template(actor, resource, file_format):
    return template_document(resource + '-template', layout(actor, resource), file_format)


def resolve_person(value):
    value = str(value).strip()
    explicit = re.fullmatch(r'(.+?)[（(]([^（）()]+)[）)]', value)
    if explicit:
        name, username = (part.strip() for part in explicit.groups())
        # 列表与导出对重名人员显示“姓名（账号：xxx）”，原样导回时去掉“账号：”前缀。
        username = re.sub(r'^账号\s*[:：]\s*', '', username)
        obj = User.objects.filter(username=username).first()
        candidates = [obj] if obj and (obj.display_name or obj.username) == name else []
    else:
        # Include inactive users and name/account collisions: never choose an arbitrary person.
        candidates = list(User.objects.filter(Q(username=value) | Q(display_name=value)).order_by('pk')[:2])
    if not candidates:
        raise ValidationError(f'未找到人员“{value}”。请核对人员姓名或登录账号；也可填写姓名（用户名）。')
    if len(candidates) > 1:
        raise ValidationError(
            f'“{value}”对应多名人员，请填写姓名（用户名）或可唯一匹配的登录账号，不能仅填写重名姓名。'
        )
    obj = candidates[0]
    if not obj.is_active:
        raise ValidationError(f'人员“{obj.display_name or obj.username}（{obj.username}）”已停用，请选择已启用的人员。')
    return obj.pk


UNREACHABLE = '记录不存在或不在你的权限范围内。'


def resolve(model, value, field='code'):
    if model is User:
        return resolve_person(value)
    obj = model.objects.filter(**{field: value}).first()
    if obj is None:
        if model is Project:
            # 与越权项目同一提示（见 check_references），不能借导入试出哪些项目编号存在。
            raise ValidationError({'project': UNREACHABLE})
        label = {Item: '物料', Partner: '往来单位'}[model]
        raise ValidationError(f'找不到{label}：{value}，请核对系统中的编号。')
    return obj.pk


def located(field, call, *args):
    """Run a person lookup and tag its error with the template column, keeping the message text unchanged."""
    try:
        return call(*args)
    except ValidationError as exc:
        exc.import_field = field
        raise


def payload(raw, people=None):
    data = {key: value for key, value in raw.items() if value != ''}
    for field in ['item', 'customer', 'supplier', 'project']:
        if field in data:
            data[field] = located(
                field,
                resolve,
                {'item': Item, 'customer': Partner, 'supplier': Partner, 'project': Project}[field],
                data[field],
            )
    for field in ['manager', 'assignee', 'user', 'installer', 'acceptor']:
        if field in data:
            if field == 'assignee' and (';' in str(data[field]) or '；' in str(data[field])):
                data['assignees'] = located(
                    field, lambda: [resolve_person(value) for value in re.split('[;；]', data[field]) if value.strip()]
                )
                del data[field]
                continue
            data[field] = located(field, resolve, User, data[field], 'username')
    if 'members' in data:
        data['members'] = located(
            'members', lambda: [resolve_person(value) for value in re.split('[;；]', data['members']) if value.strip()]
        )
    if people is not None:
        resolved = {key: data[key] for key in PERSON_LABELS if key in data}
        if 'assignees' in data:
            resolved['assignee'] = data['assignees']
        if people and people != resolved:
            raise ValidationError('人员对应关系已变化，请重新预览文件并核对人员后再确认。')
        people.update(resolved)
    return data


def check_references(actor, resource, data):
    """Locate ID columns before the business service, using the service's own lookup filters.

    Check project access before resolving secondary references. Missing and out-of-range
    records share one wording to avoid revealing which reference exists.
    """

    def need(key, model, **filters):
        if data.get(key) in (None, ''):
            return None
        found = model.objects.filter(pk=identity(data[key], key), **filters).first()
        if found is None:
            raise ValidationError({key: UNREACHABLE})
        if model in {Entry, Task}:
            try:
                require_project(actor, found.project, SCHEMAS[resource][0])
            except PermissionDenied as exc:
                raise ValidationError({key: UNREACHABLE}) from exc
        return found

    if data.get('project') not in (None, ''):
        # 编号已在 payload 中解析为 ID；存在但不在本岗位项目范围内时，与编号不存在给同一提示。
        project = Project.objects.filter(pk=data['project']).first()
        if project is None or not project_allowed(actor, project, SCHEMAS[resource][0]):
            raise ValidationError({'project': UNREACHABLE})
    if resource == 'payments':
        entry = need('entry', Entry)
        if entry is not None:
            need('document', Document, project=entry.project, category='receipt')
            need('reconciliation', Reconciliation, entry=entry)
    elif resource == 'reconciliations':
        need('entry', Entry)
    elif resource == 'invoices':
        need('entry', Entry)
    elif resource == 'moves':
        need('stock', Stock)
        if data.get('project'):
            need('task', Task, project_id=data['project'], status='open')
    elif resource == 'time':
        need('task', Task)


def _execute_purchase(actor, raw, key, *, line_rows=None, explicit_line_due=None, po_conflict=None):
    """一次校验采购分组的全部单头与明细字段，返回清晰、可定位到具体行和列的错误。"""
    header_errors = dict(po_conflict or {})
    code = str(raw.get('code') or '').strip()
    if code and (len(code) > 30 or not code.isprintable()):
        header_errors.setdefault(
            'code',
            f'采购单号最多 30 个字符（当前 {len(code)} 字符），且不能包含换行、制表符或不可见字符。',
        )

    project_code = str(raw.get('project') or '').strip()
    project = None
    if not project_code:
        header_errors['project'] = '请填写可操作的执行项目编号。'
    else:
        project = Project.objects.filter(code=project_code).first()
        if project is None or not project_allowed(actor, project, SCHEMAS['purchases'][0]):
            header_errors['project'] = UNREACHABLE
        elif project.status not in {'active', 'delivering', 'warranty'}:
            header_errors['project'] = (
                f'项目「{project.code}（{project.name}）」当前状态为「{project.get_status_display()}」，'
                '仅执行中、交付中或已验收项目允许新建采购。'
            )

    supplier_code = str(raw.get('supplier') or '').strip()
    supplier = None
    if not supplier_code:
        header_errors['supplier'] = '请填写已启用供应商（或客户及供应商）的编码。'
    else:
        supplier = Partner.objects.filter(code=supplier_code).first()
        if supplier is None:
            header_errors['supplier'] = (
                f'找不到往来单位：{supplier_code}，请到「基础资料 → 往来单位」核对编码（不能填名称或记录ID）。'
            )
        elif not supplier.is_active:
            header_errors['supplier'] = (
                f'往来单位「{supplier.code}（{supplier.name}）」已停用，请先启用或更换已启用的供应商。'
            )
        elif supplier.kind not in {'supplier', 'both'}:
            header_errors['supplier'] = (
                f'往来单位「{supplier.code}（{supplier.name}）」类型为「{supplier.get_kind_display()}」，'
                '不能作为采购供应商；请核对编码或在基础资料中改为供应商。'
            )

    raw_term = str(raw.get('payment_term') or '').strip()
    if raw_term and raw_term not in PaymentTerm.values:
        header_errors['payment_term'] = (
            f'「{raw_term}」不是有效的采购账期，请填写：指定日期、现付、月结30天、月结60天、月结90天、'
            '月结120天或自定义月结（留空沿用供应商默认账期）。'
        )
    raw_days = str(raw.get('payment_days') or '').strip()
    if raw_days and (not raw_days.isdigit() or not 0 <= int(raw_days) <= 365):
        header_errors['payment_days'] = (
            f'自定义月结天数「{raw_days}」无效，须为 0 至 365 的整数（仅自定义月结时填写）。'
        )

    raw_pay_due = str(raw.get('payment_due_date') or '').strip()
    if raw_pay_due:
        effective_term = raw_term or (supplier.payment_term if supplier is not None else '')
        if effective_term in PaymentTerm.values and effective_term != 'manual':
            term_label = PaymentTerm(effective_term).label
            header_errors['payment_due_date'] = (
                f'当前采购账期为「{term_label}」（自动按收货日期计算），请清空付款到期日；'
                '如需指定日期请将采购账期改为「指定日期」。'
            )
        else:
            try:
                day({'payment_due_date': raw_pay_due}, 'payment_due_date')
            except ValidationError:
                header_errors['payment_due_date'] = (
                    f'付款到期日「{raw_pay_due}」格式无效，请填写有效日期 YYYY-MM-DD（例如 2026-10-20）。'
                )

    raw_due = str(raw.get('due_date') or '').strip()
    if not raw_due:
        header_errors['due_date'] = '请填写采购单交期（格式 YYYY-MM-DD，例如 2026-10-20）。'
    else:
        try:
            day({'due_date': raw_due}, 'due_date')
        except ValidationError:
            header_errors['due_date'] = (
                f'交期「{raw_due}」格式无效，请填写有效日期 YYYY-MM-DD（例如 2026-10-20），不要填天数或中文日期。'
            )

    raw_order_date = str(raw.get('order_date') or '').strip()
    if raw_order_date:
        try:
            order_day = day({'order_date': raw_order_date}, 'order_date')
        except ValidationError:
            header_errors['order_date'] = (
                f'下单日期「{raw_order_date}」格式无效，请填写有效日期 YYYY-MM-DD（留空默认导入当天）。'
            )
        else:
            today = timezone.localdate()
            if order_day > today:
                header_errors['order_date'] = f'实际下单日期（{raw_order_date}）不能晚于今天（{today.isoformat()}）。'

    raw_note = str(raw.get('note') or '').strip()
    if len(raw_note) > 500:
        header_errors['note'] = f'说明不能超过 500 字符（当前 {len(raw_note)} 字符）。'

    raw_over_bom = str(raw.get('over_bom_reason') or '').strip()
    if len(raw_over_bom) > 500:
        header_errors['over_bom_reason'] = (
            f'超 BOM 采购原因不能超过 500 字符（当前 {len(raw_over_bom)} 字符），请精简后重试。'
        )

    raw_lines = raw.get('lines') or []
    item_codes = {str(line.get('item') or '').strip() for line in raw_lines if str(line.get('item') or '').strip()}
    items_by_code = {item.code: item for item in Item.objects.filter(code__in=item_codes)}
    seen_items, line_errors, resolved_lines = {}, {}, []
    for index, line in enumerate(raw_lines):
        err = {}
        excel_row = line_rows[index] if line_rows and index < len(line_rows) else None
        item_code = str(line.get('item') or '').strip()
        item_obj = None
        if not item_code:
            err['item'] = '请填写已启用物料的系统编码。'
        else:
            item_obj = items_by_code.get(item_code)
            if item_obj is None:
                err['item'] = f'找不到物料：{item_code}，请到「基础资料 → 物料」核对编码（不能填名称、图号或记录ID）。'
            elif not item_obj.is_active:
                err['item'] = f'物料「{item_obj.code}（{item_obj.name}）」已停用，不能新建采购。'
            elif item_obj.pk in seen_items:
                first_row = seen_items[item_obj.pk]
                where = f'第 {first_row} 行' if excel_row is not None else f'第 {first_row} 条明细'
                err['item'] = (
                    f'同一采购单不能重复添加物料「{item_obj.code}（{item_obj.name}）」（与本组{where}重复），'
                    '请合并数量或拆分分组。'
                )
            else:
                seen_items[item_obj.pk] = excel_row if excel_row is not None else index + 1

        raw_qty = str(line.get('quantity') or '').strip()
        qty_val = None
        if not raw_qty:
            err['quantity'] = '请填写大于 0 的数量，最多 3 位小数，不要带单位或千分位。'
        else:
            try:
                qty_val = number(raw_qty, 'quantity', 3, positive=True)
            except ValidationError:
                err['quantity'] = f'数量「{raw_qty}」无效，请输入大于 0 的数字，最多 3 位小数，不要带单位或千分位。'

        raw_price = str(line.get('unit_price') or '').strip()
        price_val = None
        if not raw_price:
            err['unit_price'] = '请填写不小于 0 的含税单价（赠品请填 0），最多 6 位小数。'
        else:
            try:
                price_val = purchase_price(raw_price)
            except ValidationError:
                err['unit_price'] = (
                    f'含税单价「{raw_price}」无效，请输入不小于 0 的数字（赠品请填 0），最多 6 位小数，'
                    '不要带货币符号、单位或千分位。'
                )

        if qty_val is not None and price_val is not None:
            try:
                number(rounded(qty_val * price_val), 'line_amount')
            except ValidationError:
                err['unit_price'] = '本行含税金额（数量 × 含税单价）超出系统上限，请核对数量与单价。'

        has_explicit_due = (
            explicit_line_due[index] if explicit_line_due is not None and index < len(explicit_line_due) else True
        )
        raw_line_due = str(line.get('due_date') or '').strip()
        if has_explicit_due and raw_line_due:
            try:
                day({'due_date': raw_line_due}, 'due_date')
            except ValidationError:
                err['line_due_date'] = (
                    f'明细交期「{raw_line_due}」格式无效，请填写有效日期 YYYY-MM-DD（留空沿用采购单交期）。'
                )

        raw_remark = str(line.get('remark') or '').strip()
        if len(raw_remark) > 500:
            err['remark'] = f'备注不能超过 500 字符（当前 {len(raw_remark)} 字符）。'
        try:
            cost_reasons.reason_value(line)
        except ValidationError as exc:
            err['cost_reason'] = exc.detail['cost_reason']

        if err:
            line_errors[index] = err
        elif item_obj is not None:
            resolved_line = {k: v for k, v in line.items() if v != ''}
            resolved_line['item'] = item_obj.pk
            resolved_lines.append(resolved_line)

    if header_errors or line_errors:
        combined = dict(header_errors)
        if line_errors:
            combined['lines'] = line_errors
        raise ValidationError(combined)

    data = {k: v for k, v in raw.items() if v != '' and k != 'group'}
    data['project'] = project.pk
    data['supplier'] = supplier.pk
    data['lines'] = resolved_lines
    return supply.create_purchase(actor, key, data, imported=True)


def execute_row(actor, resource, raw, key, people=None, *, line_rows=None, explicit_line_due=None, po_conflict=None):
    if resource == 'purchases':
        return _execute_purchase(
            actor, raw, key, line_rows=line_rows, explicit_line_due=explicit_line_due, po_conflict=po_conflict
        )
    data = payload(raw, people)
    if resource == 'tasks' and not has_role(actor, task_management_roles(data.get('kind'))):
        raise ValidationError({'kind': '生产经理只能导入装配、调试任务；设计任务须由项目经理或管理员导入。'})
    check_references(actor, resource, data)
    if resource in {'items', 'partners'}:
        return masterdata.masterdata(actor, key, Item if resource == 'items' else Partner, data)
    if resource == 'invoices':
        # 销售单、采购单、往来单位按编号填写；找不到与无权访问同一提示。
        for field, model in (('sale', SalesOrder), ('purchase', PurchaseOrder), ('partner', Partner)):
            if field in data:
                found = model.objects.filter(code=data[field]).values_list('pk', flat=True).first()
                if found is None:
                    raise ValidationError({field: UNREACHABLE})
                data[field] = found
        return invoices.create_invoice(actor, key, data, imported=True)
    simple = {
        'sales': sales.create,
        'projects': projects.create_project,
        'tasks': execution.create_task,
        'stocks': inventory.opening,
        'entries': finance.expense,
        'auxiliary-purchases': auxiliary.create,
        'logistics-expenses': logistics.create,
        'reconciliations': reconciliation.create,
        'moves': inventory.issue,
    }
    if resource in simple:
        return simple[resource](actor, key, data)
    if resource == 'payments':
        # 填写说明约定结算方式留空按银行转账；否则导入的流水之后无法与银行流水匹配或认领。
        data.setdefault('method', 'bank')
    target, service = {
        'payments': ('entry', finance.pay),
        'time': ('task', execution.log_time),
        'deliveries': ('project', execution.ship),
    }[resource]
    return service(actor, key, data.pop(target, None), data)


def accepted_schemas(resource):
    old = LEGACY_SCHEMAS[resource][1]
    sizes = {'payments': [4, 8], 'items': [4, 6], 'purchases': [8, 9, 10], 'partners': [5]}
    return [
        SCHEMAS[resource][1],
        PREVIOUS_SCHEMAS[resource],
        *([PREVIOUS_CODE_COLUMNS[resource]] if resource in PREVIOUS_CODE_COLUMNS else []),
        *([PREVIOUS_PARTNER_COLUMNS, PARTNER_EMAIL_COLUMNS] if resource == 'partners' else []),
        *([PREVIOUS_TASK_COLUMNS] if resource == 'tasks' else []),
        *([PREVIOUS_PROJECT_COLUMNS] if resource == 'projects' else []),
        *(
            [
                PREVIOUS_REMARK_COLUMNS,
                PREVIOUS_ORDER_DATE_COLUMNS,
                PREVIOUS_OVER_BOM_COLUMNS,
                PREVIOUS_PURCHASE_COLUMNS,
            ]
            if resource == 'purchases'
            else []
        ),
        old,
        *[old[:size] for size in sizes.get(resource, [])],
        *([PREVIOUS_ITEM_COLUMNS] if resource == 'items' else []),
    ]


def parse(actor, resource, upload, *, with_source=False, mapping=None):
    """返回 (明细, 表头, 原始行, 字段, 认列结果)；系统模板的认列结果为 None。"""
    columns = schema(actor, resource)
    records = []
    variants = accepted_schemas(resource)
    headers = [label for label, _ in columns]
    adapted = None
    try:
        if mapping:
            raise UnknownFormat({'file': '请重新选择文件。'})
        actual_headers, rows = read_file(
            upload, headers, [[label for label, _ in variant] for variant in variants], return_headers=True
        )
    except UnknownFormat as exc:
        fields = layout(actor, resource)['columns']
        adapted = layouts.adapt(actor, resource, RESOURCES[resource][0], fields, upload, mapping=mapping, original=exc)
        actual_headers, rows = headers, adapted.padded([key for _, key in columns])
        if len(rows) > 1000:
            raise ValidationError({'file': '一次最多导入 1000 行。'}) from None
    source_columns = next(variant for variant in variants if [label for label, _ in variant] == actual_headers)
    for index, row in enumerate(rows, 2):
        if not any(value not in (None, '') for value in row):
            continue
        values = []
        for value in row[: len(columns)]:
            if isinstance(value, datetime):
                value = value.date().isoformat()
            elif isinstance(value, date):
                value = value.isoformat()
            values.append('' if value is None else str(value).strip())
        raw = dict(zip([key for _, key in source_columns], values[: len(source_columns)], strict=True))
        records.append({'row': index, 'data': {key: raw.get(key, '') for _, key in columns}})
    if not records:
        raise ValidationError('文件没有可导入明细。请在“数据”页第2行起填写真实业务数据；“填写说明”页和示例不参与导入。')
    return (records, actual_headers, rows, source_columns, adapted) if with_source else records


def executable_records(resource, records):
    # Preview keeps one row per file row; service payloads are separate from display data.
    records = [{'row': r['row'], 'data': dict(r['data'])} for r in records]
    for record in records:
        data = record['data']
        for key, translations in ENUMS.items():
            if key in data:
                data[key] = translations.get(data[key], data[key])
        kinds = (
            {'客户': 'customer', '供应商': 'supplier', '客户及供应商': 'both'}
            if resource == 'partners'
            else {
                **{label: key for key, label in PHASES},
                **{label.removesuffix('阶段'): key for key, label in PHASES},
                '装配': 'assembly',
            }
        )
        if resource == 'reconciliations':
            kinds = {'普通结算': 'settlement', '预付款核准': 'prepayment', '退款对账': 'refund'}
        if resource == 'logistics-expenses':
            kinds = {
                '快递费': 'courier',
                '快递': 'courier',
                '物流货运': 'freight',
                '物流费': 'freight',
                '物流': 'freight',
            }
        if resource == 'tasks' and data.get('milestone'):
            node_codes = {title: code for code, _, title, _ in NODES}
            data['milestone'] = node_codes.get(data['milestone'], data['milestone'])
        if 'kind' in data:
            data['kind'] = kinds.get(data['kind'], data['kind'])
    if resource == 'purchases':
        grouped, reasons, headers, header_rows, structural_errors = {}, {}, {}, {}, []
        labels = {key: label for label, key in SCHEMAS['purchases'][1]}
        for record in records:
            data = record['data']
            group = data['group']
            if not group:
                structural_errors.append(f'第{record["row"]}行必须填写分组号。')
                continue
            header = (data.get('code'), data['supplier'])
            if group not in headers:
                headers[group] = header
                header_rows[group] = record['row']
            elif headers[group] != header:
                diffs = [
                    f'{name}与第{header_rows[group]}行不同（首行为「{old or "空"}」，本行为「{new or "空"}」）'
                    for name, old, new in (
                        ('采购单号', headers[group][0], header[0]),
                        ('供应商编码', headers[group][1], header[1]),
                    )
                    if old != new
                ]
                structural_errors.append(f'第{record["row"]}行分组号{group}的单据信息不一致（{"；".join(diffs)}）。')
                continue
            if data.get('code'):
                group = (group, data['project'])
            explicit_due = data.pop('line_due_date', '')
            line = {key: data.pop(key) for key in ['item', 'quantity', 'unit_price', 'remark', 'cost_reason']}
            line['due_date'] = explicit_due or data['due_date']
            # 超 BOM 原因通常只写在超出的那一行：同组任一行填写即作为整单原因，不同原因去重后合并，留空行不算不一致。
            reason = data.pop('over_bom_reason', '').strip()
            if group not in grouped:
                grouped[group] = {
                    'row': record['row'],
                    'line_rows': [],
                    'explicit_line_due': [],
                    'data': {**data, 'lines': []},
                }
                reasons[group] = []
            target = grouped[group]['data']
            diffs = [
                f'{labels.get(key, key)}与第{grouped[group]["row"]}行不同'
                f'（首行为「{target[key] or "空"}」，本行为「{value or "空"}」）'
                for key, value in data.items()
                if target[key] != value
            ]
            if diffs:
                group_name = group[0] if isinstance(group, tuple) else group
                structural_errors.append(
                    f'第{record["row"]}行分组号{group_name}的单据信息不一致（{"；".join(diffs)}）。'
                )
                continue
            target['lines'].append(line)
            grouped[group]['line_rows'].append(record['row'])
            grouped[group]['explicit_line_due'].append(bool(explicit_due))
            if reason and reason not in reasons[group]:
                reasons[group].append(reason)
        if structural_errors:
            raise ValidationError(' '.join(structural_errors))
        for group, record in grouped.items():
            record['data']['over_bom_reason'] = '；'.join(reasons[group])
        records = list(grouped.values())
    return records


def run(actor, resource, records, *, preview=False, locked=False):
    results, errors = [], []
    with transaction.atomic():
        # Confirmation already took the whole batch's locks while authorizing, in this same transaction.
        if not locked:
            lock_batch(actor, resource, records)
        if resource == 'purchases':
            codes = {r['data']['code'] for r in records if r['data'].get('code')}
            roots = dict(PurchaseOrder.objects.filter(code__in=codes).values_list('code', 'pk'))
            for record in records:
                code = record['data'].get('code')
                if not code:
                    continue
                if preview:
                    record['existing_po'] = roots.get(code)
                elif 'existing_po' not in record or record['existing_po'] != roots.get(code):
                    raise Conflict('原 PO 已发生变化，请重新预览并核对跨项目归属。')
        seen_po = {}
        for record in records:
            po_conflict = None
            if resource == 'purchases':
                code = str(record['data'].get('code') or '').strip()
                project_code = str(record['data'].get('project') or '').strip()
                supplier_code = str(record['data'].get('supplier') or '').strip()
                group_label = str(record['data'].get('group') or '').strip()
                if code:
                    prev = seen_po.get(code)
                    if prev is None:
                        seen_po[code] = {
                            'row': record['row'],
                            'group': group_label,
                            'supplier': supplier_code,
                            'projects': {project_code: (record['row'], group_label)},
                        }
                    elif project_code in prev['projects']:
                        first_row, first_group = prev['projects'][project_code]
                        if supplier_code != prev['supplier']:
                            po_conflict = {
                                'code': (
                                    f'采购单号「{code}」在项目 {project_code} 已由本文件第 {first_row} 行'
                                    f'（分组 {first_group}，供应商 {prev["supplier"]}）使用，且供应商不一致，'
                                    '请核对并更正采购单号或供应商编码。'
                                )
                            }
                        else:
                            po_conflict = {
                                'code': (
                                    f'采购单号「{code}」在项目 {project_code} 已由本文件第 {first_row} 行'
                                    f'（分组 {first_group}）使用，同一项目不能拆成多个分组导入同一采购单号；'
                                    f'若属同一张单，请把分组号统一改为 {first_group}。'
                                )
                            }
                    elif supplier_code != prev['supplier']:
                        po_conflict = {
                            'code': (
                                f'采购单号「{code}」与本文件第 {prev["row"]} 行'
                                f'（分组 {prev["group"]}，供应商 {prev["supplier"]}）供应商不一致，'
                                '不同供应商不能共用同一采购单号，请核对采购单号或供应商编码。'
                            )
                        }
                    else:
                        prev['projects'][project_code] = (record['row'], group_label)
            try:
                with transaction.atomic():
                    # Bind previewed identities in the signed token, then reject silent reassignment on confirmation.
                    people = record.setdefault('people', {}) if preview else record.get('people')
                    results.append(
                        execute_row(
                            actor,
                            resource,
                            record['data'],
                            str(uuid4()),
                            people,
                            line_rows=record.get('line_rows'),
                            explicit_line_due=record.get('explicit_line_due'),
                            po_conflict=po_conflict,
                        )
                    )
                    current = normalized_record(actor, resource, record['data'], people)
                    if not preview and record.get('normalized') != current:
                        raise ValidationError('引用资料或默认值已变化，请重新上传预览后确认。')
                    record['normalized'] = current
            except (APIException, ModelValidationError, Http404) as exc:
                detail = (
                    validation_detail(exc)
                    if isinstance(exc, ModelValidationError)
                    else getattr(exc, 'detail', '记录不存在或无权访问。')
                )
                labels = {key: label for label, key in schema(actor, resource)}
                if resource == 'tasks' and isinstance(detail, dict) and 'assignees' in detail:
                    detail = {('assignee' if key == 'assignees' else key): value for key, value in detail.items()}
                if resource == 'purchases' and isinstance(detail, dict):
                    rest = {key: value for key, value in detail.items() if key != 'lines'}
                    for field_key, field_val in rest.items():
                        field_list = [field_key] if field_key in labels else []
                        errors.append(
                            {
                                'row': record['row'],
                                'message': message({field_key: field_val}, labels),
                                'fields': field_list,
                            }
                        )
                    if isinstance(detail.get('lines'), dict) and record.get('line_rows'):
                        line_rows = record['line_rows']
                        for line_key, line_detail in detail['lines'].items():
                            try:
                                row_no = line_rows[int(line_key)]
                            except (TypeError, ValueError, IndexError):
                                row_no = record['row']
                            if isinstance(line_detail, dict):
                                for field_key, field_val in line_detail.items():
                                    mapped = 'line_due_date' if field_key == 'due_date' else field_key
                                    field_list = [mapped] if mapped in labels else []
                                    errors.append(
                                        {
                                            'row': row_no,
                                            'message': message({mapped: field_val}, labels),
                                            'fields': field_list,
                                            'exact': True,
                                        }
                                    )
                            else:
                                errors.append(
                                    {
                                        'row': row_no,
                                        'message': message(line_detail, labels),
                                        'fields': [],
                                        'exact': True,
                                    }
                                )
                    elif 'lines' in detail:
                        errors.append(
                            {'row': record['row'], 'message': message({'lines': detail['lines']}, labels), 'fields': []}
                        )
                else:
                    fields = [key for key in detail if key in labels] if isinstance(detail, dict) else []
                    tagged = getattr(exc, 'import_field', None)
                    if not fields and tagged in labels:
                        fields = [tagged]
                    errors.append({'row': record['row'], 'message': message(detail, labels), 'fields': fields})
                if not preview:
                    locate(errors, schema(actor, resource))
                    raise ValidationError({'rows': errors}) from exc
        if preview:
            transaction.set_rollback(True)
    return results, errors


def expand_errors(resource, errors, display_records):
    if resource != 'purchases':
        return errors
    groups = {
        r['row']: (r['data']['group'], r['data']['project'] if r['data'].get('code') else '') for r in display_records
    }
    expanded = []
    for error in errors:
        exact = error.get('exact')
        clean = {key: value for key, value in error.items() if key != 'exact'}
        if exact:
            expanded.append(clean)
        else:
            expanded.extend(
                {**clean, 'row': record['row']}
                for record in display_records
                if groups[record['row']] == groups[clean['row']]
            )
    expanded.sort(key=lambda error: error.get('row') or 0)
    return expanded


def preview(actor, resource, upload, *, mapping=None):
    columns = schema(actor, resource)
    adapted = tax = None
    if resource == 'invoices':
        tax, adapted = tax_invoices.recognise(actor, upload, columns, mapping)
    excluded = {}
    if tax is not None:
        # 税务原表先转成本模板的行；不能登记的行只展示原因，不进入试跑和凭据。
        display_records = [{'row': record['row'], 'data': record['data']} for record in tax['records']]
        excluded = {record['row']: record['reason'] for record in tax['records'] if record['reason']}
        headers, source_columns = [label for label, _ in columns], columns
        by_row = {record['row']: list(record['data'].values()) for record in display_records}
        source_rows = [[] if row in excluded else by_row.get(row, []) for row in range(2, max(by_row) + 1)]
    else:
        display_records, headers, source_rows, source_columns, adapted = parse(
            actor, resource, upload, with_source=True, mapping=mapping
        )
    records = executable_records(resource, [record for record in display_records if record['row'] not in excluded])
    rows = {}
    if resource in ROW_DEDUP:
        # 先按导入前的数据逐行判重，确认是同一笔的行不再试跑：重复流水号在登记时会被拒绝，
        # 否则部分重叠的文件会因旧行报错而整批无法导入。这几类资源没有人员字段，可直接规范化。
        for record in records:
            try:
                record['normalized'] = normalized_record(actor, resource, record['data'], None)
            except (APIException, ModelValidationError, Http404, ArithmeticError, ValueError):
                continue
        rows = row_duplicates(resource, records)
    skipped_rows = {row for row, (verdict, _) in rows.items() if verdict == 'skip'}
    _, errors = run(actor, resource, [record for record in records if record['row'] not in skipped_rows], preview=True)
    errors = expand_errors(resource, errors, display_records)
    invalid_rows = {error['row'] for error in errors}
    people_by_row = {record['row']: record.get('people', {}) for record in records if record['row'] not in invalid_rows}
    person_ids = {
        pk
        for people in people_by_row.values()
        for value in people.values()
        for pk in (value if isinstance(value, list) else [value])
    }
    names = {
        person.pk: f'{person.display_name or person.username}（{person.username}）'
        for person in User.objects.filter(pk__in=person_ids)
    }
    for record in display_records:
        if record['row'] in invalid_rows:
            continue
        record['matches'] = {
            field: '；'.join(names[pk] for pk in (value if isinstance(value, list) else [value]) if pk in names)
            for field, value in people_by_row.get(record['row'], {}).items()
        }
    if resource == 'purchases':
        existing = {r['data'].get('code') for r in records if r.get('existing_po')}
        seen = {}
        for record in display_records:
            data = record['data']
            code = data.get('code')
            if code and record['row'] not in invalid_rows:
                if code in existing or seen.setdefault(code, data['project']) != data['project']:
                    record['matches']['code'] = f'原 PO {code} · 新增项目分单，不改原单'
    if tax is not None:
        for record, source in zip(display_records, tax['records'], strict=True):
            record['matches'] = {key: value for key, value in source['matches'].items() if value}
    digest = content_digest(resource, records) if not errors else None
    # 金额类导入逐行查重，取代整批“相同内容已导入”的提示。
    if errors:
        rows = {}
    duplicate = imported(resource, digest) if digest and resource not in ROW_DEDUP else False
    for record in display_records:
        if record['row'] in rows:
            record['status'] = SKIPPED if rows[record['row']][0] == 'skip' else SUSPECT
        elif resource in ROW_DEDUP and not errors:
            record['status'] = '新增'
        if record['row'] in excluded:
            record['status'] = '不登记（跳过）'
    fresh = len(records) - sum(1 for verdict, _ in rows.values() if verdict == 'skip')
    token = (
        signing.dumps(
            {
                'actor': actor.pk,
                'resource': resource,
                'records': records,
                'nonce': str(uuid4()),
                'layout': adapted.layout if adapted else None,
                'excluded': [{'row': row, 'message': reason} for row, reason in sorted(excluded.items())],
                'source': {
                    'headers': headers,
                    'rows': [
                        [value.isoformat()[:10] if isinstance(value, date) else value for value in row]
                        for row in source_rows
                    ],
                    'columns': source_columns,
                    'records': display_records,
                },
            },
            salt='business-import',
            compress=True,
        )
        if not errors
        else None
    )
    similar = (
        material_match.hints((record['row'], record['data']) for record in display_records)
        if resource == 'items'
        else []
    )
    return feedback(
        {
            'similar_hints': similar,
            'count': len(records) + len(excluded),
            'rows': display_records,
            'row_count': len(display_records),
            'columns': layout(actor, resource)['columns'],
            'errors': errors,
            'can_import': not errors and fresh > 0,
            'token': token,
            'duplicate_rows': [
                {'row': row, 'kind': verdict, 'message': reason}
                for row, (verdict, reason) in sorted(
                    {
                        **rows,
                        **{row: ('skip', f'第 {row} 行：{reason}') for row, reason in excluded.items()},
                    }.items()
                )
            ],
            'source_notice': tax['message'] if tax else '',
            'note': NOTES[resource],
            'recognized': adapted.info if adapted else None,
            'duplicate_import': {'message': DUPLICATE_MESSAGE} if duplicate else None,
        },
        headers,
        source_rows,
        source_columns,
        RESOURCES[resource][0],
    )


def confirm(actor, resource, token, *, allow_duplicate=False, confirm_rows=(), key=None, only_invoice_rows=None):
    schema(actor, resource)
    if not isinstance(allow_duplicate, bool):
        raise ValidationError({'allow_duplicate': '必须明确选择是否再次导入。'})
    if not isinstance(confirm_rows, list | tuple) or not all(
        isinstance(row, int) and not isinstance(row, bool) for row in confirm_rows
    ):
        raise ValidationError({'confirm_rows': '请提交要仍然导入的疑似重复行号列表。'})
    confirmed = set(confirm_rows)
    if not isinstance(token, str) or len(token) > 10 * 1024 * 1024:
        raise ValidationError('请重新预览文件。')
    try:
        batch = signing.loads(token, salt='business-import', max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError('预览已过期或被修改，请重新上传。') from exc
    if batch['actor'] != actor.pk or batch['resource'] != resource:
        raise ValidationError('预览不属于当前用户或模块。')
    if any('normalized' not in record for record in batch['records']):
        raise ValidationError('导入校验已更新，请重新上传预览。')
    digest = content_digest(resource, batch['records'])
    authorized = set()

    def authorize(user):
        schema(user, resource)
        if user.pk in authorized:
            # With a request key the token perform runs nested inside the request perform, right after the
            # identical checks below: same transaction, same user and the batch locks still held.
            return
        projects_by_id = {project.pk: project for project in lock_batch(user, resource, batch['records'])}
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        schema(user, resource)
        # Membership is read once for the locked projects instead of once per row.
        prefetch_related_objects(list(projects_by_id.values()), 'members')
        for project in projects_by_id.values():
            require_project(user, project, SCHEMAS[resource][0])
        tasks = {}
        if resource == 'time':
            ids = set()
            for record in batch['records']:
                try:
                    ids.add(int(Decimal(record['normalized']['task'])))
                except (ArithmeticError, KeyError, TypeError, ValueError):
                    continue
            tasks = Task.objects.select_related('project').prefetch_related('project__members').in_bulk(ids)
        for record in batch['records']:
            data = record['normalized']
            if resource == 'tasks':
                project = projects_by_id.get(data['project'])
                if project is None:
                    raise ValidationError({'project': UNREACHABLE})
                require_project(user, project, task_management_roles(data['kind']))
            if resource == 'sales' and not has_role(user, SALES_ADMINS) and data.get('manager') != user.pk:
                raise PermissionDenied('仅能操作自己负责的销售单。')
            if resource == 'time':
                task = tasks.get(int(Decimal(data['task'])))
                if task is None:
                    raise ValidationError({'task': UNREACHABLE})
                from .task_supervision import require_confirmation

                require_confirmation(user, task)
        authorized.add(user.pk)

    def execute(user):
        lock_content(digest)
        records, skipped = batch['records'], []
        if resource in ROW_DEDUP:
            # 在批次锁内按当前数据重新判重：确认前别人刚登记的同一笔同样跳过；疑似重复只导入用户勾选的行。
            rows = row_duplicates(resource, records)
            skipped = [
                {'row': row, 'message': reason}
                for row, (verdict, reason) in sorted(rows.items())
                if verdict == 'skip' or row not in confirmed
            ]
            if resource == 'invoices' and only_invoice_rows is not None:
                allowed = set(only_invoice_rows)
                dropped = {item['row'] for item in skipped}
                skipped.extend(
                    {'row': r['row'], 'message': '非本次待登记行'}
                    for r in records
                    if r['row'] not in allowed and r['row'] not in dropped
                )
            dropped = {item['row'] for item in skipped}
            records = [record for record in records if record['row'] not in dropped]
            skipped = sorted([*skipped, *batch.get('excluded', [])], key=lambda item: item['row'])
            if not records:
                raise Conflict('文件中的记录都已登记，没有需要导入的新记录。')
        elif imported(resource, digest) and not allow_duplicate:
            raise Conflict({'duplicate_import': {'message': DUPLICATE_MESSAGE}})
        try:
            results, _ = run(user, resource, records, locked=True)
        except ValidationError as exc:
            if not isinstance(exc.detail, dict) or 'rows' not in exc.detail:
                raise
            errors = [{**error, 'row': int(error['row'])} for error in exc.detail['rows']]
            source = batch['source']
            result = feedback(
                {'errors': expand_errors(resource, errors, source['records'])},
                source['headers'],
                source['rows'],
                source['columns'],
                RESOURCES[resource][0],
            )
            raise ValidationError({'rows': result['errors'], 'error_file': result['error_file']}) from exc
        if resource == 'deliveries':
            results = [
                {**result, 'project': record['normalized']['project']}
                for result, record in zip(results, batch['records'], strict=True)
            ]
        return {
            'count': len(results),
            'results': results,
            'resource': 'moves' if resource == 'stocks' else resource,
            **({'skipped': len(skipped), 'skipped_rows': skipped} if resource in ROW_DEDUP else {}),
        }

    def confirm_token(user):
        return perform(
            actor=user,
            key='import:' + batch['nonce'],
            operation='import.' + resource,
            payload=receipt_payload(digest),
            authorize=authorize,
            execute=execute,
        )

    if key is None:
        result = confirm_token(actor)
    else:
        result = perform(
            actor=actor,
            key=key,
            operation='import.request.' + resource,
            payload=receipt_payload(digest),
            authorize=authorize,
            execute=confirm_token,
        )
    layouts.confirm(actor, batch.get('layout'))
    return result
