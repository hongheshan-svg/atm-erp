"""员工发来的普通表格（物料、供应商、采购、期初库存……）：和页面上的“导入”同一套规则，格式不同的由 AI 对应列。

先整份预览，没有问题出一张卡片，本人点“导入”才写入；有错整份不导入，把标好红的表发回去。
"""

import base64
import hashlib
import json

from rest_framework.exceptions import ValidationError

from apps.core.permissions import has_role

from ...models import ChatMessage
from .. import sheets, transfers
from .items import offer, register
from .reports import Attachment

PREFIX = 'sheet-'
# 资源 → (叫什么, 什么样的表, 文件名里的词)。发票、对账单、银行流水、BOM 有各自的办法，不在这里。
SHEETS = {
    'items': ('物料资料', '物料主数据清单，不是某台设备的 BOM', r'物料(资料|档案|目录|主数据|导入|编码)'),
    'partners': (
        '客户、供应商资料',
        '客户或供应商名单',
        r'(客户|供应商|往来单位)(资料|档案|名单|名录|列表|清单|导入|信息)',
    ),
    'purchases': ('采购单', '采购明细、采购台账', r'采购(单|明细|清单|订单|台账|导入|记录)'),
    'auxiliary-purchases': ('生产辅料', '扎带、胶水、螺丝、焊丝等辅料的购买明细，不指明哪个项目', r'辅料|耗材'),
    'projects': ('项目', '项目清单、项目台账', r'项目(清单|列表|台账|导入|一览)'),
    'sales': ('销售单', '销售订单清单', r'销售(单|明细|清单|订单|台账|导入)'),
    'tasks': ('项目任务', '项目计划、任务分工表', r'任务|项目计划|进度计划'),
    'stocks': ('期初库存', '仓库期初库存数量表', r'期初|库存(表|清单|明细|台账|导入)'),
    'entries': ('项目费用', '项目费用明细', r'费用(明细|清单|台账|导入|表)'),
    'payments': ('收付款记录', '收款、付款流水登记表', r'(收付款|收款|付款|回款)(记录|明细|台账|清单|导入|表)'),
    'time': ('工时', '员工工时记录表', r'工时'),
    'deliveries': ('发货记录', '设备发货记录表', r'发货(记录|明细|台账|清单|导入|表)'),
}
LABELS = {f'{PREFIX}{name}': label for name, (label, _, _) in SHEETS.items()}
ABOUT = {f'{PREFIX}{name}': about for name, (_, about, _) in SHEETS.items()}
WORDS = {f'{PREFIX}{name}': words for name, (_, _, words) in SHEETS.items()}


def kinds(user):
    """本人在页面上能导入的几种。"""
    return [f'{PREFIX}{name}' for name in SHEETS if has_role(user, transfers.SCHEMAS[name][0])]


def by_headings(source, allowed):
    """用系统模板填的，看表头就知道是哪种，不用问 AI。"""
    heads = [{str(value).strip(' *') for value in row if value} for rows in source.sheets.values() for row in rows[:5]]
    scored = []
    for kind in allowed:
        if kind in LABELS:
            labels = {label for label, _ in transfers.SCHEMAS[kind.removeprefix(PREFIX)][1]}
            scored.append((max((len(head & labels) / len(labels) for head in heads), default=0), kind))
    scored.sort(reverse=True)
    if scored and scored[0][0] >= 0.6 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return None


def _digest(result):
    rows = json.dumps([row['data'] for row in result['rows']], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(rows.encode()).hexdigest()


def _line(row, columns):
    values = [str(row['data'].get(key)) for label, key in columns if row['data'].get(key) not in ('', None, [])]
    return '｜'.join(values[:6])


def read(user, message, kind):
    from .papers import upload_of

    resource, label = kind.removeprefix(PREFIX), LABELS[kind]
    result = transfers.preview(user, resource, upload_of(message))
    if not result['can_import']:
        errors = result['errors']
        if not errors:
            return f'{message.filename}：里面的{label}都已经登记过，没有要导入的。'
        lines = [f'第 {row["row"]} 行：{row["message"]}' if row.get('row') else row['message'] for row in errors[:8]]
        more = [f'……共 {len(errors)} 处'] if len(errors) > 8 else []
        head = f'{message.filename}（{label}）还不能导入：'
        reply = Attachment('\n'.join([head, *lines, *more, '改好后重新发给我。']))
        if marked := result.get('error_file'):
            reply.filename, reply.content = marked['name'], base64.b64decode(marked['content'])
        return reply
    columns = transfers.schema(user, resource)
    repeated = result['duplicate_rows']
    facts = [f'文件：{message.filename}', f'共 {result["count"]} 条{label}']
    facts += [f'• {_line(row, columns)}' for row in result['rows'][:10]]
    facts += [f'另有 {len(result["rows"]) - 10} 行，要逐行核对请到页面上导入'] if len(result['rows']) > 10 else []
    facts += [f'注意：{len(repeated)} 行已登记过或疑似重复，不会导入'] if repeated else []
    facts += ['注意：相同内容的文件以前导入过，点了会再导入一遍'] if result['duplicate_import'] else []
    facts += [f'注意：{len(result["similar_hints"])} 行可能已有相同物料，请核对'] if result['similar_hints'] else []
    facts += ['注意：不是系统模板，列是自动对应的，请核对上面的内容'] if result['recognized'] else []
    offer(
        user,
        'sheet',
        f'sheet:{message.pk}:{resource}',
        f'导入{label} {result["count"]} 条',
        '\n'.join(facts),
        buttons=[['ok', '导入', 1], ['no', '不导入', 2]],
        payload={
            'message': message.pk,
            'kind': kind,
            'rows': _digest(result),
            'again': bool(result['duplicate_import']),
        },
        again=True,
    )
    return f'{message.filename}：读出 {result["count"]} 条{label}，请核对卡片，没有问题点“导入”。'


@register('sheet', visible=lambda user, item: item.payload.get('kind') in kinds(user))
def _import(user, item, button, words, key):
    if button == 'no':
        return '好的，没有导入。'
    from .papers import upload_of

    kind = item.payload['kind']
    message = ChatMessage.objects.filter(pk=item.payload['message'], user=user).exclude(file='').first()
    if message is None:
        raise ValidationError('这份文件已经不在了，请重新发送。')
    resource = kind.removeprefix(PREFIX)
    # 点的时候按现在的数据重新核对一遍；和卡片上看到的不一样就不导入。
    result = transfers.preview(user, resource, upload_of(message))
    if not result['can_import'] or _digest(result) != item.payload['rows']:
        raise ValidationError('数据和刚才核对的不一样了，没有导入。请把文件重新发给我。')
    if result['duplicate_import'] and not item.payload['again']:
        raise ValidationError('这份内容刚刚已经导入过，没有重复导入。')
    done = transfers.confirm(user, resource, result['token'], allow_duplicate=item.payload['again'], key=key)
    skipped = f'，跳过重复的 {done["skipped"]} 条' if done.get('skipped') else ''
    return f'已导入 {done["count"]} 条{LABELS[kind]}{skipped}。'


def sample(source):
    """给 AI 看是哪种单据：文件名以外，只取开头一小段。"""
    if source.kind == sheets.TABLE and not source.pages:
        rows = [row for rows in source.sheets.values() for row in rows[:8]][:12]
        return '\n'.join('\t'.join(str(value)[:30] for value in row[:20]) for row in rows)
    return '\n'.join(source.pages)[:2000]
