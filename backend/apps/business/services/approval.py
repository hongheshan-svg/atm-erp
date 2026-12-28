"""Fixed identity separation, independent of how many roles an account holds."""

from rest_framework.exceptions import PermissionDenied

DENIED = '申请人不能审批自己的单据，兼任角色也不能绕过；请交由其他有权限的人员审批。'
REASON_REQUIRED = DENIED


def independent_approval(user, applicant_ids, reason='', *, denied=DENIED, reason_required=REASON_REQUIRED):
    if user.pk not in applicant_ids:
        return False
    raise PermissionDenied(denied)
