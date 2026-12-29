from django.db.models import Q
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission

ADMIN = {'admin'}
# 总经理（general_manager）拥有经理的全部业务权限且不限项目；项目经理（manager）只管负责或参与的项目。
GENERAL_MANAGERS = {'admin', 'general_manager'}
MANAGERS = GENERAL_MANAGERS | {'manager'}
# 业务审批专用集合（不含纯系统管理员 admin）：审批查看与审批操作只归业务岗位，管理员不参与业务审批。
BUSINESS_GENERAL_MANAGERS = {'general_manager'}
BUSINESS_MANAGERS = {'general_manager', 'manager'}
BUSINESS_PURCHASE_MANAGER = {'purchase_manager'}
BUSINESS_PURCHASE_APPROVERS = BUSINESS_MANAGERS | BUSINESS_PURCHASE_MANAGER
BUSINESS_FINANCE = {'finance'}
BUSINESS_HR_ADMINS = {'hr_admin'}
BUSINESS_HR_APPROVERS = {
    'hr_admin',
    'manager',
    'general_manager',
    'production_manager',
    'sales_manager',
    'purchase_manager',
}
BUSINESS_CLAIM_APPROVERS = BUSINESS_MANAGERS | BUSINESS_FINANCE | BUSINESS_HR_ADMINS
BUSINESS_STOCKTAKE_APPROVERS = {'warehouse'} | BUSINESS_MANAGERS
PRODUCTION_MANAGERS = MANAGERS | {'production_manager'}
PRODUCTION_TASK_KINDS = ('assembly', 'test', 'install', 'service')
ENGINEERS = {'mechanical_engineer', 'electrical_engineer'}
BOM_WRITERS = MANAGERS | ENGINEERS
PURCHASE_APPROVERS = MANAGERS | {'purchase_manager'}
# 采购员按物料类别分工：标准采购员只办标准件，非标采购员只办非标件，互相看不到对方的采购、价格、对账和发票。
# purchaser 是分工以前的老账号，改成新岗位之前两类都能办。范围判断见 services/buy_kinds.py。
KIND_PURCHASERS = {'standard_purchaser': 'standard', 'custom_purchaser': 'custom'}
PURCHASER_ROLES = {'purchaser', *KIND_PURCHASERS}
PURCHASERS = PURCHASE_APPROVERS | PURCHASER_ROLES
ITEM_WRITERS = PURCHASERS | ENGINEERS
WAREHOUSE = {'admin', 'warehouse'}
FINANCE = {'admin', 'finance'}
HR_ADMINS = {'admin', 'hr_admin'}
HR_APPROVERS = HR_ADMINS | {'manager', 'general_manager', 'production_manager', 'sales_manager', 'purchase_manager'}
HR_SUMMARY_READERS = HR_ADMINS | FINANCE
MONEY_READERS = {'admin', 'general_manager', 'manager', 'finance'}
PURCHASE_MONEY_READERS = MONEY_READERS | PURCHASERS
PURCHASE_READERS = PURCHASERS | WAREHOUSE | FINANCE
OPERATION_ROLES = PURCHASE_READERS | {'member', 'production_manager'} | ENGINEERS
ALL_ROLES = OPERATION_ROLES | {'sales_manager', 'hr_admin'}
# 销售单写入只归管理员、总经理和销售经理；项目经理只读负责或参与项目关联的销售单（见 sales_for）。
# 撤销签约、更正合同、补充协议、转交负责人这类合同层面的操作只归管理员和总经理（SALES_ADMINS）。
SALES = GENERAL_MANAGERS | {'sales_manager'}
SALES_ADMINS = GENERAL_MANAGERS
SALES_READERS = MONEY_READERS | {'sales_manager'}
# 纯客户资料（联系人、税号、开户行）只给销售与收款相关岗位：采购、仓库、工程和生产岗位看不到客户，
# 只看供应商和「客户及供应商」；能新建、修改纯客户的是管理员、总经理、项目经理和销售经理。
CUSTOMER_READERS = SALES | FINANCE | {'manager'}
CUSTOMER_WRITERS = SALES | {'manager'}
# 维护供应商档案不授予采购业务权限。双用途单位的维护仍按原采购岗位范围。
SUPPLIER_WRITERS = PURCHASERS | FINANCE | HR_ADMINS
PARTNER_WRITERS = CUSTOMER_WRITERS | SUPPLIER_WRITERS
SUPPLIER_READERS = OPERATION_ROLES | HR_ADMINS
GLOBAL_PROJECT_ROLES = {'admin', 'general_manager', 'purchase_manager', 'warehouse', 'finance'} | PURCHASER_ROLES
# 没有项目归属的库存金额（库存结存、期初与盘点流水）汇总了各项目的采购成本：只对管理员、财务和采购岗位开放，
# 外加总经理和获报表授权的项目经理（见 can_read_stock_value）；普通项目经理只看负责或参与项目的金额，仓管不可见成本。
STOCK_VALUE_READERS = {'admin', 'general_manager', 'finance', 'purchase_manager'} | PURCHASER_ROLES
PURCHASE_ROLES = {'purchase_manager'} | PURCHASER_ROLES
# 供应商月底对账由采购核对收货、退货后完成，供应商按确认的金额开票，财务据此确认并付款；项目经理只看得到部分项目，不能代表整家供应商对账。
SUPPLIER_CHECKERS = ADMIN | PURCHASE_ROLES
# 采购业务的岗位范围：所需角色含采购岗位、且只在采购、仓库、财务、工程岗位内取值的动作（采购单、补库、采购合同、
# 图纸包等）才算采购业务；含普通成员、生产主管的通用项目范围，以及只含经理、财务的项目金额与维护动作都不算。
PURCHASE_DOMAIN = PURCHASE_READERS | ENGINEERS


def partner_write_kinds(user):
    return {
        kind
        for kind, writers in (
            ('customer', CUSTOMER_WRITERS),
            ('supplier', SUPPLIER_WRITERS),
            ('both', PURCHASERS),
        )
        if has_role(user, writers)
    }


def partners_for(user, queryset):
    """列表、详情和全局检索共用同一范围。双用途单位在两类名单中均可见。"""
    require_role(user, CUSTOMER_READERS | SUPPLIER_READERS)
    if not has_role(user, CUSTOMER_READERS):
        return queryset.exclude(kind='customer')
    if not has_role(user, SUPPLIER_READERS):
        return queryset.exclude(kind='supplier')
    return queryset


def sales_for(user, queryset):
    """可读销售单：管理员、总经理、财务看全部；销售经理看本人负责的；项目经理看负责或参与项目关联的（只读）。"""
    require_role(user, SALES_READERS)
    if has_role(user, GLOBAL_PROJECT_ROLES & SALES_READERS):
        return queryset
    scope = Q(pk__in=[])
    if has_role(user, {'sales_manager'}):
        scope |= Q(manager=user)
    if has_role(user, {'manager'}):
        from apps.business.models import Project

        # 子查询不产生重复行，调用方仍可 select_for_update（DISTINCT 不能与 FOR UPDATE 同用）。
        scope |= Q(project__in=Project.objects.filter(Q(manager=user) | Q(members=user)).values('pk'))
    return queryset.filter(scope)


def require_sale(user, sale):
    require_role(user, SALES)
    if not has_role(user, SALES_ADMINS) and sale.manager_id != user.pk:
        raise PermissionDenied('仅能操作自己负责的销售单。')


def role(user):
    return 'admin' if user.is_superuser else user.role


def roles(user):
    return {role(user), *getattr(user, 'additional_roles', [])} & ALL_ROLES


def has_role(user, allowed):
    return bool(roles(user) & allowed)


def require_role(user, allowed):
    if not user.is_authenticated or not user.is_active or not has_role(user, allowed):
        raise PermissionDenied('没有此操作权限。')


def reports_allowed(user):
    """经营报表：管理员和总经理默认可看；项目经理由管理员显式开启 management_reports（兼容拆分总经理前的授权）。"""
    return has_role(user, GENERAL_MANAGERS) or (has_role(user, MANAGERS) and user.management_reports)


def business_reports_allowed(user):
    """业务终审口径（如薪资发放批准）：仅总经理或获报表授权的项目经理，不含纯系统管理员。"""
    return has_role(user, BUSINESS_GENERAL_MANAGERS) or (has_role(user, {'manager'}) and user.management_reports)


def require_reports(user):
    require_role(user, MANAGERS)
    if not reports_allowed(user):
        raise PermissionDenied('未获得总经理报表授权。')


def can_read_stock_value(user):
    return has_role(user, STOCK_VALUE_READERS) or reports_allowed(user)


def stock_pool_open(user, allowed, stock_pool=None):
    """公共安全库存备库项目只为补库采购开放给采购审批人（项目经理），口径与采购经理相同。

    采购业务的动作（见 PURCHASE_DOMAIN）默认打开；经理凭 MANAGERS 办理的补库采购终审、预付款核准由调用方
    显式传 stock_pool=True。备库项目的维护、预算、成本、财务汇总、任务等其他动作不因此扩大到项目经理。
    """
    if stock_pool is None:
        stock_pool = bool(allowed & PURCHASE_ROLES) and allowed <= PURCHASE_DOMAIN
    return stock_pool and has_role(user, PURCHASE_APPROVERS & allowed)


def projects_for(user, queryset, allowed=OPERATION_ROLES, *, stock_pool=None):
    require_role(user, allowed & OPERATION_ROLES)
    if not has_role(user, GLOBAL_PROJECT_ROLES & allowed):
        if stock_pool_open(user, allowed, stock_pool):
            return queryset.filter(Q(members=user) | Q(manager=user) | Q(is_stock_pool=True)).distinct()
        return queryset.filter(Q(members=user) | Q(manager=user)).distinct()
    return queryset


def project_allowed(user, project, allowed=OPERATION_ROLES, *, stock_pool=None):
    members = getattr(project, '_prefetched_objects_cache', {}).get('members')
    return has_role(user, allowed & OPERATION_ROLES) and (
        has_role(user, GLOBAL_PROJECT_ROLES & allowed)
        or (getattr(project, 'is_stock_pool', False) and stock_pool_open(user, allowed, stock_pool))
        or project.manager_id == user.pk
        or (
            any(member.pk == user.pk for member in members)
            if members is not None
            else project.members.filter(pk=user.pk).exists()
        )
    )


def scope_by_project(user, queryset, path, allowed, *, stock_pool=None):
    """按单据所属项目过滤：与 allowed 相交的全局岗位看全部，其余只看负责、参与（及按规则开放的备库）项目。

    列表、详情、导出与审计时间线共用这一个入口，兼岗时一个岗位的范围不会套到另一岗位的单据上。
    """
    require_role(user, allowed)
    if has_role(user, GLOBAL_PROJECT_ROLES & allowed):
        return queryset
    from apps.business.models import Project

    projects = projects_for(user, Project.objects.all(), allowed, stock_pool=stock_pool)
    return queryset.filter(**{f'{path}__in': projects})


def scoped_project_ids(user, allowed, *, stock_pool=None):
    """allowed 岗位可读的项目编号：None 表示全部项目（全局岗位），空集表示没有该岗位。服务层按行判断字段可见性用。"""
    if not has_role(user, allowed & OPERATION_ROLES):
        return set()
    if has_role(user, GLOBAL_PROJECT_ROLES & allowed):
        return None
    from apps.business.models import Project

    return set(projects_for(user, Project.objects.all(), allowed, stock_pool=stock_pool).values_list('pk', flat=True))


def project_read_allowed(request, project_id, allowed=MONEY_READERS, *, stock_pool=None):
    """Resolve sensitive read scope once per request, never cache a write authorization."""
    user = request.user
    if not has_role(user, allowed):
        return False
    if project_id is None or has_role(user, GLOBAL_PROJECT_ROLES & allowed):
        return True
    from apps.business.models import Project

    cache = getattr(request, '_project_read_scopes', None)
    if cache is None:
        cache = request._project_read_scopes = {}
    scope = (frozenset(allowed), stock_pool)
    if scope not in cache:
        cache[scope] = set(
            projects_for(user, Project.objects.all(), allowed, stock_pool=stock_pool).values_list('pk', flat=True)
        )
    return project_id in cache[scope]


def require_project(user, project, allowed=OPERATION_ROLES, *, stock_pool=None):
    require_role(user, allowed & OPERATION_ROLES)
    if not project_allowed(user, project, allowed, stock_pool=stock_pool):
        raise PermissionDenied('无权访问此项目。')


def task_management_roles(kind):
    return PRODUCTION_MANAGERS if kind in PRODUCTION_TASK_KINDS else MANAGERS


def can_manage_task(user, task):
    return project_allowed(user, task.project, task_management_roles(task.kind))


class RolePermission(BasePermission):
    def has_permission(self, request, view):
        # 未登录返回 False，由 DRF 转成 401「请先登录」；require_role 直接抛 403 会让前端误以为是权限不足。
        if not request.user or not request.user.is_authenticated:
            return False
        allowed = view.read_roles if request.method in ('GET', 'HEAD', 'OPTIONS') else view.write_roles
        require_role(request.user, allowed)
        return True


class PermissionMixin:
    permission_classes = [RolePermission]
    read_roles = OPERATION_ROLES
    write_roles = ADMIN
