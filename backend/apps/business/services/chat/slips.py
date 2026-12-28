"""送货单：登记发货后发一张卡片，要表格、改收货信息都在聊天里办；不含金额。"""

import io
import re
from datetime import timedelta

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.worksheet.properties import PageSetupProperties
from rest_framework.exceptions import ValidationError

from apps.core.permissions import has_role

from ...models import Project
from .. import delivery_notes, field_notes
from .items import offer, register
from .reports import Attachment

LABELS = {
    'receiver_company': '收货单位',
    'receiver_name': '收货人',
    'receiver_phone': '电话',
    'receiver_address': '收货地址',
}
HOW = '请回复要改的，用逗号隔开，例如“收货人李工，电话 13800000000，地址苏州市某某路 1 号”。没说的不变。'
SAID = re.compile(
    r'^(?P<name>收货单位|公司|单位|收货人|联系人|联系电话|电话|手机号?|收货地址|送货地址|地址)\s*(?:改成|改为|换成|是|为)?\s*[:：=]?\s*(?P<value>.+)$'
)
FIELD = {'公司': 'receiver_company', '单位': 'receiver_company', '收货单位': 'receiver_company'}
FIELD |= {'收货人': 'receiver_name', '联系人': 'receiver_name'}
FIELD |= dict.fromkeys(('联系电话', '电话', '手机', '手机号'), 'receiver_phone')
FIELD |= dict.fromkeys(('收货地址', '送货地址', '地址'), 'receiver_address')
PHONE = re.compile(r'(?<!\d)(?:\+?86[- ]?)?(?:1\d{10}|0\d{2,3}[- ]?\d{7,8}(?:-\d{1,5})?)(?!\d)')


def parse(words):
    """只认写明了是什么的；电话可以和收货人连着写。认不出的整句退回，不猜。"""
    found = {}
    last = ''
    for part in filter(None, (piece.strip() for piece in re.split(r'[，,；;。\n]+', words))):
        phone = PHONE.search(part)
        match = SAID.match(part)
        field = FIELD[match['name']] if match else ''
        value = match['value'].strip() if match else part
        if field == 'receiver_phone' and not phone:
            raise ValidationError(f'“{part}”不像电话号码，请重新回复。')
        if phone and field != 'receiver_address':
            found['receiver_phone'] = phone[0]
            value = PHONE.sub('', value).strip(' :：') if field != 'receiver_phone' else ''
            if not value:
                last = 'receiver_phone'
                continue
            field = field or 'receiver_name'
        if not field and last == 'receiver_address':
            # 地址里带逗号，接着写的算同一个地址。
            found['receiver_address'] += f'，{value}'
            continue
        if not field:
            raise ValidationError(f'没有认出“{part}”是什么，请写明收货单位、收货人、电话或地址。')
        if field in found:
            raise ValidationError(f'{LABELS[field]}说了两次，请重新回复。')
        found[field] = value
        last = field
    for field, value in found.items():
        if len(value) > delivery_notes.LIMITS[field]:
            raise ValidationError(f'{LABELS[field]}太长了，最多 {delivery_notes.LIMITS[field]} 字。')
    return found


def _lines(receiver):
    return [f'{label}：{receiver[name] or "没有填"}' for name, label in LABELS.items()]


def show(user, delivery, *, again=False):
    row = delivery_notes.detail(user, delivery.pk)
    facts = [f'项目：{row["project_code"]} {row["project_name"]}']
    facts += [f'合同编号：{row["contract_number"]}'] if row['contract_number'] else []
    facts += [f'数量：{row["quantity"]} 台　发货日期：{row["shipped_date"]}', *_lines(row['receiver'])]
    if row['receiver']['source'] != 'saved':
        source = '客户档案' if row['receiver']['source'] == 'customer' else '上一批送货单'
        facts.append(f'收货信息是从{source}带出来的，请核对。')
    buttons = [['file', '把表格发给我', 1], ['edit', '改收货信息', 2], ['no', '不用了', 2]]
    offer(
        user,
        'slip',
        f'slip:{delivery.pk}',
        f'送货单：{row["code"]}',
        '\n'.join(facts),
        buttons=buttons if row['can_edit'] else [buttons[0], buttons[2]],
        payload={'delivery': delivery.pk},
        link=f'/projects/{delivery.project_id}?tab=deliveries',
        again=again,
    )


def ready(user, now):
    """本人登记的发货，当天把送货单发过来。"""
    if not 8 <= now.hour < 21 or not has_role(user, delivery_notes.NOTE_ROLES):
        return
    recent = delivery_notes.visible(user).filter(created_by=user, created_at__gte=now - timedelta(hours=12))
    for delivery in recent.exclude(project__status='cancelled').order_by('pk'):
        show(user, delivery)


def request(user, row):
    """“A 项目的送货单发我” → 最近一批的送货单。"""
    from .talk import ask_again

    if not has_role(user, delivery_notes.NOTE_ROLES):
        return '你的岗位不能看送货单。'
    visible = delivery_notes.visible(user)
    projects = Project.objects.filter(pk__in=visible.values('project')).select_related('customer').order_by('-pk')
    project, _, problem = field_notes._match_project(row['project'], list(projects))
    if project is None:
        return ask_again(f'送货单{problem.replace("请选择", "请说清")}。只有登记过发货的项目才有送货单。')
    batches = list(visible.filter(project=project).order_by('-shipped_date', '-pk'))
    show(user, batches[0], again=True)
    more = f'这个项目发过 {len(batches)} 批，这是最近一批，以前的请到系统里打印。' if len(batches) > 1 else ''
    return f'送货单在卡片里。{more}'


def workbook(user, delivery_id):
    row = delivery_notes.detail(user, delivery_id)
    book = Workbook()
    sheet = book.active
    sheet.title = '送货单'
    for column, width in zip('ABCDE', (16, 30, 26, 14, 14), strict=True):
        sheet.column_dimensions[column].width = width
    receiver, company = row['receiver'], row['company']
    sheet.append([company['name'] or '送货单'])
    sheet.append(['送货单'])
    for index, size in ((1, 14), (2, 18)):
        sheet.merge_cells(start_row=index, start_column=1, end_row=index, end_column=5)
        sheet.cell(index, 1).font = Font(bold=True, size=size)
        sheet.cell(index, 1).alignment = Alignment(horizontal='center')
    pairs = [
        ('送货单号', row['code']),
        ('发货日期', str(row['shipped_date'])),
        ('客户', row['customer_name']),
        ('合同编号', row['contract_number']),
        ('销售单号', row['sale_code']),
        ('项目', f'{row["project_code"]} {row["project_name"]}'),
        *((label, receiver[name]) for name, label in LABELS.items()),
        ('物流', row['logistics_info']),
    ]
    for label, value in pairs:
        if value:
            sheet.append([label, value])
            sheet.merge_cells(start_row=sheet.max_row, start_column=2, end_row=sheet.max_row, end_column=5)
    sheet.append([])
    first = sheet.max_row + 1
    sheet.append(['序号', '名称', '规格 / 序列号', '数量', '单位'])
    sheet.append([1, row['order_name'], row['serial_numbers'], row['quantity'], '台'])
    line = Side(style='thin')
    for cells in sheet.iter_rows(min_row=first, max_row=sheet.max_row, max_col=5):
        for cell in cells:
            cell.border = Border(left=line, right=line, top=line, bottom=line)
            cell.alignment = Alignment(wrap_text=True, vertical='center')
    for cell in sheet[first]:
        cell.font = Font(bold=True)
    sheet.append([])
    sheet.append(['送货人', '', '收货人签字', '', ''])
    sheet.append(['日期', '', '日期', '', ''])
    sheet.page_setup.paperSize, sheet.page_setup.fitToHeight = sheet.PAPERSIZE_A4, 0
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    for cells in sheet.iter_rows():
        for cell in cells:
            if isinstance(cell.value, str):
                cell.data_type = 's'  # 地址、名称以等号开头时也只当文字
    content = io.BytesIO()
    book.save(content)
    reply = Attachment(f'送货单 {row["code"]} 发给你了，打印前请核对收货信息。')
    reply.filename, reply.content = f'送货单 {row["code"]}.xlsx', content.getvalue()
    return reply


def _next(user, item, button):
    if button == 'file' or (item.kind == 'receiver' and button == 'ok'):
        return workbook(user, item.payload['delivery'])
    return ''


def _can_read_note(user, item):
    return (
        has_role(user, delivery_notes.NOTE_ROLES)
        and delivery_notes.visible(user).filter(pk=item.payload['delivery']).exists()
    )


@register('slip', visible=_can_read_note, after=_next, asks={'edit': HOW})
def _slip(user, item, button, words, key):
    if button == 'no':
        return '好的。要的时候说一句“某某项目的送货单”。'
    if button == 'file':
        return '正在做表格，马上发来。'
    row = delivery_notes.detail(user, item.payload['delivery'])
    before = {name: row['receiver'][name] for name in LABELS}
    after = before | parse(words)
    if after == before and row['receiver']['source'] == 'saved':
        raise ValidationError('和现在的一样，没有要改的。请再点一次并写明要改什么。')
    facts = [
        f'{label}：{before[name] or "没有填"} → {after[name]}'
        if before[name] != after[name]
        else f'{label}：{after[name] or "没有填"}'
        for name, label in LABELS.items()
    ]
    offer(
        user,
        'receiver',
        f'receiver:{item.payload["delivery"]}',
        f'改收货信息：{row["code"]}',
        '\n'.join([*facts, '只改这一张送货单，客户档案不变。']),
        payload={'delivery': item.payload['delivery'], 'receiver': after, 'at': row['updated_at']},
        link=item.link,
        again=True,
    )
    return '请核对新卡片，点“确认”才会保存。'


@register(
    'receiver',
    after=_next,
    visible=_can_read_note,
    waiting=lambda user, item: (
        delivery_notes.visible(user).filter(pk=item.payload['delivery'], updated_at=item.payload['at']).exists()
    ),
)
def _receiver(user, item, button, words, key):
    if button == 'no':
        return '好的，没有改。'
    data = {**item.payload['receiver'], 'expected_updated_at': item.payload['at']}
    delivery_notes.save_receiver(user, key, item.payload['delivery'], data)
    return '收货信息已保存，送货单马上发来。'
