"""Spreadsheet output from authorized API representations; never query around permissions."""

import csv
import io
import json
import re
from decimal import Decimal

from django.http import HttpResponse
from openpyxl import Workbook
from rest_framework.exceptions import ValidationError

MAX_EXPORT = 20000


def check_export_size(rows):
    """导出上限按表格行数计；带明细的单据按展开后的行数，接口在序列化前用同一口径预检。"""
    if rows > MAX_EXPORT:
        raise ValidationError(f'一次最多导出 {MAX_EXPORT} 行，请缩小筛选范围。')


LABELS = {
    'payment_due_date': '付款到期日',
    'agreed_payment_date': '约定付款日',
    'payment_term': '采购账期',
    'payment_days': '月结天数',
    'payment_schedule': '未结到期明细',
    'due_amount': '当前到期金额',
    'business_date': '业务日期',
    'issued_on': '领料日期',
    'received_date': '实际合格收货日期',
    'last_received_date': '最近入库日期',
    'next_delivery_date': '最近待到货日',
    'material_requirements': '交付配套快照',
    'evidence': '关联凭证记录',
    'pending_quantity': '隔离待处理数量',
    'original_contract_amount': '原签约金额',
    'method': '结算方式',
    'account': '账户标识',
    'reference': '银行流水号',
    'document': '凭证ID',
    'brand': '品牌',
    'purchase_url': '购买链接',
    'safety_stock': '安全库存',
    'replace_quantity': '待补发数量',
    'part_type': '物料类别',
    'product_category': '产品编码类别',
    'drawing_number': '图号',
    'drawing_revision': '图档版本',
    'required_date': '需求日期',
    'application_date': '申请日期',
    'applicant': '申请人',
    'assembly_unit': '单元',
    'batch_no': '计划交付批次',
    'id': '记录ID',
    'code': '编号',
    'name': '名称',
    'status': '状态',
    'kind': '类型',
    'project': '项目ID',
    'project_name': '项目名称',
    'project_code': '项目编号',
    'customer': '客户ID',
    'customer_name': '客户名称',
    'project_type': '项目类型',
    'requires_delivery': '需交付验收',
    'supplier': '供应商ID',
    'supplier_name': '供应商名称',
    'manager': '负责人',
    'manager_name': '负责人姓名',
    'item': '物料ID',
    'item_code': '物料编码',
    'item_name': '物料名称',
    'unit': '单位',
    'specification': '规格',
    'quantity': '数量',
    'location': '库位',
    'amount': '金额',
    'unit_price': '含税单价',
    'unit_cost': '单位成本',
    'value': '库存金额',
    'due_date': '到期日',
    'date': '日期',
    'title': '标题',
    'note': '说明',
    'reason': '原因',
    'is_active': '启用',
    'amounts_visible': '可查看金额',
    'can_transfer': '可转交负责人',
    'contact': '联系人',
    'phone': '电话',
    'email': '邮箱',
    'address': '地址',
    'created_at': '创建时间',
    'updated_at': '更新时间',
    'requirements': '需求说明',
    'equipment_quantity': '设备数量',
    'warranty_months': '质保月数',
    'members': '成员ID',
    'quote_amount': '报价金额',
    'contract_amount': '合同金额',
    'contract_date': '签约日期',
    'kickoff_date': '项目启动日期',
    'contract_number': '合同编号',
    'tax_id': '税号',
    'bank_name': '开户行',
    'bank_account': '银行账号',
    'invoice_type': '默认发票类型',
    'delivery_cost': '交付实绩成本',
    'service_cost': '质保售后成本',
    'forecast_cost': '预计完工成本',
    'gross_profit': '实绩毛利',
    'gross_margin_pct': '实绩毛利率%',
    'projected_margin_pct': '预计毛利率%',
    'risk_level': '风险灯',
    'actual_cost': '实际成本',
    'committed_cost': '在途采购',
    'estimate_materials': '报价测算材料',
    'estimate_labor': '报价测算人工',
    'estimate_expenses': '报价测算费用',
    'estimate_total': '报价测算合计',
    'estimated_margin': '测算毛利率%',
    'estimated_by_name': '测算人',
    'estimated_cost': '报价测算成本',
    'trigger_label': '起算事件',
    'trigger_days': '事件后天数',
    'planned_date': '预计收款日',
    'triggered_on': '起算日期',
    'awaiting_trigger': '待起算',
    'budget': '预算',
    'occupied_cost': '实际与在途',
    'warnings': '提示',
    'receivable': '待收款',
    'payable': '待付款',
    'overdue_receivable': '逾期待收款',
    'overdue_payable': '逾期待付款',
    'refund_out': '待退客户款',
    'refund_in': '待收退款',
    'over_budget': '超预算',
    'overdue': '交付逾期',
    'unbudgeted': '未设置预算',
    'lines': '明细',
    'balance': '余额',
    'paid': '已付或已收',
    'credit_amount': '抵减金额',
    'task': '任务ID',
    'task_title': '任务',
    'slip': '领料单ID',
    'slip_code': '领料单号',
    'recipient': '领料人',
    'line_count': '明细行数',
    'items_summary': '物料',
    'reversal_label': '冲回状态',
    'reversal_reason': '冲回原因',
    'reversed_at': '冲回时间',
    'reversed_by_name': '冲回人',
    'replaces_code': '改正自原单',
    'replacement_code': '重新领料单号',
    'discipline': '负责专业代码',
    'discipline_label': '负责专业',
    'supervisor': '负责主管ID',
    'supervisor_name': '负责主管',
    'task_supervisors': '项目专业主管对应ID',
    'supervisor_revision': '主管设置版本',
    'can_confirm': '可确认任务',
    'can_record_time': '可登记工时',
    'completed_date': '实际完成日期',
    'completed_at': '完成提交时间',
    'started_date': '实际开始日期',
    'started_at': '开始登记时间',
    'logged_hours': '已登记净工时（小时）',
    'time_entry_count': '工时流水条数（含冲销）',
    'archived': '已移至已删除记录',
    'elapsed_days': '任务历时（自然日，含首尾日）',
    'schedule_variance_days': '计划偏差天数（正数延期、负数提前）',
    'user': '用户ID',
    'user_name': '用户姓名',
    'hours': '工时',
    'assignee': '执行人ID',
    'assignees': '全部执行人ID',
    'assignee_name': '执行人',
    'milestone': '里程碑节点代码',
    'milestone_label': '里程碑节点',
    'stage_label': '项目阶段',
    'system_managed': '业务自动同步',
    'shipped_date': '发货日期',
    'accepted_date': '验收日期',
    'warranty_until': '质保截止',
    'line_id': '明细ID',
    'received_quantity': '已收数量',
    'cancelled_quantity': '已取消数量',
    'returned_quantity': '已退数量',
    'bom_line': 'BOM行ID',
    'record_type': '行类型',
    # 收付款、对账、工时、领料等导出里的其余数据列，与页面列名一致。
    'partner_name': '往来单位',
    'purchase': '采购单ID',
    'purchase_code': '采购单号',
    'original_po': '原PO号',
    'purchase_line': '采购明细ID',
    'paid_amount': '已收付金额',
    'prepaid_excess': '超额预付',
    'cash_amount': '资金收支',
    'cancelled': '已取消',
    'entry': '款项ID',
    'entry_title': '款项',
    'reconciliation': '对账单ID',
    'reconciliation_code': '对账单号',
    'bank_matched': '银行核对',
    'bank': '银行流水ID',
    'payment': '收付款ID',
    'reversal_of': '冲销原记录ID',
    'reversed_by': '冲销记录ID',
    'correction_of': '更正原记录ID',
    'stock': '库存ID',
    'remark': '备注',
    'created_by': '经办人ID',
    'created_by_name': '经办人',
    'reversed': '已反审冲回',
    'submitted_by_name': '提交人',
    'returned_action': '退回方式',
    'returned_note': '退回说明',
    'returned_reason': '退回原因',
    'hourly_cost': '小时成本（元）',
    'cost': '工时成本',
    'installer_name': '安装人',
    'acceptor_name': '验收人',
    'stage': '批次进度',
    'delivery': '交付批次ID',
    'description': '完成要求',
    'service_date': '售后日期',
    'change_note': '变更说明',
    'member_names': '项目成员',
    'task_total': '任务总数',
    'task_done': '已完成任务',
    'task_overdue': '逾期任务',
    'close_reason': '结项说明',
    'bom_quantity': 'BOM需求数量',
    'needs_review': '待复核',
    'remaining_amount': '剩余金额',
    'counterparty': '对方户名',
    'void_reason': '作废原因',
    'settlement_month': '结算月份',
    'counterparty_balance': '对方确认余额',
    'difference': '对账差异',
    'approved_amount': '核准金额',
    'basis': '核对依据',
    'confirmed_name': '确认人',
    'confirmed_at': '确认时间',
    'size': '文件大小（字节）',
    'supplier_credit': '退货冲减货款',
    'cost_reason': '变更原因',
    'revision_role': '换版来源',
    'revision_pending': '换版待确认',
    'revision_from': '原物料编码',
    'revision_from_name': '原物料名称',
    'project_status': '项目状态',
    'source': '来源',
    'sale': '销售单ID',
    'category': '附件类别',
    'original_name': '原文件名',
    'sha256': '校验摘要',
    'valid': '当前有效',
    'message': '通知内容',
    'read_at': '已读时间',
    'matches': '已核对流水',
    'returns': '关联退回流水',
    'expected_date': '预计日期',
}


# 纯数字（含负号）不是公式，不需要防注入前缀；其余以 = + - @ 开头的文本仍按公式风险转义。
NUMBER = re.compile(r'-?\d{1,18}(\.\d{1,6})?')
# xlsx 里按数值写入的金额和数量列。编码、账号、流水号即使全是数字也保持文本，避免丢前导零或变成科学计数。
NUMERIC_KEYS = {
    'logged_hours',
    'time_entry_count',
    'elapsed_days',
    'schedule_variance_days',
    'amount',
    'approved_amount',
    'actual_cost',
    'balance',
    'budget',
    'cancelled_quantity',
    'cash_amount',
    'committed_cost',
    'estimate_materials',
    'estimate_labor',
    'estimate_expenses',
    'estimate_total',
    'estimated_cost',
    'contract_amount',
    'cost',
    'counterparty_balance',
    'credit_amount',
    'difference',
    'due_amount',
    'equipment_quantity',
    'hourly_cost',
    'hours',
    'occupied_cost',
    'original_contract_amount',
    'overdue_payable',
    'overdue_receivable',
    'paid',
    'paid_amount',
    'payable',
    'pending_quantity',
    'quantity',
    'quote_amount',
    'receivable',
    'received_quantity',
    'refund_in',
    'refund_out',
    'remaining_amount',
    'replace_quantity',
    'returned_quantity',
    'safety_stock',
    'size',
    'supplier_credit',
    'unit_cost',
    'unit_price',
    'value',
    'warranty_months',
}


def cell(value):
    if value is None:
        return ''
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    elif isinstance(value, bool):
        value = '是' if value else '否'
    else:
        value = str(value)
    if NUMBER.fullmatch(value):
        return value
    # Prevent spreadsheet formula execution, including leading whitespace/control characters.
    if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')):
        value = "'" + value
    return value


def spreadsheet_number(value):
    """金额、数量列写成数值便于求和；Excel 只有 15 位有效数字，超出的仍存文本，不损失精度。"""
    if not NUMBER.fullmatch(value) or len(value.lstrip('-').replace('.', '').lstrip('0')) > 15:
        return value
    return Decimal(value)


def document(
    name, headers, rows, file_format='csv', numeric=(), *, sheet_name='数据', extra_sheets=(), text_columns=()
):
    if file_format not in {'csv', 'xlsx'}:
        raise ValidationError({'file_format': '请选择 csv 或 xlsx。'})
    total_rows = len(rows) + sum(len(s_rows) for _, _, s_rows, _ in extra_sheets)
    check_export_size(total_rows)
    if file_format == 'csv':
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows([[cell(v) for v in row] for row in rows])
        content = ('\ufeff' + output.getvalue()).encode('utf-8')
        content_type = 'text/csv; charset=utf-8'
    else:
        book = Workbook(write_only=True)
        for title, s_headers, s_rows, s_numeric in [(sheet_name, headers, rows, numeric), *extra_sheets]:
            sheet = book.create_sheet(title)
            for letter in text_columns:
                sheet.column_dimensions[letter].number_format = '@'
            sheet.append(s_headers)
            for row in s_rows:
                values = [cell(v) for v in row]
                sheet.append(
                    [spreadsheet_number(value) if index in s_numeric else value for index, value in enumerate(values)]
                )
        output = io.BytesIO()
        book.save(output)
        content = output.getvalue()
        content_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    response = HttpResponse(content, content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{name}.{file_format}"'
    response['Cache-Control'] = 'no-store'
    return response


def export_rows(name, rows, file_format='csv', fields=None, exclude=()):
    flattened = []
    for row in rows:
        if 'project_type' in row:
            from ..models import Project

            row = {**row, 'project_type': Project.Type(row['project_type']).label}
        if isinstance(row.get('lines'), list):
            parent = {key: value for key, value in row.items() if key != 'lines'}
            flattened.extend(
                {**parent, **{('line_id' if key == 'id' else key): value for key, value in line.items()}}
                for line in row['lines'] or [{}]
            )
        else:
            flattened.append(row)
    if any('cost_reason' in row for row in flattened):
        # 与页面、导入模板用同一套中文选项，导出的内容可以直接填回模板。
        from .cost_reasons import LABELS as REASONS

        flattened = [
            {**row, 'cost_reason': REASONS.get(row['cost_reason'], '')} if 'cost_reason' in row else row
            for row in flattened
        ]
    rows = flattened
    keys = list(dict.fromkeys(key for row in rows for key in row)) if rows else list(fields or [])
    # 行数据里由 to_representation 追加的按钮显隐等内部键不在 fields 里，只能按键名剔除。
    keys = [key for key in keys if key not in exclude]
    return document(
        name,
        ['计划完成日期' if name in {'task', 'tasks'} and key == 'due_date' else LABELS.get(key, key) for key in keys],
        [[row.get(key) for key in keys] for row in rows],
        file_format,
        numeric={index for index, key in enumerate(keys) if key in NUMERIC_KEYS},
    )
