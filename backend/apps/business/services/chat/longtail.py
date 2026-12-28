"""企业微信第三期长尾业务全闭环：物料维护、往来单位资料、BOM 单行增改、任务改期/换人、
采购改价/补说明、仓库提交反审申请、采购提交修改申请、重新打开项目。

所有写操作支持缺项多轮槽位追问（slots.ask）与确认卡片（支持口语微调修正），
严格守住资金与法务红线：禁止通过往来单位编辑修改供应商银行收款账号。
"""

import re
import uuid

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.core.permissions import (
    BOM_WRITERS,
    ITEM_WRITERS,
    MANAGERS,
    PARTNER_WRITERS,
    PURCHASERS,
    WAREHOUSE,
    has_role,
    partners_for,
    project_allowed,
    task_management_roles,
)

from ...models import BOMLine, Item, Partner, Project, PurchaseOrder, Task
from .. import (
    bom,
    buy_kinds,
    corrections,
    execution,
    field_notes,
    masterdata,
    purchase_amend,
    purchase_changes,
    purchase_reversals,
    unapprove,
)
from ..autopilot.base import reason_of
from ..paper_reading import _key
from . import slots
from .actions import name_of
from .items import offer, register

ASKING = re.compile(r'为什么|为啥|怎么|如何|能不能|可以吗|吗[?？]?$|[?？]$')

NEW_ITEM_RE = re.compile(r'^(?:新增物料|新建物料|建物料|添加物料)\s*[:：=]?\s*(?P<body>.+)$')
EDIT_ITEM_RE = re.compile(r'^(?:把|将)?\s*物料\s*(?P<code>[A-Za-z0-9_-]{2,30})\s*(?:的)?\s*(?P<rest>.+)$')
EDIT_PARTNER_RE = re.compile(
    r'^(?:把|将)?\s*(?P<name>[^\s，,。]{2,30}?)\s*(?:的)?\s*(?P<field>联系人|电话|手机|邮箱|地址|账期)\s*(?:改成|改为|换成|设为)\s*(?P<val>.+)$'
)
BOM_EDIT_RE = re.compile(
    r'(?:给|把|将)?.*?\bbom\b.*?(?:加|新增|添加|改成|改为|调整为|数量)|\bbom\b.{0,12}(?:加料|改数量|改料)', re.I
)
TASK_RESCHED_RE = re.compile(r'(?:把|将)?.*?任务.{0,12}(?:改到|推迟到|延期到|调整到)\s*(?P<when>.+)$')
TASK_ASSIGN_RE = re.compile(r'(?:把|将)?.*?任务.{0,10}(?:转给|交给|换给|分配给|指派给|执行人改成)\s*(?P<who>.+)$')
PO_AMEND_RE = re.compile(r'(?:单价|价格).{0,6}(?:改成|改为|调到|调整为|变更为)\s*(?P<price>\d+(?:\.\d{1,4})?)')
PO_NOTE_RE = re.compile(r'(?:补充说明|备注)(?:改成|改为|写|加上|补充)?\s*[:：=]?\s*(?P<note>.+)$')
REQ_REV_RE = re.compile(r'申请(?:反审入库|冲回入库|整单反审|采购反审)')
REQ_CHG_RE = re.compile(r'申请修改(?:采购单?)?|采购单?申请修改')
REOPEN_PROJ_RE = re.compile(r'^(?:重新打开|重开)\s*(?P<body>.+?)(?:项目)?$')

PAYMENT_TERMS = {
    '现付': ('cash', 0),
    '货到付款': ('cash', 0),
    '月结30天': ('monthly_30', 30),
    '月结60天': ('monthly_60', 60),
    '月结90天': ('monthly_90', 90),
    '月结120天': ('monthly_120', 120),
}


def _once(user, kind, *parts):
    from .talk import _once as make_key

    return make_key(user, kind, *parts)


def _rehearse(fn, *args, **kwargs):
    try:
        with transaction.atomic():
            fn(*args, **kwargs)
            transaction.set_rollback(True)
    except Exception as exc:
        return reason_of(exc)
    return ''


def _match_po(user, words, statuses=('submitted', 'approved', 'partial', 'received')):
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


# ---- 1. 新增物料（支持多轮槽位补全规格） ----


@register('newitem', waiting=lambda u, i: has_role(u, ITEM_WRITERS))
def _newitem(user, item, button, words, key):
    if button == 'no':
        return '好的，未新增物料。'
    result = masterdata.masterdata(user, key, Item, item.payload['data'])
    obj = Item.objects.filter(pk=result['id']).first()
    return f'已新增物料 **{obj.code}** {obj.name}（{obj.specification or "无规格"}，单位：{obj.unit}）。'


@slots.register_slot('newitem')
def _build_newitem(user, collected):
    if not has_role(user, ITEM_WRITERS):
        return '新增物料由工程、采购、仓库或管理员办理。'
    name = (collected.get('name') or '').strip()
    if len(name) < 2:
        return slots.ask(user, 'newitem', collected, 'name', '请回复新物料名称（例如：SMC 气缸）。', title='新增物料')
    spec = (collected.get('specification') or '').strip()
    if not spec:
        return slots.ask(
            user,
            'newitem',
            collected,
            'specification',
            f'物料「{name}」的规格型号是什么？（无规格请回复“无”）',
            title=f'新增物料：{name}',
        )
    if spec in {'无', '没有', '-'}:
        spec = ''
    data = {
        'name': name[:150],
        'specification': spec[:500],
        'brand': (collected.get('brand') or '')[:80],
        'unit': (collected.get('unit') or '件')[:20],
        'product_category': collected.get('product_category') or '21',
        'part_type': collected.get('part_type') or 'standard',
    }
    if not spec and data['product_category'] == '21':
        data['product_category'] = '29'
    err = _rehearse(masterdata.masterdata, user, str(uuid.uuid4()), Item, data)
    if err:
        return f'暂不能新增物料「{name}」：{err}'
    facts = [
        f'名称：{data["name"]}',
        f'规格：{data["specification"] or "无"}　品牌：{data["brand"] or "未填"}',
        f'单位：{data["unit"]}　属性：标准件',
    ]
    offer(
        user,
        'newitem',
        _once(user, 'newitem', data['name'], data['specification']),
        f'确认新增物料：{data["name"]}',
        '\n'.join(facts),
        payload={'data': data},
        link='/masterdata?section=items',
        again=True,
    )
    return '物料信息已整理，请核对卡片并点“确认”建档。'


def request_new_item(user, body):
    spec_m = re.search(r'(?:规格|型号)\s*[:：=]?\s*([^\s，,。]+)', body)
    brand_m = re.search(r'(?:品牌)\s*[:：=]?\s*([^\s，,。]+)', body)
    unit_m = re.search(r'(?:单位)\s*[:：=]?\s*([^\s，,。]+)', body)
    rest = re.sub(r'(?:规格|型号|品牌|单位)\s*[:：=]?\s*[^\s，,。]+', '', body).strip(' ：:，,')
    parts = [p for p in re.split(r'[\s，,]+', rest) if p]
    collected = {
        'name': parts[0] if parts else '',
        'specification': spec_m[1] if spec_m else (' '.join(parts[1:]) if len(parts) > 1 else ''),
        'brand': brand_m[1] if brand_m else '',
        'unit': unit_m[1] if unit_m else '件',
    }
    return _build_newitem(user, collected)


# ---- 2. 修改物料安全库存 / 规格 / 交期 ----


@register('edititem', waiting=lambda u, i: has_role(u, ITEM_WRITERS))
def _edititem(user, item, button, words, key):
    if button == 'no':
        return '好的，未修改物料。'
    masterdata.masterdata(user, key, Item, item.payload['data'], object_id=item.payload['id'])
    return f'已更新物料 **{item.payload["code"]}** {item.payload["name"]}。'


def request_edit_item(user, code, rest):
    if not has_role(user, ITEM_WRITERS):
        return '修改物料资料由工程、采购、仓库或管理员办理。'
    obj = Item.objects.filter(code__iexact=code).first()
    if not obj:
        return f'没有找到编码为「{code}」的物料。'
    data = {}
    if m := re.search(r'安全库存.{0,4}?(\d+(?:\.\d{1,3})?)', rest):
        data['safety_stock'] = m[1]
    elif m := re.search(r'采购周期.{0,4}?(\d+)', rest):
        data['lead_days'] = int(m[1])
    elif m := re.search(r'(?:规格|型号).{0,4}?(?:改成|改为|换成|为)\s*(.+)$', rest):
        data['specification'] = m[1].strip()[:500]
    elif m := re.search(r'品牌.{0,4}?(?:改成|改为|换成|为)\s*(.+)$', rest):
        data['brand'] = m[1].strip()[:80]
    else:
        return '可修改安全库存、采购周期、规格或品牌，例如“把物料 M001 安全库存改成 10”。'
    err = _rehearse(masterdata.masterdata, user, str(uuid.uuid4()), Item, data, object_id=obj.pk)
    if err:
        return f'暂不能修改物料 {obj.code}：{err}'
    summary = '，'.join(f'{k}={v}' for k, v in data.items())
    offer(
        user,
        'edititem',
        _once(user, 'edititem', obj.pk, data),
        f'修改物料：{obj.code}',
        f'物料：{obj.code} {obj.name}\n变更内容：{summary}',
        payload={'id': obj.pk, 'code': obj.code, 'name': obj.name, 'data': data},
        link='/masterdata?section=items',
        again=True,
    )
    return '请核对卡片并点“确认”保存物料修改。'


# ---- 3. 修改往来单位资料（严禁改收款银行账号） ----


@register('editpartner', waiting=lambda u, i: has_role(u, PARTNER_WRITERS))
def _editpartner(user, item, button, words, key):
    if button == 'no':
        return '好的，未修改往来单位资料。'
    masterdata.masterdata(user, key, Partner, item.payload['data'], object_id=item.payload['id'])
    return f'已更新往来单位 **{item.payload["name"]}** 的资料。'


def request_edit_partner(user, name_hint, field_word, value):
    if not has_role(user, PARTNER_WRITERS):
        return '修改客户或供应商资料需要对应往来单位维护权限。'
    if re.search(r'银行|账号|开户行|税号', field_word + value):
        return '按资金安全规定，修改往来单位收款账号请在网页端登记，并由另一位财务在企微完成电话核实。'
    rows = list(
        partners_for(user, Partner.objects.filter(is_active=True, name__icontains=name_hint)).order_by('name')[:6]
    )
    if len(rows) != 1:
        return f'在你的权限范围内未唯一匹配到往来单位「{name_hint}」，请写完整名称。'
    partner = rows[0]
    val = value.strip()
    data = {}
    if field_word == '联系人':
        phone = re.search(r'(1\d{10}|0\d{2,3}-?\d{7,8})', val)
        if phone:
            data['phone'] = phone[1]
            val = val.replace(phone[1], '').strip(' ：:，,')
        if val:
            data['contact'] = val[:80]
    elif field_word in {'电话', '手机'}:
        data['phone'] = val[:50]
    elif field_word == '邮箱':
        data['email'] = val[:150]
    elif field_word == '地址':
        data['address'] = val[:250]
    elif field_word == '账期':
        matched = PAYMENT_TERMS.get(val.replace(' ', ''))
        if not matched:
            return '支持的账期：现付、月结30天、月结60天、月结90天、月结120天。'
        data['payment_term'], data['payment_days'] = matched
    err = _rehearse(masterdata.masterdata, user, str(uuid.uuid4()), Partner, data, object_id=partner.pk)
    if err:
        return f'暂不能修改「{partner.name}」：{err}'
    offer(
        user,
        'editpartner',
        _once(user, 'editpartner', partner.pk, data),
        f'修改往来单位：{partner.name}',
        f'单位：{partner.name}（{partner.code}）\n修改：{field_word} → {value.strip()}',
        payload={'id': partner.pk, 'name': partner.name, 'data': data},
        link='/masterdata?section=partners',
        again=True,
    )
    return '请核对卡片并点“确认”保存资料。'


# ---- 4. BOM 单行新增 / 改数量（支持多轮槽位 + 卡片改数量） ----


def _pending_bomrevise(user, item):
    project = Project.objects.filter(pk=item.payload['project']).first()
    return bool(
        project
        and project_allowed(user, project, BOM_WRITERS)
        and bom.revision(project) == item.payload['data']['expected_revision']
    )


@register('bomrevise', waiting=_pending_bomrevise)
def _bomrevise(user, item, button, words, key):
    if button == 'no':
        return '好的，未修改 BOM。'
    bom.revise_bom(user, key, item.payload['project'], item.payload['data'])
    return f'已更新 {item.payload["project_label"]} BOM：{item.payload["item_name"]} × {item.payload["qty"]}。'


@slots.register_slot('bomrevise')
def _build_bomrevise(user, collected):
    if not has_role(user, BOM_WRITERS):
        return '维护项目 BOM 由工程设计、项目经理或管理员办理。'
    visible = [p for p in field_notes.all_projects(user) if project_allowed(user, p, BOM_WRITERS)]
    project = Project.objects.filter(pk=collected['project']).first() if collected.get('project') else None
    if project is None and collected.get('project_hint'):
        project, _, _ = field_notes._match_project(collected['project_hint'], visible)
    if project is None:
        return slots.ask(
            user, 'bomrevise', collected, 'project_hint', '请回复要修改 BOM 的项目编号或名称。', title='维护 BOM'
        )
    collected['project'] = project.pk

    item_obj = Item.objects.filter(pk=collected['item']).first() if collected.get('item') else None
    if item_obj is None and collected.get('item_hint'):
        hint = collected['item_hint'].strip()
        cand = list(Item.objects.filter(is_active=True).order_by('code')[:500])
        hits = [i for i in cand if _key(hint) in _key(i.code) or _key(hint) in _key(i.name)]
        if len(hits) == 1:
            item_obj = hits[0]
        elif len(hits) > 1:
            exact = [i for i in hits if _key(hint) in {_key(i.code), _key(i.name)}]
            if len(exact) == 1:
                item_obj = exact[0]
    if item_obj is None:
        return slots.ask(
            user,
            'bomrevise',
            collected,
            'item_hint',
            f'请回复要在 {project.code} {project.name} BOM 里维护的物料编码或名称。',
            title='维护 BOM',
        )
    collected['item'] = item_obj.pk

    qty_val = slots._parse_decimal(str(collected.get('quantity') or ''))
    if not qty_val:
        return slots.ask(
            user,
            'bomrevise',
            collected,
            'quantity',
            f'请回复 {item_obj.code} {item_obj.name} 在 BOM 中的目标数量（例如：6）。',
            title=f'维护 BOM：{item_obj.name}',
        )

    existing = BOMLine.objects.filter(project=project, item=item_obj).order_by('pk').first()
    line_row = {
        'item': item_obj.pk,
        'quantity': str(qty_val.normalize()),
        'change_note': '企业微信维护 BOM',
        'required_date': (
            existing.required_date.isoformat()
            if existing and existing.required_date
            else (timezone.localdate() + timezone.timedelta(days=7)).isoformat()
        ),
        **({'id': existing.pk, 'assembly_unit': existing.assembly_unit} if existing else {'assembly_unit': ''}),
    }
    data = {'expected_revision': bom.revision(project), 'lines': [line_row]}
    err = _rehearse(bom.revise_bom, user, str(uuid.uuid4()), project.pk, data)
    if err:
        return f'暂不能更新 BOM：{err}'
    label = f'{project.code} {project.name}'
    item_label = f'{item_obj.code} {item_obj.name} {item_obj.specification}'.strip()
    action_text = (
        f'修改数量（原 {existing.quantity.normalize():f} → {qty_val.normalize():f}）'
        if existing
        else f'新增行 × {qty_val.normalize():f}'
    )
    offer(
        user,
        'bomrevise',
        _once(user, 'bomrevise', project.pk, item_obj.pk, str(qty_val.normalize())),
        f'BOM 变更：{item_obj.name} × {qty_val.normalize():f}',
        f'项目：{label}\n物料：{item_label}\n操作：{action_text}\n如需微调可直接回复“数量改成 X”。',
        payload={
            'project': project.pk,
            'project_label': label,
            'item_name': item_obj.name,
            'item_label': item_label,
            'qty': str(qty_val.normalize()),
            'data': data,
        },
        link=f'/projects/{project.pk}?tab=bom',
        again=True,
    )
    return 'BOM 变更已核对，请点卡片“确认”（或回复“数量改成 X”微调）。'


def request_bom_revise(user, words):
    visible = [p for p in field_notes.all_projects(user) if project_allowed(user, p, BOM_WRITERS)]
    project, _, _ = field_notes._match_project(words, visible)
    qty_m = re.search(r'(?:改成|改为|调整为|加|新增|添加)\s*(\d+(?:\.\d{1,3})?)', words)
    cand = list(Item.objects.filter(is_active=True).order_by('-pk')[:500])
    item_obj = next(
        (i for i in cand if (len(_key(i.code)) >= 3 and _key(i.code) in _key(words)) or _key(i.name) in _key(words)),
        None,
    )
    collected = {
        'project': project.pk if project else None,
        'item': item_obj.pk if item_obj else None,
        'quantity': qty_m[1] if qty_m else '',
    }
    return _build_bomrevise(user, collected)


# ---- 5. 任务改期 / 换执行人 ----


@register('taskresched', waiting=lambda u, i: Task.objects.filter(pk=i.payload['task'], status='open').exists())
def _taskresched(user, item, button, words, key):
    if button == 'no':
        return '好的，未调整任务日期。'
    execution.reschedule_task(user, key, item.payload['task'], item.payload['data'])
    return f'已将任务「{item.payload["title"]}」计划日期调整至 {item.payload["data"]["due_date"]}。'


def request_task_reschedule(user, words, when_text):
    visible = [p.pk for p in field_notes.all_projects(user)]
    tasks = list(
        Task.objects.filter(project__in=visible, status='open')
        .select_related('project')
        .order_by('due_date', 'pk')[:200]
    )
    matched = [
        t
        for t in tasks
        if _key(t.title) in _key(words) and project_allowed(user, t.project, task_management_roles(t.kind))
    ]
    if len(matched) != 1:
        return '请写清要改期的任务名称（及所属项目），且需具备对应专业主管或项目经理权限。'
    task = matched[0]
    today = timezone.localdate()
    new_day = field_notes.relative_day(when_text, today, future=True)
    if not new_day:
        return f'没有认出「{task.title}」的新日期，请写明具体日期（如 2027-01-15 或下周三）。'
    reason_m = re.search(r'[，,；;]\s*(.+)$', when_text)
    reason = reason_m[1].strip()[:300] if reason_m else '企业微信调整任务计划日期'
    data = {'due_date': new_day.isoformat(), 'reason': reason}
    err = _rehearse(execution.reschedule_task, user, str(uuid.uuid4()), task.pk, data)
    if err:
        return f'暂不能调整任务日期：{err}'
    label = f'{task.project.code} {task.project.name}'
    offer(
        user,
        'taskresched',
        _once(user, 'taskresched', task.pk, new_day.isoformat()),
        f'调整任务日期：{task.title}',
        f'项目：{label}\n任务：{task.title}\n原日期：{task.due_date or "未定"} → 新日期：{new_day}\n原因：{reason}',
        payload={'task': task.pk, 'title': task.title, 'project_label': label, 'data': data},
        link=f'/projects/{task.project_id}?tab=tasks',
        again=True,
    )
    return '请核对任务改期卡片并点“确认”（可回复“日期改成 YYYY-MM-DD”微调）。'


@register('taskassign', waiting=lambda u, i: Task.objects.filter(pk=i.payload['task'], status='open').exists())
def _taskassign(user, item, button, words, key):
    if button == 'no':
        return '好的，未更换执行人。'
    corrections.change_task(user, key, item.payload['task'], item.payload['data'], 'assign')
    return f'已将任务「{item.payload["title"]}」转交给 {item.payload["who_name"]}。'


def request_task_reassign(user, words, who_text):
    visible = [p.pk for p in field_notes.all_projects(user)]
    tasks = list(
        Task.objects.filter(project__in=visible, status='open')
        .select_related('project')
        .order_by('due_date', 'pk')[:200]
    )
    matched = [
        t
        for t in tasks
        if _key(t.title) in _key(words) and project_allowed(user, t.project, task_management_roles(t.kind))
    ]
    if len(matched) != 1:
        return '请写清要换人的任务名称（及所属项目），且需具备对应任务管理权限。'
    task = matched[0]
    who_clean = re.split(r'[，,；;。]', who_text)[0].strip()
    people = list(get_user_model().objects.filter(is_active=True))
    target = next(
        (
            p
            for p in people
            if who_clean
            and (
                who_clean == p.display_name
                or who_clean == p.username
                or (p.display_name and who_clean in p.display_name)
            )
        ),
        None,
    )
    if not target:
        return f'没有找到在职员工「{who_clean}」。'
    data = {'assignee': target.pk, 'reason': '企业微信更换任务执行人'}
    err = _rehearse(corrections.change_task, user, str(uuid.uuid4()), task.pk, data, 'assign')
    if err:
        return f'暂不能转交任务：{err}'
    offer(
        user,
        'taskassign',
        _once(user, 'taskassign', task.pk, target.pk),
        f'任务换人：{task.title}',
        f'项目：{task.project.code} {task.project.name}\n任务：{task.title}\n新执行人：{name_of(target)}',
        payload={'task': task.pk, 'title': task.title, 'who_name': name_of(target), 'data': data},
        link=f'/projects/{task.project_id}?tab=tasks',
        again=True,
    )
    return '请核对任务转交卡片并点“确认”。'


# ---- 6. 采购单批准后变更单价 / 补充说明 ----


@register(
    'poamend',
    waiting=lambda u, i: PurchaseOrder.objects.filter(
        pk=i.payload['purchase'], updated_at=i.payload['data']['expected_updated_at']
    ).exists(),
)
def _poamend(user, item, button, words, key):
    if button == 'no':
        return '好的，未变更采购单价。'
    purchase_amend.amend(user, key, item.payload['purchase'], item.payload['data'])
    return f'已更新采购单 {item.payload["code"]}「{item.payload["item_name"]}」单价为 {item.payload["data"]["lines"][0]["unit_price"]} 元。'


def request_po_amend(user, words, price_str):
    po = _match_po(user, words, statuses=('approved', 'partial', 'received'))
    if not po:
        return '请写明要改单价的采购单号（例如“PO2026001 的气缸单价改成 85，供应商降价”）。'
    lines = list(po.lines.select_related('item').order_by('pk'))
    if len(lines) == 1:
        line = lines[0]
    else:
        hits = [l for l in lines if _key(l.item.name) in _key(words) or _key(l.item.code) in _key(words)]
        if len(hits) != 1:
            return f'采购单 {po.original_po or po.code} 有多行，请写明要改价的物料名称。'
        line = hits[0]
    reason_m = re.search(r'[，,；;]\s*(.+)$', words)
    reason = reason_m[1].strip()[:300] if reason_m else '企业微信调整采购单价'
    data = {
        'expected_updated_at': po.updated_at.isoformat(),
        'reason': reason,
        'lines': [{'id': line.pk, 'unit_price': price_str}],
    }
    err = _rehearse(purchase_amend.amend, user, str(uuid.uuid4()), po.pk, data)
    if err:
        return f'暂不能变更采购单价：{err}'
    code = po.original_po or po.code
    offer(
        user,
        'poamend',
        _once(user, 'poamend', po.pk, line.pk, price_str),
        f'采购改价：{code}',
        f'采购单：{code}（{po.supplier.name}）\n物料：{line.item.name}\n原单价：{line.unit_price.normalize():f} → 新单价：{price_str} 元\n原因：{reason}',
        payload={'purchase': po.pk, 'code': code, 'item_name': line.item.name, 'data': data},
        link=f'/purchases/{po.pk}',
        again=True,
    )
    return '采购改价已校验通过，请点卡片“确认”（可回复“单价改成 X”微调）。'


@register('ponote', waiting=lambda u, i: has_role(u, PURCHASERS))
def _ponote(user, item, button, words, key):
    if button == 'no':
        return '好的，未修改采购补充说明。'
    purchase_amend.note(user, key, item.payload['purchase'], item.payload['data'])
    return f'已更新采购单 {item.payload["code"]} 的补充说明。'


def request_po_note(user, words, note_text):
    if not has_role(user, PURCHASERS):
        return '修改采购补充说明由采购员或采购经理办理。'
    po = _match_po(user, words, statuses=('approved', 'partial', 'received'))
    if not po:
        return '请写明采购单号（例如“给 PO2026001 补充说明：附带材质报告”）。'
    data = {'note': note_text.strip()[:500], 'reason': '企业微信修改采购补充说明'}
    err = _rehearse(purchase_amend.note, user, str(uuid.uuid4()), po.pk, data)
    if err:
        return f'暂不能修改补充说明：{err}'
    code = po.original_po or po.code
    offer(
        user,
        'ponote',
        _once(user, 'ponote', po.pk, data['note']),
        f'采购补充说明：{code}',
        f'采购单：{code}\n新补充说明：{data["note"]}',
        payload={'purchase': po.pk, 'code': code, 'data': data},
        link=f'/purchases/{po.pk}',
        again=True,
    )
    return '请核对卡片并点“确认”保存采购补充说明。'


# ---- 7. 仓库提交收货反审申请 / 采购提交修改申请（自动联动第一期审批卡片！） ----


@register('reqrev', waiting=lambda u, i: has_role(u, WAREHOUSE))
def _reqrev(user, item, button, words, key):
    if button == 'no':
        return '好的，未提交反审申请。'
    purchase_reversals.request_reversal(user, key, item.payload['purchase'], item.payload['data'])
    return f'已提交采购单 {item.payload["code"]} 的反审申请，审批卡片将推送给采购/项目经理。'


def request_po_reversal(user, words):
    if not has_role(user, WAREHOUSE):
        return '提交收货/采购反审申请由仓管发起。'
    po = _match_po(user, words, statuses=tuple(unapprove.STATUSES))
    if not po:
        return '请写明要申请反审的采购单号（例如“PO2026001 申请反审入库，数量录多”）。'
    whole = bool(re.search(r'整单反审|采购反审', words))
    moves = unapprove.receipts(po)
    if not whole and not moves:
        return f'采购单 {po.original_po or po.code} 当前没有可冲回的收货记录。'
    reason_m = re.search(r'[，,；;]\s*(.+)$', words)
    reason = reason_m[1].strip()[:400] if reason_m else '企业微信仓管申请反审'
    data = (
        {'kind': 'order', 'receipts': [], 'reason': reason}
        if whole
        else {'kind': 'receipt', 'receipts': [moves[-1].pk], 'reason': reason}
    )
    err = _rehearse(purchase_reversals.request_reversal, user, str(uuid.uuid4()), po.pk, data)
    if err:
        return f'暂不能提交反审申请：{err}'
    code = po.original_po or po.code
    label = (
        '整单反审退回草稿'
        if whole
        else f'冲回最近一笔入库（{moves[-1].stock.item.name} × {moves[-1].quantity.normalize():f}）'
    )
    offer(
        user,
        'reqrev',
        _once(user, 'reqrev', po.pk, data),
        f'提交反审申请：{code}',
        f'采购单：{code}（{po.supplier.name}）\n范围：{label}\n原因：{reason}',
        payload={'purchase': po.pk, 'code': code, 'data': data},
        link=f'/purchases/{po.pk}',
        again=True,
    )
    return '请核对反审申请卡片并点“确认”提交审批。'


@register(
    'reqchg', waiting=lambda u, i: PurchaseOrder.objects.filter(pk=i.payload['purchase'], status='submitted').exists()
)
def _reqchg(user, item, button, words, key):
    if button == 'no':
        return '好的，未提交修改申请。'
    purchase_changes.request_change(user, key, item.payload['purchase'], item.payload['data'])
    return f'已提交采购单 {item.payload["code"]} 的修改申请，审批卡片将推送给审批人。'


def request_po_change(user, words):
    if not has_role(user, PURCHASERS):
        return '提交采购修改申请由采购员办理。'
    po = _match_po(user, words, statuses=('submitted',))
    if not po:
        return '请写明待审批状态的采购单号（例如“PO2026001 申请修改，数量填错”）。'
    reason_m = re.search(r'[，,；;]\s*(.+)$', words)
    reason = reason_m[1].strip()[:300] if reason_m else '企业微信申请退回修改'
    data = {'reason': reason}
    err = _rehearse(purchase_changes.request_change, user, str(uuid.uuid4()), po.pk, data)
    if err:
        return f'暂不能提交修改申请：{err}'
    code = po.original_po or po.code
    offer(
        user,
        'reqchg',
        _once(user, 'reqchg', po.pk, reason),
        f'提交采购修改申请：{code}',
        f'采购单：{code}（{po.supplier.name}）\n原因：{reason}',
        payload={'purchase': po.pk, 'code': code, 'data': data},
        link=f'/purchases/{po.pk}',
        again=True,
    )
    return '请核对卡片并点“确认”提交修改申请。'


# ---- 8. 重新打开已结项 / 已取消项目 ----


@register(
    'reopenproj',
    waiting=lambda u, i: Project.objects.filter(pk=i.payload['project'], status__in=['closed', 'cancelled']).exists(),
)
def _reopenproj(user, item, button, words, key):
    if button == 'no':
        return '好的，未重新打开项目。'
    corrections.reopen_project(user, key, item.payload['project'], item.payload['data'])
    return f'已重新打开项目 {item.payload["project_label"]}。'


def request_reopen_project(user, body):
    if not has_role(user, MANAGERS):
        return '重新打开项目由项目经理或管理员办理。'
    visible = [
        p
        for p in field_notes.all_projects(user)
        if p.status in {'closed', 'cancelled'} and project_allowed(user, p, MANAGERS)
    ]
    if not visible:
        return '你名下没有已结项或已取消的项目。'
    project, _, problem = field_notes._match_project(body, visible)
    if project is None:
        return f'重新打开项目{problem.replace("请选择", "请说清项目名称或编号")}。'
    reason_m = re.search(r'[，,；;：:]\s*(.+)$', body)
    reason = reason_m[1].strip()[:300] if reason_m else '企业微信重新打开项目'
    data = {'reason': reason}
    err = _rehearse(corrections.reopen_project, user, str(uuid.uuid4()), project.pk, data)
    if err:
        return f'暂不能重新打开 {project.code} {project.name}：{err}'
    label = f'{project.code} {project.name}'
    offer(
        user,
        'reopenproj',
        _once(user, 'reopenproj', project.pk, reason),
        f'重新打开项目：{project.name}',
        f'项目：{label}\n当前状态：{project.get_status_display()}\n重开原因：{reason}',
        payload={'project': project.pk, 'project_label': label, 'data': data},
        link=f'/projects/{project.pk}',
        again=True,
    )
    return '请核对卡片并点“确认”重新打开项目。'


# ---- 统一入口：确定性直达 + AI do 兜底 ----


def spoken(user, words):
    cleaned = words.strip('。.!！~ \t\r\n')
    if not cleaned or len(cleaned) > 180 or ASKING.search(cleaned):
        return ''
    if re.search(r'请假|出差|外出|加班|工资|签约', cleaned):
        return ''
    if revised := slots.try_revise(user, cleaned):
        return revised
    if REQ_REV_RE.search(cleaned):
        return request_po_reversal(user, cleaned)
    if REQ_CHG_RE.search(cleaned):
        return request_po_change(user, cleaned)
    if m := NEW_ITEM_RE.fullmatch(cleaned):
        return request_new_item(user, m['body'])
    if m := EDIT_ITEM_RE.fullmatch(cleaned):
        return request_edit_item(user, m['code'], m['rest'])
    if m := EDIT_PARTNER_RE.fullmatch(cleaned):
        return request_edit_partner(user, m['name'], m['field'], m['val'])
    if BOM_EDIT_RE.search(cleaned):
        return request_bom_revise(user, cleaned)
    if m := PO_AMEND_RE.search(cleaned):
        return request_po_amend(user, cleaned, m['price'])
    if m := PO_NOTE_RE.search(cleaned):
        if _match_po(user, cleaned, statuses=('approved', 'partial', 'received')):
            return request_po_note(user, cleaned, m['note'])
    if m := TASK_RESCHED_RE.fullmatch(cleaned):
        return request_task_reschedule(user, cleaned, m['when'])
    if m := TASK_ASSIGN_RE.fullmatch(cleaned):
        return request_task_reassign(user, cleaned, m['who'])
    if m := REOPEN_PROJ_RE.fullmatch(cleaned):
        return request_reopen_project(user, m['body'])
    return ''


def from_do(user, words):
    """AI 归类为 do 时先尝试企微直接办理，避免不必要的“到网页上办”跳转。"""
    return spoken(user, words)
