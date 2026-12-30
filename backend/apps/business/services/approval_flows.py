"""可自定义审批流程引擎：在「设置 → 审批与管控」统一配置各单据的多级审批节点。

核心约束：
1. 固定业务角色 + 可选指定具体人员（纯系统管理员 admin 不可配置为业务审批人）；
2. 支持 1~6 个审批节点自由增删排序与按金额门槛触发（至少 1 个无门槛基础节点）；
3. 默认严格逐级流转（strict_order=True），上级不能跳过前序节点直接批准，企业微信卡片仅推送当前待办节点人员；
4. 单据提交时在 ApprovalInstance 固化审批流快照，保存新流程只对后续新提交单据生效，在途单据按原快照走完；
5. 严格保留申请人分离、项目范围与金额/薪资数据隔离不变量。
"""

from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import (
    ADMIN,
    BUSINESS_MANAGERS,
    business_reports_allowed,
    has_role,
    project_allowed,
    role,
    roles,
)

from ..models import ApprovalInstance
from .common import ZERO, save

User = get_user_model()

ROLE_LABELS = {
    'purchase_manager': '采购经理',
    'manager': '项目经理',
    'general_manager': '总经理',
    'finance': '财务',
    'hr_admin': '人事行政',
    'production_manager': '生产经理',
    'sales_manager': '销售经理',
}

# 全部纳入设置页自定义审批流的核心单据类型。
FLOW_SPECS = {
    'purchase': {
        'key': 'purchase',
        'label': '采购单审批',
        'summary': '采购员提交后逐级审批，全部通过后生成唯一应付并进入待收货。',
        'domain_roles': ('purchase_manager', 'manager', 'general_manager', 'finance'),
        'allow_amount': True,
        'allow_skip_creator': False,
        'project_scoped_manager': True,
        'stock_pool_open': True,
        'default': {
            'strict_order': True,
            'auto_skip_creator': False,
            'steps': [
                {
                    'key': 'pm',
                    'label': '采购经理审批',
                    'mode': 'role',
                    'roles': ['purchase_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'approve',
                },
                {
                    'key': 'boss',
                    'label': '总经理终审',
                    'mode': 'role',
                    'roles': ['general_manager'],
                    'user_ids': [],
                    'min_amount': '1000.00',
                    'stage': 'approve',
                },
            ],
        },
    },
    'supplier_reconciliation': {
        'key': 'supplier_reconciliation',
        'label': '供应商对账（月度/结算/退款）',
        'summary': '采购发起供应商月度对账、单笔结算或退款对账后，依次复核并由终审节点确认。',
        'domain_roles': ('purchase_manager', 'manager', 'general_manager', 'finance'),
        'allow_amount': True,
        'allow_skip_creator': True,
        'project_scoped_manager': True,
        'stock_pool_open': True,
        'two_stage': ('review', 'final'),
        'default': {
            'strict_order': True,
            'auto_skip_creator': True,
            'steps': [
                {
                    'key': 'pm_review',
                    'label': '采购经理复核',
                    'mode': 'role',
                    'roles': ['purchase_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'review',
                },
                {
                    'key': 'finance_confirm',
                    'label': '财务确认',
                    'mode': 'role',
                    'roles': ['finance'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'final',
                },
            ],
        },
    },
    'prepayment': {
        'key': 'prepayment',
        'label': '采购预付款核准',
        'summary': '未收货按合同申请预付款，先经前置复核再由核准节点批准。',
        'domain_roles': ('purchase_manager', 'manager', 'general_manager', 'finance'),
        'allow_amount': True,
        'allow_skip_creator': True,
        'project_scoped_manager': True,
        'stock_pool_open': True,
        'two_stage': ('review', 'final'),
        'default': {
            'strict_order': True,
            'auto_skip_creator': True,
            'steps': [
                {
                    'key': 'pm_review',
                    'label': '采购经理复核',
                    'mode': 'role',
                    'roles': ['purchase_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'review',
                },
                {
                    'key': 'mgr_confirm',
                    'label': '经理核准',
                    'mode': 'role',
                    'roles': ['manager', 'general_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'final',
                },
            ],
        },
    },
    'logistics_expense': {
        'key': 'logistics_expense',
        'label': '快递与物流费',
        'summary': '采购登记或导入月结快递/物流费后逐级复核，全部通过后入账费用并进入待财务付款。',
        'domain_roles': ('purchase_manager', 'manager', 'general_manager', 'finance'),
        'allow_amount': True,
        'allow_skip_creator': True,
        'project_scoped_manager': True,
        'stock_pool_open': False,
        'default': {
            'strict_order': True,
            'auto_skip_creator': True,
            'steps': [
                {
                    'key': 'pm_review',
                    'label': '采购经理复核',
                    'mode': 'role',
                    'roles': ['purchase_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'approve',
                },
            ],
        },
    },
    'expense_claim_project': {
        'key': 'expense_claim_project',
        'label': '员工报销（项目类）',
        'summary': '归属项目的员工差旅/现场零采/售后报销，全部审批节点通过后转财务核付。',
        'domain_roles': ('manager', 'purchase_manager', 'production_manager', 'general_manager', 'finance', 'hr_admin'),
        'allow_amount': True,
        'allow_skip_creator': False,
        'project_scoped_manager': True,
        'stock_pool_open': False,
        'default': {
            'strict_order': True,
            'auto_skip_creator': False,
            'steps': [
                {
                    'key': 'mgr_review',
                    'label': '项目经理审核',
                    'mode': 'role',
                    'roles': ['manager', 'general_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'approve',
                },
            ],
        },
    },
    'expense_claim_company': {
        'key': 'expense_claim_company',
        'label': '员工报销（公司类）',
        'summary': '不挂项目的公司日常费用报销，全部审批节点通过后转财务核付。',
        'domain_roles': ('hr_admin', 'finance', 'purchase_manager', 'manager', 'general_manager'),
        'allow_amount': True,
        'allow_skip_creator': False,
        'project_scoped_manager': False,
        'stock_pool_open': False,
        'default': {
            'strict_order': True,
            'auto_skip_creator': False,
            'steps': [
                {
                    'key': 'hr_fin_review',
                    'label': '人事/财务审核',
                    'mode': 'role',
                    'roles': ['hr_admin', 'finance'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'approve',
                },
            ],
        },
    },
    'boss_approval': {
        'key': 'boss_approval',
        'label': '大额付款、签约与重要事项',
        'summary': '触发大额付款、大额/低毛利签约、客户欠款发货及重要改动时的审批节点链。',
        'domain_roles': ('general_manager', 'manager', 'purchase_manager', 'finance'),
        'allow_amount': True,
        'allow_skip_creator': False,
        'project_scoped_manager': False,
        'stock_pool_open': False,
        'default': {
            'strict_order': True,
            'auto_skip_creator': False,
            'steps': [
                {
                    'key': 'boss',
                    'label': '总经理审批',
                    'mode': 'role',
                    'roles': ['general_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'approve',
                },
            ],
        },
    },
    'payroll': {
        'key': 'payroll',
        'label': '月度工资与奖金发放',
        'summary': '人事提交工资/奖金草稿后，先经复核节点确认个税与金额，再由终审节点批准发放。',
        'domain_roles': ('finance', 'hr_admin', 'general_manager', 'manager'),
        'allow_amount': False,
        'allow_skip_creator': False,
        'project_scoped_manager': False,
        'stock_pool_open': False,
        'two_stage': ('finance_review', 'pending_approval'),
        'default': {
            'strict_order': True,
            'auto_skip_creator': False,
            'steps': [
                {
                    'key': 'finance_review',
                    'label': '财务复核',
                    'mode': 'role',
                    'roles': ['finance'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'finance_review',
                },
                {
                    'key': 'final_approve',
                    'label': '总经理批准发放',
                    'mode': 'role',
                    'roles': ['general_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'pending_approval',
                },
            ],
        },
    },
}

FLOW_ORDER = tuple(FLOW_SPECS.keys())


def _is_pure_admin(user):
    """纯系统管理员（不兼任任何业务角色）不可参与业务审批。"""
    return not bool(roles(user) - ADMIN)


def _display_name(user):
    return (user.display_name or user.username) if user else ''


def _role_labels_for(user):
    if not user:
        return []
    primary = role(user)
    all_codes = roles(user)
    return [user.Role(primary).label] + [label for value, label in user.Role.choices if value in all_codes - {primary}]


def _stored_flows():
    from .procurement_rules import rules

    raw = rules().get('approval_flows')
    return raw if isinstance(raw, dict) else {}


def is_configured(flow_key):
    """该类单据是否已在「设置 → 审批与管控」中启用自定义审批流。"""
    stored = _stored_flows()
    cfg = stored.get(flow_key)
    return isinstance(cfg, dict) and bool(cfg.get('steps'))


def default_flow(flow_key, *, boss_purchase_amount=None):
    spec = FLOW_SPECS[flow_key]
    base = {
        'strict_order': spec['default']['strict_order'],
        'auto_skip_creator': spec['default']['auto_skip_creator'],
        'steps': [
            dict(step, roles=list(step['roles']), user_ids=list(step['user_ids'])) for step in spec['default']['steps']
        ],
    }
    if flow_key == 'purchase' and boss_purchase_amount not in (None, ''):
        if len(base['steps']) >= 2:
            base['steps'][-1]['min_amount'] = str(boss_purchase_amount)
    return base


def flow_config(flow_key):
    stored = _stored_flows()
    cfg = stored.get(flow_key)
    if isinstance(cfg, dict) and cfg.get('steps'):
        return cfg
    from .procurement_rules import rules

    return default_flow(flow_key, boss_purchase_amount=rules().get('boss_purchase_amount'))


def _parse_min_amount(raw, field_label):
    if raw in (None, ''):
        return None
    try:
        value = Decimal(str(raw)).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError({'approval_flows': f'{field_label}触发金额格式不正确。'}) from exc
    if value <= ZERO or value > Decimal('9999999999'):
        raise ValidationError({'approval_flows': f'{field_label}触发金额须大于 0；全量必审请留空。'})
    return str(value)


def validate_flows(raw, *, check_active_users=True):
    """校验并规范化 Company.procurement_rules['approval_flows']。"""
    if raw in (None, ''):
        return {}
    if not isinstance(raw, dict):
        raise ValidationError({'approval_flows': '审批流程配置格式不正确。'})
    unknown = set(raw) - set(FLOW_SPECS)
    if unknown:
        raise ValidationError({'approval_flows': f'不支持的审批流程类型：{", ".join(sorted(unknown))}。'})
    active_users = {u.pk: u for u in User.objects.filter(is_active=True).order_by('pk')}
    cleaned = {}
    for flow_key, cfg in raw.items():
        if cfg is None:
            continue
        spec = FLOW_SPECS[flow_key]
        if not isinstance(cfg, dict):
            raise ValidationError({'approval_flows': f'「{spec["label"]}」配置格式不正确。'})
        strict_order = cfg.get('strict_order', True)
        if not isinstance(strict_order, bool):
            raise ValidationError({'approval_flows': f'「{spec["label"]}」的逐级流转开关须为布尔值。'})
        auto_skip = cfg.get('auto_skip_creator', spec['default']['auto_skip_creator'])
        if not isinstance(auto_skip, bool):
            raise ValidationError({'approval_flows': f'「{spec["label"]}」的跳过发起人开关须为布尔值。'})
        if not spec['allow_skip_creator']:
            auto_skip = False
        raw_steps = cfg.get('steps')
        if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= 6):
            raise ValidationError({'approval_flows': f'「{spec["label"]}」需配置 1 至 6 个审批节点。'})
        two_stage = spec.get('two_stage')
        if two_stage and len(raw_steps) < 2:
            raise ValidationError({'approval_flows': f'「{spec["label"]}」至少需要 2 个节点（前置复核与最终确认）。'})
        norm_steps = []
        allowed_roles = set(spec['domain_roles'])
        for idx, item in enumerate(raw_steps, start=1):
            if not isinstance(item, dict):
                raise ValidationError({'approval_flows': f'「{spec["label"]}」第 {idx} 个节点格式不正确。'})
            label = str(item.get('label') or '').strip()
            if not label or len(label) > 30:
                raise ValidationError({'approval_flows': f'「{spec["label"]}」第 {idx} 个节点名称须为 1 至 30 个字。'})
            mode = str(item.get('mode') or 'role').strip()
            if mode not in {'role', 'user'}:
                raise ValidationError(
                    {'approval_flows': f'「{spec["label"]}」节点「{label}」审批方式仅支持按岗位或指定人员。'}
                )
            step_roles = []
            step_user_ids = []
            if mode == 'role':
                raw_roles = item.get('roles')
                if not isinstance(raw_roles, list) or not raw_roles:
                    raise ValidationError(
                        {'approval_flows': f'「{spec["label"]}」节点「{label}」请至少选择一个审批岗位。'}
                    )
                for r in raw_roles:
                    if not isinstance(r, str) or r == 'admin':
                        raise ValidationError({'approval_flows': '纯系统管理员不可配置为业务审批岗位。'})
                    if r not in allowed_roles:
                        raise ValidationError(
                            {'approval_flows': f'「{spec["label"]}」节点「{label}」不支持岗位「{r}」。'}
                        )
                    if r not in step_roles:
                        step_roles.append(r)
                if check_active_users and not any(
                    not _is_pure_admin(u) and _user_matches_roles(u, step_roles, flow_key=flow_key)
                    for u in active_users.values()
                ):
                    raise ValidationError(
                        {
                            'approval_flows': f'「{spec["label"]}」节点「{label}」所选岗位当前没有在职员工，请先分配岗位或更换审批人。'
                        }
                    )
            else:
                raw_ids = item.get('user_ids')
                if not isinstance(raw_ids, list) or not raw_ids:
                    raise ValidationError(
                        {'approval_flows': f'「{spec["label"]}」节点「{label}」请至少指定一位审批人。'}
                    )
                for uid in raw_ids:
                    try:
                        pk = int(uid)
                    except (TypeError, ValueError) as exc:
                        raise ValidationError(
                            {'approval_flows': f'「{spec["label"]}」节点「{label}」审批人编号无效。'}
                        ) from exc
                    person = active_users.get(pk)
                    if person is None:
                        raise ValidationError(
                            {'approval_flows': f'「{spec["label"]}」节点「{label}」包含已停用或不存在的审批人。'}
                        )
                    if _is_pure_admin(person):
                        raise ValidationError(
                            {
                                'approval_flows': f'「{spec["label"]}」节点「{label}」不能指定纯系统管理员「{_display_name(person)}」为业务审批人。'
                            }
                        )
                    if flow_key == 'payroll' and not _user_matches_roles(
                        person, spec['domain_roles'], flow_key='payroll'
                    ):
                        raise ValidationError(
                            {
                                'approval_flows': f'工资表节点「{label}」仅可指定财务、人事行政、总经理或获经营报表授权的经理。'
                            }
                        )
                    if pk not in step_user_ids:
                        step_user_ids.append(pk)
            min_amount = None
            if spec['allow_amount']:
                min_amount = _parse_min_amount(item.get('min_amount'), f'「{spec["label"]}」节点「{label}」')
            stage = 'approve'
            if two_stage:
                # 最后一个节点为终审/确认阶段，前面全部为复核阶段；且终审节点不允许设金额门槛跳过。
                stage = two_stage[1] if idx == len(raw_steps) else two_stage[0]
                if idx == len(raw_steps) and min_amount is not None:
                    raise ValidationError(
                        {'approval_flows': f'「{spec["label"]}」最终节点「{label}」为必经节点，触发金额请留空。'}
                    )
            key = str(item.get('key') or f'step_{idx}').strip()[:32] or f'step_{idx}'
            norm_steps.append(
                {
                    'key': key,
                    'label': label,
                    'mode': mode,
                    'roles': step_roles,
                    'user_ids': step_user_ids,
                    'min_amount': min_amount,
                    'stage': stage,
                }
            )
        if not any(step['min_amount'] is None for step in norm_steps):
            raise ValidationError(
                {'approval_flows': f'「{spec["label"]}」至少需保留一个全量必审节点（触发金额留空）。'}
            )
        if two_stage and not any(step['stage'] == two_stage[0] and step['min_amount'] is None for step in norm_steps):
            raise ValidationError(
                {'approval_flows': f'「{spec["label"]}」前置复核阶段至少需保留一个全量必审节点（触发金额留空）。'}
            )
        cleaned[flow_key] = {
            'strict_order': strict_order,
            'auto_skip_creator': auto_skip,
            'steps': norm_steps,
        }
    return cleaned


def _user_matches_roles(user, role_list, *, flow_key='', project=None):
    if not user or not user.is_active or _is_pure_admin(user):
        return False
    role_set = set(role_list or ())
    if not role_set:
        return False
    if flow_key == 'payroll' and 'manager' in role_set and 'general_manager' not in role_set:
        # 工资表审批对 manager 仍要求经营报表授权，防止普通项目经理越权看全员薪资。
        if has_role(user, {'manager'}) and business_reports_allowed(user):
            return True
        role_set = role_set - {'manager'}
        if not role_set:
            return False
    if flow_key == 'payroll' and 'general_manager' in role_set and 'manager' in role_set:
        if business_reports_allowed(user):
            return True
        role_set = role_set - {'general_manager', 'manager'}
        if not role_set:
            return False
    spec = FLOW_SPECS.get(flow_key) or {}
    if project is not None and spec.get('project_scoped_manager') and 'manager' in role_set:
        other_roles = role_set - {'manager'}
        if other_roles and has_role(user, other_roles):
            return True
        return project_allowed(user, project, {'manager'}, stock_pool=bool(spec.get('stock_pool_open')))
    return has_role(user, role_set)


def user_matches_step(user, step, *, flow_key='', project=None):
    if not user or not user.is_active or _is_pure_admin(user):
        return False
    if step.get('mode') == 'user':
        return user.pk in set(step.get('user_ids') or ())
    return _user_matches_roles(user, step.get('roles') or (), flow_key=flow_key, project=project)


def step_users(step, *, flow_key='', project=None, exclude_user_ids=(), all_users=None):
    """解析该节点当前有资格审批的在职人员列表。"""
    excluded = {uid for uid in (exclude_user_ids or ()) if uid}
    pool = all_users if all_users is not None else list(User.objects.filter(is_active=True).order_by('pk'))
    return [u for u in pool if u.pk not in excluded and user_matches_step(u, step, flow_key=flow_key, project=project)]


def settings_metadata():
    """供「设置 → 审批与管控」渲染审批流设计器的元数据与候选人员列表。"""
    from .procurement_rules import rules

    current_rules = rules()
    stored = _stored_flows()
    active_users = [u for u in User.objects.filter(is_active=True).order_by('pk') if not _is_pure_admin(u)]
    flows_out = []
    for key in FLOW_ORDER:
        spec = FLOW_SPECS[key]
        configured = key in stored and isinstance(stored[key], dict) and bool(stored[key].get('steps'))
        cfg = (
            stored[key]
            if configured
            else default_flow(key, boss_purchase_amount=current_rules.get('boss_purchase_amount'))
        )
        domain_roles = spec['domain_roles']
        eligible_users = [
            {
                'id': u.pk,
                'username': u.username,
                'name': _display_name(u),
                'roles': _role_labels_for(u),
            }
            for u in active_users
            if _user_matches_roles(u, domain_roles, flow_key=key)
        ]
        flows_out.append(
            {
                'key': key,
                'label': spec['label'],
                'summary': spec['summary'],
                'configured': configured,
                'allow_amount': spec['allow_amount'],
                'allow_skip_creator': spec['allow_skip_creator'],
                'two_stage': list(spec['two_stage']) if spec.get('two_stage') else None,
                'domain_roles': [{'code': r, 'label': ROLE_LABELS.get(r, r)} for r in domain_roles],
                'eligible_users': eligible_users,
                'config': cfg,
                'default': default_flow(key, boss_purchase_amount=current_rules.get('boss_purchase_amount')),
            }
        )
    return flows_out


# ---- 运行时快照引擎 ----


def active_instance(resource):
    return ApprovalInstance.objects.filter(resource=resource, active=True).order_by('-pk').first()


def active_instances(resources):
    keys = list(resources)
    if not keys:
        return {}
    rows = ApprovalInstance.objects.filter(resource__in=keys, active=True).order_by('pk')
    return {row.resource: row for row in rows}


def _trigger_step(step, *, amount=None, nearby_amount=None):
    threshold = step.get('min_amount')
    if threshold in (None, ''):
        return True
    if amount is None:
        return True
    line = Decimal(str(threshold))
    if amount > line:
        return True
    if nearby_amount is not None and nearby_amount > line:
        return True
    return False


def start(
    actor,
    flow_key,
    resource,
    *,
    amount=None,
    nearby_amount=None,
    project=None,
    exclude_user_ids=(),
    force_boss=False,
    boss_already_approved=False,
    force_create=False,
):
    """在单据提交/发起时固化审批流快照。

    默认仅当公司在设置里配置了该流程（is_configured）时才创建快照；未配置时返回 None，
    让既有业务保持 100% 兼容行为。
    """
    if not force_create and not is_configured(flow_key):
        return None
    cfg = flow_config(flow_key)
    spec = FLOW_SPECS[flow_key]
    all_users = list(User.objects.filter(is_active=True).order_by('pk'))
    excluded = {uid for uid in (exclude_user_ids or ()) if uid}

    raw_steps = []
    for step in cfg['steps']:
        if _trigger_step(step, amount=amount, nearby_amount=nearby_amount):
            raw_steps.append(dict(step))

    if not raw_steps:
        raw_steps.append(dict(cfg['steps'][0]))

    # 采购单启用了公司级总经理审批线且本单超过金额线时，若自定义步骤未覆盖总经理节点，自动补齐总经理终审，防止绕过。
    if flow_key == 'purchase' and force_boss and not boss_already_approved:
        has_gm = any(
            (s.get('mode') == 'role' and 'general_manager' in (s.get('roles') or ()))
            or (
                s.get('mode') == 'user'
                and any(has_role(u, {'general_manager'}) for u in all_users if u.pk in set(s.get('user_ids') or ()))
            )
            for s in raw_steps
        )
        if not has_gm:
            raw_steps.append(
                {
                    'key': 'boss_line',
                    'label': '总经理终审',
                    'mode': 'role',
                    'roles': ['general_manager'],
                    'user_ids': [],
                    'min_amount': None,
                    'stage': 'approve',
                }
            )

    now_iso = timezone.now().isoformat()
    snapshot_steps = []
    for idx, step in enumerate(raw_steps):
        snapshot_steps.append(
            {
                'key': step.get('key') or f'step_{idx + 1}',
                'label': step['label'],
                'mode': step.get('mode', 'role'),
                'roles': list(step.get('roles') or []),
                'user_ids': list(step.get('user_ids') or []),
                'min_amount': step.get('min_amount'),
                'stage': step.get('stage', 'approve'),
                'status': 'pending',
                'actor_id': None,
                'acted_at': None,
                'note': '',
            }
        )

    # 发起人自过（仅允许 auto_skip_creator 的流程，如采购经理自己发起的对账/物流费）。
    auto_skip = bool(cfg.get('auto_skip_creator')) and bool(spec.get('allow_skip_creator'))
    if auto_skip and actor and snapshot_steps:
        first = snapshot_steps[0]
        # 只自动跳过前置复核阶段（不自动跳过终审确认阶段，如预付款核准或财务确认）。
        can_auto_stage = not spec.get('two_stage') or first['stage'] == spec['two_stage'][0]
        if can_auto_stage and user_matches_step(actor, first, flow_key=flow_key, project=project):
            first['status'] = 'approved'
            first['actor_id'] = actor.pk
            first['acted_at'] = now_iso
            first['note'] = '发起人具备本节点权限，自动通过'

    # 防死锁保护：若某节点全部匹配人员都在 exclude_user_ids（例如刘敏本人建了采购单且她是唯一采购经理）：
    # - 后续还有其他待办节点时，本节点标为 skipped 顺延到下一节点；
    # - 仅剩此唯一节点时，兜底放宽为 BUSINESS_MANAGERS（排除申请人），避免单据无人可批。
    for idx, step in enumerate(snapshot_steps):
        if step['status'] != 'pending':
            continue
        candidates = step_users(
            step, flow_key=flow_key, project=project, exclude_user_ids=excluded, all_users=all_users
        )
        if candidates:
            continue
        has_later_candidate = any(
            step_users(later, flow_key=flow_key, project=project, exclude_user_ids=excluded, all_users=all_users)
            for later in snapshot_steps[idx + 1 :]
            if later['status'] == 'pending'
        )
        if has_later_candidate:
            step['status'] = 'skipped'
            step['acted_at'] = now_iso
            step['note'] = '发起人为本节点唯一审批人，已顺延至下一节点'
        elif flow_key in {'purchase', 'expense_claim_project', 'expense_claim_company', 'prepayment'}:
            step['mode'] = 'role'
            step['roles'] = sorted(BUSINESS_MANAGERS)
            step['user_ids'] = []
            step['note'] = '原节点仅含发起人，已转交其他经理审批'

    next_index = next((i for i, s in enumerate(snapshot_steps) if s['status'] == 'pending'), len(snapshot_steps))
    inst_status = (
        ApprovalInstance.Status.APPROVED if next_index >= len(snapshot_steps) else ApprovalInstance.Status.PENDING
    )

    prev = ApprovalInstance.objects.select_for_update().filter(resource=resource, active=True).order_by('-pk').first()
    revision = (prev.revision + 1) if prev else 1
    if prev is not None:
        prev.active = False
        save(prev, actor)

    inst = save(
        ApprovalInstance(
            flow_key=flow_key,
            resource=resource,
            revision=revision,
            active=True,
            strict_order=bool(cfg.get('strict_order', True)),
            steps=snapshot_steps,
            current_index=next_index,
            status=inst_status,
        ),
        actor,
    )
    return inst


def current_step(inst):
    if inst is None or inst.status != ApprovalInstance.Status.PENDING:
        return None
    if 0 <= inst.current_index < len(inst.steps):
        step = inst.steps[inst.current_index]
        if step.get('status') == 'pending':
            return step
    for step in inst.steps:
        if step.get('status') == 'pending':
            return step
    return None


def current_stage(inst):
    step = current_step(inst)
    return step.get('stage', 'approve') if step else None


def current_step_users(inst, *, project=None, exclude_user_ids=(), all_users=None):
    step = current_step(inst)
    if step is None:
        return []
    return step_users(
        step,
        flow_key=inst.flow_key,
        project=project,
        exclude_user_ids=exclude_user_ids,
        all_users=all_users,
    )


def can_approve(user, inst, *, project=None, exclude_user_ids=(), stage=None):
    """检查 user 当前能否审批该实例；返回 (allowed, reason_text)。"""
    if inst is None or inst.status != ApprovalInstance.Status.PENDING:
        return False, '当前单据不在审批中。'
    if not user or not user.is_active or _is_pure_admin(user):
        return False, '纯系统管理员不具备业务单据审批权限。'
    excluded = {uid for uid in (exclude_user_ids or ()) if uid}
    if user.pk in excluded:
        return False, '申请人或前序经办人不能自审本单。'
    cur = current_step(inst)
    if cur is None:
        return False, '审批流程已完成。'
    if stage is not None and cur.get('stage') != stage:
        return False, f'当前处于「{cur["label"]}」节点，暂不能执行本阶段操作。'
    if user_matches_step(user, cur, flow_key=inst.flow_key, project=project):
        return True, ''
    if not inst.strict_order:
        for later in inst.steps[inst.current_index + 1 :]:
            if later.get('status') != 'pending':
                continue
            if stage is not None and later.get('stage') != stage:
                break
            if user_matches_step(user, later, flow_key=inst.flow_key, project=project):
                return True, ''
    waiting_people = step_users(cur, flow_key=inst.flow_key, project=project, exclude_user_ids=excluded)
    names = '、'.join(_display_name(u) for u in waiting_people[:3]) or '对应岗位人员'
    if any(
        later.get('status') == 'pending' and user_matches_step(user, later, flow_key=inst.flow_key, project=project)
        for later in inst.steps[inst.current_index + 1 :]
    ):
        return False, f'当前处于「{cur["label"]}」节点，须由 {names} 先审批，不可越级批准。'
    return False, f'当前处于「{cur["label"]}」节点，仅限 {names} 审批。'


def advance(user, inst, *, note='', project=None, exclude_user_ids=(), stage=None):
    """推进当前审批节点；返回 (all_done, stage_done, next_step_dict, next_user_ids)。"""
    now_iso = timezone.now().isoformat()
    steps = [dict(s) for s in inst.steps]
    cur_idx = inst.current_index
    acted_idx = cur_idx
    if not user_matches_step(user, steps[cur_idx], flow_key=inst.flow_key, project=project):
        # 仅在 strict_order=False 时允许后续节点直接签批并跳过中间节点。
        for i in range(cur_idx + 1, len(steps)):
            if steps[i].get('status') == 'pending' and user_matches_step(
                user, steps[i], flow_key=inst.flow_key, project=project
            ):
                acted_idx = i
                break
        for i in range(cur_idx, acted_idx):
            if steps[i].get('status') == 'pending':
                steps[i]['status'] = 'skipped'
                steps[i]['acted_at'] = now_iso
                steps[i]['note'] = '已由后续节点直接审批'

    steps[acted_idx]['status'] = 'approved'
    steps[acted_idx]['actor_id'] = user.pk
    steps[acted_idx]['acted_at'] = now_iso
    steps[acted_idx]['note'] = (note or '')[:500]

    next_idx = next((i for i in range(acted_idx + 1, len(steps)) if steps[i].get('status') == 'pending'), len(steps))
    inst.steps = steps
    inst.current_index = next_idx
    all_done = next_idx >= len(steps)
    inst.status = ApprovalInstance.Status.APPROVED if all_done else ApprovalInstance.Status.PENDING
    save(inst, user)

    nxt = steps[next_idx] if not all_done else None
    stage_done = all_done or (stage is not None and nxt is not None and nxt.get('stage') != stage)
    next_users = (
        step_users(nxt, flow_key=inst.flow_key, project=project, exclude_user_ids=exclude_user_ids)
        if nxt is not None
        else []
    )
    return all_done, stage_done, nxt, [u.pk for u in next_users]


def close(user, resource, status=ApprovalInstance.Status.CANCELLED, *, note=''):
    """驳回、退回、作废或反审时关闭当前活动快照，下次重新提交时按最新规则生成新快照。"""
    inst = ApprovalInstance.objects.select_for_update().filter(resource=resource, active=True).order_by('-pk').first()
    if inst is None:
        return None
    if status == ApprovalInstance.Status.REJECTED and 0 <= inst.current_index < len(inst.steps):
        steps = [dict(s) for s in inst.steps]
        if steps[inst.current_index].get('status') == 'pending':
            steps[inst.current_index]['status'] = 'rejected'
            steps[inst.current_index]['actor_id'] = user.pk if user else None
            steps[inst.current_index]['acted_at'] = timezone.now().isoformat()
            steps[inst.current_index]['note'] = (note or '')[:500]
            inst.steps = steps
    inst.status = status
    inst.active = False
    save(inst, user)
    return inst


def latest_instance(resource):
    """取最近一条快照（含已通过/已驳回/已取消的历史快照），供单据详情展示实际走过的节点。"""
    return ApprovalInstance.objects.filter(resource=resource).order_by('-pk').first()


def user_in_instance(user, inst, *, project=None, exclude_user_ids=()):
    """判断 user 是否为该快照任意节点的审批人（用于详情可见性与工作台进度过滤）。"""
    if inst is None or not user or not user.is_active or _is_pure_admin(user):
        return False
    for step in inst.steps:
        if step.get('actor_id') == user.pk:
            return True
        if step.get('status') == 'pending' and user.pk not in set(exclude_user_ids or ()):
            if user_matches_step(user, step, flow_key=inst.flow_key, project=project):
                return True
    return False


def to_progress_steps(inst, people, *, project=None, exclude_user_ids=()):
    """将 ApprovalInstance 快照投影为 approval_progress._step 结构列表。"""
    from .approval_progress import _step

    user_map = {u.pk: u for u in people.all}
    missing_ids = {s.get('actor_id') for s in inst.steps if s.get('actor_id') and s['actor_id'] not in user_map}
    if missing_ids:
        for u in User.objects.filter(pk__in=missing_ids):
            user_map[u.pk] = u

    out = []
    seen_now = False
    for idx, step in enumerate(inst.steps):
        st = step.get('status')
        role_hint = (
            '指定审批人'
            if step.get('mode') == 'user'
            else '/'.join(ROLE_LABELS.get(r, r) for r in (step.get('roles') or ())) or '审批人'
        )
        if st == 'approved':
            actor = user_map.get(step.get('actor_id'))
            out.append(
                _step(
                    step['label'],
                    'done',
                    [actor] if actor else (),
                    step.get('acted_at'),
                    step.get('note') or '',
                    role_hint=role_hint,
                )
            )
        elif st == 'rejected':
            actor = user_map.get(step.get('actor_id'))
            out.append(
                _step(
                    step['label'],
                    'no',
                    [actor] if actor else (),
                    step.get('acted_at'),
                    step.get('note') or '',
                    role_hint=role_hint,
                )
            )
        elif st == 'skipped':
            out.append(
                _step(
                    step['label'],
                    'done',
                    (),
                    step.get('acted_at'),
                    step.get('note') or '已跳过',
                    role_hint=role_hint,
                )
            )
        else:
            candidates = step_users(
                step,
                flow_key=inst.flow_key,
                project=project,
                exclude_user_ids=exclude_user_ids,
                all_users=people.all,
            )
            is_now = inst.status == ApprovalInstance.Status.PENDING and not seen_now and idx == inst.current_index
            if is_now:
                seen_now = True
            out.append(
                _step(
                    step['label'],
                    'now' if is_now else 'todo',
                    candidates,
                    role_hint=role_hint,
                    hide_who=not is_now and inst.strict_order,
                )
            )
    return out
