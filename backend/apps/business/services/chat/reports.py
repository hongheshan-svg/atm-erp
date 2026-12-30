"""自动出报表：日报、周报、月报到点就发，也可以随时说一句要；数字都由程序计算，权限跟页面一样。"""

import io
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, Sum
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from rest_framework.exceptions import ValidationError

from apps.core import wecom_bot
from apps.core.permissions import MANAGERS, has_role, projects_for, reports_allowed

from ...models import ChatItem, Delivery, Entry, Payment, Project, PurchaseOrder, SalesOrder, StockMove, Task, TimeDraft
from .. import exceptions_radar, reports, weekly_report
from ..common import ZERO
from ..finance import split_balance
from ..payment_terms import with_balances
from ..weekly_report import _money
from .items import offer, register

NAMES = {'daily': '日报', 'weekly': '周报', 'monthly': '月报'}
DENIED = '你没有查看经营报表的权限，可以问“我的任务”“我的工时”。'


class Attachment(str):
    """回话里带一个文件。"""

    filename = ''
    content = b''


def scope_of(user):
    """能看经营报表的看全公司；项目经理看自己的项目；其他人没有报表。"""
    if reports_allowed(user):
        return 'business'
    return 'project' if has_role(user, MANAGERS) else None


def _projects(user, scope):
    rows = Project.objects.filter(is_stock_pool=False)
    return rows if scope == 'business' else projects_for(user, rows, MANAGERS)


def period_of(name, when, today):
    """报表的起止日期；“上周”“上月”往前推一段，日报只有当天。"""
    if name == 'daily':
        return when, when
    if name == 'weekly':
        return today - timedelta(days=6), today
    start = when.replace(day=1)
    following = (start + timedelta(days=32)).replace(day=1)
    return start, min(following - timedelta(days=1), today)


def _facts(user, scope, start, end):
    """这段时间发生了什么；(名称, 数字) 逐行列出，没有发生的也写 0，方便对比。"""
    # 全公司的数连同备货一起算；项目经理只算自己的项目。
    ids = (Project.objects.all() if scope == 'business' else _projects(user, scope)).values('pk')
    span = (start, end)
    paid = dict(
        Payment.objects.filter(date__range=span, entry__project__in=ids)
        .order_by()
        .values('entry__kind')
        .annotate(total=Sum('amount'))
        .values_list('entry__kind', 'total')
    )
    orders = PurchaseOrder.objects.filter(
        project__in=ids, order_date__range=span, status__in=['approved', 'partial', 'received']
    )
    bought = sum((line.quantity * line.unit_price for order in orders.prefetch_related('lines') for line in order.lines.all()), ZERO)  # fmt: skip
    shipped = Delivery.objects.filter(project__in=ids, shipped_date__range=span).aggregate(n=Sum('quantity'))['n'] or 0
    hours = (
        TimeDraft.objects.filter(task__project__in=ids, date__range=span)
        .exclude(status='rejected')
        .aggregate(hours=Sum('hours'), people=Count('user', distinct=True))
    )
    moves = StockMove.objects.filter(project__in=ids, created_at__date__range=span)
    rows = []
    if scope == 'business':
        signed = SalesOrder.objects.filter(status='signed', contract_date__range=span)
        total = signed.aggregate(total=Sum('contract_amount'))['total'] or ZERO
        rows.append(('新签合同', f'{signed.count()} 份，{_money(total)}'))
    rows += [
        ('客户回款', _money(paid.get('receivable') or ZERO)),
        ('对外付款', _money((paid.get('payable') or ZERO) + (paid.get('expense') or ZERO))),
        ('采购下单', f'{orders.count()} 张，{_money(bought)}'),
        ('收货', f'{moves.filter(kind="receipt").count()} 行'),
        ('领料', f'{moves.filter(kind="issue").count()} 行'),
        ('发货', f'{shipped} 台'),
        ('终验收', f'{Delivery.objects.filter(project__in=ids, accepted_date__range=span).count()} 批'),
        ('完成任务', f'{Task.objects.filter(project__in=ids, status="done", completed_date__range=span).count()} 项'),
        ('填报工时', f'{(hours["hours"] or ZERO).normalize():f} 小时，{hours["people"]} 人'),
    ]
    return rows


def _state(user, scope, today):
    """眼下的状态：逾期、待批和主要异常。"""
    projects = _projects(user, scope).filter(status__in=['active', 'delivering'])
    late = Task.objects.filter(project__in=projects, status='open', due_date__lt=today).count()
    lines = [
        f'在执行项目 {projects.count()} 个，超过交期 {projects.filter(due_date__lt=today).count()} 个，逾期任务 {late} 项。',
        f'等审批的采购单 {PurchaseOrder.objects.filter(project__in=projects, status="submitted").count()} 张。',
    ]
    risks = exceptions_radar.radar(user)
    if risks['items']:
        lines.append(f'需要留意 {risks["total_count"]} 项，其中高风险 {risks["high_count"]} 项：')
        lines += [f'• {row["title"]}：{row["summary"]}' for row in risks['items'][:6]]
    return lines


def build(user, name, when=None):
    """返回 (标题, 正文)。"""
    scope, today = scope_of(user), timezone.localdate()
    if scope is None:
        raise ValidationError(DENIED)
    when = min(when or today, today)
    owner = '经营' if scope == 'business' else '项目'
    if name == 'weekly':
        report = weekly_report.report(user, {'scope': scope})
        body = '\n\n'.join(
            f'**{section["title"]}**\n' + '\n'.join(f'• {line}' for line in section['lines'])
            for section in report['sections']
        )
        return f'{report["title"]}（{report["period"]["start"]} 至 {report["period"]["end"]}）', body
    start, end = period_of(name, when, today)
    facts = _facts(user, scope, start, end)
    finance_keys = {'新签合同', '客户回款', '对外付款', '采购下单'}
    fin_rows = [f'{label}：{value}' for label, value in facts if label in finance_keys]
    ops_rows = [f'{label}：{value}' for label, value in facts if label not in finance_keys]
    lines = []
    if fin_rows:
        lines += ['**📊 经营与资金**', *fin_rows]
    if ops_rows:
        lines += ['', '**🚀 交付与执行**', *ops_rows]
    if end == today or name == 'monthly':
        lines += ['', '**📌 当前状态与风险**', *_state(user, scope, today)]
    label = f'{start:%Y-%m-%d}' if name == 'daily' else f'{start.year} 年 {start.month} 月'
    return f'{owner}{NAMES[name]}（{label}）', '\n'.join(lines)


def give(user, name, when=None, *, key, again=False):
    """把报表做成一张卡片：正文直接看，要表格点按钮。"""
    title, body = build(user, name, when)
    offer(
        user,
        'report',
        key,
        title,
        body,
        buttons=[['file', '发 Excel 给我', 1], ['ok', '知道了', 2]],
        payload={'name': name, 'date': (when or timezone.localdate()).isoformat()},
        link='/reports' if scope_of(user) == 'business' else '/projects',
        again=again,
    )
    return f'{title}出好了。'


# ---- Excel ----

PROJECT_COLUMNS = (
    ('code', '项目号'),
    ('name', '项目'),
    ('manager', '项目经理'),
    ('due_date', '交期'),
    ('contract_amount', '合同额'),
    ('budget', '预算'),
    ('actual_cost', '实际成本'),
    ('committed_cost', '在途采购'),
    ('forecast_cost', '预计成本'),
    ('gross_profit', '当前毛利'),
    ('projected_margin_pct', '预计毛利率%'),
    ('receivable', '未收'),
    ('overdue_receivable', '逾期应收'),
    ('payable', '未付'),
    ('overdue_payable', '逾期应付'),
)
PROFIT = {'gross_profit', 'projected_margin_pct'}  # 只给能看经营报表的人
MONEY = {name for name, _ in PROJECT_COLUMNS} - {'code', 'name', 'manager', 'due_date'}


def _sheet(book, title, head, rows):
    sheet = book.create_sheet(title)
    sheet.append(head)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        sheet.append(row)
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, Decimal):
                cell.number_format = '#,##0.00'
            elif isinstance(cell.value, str):
                cell.data_type = 's'  # 名称以等号开头时按文字写，不当公式算
    for index in range(1, len(head) + 1):
        widest = max(len(str(cell.value or '')) for cell in sheet[get_column_letter(index)])
        sheet.column_dimensions[get_column_letter(index)].width = min(48, max(10, widest * 1.6))
    sheet.freeze_panes = 'A2'


def workbook(user, name, when):
    scope, today = scope_of(user), timezone.localdate()
    if scope is None:
        raise ValidationError(DENIED)
    start, end = period_of(name, min(when, today), today)
    title, body = build(user, name, when)
    book = Workbook()
    book.remove(book.active)
    _sheet(book, '本期', ['项目', '数字'], _facts(user, scope, start, end))
    allowed = set(_projects(user, scope).values_list('pk', flat=True))
    rows = [row for row in reports.summary({}, export=True)['results'] if row['id'] in allowed]
    columns = [row for row in PROJECT_COLUMNS if scope == 'business' or row[0] not in PROFIT]
    _sheet(
        book,
        '项目成本与收付',
        [label for _, label in columns],
        [
            [Decimal(row[key]) if key in MONEY and row[key] is not None else str(row[key] or '') for key, _ in columns]
            for row in rows
        ],
    )
    owed = []
    entries = Entry.objects.filter(project__in=allowed, due_date__lt=today).select_related(
        'project__customer', 'purchase__supplier'
    )
    for entry in with_balances(entries.order_by('kind', 'due_date', 'pk')):
        overdue = next(
            (value for key, value in split_balance(entry, today).items() if key.startswith('overdue_')), ZERO
        )
        if overdue > ZERO:
            partner = entry.purchase.supplier if entry.purchase_id else entry.project.customer
            owed.append(
                [
                    entry.get_kind_display(),
                    entry.project.code,
                    partner.name if partner else '',
                    entry.title,
                    str(entry.due_date),
                    (today - entry.due_date).days,
                    overdue,
                ]
            )
    _sheet(book, '逾期款项', ['类型', '项目号', '往来单位', '款项', '到期日', '逾期天数', '逾期金额'], owed)
    _sheet(book, '说明', ['内容'], [[title], *([line.replace('**', '')] for line in body.split('\n') if line)])
    content = io.BytesIO()
    book.save(content)
    reply = Attachment(f'{title}的表格发给你了。')
    reply.filename, reply.content = f'{title}.xlsx', content.getvalue()
    return reply


def _send_file(user, item, button):
    if button != 'file':
        return ''
    return workbook(user, item.payload['name'], date.fromisoformat(item.payload['date']))


@register(
    'report',
    after=_send_file,
    waiting=lambda user, item: (
        scope_of(user) == ('business' if item.link == '/reports' else 'project')
        and item.created_at > timezone.now() - timedelta(days=7)
    ),
)
def _report(user, item, button, words, key):
    return '正在做表格，马上发来。' if button == 'file' else '好的。'


# ---- 到点自动发 ----


def due(user, now):
    """项目经理和管理层：工作日 18 点发日报，周五 16 点半发周报，每月 1 到 5 号发上月月报。"""
    scope, today, clock = scope_of(user), now.date(), now.hour * 60 + now.minute
    if scope is None or clock > 21 * 60 or not wecom_bot.reports_on():
        return
    wanted = []
    if now.weekday() < 5 and clock >= 18 * 60:
        wanted.append(('daily', today, f'report:daily:{today}'))
    if now.weekday() == 4 and clock >= 16 * 60 + 30:
        wanted.append(('weekly', today, f'report:weekly:{today}'))
    if today.day <= 5 and clock >= 9 * 60:
        last = today.replace(day=1) - timedelta(days=1)
        wanted.append(('monthly', last, f'report:monthly:{last:%Y-%m}'))
    sent = set(ChatItem.objects.filter(user=user, key__in=[key for *_, key in wanted]).values_list('key', flat=True))
    for name, when, key in wanted:
        if key not in sent:
            give(user, name, when, key=key)
