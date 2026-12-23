"""从企业微信打卡月报取考勤：换成标准模板的列，走原来的预览和确认，规则与上传表格完全相同。

拿不准的不猜：没见过的假别、没写明算钱还是调休的加班，都标为待人事核销，核销完才能锁定算薪。
接口说明：https://developer.work.weixin.qq.com/document/path/93387
"""

import csv
import io
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal

from django.core.files.base import ContentFile
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.models import User
from apps.core import wecom
from apps.core.permissions import HR_ADMINS, require_role

from . import hr_attendance
from .hr_quota import person_label

DAY, HOUR = 86400, 3600
LATE, EARLY, MISSING, ABSENT = 1, 2, 3, 4
LEAVE, TRIP, OUTING = 1, 3, 4
NAMED = {'年假': '年假(天)', '事假': '事假(天)', '病假': '病假(天)', '调休': '调休(天)', '调休假': '调休(天)'}
PAID = ('婚假', '产假', '陪产假', '丧假', '育儿假', '哺乳假', '产检假', '工伤假')
LEAVES = ('年假(天)', '事假(天)', '病假(天)', '调休(天)', '其他带薪假(天)')


def _tenth(value):
    return Decimal(value).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)


def _amount(row, name):
    return int(row.get(name) or 0)


def _row(user, data):
    """一个人的月报 → (模板的一行, 要人核对的地方)；没有应出勤天数时返回 None。"""
    base, total = data.get('base_info') or {}, data.get('summary_info') or {}
    work_days = _amount(total, 'work_days')
    if work_days <= 0:
        return None, []
    doubts = []
    # 按小时请的假折成天数：用打卡规则里一天的标准工时，没有时按 8 小时。
    day_seconds = Decimal(_amount(total, 'standard_work_sec')) / work_days or Decimal(8 * HOUR)
    row = {
        '系统账号': user.username,
        '员工姓名': str(base.get('name') or person_label(user)),
        '部门': str(base.get('departs_name') or '')[:120],
        '应出勤天数': Decimal(work_days),
        **dict.fromkeys(LEAVES, Decimal(0)),
        '出差(天)': Decimal(0),
        '外出(天)': Decimal(0),
        '旷工天数': Decimal(0),
    }
    for item in data.get('exception_infos') or []:
        kind, count, minutes = item.get('exception'), _amount(item, 'count'), _amount(item, 'duration') // 60
        if kind == LATE:
            row['迟到次数'], row['迟到时长(分钟)'] = count, minutes
        elif kind == EARLY:
            row['早退次数'], row['早退时长(分钟)'] = count, minutes
        elif kind == MISSING:
            row['缺卡次数'] = count
        elif kind == ABSENT:
            row['旷工天数'] = Decimal(count)
            if count and minutes:
                doubts.append(
                    f'旷工按 {count} 次记为 {count} 天，累计时长 {_tenth(Decimal(minutes) / 60)} 小时，请核对天数。'
                )
    for item in data.get('sp_items') or []:
        seconds = Decimal(_amount(item, 'duration'))
        days = seconds / (day_seconds if item.get('time_type') == 1 else DAY)
        name = str(item.get('name') or '').strip()
        if not seconds:
            continue
        if item.get('type') == TRIP:
            row['出差(天)'] += days
        elif item.get('type') == OUTING:
            row['外出(天)'] += days
        elif item.get('type') == LEAVE:
            column = NAMED.get(name) or ('其他带薪假(天)' if name in PAID else '')
            if not column:
                column = '其他带薪假(天)'
                doubts.append(
                    f'请了“{name or "未写名称的假"}” {_tenth(days)} 天，系统不知道是否带薪，暂按带薪假记，请核对。'
                )
            row[column] += days
    # 出差、外出算出勤。
    away = sum(row[name] for name in LEAVES) + row['旷工天数']
    row['实际出勤天数'] = max(row['应出勤天数'] - away, Decimal(0))
    extra = data.get('overwork_info') or {}
    comp = 0
    for label, over, prefix in (
        ('工作日', 'workday_over_sec', 'workdays'),
        ('休息日', 'restdays_over_sec', 'restdays'),
        ('节假日', 'holidays_over_sec', 'holidays'),
    ):
        money, vacation = _amount(extra, f'{prefix}_over_as_money'), _amount(extra, f'{prefix}_over_as_vacation')
        row[f'{label}加班费(小时)'] = Decimal(money) / HOUR
        comp += vacation
        if _amount(extra, over) and not money and not vacation:
            hours = _tenth(Decimal(_amount(extra, over)) / HOUR)
            doubts.append(f'{label}加班 {hours} 小时，企业微信没有写明算加班费还是调休，没有计入，请核对。')
    row['加班转调休(小时)'] = Decimal(comp) / HOUR
    return {name: str(_tenth(value)) if isinstance(value, Decimal) else value for name, value in row.items()}, doubts


def _stamp(day):
    return int(timezone.make_aware(datetime.combine(day, time.min)).timestamp())


def preview(user, month_raw):
    """取一个月的打卡月报并预览，不写入；missing 是没取到的人和原因。"""
    require_role(user, HR_ADMINS)
    month, first, last = hr_attendance.parse_month(month_raw)
    if last >= timezone.localdate():
        raise ValidationError({'month': f'{month} 还没有结束，请到下个月再取。'})
    people = list(User.objects.filter(is_active=True).order_by('pk'))
    # 企业微信的账号不分大小写。
    bound = {person.wecom_userid.strip().lower(): person for person in people if person.wecom_userid.strip()}
    if not bound:
        raise ValidationError('还没有人绑定企业微信账号，请先在用户里绑定。')
    try:
        datas = wecom.checkin_month(
            [person.wecom_userid.strip() for person in bound.values()], _stamp(first), _stamp(last)
        )
    except wecom.WeComError as exc:
        raise ValidationError(f'{exc}。') from exc
    rows, doubts, seen, missing = [], {}, set(), []
    for data in datas:
        account = str((data.get('base_info') or {}).get('acctid') or '').strip().lower()
        person = bound.get(account)
        if person is None or person.pk in seen:
            continue
        seen.add(person.pk)
        row, unsure = _row(person, data)
        if row is None:
            missing.append(f'{person_label(person)}：没有应出勤天数，可能不用打卡')
            continue
        rows.append(row)
        doubts[person.pk] = unsure
    missing += [
        f'{person_label(person)}：{"企业微信没有给出数据，可能不在应用的可见范围" if person.wecom_userid.strip() else "没有绑定企业微信"}'
        for person in people
        if person.pk not in seen
    ]
    if not rows:
        raise ValidationError(f'没有取到 {month} 的考勤：{"；".join(missing[:5])}。')
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, hr_attendance.TEMPLATE_HEADERS, restval='')
    writer.writeheader()
    writer.writerows(rows)
    file = ContentFile(buffer.getvalue().encode('utf-8-sig'), name=f'企业微信打卡月报 {month}.csv')
    result = hr_attendance.preview_import(user, month, file, doubts=doubts)
    return {**result, 'source_format_label': '企业微信打卡月报（自动取数）', 'missing': missing}
