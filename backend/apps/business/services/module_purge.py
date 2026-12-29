"""Administrator forced physical purge of selected business modules.

Normal business operations still follow BaseModel / LedgerModel / ImmutableLedger
protections (soft delete, reversals, audit trail). This module is the single
audited exception for administrators who explicitly need to wipe test, pilot,
or mis-imported module data so balances, stock, reports, codes, and drawings
return to a clean slate while preserving Company, User, CodeRule,
UpgradeJob, and AuditLog.
"""

import json
import logging
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform, receipt_data
from apps.core.api import Conflict
from apps.core.models import AuditLog, Company
from apps.core.permissions import ADMIN, require_role

from .. import models
from .common import fields, text

logger = logging.getLogger(__name__)

OPERATION = 'module.purge'
CONFIRM_PHRASE = '确认清空'
PRESERVED = (
    '公司资料与锁账设置',
    '员工账号与角色权限',
    '编号规则与当前序号',
    '系统升级任务与操作审计日志',
    '岗位助手的开关与负责人',
    '自动办理规则的开关、限额和指定的人',
    '公司自己加的助手技能',
)
# 岗位助手的建议和运行记录是从业务数据抄出来的派生内容：清空任何模块都一并清掉，下次运行按现状重新查。
# 聊天助手的卡片和对话也指着业务数据，一并清掉；员工之后要重新给机器人发一句话。
DERIVED_MODELS = (
    models.AgentSuggestion,
    models.AgentRun,
    models.AutoRecord,
    models.ApprovalInstance,
    models.ChatItem,
    models.ChatMessage,
    models.ChatReminder,
    models.AssistantTerm,
)
PRESERVED_MODELS = (models.AgentSetting, models.AutoRule, models.AssistantSkill)

# 9 个核心业务模块：覆盖 business 应用全部业务模型，互不重叠。
# cascades 列出受强外键约束、必须随当前模块一并清空的直接下游模块。
MODULES = (
    {
        'key': 'hr',
        'label': '人力行政',
        'description': '企微月度考勤导入核对、年假额度、调休调账、员工薪资方案、月度工资表、历史审批申请及附件',
        'cascades': (),
        'document_field': 'hr_request_id',
        'tables': (
            ('hr_payroll_items', '月度工资明细', models.HRPayrollItem),
            ('hr_payroll_periods', '月度工资周期', models.HRPayrollPeriod),
            ('hr_compensation_profiles', '员工薪资方案', models.HRCompensationProfile),
            ('hr_attendance_records', '月度考勤明细', models.HRAttendanceRecord),
            ('hr_attendance_periods', '月度考勤周期', models.HRAttendancePeriod),
            ('hr_leave_quotas', '年度年假额度', models.HRLeaveQuota),
            ('hr_comp_off_adjustments', '调休调账记录', models.HRCompOffAdjustment),
            ('hr_requests', '人力行政历史申请', models.HRRequest),
        ),
    },
    {
        'key': 'sales',
        'label': '销售',
        'description': '销售单、补充协议及归属销售单的附件',
        'cascades': (),
        'document_field': 'sale_id',
        'tables': (
            ('contract_amendments', '补充协议', models.ContractAmendment),
            ('sales', '销售单', models.SalesOrder),
        ),
    },
    {
        'key': 'projects',
        'label': '项目执行',
        'description': '项目、项目成员、任务与协办人、任务提醒、工时、交付记录及归属项目的附件',
        'cascades': ('sales', 'bom', 'purchases', 'inventory', 'finance'),
        'document_field': 'project_id',
        'tables': (
            ('task_notices', '任务提醒', models.TaskNotice),
            ('time_drafts', '员工工时草稿', models.TimeDraft),
            ('time_entries', '工时记录', models.TimeEntry),
            ('tasks', '项目任务', models.Task),
            ('delivery_punch_items', '交付验收整改清单', models.DeliveryPunchItem),
            ('deliveries', '交付记录', models.Delivery),
            ('projects', '项目', models.Project),
        ),
    },
    {
        'key': 'bom',
        'label': 'BOM 与工程换版',
        'description': 'BOM 明细、工程换版记录与旧版处置记录',
        'cascades': ('purchases',),
        'document_field': None,
        'tables': (
            ('revision_dispositions', '换版处置记录', models.RevisionDisposition),
            ('revision_changes', '工程换版记录', models.RevisionChange),
            ('unit_template_lines', '标准单元模板明细', models.UnitTemplateLine),
            ('unit_templates', '标准单元模板', models.UnitTemplate),
            ('bom_lines', 'BOM 明细', models.BOMLine),
        ),
    },
    {
        'key': 'purchases',
        'label': '采购',
        'description': '采购单、采购明细、询价比价单、供应商协议价、归档采购合同版本及归属采购单的附件',
        'cascades': ('inventory', 'finance'),
        'document_field': 'purchase_id',
        'tables': (
            ('inquiry_quotes', '询价报价', models.InquiryQuote),
            ('inquiry_lines', '询价明细', models.InquiryLine),
            ('inquiries', '询价比价单', models.Inquiry),
            ('price_agreements', '供应商协议价', models.PriceAgreement),
            ('auxiliary_purchases', '生产辅料', models.AuxiliaryPurchase),
            ('logistics_expenses', '快递与物流费', models.LogisticsExpense),
            ('purchase_contracts', '采购合同归档', models.PurchaseContractVersion),
            ('purchase_lines', '采购明细', models.PurchaseLine),
            ('purchases', '采购单', models.PurchaseOrder),
        ),
    },
    {
        'key': 'inventory',
        'label': '库存',
        'description': '库存余额、库存流水、领料单与采购质保记录',
        'cascades': (),
        'document_field': None,
        'tables': (
            ('purchase_warranties', '采购质保记录', models.PurchaseWarranty),
            ('reservation_releases', '长周期件挪用批准', models.ReservationRelease),
            ('stocktake_lines', '盘点明细', models.StocktakeLine),
            ('stocktake_batches', '批量盘点单', models.StocktakeBatch),
            ('stock_reversals', '单据冲回登记', models.StockReversal),
            ('stock_moves', '库存流水', models.StockMove),
            ('issue_slips', '领料单', models.IssueSlip),
            ('stocks', '库存余额', models.Stock),
        ),
    },
    {
        'key': 'finance',
        'label': '收付款',
        'description': '应收应付与费用、收付款流水、补录凭证、业务对账单、发票台账、员工报销单及附件、公司费用、承兑汇票、银行流水、本公司银行账户及收件目录',
        'cascades': (),
        'document_field': 'expense_claim_id',
        'tables': (
            ('boss_approval_lines', '总经理审批明细', models.BossApprovalLine),
            ('boss_approvals', '总经理审批', models.BossApproval),
            ('bill_matches', '承兑汇票核销', models.BillMatch),
            ('acceptance_bills', '承兑汇票', models.AcceptanceBill),
            ('inbox_entries', '收件目录处理明细', models.InboxEntry),
            ('inbox_files', '收件目录收到的文件', models.InboxFile),
            ('inbox_folders', '收件目录设置', models.InboxFolder),
            ('bank_matches', '银行匹配', models.BankMatch),
            ('bank_offsets', '银行退回登记', models.BankOffset),
            ('bank_records', '银行流水', models.BankRecord),
            ('bank_accounts', '本公司银行账户', models.BankAccount),
            ('expense_claims', '员工报销单', models.ExpenseClaim),
            ('invoice_allocations', '进项票分配', models.InvoiceAllocation),
            ('invoices', '发票台账', models.Invoice),
            ('company_expenses', '公司日常费用', models.CompanyExpense),
            ('payment_evidences', '补录收付凭证', models.PaymentEvidence),
            ('payments', '收付款流水', models.Payment),
            ('reconciliations', '业务对账单', models.Reconciliation),
            ('supplier_statements', '供应商月度对账登记', models.SupplierStatement),
            ('entries', '应收应付与费用', models.Entry),
        ),
    },
    {
        'key': 'items',
        'label': '基础资料 · 物料',
        'description': '物料主数据与物料图纸附件（含已停用和软删除历史，清空后编码与图号可重新使用）',
        'cascades': ('bom', 'purchases', 'inventory'),
        'document_field': 'item_id',
        'tables': (('items', '物料', models.Item),),
    },
    {
        'key': 'partners',
        'label': '基础资料 · 往来单位',
        'description': '客户与供应商主数据、来信及附件（含已停用和软删除历史，清空后编码可重新使用）',
        'cascades': ('projects', 'sales', 'purchases'),
        'document_field': None,
        'tables': (
            ('partner_bank_changes', '收款账号变更登记', models.PartnerBankChange),
            ('mail_messages', '客户和供应商来信', models.MailMessage),
            ('partners', '往来单位', models.Partner),
        ),
    },
)
MODULE_MAP = {item['key']: item for item in MODULES}
MODULE_ORDER = tuple(item['key'] for item in MODULES)


def normalize_modules(raw, *, field='modules', allow_empty=False):
    if not isinstance(raw, list):
        raise ValidationError({field: '请提交有效的模块列表。'})
    if not allow_empty and not raw:
        raise ValidationError({field: '请至少选择一个需要清空的业务模块。'})
    seen = set()
    ordered = []
    for key in raw:
        if not isinstance(key, str) or key not in MODULE_MAP:
            raise ValidationError({field: f'不支持的业务模块：{key}。'})
        if key in seen:
            raise ValidationError({field: '选择的业务模块不能重复。'})
        seen.add(key)
        ordered.append(key)
    return ordered


def expand_modules(selected):
    """按外键依赖向传递闭包展开，返回按固定界面顺序排列的全部待清空模块。"""
    visited = set()
    stack = list(selected)
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        stack.extend(MODULE_MAP[current]['cascades'])
    return [key for key in MODULE_ORDER if key in visited]


def _module_counts(definition):
    tables = []
    total = 0
    for key, label, model in definition['tables']:
        count = model.all_objects.count()
        tables.append({'key': key, 'label': label, 'count': count})
        total += count
    doc_count = 0
    doc_field = definition['document_field']
    if doc_field:
        doc_count = models.Document.all_objects.filter(**{f'{doc_field}__isnull': False}).count()
        tables.append({'key': 'documents', 'label': '关联附件', 'count': doc_count})
        total += doc_count
    return total, doc_count, tables


def _preview_warnings(expanded, locked_through):
    warnings = []
    expanded_set = set(expanded)
    if locked_through:
        warnings.append(f'当前业务已锁账至 {locked_through}，强制清空将无视锁账日期并物理删除所选模块的全部历史记录。')
    if 'inventory' in expanded_set and 'purchases' not in expanded_set:
        received_pos = (
            models.PurchaseLine.all_objects.filter(
                Q(received_quantity__gt=0) | Q(pending_quantity__gt=0) | Q(returned_quantity__gt=0)
            )
            .values('purchase_id')
            .distinct()
            .count()
        )
        if received_pos:
            warnings.append(
                f'当前有 {received_pos} 张采购单存在已收货/待检/退货记录；单独清空库存会清除全部库存流水，'
                '但保留采购单原收货进度，建议同时清空「采购」与「收付款」以保持一致。'
            )
    if 'sales' in expanded_set and 'projects' not in expanded_set:
        pending = models.Project.all_objects.filter(pending_sale_id__isnull=False).count()
        if pending:
            warnings.append(f'单独清空销售将解除 {pending} 个售前项目的待签销售单关联。')
        linked_sales = models.SalesOrder.all_objects.filter(project_id__isnull=False).count()
        if linked_sales:
            warnings.append(
                f'当前有 {linked_sales} 张销售单已关联项目；单独清空销售会删除销售单及补充协议，'
                '原有项目及应收款仍保留。'
            )
    if 'finance' in expanded_set and 'inventory' not in expanded_set:
        linked_warranty = models.PurchaseWarranty.all_objects.filter(expense_id__isnull=False).count()
        if linked_warranty:
            warnings.append(
                f'当前有 {linked_warranty} 条采购质保记录关联了维修费用；清空收付款时将解除这些质保记录的费用关联。'
            )
    if 'sales' in expanded_set and 'finance' not in expanded_set:
        sale_docs = models.Document.all_objects.filter(sale_id__isnull=False)
        linked_rec = models.Reconciliation.all_objects.filter(document__in=sale_docs).count()
        if linked_rec:
            warnings.append(f'当前有 {linked_rec} 条业务对账单引用了销售附件；清空销售时将解除这些对账单的附件关联。')
        linked_inv = models.Invoice.all_objects.filter(Q(sale_id__isnull=False) | Q(document__in=sale_docs)).count()
        if linked_inv:
            warnings.append(f'当前有 {linked_inv} 条发票记录关联了销售单或销售附件；清空销售时将解除这些关联。')
    if 'hr' in expanded_set and 'finance' not in expanded_set:
        linked_pay_bank = models.BankMatch.all_objects.filter(payroll_period_id__isnull=False).count()
        if linked_pay_bank:
            warnings.append(f'当前有 {linked_pay_bank} 条银行工资核销记录；清空人力行政时将同步移除这些工资匹配记录。')
    if 'projects' in expanded_set and 'hr' not in expanded_set:
        linked_hr = models.HRRequest.all_objects.filter(project_id__isnull=False).count()
        if linked_hr:
            warnings.append(f'当前有 {linked_hr} 条人力行政申请关联了项目；清空项目执行时将解除这些申请的项目关联。')
    return warnings


def overview(user, selected=None):
    """返回全部可清空业务模块、实时记录数，以及所选模块的级联预览。"""
    require_role(user, ADMIN)
    chosen = normalize_modules(selected, allow_empty=True) if selected is not None else []
    locked_through = Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()
    items = []
    counts_by_key = {}
    for definition in MODULES:
        total, doc_count, tables = _module_counts(definition)
        expanded_self = expand_modules([definition['key']])
        counts_by_key[definition['key']] = (total, doc_count)
        items.append(
            {
                'key': definition['key'],
                'label': definition['label'],
                'description': definition['description'],
                'cascades': list(definition['cascades']),
                'expanded': expanded_self,
                'total': total,
                'documents': doc_count,
                'tables': tables,
            }
        )
    expanded = expand_modules(chosen) if chosen else []
    chosen_set = set(chosen)
    cascaded = [key for key in expanded if key not in chosen_set]
    return {
        'confirm_phrase': CONFIRM_PHRASE,
        'locked_through': str(locked_through) if locked_through else None,
        'preserved': list(PRESERVED),
        'modules': items,
        'preview': {
            'selected': chosen,
            'expanded': expanded,
            'cascaded': cascaded,
            'total_records': sum(counts_by_key[key][0] for key in expanded),
            'total_documents': sum(counts_by_key[key][1] for key in expanded),
            'warnings': _preview_warnings(expanded, locked_through) if expanded else [],
        },
    }


def _delete_table(cursor, model):
    table = connection.ops.quote_name(model._meta.db_table)
    cursor.execute(f'DELETE FROM {table}')
    return max(cursor.rowcount, 0)


def _delete_documents(cursor, owner_column):
    table = connection.ops.quote_name(models.Document._meta.db_table)
    column = connection.ops.quote_name(owner_column)
    cursor.execute(f'DELETE FROM {table} WHERE {column} IS NOT NULL')
    return max(cursor.rowcount, 0)


def _cleanup_files(storage, file_names):
    for name in file_names:
        if not name:
            continue
        try:
            storage.delete(name)
        except OSError:
            continue


def purge(actor, key, data):
    """管理员强制物理清空所选模块（含级联下游模块及关联附件），独占锁内原子提交并永久记入审计日志。"""
    require_role(actor, ADMIN)
    if not isinstance(data, dict):
        raise ValidationError('请提交 JSON 对象。')
    fields(data, {'modules', 'confirmed_modules', 'reason', 'confirm_text', 'password'})
    selected = [m for m in MODULE_ORDER if m in set(normalize_modules(data.get('modules'), field='modules'))]
    confirmed = normalize_modules(data.get('confirmed_modules'), field='confirmed_modules')
    expanded = expand_modules(selected)
    if set(confirmed) != set(expanded):
        missing = [MODULE_MAP[m]['label'] for m in expanded if m not in set(confirmed)]
        extra = [MODULE_MAP[m]['label'] for m in confirmed if m not in set(expanded)]
        parts = []
        if missing:
            parts.append(f'缺少必须级联清空的下游模块：{"、".join(missing)}')
        if extra:
            parts.append(f'包含多余的未关联模块：{"、".join(extra)}')
        raise Conflict(f'确认清空范围与依赖关系不一致（{"；".join(parts)}），请重新预览确认后再执行。')
    reason = text(data, 'reason')
    confirm_text = data.get('confirm_text')
    if not isinstance(confirm_text, str) or confirm_text.strip() != CONFIRM_PHRASE:
        raise ValidationError({'confirm_text': f'请输入“{CONFIRM_PHRASE}”以确认强制清空。'})
    password = data.get('password')
    if not isinstance(password, str) or not password:
        raise ValidationError({'password': '请输入当前管理员登录密码。'})

    canonical_payload = receipt_data(
        {
            'modules': selected,
            'confirmed_modules': expanded,
            'reason': reason,
            'confirm_text': CONFIRM_PHRASE,
            'password': password,
        }
    )

    def authorize(user):
        user.refresh_from_db()
        require_role(user, ADMIN)
        if not user.check_password(password):
            raise ValidationError({'password': '管理员密码不正确，请重新输入。'})

    def execute(user):
        cleared = set(expanded)
        cascaded = [m for m in expanded if m not in set(selected)]
        locked_through = Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()

        doc_filter = Q()
        if 'hr' in cleared:
            doc_filter |= Q(hr_request_id__isnull=False)
        if 'finance' in cleared:
            doc_filter |= Q(expense_claim_id__isnull=False)
        if 'purchases' in cleared:
            doc_filter |= Q(purchase_id__isnull=False)
        if 'sales' in cleared:
            doc_filter |= Q(sale_id__isnull=False)
        if 'projects' in cleared:
            doc_filter |= Q(project_id__isnull=False)
        if 'items' in cleared:
            doc_filter |= Q(item_id__isnull=False)
        file_names = (
            list(models.Document.all_objects.filter(doc_filter).exclude(file='').values_list('file', flat=True))
            if doc_filter
            else []
        )
        file_names += list(models.ChatMessage.objects.exclude(file='').values_list('file', flat=True))
        if 'finance' in cleared:
            # 收件目录的原文件和附件在同一个存储里，记录删掉后一并清理。
            file_names += list(models.InboxFile.objects.exclude(file='').values_list('file', flat=True))
        if 'partners' in cleared:
            file_names += [
                item['file']
                for items in models.MailMessage.all_objects.values_list('attachments', flat=True)
                for item in items
            ]
        storage = models.Document._meta.get_field('file').storage

        deleted_counts = {m: 0 for m in expanded}
        table_counts = {}
        deleted_documents = 0
        unlinked = {}
        snapshot_file = ''
        try:
            backup_dir = Path(settings.MEDIA_ROOT) / 'backups'
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = timezone.now().strftime('%Y%m%d-%H%M%S')
            snap_name = f'pre-purge-{stamp}-{uuid4().hex[:8]}.json'
            counts_before = {m: _module_counts(MODULE_MAP[m])[0] for m in expanded}
            payload_snap = {
                'created_at': timezone.now().isoformat(),
                'actor': user.username,
                'reason': reason,
                'selected_modules': selected,
                'expanded_modules': expanded,
                'counts_before': counts_before,
            }
            (backup_dir / snap_name).write_text(
                json.dumps(payload_snap, ensure_ascii=False, indent=2), encoding='utf-8'
            )
            snapshot_file = snap_name
        except OSError:
            logger.warning('清空前自动快照写入失败，继续执行清空操作。', exc_info=True)

        def record_delete(module_key, label, count):
            deleted_counts[module_key] += count
            if label and count:
                table_counts[label] = table_counts.get(label, 0) + count

        with connection.cursor() as cursor:
            for model in DERIVED_MODELS:
                _delete_table(cursor, model)

            if 'finance' in cleared:
                if 'purchases' in cleared:
                    record_delete('purchases', '快递与物流费', _delete_table(cursor, models.LogisticsExpense))
                else:
                    log_table = connection.ops.quote_name(models.LogisticsExpense._meta.db_table)
                    cursor.execute(
                        f'UPDATE {log_table} SET entry_id = NULL, company_expense_id = NULL, '
                        'payment_id = NULL, bank_record_id = NULL '
                        'WHERE entry_id IS NOT NULL OR company_expense_id IS NOT NULL '
                        'OR payment_id IS NOT NULL OR bank_record_id IS NOT NULL'
                    )
                    if cursor.rowcount > 0:
                        unlinked['logistics_finance'] = cursor.rowcount
                docs = _delete_documents(cursor, 'expense_claim_id')
                deleted_documents += docs
                record_delete('finance', '报销单附件', docs)
                for label, model in (
                    ('收件目录处理明细', models.InboxEntry),
                    ('收件目录收到的文件', models.InboxFile),
                    ('收件目录设置', models.InboxFolder),
                    ('总经理审批明细', models.BossApprovalLine),
                    ('总经理审批', models.BossApproval),
                    ('承兑汇票核销', models.BillMatch),
                    ('承兑汇票', models.AcceptanceBill),
                    ('银行匹配', models.BankMatch),
                    ('银行退回登记', models.BankOffset),
                    ('银行流水', models.BankRecord),
                    ('本公司银行账户', models.BankAccount),
                    ('员工报销单', models.ExpenseClaim),
                    ('进项票分配', models.InvoiceAllocation),
                    ('发票台账', models.Invoice),
                    ('公司日常费用', models.CompanyExpense),
                    ('补录收付凭证', models.PaymentEvidence),
                    ('收付款流水', models.Payment),
                    ('业务对账单', models.Reconciliation),
                    ('供应商月度对账登记', models.SupplierStatement),
                ):
                    record_delete('finance', label, _delete_table(cursor, model))
                if 'inventory' not in cleared:
                    warranty_table = connection.ops.quote_name(models.PurchaseWarranty._meta.db_table)
                    cursor.execute(f'UPDATE {warranty_table} SET expense_id = NULL WHERE expense_id IS NOT NULL')
                    if cursor.rowcount > 0:
                        unlinked['warranty_expenses'] = cursor.rowcount
                record_delete('finance', '应收应付与费用', _delete_table(cursor, models.Entry))

            if 'inventory' in cleared:
                record_delete('inventory', '采购质保记录', _delete_table(cursor, models.PurchaseWarranty))

            if 'bom' in cleared:
                record_delete('bom', '换版处置记录', _delete_table(cursor, models.RevisionDisposition))
            elif 'inventory' in cleared:
                disp_table = connection.ops.quote_name(models.RevisionDisposition._meta.db_table)
                cursor.execute(f'UPDATE {disp_table} SET move_id = NULL WHERE move_id IS NOT NULL')
                if cursor.rowcount > 0:
                    unlinked['revision_disposition_moves'] = cursor.rowcount

            if 'inventory' in cleared:
                for label, model in (
                    ('长周期件挪用批准', models.ReservationRelease),
                    ('盘点明细', models.StocktakeLine),
                    ('批量盘点单', models.StocktakeBatch),
                    ('单据冲回登记', models.StockReversal),
                    ('库存流水', models.StockMove),
                    ('领料单', models.IssueSlip),
                    ('库存余额', models.Stock),
                ):
                    record_delete('inventory', label, _delete_table(cursor, model))

            if 'purchases' in cleared:
                record_delete('purchases', '询价报价', _delete_table(cursor, models.InquiryQuote))
                record_delete('purchases', '询价明细', _delete_table(cursor, models.InquiryLine))
                record_delete('purchases', '询价比价单', _delete_table(cursor, models.Inquiry))
                record_delete('purchases', '供应商协议价', _delete_table(cursor, models.PriceAgreement))
                record_delete('purchases', '生产辅料', _delete_table(cursor, models.AuxiliaryPurchase))
                record_delete('purchases', '采购合同归档', _delete_table(cursor, models.PurchaseContractVersion))
                docs = _delete_documents(cursor, 'purchase_id')
                deleted_documents += docs
                record_delete('purchases', '采购附件', docs)
                record_delete('purchases', '采购明细', _delete_table(cursor, models.PurchaseLine))
                record_delete('purchases', '采购单', _delete_table(cursor, models.PurchaseOrder))

            if 'bom' in cleared:
                record_delete('bom', '工程换版记录', _delete_table(cursor, models.RevisionChange))
                record_delete('bom', '标准单元模板明细', _delete_table(cursor, models.UnitTemplateLine))
                record_delete('bom', '标准单元模板', _delete_table(cursor, models.UnitTemplate))
                record_delete('bom', 'BOM 明细', _delete_table(cursor, models.BOMLine))

            if 'sales' in cleared:
                record_delete('sales', '补充协议', _delete_table(cursor, models.ContractAmendment))
                if 'finance' not in cleared:
                    rec_table = connection.ops.quote_name(models.Reconciliation._meta.db_table)
                    inv_table = connection.ops.quote_name(models.Invoice._meta.db_table)
                    doc_table = connection.ops.quote_name(models.Document._meta.db_table)
                    cursor.execute(
                        f'UPDATE {rec_table} SET document_id = NULL '
                        f'WHERE document_id IN (SELECT id FROM {doc_table} WHERE sale_id IS NOT NULL)'
                    )
                    if cursor.rowcount > 0:
                        unlinked['reconciliation_documents'] = cursor.rowcount
                    cursor.execute(f'UPDATE {inv_table} SET sale_id = NULL WHERE sale_id IS NOT NULL')
                    inv_unlinked = max(cursor.rowcount, 0)
                    cursor.execute(
                        f'UPDATE {inv_table} SET document_id = NULL '
                        f'WHERE document_id IN (SELECT id FROM {doc_table} WHERE sale_id IS NOT NULL)'
                    )
                    inv_unlinked += max(cursor.rowcount, 0)
                    if inv_unlinked > 0:
                        unlinked['invoice_sales'] = inv_unlinked
                docs = _delete_documents(cursor, 'sale_id')
                deleted_documents += docs
                record_delete('sales', '销售附件', docs)
                released = models.Project.all_objects.filter(pending_sale_id__isnull=False).update(pending_sale=None)
                if released:
                    unlinked['pending_sales'] = released
                record_delete('sales', '销售单', _delete_table(cursor, models.SalesOrder))

            if 'hr' in cleared:
                if 'finance' not in cleared:
                    bm_table = connection.ops.quote_name(models.BankMatch._meta.db_table)
                    cursor.execute(
                        f'DELETE FROM {bm_table} WHERE payroll_period_id IS NOT NULL AND reversal_of_id IS NOT NULL'
                    )
                    bm_del = max(cursor.rowcount, 0)
                    cursor.execute(f'DELETE FROM {bm_table} WHERE payroll_period_id IS NOT NULL')
                    bm_del += max(cursor.rowcount, 0)
                    if bm_del > 0:
                        unlinked['payroll_bank_matches'] = bm_del
                for label, model in (
                    ('月度工资明细', models.HRPayrollItem),
                    ('月度工资周期', models.HRPayrollPeriod),
                    ('员工薪资方案', models.HRCompensationProfile),
                    ('月度考勤明细', models.HRAttendanceRecord),
                    ('月度考勤周期', models.HRAttendancePeriod),
                    ('年度年假额度', models.HRLeaveQuota),
                    ('调休调账记录', models.HRCompOffAdjustment),
                ):
                    record_delete('hr', label, _delete_table(cursor, model))
                docs = _delete_documents(cursor, 'hr_request_id')
                deleted_documents += docs
                record_delete('hr', '人力行政附件', docs)
                record_delete('hr', '人力行政历史申请', _delete_table(cursor, models.HRRequest))
            elif 'projects' in cleared:
                hr_table = connection.ops.quote_name(models.HRRequest._meta.db_table)
                cursor.execute(f'UPDATE {hr_table} SET project_id = NULL WHERE project_id IS NOT NULL')
                if cursor.rowcount > 0:
                    unlinked['hr_request_projects'] = cursor.rowcount

            if 'projects' in cleared:
                record_delete('projects', '任务提醒', _delete_table(cursor, models.TaskNotice))
                record_delete('projects', '员工工时草稿', _delete_table(cursor, models.TimeDraft))
                record_delete('projects', '工时记录', _delete_table(cursor, models.TimeEntry))
                _delete_table(cursor, models.Task.co_assignees.through)
                record_delete('projects', '交付验收整改清单', _delete_table(cursor, models.DeliveryPunchItem))
                record_delete('projects', '项目任务', _delete_table(cursor, models.Task))
                record_delete('projects', '交付记录', _delete_table(cursor, models.Delivery))
                docs = _delete_documents(cursor, 'project_id')
                deleted_documents += docs
                record_delete('projects', '项目附件', docs)
                _delete_table(cursor, models.Project.members.through)
                record_delete('projects', '项目', _delete_table(cursor, models.Project))

            if 'items' in cleared:
                docs = _delete_documents(cursor, 'item_id')
                deleted_documents += docs
                record_delete('items', '物料图纸附件', docs)
                record_delete('items', '物料', _delete_table(cursor, models.Item))

            if 'partners' in cleared:
                record_delete('partners', '收款账号变更登记', _delete_table(cursor, models.PartnerBankChange))
                record_delete('partners', '客户和供应商来信', _delete_table(cursor, models.MailMessage))
                record_delete('partners', '往来单位', _delete_table(cursor, models.Partner))

        total_deleted = sum(deleted_counts.values())
        resource_target = 'all' if len(expanded) == len(MODULE_ORDER) else ','.join(expanded)
        audit_entry = AuditLog.objects.create(
            actor=user,
            operation=OPERATION,
            resource=f'module:{resource_target}',
            detail={
                'selected_modules': [MODULE_MAP[m]['label'] for m in selected],
                'cleared_modules': [MODULE_MAP[m]['label'] for m in expanded],
                'cascaded_modules': [MODULE_MAP[m]['label'] for m in cascaded],
                'reason': reason,
                'total_deleted': total_deleted,
                'deleted_documents': deleted_documents,
                'deleted_counts': deleted_counts,
                'table_counts': table_counts,
                **({'unlinked': unlinked} if unlinked else {}),
                **({'locked_through': str(locked_through)} if locked_through else {}),
                **({'snapshot_file': snapshot_file} if snapshot_file else {}),
            },
        )
        if file_names:
            transaction.on_commit(lambda: _cleanup_files(storage, file_names))
        return {
            'selected_modules': selected,
            'cleared_modules': expanded,
            'cascaded_modules': cascaded,
            'total_deleted': total_deleted,
            'deleted_documents': deleted_documents,
            'deleted_counts': deleted_counts,
            'table_counts': table_counts,
            'unlinked': unlinked,
            'snapshot_file': snapshot_file,
            'audit_id': audit_entry.pk,
        }

    return perform(
        actor=actor,
        key=key,
        operation=OPERATION,
        payload=canonical_payload,
        authorize=authorize,
        execute=execute,
    )
