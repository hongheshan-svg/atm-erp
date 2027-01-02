"""询价比价单与供应商协议价。

询价：采购员把一批需求（可关联 BOM 行）发给多家供应商，逐家登记报价；比价表按明细列出各家单价、
合计、交期与供应商评级，标出最低价。定标时选定一家，按其报价生成采购草稿（仍走提交、审批流程），
未选最低价时必须写明原因，比价依据留在询价单上。

协议价：采购经理维护供应商对某物料的协议单价和有效期；下单时作为参考价提示，审批时高于协议价须写原因。
"""

from decimal import Decimal

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import (
    GLOBAL_PROJECT_ROLES,
    PURCHASE_APPROVERS,
    PURCHASE_MONEY_READERS,
    PURCHASERS,
    has_role,
    projects_for,
    require_project,
    require_role,
)

from ..models import BOMLine, Inquiry, InquiryLine, InquiryQuote, Item, Partner, PriceAgreement, Project
from . import buy_kinds
from .common import (
    ZERO,
    audit,
    day,
    fields,
    identity,
    integer,
    lookup,
    number,
    price_text,
    project_action,
    purchase_price,
    rounded,
    save,
    state,
    text,
)
from .procurement_rules import active_agreements
from .supplier_score import supplier_grades
from .supply import build_purchase

STATUS = dict(Inquiry.Status.choices)


def code(inquiry):
    return f'XJ{inquiry.pk:06d}'


def visible_projects(user):
    if has_role(user, GLOBAL_PROJECT_ROLES & PURCHASE_MONEY_READERS):
        return None
    return projects_for(user, Project.objects.all(), PURCHASE_MONEY_READERS)


def listing(user, params):
    require_role(user, PURCHASE_MONEY_READERS)
    query = Inquiry.objects.select_related('project', 'supplier', 'purchase').order_by('-pk')
    query = buy_kinds.scope(user, query)
    projects = visible_projects(user)
    if projects is not None:
        query = query.filter(project__in=projects)
    if params.get('project'):
        query = query.filter(project_id=identity(params['project'], 'project'))
    if params.get('status') in STATUS:
        query = query.filter(status=params['status'])
    if params.get('search'):
        term = params['search'].strip()
        query = query.filter(
            Q(title__icontains=term) | Q(project__name__icontains=term) | Q(project__code__icontains=term)
        )
    rows = list(query[:200])
    suppliers = {}
    for row in InquiryQuote.objects.filter(inquiry__in=rows).values('inquiry_id', 'supplier_id').distinct():
        suppliers.setdefault(row['inquiry_id'], set()).add(row['supplier_id'])
    return [
        {
            'id': row.pk,
            'code': code(row),
            'title': row.title,
            'project': row.project_id,
            'project_label': f'{row.project.code} · {row.project.name}',
            'kind': row.kind,
            'kind_label': buy_kinds.LABELS[row.kind],
            'status': row.status,
            'status_label': STATUS[row.status],
            'due_date': row.due_date.isoformat() if row.due_date else None,
            'quotes': len(suppliers.get(row.pk, ())),
            'supplier_name': row.supplier.name if row.supplier_id else '',
            'purchase': row.purchase_id,
            'purchase_code': row.purchase.code if row.purchase_id else '',
            'created_at': row.created_at.isoformat(),
        }
        for row in rows
    ]


def parse_lines(project, data):
    rows = data.get('lines')
    if not isinstance(rows, list) or not rows:
        raise ValidationError({'lines': '请至少添加一行询价物料。'})
    if len(rows) > 200:
        raise ValidationError({'lines': '一张询价单最多 200 行。'})
    result, seen = [], set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValidationError({'lines': {index: '格式不正确。'}})
        fields(row, {'item', 'bom_line', 'quantity'})
        item = lookup(Item, row.get('item'), 'item', is_active=True)
        bom = None
        if row.get('bom_line') not in (None, ''):
            bom = lookup(BOMLine, row['bom_line'], 'bom_line', project=project, item=item)
        if (item.pk, bom and bom.pk) in seen:
            raise ValidationError({'lines': {index: '同一物料（或 BOM 行）不要重复添加。'}})
        seen.add((item.pk, bom and bom.pk))
        result.append((item, bom, number(row.get('quantity'), 'quantity', 3, positive=True)))
    return result


def create(actor, key, data, *, check=None):
    project_id = data.get('project') if isinstance(data, dict) else None

    def execute(user, project):
        fields(data, {'project', 'title', 'due_date', 'note', 'lines'})
        state(project, {'active', 'delivering', 'warranty'})
        lines = parse_lines(project, data)
        title = text(data, 'title', maximum=150)
        groups = buy_kinds.split(user, data['lines'])
        if check:
            check(user, project, lines)
        created = []
        # 标准件、非标件由不同的采购员询价，两类都选了的拆成两张。
        for kind, rows in groups.items():
            inquiry = save(
                Inquiry(
                    project=project,
                    kind=kind,
                    title=title,
                    due_date=day(data, 'due_date') if data.get('due_date') else None,
                    note=text(data, 'note', default='', maximum=500),
                ),
                user,
            )
            for index, _ in rows:
                item, bom, qty = lines[index]
                save(InquiryLine(inquiry=inquiry, item=item, bom_line=bom, quantity=qty), user)
            audit(user, 'inquiry.create', inquiry, lines=len(rows))
            created.append({'id': inquiry.pk, 'code': code(inquiry), 'kind_label': buy_kinds.LABELS[kind]})
        first = {key: created[0][key] for key in ('id', 'code')}
        return first if len(created) == 1 else {**first, 'split': created}

    return project_action(actor, key, 'inquiry.create', project_id, data, PURCHASERS, execute)


def inquiry_action(actor, key, operation, inquiry_id, data, roles, execute):
    inquiry = lookup(Inquiry, inquiry_id)

    def run(user, project):
        current = get_object_or_404(Inquiry.objects.select_for_update(), pk=inquiry.pk, project=project)
        buy_kinds.require_purchase(user, current)
        return execute(user, current)

    return project_action(actor, key, operation, inquiry.project_id, {'inquiry': inquiry.pk, 'data': data}, roles, run)


def quote(actor, key, inquiry_id, data, *, append_check=None):
    """登记（或替换）一家供应商的报价；lines 为空表示撤回这家的报价。"""

    def execute(user, inquiry):
        fields(data, {'supplier', 'lead_days', 'note', 'lines'})
        state(inquiry, {'open'})
        supplier = lookup(Partner, data.get('supplier'), 'supplier', is_active=True, kind__in=['supplier', 'both'])
        rows = data.get('lines')
        if not isinstance(rows, list):
            raise ValidationError({'lines': '请填写各行报价。'})
        lines = {line.pk: line for line in inquiry.lines.all()}
        lead_days = (
            None if data.get('lead_days') in (None, '') else integer(data, 'lead_days', 0, minimum=0, maximum=365)
        )
        note = text(data, 'note', default='', maximum=500)
        prices = {}
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValidationError({'lines': {index: '格式不正确。'}})
            fields(row, {'line', 'unit_price'})
            line_id = identity(row.get('line'), 'line')
            if line_id not in lines:
                raise ValidationError({'lines': {index: '询价明细不存在。'}})
            if row.get('unit_price') in (None, ''):
                continue
            prices[line_id] = purchase_price(row.get('unit_price'))
        previous = list(InquiryQuote.objects.filter(inquiry=inquiry, supplier=supplier))
        if append_check:
            # 只允许收件规则在锁内复核后补空行。人工撤回、改价和条款差异一律不覆盖。
            append_check(user, inquiry, supplier)
            if (
                InquiryQuote.all_objects.filter(inquiry=inquiry, supplier=supplier, is_deleted=True, line_id__in=prices)
                .exclude(line_id__in=[old.line_id for old in previous])
                .exists()
            ):
                raise Conflict('有报价曾被撤回，请采购核对原件。')
            for old in previous:
                if (old.lead_days, old.note) != (lead_days, note) or prices.get(
                    old.line_id, old.unit_price
                ) != old.unit_price:
                    raise Conflict('与已登记的单价、交期或报价条款不同，请采购确认变更。')
                prices.pop(old.line_id, None)
            if not prices:
                return {'id': inquiry.pk, 'added': 0}
        else:
            for old in previous:
                old.soft_delete(user)
        for line_id, price in prices.items():
            save(
                InquiryQuote(
                    inquiry=inquiry,
                    line=lines[line_id],
                    supplier=supplier,
                    unit_price=price,
                    lead_days=lead_days,
                    note=note,
                ),
                user,
            )
        result = audit(
            user,
            'inquiry.quote',
            inquiry,
            supplier=supplier.pk,
            supplier_name=supplier.name,
            lines={str(key): price_text(value) for key, value in prices.items()},
            replaced=bool(previous) and not append_check,
            **({'appended': True} if append_check else {}),
        )
        return {**result, 'added': len(prices)} if append_check else result

    return inquiry_action(actor, key, 'inquiry.quote', inquiry_id, data, PURCHASERS, execute)


def comparison(inquiry):
    """比价表：{lines, suppliers, lowest}；合计只对报全了所有明细的供应商比较。"""
    lines = list(inquiry.lines.select_related('item', 'bom_line').order_by('pk'))
    quotes = list(inquiry.quotes.select_related('supplier').order_by('supplier_id', 'line_id'))
    suppliers = {}
    for row in quotes:
        current = suppliers.setdefault(
            row.supplier_id,
            {
                'supplier': row.supplier_id,
                'name': row.supplier.name,
                'code': row.supplier.code,
                'lead_days': row.lead_days,
                'note': row.note,
                'prices': {},
            },
        )
        current['prices'][row.line_id] = row.unit_price
    agreements = active_agreements({line.item_id for line in lines})
    grades = supplier_grades(suppliers, inquiry.kind) if suppliers else {}
    quantities = {line.pk: line.quantity for line in lines}
    result_suppliers = []
    for supplier_id, row in suppliers.items():
        complete = len(row['prices']) == len(lines)
        total = sum((rounded(row['prices'][pk] * quantities[pk]) for pk in row['prices']), ZERO)
        result_suppliers.append(
            {
                **{key: value for key, value in row.items() if key != 'prices'},
                'prices': {str(pk): price_text(price) for pk, price in row['prices'].items()},
                'complete': complete,
                'total': str(rounded(total)),
                'rating': grades.get(supplier_id),
                'agreement_items': [line.pk for line in lines if (supplier_id, line.item_id) in agreements],
            }
        )
    complete = [row for row in result_suppliers if row['complete']]
    lowest = min(complete, key=lambda row: Decimal(row['total']))['supplier'] if complete else None
    line_rows = []
    for line in lines:
        offered = {sid: row['prices'][line.pk] for sid, row in suppliers.items() if line.pk in row['prices']}
        line_rows.append(
            {
                'id': line.pk,
                'item': line.item_id,
                'item_code': line.item.code,
                'item_name': line.item.name,
                'specification': line.item.specification,
                'unit': line.item.unit,
                'quantity': f'{line.quantity.normalize():f}',
                'bom_line': line.bom_line_id,
                'assembly_unit': line.bom_line.assembly_unit if line.bom_line_id else '',
                'lowest_supplier': min(offered, key=offered.get) if offered else None,
                'agreements': [
                    {'supplier': sid, 'unit_price': price_text(row.unit_price)}
                    for (sid, item_id), row in agreements.items()
                    if item_id == line.item_id
                ],
            }
        )
    return {'lines': line_rows, 'suppliers': result_suppliers, 'lowest': lowest}


def detail(user, inquiry_id):
    require_role(user, PURCHASE_MONEY_READERS)
    inquiry = get_object_or_404(Inquiry.objects.select_related('project', 'supplier', 'purchase'), pk=inquiry_id)
    require_project(user, inquiry.project, PURCHASE_MONEY_READERS)
    buy_kinds.require_purchase(user, inquiry)
    return {
        'id': inquiry.pk,
        'code': code(inquiry),
        'title': inquiry.title,
        'kind': inquiry.kind,
        'kind_label': buy_kinds.LABELS[inquiry.kind],
        'project': inquiry.project_id,
        'project_label': f'{inquiry.project.code} · {inquiry.project.name}',
        'status': inquiry.status,
        'status_label': STATUS[inquiry.status],
        'due_date': inquiry.due_date.isoformat() if inquiry.due_date else None,
        'note': inquiry.note,
        'supplier': inquiry.supplier_id,
        'supplier_name': inquiry.supplier.name if inquiry.supplier_id else '',
        'purchase': inquiry.purchase_id,
        'purchase_code': inquiry.purchase.code if inquiry.purchase_id else '',
        'award_reason': inquiry.award_reason,
        'can_edit': has_role(user, PURCHASERS) and inquiry.status == 'open',
        **comparison(inquiry),
    }


def award(actor, key, inquiry_id, data):
    """定标：按选定供应商的报价生成采购草稿（关联原 BOM 行），询价单转为已定标。"""

    def execute(user, inquiry):
        fields(data, {'supplier', 'reason', 'due_date'})
        state(inquiry, {'open'})
        table = comparison(inquiry)
        supplier_id = identity(data.get('supplier'), 'supplier')
        chosen = next((row for row in table['suppliers'] if row['supplier'] == supplier_id), None)
        if chosen is None:
            raise ValidationError({'supplier': '这家供应商还没有报价。'})
        if not chosen['complete']:
            raise ValidationError({'supplier': '这家供应商没有报全所有明细，请补全报价或调整询价明细后再定标。'})
        reason = text(data, 'reason', default='', maximum=500)
        if table['lowest'] != supplier_id and not reason:
            raise ValidationError({'reason': '未选择最低报价，请写明定标原因（如交期、质量、售后）。'})
        due = data.get('due_date') or (inquiry.due_date.isoformat() if inquiry.due_date else None)
        if not due:
            raise ValidationError({'due_date': '请填写要求交期。'})
        lines = []
        for line in inquiry.lines.order_by('pk'):
            row = {'item': line.item_id, 'quantity': str(line.quantity), 'unit_price': chosen['prices'][str(line.pk)]}
            if line.bom_line_id:
                row['bom_line'] = line.bom_line_id
            lines.append(row)
        created = build_purchase(
            user,
            inquiry.project,
            {
                'supplier': supplier_id,
                'due_date': due,
                'note': f'询价 {code(inquiry)} 定标：{inquiry.title}'[:500],
                'lines': lines,
            },
        )
        inquiry.status = 'awarded'
        inquiry.supplier_id = supplier_id
        inquiry.purchase_id = created['id']
        inquiry.award_reason = reason or '最低报价'
        save(inquiry, user)
        audit(
            user,
            'inquiry.award',
            inquiry,
            supplier=supplier_id,
            purchase=created['id'],
            lowest=table['lowest'],
            reason=inquiry.award_reason,
            comparison=[
                {'supplier': row['supplier'], 'name': row['name'], 'total': row['total'], 'complete': row['complete']}
                for row in table['suppliers']
            ],
        )
        # 分类以前建的询价单可能两类都有，定标时拆成两张采购单。
        return {
            'id': inquiry.pk,
            'purchase': created['id'],
            **({'split': created['split']} if 'split' in created else {}),
        }

    return inquiry_action(actor, key, 'inquiry.award', inquiry_id, data, PURCHASERS, execute)


def cancel(actor, key, inquiry_id, data):
    def execute(user, inquiry):
        fields(data, {'reason'})
        state(inquiry, {'open'})
        inquiry.status = 'cancelled'
        save(inquiry, user)
        return audit(user, 'inquiry.cancel', inquiry, reason=text(data, 'reason'))

    return inquiry_action(actor, key, 'inquiry.cancel', inquiry_id, data, PURCHASERS, execute)


# ---- 协议价 ----


def agreement_row(row, today):
    active = row.valid_from <= today and (row.valid_to is None or row.valid_to >= today)
    return {
        'id': row.pk,
        'supplier': row.supplier_id,
        'supplier_name': row.supplier.name,
        'item': row.item_id,
        'item_code': row.item.code,
        'item_name': row.item.name,
        'specification': row.item.specification,
        'unit': row.item.unit,
        'unit_price': price_text(row.unit_price),
        'valid_from': row.valid_from.isoformat(),
        'valid_to': row.valid_to.isoformat() if row.valid_to else None,
        'note': row.note,
        'active': active,
    }


def agreements(user, params):
    require_role(user, PURCHASE_MONEY_READERS)
    today = timezone.localdate()
    query = PriceAgreement.objects.select_related('supplier', 'item').order_by(
        'item__code', 'supplier__name', '-valid_from'
    )
    if params.get('supplier'):
        query = query.filter(supplier_id=identity(params['supplier'], 'supplier'))
    if params.get('item'):
        query = query.filter(item_id=identity(params['item'], 'item'))
    if params.get('active') == 'true':
        query = query.filter(valid_from__lte=today).filter(Q(valid_to__isnull=True) | Q(valid_to__gte=today))
    if params.get('search'):
        term = params['search'].strip()
        query = query.filter(
            Q(item__code__icontains=term) | Q(item__name__icontains=term) | Q(supplier__name__icontains=term)
        )
    if kind := buy_kinds.limited(user):
        query = query.annotate(buy_kind=buy_kinds.item_kind_expression('item__')).filter(buy_kind=kind)
    return [agreement_row(row, today) for row in query[:500]]


def save_agreement(actor, key, data):
    def execute(user):
        fields(data, {'supplier', 'item', 'unit_price', 'valid_from', 'valid_to', 'note'})
        supplier = lookup(Partner, data.get('supplier'), 'supplier', is_active=True, kind__in=['supplier', 'both'])
        item = lookup(Item, data.get('item'), 'item', is_active=True)
        start = day(data, 'valid_from')
        end = day(data, 'valid_to') if data.get('valid_to') else None
        if end and end < start:
            raise ValidationError({'valid_to': '截止日期不能早于生效日期。'})
        overlap = PriceAgreement.objects.filter(supplier=supplier, item=item).filter(
            Q(valid_to__isnull=True) | Q(valid_to__gte=start)
        )
        if end:
            overlap = overlap.filter(valid_from__lte=end)
        if overlap.exists():
            raise Conflict('该供应商这个物料在此期间已有协议价，请先删除旧协议或调整有效期。')
        row = save(
            PriceAgreement(
                supplier=supplier,
                item=item,
                unit_price=purchase_price(data.get('unit_price')),
                valid_from=start,
                valid_to=end,
                note=text(data, 'note', default='', maximum=500),
            ),
            user,
        )
        audit(
            user,
            'price_agreement.create',
            row,
            supplier=supplier.pk,
            item=item.pk,
            unit_price=price_text(row.unit_price),
        )
        return {'id': row.pk}

    return perform(
        actor=actor,
        key=key,
        operation='price_agreement.create',
        payload=data,
        authorize=lambda user: require_role(user, PURCHASE_APPROVERS),
        execute=execute,
    )


def remove_agreement(actor, key, agreement_id, data):
    def execute(user):
        fields(data, {'reason'})
        row = get_object_or_404(PriceAgreement.objects.select_for_update(), pk=identity(agreement_id, 'agreement'))
        reason = text(data, 'reason')
        row.soft_delete(user)
        audit(user, 'price_agreement.remove', row, reason=reason, unit_price=price_text(row.unit_price))
        return {'id': row.pk}

    return perform(
        actor=actor,
        key=key,
        operation='price_agreement.remove',
        payload={'agreement': agreement_id, 'data': data},
        authorize=lambda user: require_role(user, PURCHASE_APPROVERS),
        execute=execute,
    )
