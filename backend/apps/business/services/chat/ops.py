"""企业微信高频业务闭环卡片：验收、结项、售后、开始任务、催货、缺料下单、取消余量、文字收货、库位调拨。

全部先以确定性规则识别（不依赖 AI 也能办理），写入前一律预演校验并出确认卡片，点击后以本人权限调用原业务服务。
"""

import re
import uuid
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.permissions import (
    MANAGERS,
    OPERATION_ROLES,
    PRODUCTION_MANAGERS,
    PURCHASERS,
    WAREHOUSE,
    has_role,
    project_allowed,
)

from ...models import Delivery, Partner, Project, PurchaseOrder, Stock, Task
from .. import buy_kinds, execution, field_notes, purchase_expedite, supply, warehouse_ops
from ..autopilot.base import reason_of
from ..common import ZERO
from ..paper_reading import _key, _remaining
from ..task_supervision import can_confirm_task
from .actions import name_of
from .items import offer, register

ASKING_QUESTION = re.compile(r'为什么|为啥|怎么|如何|能不能|可以吗|吗[?？]?$|[?？]$')

ACCEPT_RE = re.compile(r'(?:客户)?(?:终)?验收(?:通过|完成)?|通过验收')
CLOSE_RE = re.compile(r'(?:项目)?结项|关闭项目')
SERVICE_RE = re.compile(r'(?:登记|报)?售后|客户报修|设备报修|售后报修')
START_TASK_RE = re.compile(r'^开始(?P<body>.+)$|^(?P<body2>.+?)(?:开始做了|开始了|开工了?)$')
EXPEDITE_RE = re.compile(
    r'^(?:查一下|查看|查|看看)?(?:供应商)?催货(?:清单|看板|列表)?$|^(?:催一下|催催|催货)\s*(?P<sup_name>.+)$'
)
SHORTAGE_RE = re.compile(r'(?:缺料下单|缺料采购|按缺料下单|待采购缺料|查缺料下单)')
CANCEL_REM_RE = re.compile(
    r'(?:取消|作废).{0,16}(?:未收余量|余量|尾数)|(?:未收余量|余量|剩下的).{0,6}(?:不要了|取消|作废)'
)
TEXT_RECV_RE = re.compile(r'(?:收货|到货|入库|全部到齐|全收)')
TRANSFER_RE = re.compile(r'调拨|移库|挪库位|转到(?:库位)?')

KINDS = ('accept', 'close', 'service', 'starttask', 'expnote', 'buyshort', 'cancelrem', 'textrecv', 'transfer')


def _once(user, kind, *parts):
    from .talk import _once as make_key

    return make_key(user, kind, *parts)


def _match_po(user, words, statuses=('approved', 'partial')):
    text = _key(words)
    if not re.search(r'[A-Za-z0-9]{4,}', text):
        return None
    visible = [p.pk for p in field_notes.all_projects(user)]
    qs = buy_kinds.scope(user, PurchaseOrder.objects.filter(project__in=visible, status__in=statuses)).select_related(
        'project', 'supplier'
    )
    found = [
        po
        for po in qs.order_by('-pk')[:2000]
        if (len(_key(po.code)) >= 4 and _key(po.code) in text)
        or (po.original_po and len(_key(po.original_po)) >= 4 and _key(po.original_po) in text)
    ]
    return found[0] if len(found) == 1 else None


def _rehearse(fn, *args, **kwargs):
    try:
        with transaction.atomic():
            fn(*args, **kwargs)
            transaction.set_rollback(True)
    except Exception as exc:
        return reason_of(exc)
    return ''


# ---- 1. 客户终验收 ----


def _pending_accept(user, item):
    delivery = (
        Delivery.objects.select_related('project').filter(pk=item.payload['delivery'], accepted_date=None).first()
    )
    return bool(
        delivery and delivery.project.status == 'delivering' and project_allowed(user, delivery.project, MANAGERS)
    )


@register('accept', waiting=_pending_accept)
def _accept(user, item, button, words, key):
    if button == 'no':
        return '好的，暂未登记验收。'
    execution.accept(user, key, item.payload['delivery'], item.payload['data'])
    return f'已登记 {item.payload["project_label"]} 交付批次 {item.payload["delivery_code"]} 终验收（{item.payload["data"]["date"]}）。'


def request_accept(user, words):
    visible = [
        p for p in field_notes.all_projects(user) if p.status == 'delivering' and project_allowed(user, p, MANAGERS)
    ]
    if not visible:
        return '你名下没有待验收的交付中项目；验收由项目经理办理。'
    project, _, problem = field_notes._match_project(words, visible)
    if project is None:
        return f'验收{problem.replace("请选择", "请说清项目名称或编号")}。'
    unaccepted = list(project.deliveries.filter(accepted_date=None).order_by('shipped_date', 'pk'))
    if not unaccepted:
        return f'{project.code} {project.name} 没有待验收的发货批次。'
    delivery = unaccepted[0]
    today = timezone.localdate()
    day = field_notes.relative_day(words, today, future=False) or today
    data = {'date': day.isoformat(), 'reason': '企业微信登记交付验收'}
    err = _rehearse(execution.accept, user, str(uuid.uuid4()), delivery.pk, data)
    if err:
        return f'{project.code} {project.name} 还不能登记验收：{err}'
    label = f'{project.code} {project.name}'
    facts = [
        f'项目：{label}',
        f'批次：{delivery.code}（发于 {delivery.shipped_date}，{delivery.quantity} 台）',
        f'验收日期：{day}　质保期：{project.warranty_months} 个月',
        *([f'另有 {len(unaccepted) - 1} 个待验收批次，本次办理最早一批。'] if len(unaccepted) > 1 else []),
    ]
    offer(
        user,
        'accept',
        _once(user, 'accept', delivery.pk, data),
        f'确认终验收：{project.name}',
        '\n'.join(facts),
        payload={'delivery': delivery.pk, 'delivery_code': delivery.code, 'project_label': label, 'data': data},
        link=f'/projects/{project.pk}?tab=deliveries',
        again=True,
    )
    return '验收条件已核对通过，请核对卡片并点“确认”登记终验收。'


# ---- 2. 项目结项 ----


def _pending_close(user, item):
    project = Project.objects.filter(pk=item.payload['project']).first()
    if not project or not project_allowed(user, project, MANAGERS):
        return False
    expected = 'warranty' if project.requires_delivery else 'active'
    return project.status == expected


@register('close', waiting=_pending_close)
def _close(user, item, button, words, key):
    if button == 'no':
        return '好的，项目暂不结项。'
    execution.close(user, key, item.payload['project'], {'reason': item.payload['reason']})
    return f'项目 {item.payload["project_label"]} 已结项。'


def request_close(user, words):
    visible = [
        p
        for p in field_notes.all_projects(user)
        if p.status in {'active', 'warranty'} and project_allowed(user, p, MANAGERS)
    ]
    if not visible:
        return '你名下没有可结项的项目；结项由项目经理办理。'
    project, _, problem = field_notes._match_project(words, visible)
    if project is None:
        return f'结项{problem.replace("请选择", "请说清项目名称或编号")}。'
    data = {'reason': '企业微信确认项目结项'}
    err = _rehearse(execution.close, user, str(uuid.uuid4()), project.pk, data)
    if err:
        return f'{project.code} {project.name} 还不能结项：\n{err}\n[打开项目](/projects/{project.pk})'
    label = f'{project.code} {project.name}'
    offer(
        user,
        'close',
        _once(user, 'close', project.pk),
        f'确认项目结项：{project.name}',
        f'项目：{label}\n状态：{project.get_status_display()} → 已结项\n全部任务、采购、对账与银行核对已满足结项条件。',
        payload={'project': project.pk, 'project_label': label, 'reason': data['reason']},
        link=f'/projects/{project.pk}',
        again=True,
    )
    return '结项条件已全部满足，请核对卡片并点“确认”。'


# ---- 3. 售后报修登记 ----


def _pending_service(user, item):
    project = Project.objects.filter(
        pk=item.payload['project'], status__in=['delivering', 'warranty', 'closed']
    ).first()
    return bool(project and project_allowed(user, project, PRODUCTION_MANAGERS))


@register('service', waiting=_pending_service)
def _service(user, item, button, words, key):
    if button == 'no':
        return '好的，未登记售后。'
    execution.service(user, key, item.payload['project'], item.payload['data'])
    return f'已为 {item.payload["project_label"]} 登记售后任务：{item.payload["data"]["title"]}。'


def request_service(user, words):
    if not has_role(user, PRODUCTION_MANAGERS):
        return '售后报修由项目经理或生产经理登记。'
    visible = [
        p
        for p in field_notes.all_projects(user)
        if p.requires_delivery
        and p.status in {'delivering', 'warranty', 'closed'}
        and project_allowed(user, p, PRODUCTION_MANAGERS)
    ]
    if not visible:
        return '你名下没有已交付的可售后项目。'
    project, _, problem = field_notes._match_project(words, visible)
    if project is None:
        return f'登记售后{problem.replace("请选择", "请说清项目名称或编号")}。'
    delivery = project.deliveries.order_by('-shipped_date', '-pk').first()
    if not delivery:
        return f'{project.code} {project.name} 还没有发货交付记录，不能登记售后。'
    today = timezone.localdate()
    title = re.sub(r'^.*?[：:,，]\s*', '', words).strip() if re.search(r'[：:,，]', words) else words.strip()
    title = title[:120] or '客户售后报修'
    assignee = project.manager
    for member in [project.manager, *project.members.filter(is_active=True)]:
        if member and ((member.display_name and member.display_name in words) or member.username in words):
            assignee = member
            break
    data = {
        'delivery': delivery.pk,
        'date': today.isoformat(),
        'title': title,
        'description': words[:500],
        'assignee': assignee.pk,
        'due_date': (today + timezone.timedelta(days=3)).isoformat(),
        'fee': '0',
    }
    err = _rehearse(execution.service, user, str(uuid.uuid4()), project.pk, data)
    if err:
        return f'{project.code} {project.name} 暂不能直接登记免费售后：{err}\n如属过保或收费售后，请由项目经理在网页填写费用后创建。'
    label = f'{project.code} {project.name}'
    facts = [
        f'项目：{label}（批次 {delivery.code}）',
        f'问题：{title}',
        f'执行人：{name_of(assignee)}　期限：{data["due_date"]}',
        '费用：免费保内售后',
    ]
    offer(
        user,
        'service',
        _once(user, 'service', project.pk, title),
        f'登记售后：{project.name}',
        '\n'.join(facts),
        payload={'project': project.pk, 'project_label': label, 'data': data},
        link=f'/projects/{project.pk}?tab=deliveries',
        again=True,
    )
    return '请核对售后报修卡片，点“确认”立即创建并派工。'


# ---- 4. 开始任务 ----


def _pending_starttask(user, item):
    return Task.objects.filter(pk=item.payload['task'], status='open', started_date=None).exists()


@register('starttask', waiting=_pending_starttask)
def _starttask(user, item, button, words, key):
    if button == 'no':
        return '好的，未登记开始日期。'
    execution.start_task(user, key, item.payload['task'], {'started_date': item.payload['date']})
    return f'已登记任务开始：{item.payload["title"]}（{item.payload["date"]}）。'


def request_start_task(user, words):
    if not has_role(user, OPERATION_ROLES):
        return ''
    visible_projects = [p.pk for p in field_notes.all_projects(user)]
    candidates = list(
        Task.objects.filter(project__in=visible_projects, status='open', started_date=None)
        .select_related('project')
        .order_by('due_date', 'pk')[:200]
    )
    tasks = [t for t in candidates if can_confirm_task(user, t)]
    if not tasks:
        return ''
    matched = [
        t
        for t in tasks
        if _key(t.title) in _key(words)
        and (
            not any(_key(p.code) in _key(words) or _key(p.name) in _key(words) for p in {x.project for x in tasks})
            or _key(t.project.code) in _key(words)
            or _key(t.project.name) in _key(words)
        )
    ]
    if len(matched) != 1:
        return ''
    task = matched[0]
    today = timezone.localdate()
    day = field_notes.relative_day(words, today, future=False) or today
    offer(
        user,
        'starttask',
        _once(user, 'starttask', task.pk, day.isoformat()),
        f'开始任务：{task.title}',
        f'项目：{task.project.code} {task.project.name}\n开始日期：{day}',
        payload={'task': task.pk, 'title': task.title, 'date': day.isoformat()},
        link=f'/projects/{task.project_id}?tab=tasks',
        again=True,
    )
    return '请核对卡片，点“确认”记录任务开始日期。'


# ---- 5. 采购催货清单与跟进 ----


@register('expnote', asks={'ok': '请回复本次催货跟进记录（例如：供应商确认周五发货）。'})
def _expnote(user, item, button, words, key):
    if button == 'no':
        return '好的，未登记催货记录。'
    purchase_expedite.record_expedite(user, key, item.payload['purchase_id'], {'note': words[:500]})
    return f'已为采购单 {item.payload["code"]} 登记催货跟进记录。'


def expedite_summary(user, supplier_hint=''):
    if not has_role(user, PURCHASERS | MANAGERS):
        return '催货看板仅对采购员、采购经理与项目经理开放。'
    board = purchase_expedite.expedite_board(user, {'scope': '7d'})
    suppliers = board.get('suppliers') or []
    if not suppliers and not supplier_hint:
        board = purchase_expedite.expedite_board(user, {'scope': 'all'})
        suppliers = board.get('suppliers') or []
    if supplier_hint:
        hint_key = _key(supplier_hint)
        filtered = [s for s in suppliers if hint_key in _key(s['supplier_name'])]
        if not filtered:
            all_board = purchase_expedite.expedite_board(user, {'scope': 'all'})
            filtered = [s for s in (all_board.get('suppliers') or []) if hint_key in _key(s['supplier_name'])]
        suppliers = filtered
    if not suppliers:
        return f'没有找到需要催货的供应商{"（" + supplier_hint + "）" if supplier_hint else ""}，目前交期均正常。'
    if len(suppliers) == 1:
        sup = suppliers[0]
        copy_lines = [
            f'{i}. {r["purchase_code"]}｜{r["item_name"]} {r["specification"]} × {Decimal(r["open_quantity"]).normalize():f} {r["unit"]}（交期 {r["due_date"] or "待定"}）'
            for i, r in enumerate(sup['lines'][:10], 1)
        ]
        msg = (
            f'**{sup["supplier_name"]}** 待催货 {len(sup["lines"])} 行（逾期 {sup["overdue_lines"]} 行）\n'
            f'可直接复制发给供应商：\n'
            f'您好，烦请确认以下未到齐物料的发货时间：\n' + '\n'.join(copy_lines)
        )
        first = sup['lines'][0]
        offer(
            user,
            'expnote',
            _once(user, 'expnote', first['purchase'], timezone.localdate().isoformat()),
            f'登记催货记录：{sup["supplier_name"]}',
            f'采购单：{first["purchase_code"]}（共 {len(sup["lines"])} 行未到齐）\n点下方按钮可快速登记供应商回复。',
            buttons=[['ok', '登记催货记录', 1], ['no', '暂不登记', 2]],
            payload={'purchase_id': first['purchase'], 'code': first['purchase_code']},
            link='/purchases?section=expedite',
            again=True,
        )
        return msg
    s = board['summary']
    lines = [
        f'**供应商催货清单**（逾期 {s["overdue_lines"]} 行｜3天内 {s["due_3d_lines"]} 行｜共 {len(suppliers)} 家）'
    ]
    for idx, sup in enumerate(suppliers[:8], 1):
        tag = f'逾期 {sup["overdue_lines"]} 行' if sup['overdue_lines'] else f'最早交期 {sup["earliest_due_date"]}'
        lines.append(f'{idx}. **{sup["supplier_name"]}**：{len(sup["lines"])} 行未到齐（{tag}）')
    lines.append('发“催货 供应商名称”可生成单家催货话术并登记跟进。[打开催货看板](/purchases?section=expedite)')
    return '\n'.join(lines)


# ---- 6. 按项目缺料直查与一键建采购草稿 ----


@register('buyshort')
def _buyshort(user, item, button, words, key):
    if button == 'no':
        return '好的，未创建采购草稿。'
    result = purchase_expedite.batch_create(user, key, item.payload['data'])
    orders = result.get('orders') or []
    codes = '、'.join(o['code'] for o in orders)
    return f'已生成采购草稿 {codes}（供应商：{item.payload["supplier_name"]}，共 {len(item.payload["data"]["lines"])} 行），请核对或发送“待办”提交审批。'


def request_shortage_buy(user, words):
    if not has_role(user, PURCHASERS):
        return '缺料下单由采购员或采购经理办理。'
    visible = [
        p
        for p in field_notes.all_projects(user)
        if p.status in {'active', 'delivering', 'warranty'} and project_allowed(user, p, PURCHASERS)
    ]
    project, _, problem = field_notes._match_project(words, visible)
    params = {'project': str(project.pk)} if project else {}
    board = purchase_expedite.consolidated_demand(user, params)
    rows = board.get('items') or []
    if not rows:
        scope = f'{project.code} {project.name} ' if project else '当前权限范围内'
        return f'{scope}暂无待采购缺料。'
    # 若指定了项目且有唯一协议价或唯一历史供应商，按主供应商打包出确认卡片；同型号多家供应商绝不自动归为一家。
    grouped = {}
    missing_price = []
    multi_supplier_rows = []
    today = timezone.localdate()
    for row in rows:
        agrs = row.get('agreements') or []
        sup_id, sup_name, unit_price = None, '', None
        if len(agrs) == 1:
            sup_id, sup_name, unit_price = agrs[0]['supplier'], agrs[0]['supplier_name'], agrs[0]['unit_price']
        elif len(agrs) > 1 or row.get('multi_supplier'):
            multi_supplier_rows.append(row)
            continue
        elif row.get('last_supplier') and row.get('last_price'):
            partner = Partner.objects.filter(
                name=row['last_supplier'], is_active=True, kind__in=['supplier', 'both']
            ).first()
            if partner:
                sup_id, sup_name, unit_price = partner.pk, partner.name, row['last_price']
        if sup_id and unit_price:
            grouped.setdefault((sup_id, sup_name), []).append((row, unit_price))
        else:
            missing_price.append(row)
    summary_lines = [
        f'**{project.code + " " + project.name if project else "全部项目"}待采购缺料**（共 {len(rows)} 种物料）'
    ]
    for row in rows[:8]:
        if row.get('multi_supplier'):
            price_note = '｜多家历史供应商（需人工选定）'
        elif row.get('last_price'):
            price_note = f'｜参考价 {row["last_price"]}'
        else:
            price_note = '｜暂无参考价'
        summary_lines.append(
            f'• {row["item_code"]} {row["item_name"]} 缺 {Decimal(row["total_shortage"]).normalize():f} {row["unit"]}{price_note}'
        )
    if grouped:
        (sup_id, sup_name), picked = sorted(grouped.items(), key=lambda kv: -len(kv[1]))[0]
        due = (today + timezone.timedelta(days=7)).isoformat()
        payload_lines = []
        card_lines = [f'供应商：{sup_name}（默认交期 {due}）']
        est_total = ZERO
        for row, price in picked[:15]:
            for alloc in row['allocations']:
                qty = Decimal(alloc['shortage'])
                if qty <= ZERO:
                    continue
                payload_lines.append(
                    {
                        'project': alloc['project'],
                        'item': row['item'],
                        'bom_line': alloc['bom_line'],
                        'quantity': str(qty),
                        'unit_price': str(price),
                    }
                )
                est_total += qty * Decimal(price)
            card_lines.append(
                f'• {row["item_name"]} × {Decimal(row["total_shortage"]).normalize():f} {row["unit"]}，单价 {price}'
            )
        if payload_lines:
            card_lines.append(f'预计金额：¥ {est_total:.2f}')
            if multi_supplier_rows:
                card_lines.append(
                    f'另有 {len(multi_supplier_rows)} 种同型号存在多家供应商（不自动合单），请到网页端分别选定供应商下单。'
                )
            if missing_price:
                card_lines.append(f'另有 {len(missing_price)} 种缺料尚无协议价/历史价，请到网页补全供应商后下单。')
            data = {
                'supplier': sup_id,
                'consolidate': False,
                'due_date': due,
                'note': '企业微信按缺料一键建草稿',
                'lines': payload_lines,
            }
            offer(
                user,
                'buyshort',
                _once(user, 'buyshort', sup_id, len(payload_lines)),
                f'按缺料建采购草稿：{sup_name}',
                '\n'.join(card_lines),
                buttons=[['ok', '生成采购草稿', 1], ['no', '先不建', 2]],
                payload={'supplier_name': sup_name, 'data': data},
                link='/purchases?section=consolidate',
                again=True,
            )
            summary_lines.append('已按唯一协议价/历史供应商整理采购草稿卡片，核对后点“生成采购草稿”。')
    elif multi_supplier_rows:
        summary_lines.append(
            f'上述 {len(multi_supplier_rows)} 种物料存在多家历史供应商，同型号不同供应商不能自动合单，请到[缺料采购页](/purchases?section=consolidate)分别选定供应商下单。'
        )
    else:
        summary_lines.append(
            '上述物料暂无协议价或历史供应商，请到[缺料采购页](/purchases?section=consolidate)选供应商下单。'
        )
    return '\n'.join(summary_lines)


# ---- 7. 取消采购未收余量 ----


def _pending_cancelrem(user, item):
    po = (
        PurchaseOrder.objects.select_related('project')
        .filter(pk=item.payload['id'], status__in=['draft', 'submitted', 'approved', 'partial'])
        .first()
    )
    return bool(po and project_allowed(user, po.project, PURCHASERS))


@register('cancelrem', waiting=_pending_cancelrem, asks={'ok': '请回复取消未收余量的原因。'})
def _cancelrem(user, item, button, words, key):
    if button == 'no':
        return '好的，未取消余量。'
    supply.cancel_remainder(user, key, item.payload['id'], {'reason': words[:300]})
    return f'已取消采购单 {item.payload["code"]} 的全部未收余量。'


def request_cancel_remainder(user, words):
    if not has_role(user, PURCHASERS):
        return '取消采购未收余量由采购员或采购经理办理。'
    po = _match_po(user, words, statuses=('draft', 'submitted', 'approved', 'partial'))
    if not po:
        return '请写清要取消未收余量的采购单号（例如“取消 PO2026001 未收余量”）。'
    lines = list(po.lines.select_related('item').order_by('pk'))
    if any(line.pending_quantity > ZERO for line in lines):
        return f'采购单 {po.original_po or po.code} 还有隔离待检品，请仓库先处理隔离品后再取消余量。'
    rem_lines = [(line, _remaining(line)) for line in lines if _remaining(line) > ZERO]
    if not rem_lines and po.status in {'approved', 'partial'}:
        return f'采购单 {po.original_po or po.code} 没有未收余量。'
    code = po.original_po or po.code
    facts = [
        f'采购单：{code}（{po.supplier.name}）',
        f'项目：{po.project.code} {po.project.name}',
        *(f'• {line.item.name} 未收余量 {qty.normalize():f} {line.item.unit}' for line, qty in rem_lines[:8]),
        '确认后将取消全部未收余量并按规定冲减对应应付金额。',
    ]
    offer(
        user,
        'cancelrem',
        _once(user, 'cancelrem', po.pk, po.updated_at.isoformat()),
        f'取消未收余量：{code}',
        '\n'.join(facts),
        buttons=[['ok', '确认取消余量', 1], ['no', '先不取消', 2]],
        payload={'id': po.pk, 'code': code},
        link=f'/purchases/{po.pk}',
        again=True,
    )
    return '请核对下方卡片，点“确认取消余量”并回复取消原因。'


# ---- 8. 仓库文字/语音直接收货 ----


def _pending_textrecv(user, item):
    if not has_role(user, WAREHOUSE):
        return False
    po = PurchaseOrder.objects.filter(pk=item.payload['id'], status__in=['approved', 'partial']).first()
    return bool(po and po.updated_at.isoformat() == item.payload['at'])


@register('textrecv', waiting=_pending_textrecv)
def _textrecv(user, item, button, words, key):
    if button == 'no':
        return '好的，未登记收货。'
    supply.receive(user, key, item.payload['id'], item.payload['data'])
    return f'已登记采购单 {item.payload["code"]} 收货入库至 {item.payload["data"]["location"]}。'


def request_text_receive(user, words):
    if not has_role(user, WAREHOUSE):
        return ''
    po = _match_po(user, words, statuses=('approved', 'partial'))
    if not po:
        return ''
    lines = [
        (line, _remaining(line)) for line in po.lines.select_related('item').order_by('pk') if _remaining(line) > ZERO
    ]
    if not lines:
        return f'采购单 {po.original_po or po.code} 已经全部收齐。'
    loc_match = re.search(r'(?:放到?|入到?|入库到?|库位)\s*([A-Za-z0-9\u4e00-\u9fa5_-]{1,20})', words)
    location = loc_match[1] if loc_match else ''
    if not location:
        existing = Stock.objects.filter(item_id__in=[l.item_id for l, _ in lines]).order_by('-quantity', 'pk').first()
        location = existing.location if existing else '主仓'
    known_loc = Stock.objects.filter(location=location).exists()
    all_flag = bool(re.search(r'全部|全收|都到了|到齐', words))
    qty_match = re.search(r'(?:收货?|到货?|入库)\s*(\d+(?:\.\d+)?)\s*(?:个|件|台|套|根|米|支)?', words)
    selected = []
    if all_flag or (len(lines) == 1 and not qty_match):
        selected = [(line, qty) for line, qty in lines]
    elif len(lines) == 1 and qty_match:
        q = Decimal(qty_match[1])
        selected = [(lines[0][0], q)]
    else:
        matched_lines = [
            (line, qty)
            for line, qty in lines
            if _key(line.item.name) in _key(words) or _key(line.item.code) in _key(words)
        ]
        if len(matched_lines) == 1:
            q = Decimal(qty_match[1]) if qty_match else matched_lines[0][1]
            selected = [(matched_lines[0][0], q)]
        else:
            opts = '\n'.join(f'• {l.item.name} 待收 {q.normalize():f} {l.item.unit}' for l, q in lines[:8])
            return (
                f'采购单 {po.original_po or po.code} 有多行待收货，请说明“全部到齐放主仓”或指明物料名称与数量：\n{opts}'
            )
    data = {
        'location': location,
        'new_location': not known_loc,
        'lines': [{'line': line.pk, 'quantity': str(qty)} for line, qty in selected],
        'reason': '企业微信文字登记收货',
    }
    err = _rehearse(supply.receive, user, str(uuid.uuid4()), po.pk, data)
    if err:
        return f'采购单 {po.original_po or po.code} 暂不能收货：{err}'
    code = po.original_po or po.code
    facts = [
        f'采购单：{code}（{po.supplier.name}）',
        f'项目：{po.project.code} {po.project.name}',
        f'入库库位：{location}' + ('（新库位）' if not known_loc else ''),
        *(f'• {line.item.name} × {qty.normalize():f} {line.item.unit}' for line, qty in selected[:10]),
    ]
    offer(
        user,
        'textrecv',
        _once(user, 'textrecv', po.pk, po.updated_at.isoformat(), data),
        f'确认收货：{code}',
        '\n'.join(facts),
        payload={'id': po.pk, 'code': code, 'at': po.updated_at.isoformat(), 'data': data},
        link='/inventory?section=receipts&project=all',
        again=True,
    )
    return '收货信息已核对，请点卡片“确认”完成入库。'


# ---- 9. 仓库库位调拨 ----


def _pending_transfer(user, item):
    if not has_role(user, WAREHOUSE):
        return False
    stock = Stock.objects.filter(pk=item.payload['data']['stock']).first()
    return bool(stock and stock.quantity >= Decimal(item.payload['data']['quantity']))


@register('transfer', waiting=_pending_transfer)
def _transfer(user, item, button, words, key):
    if button == 'no':
        return '好的，未执行库位调拨。'
    warehouse_ops.transfer(user, key, item.payload['data'])
    return (
        f'已完成库位调拨：{item.payload["item_name"]} × {item.payload["data"]["quantity"]}，'
        f'{item.payload["from_loc"]} → {item.payload["data"]["target_location"]}。'
    )


def request_transfer(user, words):
    if not has_role(user, WAREHOUSE):
        return '库位调拨由仓管办理。'
    m = re.search(
        r'(?:把|将|从)?\s*(?P<src>[A-Za-z0-9\u4e00-\u9fa5_-]{1,20})\s*(?:的|库位的|仓的)?\s*'
        r'(?P<qty>\d+(?:\.\d+)?)\s*(?:个|件|台|套|根|米|支)?\s*(?P<item>[^\s，,。]{1,30}?)\s*'
        r'(?:调拨到|移库到|转到|挪到|调到)\s*(?P<dst>[A-Za-z0-9\u4e00-\u9fa5_-]{1,20})',
        words,
    )
    if not m:
        return '请按格式说明库位调拨，例如：“把 主仓 的 5 个 气缸 调拨到 A-01”。'
    src_loc, qty_str, item_hint, dst_loc = m['src'], m['qty'], m['item'], m['dst']
    stocks = list(
        Stock.objects.select_related('item')
        .filter(location__iexact=src_loc, quantity__gt=ZERO)
        .order_by('-quantity')[:100]
    )
    matched = [s for s in stocks if _key(item_hint) in _key(s.item.name) or _key(item_hint) in _key(s.item.code)]
    if not matched:
        return f'在库位「{src_loc}」没有找到有库存的「{item_hint}」。'
    if len(matched) > 1:
        names = '、'.join(f'{s.item.code} {s.item.name}' for s in matched[:5])
        return f'库位「{src_loc}」有多个匹配物料，请写更准确的编码或名称：{names}'
    stock = matched[0]
    qty = Decimal(qty_str)
    known_dst = Stock.objects.filter(location=dst_loc).exists()
    data = {
        'stock': stock.pk,
        'quantity': str(qty),
        'target_location': dst_loc,
        'new_location': not known_dst,
        'reason': '企业微信库位调拨',
    }
    err = _rehearse(warehouse_ops.transfer, user, str(uuid.uuid4()), data)
    if err:
        return f'暂不能执行库位调拨：{err}'
    facts = [
        f'物料：{stock.item.code} {stock.item.name}',
        f'调拨路径：{stock.location} → {dst_loc}' + ('（新库位）' if not known_dst else ''),
        f'调拨数量：{qty.normalize():f} {stock.item.unit}（源库位当前 {stock.quantity.normalize():f}）',
    ]
    offer(
        user,
        'transfer',
        _once(user, 'transfer', stock.pk, dst_loc, str(qty)),
        f'确认库位调拨：{stock.item.name}',
        '\n'.join(facts),
        payload={'item_name': stock.item.name, 'from_loc': stock.location, 'data': data},
        link='/inventory?section=stocktake',
        again=True,
    )
    return '请核对库位调拨卡片，点“确认”立即生效。'


def spoken(user, words):
    """确定性高频业务指令入口；问句和撤销词不拦截，避免误触发写操作。"""
    cleaned = words.strip('。.!！~ \t\r\n')
    if not cleaned or len(cleaned) > 160 or ASKING_QUESTION.search(cleaned):
        return ''
    if re.search(r'撤销|反审|登错了|填错了|请假|出差|外出|加班|小时|工时', cleaned):
        return ''
    if m := EXPEDITE_RE.fullmatch(cleaned):
        return expedite_summary(user, (m.groupdict().get('sup_name') or '').strip())
    if SHORTAGE_RE.search(cleaned):
        return request_shortage_buy(user, cleaned)
    if CANCEL_REM_RE.search(cleaned):
        return request_cancel_remainder(user, cleaned)
    if TRANSFER_RE.search(cleaned):
        return request_transfer(user, cleaned)
    if CLOSE_RE.search(cleaned):
        return request_close(user, cleaned)
    if ACCEPT_RE.search(cleaned):
        return request_accept(user, cleaned)
    if SERVICE_RE.search(cleaned):
        return request_service(user, cleaned)
    if TEXT_RECV_RE.search(cleaned) and not re.search(r'退料|退货|领料', cleaned):
        res = request_text_receive(user, cleaned)
        if res:
            return res
    if START_TASK_RE.fullmatch(cleaned):
        res = request_start_task(user, cleaned)
        if res:
            return res
    return ''
