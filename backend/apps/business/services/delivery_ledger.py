"""已交付设备台账：序列号、物流、整改与遗留清单与跨项目质保到期查询。"""

from datetime import timedelta

from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.api import Conflict
from apps.core.permissions import (
    MANAGERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    has_role,
    project_allowed,
    projects_for,
)

from ..models import Delivery, DeliveryPunchItem, Project
from .common import ZERO, audit, day, event_date, fields, identity, lookup, project_action, save, state, text

LEDGER_READERS = OPERATION_ROLES | {'sales_manager'}
WARRANTY_FILTERS = {'in_warranty', 'expiring_30', 'expiring_60', 'expired', 'unaccepted'}


def serial_text(data, key='serial_numbers'):
    value = data.get(key, '')
    if not isinstance(value, str) or len(value) > 5000:
        raise ValidationError({key: '设备序列号请填写不超过 5000 字符的文本，多台可逐行填写。'})
    return '\n'.join(line.strip() for line in value.strip().splitlines() if line.strip())


def update_metadata(actor, key, delivery_id, data):
    source = lookup(Delivery, delivery_id)

    def execute(user, project):
        fields(data, {'serial_numbers', 'logistics_info', 'note', 'signed_by', 'document', 'reason'})
        if project.status == 'cancelled':
            raise Conflict('项目已取消，不能修改交付资料。')
        delivery = get_object_or_404(Delivery.objects.select_for_update(), pk=source.pk, project=project)
        names = ('serial_numbers', 'logistics_info', 'note', 'signed_by', 'sign_document_id')
        before = {name: getattr(delivery, name) for name in names}
        if 'serial_numbers' in data:
            delivery.serial_numbers = serial_text(data)
        if 'logistics_info' in data:
            delivery.logistics_info = text(data, 'logistics_info', default='', maximum=500)
        if 'note' in data:
            delivery.note = text(data, 'note', default='', maximum=500)
        if {'signed_by', 'document'} & data.keys():
            correct_signature(user, project, delivery, data)
        save(delivery, user)
        return audit(
            user,
            'delivery.metadata',
            delivery,
            before=before,
            after={name: getattr(delivery, name) for name in names},
            reason=text(data, 'reason', default='') or '更新交付资料',
        )

    return project_action(
        actor,
        key,
        'delivery.metadata',
        source.project_id,
        {'delivery': source.pk, 'data': data},
        PRODUCTION_MANAGERS,
        execute,
    )


def correct_signature(user, project, delivery, data):
    """供应商直发的签收人写错、签收单传错时更正；签收单只能换，不能去掉。"""
    from .trade import _signed_document

    if not project_allowed(user, project, MANAGERS):
        raise PermissionDenied('签收人和签收单由项目经理更正。')
    if not delivery.direct:
        raise Conflict('只有供应商直发的批次登记了签收人和签收单。')
    text(data, 'reason')
    if 'signed_by' in data:
        delivery.signed_by = text(data, 'signed_by', maximum=80)
    if data.get('document') not in (None, '') and str(data['document']) != str(delivery.sign_document_id):
        delivery.sign_document = _signed_document(project, data)


SHIP_TRIGGERS = ('first_shipment', 'all_shipped')


def ship_date_limits(delivery):
    """更正发货日期的允许范围：不早于签约，不晚于本批已登记的安装、验收事实；附带是哪一项卡住。"""
    project = delivery.project
    earliest = (project.contract_date, '签约日期') if project.contract_date else None
    later = [(delivery.accepted_date, '本批验收日期')]
    for task in delivery.tasks.exclude(status='cancelled').filter(kind__in=['install', 'acceptance']):
        later += [
            (task.started_date, f'「{task.title}」实际开始日期'),
            (task.completed_date, f'「{task.title}」实际完成日期'),
        ]
    later = [row for row in later if row[0]]
    return earliest, min(later, key=lambda row: row[0]) if later else None


def ship_date_entries(project, *, lock=False):
    """到期日已按发货日期起算的应收：能否随更正重算，不能时写明原因。已收清的不列。"""
    from .finance import balance

    query = project.entries.filter(
        kind='receivable', cancelled=False, trigger__in=SHIP_TRIGGERS, triggered_on__isnull=False
    ).order_by('due_date', 'pk')
    result = []
    for entry in query.select_for_update() if lock else query:
        if balance(entry) <= ZERO:
            continue
        # 到期日不等于「起算日 + 天数」说明财务已单独调整过，更正发货日期不能覆盖这个约定。
        result.append((entry, entry.due_date != entry.triggered_on + timedelta(days=entry.trigger_days)))
    return result


def recalculated_due_date(entry, adjusted, dates):
    """按当前发货日期应有的到期日；已一致、财务单独调整过或起算事件不成立时为 None。"""
    happened = dates.get(entry.trigger)
    if adjusted or happened is None or happened == entry.triggered_on:
        return None
    return happened + timedelta(days=entry.trigger_days)


def ship_date_check(delivery):
    """更正发货日期前的只读信息：允许范围和受影响的收款节点（不含金额）。"""
    from .finance import trigger_dates

    dates = trigger_dates(delivery.project)
    earliest, latest = ship_date_limits(delivery)
    return {
        'shipped_date': delivery.shipped_date,
        'earliest': {'date': earliest[0], 'label': earliest[1]} if earliest else None,
        'latest': {'date': latest[0], 'label': latest[1]} if latest else None,
        'entries': [
            {
                'id': entry.pk,
                'title': entry.title or '收款节点',
                'trigger_label': entry.get_trigger_display(),
                'trigger_days': entry.trigger_days,
                'due_date': entry.due_date,
                'adjusted': adjusted,
                # 上次更正时没有勾选重算的，给出按当前发货日期应有的到期日，供补算。
                'pending_due_date': recalculated_due_date(entry, adjusted, dates),
            }
            for entry, adjusted in ship_date_entries(delivery.project)
        ],
    }


def correct_ship_date(actor, key, delivery_id, data):
    """发货日期登记错误时更正：只改日期，数量、领料和验收事实不变；收款到期日仅在明确勾选后按新日期重算。"""
    source = lookup(Delivery, delivery_id)

    def execute(user, project):
        from .finance import trigger_dates
        from .milestones import sync_milestones

        fields(data, {'date', 'expected_date', 'adjust_due_dates', 'reason'})
        state(project, {'delivering', 'warranty'})
        delivery = get_object_or_404(Delivery.objects.select_for_update(), pk=source.pk, project=project)
        before = delivery.shipped_date
        if day(data, 'expected_date') != before:
            raise Conflict('发货日期已被他人更正，请刷新后重试。')
        date = event_date(data)
        adjust = data.get('adjust_due_dates', False)
        if not isinstance(adjust, bool):
            raise ValidationError({'adjust_due_dates': '必须为布尔值。'})
        # 日期不变只用于补算：上次更正漏勾「重算收款到期日」。
        if date == before and not adjust:
            raise ValidationError({'date': '新发货日期与当前登记的日期相同。'})
        reason = text(data, 'reason')
        earliest, latest = ship_date_limits(delivery)
        if earliest and date < earliest[0]:
            raise ValidationError({'date': f'发货日期不能早于{earliest[1]} {earliest[0].isoformat()}。'})
        if latest and date > latest[0]:
            raise ValidationError({'date': f'发货日期不能晚于{latest[1]} {latest[0].isoformat()}。'})
        if date != before:
            delivery.shipped_date = date
            save(delivery, user)
            sync_milestones(user, project)
        changed = []
        if adjust:
            dates = trigger_dates(project)
            for entry, adjusted in ship_date_entries(project, lock=True):
                due = recalculated_due_date(entry, adjusted, dates)
                if due is None:
                    continue
                old = entry.due_date
                entry.triggered_on, entry.due_date = dates[entry.trigger], due
                save(entry, user)
                audit(
                    user,
                    'entry.due_date',
                    entry,
                    before=old.isoformat(),
                    after=entry.due_date.isoformat(),
                    reason=f'{"随" if date != before else "补按"} {delivery.code} 更正发货日期重算：{reason}',
                )
                changed.append(
                    {
                        'id': entry.pk,
                        'title': entry.title or '收款节点',
                        'before': old.isoformat(),
                        'after': entry.due_date.isoformat(),
                    }
                )
        if date == before and not changed:
            raise ValidationError({'date': '发货日期没有变化，收款到期日也已与发货日期一致，无需重算。'})
        result = audit(
            user,
            'delivery.ship_date',
            delivery,
            before=before.isoformat(),
            after=date.isoformat(),
            adjusted_entries=len(changed),
            reason=reason,
        )
        return {**result, 'shipped_date': date.isoformat(), 'entries': changed}

    return project_action(
        actor,
        key,
        'delivery.ship_date',
        source.project_id,
        {'delivery': source.pk, 'data': data},
        MANAGERS,
        execute,
    )


def punch_rows(delivery):
    return [
        {
            'id': item.pk,
            'stage': item.stage,
            'stage_label': item.get_stage_display(),
            'title': item.title,
            'status': item.status,
            'owner': item.owner_id,
            'owner_name': (item.owner.display_name or item.owner.username) if item.owner else '',
            'closed_at': item.closed_at,
            'note': item.note,
            'due_date': item.due_date,
            'overdue': bool(item.status == 'open' and item.due_date and item.due_date < timezone.localdate()),
            'source': 'material' if item.item_id else 'task' if item.task_id else '',
            'created_at': item.created_at,
        }
        for item in delivery.punch_items.select_related('owner').order_by('stage', 'pk')
    ]


def punch_owner(project, data):
    if data.get('owner') in (None, ''):
        return None
    from .execution import is_project_participant

    owner = User.objects.filter(pk=identity(data['owner'], 'owner'), is_active=True).first()
    if owner is None or not is_project_participant(project, owner):
        raise ValidationError({'owner': '整改负责人必须是本项目在职成员。'})
    return owner


def add_punch(actor, key, delivery_id, data):
    source = lookup(Delivery, delivery_id)

    def execute(user, project):
        fields(data, {'stage', 'title', 'owner', 'note', 'due_date'})
        if project.status in {'closed', 'cancelled'}:
            raise Conflict('项目已结项或取消，不能新增整改项。')
        delivery = get_object_or_404(Delivery.objects.select_for_update(), pk=source.pk, project=project)
        stage = data.get('stage', 'fat')
        if stage not in DeliveryPunchItem.Stage.values:
            raise ValidationError({'stage': '请选择出厂预验收 (FAT) 或现场终验收 (SAT)。'})
        owner = punch_owner(project, data)
        item = save(
            DeliveryPunchItem(
                delivery=delivery,
                stage=stage,
                title=text(data, 'title', maximum=200),
                owner=owner,
                note=text(data, 'note', default='', maximum=500),
                due_date=day(data, 'due_date', optional=True),
            ),
            user,
        )
        return audit(user, 'delivery.punch_add', item, delivery=delivery.pk)

    return project_action(
        actor,
        key,
        'delivery.punch_add',
        source.project_id,
        {'delivery': source.pk, 'data': data},
        PRODUCTION_MANAGERS,
        execute,
    )


def toggle_punch(actor, key, delivery_id, item_id, data):
    source = lookup(Delivery, delivery_id)

    def execute(user, project):
        fields(data, {'note'})
        if project.status == 'cancelled':
            raise Conflict('项目已取消，不能调整整改项。')
        item = get_object_or_404(DeliveryPunchItem.objects.select_for_update(), pk=identity(item_id), delivery=source)
        if item.status == 'open':
            item.status, item.closed_at = 'closed', timezone.now()
        else:
            if project.status == 'closed':
                raise Conflict('项目已结项，请先重新打开项目。')
            item.status, item.closed_at, item.supplied_quantity = 'open', None, ZERO
        if 'note' in data:
            item.note = text(data, 'note', default='', maximum=500)
        save(item, user)
        return audit(user, 'delivery.punch_toggle', item, status=item.status)

    return project_action(
        actor,
        key,
        'delivery.punch_toggle',
        source.project_id,
        {'delivery': source.pk, 'item': item_id, 'data': data},
        PRODUCTION_MANAGERS,
        execute,
    )


def visible_deliveries(user):
    if not has_role(user, LEDGER_READERS):
        raise PermissionDenied('没有此操作权限。')
    allowed = Q(pk__in=[])
    if has_role(user, OPERATION_ROLES):
        allowed |= Q(project__in=projects_for(user, Project.objects.all()))
    if has_role(user, {'sales_manager'}):
        allowed |= Q(project__sale__manager=user, project__sale__is_deleted=False)
    return Delivery.objects.filter(allowed).exclude(project__is_stock_pool=True)


def warranty_status(delivery, today):
    if not delivery.accepted_date or not delivery.warranty_until:
        return 'unaccepted'
    if delivery.warranty_until < today:
        return 'expired'
    days = (delivery.warranty_until - today).days
    if days <= 30:
        return 'expiring_30'
    if days <= 60:
        return 'expiring_60'
    return 'in_warranty'


STATUS_LABELS = {
    'unaccepted': '待验收',
    'in_warranty': '质保期内',
    'expiring_30': '30 天内到期',
    'expiring_60': '60 天内到期',
    'expired': '已过保',
}


def ledger(user, params):
    today = timezone.localdate()
    deliveries = visible_deliveries(user).select_related('project__customer')
    customer = params.get('customer')
    if customer:
        deliveries = deliveries.filter(project__customer_id=identity(customer, 'customer'))
    search = str(params.get('search') or '').strip()[:100]
    if search:
        deliveries = deliveries.filter(
            Q(code__icontains=search)
            | Q(project__code__icontains=search)
            | Q(project__name__icontains=search)
            | Q(project__customer__name__icontains=search)
            | Q(serial_numbers__icontains=search)
            | Q(historical_reference__icontains=search)
        )
    wanted = params.get('warranty_status') or ''
    if wanted and wanted not in WARRANTY_FILTERS:
        raise ValidationError({'warranty_status': '请选择有效的质保状态。'})
    if wanted == 'unaccepted':
        deliveries = deliveries.filter(accepted_date__isnull=True)
    elif wanted == 'expired':
        deliveries = deliveries.filter(warranty_until__lt=today)
    elif wanted == 'expiring_30':
        deliveries = deliveries.filter(warranty_until__gte=today, warranty_until__lte=today + timedelta(days=30))
    elif wanted == 'expiring_60':
        deliveries = deliveries.filter(warranty_until__gte=today, warranty_until__lte=today + timedelta(days=60))
    elif wanted == 'in_warranty':
        deliveries = deliveries.filter(warranty_until__gte=today)
    deliveries = deliveries.annotate(
        open_punch=Count(
            'punch_items', filter=Q(punch_items__status='open', punch_items__is_deleted=False), distinct=True
        ),
        service_count=Count('tasks', filter=Q(tasks__kind='service', tasks__is_deleted=False), distinct=True),
        service_lines=Count(
            'tasks__service_purchases',
            distinct=True,
            filter=Q(
                tasks__is_deleted=False,
                tasks__kind='service',
                tasks__service_purchases__is_deleted=False,
                tasks__service_purchases__purchase__is_deleted=False,
                tasks__service_purchases__purchase__status__in=['approved', 'partial', 'received'],
            ),
        ),
    ).order_by('warranty_until', '-shipped_date', '-pk')
    try:
        page = max(1, int(params.get('page', 1)))
        page_size = min(200, max(1, int(params.get('page_size', 20))))
    except (TypeError, ValueError) as exc:
        raise ValidationError('分页参数无效。') from exc
    count = deliveries.count()
    rows = []
    for delivery in deliveries[(page - 1) * page_size : page * page_size]:
        status = warranty_status(delivery, today)
        rows.append(
            {
                'id': delivery.pk,
                'code': delivery.code,
                'project': delivery.project_id,
                'project_code': delivery.project.code,
                'project_name': delivery.project.name,
                'project_status': delivery.project.status,
                'historical_reference': delivery.historical_reference,
                'service_lines': delivery.service_lines,
                'customer': delivery.project.customer_id,
                'customer_name': delivery.project.customer.name,
                'quantity': delivery.quantity,
                'is_trade': delivery.project.is_trade,
                'shipped_date': delivery.shipped_date,
                'accepted_date': delivery.accepted_date,
                'warranty_until': delivery.warranty_until,
                'days_left': (delivery.warranty_until - today).days if delivery.warranty_until else None,
                'warranty_status': status,
                'warranty_label': STATUS_LABELS[status],
                'serial_numbers': delivery.serial_numbers,
                'logistics_info': delivery.logistics_info,
                'open_punch': delivery.open_punch,
                'service_count': delivery.service_count,
            }
        )
    return {'count': count, 'results': rows}


def expiring_rows(user):
    today = timezone.localdate()
    deliveries = (
        visible_deliveries(user)
        .filter(accepted_date__isnull=False, warranty_until__gte=today, warranty_until__lte=today + timedelta(days=60))
        .select_related('project__customer')
        .order_by('warranty_until', 'pk')
    )
    return [
        {
            'id': delivery.pk,
            'project': delivery.project_id,
            'code': delivery.code,
            'title': f'{delivery.code} {delivery.project.name}',
            'project_name': delivery.project.name,
            'customer_name': delivery.project.customer.name,
            'due_date': delivery.warranty_until,
            'days_left': (delivery.warranty_until - today).days,
        }
        for delivery in deliveries
    ]
