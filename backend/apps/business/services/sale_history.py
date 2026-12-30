"""销售合同变更记录：签约、更正、补充协议、调整工期、转交、补充说明等按时间合成一条时间线。

不另建版本表，直接读取各动作已写入的审计和补充协议台账。签约记为第 1 版合同，之后每次更正或补充协议
（以及撤销后重新签约）生成新的一版；工期、负责人、说明等不改变合同条款的变更只记录、不加版本号。
每条记录列出变化的字段及原值、新值；没有金额权限时隐藏金额字段。
"""

from apps.accounts.models import User
from apps.core.models import AuditLog

from ..models import Partner
from ..serializers import ambiguous_people, person_name

LABELS = {
    'name': '项目名称',
    'customer': '客户',
    'manager': '销售负责人',
    'requirements': '需求说明',
    'due_date': '交期',
    'equipment_quantity': '设备数量',
    'warranty_months': '质保月数',
    'contract_number': '合同编号',
    'date': '签约日期',
    'contract_amount': '合同金额',
    'amount': '金额',
    'title': '收款节点',
    'trigger': '起算方式',
    'trigger_days': '起算天数',
}
MONEY = {'contract_amount', 'amount'}
# 项目编辑里与合同共用的字段（与 corrections.SHARED_SALE_FIELDS 一致）；成员、项目负责人属于项目内部安排，不列入合同记录。
PROJECT_SHARED = ('name', 'customer', 'requirements', 'due_date', 'equipment_quantity', 'warranty_months')
SALE_OPERATIONS = {
    'sale.sign': '签约',
    'sale.correct': '更正合同',
    'sale.unsign': '撤销签约',
    'sale.transfer': '转交负责人',
    'sale.info': '修改需求说明',
    'sale.cancel': '取消',
}
PROJECT_OPERATIONS = {'project.delay': '调整工期', 'project.edit': '修改项目资料'}
VERSIONED = {'sale.sign', 'sale.correct', 'sale.amend'}


def diff(before, after, money, prefix=''):
    rows = []
    for key in sorted(
        set(before or {}) | set(after or {}),
        key=lambda name: (list(LABELS).index(name) if name in LABELS else len(LABELS), name),
    ):
        old, new = (before or {}).get(key), (after or {}).get(key)
        if old == new or (key in MONEY and not money):
            continue
        rows.append({'field': prefix + LABELS.get(key, key), 'before': old, 'after': new})
    return rows


def people(ids):
    ambiguous = ambiguous_people()
    return {user.pk: person_name(user, ambiguous) for user in User.objects.filter(pk__in=[pk for pk in ids if pk])}


def history(sale, *, money):
    """时间线按发生先后排列；version 为该条生成的合同版本号，不改变合同条款的记录为 None。"""
    logs = list(
        AuditLog.objects.filter(resource=f'salesorder:{sale.pk}', operation__in=SALE_OPERATIONS).select_related('actor')
    )
    if sale.project_id:
        logs += list(
            AuditLog.objects.filter(
                resource=f'project:{sale.project_id}', operation__in=['project.delay', 'project.edit']
            ).select_related('actor')
        )
    amendments = list(sale.amendments.select_related('created_by').order_by('pk'))
    amendment_logs = {
        log.resource: log
        for log in AuditLog.objects.filter(
            operation='sale.amend', resource__in=[f'contractamendment:{row.pk}' for row in amendments]
        ).select_related('actor')
    }
    ambiguous = ambiguous_people()
    managers = people(
        [log.detail.get(side) for log in logs if log.operation == 'sale.transfer' for side in ('before', 'after')]
    )
    customers = dict(
        Partner.objects.filter(
            pk__in=[
                (log.detail.get(side) or {}).get('customer')
                for log in logs
                if log.operation in ('project.edit', 'sale.correct')
                for side in ('before', 'after')
            ]
        ).values_list('pk', 'name')
    )
    events = []
    for log in logs:
        detail, changes = log.detail, []
        if log.operation == 'sale.sign':
            changes = [{'field': '合同编号', 'before': None, 'after': detail.get('contract_number')}]
            if money:
                changes.append({'field': '合同金额', 'before': None, 'after': detail.get('amount')})
        elif log.operation == 'sale.correct':
            before = dict(detail.get('before') or {})
            after = dict(detail.get('after') or {})
            for side in (before, after):
                if 'customer' in side:
                    side['customer'] = customers.get(side['customer'], side['customer'])
            changes = diff(before, after, money)
            for row in detail.get('milestones', []):
                title = (row.get('after') or {}).get('title') or (row.get('before') or {}).get('title') or ''
                prefix = f'收款节点「{title}」' if row.get('entry') else f'新增收款节点「{title}」'
                changes += diff(row.get('before'), row.get('after'), money, prefix + ' ')
            for row in detail.get('removed', []):
                changes.append(
                    {
                        'field': f'删除收款节点「{row.get("title", "")}」',
                        'before': row.get('amount') if money else None,
                        'after': None,
                    }
                )
        elif log.operation == 'sale.transfer':
            changes = [
                {
                    'field': '销售负责人',
                    'before': managers.get(detail.get('before')),
                    'after': managers.get(detail.get('after')),
                }
            ]
        elif log.operation == 'sale.info':
            changes = [{'field': '需求说明', 'before': detail.get('before'), 'after': detail.get('after')}]
        elif log.operation == 'project.edit':
            # 新记录只列实际回写的合同字段。保留老版本曾经同步的交期变更。
            shared = set(PROJECT_SHARED).intersection(detail.get('sale_synced', PROJECT_SHARED))
            before = {key: value for key, value in (detail.get('before') or {}).items() if key in shared}
            after = {key: value for key, value in (detail.get('after') or {}).items() if key in shared}
            for side in (before, after):
                if 'customer' in side:
                    side['customer'] = customers.get(side['customer'], side['customer'])
            changes = diff(before, after, money)
            if not changes:
                continue
        elif log.operation == 'project.delay':
            label = '客户原因' if detail.get('cause') == 'customer' else '我方原因'
            changes = [
                {
                    'field': f'交期（{label}，{detail.get("days", 0)} 天）',
                    'before': detail.get('before'),
                    'after': detail.get('after'),
                }
            ]
        events.append(
            {
                'key': f'log-{log.pk}',
                'date': log.created_at,
                'actor': person_name(log.actor, ambiguous),
                'operation': log.operation,
                'label': PROJECT_OPERATIONS.get(log.operation) or SALE_OPERATIONS[log.operation],
                'reason': detail.get('reason', ''),
                'changes': changes,
            }
        )
    for row in amendments:
        log = amendment_logs.get(f'contractamendment:{row.pk}')
        events.append(
            {
                'key': f'amendment-{row.pk}',
                'date': log.created_at if log else row.created_at,
                'actor': person_name(log.actor if log else row.created_by, ambiguous),
                'operation': 'sale.amend',
                'label': '补充协议',
                'reason': row.reason,
                'changes': diff(row.before, row.after, money),
            }
        )
    events.sort(key=lambda event: event['date'])
    version = 0
    for event in events:
        event['version'] = None
        if event['operation'] in VERSIONED:
            version += 1
            event['version'] = version
    return {'current_version': version, 'events': events}
