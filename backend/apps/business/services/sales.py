from django.db.models import Exists, OuterRef, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import User
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import CodeRule
from apps.core.permissions import ADMIN, SALES, SALES_ADMINS, has_role, require_project, require_role, require_sale

from ..models import Entry, Invoice, InvoiceAllocation, Partner, Project, SalesOrder
from . import finance, projects
from .boss_approval import require_sale_approval, sale_quoted, target_closed
from .common import ZERO, audit, day, event_date, fields, identity, integer, lookup, number, rows, save, state, text

DETAIL_FIELDS = {'name', 'customer', 'manager', 'requirements', 'due_date', 'equipment_quantity', 'warranty_months'}


def detail_values(data):
    manager = lookup(User, data.get('manager'), 'manager', is_active=True)
    if not has_role(manager, SALES):
        raise ValidationError({'manager': '销售负责人必须是管理员、总经理或销售经理。'})
    return {
        'name': text(data, 'name', maximum=150),
        'customer': lookup(Partner, data.get('customer'), 'customer', is_active=True, kind__in=['customer', 'both']),
        'manager': manager,
        'requirements': text(data, 'requirements', default='', maximum=20000),
        'due_date': day(data, 'due_date', optional=True),
        'equipment_quantity': integer(data, 'equipment_quantity', 1, minimum=1),
        'warranty_months': integer(data, 'warranty_months', 12, maximum=120),
    }


def detail_snapshot(sale):
    return {
        'name': sale.name,
        'customer': sale.customer_id,
        'manager': sale.manager_id,
        'requirements': sale.requirements,
        'due_date': sale.due_date.isoformat() if sale.due_date else None,
        'equipment_quantity': sale.equipment_quantity,
        'warranty_months': sale.warranty_months,
    }


def create(actor, key, data):
    def authorize(user):
        require_role(user, SALES)
        if not has_role(user, SALES_ADMINS) and identity(data.get('manager')) != user.pk:
            raise PermissionDenied('销售经理只能为自己建立销售单。')

    def execute(user):
        fields(data, DETAIL_FIELDS | {'code', 'quote_amount', *(f'estimate_{key}' for key in ESTIMATES)})
        values = detail_values(data)
        if not has_role(user, SALES_ADMINS) and values['manager'].pk != user.pk:
            raise ValidationError({'manager': '销售经理只能为自己建立销售单。'})
        # 新建时可直接带报价（选填）：与先建单再点「报价」结果相同，同一事务内记录建单和报价两条审计。
        quoted = data.get('quote_amount') not in (None, '')
        amount = number(data.get('quote_amount'), 'quote_amount', positive=True) if quoted else None
        estimate = estimate_values(data) if quoted else None
        if not quoted and any(data.get(f'estimate_{key}') not in (None, '') for key in ESTIMATES):
            raise ValidationError({'quote_amount': '填写报价测算时须同时填写报价金额。'})
        sale = save(
            SalesOrder(
                code=CodeRule.generate_code('sale', custom=text(data, 'code', default='', maximum=30)),
                **values,
            ),
            user,
        )
        result = audit(user, 'sale.create', sale)
        if not quoted:
            return result
        sale.quote_amount = amount
        if estimate is not None:
            for field, value in estimate.items():
                setattr(sale, f'estimate_{field}', value)
            sale.estimated_by = user
        sale.status = 'quoted'
        save(sale, user)
        sale_quoted(user, sale)
        return audit(
            user,
            'sale.quote',
            sale,
            before='0.00',
            after=str(sale.quote_amount),
            estimate_before=None,
            estimate=estimate_snapshot(sale),
            reason='新建时报价',
        )

    return perform(
        actor=actor,
        key=key,
        operation='sale.create',
        payload=data,
        authorize=authorize,
        execute=execute,
    )


def action(
    actor, key, operation, sale_id, data, execute, *, project_first=False, roles=None, check=None, presale_id=None
):
    def locked():
        if project_first:
            # 历史项目签约会改写项目；与项目编辑、补充协议保持“先项目后销售单”的全局锁序，
            # 先无锁读出关联项目并加锁，再锁销售单并复核关联未变，避免与同项目操作形成死锁。
            initial = get_object_or_404(SalesOrder.objects, pk=identity(sale_id))
            pending = Project.objects.filter(pending_sale_id=initial.pk).values_list('pk', flat=True)
            linked_id = pending.first() if operation == 'sale.sign' else None
            target = initial.project_id or linked_id or presale_id
            if target:
                get_object_or_404(Project.objects.select_for_update(), pk=target)
            sale = get_object_or_404(SalesOrder.objects.select_for_update(), pk=identity(sale_id))
            if sale.project_id != initial.project_id or (operation == 'sale.sign' and pending.first() != linked_id):
                raise Conflict('销售单关联的项目已变化，请刷新后重试。')
            return sale
        return get_object_or_404(SalesOrder.objects.select_for_update(), pk=identity(sale_id))

    context = {}

    def authorize(user):
        if roles:
            require_role(user, roles)
        sale = locked()
        require_sale(user, sale)
        if sale.project_id and sale.manager_id != user.pk and not check:
            require_project(user, sale.project, SALES_ADMINS)
        if check:
            check(user, sale)
        # perform runs execute right after authorize in the same transaction; the rows stay locked.
        context['sale'] = sale

    return perform(
        actor=actor,
        key=key,
        operation=operation,
        payload={'id': sale_id, 'data': data},
        authorize=authorize,
        execute=lambda user: execute(user, context['sale']),
    )


ESTIMATES = {'materials': '材料', 'labor': '人工', 'expenses': '费用'}


def estimate_values(data):
    """报价测算三项要么都填、要么都不填；不填表示本次报价不做测算，保留上次测算。"""
    given = {key: data.get(f'estimate_{key}') for key in ESTIMATES}
    filled = {key for key, value in given.items() if value not in (None, '')}
    if not filled:
        return None
    if filled != set(ESTIMATES):
        raise ValidationError({'estimate': '报价测算须同时填写材料、人工、费用三项预估成本（没有的填 0）。'})
    return {key: number(value, f'estimate_{key}') for key, value in given.items()}


def estimate_total(sale):
    if sale.estimate_materials is None:
        return None
    return sum((getattr(sale, f'estimate_{key}') for key in ESTIMATES), ZERO)


def estimated_margin(sale):
    total = estimate_total(sale)
    amount = sale.contract_amount if sale.status == 'signed' else sale.quote_amount
    if total is None or amount <= ZERO:
        return None
    return (amount - total) * 100 / amount


def estimate_snapshot(sale):
    if sale.estimate_materials is None:
        return None
    return {key: str(getattr(sale, f'estimate_{key}')) for key in ESTIMATES}


def quote(actor, key, sale_id, data):
    def execute(user, sale):
        fields(data, {'amount', 'reason', *(f'estimate_{key}' for key in ESTIMATES)})
        state(sale, {'draft', 'quoted'})
        # 报价说明选填，缺省记为「报价」；编辑、取消、转交仍须填写原因。
        reason = text(data, 'reason', default='报价') or '报价'
        before = str(sale.quote_amount)
        estimate_before = estimate_snapshot(sale)
        sale.quote_amount = number(data.get('amount'), 'amount', positive=True)
        estimate = estimate_values(data)
        if estimate is not None:
            for field, value in estimate.items():
                setattr(sale, f'estimate_{field}', value)
            sale.estimated_by = user
        sale.status = 'quoted'
        save(sale, user)
        sale_quoted(user, sale)
        return audit(
            user,
            'sale.quote',
            sale,
            before=before,
            after=str(sale.quote_amount),
            estimate_before=estimate_before,
            estimate=estimate_snapshot(sale),
            reason=reason,
        )

    return action(actor, key, 'sale.quote', sale_id, data, execute)


def edit(actor, key, sale_id, data):
    def execute(user, sale):
        fields(data, DETAIL_FIELDS | {'reason', 'expected_updated_at'})
        state(sale, {'draft', 'quoted'})
        reason = text(data, 'reason')
        version = data.get('expected_updated_at')
        try:
            expected = parse_datetime(version) if isinstance(version, str) else None
        except ValueError:
            expected = None
        if expected is None:
            raise ValidationError({'expected_updated_at': '请提供打开表单时的记录版本。'})
        if expected != sale.updated_at:
            raise Conflict('销售单已更新，请刷新后重新编辑。')
        before = detail_snapshot(sale)
        values = detail_values({**before, **{key: value for key, value in data.items() if key in DETAIL_FIELDS}})
        if not has_role(user, SALES_ADMINS) and values['manager'].pk != user.pk:
            raise ValidationError({'manager': '销售单转交须由管理员或总经理操作。'})
        if (
            values['manager'].pk != sale.manager_id or values['customer'].pk != sale.customer_id
        ) and Project.objects.filter(pending_sale=sale).exists():
            raise Conflict('请先在售前项目解除关联，再变更客户或销售负责人。')
        for field, value in values.items():
            setattr(sale, field, value)
        after = detail_snapshot(sale)
        if before == after:
            raise ValidationError('没有需要保存的修改。')
        previous_quote = str(sale.quote_amount)
        sale.status = 'draft'
        sale.quote_amount = ZERO
        save(sale, user)
        target_closed(user, sale, '销售单已修改，请重新报价')
        return audit(user, 'sale.edit', sale, before=before, after=after, previous_quote=previous_quote, reason=reason)

    return action(actor, key, 'sale.edit', sale_id, data, execute)


def presale_candidates(user, sale):
    """销售只可选择本人参与的售前项目，不开放项目详情或金额。"""
    from .deletions import visible_rows

    require_sale(user, sale)
    queryset = visible_rows(
        Project.objects.filter(
            project_type=Project.Type.PRESALE,
            status='active',
            is_stock_pool=False,
            sale__isnull=True,
        )
    ).filter(Q(customer_id=sale.customer_id) | Q(customer__isnull=True))
    linked = getattr(sale, 'pending_project', None)
    queryset = queryset.filter(pk=linked.pk) if linked else queryset.filter(pending_sale__isnull=True)
    if not has_role(user, SALES_ADMINS):
        queryset = queryset.filter(Q(manager=user) | Q(members=user)).distinct()
    return queryset


def convert_presale(user, sale, project_id):
    # action 已按项目、销售单顺序持锁。再次按当前客户、项目状态、成员范围检查。
    project = presale_candidates(user, sale).filter(pk=project_id).first()
    if not project or project.deliveries.exists():
        raise Conflict('售前项目不可用，请核对项目成员、客户和执行状态，确认没有重复签约。')
    before = detail_snapshot(project)
    project.pending_sale = None
    project.project_type = Project.Type.SALES
    for field in DETAIL_FIELDS - {'manager'}:
        value = getattr(sale, field)
        if field == 'due_date' and project.due_date is not None:
            continue
        if field in {'requirements', 'due_date'} and not value:
            continue
        setattr(project, field, value)
    save(project, user)
    audit(user, 'project.convert_presale', project, sale=sale.pk, before=before, after=detail_snapshot(project))
    return project


def sign(actor, key, sale_id, data):
    presale_id = identity(data['presale_project'], 'presale_project') if 'presale_project' in data else None

    def execute(user, sale):
        fields(
            data,
            {
                'date',
                'milestones',
                'manager',
                'members',
                'contract_number',
                'project_code',
                'project_type',
                'presale_project',
                'expected_pending_project',
            },
        )
        state(sale, {'quoted'})
        require_sale_approval(user, sale)
        # Serialize contract identifiers with the existing sales numbering lock.
        CodeRule.objects.select_for_update().get(key='sale')
        sale.contract_number = text(data, 'contract_number', default='', maximum=80) or None
        if (
            sale.contract_number
            and SalesOrder.all_objects.filter(contract_number=sale.contract_number).exclude(pk=sale.pk).exists()
        ):
            raise ValidationError({'contract_number': '合同编号已使用。'})
        milestones = [finance.milestone_values(row) for row in rows(data, 'milestones')]
        if sum((row['amount'] for row in milestones), ZERO) != sale.quote_amount:
            raise ValidationError({'milestones': '收款节点合计必须等于最终报价。'})
        sale.contract_date = event_date(data, 'date')
        linked = getattr(sale, 'pending_project', None)
        if 'expected_pending_project' in data and (
            not linked or identity(data['expected_pending_project'], 'expected_pending_project') != linked.pk
        ):
            raise Conflict('售前项目关联已变化，请刷新后核对。')
        if linked and (presale_id not in (None, linked.pk) or {'manager', 'members', 'project_code'} & data.keys()):
            raise Conflict('销售单已关联售前项目，请刷新后沿用原项目签约。')
        kind = data.get('project_type', Project.Type.SALES)
        if kind not in Project.DELIVERY_TYPES:
            raise ValidationError({'project_type': '签约项目请选择销售项目或代采购项目。'})
        if 'project_type' in data and (linked or presale_id or sale.project_id):
            raise ValidationError({'project_type': '沿用原项目时不能在签约中选择类型，请在项目里更正。'})
        if linked or presale_id:
            if sale.project_id or {'manager', 'members', 'project_code'} & data.keys():
                raise ValidationError(
                    {'presale_project': '转正式须沿用原项目编号、负责人和成员，不能同时新建或改绑项目。'}
                )
            project = convert_presale(user, sale, linked.pk if linked else presale_id)
        elif sale.project_id:
            # Forward-migrated pre-contract records retain their original project identity and members.
            project = get_object_or_404(Project.objects.select_for_update(), pk=sale.project_id)
            state(project, {'draft', 'quoted'})
            if data.get('project_code') and data['project_code'] != project.code:
                raise ValidationError({'project_code': '历史项目编号已确定，不能在签约时更换。'})
            if 'manager' in data or 'members' in data:
                raise ValidationError('历史项目请先在项目中维护执行人员。')
            for field in DETAIL_FIELDS - {'manager', 'due_date'}:
                setattr(project, field, getattr(sale, field))
            project.status = 'active'
            save(project, user)
        else:
            project = projects.create_record(
                user,
                {
                    'code': text(data, 'project_code', default='', maximum=30),
                    'name': sale.name,
                    'project_type': kind,
                    'customer': sale.customer_id,
                    'manager': data.get('manager', sale.manager_id),
                    'members': data.get('members', []),
                    'requirements': sale.requirements,
                    'due_date': str(sale.due_date) if sale.due_date else None,
                    'equipment_quantity': sale.equipment_quantity,
                    'warranty_months': sale.warranty_months,
                },
            )
        sale.project = project
        sale.contract_amount = sale.quote_amount
        sale.original_contract_amount = sale.quote_amount
        sale.status = 'signed'
        save(sale, user)
        finance.record_contract(user, project, milestones)
        budget_from_estimate(user, sale, project)
        result = audit(
            user,
            'sale.sign',
            sale,
            project=project.pk,
            amount=str(sale.contract_amount),
            milestones=len(milestones),
            contract_number=sale.contract_number,
        )
        return {**result, 'project': project.pk}

    return action(actor, key, 'sale.sign', sale_id, data, execute, project_first=True, presale_id=presale_id)


def unsign_problems(sale, project, entries):
    """撤销签约前要先处理的事项，每条写清原因和办法；空列表表示可以撤销。"""
    result = []
    if project.status != 'active':
        result.append('项目已进入交付、质保或已结束，不能撤销签约；合同内容有变请签订补充协议。')
    if project.deliveries.exists():
        result.append('项目已登记发货，不能撤销签约；合同内容有变请签订补充协议。')
    if sale.amendments.exists():
        result.append('本合同已有补充协议，不能撤销签约；请继续用补充协议调整。')
    for entry in entries:
        net = finance.paid(entry)
        if net:
            result.append(
                f'收款节点「{entry.title}」已登记收款 {net} 元；合同内容填错请用「更正合同」原地修改（已收款保留），'
                '整份合同作废才需财务先冲销收款再撤销签约'
            )
        statements = list(entry.reconciliations.exclude(status='void').values_list('code', flat=True))
        if statements:
            result.append(f'收款节点「{entry.title}」已有对账单 {"、".join(statements)}，请财务先作废对账单。')
    invoices = Invoice.objects.filter(void_reason='').filter(
        Q(sale=sale) | Q(entry__in=[entry.pk for entry in entries])
    )
    numbers = sorted({number for number in invoices.values_list('invoice_number', flat=True)})
    if numbers:
        result.append(f'本合同已登记发票 {"、".join(numbers)}，请财务先作废发票，再撤销签约。')
    return result


def unsign(actor, key, sale_id, data):
    """撤销签约：销售填错已签约合同时，由管理员或项目经理退回「已报价」，销售负责人修改后重新报价、签约。

    只在没有收款、对账、发票、发货、补充协议时允许；签约生成的应收整笔作废，项目回到「已报价」，
    重新签约时沿用原项目（编号、成员、BOM、采购等不变）并按新节点重新生成应收。
    """

    def execute(user, sale):
        fields(data, {'reason'})
        state(sale, {'signed'})
        reason = text(data, 'reason', maximum=500)
        project = sale.project
        entries = list(
            Entry.objects.select_for_update().filter(project=project, kind='receivable', cancelled=False).order_by('pk')
        )
        blocked = unsign_problems(sale, project, entries)
        if blocked:
            raise Conflict('不能撤销签约：' + '；'.join(blocked))
        voided = []
        for entry in entries:
            voided.append({'entry': entry.pk, 'title': entry.title, 'amount': str(entry.amount - entry.credit_amount)})
            entry.credit_amount, entry.cancelled = entry.amount, True
            save(entry, user)
        previous = {
            'contract_amount': str(sale.contract_amount),
            'contract_date': sale.contract_date.isoformat() if sale.contract_date else None,
            'contract_number': sale.contract_number,
        }
        project.status = 'quoted'
        save(project, user)
        sale.status = 'quoted'
        sale.contract_amount = ZERO
        sale.original_contract_amount = None
        sale.contract_date = None
        save(sale, user)
        if sale.manager_id and sale.manager_id != user.pk:
            from apps.core import wecom

            wecom.notify_on_commit(
                [sale.manager_id],
                f'销售合同已撤销签约：{sale.code}',
                f'项目：{project.code} {project.name}\n原因：{reason}\n请修改销售单后重新报价、签约。',
                '/sales',
            )
        return audit(user, 'sale.unsign', sale, reason=reason, project=project.pk, receivables=voided, **previous)

    return action(actor, key, 'sale.unsign', sale_id, data, execute, project_first=True, roles=SALES_ADMINS)


CORRECTABLE_PROJECT = {'active', 'delivering', 'warranty'}


def contract_entries(project, *, lock=False):
    """签约生成的合同收款节点（不含售后服务费等任务账款），按顺序。"""
    queryset = Entry.objects.filter(project=project, kind='receivable', task__isnull=True, cancelled=False)
    return list((queryset.select_for_update() if lock else queryset).order_by('pk'))


def entry_facts(entry):
    """节点上已经发生的事实：净收款、未作废发票（含单张直连采购/款项及合并收票分摊，避免重复计入）、未作废对账单金额；更正后的节点金额不能低于其中最大值。"""
    paid = finance.paid(entry)
    query = Q(entry=entry)
    if entry.purchase_id:
        query |= Q(purchase_id=entry.purchase_id)
    has_alloc = Exists(InvoiceAllocation.objects.filter(invoice=OuterRef('pk')))
    direct = (
        Invoice.objects.filter(query, void_reason='')
        .annotate(_has_alloc=has_alloc)
        .filter(_has_alloc=False)
        .aggregate(total=Sum('amount'))['total']
        or ZERO
    )
    allocated = (
        entry.invoice_allocations.filter(invoice__void_reason='').aggregate(total=Sum('amount'))['total'] or ZERO
    )
    invoiced = direct + allocated
    reconciled = entry.reconciliations.exclude(status='void').aggregate(total=Sum('approved_amount'))['total'] or ZERO
    return {'paid': paid, 'invoiced': invoiced, 'reconciled': reconciled}


def entry_floor(entry, facts):
    return entry.credit_amount + max(facts['paid'], facts['invoiced'], facts['reconciled'], ZERO)


def correction(actor, sale_id):
    """更正合同表单：当前合同信息和每个收款节点已发生的收款、开票、对账，用来提示改到多少为止。"""
    sale = lookup(SalesOrder, sale_id)
    require_role(actor, SALES_ADMINS)
    require_sale(actor, sale)
    if sale.status != 'signed' or not sale.project_id:
        raise Conflict('只有已签约的合同可以更正。')
    require_project(actor, sale.project, SALES_ADMINS)
    rows = []
    for entry in contract_entries(sale.project):
        facts = entry_facts(entry)
        rows.append(
            {
                'entry': entry.pk,
                'title': entry.title,
                'amount': str(entry.amount),
                'due_date': entry.due_date.isoformat(),
                'trigger': entry.trigger,
                'trigger_days': entry.trigger_days,
                'paid': f'{facts["paid"]:.2f}',
                'invoiced': f'{facts["invoiced"]:.2f}',
                'reconciled': f'{facts["reconciled"]:.2f}',
                'minimum': f'{entry_floor(entry, facts):.2f}',
            }
        )
    return {
        'customer': sale.customer_id,
        'customer_name': sale.customer.name,
        'can_change_customer': has_role(actor, ADMIN),
        'contract_number': sale.contract_number or '',
        'date': sale.contract_date.isoformat() if sale.contract_date else None,
        'contract_amount': str(sale.contract_amount),
        'updated_at': sale.updated_at.isoformat(),
        'amended': sale.amendments.exists(),
        'project_status': sale.project.status,
        'milestones': rows,
    }


def correct(actor, key, sale_id, data):
    """更正合同（反审改单）：合同号、签约日期、金额和收款节点填错时原地修改，已收款、发票、对账留在原节点。

    只拦会推翻已发生事实的那一处：节点改到低于已收 / 已开票 / 已对账金额，删掉已有这些记录的节点，
    签约日晚于已登记的发货，以及已签补充协议（之后的金额变化继续走补充协议）。
    """

    def execute(user, sale):
        fields(data, {'expected_updated_at', 'reason', 'contract_number', 'date', 'milestones', 'customer'})
        state(sale, {'signed'})
        project = sale.project
        if project.status not in CORRECTABLE_PROJECT:
            raise Conflict('项目已结束，合同不能再更正。')
        version = data.get('expected_updated_at')
        try:
            expected = parse_datetime(version) if isinstance(version, str) else None
        except ValueError:
            expected = None
        if expected is None:
            raise ValidationError({'expected_updated_at': '请提供打开表单时的记录版本。'})
        if expected != sale.updated_at:
            raise Conflict('合同已更新，请刷新后重新更正。')
        reason = text(data, 'reason', maximum=500)
        problems = []

        target_customer = sale.customer
        customer_changed = False
        if 'customer' in data and data['customer'] not in (None, ''):
            target_customer = lookup(
                Partner, data['customer'], 'customer', is_active=True, kind__in=['customer', 'both']
            )
            if target_customer.pk != sale.customer_id:
                if not has_role(user, ADMIN):
                    raise PermissionDenied('仅系统管理员可更正已签约合同的客户。')
                customer_changed = True
                active_invoices = (
                    Invoice.objects.filter(direction=Invoice.Direction.OUTPUT, void_reason='')
                    .filter(
                        Q(sale=sale)
                        | Q(project=project)
                        | Q(entry__project=project)
                        | Q(allocations__entry__project=project)
                    )
                    .distinct()
                    .count()
                )
                if active_invoices:
                    problems.append(
                        f'本合同已向「{sale.customer.name}」开具 {active_invoices} 张有效销项发票，请先作废或冲红原发票后再更正客户。'
                    )

        number = text(data, 'contract_number', default='', maximum=80) or None
        if number and SalesOrder.all_objects.filter(contract_number=number).exclude(pk=sale.pk).exists():
            raise ValidationError({'contract_number': '合同编号已使用。'})
        date = event_date(data, 'date')
        from django.db.models import Min

        first_delivery = project.deliveries.aggregate(first=Min('shipped_date'))['first']
        if first_delivery and date > first_delivery:
            problems.append(f'签约日期不能晚于已登记的发货日期（最早 {first_delivery}），请核对签约日期。')

        entries = {entry.pk: entry for entry in contract_entries(project, lock=True)}
        amended = sale.amendments.exists()
        prepared, seen = [], set()
        for row in rows(data, 'milestones'):
            if not isinstance(row, dict):
                raise ValidationError({'milestones': '收款节点格式不正确。'})
            pk = row.get('entry')
            values = finance.milestone_values({key: value for key, value in row.items() if key != 'entry'})
            if pk not in (None, ''):
                pk = identity(pk, 'entry')
                if pk not in entries or pk in seen:
                    raise ValidationError({'milestones': '收款节点已变化，请刷新后重新更正。'})
                seen.add(pk)
            prepared.append((entries.get(pk) if pk else None, values))
        if not prepared:
            raise ValidationError({'milestones': '请至少保留一个收款节点。'})
        total = sum((values['amount'] for _, values in prepared), ZERO)

        changes, removed = [], []
        for entry, values in prepared:
            if entry is None:
                if amended:
                    problems.append('本合同已签补充协议，新增收款请继续用补充协议。')
                changes.append({'entry': None, 'after': {key: str(value) for key, value in values.items()}})
                continue
            facts = entry_facts(entry)
            floor = entry_floor(entry, facts)
            if values['amount'] < floor:
                done = '、'.join(
                    f'{label} {facts[key]:.2f} 元'
                    for key, label in (('paid', '已收款'), ('invoiced', '已开票'), ('reconciled', '已对账'))
                    if facts[key]
                )
                problems.append(
                    f'收款节点「{entry.title}」{done}，金额不能改到 {floor:.2f} 元以下；'
                    '多出的差额请放到其他节点，或请财务先处理对应收款、发票。'
                )
            if amended and values['amount'] != entry.amount:
                problems.append(f'本合同已签补充协议，收款节点「{entry.title}」的金额请继续用补充协议调整。')
            before = {
                'title': entry.title,
                'amount': str(entry.amount),
                'due_date': entry.due_date.isoformat(),
                'trigger': entry.trigger,
                'trigger_days': entry.trigger_days,
            }
            after = {**before, **{key: str(value) for key, value in values.items()}}
            after['trigger_days'] = values['trigger_days']
            if after != before:
                changes.append({'entry': entry.pk, 'before': before, 'after': after})
        for pk, entry in entries.items():
            if pk in seen:
                continue
            facts = entry_facts(entry)
            if any(facts.values()):
                problems.append(
                    f'收款节点「{entry.title}」已有收款、发票或对账记录，不能删除；可以改名称、日期或金额（不低于已发生金额）。'
                )
            if amended:
                problems.append('本合同已签补充协议，不能删除收款节点。')
            removed.append(entry)
        # 合同金额 = 各节点金额减去已有抵减；签过补充协议的合同金额由协议决定，这里不改。
        kept_credit = sum((entry.credit_amount for entry in entries.values() if entry.pk in seen), ZERO)
        new_amount = sale.contract_amount if amended else total - kept_credit
        sale_invoices = (
            Invoice.objects.filter(sale=sale, voided_at__isnull=True).aggregate(total=Sum('amount'))['total'] or ZERO
        )
        if sale_invoices > new_amount:
            problems.append(f'本合同已开票 {sale_invoices:.2f} 元，合同金额不能低于已开票金额。')
        if problems:
            raise Conflict('不能这样更正：' + '；'.join(dict.fromkeys(problems)))

        before_sale = {
            'contract_number': sale.contract_number,
            'date': sale.contract_date.isoformat() if sale.contract_date else None,
            'contract_amount': str(sale.contract_amount),
        }
        if customer_changed:
            before_sale['customer'] = sale.customer_id
        date_changed = date != sale.contract_date
        for entry, values in prepared:
            if entry is None:
                save(Entry(project=project, kind='receivable', planned_date=values['due_date'], **values), user)
                continue
            rule_changed = (values['trigger'], values['trigger_days']) != (entry.trigger, entry.trigger_days)
            for key, value in values.items():
                setattr(entry, key, value)
            # 起算方式或签约日变了：已起算的到期日按新规则重新计算。
            if rule_changed or (date_changed and entry.trigger == 'signed'):
                entry.triggered_on = None
            # 尚未起算的节点，预计收款日跟着更正后的日期走（客户对账单按它显示「预计 …」）。
            if entry.triggered_on is None:
                entry.planned_date = entry.due_date
            save(entry, user)
        for entry in removed:
            entry.credit_amount, entry.cancelled = entry.amount, True
            save(entry, user)
        if customer_changed:
            sale.customer = target_customer
            project.customer = target_customer
            save(project, user)
        sale.contract_number = number
        sale.contract_date = date
        if not amended:
            sale.contract_amount = sale.quote_amount = new_amount
            sale.original_contract_amount = new_amount
        after_sale = {
            'contract_number': sale.contract_number,
            'date': date.isoformat(),
            'contract_amount': str(sale.contract_amount),
        }
        if customer_changed:
            after_sale['customer'] = target_customer.pk
        if before_sale == after_sale and not changes and not removed:
            raise ValidationError('合同内容没有修改。')
        save(sale, user)
        finance.sync_triggers(user, project)
        return audit(
            user,
            'sale.correct',
            sale,
            reason=reason,
            project=project.pk,
            before=before_sale,
            after=after_sale,
            milestones=changes,
            removed=[{'entry': entry.pk, 'title': entry.title, 'amount': str(entry.amount)} for entry in removed],
        )

    return action(actor, key, 'sale.correct', sale_id, data, execute, project_first=True, roles=SALES_ADMINS)


def budget_from_estimate(user, sale, project):
    """签约时把报价测算带入尚未设预算的项目，作为首版预算；已有预算的历史项目不覆盖。

    预算调整人记为测算人：与手工改预算同一约束，测算人不能自批本项目的超预算采购。
    """
    if sale.estimate_materials is None or project.budget_materials is not None:
        return
    for key in ESTIMATES:
        setattr(project, f'budget_{key}', getattr(sale, f'estimate_{key}'))
    project.budget_revision += 1
    project.budget_changed_by = sale.estimated_by
    save(project, user)
    audit(
        user,
        'project.budget',
        project,
        before=None,
        after=estimate_snapshot(sale),
        revision=project.budget_revision,
        reason='签约带入报价测算',
        estimated_by=sale.estimated_by_id,
    )


def cancel(actor, key, sale_id, data):
    def execute(user, sale):
        fields(data, {'reason'})
        state(sale, {'draft', 'quoted'})
        reason = text(data, 'reason')
        if Project.objects.filter(pending_sale=sale).exists():
            raise Conflict('请先在售前项目解除关联，再取消销售单。')
        sale.status = 'cancelled'
        save(sale, user)
        target_closed(user, sale, f'销售单已取消：{reason}')
        return audit(user, 'sale.cancel', sale, reason=reason)

    return action(actor, key, 'sale.cancel', sale_id, data, execute)


def may_transfer(user, sale):
    # 转交只限管理员和总经理：项目经理不经手销售单，兼任销售经理也不能借转交读到其他项目的合同额与回款。
    return has_role(user, SALES_ADMINS)


def transfer(actor, key, sale_id, data):
    def check(user, sale):
        # 未签约销售单没有项目，交由 execute 按状态返回 409；回放时同样重验当前项目负责人。
        if sale.project_id and not may_transfer(user, sale):
            raise PermissionDenied('只有管理员或总经理可以转交销售单。')

    def execute(user, sale):
        fields(data, {'manager', 'reason'})
        state(sale, {'signed'})
        reason = text(data, 'reason', maximum=500)
        target_id = identity(data.get('manager'), 'manager')
        target = get_object_or_404(User.objects.select_for_update(), pk=target_id, is_active=True)
        if not has_role(target, {'sales_manager'}):
            raise ValidationError({'manager': '新负责人必须是启用的销售经理。'})
        if target.pk == user.pk:
            raise ValidationError({'manager': '不能把销售单转交给自己。'})
        if target.pk == sale.manager_id:
            raise ValidationError({'manager': '新负责人与当前负责人相同，无需转交。'})
        before = sale.manager_id
        sale.manager = target
        save(sale, user)
        return audit(user, 'sale.transfer', sale, before=before, after=target.pk, reason=reason)

    # 先锁项目再锁销售单：负责人校验读取项目经理，与项目编辑的改负责人互斥。
    return action(
        actor, key, 'sale.transfer', sale_id, data, execute, project_first=True, roles=SALES_ADMINS, check=check
    )


def info(actor, key, sale_id, data):
    """已签约合同的需求说明随时可补充：不影响金额、收款和项目，由销售负责人或有项目权限的经理直接修改，留审计。"""

    def execute(user, sale):
        fields(data, {'requirements', 'reason'})
        state(sale, {'signed'})
        value = text(data, 'requirements', default='', maximum=20000)
        if value == sale.requirements:
            raise ValidationError({'requirements': '需求说明没有变化。'})
        before = sale.requirements
        sale.requirements = value
        save(sale, user)
        # 需求说明是销售单与项目共用的字段（见项目编辑同步），两边一起改。
        if sale.project_id:
            project = sale.project
            project.requirements = value
            save(project, user)
        return audit(
            user,
            'sale.info',
            sale,
            before=before,
            after=value,
            reason=text(data, 'reason', default='') or '修改需求说明',
        )

    return action(actor, key, 'sale.info', sale_id, data, execute, project_first=True, roles=SALES)
