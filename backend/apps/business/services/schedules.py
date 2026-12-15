"""项目工期调整：非标项目常因客户或我方原因延误，调整交期时记录原因归属，未完成任务的计划日期随之顺延。

客户原因（客户推迟验收、图纸确认晚、场地未就绪等）由销售负责人或项目经理调整；我方原因只由项目经理或管理员调整。
每次调整留痕，可按原因汇总累计延误天数，用于复盘和与客户沟通。
"""

from datetime import timedelta

from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.permissions import SALES_ADMINS, has_role, project_allowed, require_role

from ..models import Project, SalesOrder
from .common import audit, day, fields, identity, save, state, text

CAUSES = {'customer': '客户原因', 'internal': '我方原因'}
OPERATION = 'project.delay'
OPEN = {'active', 'delivering'}


def _allowed(user, sale, cause=None):
    """调整合同工期会改写销售单交期和收款节点：管理员、总经理可按任一原因调整；销售负责人只能登记客户原因。

    项目经理不改销售单，延误需由总经理（我方原因）或销售负责人（客户原因）登记。
    """
    if has_role(user, SALES_ADMINS) and project_allowed(user, sale.project, SALES_ADMINS):
        return True
    if has_role(user, {'sales_manager'}) and sale.manager_id == user.pk:
        if cause == 'internal':
            raise PermissionDenied('我方原因造成的延误由总经理调整；销售负责人只能登记客户原因。')
        return True
    raise PermissionDenied('只有总经理、管理员或本合同的销售负责人可以调整工期。')


def history(actor, sale_id):
    sale = get_object_or_404(SalesOrder.objects.select_related('project'), pk=identity(sale_id))
    if not sale.project_id:
        raise Conflict('请先签约。')
    _allowed(actor, sale)
    project = sale.project
    logs = AuditLog.objects.filter(operation=OPERATION, resource=f'project:{project.pk}').select_related('actor')
    rows = [
        {
            'created_at': log.created_at,
            'actor': log.actor.display_name or log.actor.username,
            'cause': log.detail.get('cause'),
            'cause_label': CAUSES.get(log.detail.get('cause'), ''),
            'before': log.detail.get('before'),
            'after': log.detail.get('after'),
            'days': log.detail.get('days'),
            'reason': log.detail.get('reason'),
            'shifted': log.detail.get('shifted', 0),
            'receivables': len(log.detail.get('receivables', [])),
        }
        for log in logs.order_by('-pk')
    ]
    totals = {cause: sum(row['days'] or 0 for row in rows if row['cause'] == cause) for cause in CAUSES}
    return {
        'project': project.pk,
        'due_date': project.due_date,
        'status': project.status,
        'totals': totals,
        'can_internal': has_role(actor, SALES_ADMINS) and project_allowed(actor, project, SALES_ADMINS),
        'results': rows,
    }


def delay(actor, key, sale_id, data):
    context = {}

    def authorize(user):
        user.refresh_from_db(fields=['role', 'additional_roles', 'is_active', 'is_superuser'])
        require_role(user, SALES_ADMINS | {'sales_manager'})
        initial = get_object_or_404(SalesOrder.objects, pk=identity(sale_id))
        if not initial.project_id:
            raise Conflict('请先签约。')
        project = get_object_or_404(Project.objects.select_for_update(), pk=initial.project_id)
        sale = get_object_or_404(SalesOrder.objects.select_for_update(), pk=initial.pk, project=project)
        _allowed(user, sale, data.get('cause') if isinstance(data, dict) else None)
        context.update(sale=sale, project=project)

    def execute(user):
        sale, project = context['sale'], context['project']
        fields(data, {'due_date', 'cause', 'reason', 'shift_tasks', 'shift_receivables'})
        state(project, OPEN)
        cause = data.get('cause')
        if cause not in CAUSES:
            raise ValidationError({'cause': '请选择延误原因：客户原因或我方原因。'})
        due_date = day(data, 'due_date')
        before = project.due_date
        if due_date == before:
            raise ValidationError({'due_date': '新交期与原交期相同。'})
        if project.contract_date and due_date < project.contract_date:
            raise ValidationError({'due_date': '交期不能早于签约日期。'})
        reason = text(data, 'reason', maximum=500)
        shift = data.get('shift_tasks', True)
        if not isinstance(shift, bool):
            raise ValidationError({'shift_tasks': '请选择是否顺延未完成任务。'})
        days = (due_date - before).days if before else 0
        shifted = []
        if shift and days:
            for task in (
                project.tasks.select_for_update(of=('self',))
                .select_related('delivery')
                .filter(status='open', due_date__isnull=False)
            ):
                target = task.due_date + timedelta(days=days)
                # 安装、验收不能早于本批发货日期；提前时这类任务保持原计划。
                if task.delivery_id and target < task.delivery.shipped_date:
                    continue
                shifted.append({'task': task.pk, 'before': task.due_date.isoformat(), 'after': target.isoformat()})
                task.due_date = target
                save(task, user)
        # 客户原因延误默认顺延未收清的固定日期收款节点，免得客户自己推迟却显示成逾期应收；
        # 按发货、验收起算的节点随实际日期自动计算，不在这里改。我方原因默认不动合同收款日。
        move_money = data.get('shift_receivables', cause == 'customer')
        if not isinstance(move_money, bool):
            raise ValidationError({'shift_receivables': '请选择是否顺延收款节点。'})
        receivables = []
        if move_money and days:
            from .finance import balance

            for entry in project.entries.select_for_update().filter(
                kind='receivable', cancelled=False, trigger='', task__isnull=True
            ):
                if balance(entry) <= 0:
                    continue
                target = entry.due_date + timedelta(days=days)
                receivables.append(
                    {
                        'entry': entry.pk,
                        'title': entry.title,
                        'before': entry.due_date.isoformat(),
                        'after': target.isoformat(),
                    }
                )
                entry.due_date = target
                save(entry, user)
        project.due_date = due_date
        save(project, user)
        if sale.due_date != due_date:
            sale.due_date = due_date
            save(sale, user)
        notify = {project.manager_id, sale.manager_id} - {user.pk, None}
        if notify:
            from apps.core import wecom

            wecom.notify_on_commit(
                sorted(notify),
                f'项目交期已调整：{project.code}',
                f'项目：{project.code} {project.name}\n交期：{before or "未设"} → {due_date}'
                f'（{CAUSES[cause]}）\n原因：{reason}',
                f'/projects/{project.pk}',
            )
        return audit(
            user,
            OPERATION,
            project,
            cause=cause,
            before=before.isoformat() if before else None,
            after=due_date.isoformat(),
            days=days,
            reason=reason,
            shifted=len(shifted),
            tasks=shifted,
            receivables=receivables,
            sale=sale.pk,
        )

    return perform(
        actor=actor,
        key=key,
        operation=OPERATION,
        payload={'sale': sale_id, 'data': data},
        authorize=authorize,
        execute=execute,
    )
