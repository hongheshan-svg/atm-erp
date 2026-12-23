"""企业微信月度考勤导入、差异自动核对、人事核销与月度锁账服务。"""

import csv
import hashlib
import io
import re
from calendar import monthrange
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.core import signing
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    HR_ADMINS,
    HR_SUMMARY_READERS,
    MANAGERS,
    has_role,
    reports_allowed,
    require_role,
    roles,
)

from ..models import HRAttendancePeriod, HRAttendanceRecord, HRLeaveQuota, HRPayrollPeriod
from . import hr_quota, layouts, tabular
from .bom_import import MAX_BYTES
from .common import audit, fields, identity, number, save, text
from .hr_quota import person_label

PREVIEW_SALT = 'hr-attendance-import-v1'
PREVIEW_MAX_AGE = 1800
MAX_ROWS = 1000
MAX_COLS = 50
ZERO_1 = Decimal('0.0')
ROLE_LABELS = dict(User.Role.choices)
PERIOD_STATUS_LABELS = dict(HRAttendancePeriod.Status.choices)
REVIEW_STATUS_LABELS = dict(HRAttendanceRecord.ReviewStatus.choices)

TEMPLATE_HEADERS = [
    '系统账号',
    '员工姓名',
    '部门',
    '应出勤天数',
    '实际出勤天数',
    '迟到次数',
    '迟到时长(分钟)',
    '早退次数',
    '早退时长(分钟)',
    '缺卡次数',
    '旷工天数',
    '年假(天)',
    '事假(天)',
    '病假(天)',
    '调休(天)',
    '其他带薪假(天)',
    '出差(天)',
    '外出(天)',
    '工作日加班费(小时)',
    '休息日加班费(小时)',
    '节假日加班费(小时)',
    '加班转调休(小时)',
    '备注',
]

# 企业微信月度汇总表常见列名与标准模板别名（规范化去空格/括号差异后匹配）
COLUMN_ALIASES = {
    'source_account': (
        '系统账号',
        '账号',
        '帐号',
        '企业微信账号',
        '企业微信帐号',
        '员工账号',
        '员工帐号',
        '用户名',
        '工号',
        'userid',
        'username',
    ),
    'source_name': ('员工姓名', '姓名', '成员', '成员姓名', '员工', 'name'),
    'department': ('部门', '所属部门', '主部门'),
    'scheduled_days': ('应出勤天数', '应打卡天数', '应出勤(天)', '应打卡(天)', '应出勤'),
    'actual_days': ('实际出勤天数', '正常天数', '实际打卡天数', '出勤天数', '实际出勤(天)', '实际出勤'),
    'late_count': ('迟到次数', '迟到(次)', '迟到'),
    'late_minutes': ('迟到时长(分钟)', '迟到时长', '迟到分钟', '迟到分钟数'),
    'early_leave_count': ('早退次数', '早退(次)', '早退'),
    'early_leave_minutes': ('早退时长(分钟)', '早退时长', '早退分钟', '早退分钟数'),
    'missing_card_count': ('缺卡次数', '漏打卡次数', '缺卡(次)', '缺卡'),
    'absent_days': ('旷工天数', '旷工(天)', '旷工', '旷工次数'),
    'annual_leave_days': ('年假(天)', '年假天数', '年假'),
    'personal_leave_days': ('事假(天)', '事假天数', '事假'),
    'sick_leave_days': ('病假(天)', '病假天数', '病假'),
    'comp_leave_days': ('调休(天)', '调休天数', '调休假(天)', '调休假', '调休'),
    'other_leave_days': (
        '其他带薪假(天)',
        '其他请假(天)',
        '其他假(天)',
        '婚假(天)',
        '产假(天)',
        '陪产假(天)',
        '丧假(天)',
    ),
    'business_trip_days': ('出差(天)', '出差天数', '出差'),
    'outing_days': ('外出(天)', '外出天数', '外勤(天)', '外勤天数', '外出', '外勤'),
    'overtime_workday_hours': (
        '工作日加班费(小时)',
        '工作日加班(小时)',
        '工作日加班时长(小时)',
        '工作日加班时长',
        '工作日加班-计加班费',
        '工作日加班',
    ),
    'overtime_weekend_hours': (
        '休息日加班费(小时)',
        '休息日加班(小时)',
        '休息日加班时长(小时)',
        '休息日加班时长',
        '周末加班(小时)',
        '休息日加班-计加班费',
        '休息日加班',
    ),
    'overtime_holiday_hours': (
        '节假日加班费(小时)',
        '法定节假日加班(小时)',
        '节假日加班(小时)',
        '节假日加班时长(小时)',
        '节假日加班时长',
        '节假日加班-计加班费',
        '节假日加班',
    ),
    'overtime_comp_hours': (
        '加班转调休(小时)',
        '转调休加班(小时)',
        '加班转调休时长',
        '加班转调休',
        '调休加班(小时)',
        '计调休加班(小时)',
    ),
    'overtime_total_hours': (
        '加班时长(小时)',
        '加班时长',
        '审批加班时长',
        '加班总时长',
        '总加班时长(小时)',
        '加班(小时)',
    ),
    'raw_remark': ('备注', '异常说明', '说明'),
}

FOREIGN_COLUMNS = [
    {
        'key': key,
        'label': names[0],
        'required': '必填' if key in {'source_name', 'scheduled_days'} else '',
        'repeat': key == 'other_leave_days',
        'hint': {
            'source_account': 'ERP 登录账号；不是身份证号',
            'scheduled_days': '当月应出勤天数，全员相同时可以整份统一填写',
            'other_leave_days': '婚假、产假、丧假等带薪假，可以多列，系统会相加',
            'overtime_total_hours': '没有区分工作日、休息日、节假日时的加班总时长',
            'overtime_comp_hours': '转成调休、不发加班费的加班时长',
        }.get(key, ''),
    }
    for key, names in COLUMN_ALIASES.items()
]
SUMMARY_SKIP_PREFIXES = ('合计', '总计', '统计', '汇总', '制表', '导出')
HOUR_MIN_RE = re.compile(r'^(?:(\d+(?:\.\d+)?)\s*(?:小时|时|h))?\s*(?:(\d+(?:\.\d+)?)\s*(?:分钟|分|min|m))?$', re.I)
NUM_UNIT_RE = re.compile(r'^(-?\d+(?:\.\d+)?)\s*(?:天|次|小时|时|分钟|分|d|h|m)?$', re.I)


def parse_month(raw_month):
    if not raw_month:
        today = timezone.localdate()
        return (
            today.strftime('%Y-%m'),
            date(today.year, today.month, 1),
            date(today.year, today.month, monthrange(today.year, today.month)[1]),
        )
    if not isinstance(raw_month, str) or len(raw_month) != 7 or raw_month[4] != '-':
        raise ValidationError({'month': '请按 YYYY-MM 格式填写考勤月份。'})
    try:
        year, month_num = int(raw_month[:4]), int(raw_month[5:7])
        last_day = monthrange(year, month_num)[1]
        return raw_month, date(year, month_num, 1), date(year, month_num, last_day)
    except (ValueError, TypeError) as exc:
        raise ValidationError({'month': '请按 YYYY-MM 格式填写有效考勤月份。'}) from exc


def _normalize_header(raw):
    if raw is None:
        return ''
    text_val = str(raw).strip()
    text_val = text_val.replace('（', '(').replace('）', ')').replace('\n', '').replace('\r', '')
    text_val = re.sub(r'\s+', '', text_val)
    return text_val.lower()


def _build_alias_lookup():
    lookup = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            lookup[_normalize_header(alias)] = field_name
    return lookup


ALIAS_LOOKUP = _build_alias_lookup()


def _parse_decimal(raw, *, mode='day'):
    if raw is None:
        return ZERO_1
    if isinstance(raw, (int, float, Decimal)):
        val = Decimal(str(raw))
        if not val.is_finite() or val < 0:
            raise ValidationError(f'考勤数值不能为负数：{raw}')
        return val.quantize(Decimal('0.1'))
    s = str(raw).strip()
    if not s or s in {'-', '--', '无', 'N/A', 'n/a'}:
        return ZERO_1
    s_clean = s.replace(',', '').replace(' ', '')
    if mode == 'hour':
        m = HOUR_MIN_RE.match(s_clean)
        if m and (m.group(1) or m.group(2)):
            h = Decimal(m.group(1) or '0')
            mins = Decimal(m.group(2) or '0')
            return (h + mins / Decimal('60')).quantize(Decimal('0.1'))
    m2 = NUM_UNIT_RE.match(s_clean)
    if m2:
        try:
            val = Decimal(m2.group(1))
        except InvalidOperation as exc:
            raise ValidationError(f'无法解析考勤数值：{raw}') from exc
        if not val.is_finite() or val < 0:
            raise ValidationError(f'考勤数值不能为负数：{raw}')
        if mode == 'hour' and ('分' in s_clean or s_clean.lower().endswith('m')) and '时' not in s_clean:
            val = val / Decimal('60')
        return val.quantize(Decimal('0.1'))
    raise ValidationError(f'无法解析考勤数值：{raw}')


def _parse_int(raw, *, mode='count'):
    if raw is None:
        return 0
    if isinstance(raw, (int, float, Decimal)):
        val = Decimal(str(raw))
        if not val.is_finite() or val < 0:
            raise ValidationError(f'考勤次数/分钟数不能为负数：{raw}')
        return int(val.quantize(Decimal('1')))
    s = str(raw).strip()
    if not s or s in {'-', '--', '无', 'N/A', 'n/a'}:
        return 0
    s_clean = s.replace(',', '').replace(' ', '')
    if mode == 'minute':
        m = HOUR_MIN_RE.match(s_clean)
        if m and (m.group(1) or m.group(2)):
            h = Decimal(m.group(1) or '0')
            mins = Decimal(m.group(2) or '0')
            return int((h * Decimal('60') + mins).quantize(Decimal('1')))
    m2 = NUM_UNIT_RE.match(s_clean)
    if m2:
        val = Decimal(m2.group(1))
        if not val.is_finite() or val < 0:
            raise ValidationError(f'考勤次数/分钟数不能为负数：{raw}')
        return int(val.quantize(Decimal('1')))
    raise ValidationError(f'无法解析考勤整数：{raw}')


def _read_table_rows(upload):
    if upload is None or not hasattr(upload, 'read'):
        raise ValidationError({'file': '请选择企业微信导出的 XLSX/CSV 考勤文件或标准模板文件。'})
    content = upload.read(MAX_BYTES + 1)
    if not content or len(content) > MAX_BYTES:
        raise ValidationError({'file': '文件不能为空且不能超过 5 MB。'})
    suffix = Path(upload.name or '').suffix.lower()
    try:
        if suffix == '.csv':
            rows = []
            for idx, row in enumerate(csv.reader(io.StringIO(content.decode('utf-8-sig')), strict=True)):
                if idx > MAX_ROWS:
                    raise ValidationError({'file': f'一次最多导入 {MAX_ROWS} 行考勤数据。'})
                rows.append(row[:MAX_COLS])
        elif suffix == '.xlsx':
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            try:
                sheet = book.worksheets[0]
                rows = []
                for idx, row in enumerate(sheet.iter_rows(values_only=True)):
                    if idx > MAX_ROWS:
                        raise ValidationError({'file': f'一次最多导入 {MAX_ROWS} 行考勤数据。'})
                    rows.append([cell for cell in list(row)[:MAX_COLS]])
            finally:
                book.close()
        else:
            raise ValidationError({'file': '仅支持 UTF-8 CSV 或 XLSX 考勤文件。'})
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(
            {'file': '表格损坏、加密或格式不支持，请重新从企业微信导出 XLSX/CSV 或下载标准模板。'}
        ) from exc

    if not rows:
        raise ValidationError({'file': '表格为空，未读取到考勤数据。'})
    return content, rows


def _detect_columns(rows):
    """自动扫描前 10 行定位表头（支持企业微信多行表头与标准模板）。"""
    best = None
    scan_limit = min(len(rows), 10)
    for row_idx in range(scan_limit):
        row = rows[row_idx]
        mapping = {}
        other_leave_cols = []
        for col_idx, cell in enumerate(row):
            norm = _normalize_header(cell)
            if not norm:
                continue
            matched = ALIAS_LOOKUP.get(norm)
            if not matched and '年假' in norm:
                matched = 'annual_leave_days'
            elif not matched and '事假' in norm:
                matched = 'personal_leave_days'
            elif not matched and '病假' in norm:
                matched = 'sick_leave_days'
            elif not matched and '调休' in norm and '加班' not in norm:
                matched = 'comp_leave_days'
            elif not matched and any(k in norm for k in ('婚假', '产假', '陪产假', '丧假', '育儿假', '其他带薪假')):
                matched = 'other_leave_days'
            elif not matched and '转调休' in norm and '加班' in norm:
                matched = 'overtime_comp_hours'
            elif not matched and '工作日' in norm and '加班' in norm:
                matched = 'overtime_workday_hours'
            elif not matched and any(k in norm for k in ('休息日', '周末')) and '加班' in norm:
                matched = 'overtime_weekend_hours'
            elif not matched and '节假日' in norm and '加班' in norm:
                matched = 'overtime_holiday_hours'
            if matched == 'other_leave_days':
                other_leave_cols.append(col_idx)
            elif matched and matched not in mapping:
                mapping[matched] = col_idx

        # 兼容企业微信 2 行合并表头（下一行放具体子列名）
        data_start = row_idx + 1
        if row_idx + 1 < scan_limit and ('source_name' in mapping or 'source_account' in mapping):
            sub_row = rows[row_idx + 1]
            sub_hits = 0
            sub_map = dict(mapping)
            sub_other = list(other_leave_cols)
            for col_idx, cell in enumerate(sub_row):
                norm = _normalize_header(cell)
                if not norm:
                    continue
                matched = ALIAS_LOOKUP.get(norm)
                if matched:
                    sub_hits += 1
                    if matched == 'other_leave_days':
                        if col_idx not in sub_other:
                            sub_other.append(col_idx)
                    elif matched not in sub_map:
                        sub_map[matched] = col_idx
            if sub_hits >= 2:
                mapping = sub_map
                other_leave_cols = sub_other
                data_start = row_idx + 2

        has_identity = 'source_account' in mapping or 'source_name' in mapping
        metric_count = len(set(mapping.keys()) - {'source_account', 'source_name', 'department', 'raw_remark'})
        if has_identity and metric_count >= 2:
            score = metric_count + (1 if 'source_account' in mapping else 0) + (1 if 'source_name' in mapping else 0)
            if best is None or score > best['score']:
                is_template = [_normalize_header(c) for c in row[: len(TEMPLATE_HEADERS)]] == [
                    _normalize_header(c) for c in TEMPLATE_HEADERS
                ]
                best = {
                    'score': score,
                    'mapping': mapping,
                    'other_leave_cols': other_leave_cols,
                    'data_start': data_start,
                    'source_format': 'standard_template' if is_template else 'wecom_monthly',
                }

    if not best:
        raise ValidationError(
            {
                'file': (
                    '未识别到有效考勤表头：表格须包含「账号/姓名」列及至少两项出勤/假勤/加班统计列'
                    '（支持企业微信月度汇总表或下载系统标准模板）。'
                )
            }
        )
    return best


def _analyze_row(month_str, employee_id, data_row, used_generic_overtime=False, doubts=()):
    findings = list(doubts)
    needs_review = bool(findings)
    year = int(month_str[:4])

    if used_generic_overtime and data_row['overtime_workday_hours'] > ZERO_1:
        findings.append(
            '企微原表未区分加班倍率，已暂归入工作日加班费（1.5倍），如需拆分休息日/节假日或转调休请在核销中调整。'
        )
    if data_row['absent_days'] > ZERO_1:
        needs_review = True
        findings.append(f'企微记录旷工 {data_row["absent_days"]:.1f} 天，请人事核销确认最终计扣天数。')
    if data_row['missing_card_count'] > 0:
        needs_review = True
        findings.append(f'企微记录缺卡 {data_row["missing_card_count"]} 次，请人事确认是否已豁免或计扣。')
    if data_row['late_count'] > 0 or data_row['early_leave_count'] > 0:
        findings.append(
            f'迟到 {data_row["late_count"]} 次（{data_row["late_minutes"]} 分钟）、'
            f'早退 {data_row["early_leave_count"]} 次（{data_row["early_leave_minutes"]} 分钟）。'
        )

    # 校验年度年假额度是否超额
    if data_row['annual_leave_days'] > ZERO_1:
        quota = HRLeaveQuota.objects.filter(employee_id=employee_id, year=year).first()
        entitled = (quota.annual_days + quota.carryover_days) if quota else ZERO_1
        total_used = hr_quota.employee_annual_usage(
            employee_id, year, exclude_month=month_str, extra_annual_days=data_row['annual_leave_days']
        )
        if total_used > entitled:
            needs_review = True
            findings.append(
                f'年假额度预警：{year} 年累计已休 {total_used:.1f} 天，超过当前配置年假总额 {entitled:.1f} 天。'
            )

    # 校验调休余额是否透支
    if data_row['comp_leave_days'] > ZERO_1 or data_row['overtime_comp_hours'] > ZERO_1:
        comp_state = hr_quota.employee_comp_off_summary(
            employee_id,
            exclude_month=month_str,
            extra_earned_hours=data_row['overtime_comp_hours'],
            extra_used_days=data_row['comp_leave_days'],
        )
        if comp_state['available_hours'] < ZERO_1:
            needs_review = True
            findings.append(
                f'调休余额不足预警：含本月核销后可用调休将为 {comp_state["available_hours"]:.1f} 小时，'
                '请核对是否补录期初调休或调整为事假。'
            )

    review_status = (
        HRAttendanceRecord.ReviewStatus.PENDING_REVIEW if needs_review else HRAttendanceRecord.ReviewStatus.MATCHED
    )
    return review_status, findings


def download_template(user, file_format):
    require_role(user, HR_ADMINS)
    sample_rows = [
        [
            'zhangsan',
            '张三',
            '电气研发部',
            '22.0',
            '21.0',
            '1',
            '8',
            '0',
            '0',
            '0',
            '0.0',
            '1.0',
            '0.0',
            '0.0',
            '0.0',
            '0.0',
            '2.0',
            '0.5',
            '4.0',
            '8.0',
            '0.0',
            '4.0',
            '示例数据（导入前请删除或替换为真实记录）',
        ]
    ]
    if file_format == 'csv':
        return tabular.document('hr-attendance-template', TEMPLATE_HEADERS, sample_rows, 'csv')
    if file_format != 'xlsx':
        raise ValidationError({'file_format': '仅支持 xlsx 或 csv 模板格式。'})
    book = Workbook()
    ws = book.active
    ws.title = '企微月度考勤导入'
    ws.append(TEMPLATE_HEADERS)
    for r in sample_rows:
        ws.append(r)
    guide = book.create_sheet('填写说明')
    guide.append(['项目', '说明'])
    for item in (
        (
            '直接导入企业微信月报',
            '支持直接上传企业微信「考勤 → 统计 → 月度汇总」导出的 XLSX/CSV，系统自动识别账号/姓名、出勤、假勤、加班与异常列。',
        ),
        ('员工匹配规则', '优先按「系统账号（用户名）」精确匹配 ERP 账号；未填账号时按唯一「员工姓名」匹配。'),
        ('应出勤天数', '必须大于 0，算薪时按「月计薪基数 ÷ 当月应出勤天数」折算日薪与小时加班基数。'),
        (
            '加班拆分',
            '支持拆分工作日(1.5倍)、休息日(2倍)、节假日(3倍)加班费小时与「加班转调休(小时)」；转调休小时将自动计入员工调休余额。',
        ),
        (
            '假期自动核算',
            '导入的年假与调休天数将自动扣减员工年度年假余额与调休余额，员工可在「我的假期与工资条」实时查询。',
        ),
    ):
        guide.append(list(item))
    buf = io.BytesIO()
    book.save(buf)
    from django.http import HttpResponse

    resp = HttpResponse(
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = 'attachment; filename="hr-attendance-template.xlsx"'
    return resp


def _match_user(source_account, source_name, by_username, by_display_name):
    acct = (source_account or '').strip().lower()
    name = (source_name or '').strip()
    if acct:
        found = by_username.get(acct)
        if found:
            return found, ''
        if not name:
            return None, f'未找到系统账号「{source_account}」'
    if name:
        matches = by_display_name.get(name, [])
        if len(matches) == 1:
            return matches[0], ''
        if len(matches) > 1:
            return None, f'姓名「{name}」匹配到 {len(matches)} 个账号，请补充系统账号列消除歧义'
        return None, f'未找到姓名为「{name}」的 ERP 账号'
    return None, '缺少员工姓名与系统账号'


def staff_names():
    return {name for pair in User.objects.values_list('username', 'display_name') for name in pair if name}


def _recognise(user, upload, mapping):
    """返回 (列位置, 其他带薪假的列, 明细行, 首行行号, 格式, 外来格式的识别结果)。"""
    original = None
    if not mapping:
        try:
            _, rows = _read_table_rows(upload)
            found = _detect_columns(rows)
            if 'scheduled_days' in found['mapping']:
                start = found['data_start']
                return (
                    found['mapping'],
                    found['other_leave_cols'],
                    rows[start:],
                    start + 1,
                    found['source_format'],
                    None,
                )
            original = ValidationError({'file': '考勤表没有应出勤天数，请补上这一列，或下载标准模板填写。'})
        except ValidationError as exc:
            original = exc
    upload.seek(0)
    adapted = layouts.adapt(
        user, 'attendance', '员工月度考勤', FOREIGN_COLUMNS, upload,
        mapping=mapping, original=original, people=staff_names(),
    )  # fmt: skip
    keys = [column['key'] for column in FOREIGN_COLUMNS]
    rows = adapted.padded(keys)
    if len(rows) > MAX_ROWS:
        raise ValidationError({'file': f'一次最多导入 {MAX_ROWS} 行考勤数据。'})
    filled = set(adapted.layout['columns']) | set(adapted.info['defaults'])
    places = {key: index for index, key in enumerate(keys) if key in filled}
    other = [places.pop('other_leave_days')] if 'other_leave_days' in places else []
    return places, other, rows, 2, 'other', adapted


def preview_import(user, month_raw, upload, mapping_raw=None, doubts=None):
    """预览解析企业微信考勤表或标准模板，不写入数据库，返回签名令牌供确认入库。

    doubts：{员工: [要人核对的地方]}，自动取数时拿不准的，一律标为待核销。
    """
    require_role(user, HR_ADMINS)
    month_str, _, _ = parse_month(month_raw)
    existing_period = HRAttendancePeriod.objects.filter(month=month_str).first()
    if existing_period and existing_period.status == HRAttendancePeriod.Status.LOCKED:
        raise Conflict(f'{month_str} 月度考勤已锁定，如需重新导入请先填写原因解锁。')
    existing_payroll = HRPayrollPeriod.objects.filter(month=month_str).first()
    if existing_payroll and existing_payroll.status != HRPayrollPeriod.Status.DRAFT:
        raise Conflict(f'{month_str} 工资表已进入财务复核或已发放，不可重新导入覆盖考勤数据。')

    if upload is None or not hasattr(upload, 'read'):
        raise ValidationError({'file': '请选择考勤文件。'})
    mapping, other_leave_cols, rows, first_line, source_format, adapted = _recognise(user, upload, mapping_raw)
    upload.seek(0)
    content = upload.read()

    all_users = list(User.objects.all().order_by('-is_active', 'id'))
    by_username = {u.username.lower(): u for u in all_users}
    by_display_name = {}
    for u in all_users:
        if u.display_name and u.is_active:
            by_display_name.setdefault(u.display_name.strip(), []).append(u)

    def cell_at(row, field_name):
        idx = mapping.get(field_name)
        if idx is None or idx >= len(row):
            return None
        return row[idx]

    parsed_rows = []
    errors = []
    seen_emp = set()

    for line_no, raw_row in enumerate(rows, start=first_line):
        if not raw_row or all(c is None or str(c).strip() == '' for c in raw_row):
            continue
        source_account = str(cell_at(raw_row, 'source_account') or '').strip()
        source_name = str(cell_at(raw_row, 'source_name') or '').strip()
        if any(source_name.startswith(p) or source_account.startswith(p) for p in SUMMARY_SKIP_PREFIXES):
            continue
        if not source_account and not source_name:
            continue

        emp, match_err = _match_user(source_account, source_name, by_username, by_display_name)
        if match_err:
            errors.append({'line': line_no, 'employee': source_name or source_account, 'message': match_err})
            continue
        if emp.pk in seen_emp:
            errors.append({'line': line_no, 'employee': person_label(emp), 'message': '同一员工在考勤表中重复出现'})
            continue
        seen_emp.add(emp.pk)

        try:
            scheduled_days = _parse_decimal(cell_at(raw_row, 'scheduled_days'), mode='day')
            if scheduled_days <= ZERO_1:
                raise ValidationError('应出勤天数必须大于 0（用于按当月应出勤天数折算日薪）')
            actual_days = _parse_decimal(cell_at(raw_row, 'actual_days'), mode='day')
            late_count = _parse_int(cell_at(raw_row, 'late_count'), mode='count')
            late_minutes = _parse_int(cell_at(raw_row, 'late_minutes'), mode='minute')
            early_leave_count = _parse_int(cell_at(raw_row, 'early_leave_count'), mode='count')
            early_leave_minutes = _parse_int(cell_at(raw_row, 'early_leave_minutes'), mode='minute')
            missing_card_count = _parse_int(cell_at(raw_row, 'missing_card_count'), mode='count')
            absent_days = _parse_decimal(cell_at(raw_row, 'absent_days'), mode='day')
            annual_leave_days = _parse_decimal(cell_at(raw_row, 'annual_leave_days'), mode='day')
            personal_leave_days = _parse_decimal(cell_at(raw_row, 'personal_leave_days'), mode='day')
            sick_leave_days = _parse_decimal(cell_at(raw_row, 'sick_leave_days'), mode='day')
            comp_leave_days = _parse_decimal(cell_at(raw_row, 'comp_leave_days'), mode='day')
            other_leave_days = ZERO_1
            for col_i in other_leave_cols:
                if col_i < len(raw_row):
                    value = raw_row[col_i]
                    for part in value.split('；') if isinstance(value, str) else [value]:
                        other_leave_days += _parse_decimal(part, mode='day')
            other_leave_days = other_leave_days.quantize(Decimal('0.1'))
            business_trip_days = _parse_decimal(cell_at(raw_row, 'business_trip_days'), mode='day')
            outing_days = _parse_decimal(cell_at(raw_row, 'outing_days'), mode='day')

            ot_workday = _parse_decimal(cell_at(raw_row, 'overtime_workday_hours'), mode='hour')
            ot_weekend = _parse_decimal(cell_at(raw_row, 'overtime_weekend_hours'), mode='hour')
            ot_holiday = _parse_decimal(cell_at(raw_row, 'overtime_holiday_hours'), mode='hour')
            ot_comp = _parse_decimal(cell_at(raw_row, 'overtime_comp_hours'), mode='hour')
            used_generic_ot = False
            if (
                ot_workday == ZERO_1
                and ot_weekend == ZERO_1
                and ot_holiday == ZERO_1
                and ot_comp == ZERO_1
                and 'overtime_total_hours' in mapping
            ):
                generic_ot = _parse_decimal(cell_at(raw_row, 'overtime_total_hours'), mode='hour')
                if generic_ot > ZERO_1:
                    ot_workday = generic_ot
                    used_generic_ot = True
        except ValidationError as exc:
            msg = exc.detail[0] if isinstance(exc.detail, list) else str(exc.detail)
            errors.append({'line': line_no, 'employee': person_label(emp), 'message': str(msg)})
            continue

        row_data = {
            'line': line_no,
            'employee': emp.pk,
            'username': emp.username,
            'employee_name': person_label(emp),
            'source_name': source_name or person_label(emp),
            'source_account': source_account or emp.username,
            'department': str(cell_at(raw_row, 'department') or '').strip()[:120],
            'scheduled_days': scheduled_days,
            'actual_days': actual_days,
            'late_count': late_count,
            'late_minutes': late_minutes,
            'early_leave_count': early_leave_count,
            'early_leave_minutes': early_leave_minutes,
            'missing_card_count': missing_card_count,
            'absent_days': absent_days,
            'annual_leave_days': annual_leave_days,
            'personal_leave_days': personal_leave_days,
            'sick_leave_days': sick_leave_days,
            'comp_leave_days': comp_leave_days,
            'other_leave_days': other_leave_days,
            'business_trip_days': business_trip_days,
            'outing_days': outing_days,
            'overtime_workday_hours': ot_workday,
            'overtime_weekend_hours': ot_weekend,
            'overtime_holiday_hours': ot_holiday,
            'overtime_comp_hours': ot_comp,
            'raw_remark': str(cell_at(raw_row, 'raw_remark') or '').strip()[:500],
        }
        review_status, findings = _analyze_row(
            month_str, emp.pk, row_data, used_generic_overtime=used_generic_ot, doubts=(doubts or {}).get(emp.pk, ())
        )
        row_data['review_status'] = review_status
        row_data['review_status_label'] = REVIEW_STATUS_LABELS.get(review_status, review_status)
        row_data['auto_findings'] = findings
        parsed_rows.append(row_data)

    if not parsed_rows and not errors:
        raise ValidationError({'file': '表格中未找到任何员工考勤数据行。'})

    serializable_rows = [
        {k: (f'{v:.1f}' if isinstance(v, Decimal) else v) for k, v in item.items()} for item in parsed_rows
    ]
    can_confirm = len(parsed_rows) > 0 and len(errors) == 0
    token = ''
    if can_confirm:
        token = signing.dumps(
            {
                'month': month_str,
                'source_format': source_format,
                'layout': adapted.layout if adapted else None,
                'source_filename': (upload.name or '')[:250],
                'sha256': hashlib.sha256(content).hexdigest(),
                'rows': serializable_rows,
            },
            salt=PREVIEW_SALT,
        )

    return {
        'month': month_str,
        'source_format': source_format,
        'source_format_label': {'standard_template': '标准考勤模板', 'other': '其他格式考勤表'}.get(
            source_format, '企业微信月度汇总表'
        ),
        **({'recognized': adapted.info} if adapted else {}),
        'source_filename': (upload.name or '')[:250],
        'can_confirm': can_confirm,
        'matched_count': len(serializable_rows),
        'pending_review_count': sum(
            1 for r in serializable_rows if r['review_status'] == HRAttendanceRecord.ReviewStatus.PENDING_REVIEW
        ),
        'error_count': len(errors),
        'errors': errors,
        'rows': serializable_rows,
        'preview_token': token,
    }


def confirm_import(actor, key, data):
    """确认导入经预览校验通过的企业微信月度考勤表（幂等事务写入）。"""
    fields(data, {'preview_token'})
    token = text(data, 'preview_token', maximum=500000)
    try:
        payload = signing.loads(token, salt=PREVIEW_SALT, max_age=PREVIEW_MAX_AGE)
    except signing.SignatureExpired as exc:
        raise ValidationError({'preview_token': '考勤预览已过期，请重新上传文件预览后再确认导入。'}) from exc
    except signing.BadSignature as exc:
        raise ValidationError({'preview_token': '考勤预览凭证无效，请重新预览。'}) from exc

    month_str, _, _ = parse_month(payload.get('month'))

    def authorize(user):
        require_role(user, HR_ADMINS)
        period = HRAttendancePeriod.objects.select_for_update().filter(month=month_str).first()
        if period and period.status == HRAttendancePeriod.Status.LOCKED:
            raise Conflict(f'{month_str} 月度考勤已锁定，不可重新导入。')
        payroll = HRPayrollPeriod.objects.select_for_update().filter(month=month_str).first()
        if payroll and payroll.status != HRPayrollPeriod.Status.DRAFT:
            raise Conflict(f'{month_str} 工资表已进入财务复核或已发放，不可重新导入考勤。')

    def execute(user):
        period = HRAttendancePeriod.objects.select_for_update().filter(month=month_str).first()
        if period is None:
            period = HRAttendancePeriod(month=month_str, status=HRAttendancePeriod.Status.OPEN)
        period.source_format = payload.get('source_format', 'wecom_monthly')[:30]
        period.source_filename = payload.get('source_filename', '')[:250]
        period.imported_by = user
        period.imported_at = timezone.now()
        save(period, user)

        incoming_emp_ids = set()
        existing_map = {r.employee_id: r for r in HRAttendanceRecord.objects.select_for_update().filter(period=period)}
        rows_data = payload.get('rows') or []
        for item in rows_data:
            emp_id = int(item['employee'])
            incoming_emp_ids.add(emp_id)
            rec = existing_map.get(emp_id) or HRAttendanceRecord(period=period, employee_id=emp_id)
            rec.source_name = item.get('source_name', '')[:120]
            rec.source_account = item.get('source_account', '')[:120]
            rec.department = item.get('department', '')[:120]
            rec.scheduled_days = Decimal(str(item['scheduled_days']))
            rec.actual_days = Decimal(str(item['actual_days']))
            rec.late_count = int(item['late_count'])
            rec.late_minutes = int(item['late_minutes'])
            rec.early_leave_count = int(item['early_leave_count'])
            rec.early_leave_minutes = int(item['early_leave_minutes'])
            rec.missing_card_count = int(item['missing_card_count'])
            rec.absent_days = Decimal(str(item['absent_days']))
            rec.annual_leave_days = Decimal(str(item['annual_leave_days']))
            rec.personal_leave_days = Decimal(str(item['personal_leave_days']))
            rec.sick_leave_days = Decimal(str(item['sick_leave_days']))
            rec.comp_leave_days = Decimal(str(item['comp_leave_days']))
            rec.other_leave_days = Decimal(str(item['other_leave_days']))
            rec.business_trip_days = Decimal(str(item['business_trip_days']))
            rec.outing_days = Decimal(str(item['outing_days']))
            rec.overtime_workday_hours = Decimal(str(item['overtime_workday_hours']))
            rec.overtime_weekend_hours = Decimal(str(item['overtime_weekend_hours']))
            rec.overtime_holiday_hours = Decimal(str(item['overtime_holiday_hours']))
            rec.overtime_comp_hours = Decimal(str(item['overtime_comp_hours']))
            rec.raw_remark = item.get('raw_remark', '')[:500]
            rec.effective_absent_days = rec.absent_days
            rec.effective_missing_cards = rec.missing_card_count
            rec.effective_late_count = rec.late_count
            rec.effective_early_leave_count = rec.early_leave_count
            rec.review_status = item.get('review_status', HRAttendanceRecord.ReviewStatus.MATCHED)
            rec.auto_findings = item.get('auto_findings') or []
            rec.resolution_note = ''
            rec.resolved_by = None
            rec.resolved_at = None
            save(rec, user)

        # 原表不再包含的员工记录软删除
        for stale_emp_id, stale_rec in existing_map.items():
            if stale_emp_id not in incoming_emp_ids:
                stale_rec.soft_delete(user)

        layouts.confirm(user, payload.get('layout'))
        audit(
            user,
            'hrattendance.import',
            period,
            month=month_str,
            source_format=period.source_format,
            source_filename=period.source_filename,
            row_count=len(rows_data),
            sha256=payload.get('sha256', ''),
        )
        return attendance_report(user, {'month': month_str})

    return perform(
        actor=actor,
        key=key,
        operation='hrattendance.import',
        payload={'month': month_str, 'sha256': payload.get('sha256', '')},
        authorize=authorize,
        execute=execute,
    )


def resolve_record(actor, key, record_id, data):
    """人事行政或管理员核销单条月度考勤异常并调整最终有效计扣/假勤/加班数。"""
    allowed = {
        'scheduled_days',
        'actual_days',
        'effective_absent_days',
        'effective_missing_cards',
        'effective_late_count',
        'effective_early_leave_count',
        'annual_leave_days',
        'personal_leave_days',
        'sick_leave_days',
        'comp_leave_days',
        'other_leave_days',
        'business_trip_days',
        'outing_days',
        'overtime_workday_hours',
        'overtime_weekend_hours',
        'overtime_holiday_hours',
        'overtime_comp_hours',
        'resolution_note',
    }
    fields(data, allowed)
    rid = identity(record_id, 'attendance_record')
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        rec = get_object_or_404(HRAttendanceRecord.objects.select_for_update().select_related('period'), pk=rid)
        if rec.period.status == HRAttendancePeriod.Status.LOCKED:
            raise Conflict(f'{rec.period.month} 月度考勤已锁定，请先解锁后再核销修改。')
        context['record'] = rec

    def execute(user):
        rec = context['record']
        note = text(data, 'resolution_note', maximum=500)
        decimal_fields = (
            'scheduled_days',
            'actual_days',
            'effective_absent_days',
            'annual_leave_days',
            'personal_leave_days',
            'sick_leave_days',
            'comp_leave_days',
            'other_leave_days',
            'business_trip_days',
            'outing_days',
            'overtime_workday_hours',
            'overtime_weekend_hours',
            'overtime_holiday_hours',
            'overtime_comp_hours',
        )
        for field_name in decimal_fields:
            if field_name in data and data[field_name] not in (None, ''):
                val = number(data[field_name], field_name, places=1, positive=(field_name == 'scheduled_days'))
                setattr(rec, field_name, val)

        for int_field in ('effective_missing_cards', 'effective_late_count', 'effective_early_leave_count'):
            if int_field in data and data[int_field] not in (None, ''):
                try:
                    ival = int(str(data[int_field]).strip())
                except (ValueError, TypeError) as exc:
                    raise ValidationError({int_field: '请填写非负整数。'}) from exc
                if ival < 0 or ival > 999:
                    raise ValidationError({int_field: '数值须在 0 至 999 之间。'})
                setattr(rec, int_field, ival)

        rec.review_status = HRAttendanceRecord.ReviewStatus.RESOLVED
        rec.resolution_note = note
        rec.resolved_by = user
        rec.resolved_at = timezone.now()
        save(rec, user)
        audit(
            user,
            'hrattendance.resolve',
            rec,
            month=rec.period.month,
            employee=rec.employee_id,
            effective_absent_days=str(rec.effective_absent_days),
            effective_missing_cards=rec.effective_missing_cards,
            effective_late_count=rec.effective_late_count,
            effective_early_leave_count=rec.effective_early_leave_count,
            resolution_note=note,
        )
        return _serialize_record(rec)

    return perform(
        actor=actor,
        key=key,
        operation='hrattendance.resolve',
        payload={'id': rid, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def lock_period(actor, key, data):
    """锁定当月考勤底表（须先核销全部待处理异常），锁定后可供算薪。"""
    fields(data, {'month', 'note'})
    month_str, _, _ = parse_month(data.get('month'))
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        period = HRAttendancePeriod.objects.select_for_update().filter(month=month_str).first()
        if not period:
            raise ValidationError({'month': f'{month_str} 尚未导入企业微信考勤表，无法锁定。'})
        if period.status == HRAttendancePeriod.Status.LOCKED:
            raise Conflict(f'{month_str} 月度考勤已处于锁定状态。')
        context['period'] = period

    def execute(user):
        period = context['period']
        records = list(HRAttendanceRecord.objects.select_for_update().filter(period=period))
        if not records:
            raise ValidationError({'month': f'{month_str} 无有效考勤记录，无法锁定。'})
        pending = sum(1 for r in records if r.review_status == HRAttendanceRecord.ReviewStatus.PENDING_REVIEW)
        if pending > 0:
            raise Conflict(f'{month_str} 尚有 {pending} 条待人事核销的考勤差异，请先全部核销确认后再锁定。')
        note = text(data, 'note', default='', maximum=500)
        period.status = HRAttendancePeriod.Status.LOCKED
        period.locked_by = user
        period.locked_at = timezone.now()
        period.lock_note = note
        save(period, user)
        audit(user, 'hrattendance.lock', period, month=month_str, record_count=len(records), note=note)
        return attendance_report(user, {'month': month_str})

    return perform(
        actor=actor,
        key=key,
        operation='hrattendance.lock',
        payload={'month': month_str, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def unlock_period(actor, key, data):
    """解锁当月考勤底表（须填原因并留审计；若当月工资表已非草稿则拒绝解锁）。"""
    fields(data, {'month', 'reason'})
    month_str, _, _ = parse_month(data.get('month'))
    context = {}

    def authorize(user):
        require_role(user, HR_ADMINS)
        period = HRAttendancePeriod.objects.select_for_update().filter(month=month_str).first()
        if not period:
            raise ValidationError({'month': f'{month_str} 考勤记录不存在。'})
        if period.status != HRAttendancePeriod.Status.LOCKED:
            raise Conflict(f'{month_str} 考勤当前未锁定。')
        payroll = HRPayrollPeriod.objects.select_for_update().filter(month=month_str).first()
        if payroll and payroll.status != HRPayrollPeriod.Status.DRAFT:
            raise Conflict(f'{month_str} 工资表已进入财务复核或已发放，不可解锁考勤；请先将工资表退回草稿。')
        context['period'] = period

    def execute(user):
        period = context['period']
        reason = text(data, 'reason', maximum=500)
        period.status = HRAttendancePeriod.Status.OPEN
        period.unlocked_by = user
        period.unlocked_at = timezone.now()
        period.unlock_reason = reason
        save(period, user)
        audit(user, 'hrattendance.unlock', period, month=month_str, reason=reason)
        return attendance_report(user, {'month': month_str})

    return perform(
        actor=actor,
        key=key,
        operation='hrattendance.unlock',
        payload={'month': month_str, 'data': data},
        authorize=authorize,
        execute=execute,
    )


def _serialize_record(rec):
    leave_total = (
        rec.annual_leave_days
        + rec.personal_leave_days
        + rec.sick_leave_days
        + rec.comp_leave_days
        + rec.other_leave_days
    )
    ot_pay_total = rec.overtime_workday_hours + rec.overtime_weekend_hours + rec.overtime_holiday_hours
    return {
        'id': rec.pk,
        'month': rec.period.month,
        'employee': rec.employee_id,
        'username': rec.employee.username,
        'employee_name': hr_quota.person_label(rec.employee),
        'role_labels': '、'.join(ROLE_LABELS.get(r, r) for r in sorted(roles(rec.employee))),
        'source_name': rec.source_name,
        'source_account': rec.source_account,
        'department': rec.department,
        'scheduled_days': f'{rec.scheduled_days:.1f}',
        'actual_days': f'{rec.actual_days:.1f}',
        'late_count': rec.late_count,
        'late_minutes': rec.late_minutes,
        'early_leave_count': rec.early_leave_count,
        'early_leave_minutes': rec.early_leave_minutes,
        'missing_card_count': rec.missing_card_count,
        'absent_days': f'{rec.absent_days:.1f}',
        'effective_absent_days': f'{rec.effective_absent_days:.1f}',
        'effective_missing_cards': rec.effective_missing_cards,
        'effective_late_count': rec.effective_late_count,
        'effective_early_leave_count': rec.effective_early_leave_count,
        'annual_leave_days': f'{rec.annual_leave_days:.1f}',
        'personal_leave_days': f'{rec.personal_leave_days:.1f}',
        'sick_leave_days': f'{rec.sick_leave_days:.1f}',
        'comp_leave_days': f'{rec.comp_leave_days:.1f}',
        'other_leave_days': f'{rec.other_leave_days:.1f}',
        'leave_total_days': f'{leave_total:.1f}',
        'business_trip_days': f'{rec.business_trip_days:.1f}',
        'outing_days': f'{rec.outing_days:.1f}',
        'overtime_workday_hours': f'{rec.overtime_workday_hours:.1f}',
        'overtime_weekend_hours': f'{rec.overtime_weekend_hours:.1f}',
        'overtime_holiday_hours': f'{rec.overtime_holiday_hours:.1f}',
        'overtime_pay_hours': f'{ot_pay_total:.1f}',
        'overtime_comp_hours': f'{rec.overtime_comp_hours:.1f}',
        'raw_remark': rec.raw_remark,
        'review_status': rec.review_status,
        'review_status_label': REVIEW_STATUS_LABELS.get(rec.review_status, rec.review_status),
        'auto_findings': rec.auto_findings or [],
        'resolution_note': rec.resolution_note,
        'resolved_by_name': hr_quota.person_label(rec.resolved_by),
        'resolved_at': rec.resolved_at.isoformat() if rec.resolved_at else '',
    }


def attendance_report(user, params):
    """查看月度企业微信考勤导入与核销底表（限人事/财务/管理员/授权总经理）。"""
    require_role(user, HR_SUMMARY_READERS | MANAGERS)
    if not (has_role(user, HR_SUMMARY_READERS) or reports_allowed(user)):
        raise PermissionDenied('仅管理员、总经理、人事行政、财务或获报表授权的项目经理可查看月度考勤底表。')
    month_str, _, month_end = parse_month(params.get('month'))
    period = (
        HRAttendancePeriod.objects.select_related('imported_by', 'locked_by', 'unlocked_by')
        .filter(month=month_str)
        .first()
    )
    payroll = HRPayrollPeriod.objects.filter(month=month_str).first()
    records_qs = (
        HRAttendanceRecord.objects.filter(period=period)
        .select_related('period', 'employee', 'resolved_by')
        .order_by('employee__display_name', 'employee__username', 'id')
        if period
        else HRAttendanceRecord.objects.none()
    )
    if params.get('employee'):
        records_qs = records_qs.filter(employee_id=identity(params.get('employee'), 'employee'))
    if params.get('review_status'):
        status_filter = params.get('review_status')
        if status_filter in HRAttendanceRecord.ReviewStatus.values:
            records_qs = records_qs.filter(review_status=status_filter)
    search = (params.get('search') or '').strip()
    if search:
        records_qs = records_qs.filter(
            Q(employee__display_name__icontains=search)
            | Q(employee__username__icontains=search)
            | Q(department__icontains=search)
        )

    rows = [_serialize_record(r) for r in records_qs]
    all_records = list(HRAttendanceRecord.objects.filter(period=period)) if period else []
    totals = {
        'employee_count': len(all_records),
        'pending_review_count': sum(
            1 for r in all_records if r.review_status == HRAttendanceRecord.ReviewStatus.PENDING_REVIEW
        ),
        'leave_days': f'{sum(r.annual_leave_days + r.personal_leave_days + r.sick_leave_days + r.comp_leave_days + r.other_leave_days for r in all_records):.1f}',
        'business_trip_days': f'{sum(r.business_trip_days for r in all_records):.1f}',
        'overtime_pay_hours': f'{sum(r.overtime_workday_hours + r.overtime_weekend_hours + r.overtime_holiday_hours for r in all_records):.1f}',
        'overtime_comp_hours': f'{sum(r.overtime_comp_hours for r in all_records):.1f}',
        'effective_absent_days': f'{sum(r.effective_absent_days for r in all_records):.1f}',
    }

    period_info = (
        {
            'id': period.pk,
            'month': period.month,
            'status': period.status,
            'status_label': PERIOD_STATUS_LABELS.get(period.status, period.status),
            'source_format': period.source_format,
            'source_filename': period.source_filename,
            'imported_by_name': hr_quota.person_label(period.imported_by),
            'imported_at': period.imported_at.isoformat() if period.imported_at else '',
            'locked_by_name': hr_quota.person_label(period.locked_by),
            'locked_at': period.locked_at.isoformat() if period.locked_at else '',
            'lock_note': period.lock_note,
            'unlocked_by_name': hr_quota.person_label(period.unlocked_by),
            'unlocked_at': period.unlocked_at.isoformat() if period.unlocked_at else '',
            'unlock_reason': period.unlock_reason,
        }
        if period
        else {
            'id': None,
            'month': month_str,
            'status': 'unimported',
            'status_label': '尚未导入',
            'source_format': '',
            'source_filename': '',
            'imported_by_name': '',
            'imported_at': '',
            'locked_by_name': '',
            'locked_at': '',
            'lock_note': '',
            'unlocked_by_name': '',
            'unlocked_at': '',
            'unlock_reason': '',
        }
    )

    can_manage = has_role(user, HR_ADMINS)
    return {
        'month': month_str,
        'through': str(month_end),
        'can_manage': can_manage,
        'can_lock': bool(
            can_manage
            and period
            and period.status == HRAttendancePeriod.Status.OPEN
            and len(all_records) > 0
            and totals['pending_review_count'] == 0
        ),
        'can_unlock': bool(
            can_manage
            and period
            and period.status == HRAttendancePeriod.Status.LOCKED
            and (payroll is None or payroll.status == HRPayrollPeriod.Status.DRAFT)
        ),
        'payroll_status': payroll.status if payroll else '',
        'period': period_info,
        'totals': totals,
        'rows': rows,
    }


def export_attendance(user, params, file_format):
    report = attendance_report(user, params)
    headers = [
        '月份',
        '员工',
        '系统账号',
        '部门',
        '应出勤(天)',
        '实出勤(天)',
        '有效迟到(次)',
        '有效早退(次)',
        '有效缺卡(次)',
        '有效旷工(天)',
        '年假(天)',
        '事假(天)',
        '病假(天)',
        '调休(天)',
        '其他带薪假(天)',
        '出差(天)',
        '外出(天)',
        '工作日加班费(h)',
        '休息日加班费(h)',
        '节假日加班费(h)',
        '加班转调休(h)',
        '核对状态',
        '核销说明',
    ]
    rows = [
        [
            r['month'],
            r['employee_name'],
            r['username'],
            r['department'],
            r['scheduled_days'],
            r['actual_days'],
            r['effective_late_count'],
            r['effective_early_leave_count'],
            r['effective_missing_cards'],
            r['effective_absent_days'],
            r['annual_leave_days'],
            r['personal_leave_days'],
            r['sick_leave_days'],
            r['comp_leave_days'],
            r['other_leave_days'],
            r['business_trip_days'],
            r['outing_days'],
            r['overtime_workday_hours'],
            r['overtime_weekend_hours'],
            r['overtime_holiday_hours'],
            r['overtime_comp_hours'],
            r['review_status_label'],
            r['resolution_note'] or '；'.join(r['auto_findings']),
        ]
        for r in report['rows']
    ]
    return tabular.document(f'hr-attendance-{report["month"]}', headers, rows, file_format)
