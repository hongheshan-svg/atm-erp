from rest_framework.exceptions import ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.models import CodeRule
from apps.core.permissions import MANAGERS, has_role, require_role

from ..models import Partner, Project
from .common import (
    audit,
    day,
    fields,
    identity,
    integer,
    lookup,
    save,
    text,
)


def project_type(value):
    if value not in Project.Type.values:
        raise ValidationError({'project_type': '请选择有效的项目类型。'})
    return value


def project_customer(kind, value):
    if value in (None, ''):
        if kind in Project.DELIVERY_TYPES:
            raise ValidationError({'customer': f'{Project.Type(kind).label}必须选择客户。'})
        return None
    return lookup(Partner, value, 'customer', is_active=True, kind__in=['customer', 'both'])


def create_record(user, data):
    fields(
        data,
        {
            'code',
            'project_type',
            'name',
            'customer',
            'manager',
            'members',
            'requirements',
            'kickoff_date',
            'due_date',
            'equipment_quantity',
            'warranty_months',
        },
    )
    kind = project_type(data.get('project_type', Project.Type.SALES))
    customer = project_customer(kind, data.get('customer'))
    manager = lookup(User, data.get('manager'), 'manager', is_active=True)
    if not has_role(manager, MANAGERS):
        raise ValidationError({'manager': '项目负责人必须是启用的管理员或项目经理。'})
    member_ids = data.get('members', [])
    if not isinstance(member_ids, list) or len(member_ids) > 500:
        raise ValidationError({'members': '项目成员必须为用户标识数组。'})
    member_ids = {identity(value, 'members') for value in member_ids}
    members = list(User.objects.filter(pk__in=member_ids, is_active=True))
    if len(members) != len(member_ids):
        raise ValidationError({'members': '包含不存在或已停用的成员。'})
    project = save(
        Project(
            code=CodeRule.generate_code('project', custom=text(data, 'code', default='', maximum=30)),
            status='active',
            project_type=kind,
            name=text(data, 'name', maximum=150),
            customer=customer,
            manager=manager,
            requirements=text(data, 'requirements', default='', maximum=20000),
            kickoff_date=day(data, 'kickoff_date', optional=True),
            due_date=day(data, 'due_date', optional=True),
            equipment_quantity=integer(data, 'equipment_quantity', 1, minimum=1),
            warranty_months=integer(data, 'warranty_months', 12, maximum=120),
        ),
        user,
    )
    project.members.set(members)
    audit(user, 'project.create', project, project_type=kind)
    return project


def create_project(actor, key, data):
    return perform(
        actor=actor,
        key=key,
        operation='project.create',
        payload=data,
        authorize=lambda user: require_role(user, MANAGERS),
        execute=lambda user: {'id': create_record(user, data).pk},
    )
