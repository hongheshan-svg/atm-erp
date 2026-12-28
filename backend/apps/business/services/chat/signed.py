"""客户签收单：供应商直接送到客户的货，拍一张签收单，对上代采购项目的采购明细，确认后一次登记发货、收货和签收。

原件存进项目附件作凭证。只认本人管的代采购项目；对不全、数量没读清、几个项目都对得上的不猜，请到页面办。
"""

from datetime import date
from types import SimpleNamespace

from django.db.models import Sum
from django.utils import timezone

from apps.core.permissions import MANAGERS, project_allowed

from ...models import ChatMessage, Delivery, Document, Project
from .. import boss_approval, documents, execution, field_notes, paper_reading, trade
from ..autopilot.base import child_key
from .items import offer, register

KIND = 'signed'


def _projects(user):
    return [
        project
        for project in field_notes.seen_projects(user)
        if project.is_trade and project.status in {'active', 'delivering'} and project_allowed(user, project, MANAGERS)
    ]


def _matched(project, rows):
    lines = list(trade.open_lines(project))
    source = SimpleNamespace(lines=SimpleNamespace(all=lambda: lines))
    return paper_reading._match(source, rows), {line.pk: line for line in lines}


def read(user, message):
    from . import which

    projects = _projects(user)
    if not projects:
        return '你名下没有等发货的代采购项目。设备的验收单请到项目“交付与售后”里登记验收。'
    named, _, _ = field_notes._match_project(' '.join(which.words_of(message)), projects)
    found = paper_reading.read_signed(user, _upload(message))
    order, fits = paper_reading._key(found['order']), []
    for project in [named] if named else projects:
        matched, lines = _matched(project, found['rows'])
        ours = order and order in {paper_reading._key(line.purchase.code) for line in lines.values()} | {
            paper_reading._key(line.purchase.original_po) for line in lines.values()
        } | {paper_reading._key(project.code)}  # fmt: skip
        if matched['lines']:
            fits.append((bool(ours), project, matched, lines))
    fits = [row for row in fits if row[0]] or fits
    if not fits:
        waiting = Delivery.objects.filter(project__in=projects, accepted_date=None).select_related('project').first()
        if waiting:
            return (
                f'签收单上的货在未到货的采购里对不上。如果是仓库发出的那一批，请核对后登记验收：'
                f'[{waiting.code} {waiting.project.name}](/projects/{waiting.project_id}?tab=deliveries)'
            )
        return '签收单上的货在你的代采购项目里对不上未到货的采购，请到项目“交付与售后 → 登记发货”里选。'
    if len(fits) > 1:
        names = '、'.join(project.name for _, project, _, _ in fits[:5])
        return f'有几个项目都对得上：{names}。请重新发一次，并写上项目名称。'
    return _card(user, message, found, *fits[0][1:])


def _upload(message):
    from .papers import upload_of

    return upload_of(message)


def _card(user, message, found, project, matched, lines):
    link = f'/projects/{project.pk}?tab=deliveries'
    unclear = [row['label'] for row in matched['unmatched']]
    unclear += [lines[row['line']].item.name for row in matched['lines'] if row['note'] or float(row['quantity']) <= 0]
    if unclear:
        return (
            f'{project.name} 的签收单有对不上或没读清的：{"、".join(unclear[:5])}。请到[登记发货]({link})里核对填写。'
        )
    today = timezone.localdate()
    try:
        day = date.fromisoformat(found['date'])
    except ValueError:
        day = None
    if day and day > today:
        day = None
    rows = [{'line': row['line'], 'quantity': row['quantity']} for row in matched['lines']]
    final = len(rows) == len(lines) and all(lines[row['line']].left == float(row['quantity']) for row in rows)
    final = final and not trade.waiting_goods(project)
    facts = [f'项目：{project.code} {project.name}', f'签收日期：{day or f"没有读出，按今天 {today}"}']
    facts.append(f'签收人：{found["signer"]}' if found['signer'] else '签收人：没有读出')
    for row in rows:
        line = lines[row['line']]
        facts.append(
            f'• {line.item.name} × {row["quantity"]} {line.item.unit}（{line.purchase.original_po or line.purchase.code}）'
        )
    facts.append('这是最后一批，登记后合同货物全部发完。' if final else '登记后还有货没发完，项目继续。')
    facts.append('照片没有原文可核对，请对照签收单核对数量。')
    data = {
        'mode': 'direct',
        'date': (day or today).isoformat(),
        'final': final,
        'signed_by': found['signer'],
        'purchase_lines': rows,
    }
    offer(
        user,
        KIND,
        f'signed:{message.pk}',
        f'客户已签收：{project.name}',
        '\n'.join(facts),
        buttons=[
            ['ok', '数量一致，登记', 1] if found['signer'] else ['name', '补签收人并登记', 1],
            ['no', '不对，不登记', 2],
        ],
        payload={'message': message.pk, 'project': project.pk, 'data': data, 'before': _before(project)},
        link=link,
        again=True,
    )
    return '签收单读好了，请核对卡片。确认后一起登记发货、采购到货和客户签收。'


def _before(project):
    received = project.stock_moves.filter(kind='receipt').aggregate(total=Sum('quantity'))['total'] or 0
    return f'{project.deliveries.count()}:{received}'


def _same(user, item):
    project = Project.objects.filter(pk=item.payload['project']).first()
    return (
        project is not None and project_allowed(user, project, MANAGERS) and _before(project) == item.payload['before']
    )


@register(KIND, waiting=_same, asks={'name': '请回复客户签收人的姓名。'})
def _signed(user, item, button, words, key):
    if button == 'no':
        return '好的，没有登记。数量不对的，请到项目“登记发货”里填写。'
    project = Project.objects.get(pk=item.payload['project'])
    if not _same(user, item):
        return '这个项目在卡片发出以后又登记过收货或发货，这次没有登记，请重新发签收单。'
    if boss_approval.shipment_state(project) == 'needed' and not boss_approval.is_boss(user):
        boss_approval.ask_release(user, project, '客户已签收')
        return '客户有逾期款，已替你申请总经理放行，这次没有登记。批准后重新发一次签收单。'
    message = ChatMessage.objects.get(pk=item.payload['message'], user=user)
    stored = documents.upload(
        user, child_key('signed-file', key), project.pk, Document.Category.DELIVERY, _upload(message)
    )
    data = {**item.payload['data'], 'document': stored['id']}
    if button == 'name':
        data['signed_by'] = words.strip()[:80]
    execution.ship(user, key, project.pk, data)
    return f'已登记：供应商直发，{data["signed_by"]} 签收，采购到货和出库一起办好，签收单存进了项目附件。'
