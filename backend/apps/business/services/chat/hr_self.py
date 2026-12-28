"""全员自助查询：本人年假/调休余额、考勤汇总、已发工资条，以及本人全部审批进度。

严格以本人账号调用现有服务，只展示本人可见的数据；无需启用 AI 即可直接问答或从卡片进入。
"""

import re

from django.utils import timezone

from .. import approval_progress, hr_payroll

SELF_HR = re.compile(
    r'^(?:查一下|查询|查看|查|看看|看下)?(?:我的)?'
    r'(?:假期|年假|调休|休假|剩余年假|年假余额|调休余额|假期余额|工资条|工资|薪资|上月工资|考勤|月度考勤)'
    r'(?:余额|明细|情况|记录|汇总|多少|还有多少)?$'
)
PROGRESS = re.compile(
    r'^(?:查一下|查询|查看|查|看看|看下)?(?:我的)?'
    r'(?:审批进度|全部审批进度|审批流程|申请进度|单据进度|我的申请(?:到哪了|进度)?|审批走到哪了?)$'
)


def my_hr_summary(user):
    """本人假期额度、最近考勤与最近已发放工资条摘要。"""
    data = hr_payroll.my_overview(user, {'year': str(timezone.localdate().year)})
    lines = [f'**我的假期与工资条**（{data["year"]} 年）']
    quota = data.get('quota')
    if quota:
        lines.append(
            f'• 年假：总额 {quota["annual_entitled_days"]} 天｜已用 {quota["annual_used_days"]} 天｜剩余 **{quota["annual_remaining_days"]} 天**'
        )
        lines.append(
            f'• 调休：累计 {quota["comp_earned_hours"]} 小时｜已用 {quota["comp_used_hours"]} 小时｜剩余 **{quota["comp_available_hours"]} 小时**'
        )
    else:
        lines.append('• 假期额度：本年度暂未初始化年假与调休记录。')

    att = (data.get('attendance_records') or [])[:2]
    if att:
        lines.append('**最近考勤**')
        for r in att:
            issues = []
            if float(r.get('absent_days') or 0) > 0:
                issues.append(f'旷工 {r["absent_days"]} 天')
            if int(r.get('late_count') or 0) > 0:
                issues.append(f'迟到 {r["late_count"]} 次')
            if int(r.get('missing_punch_count') or 0) > 0:
                issues.append(f'缺卡 {r["missing_punch_count"]} 次')
            note = '、'.join(issues) if issues else '无异常'
            lines.append(f'• {r["month"]}：出勤 {r["actual_days"]}/{r["expected_days"]} 天（{note}）')

    slips = (data.get('payslips') or [])[:3]
    if slips:
        lines.append('**最近已发工资条**')
        for s in slips:
            kind = '年终/专项奖' if s.get('run_type') == 'bonus' else '月度工资'
            lines.append(f'• {s["month"]} {kind}：应发 ¥{s["gross_pay"]}｜实发 **¥{s["net_pay"]}**')
    else:
        lines.append('• 工资条：暂无已发放的工资条记录。')

    lines.append('[查看完整明细](/hr?section=my)')
    return '\n'.join(lines)


def _step_text(step):
    who = step.get('who_detail') or step.get('who') or ''
    return f'{step["label"]}（{who}）' if who else step['label']


def my_progress_summary(user):
    """本人发起或参与的全部审批进度总览（复用工作台 approval_progress.mine）。"""
    data = approval_progress.mine(user)
    items = data.get('items') or []
    if not items:
        return '当前没有你发起或参与的在途/近期审批单。\n[打开工作台](/workbench)'
    lines = [f'**我的审批进度**（共 {len(items)} 项，展示前 {min(len(items), 10)} 项）']
    for idx, item in enumerate(items[:10], 1):
        steps = item.get('steps') or []
        now_steps = [_step_text(s) for s in steps if s.get('state') == 'now']
        no_step = next((s for s in steps if s.get('state') == 'no'), None)
        if no_step:
            stage = f'未通过：{_step_text(no_step)}' + (f'（{no_step["note"]}）' if no_step.get('note') else '')
        elif now_steps:
            stage = '当前待办：' + '、'.join(now_steps)
        else:
            stage = '已通过'
        amount = f'｜¥{item["amount"]}' if item.get('amount') else ''
        lines.append(f'{idx}. **{item["type_label"]}** {item["title"]}{amount}\n   {stage}')
    if len(items) > 10:
        lines.append(f'另有 {len(items) - 10} 项，请在工作台「审批进度」查看完整列表。')
    lines.append('[打开审批进度](/workbench)')
    return '\n'.join(lines)


def spoken(user, words):
    cleaned = words.strip('。.!！?？~ \t\r\n')
    if not cleaned or len(cleaned) > 30:
        return ''
    if SELF_HR.fullmatch(cleaned):
        return my_hr_summary(user)
    if PROGRESS.fullmatch(cleaned):
        return my_progress_summary(user)
    return ''
