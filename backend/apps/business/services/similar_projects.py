"""类似项目：按关键词在本人可见的历史销售单和项目里查找，金额按现有读取范围给出。全部由程序完成，不经过 AI。"""

import re

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import (
    MONEY_READERS,
    OPERATION_ROLES,
    SALES_READERS,
    has_role,
    project_allowed,
    projects_for,
    sales_for,
)

from ..models import Project, SalesOrder
from . import finance

MAX_WORDS = 10
MAX_FOUND = 200
MAX_SHOWN = 10


def _words(value):
    words = [word[:20] for word in re.split(r'[\s,，、;；]+', str(value or '')) if len(word) >= 2]
    return list(dict.fromkeys(words))[:MAX_WORDS]


def _filter(words):
    condition = Q()
    for word in words:
        for field in ('name', 'requirements', 'code', 'customer__name'):
            condition |= Q(**{f'{field}__icontains': word})
    return condition


def _duration(project):
    """(说明, 天数)：签约或立项到最后一批终验收；没有验收完的不算天数。"""
    start = project.contract_date or project.kickoff_date or timezone.localtime(project.created_at).date()
    accepted = [d.accepted_date for d in project.deliveries.all()]
    if project.status in {'warranty', 'closed'} and accepted and all(accepted):
        return '到终验收', (max(accepted) - start).days
    return project.get_status_display(), None


def search(user, sale, keywords):
    words = _words(keywords)
    if not words:
        raise ValidationError({'keywords': '请填写至少一个两个字以上的关键词，用空格分开。'})
    condition, found = _filter(words), {}
    if has_role(user, SALES_READERS):
        sales = SalesOrder.objects.filter(condition, status='signed').exclude(pk=sale.pk)
        for row in sales_for(user, sales).select_related('customer', 'project__customer').order_by('-pk')[:MAX_FOUND]:
            found[('project', row.project_id) if row.project_id else ('sale', row.pk)] = (row, row.project)
    if has_role(user, OPERATION_ROLES):
        projects = Project.objects.filter(condition, is_stock_pool=False).exclude(status='cancelled')
        if sale.project_id:
            projects = projects.exclude(pk=sale.project_id)
        for project in projects_for(user, projects).select_related('customer', 'sale').order_by('-pk')[:MAX_FOUND]:
            found.setdefault(('project', project.pk), (getattr(project, 'sale', None), project))

    def matched(record):
        sale_row, project = record
        text = ' '.join(
            str(value)
            for row in (sale_row, project)
            if row
            for value in (row.code, row.name, row.requirements, row.customer.name if row.customer else '')
        ).lower()
        return [word for word in words if word.lower() in text]

    ranked = sorted(((matched(record), record) for record in found.values()), key=lambda item: -len(item[0]))
    ranked = [item for item in ranked if item[0]][:MAX_SHOWN]
    money = [p.pk for _, (_, p) in ranked if p and project_allowed(user, p, MONEY_READERS)]
    costs = finance.costs(money) if money else {}
    results = []
    for hits, (sale_row, project) in ranked:
        primary = project or sale_row
        result = {
            'kind': 'project' if project else 'sale',
            'id': primary.pk,
            'code': primary.code,
            'name': primary.name,
            'customer': primary.customer.name if primary.customer else '',
            'keywords': hits,
        }
        if project:
            result['status'], result['days'] = _duration(project)
        else:
            result['status'], result['days'] = sale_row.get_status_display(), None
        # 看不到的金额不返回字段，页面据此整项不显示。口径同销售单和项目页面。
        readable = bool(project) and project.pk in money
        visible = readable or (sale_row and (sale_row.project_id is None or sale_row.manager_id == user.pk))
        if visible:
            amount = sale_row.contract_amount if sale_row else project.contract_amount
            if amount:
                result['contract_amount'] = f'{amount:.2f}'
        if readable:
            result['actual_cost'] = costs[project.pk]['total']
        results.append(result)
    return {'keywords': words, 'results': results}
