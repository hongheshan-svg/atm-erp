"""单据级读取权限：审计时间线、评论与 @提醒 判断「能否查看这张单据、能否看到其中金额」的唯一入口。

有详情接口的单据直接复用该视图（岗位 read_roles、按动作调整的 get_permissions、get_queryset 的项目与本人范围），
没有详情视图的单据复用其列表接口的服务函数；兼岗、公共备库、本人单据等口径因此与列表、详情、导出保持一致，
不再另写一套范围判断。新增可评论或可看时间线的单据类型在 RESOURCES 登记，未登记的类型只有管理员可看。
"""

from dataclasses import dataclass
from typing import Callable

from django.http import HttpRequest
from django.utils.module_loading import import_string
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

from apps.core.permissions import ADMIN, can_read_stock_value, has_role, project_read_allowed, require_role

from ..services import buy_kinds


@dataclass(frozen=True)
class Resource:
    # request -> 该用户能打开的单据 queryset；没有岗位时抛 PermissionDenied。
    scope: Callable
    # (request, 单据) -> 能否看到这张单据的金额，与详情接口的金额口径一致。
    money: Callable


def reader_request(user):
    """以指定用户身份构造只读请求（不带查询参数），按他人身份判断时（如 @提醒 前）同样适用。"""
    http = HttpRequest()
    http.method = 'GET'
    request = Request(http)
    request.user = user
    return request


def view_scope(path):
    def scope(request):
        view = import_string(path)()
        view.request, view.args, view.kwargs, view.format_kwarg = request, (), {}, None
        view.action = 'retrieve'
        view.get_permissions()
        require_role(request.user, view.read_roles)
        return view.get_queryset()

    return scope


def claims_scope(request):
    from ..services.expenses import visible_claims

    return visible_claims(request.user)


def invoices_scope(request):
    from ..services.invoices import visible_invoices

    return visible_invoices(request.user)


def company_expenses_scope(request):
    from ..models import CompanyExpense
    from ..services.expenses import require_company_expense_reader

    require_company_expense_reader(request.user)
    return CompanyExpense.objects.all()


def stocktakes_scope(request):
    from ..models import StocktakeBatch
    from ..services.warehouse_ops import STOCKTAKE_READERS

    require_role(request.user, STOCKTAKE_READERS)
    return StocktakeBatch.objects.all()


def logistics_scope(request):
    from apps.core.permissions import PURCHASE_MONEY_READERS

    from ..services import logistics

    require_role(request.user, PURCHASE_MONEY_READERS)
    return logistics._visible_queryset(request.user)


def payroll_scope(request):
    from apps.core.permissions import HR_SUMMARY_READERS, business_reports_allowed

    from ..models import HRPayrollPeriod

    if not (has_role(request.user, HR_SUMMARY_READERS) or business_reports_allowed(request.user)):
        raise PermissionDenied('无权查看工资表审批流。')
    return HRPayrollPeriod.objects.all()


def always(request, obj):
    """读者本身就是看金额的岗位或单据当事人（如财务单据、报销申请人与审批人）。"""
    return True


def project_money(request, obj):
    return project_read_allowed(request, obj.project_id)


def own_money(request, obj):
    return project_read_allowed(request, obj.pk)


def unscoped_money(request, obj):
    # 没有项目归属的资料（物料、往来单位）沿用 MoneyFilter 的默认口径：有看金额的岗位即可。
    return project_read_allowed(request, None)


def stock_value(request, obj):
    return can_read_stock_value(request.user) and buy_kinds.sees_item(request.user, obj.item)


def stocktake_value(request, obj):
    return can_read_stock_value(request.user) and not buy_kinds.limited(request.user)


def move_money(request, obj):
    # 与 MoveSerializer 一致：关联项目的流水按项目金额范围，期初、盘点等无项目流水按库存金额口径。
    if not buy_kinds.Viewer(request.user).sees_item(obj.stock.item, obj.project_id):
        return False
    return can_read_stock_value(request.user) if obj.project_id is None else project_money(request, obj)


def sale_money(request, obj):
    from ..sales import sale_amounts_visible

    return sale_amounts_visible(request, obj)


RESOURCES = {
    'project': Resource(view_scope('apps.business.api.projects.ProjectView'), own_money),
    'salesorder': Resource(view_scope('apps.business.sales.SalesView'), sale_money),
    'purchaseorder': Resource(view_scope('apps.business.api.purchases.PurchaseView'), project_money),
    'task': Resource(view_scope('apps.business.api.execution.TaskView'), project_money),
    'delivery': Resource(view_scope('apps.business.api.execution.DeliveryView'), project_money),
    'bomline': Resource(view_scope('apps.business.api.bom.BOMView'), project_money),
    'entry': Resource(view_scope('apps.business.api.finance.EntryView'), always),
    'reconciliation': Resource(view_scope('apps.business.api.reconciliation.ReconciliationView'), always),
    'bankrecord': Resource(view_scope('apps.business.api.reconciliation.BankView'), always),
    'invoice': Resource(invoices_scope, always),
    'companyexpense': Resource(company_expenses_scope, always),
    'expenseclaim': Resource(claims_scope, always),
    'logisticsexpense': Resource(logistics_scope, always),
    'hrpayrollperiod': Resource(payroll_scope, always),
    'hrrequest': Resource(view_scope('apps.business.api.hr.HRRequestView'), always),
    'stock': Resource(view_scope('apps.business.api.inventory.StockView'), stock_value),
    'stockmove': Resource(view_scope('apps.business.api.inventory.MoveView'), move_money),
    'issueslip': Resource(view_scope('apps.business.api.inventory.IssueSlipView'), project_money),
    'stocktakebatch': Resource(stocktakes_scope, stocktake_value),
    'item': Resource(view_scope('apps.business.api.masterdata.ItemView'), unscoped_money),
    'partner': Resource(view_scope('apps.business.api.masterdata.PartnerView'), unscoped_money),
}


def resource_object(request, model_name, pk):
    """按 request.user 的岗位与数据范围取单据；不能查看（含未登记的类型、已删除的单据）返回 None。"""
    spec = RESOURCES.get(model_name)
    user = request.user
    if spec is None or not user.is_authenticated or not user.is_active:
        return None
    try:
        return spec.scope(request).filter(pk=pk).first()
    except PermissionDenied:
        return None


def can_read(user, model_name, pk):
    """该用户能否查看这张单据。管理员全局可看，含已删除单据的历史记录。"""
    if not user.is_active:
        return False
    if has_role(user, ADMIN):
        return True
    return resource_object(reader_request(user), model_name, pk) is not None


def access(user, model_name, pk):
    """(能否查看, 能否看到金额)：审计时间线按它鉴权和脱敏。"""
    if not user.is_active:
        return False, False
    if has_role(user, ADMIN):
        return True, True
    request = reader_request(user)
    obj = resource_object(request, model_name, pk)
    if obj is None:
        return False, False
    return True, bool(RESOURCES[model_name].money(request, obj))
