"""单据操作时间线：读取范围与该单据详情一致，看不到金额的人只看到白名单内的说明性字段。

范围判断在 apps.business.api.resources；评论与 @提醒（preferences）同样经 can_read_resource 判断。
"""

import re
from decimal import Decimal

from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import AuditLog
from .permissions import ADMIN, ALL_ROLES, PermissionMixin
from .views import resource_key

NUMBER = re.compile(r'[-+]?\d+(\.\d+)?')

# 看不到金额的查看人只保留这些说明性字段（before/after、明细行等嵌套内容逐层过滤），其余一律隐藏：
# 审计详情随业务演进会新增键，白名单保证新增的金额、预算、单价类字段默认不外泄。
PUBLIC_DETAIL_KEYS = frozenset(
    # 说明与状态
    'reason note cause decision mode via description requirements resolution_note charge_reason free_reason '
    'backfill_reason duplicate_reason over_bom_reason code name title kind category status from_status '
    'previous_status operation discipline previous_discipline direction invoice_number contract_number stage '
    'run_type tier version filename source_filename source_format sha256 template template_code '
    # 关联对象
    'project sale purchase task tasks delivery document previous_document documents item new_item old_item line '
    'converted_line replaced_line replaced_item replacement_item revision_change revision_operation partner '
    'supplier supplier_name customer manager members recipient slip shared_from source target target_location '
    'target_stock time_entry resource record deletion request_id replacement reversal assembly_unit employee '
    'approver assignees previous_assignees serial_numbers logistics_info location '
    # 日期与数量
    'date due_date previous_due_date before_due_date after_due_date start_date end_date completed_date '
    'received_date actual_end_date actual_end_half effective_date fee_due_date month year locked_through quantity '
    'count created merged skipped sets multiplier days hours duration_days duration_hours before_days after_days '
    'before_hours after_hours annual_days carryover_days available_after created_count skipped_count '
    'updated_count employee_count record_count row_count over_bom over_bom_excess shifted effective_absent_days '
    'effective_early_leave_count effective_late_count effective_missing_cards '
    # 审批标记
    'self_approval self_approved self_confirmed second_approval replace_expected sale_synced missing files fields '
    # 嵌套内容：逐层按白名单过滤
    'before after from to lines change data moves milestones adjusted converted dispositions'.split()
)
# 这几个键的含义随操作而定（如报价的 before/after 就是金额）：标量值只在不是数字时保留。
AMBIGUOUS_DETAIL_KEYS = frozenset({'before', 'after', 'from', 'to'})


def _numeric(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float, Decimal)):
        return True
    return isinstance(value, str) and bool(NUMBER.fullmatch(value.strip()))


def _public_detail(value):
    """递归只保留白名单字段；过滤后为空的嵌套内容一并去掉。"""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key not in PUBLIC_DETAIL_KEYS:
                continue
            if isinstance(item, (dict, list)):
                item = _public_detail(item)
                if not item:
                    continue
            elif key in AMBIGUOUS_DETAIL_KEYS and _numeric(item):
                continue
            result[key] = item
        return result
    if isinstance(value, list):
        rows = [_public_detail(item) if isinstance(item, (dict, list)) else item for item in value]
        return [row for row in rows if row not in ({}, [])]
    return value


def _sanitize_detail(detail, can_see_money):
    if not isinstance(detail, dict):
        return {}
    return detail if can_see_money else _public_detail(detail)


def can_read_resource(user, model_name, pk):
    """评论、@提醒与时间线共用：与该单据详情接口同一读取范围（见 business.api.resources）。"""
    from apps.business.api.resources import can_read

    return can_read(user, model_name, pk)


class AuditTimelineView(PermissionMixin, APIView):
    """单据审批与变更时间线：与目标单据详情同一读取范围；看不到该单据金额的人只看到白名单内的说明性字段。"""

    read_roles = ALL_ROLES
    write_roles = ADMIN

    def get(self, request):
        resource = str(request.query_params.get('resource') or '').strip()
        parsed = resource_key(resource)
        if not parsed:
            raise ValidationError({'resource': '请提供有效的对象标识（例如 purchaseorder:12）。'})
        model_name, pk = parsed
        from apps.business.api.resources import access

        readable, can_money = access(request.user, model_name, pk)
        if not readable:
            raise PermissionDenied('无权查看该单据的操作时间线。')
        logs = list(
            AuditLog.objects.filter(resource=resource).select_related('actor').order_by('-created_at', '-id')[:50]
        )
        return Response(
            {
                'resource': resource,
                'count': len(logs),
                'results': [
                    {
                        'id': log.pk,
                        'actor_name': log.actor.display_name or log.actor.username,
                        'operation': log.operation,
                        'detail': _sanitize_detail(log.detail, can_money),
                        'created_at': log.created_at,
                    }
                    for log in logs
                ],
            }
        )
