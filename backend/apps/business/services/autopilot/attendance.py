"""考勤自动取数：每月从企业微信打卡月报取上个月的考勤。

只在当月还没有考勤时导入一次：之后人事核销过的内容不会被覆盖，要重取由人在考勤页点。锁定和算薪仍由人办。
"""

from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from apps.core.permissions import HR_ADMINS

from ...models import HRAttendanceRecord
from .. import hr_attendance, hr_checkin
from .base import Option, Rule, child_key, note, options_of, reason_of, recorded

RETRY = 6 * 3600  # 取不到时隔几小时再试，不反复调用接口
LINK = '/hr?section=attendance'


def run(setting):
    today = timezone.localdate()
    if today.day < min(max(options_of(setting, RULE)['day'], 1), 28):
        return
    month = f'{today.replace(day=1) - timedelta(days=1):%Y-%m}'
    row = recorded(setting.name, month)
    if (row and row.data.get('imported')) or HRAttendanceRecord.objects.filter(period__month=month).exists():
        return
    if not cache.add(f'autopilot:attendance:{month}', 1, timeout=RETRY):
        return
    title = f'{month} 考勤'
    try:
        found = hr_checkin.preview(setting.actor, month)
        if not found['can_confirm']:
            problems = '；'.join(f'{error["employee"]}：{error["message"]}' for error in found['errors'][:5])
            note(setting, month, title, f'没有导入：{problems}', done=False, link=LINK)
            return
        hr_attendance.confirm_import(
            setting.actor, child_key('attendance', month), {'preview_token': found['preview_token']}
        )
    except Exception as exc:
        note(setting, month, title, f'没有取到：{reason_of(exc)}', done=False, link=LINK)
        return
    parts = [f'已导入 {found["matched_count"]} 人']
    if found['pending_review_count']:
        parts.append(f'{found["pending_review_count"]} 人要人事核销')
    if found['missing']:
        more = f' 等 {len(found["missing"])} 人' if len(found['missing']) > 10 else ''
        parts.append(f'没有取到：{"；".join(found["missing"][:10])}{more}')
    finished = not found['pending_review_count'] and not found['missing']
    note(setting, month, title, '。'.join(parts), done=finished, link=LINK, data={'imported': True})


RULE = Rule(
    name='attendance',
    label='考勤自动取数',
    brief='每月从企业微信取上个月的考勤，拿不准的留给人事',
    about='每月从企业微信打卡月报取上个月的考勤，导入考勤核对表。旷工、缺卡、超额休假和拿不准的假别标为待核销，由人事核对后锁定；已经有考勤的月份不动。要先启用企业微信应用，并在企业微信管理后台“打卡 → 可调用接口的应用”里加上它。',
    actor_label='以谁的名义导入',
    roles=frozenset(HR_ADMINS),
    run=run,
    options={'day': Option('每月几号以后取（请给补卡和补假留时间）', 'days', 3)},
)
