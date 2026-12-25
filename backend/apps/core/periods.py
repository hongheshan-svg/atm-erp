"""Business cutoff, not a statutory accounting period or a duplicate ledger."""

import calendar
from datetime import date

from django.db import connection
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .api import Conflict
from .models import AuditLog, Company
from .permissions import ADMIN, require_role


def month_end(month_str):
    if not month_str or not isinstance(month_str, str) or len(month_str) != 7 or month_str[4] != '-':
        return None
    try:
        year, month = int(month_str[:4]), int(month_str[5:7])
        return date(year, month, calendar.monthrange(year, month)[1])
    except ValueError:
        return None


def mutation_lock(exclusive=False):
    # Readers run concurrently. A cutoff change waits for all in-flight writes.
    function = 'pg_advisory_xact_lock' if exclusive else 'pg_advisory_xact_lock_shared'
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT {function}(18360, 1)')


def check_dates(*dates):
    cutoff = Company.objects.filter(pk=1).values_list('locked_through', flat=True).first()
    if cutoff and any(d and d <= cutoff for d in dates):
        raise Conflict(
            f'业务已锁账至 {cutoff}。此日期的记录不能补录或更改，请联系管理员在公司资料中说明原因并重开期间。'
        )


def check_record(obj):
    name = obj._meta.model_name
    # 新增原始银行流水与承兑汇票只登记核对证据；不生成 Payment。既有锁定期记录不能借此修改。
    if name in {'payment', 'timeentry'} or (name in {'bankrecord', 'acceptancebill'} and not obj._state.adding):
        check_dates(obj.trade_date if name == 'acceptancebill' else obj.date)
    elif name == 'stockmove':
        check_dates(obj.received_date or timezone.localdate())
    elif name == 'entry':
        # 款项按本次登记或冲减实际发生的日期判断，而不是原单的建单日。今天做的采购退货、
        # 取消未收余量、取消费用和合同减额抵减只是顺带更新旧 Entry 的 credit_amount，
        # 不该因为原单落在已锁期间被拒；对应的资金和收发货事实由 payment / stockmove 各自校验。
        check_dates(timezone.localdate())
    elif name == 'hrattendanceperiod':
        check_dates(month_end(obj.month))
    elif name == 'hrattendancerecord':
        check_dates(month_end(obj.period.month))
    elif name == 'hrpayrollperiod':
        check_dates(month_end(obj.month), obj.pay_date)
    elif name == 'hrpayrollitem':
        check_dates(month_end(obj.period.month))
    elif name == 'invoice':
        check_dates(obj.invoice_date)
    elif name in {'companyexpense', 'auxiliarypurchase'}:
        check_dates(obj.date)
    elif name == 'expenseclaim' and obj.pay_date:
        check_dates(obj.pay_date)


def configure(actor, key, data):
    from apps.business.services.common import day, fields, text

    from .actions import perform

    def execute(user):
        fields(data, {'locked_through', 'expected_revision', 'reason'})
        company, _ = Company.objects.get_or_create(pk=1)
        if type(data.get('expected_revision')) is not int or data['expected_revision'] != company.period_revision:
            raise Conflict('锁账状态已变化，请刷新后重试。')
        reason = text(data, 'reason')
        date = day(data, 'locked_through') if data.get('locked_through') else None
        if date and date >= timezone.localdate():
            raise ValidationError({'locked_through': '只能锁定今天之前的已结束日期。'})
        before = company.locked_through
        company.locked_through = date
        company.period_revision += 1
        company.save(update_fields=['locked_through', 'period_revision'])
        AuditLog.objects.create(
            actor=user,
            operation='period.lock',
            resource='company:1',
            detail={
                'before': str(before) if before else None,
                'after': str(date) if date else None,
                'reason': reason,
                'revision': company.period_revision,
            },
        )
        return {'id': 1, 'locked_through': str(date) if date else None, 'period_revision': company.period_revision}

    return perform(
        actor=actor,
        key=key,
        operation='period.lock',
        payload=data,
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )
