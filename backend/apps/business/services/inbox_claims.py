"""本人核对后将收件目录的票据合并报销。复用已识别的签名和原件，不重新请求模型。"""

from datetime import date
from uuid import uuid4

from django.utils.crypto import salted_hmac
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict

from ..models import Document, ExpenseClaim, InboxFile, InboxFolder
from . import documents, expenses, inbox, invoice_claims, paper_reading
from .ask_data import current_reader
from .common import fields, identity, text


def _owned(user, ids, folder, *, lock):
    inbox._require(user, folder)
    if not folder.is_active or folder.flow != InboxFolder.Flow.TICKET:
        raise Conflict('请选择在用的报销票据目录。')
    rows = InboxFile.objects.filter(folder=folder, created_by=user, pk__in=ids).order_by('pk')
    files = list(rows.select_for_update() if lock else rows)
    if len(files) != len(ids):
        raise PermissionDenied('只能选择同一个目录里本人上传的票据。')
    return files


def _review(user, folder, files, *, lock=False):
    if sum(f.size for f in files) > 40 * 1024 * 1024:
        raise ValidationError('原件合计超过 40 MB，请分次报销。')
    tokens = []
    for f in files:
        token = f.summary.get('claim_token')
        if f.status != InboxFile.Status.PENDING:
            raise Conflict('有文件已处理或未识别成功，请刷新后重新选择。')
        if not token or f.summary.get('claim_owner') != user.pk:
            raise Conflict('请本人重新处理票据，有疑点的票据请点「去处理」逐张核对。')
        tokens.append(token)
    proof = paper_reading.read_numbers(user, tokens, verify_buyer=True)
    items, numbers = proof['ticket_items'], proof['ticket_numbers']
    if not proof['ticket_clean'] or not numbers or len(items) != len(numbers):
        raise Conflict('票据有疑点或票号重复，请重新选择。')
    if len(items) > 50:
        raise ValidationError('每次最多合并 50 张票据，请分次报销。')
    if {t['sha256'] for t in items} != {f.sha256 for f in files}:
        raise Conflict('识别结果与原件不对应，请重新处理。')
    if lock:
        invoice_claims.lock(numbers)
    used = set(paper_reading.used_tickets(numbers, viewer=user)) | invoice_claims.posted(numbers)
    if used:
        raise Conflict('以下票号已有报销或入账记录，请核对后重新选择：' + '、'.join(sorted(used)))
    dates = {t['date'] for t in items}
    when = max(dates)
    # 多天票据可能分属不同项目，不根据最后一天擅自选择归属。
    suggested = expenses.suggest_project(user, date.fromisoformat(when)) if len(dates) == 1 else {}
    categories = {c for f in files for c in f.summary['categories']}
    category = categories.pop() if len(categories) == 1 else ExpenseClaim.Category.OTHER
    label = ExpenseClaim.Category(category).label
    title = '、'.join(dict.fromkeys(f.summary['title'] for f in files if f.summary['title']))[:150]
    revision = (
        user.pk,
        folder.updated_at,
        [(f.pk, f.sha256, f.updated_at) for f in files],
        tokens,
        suggested,
        category,
        title,
    )
    names = {f.sha256: f.original_name for f in files}
    preview = {
        'review_id': salted_hmac('inbox.claim', repr(revision), algorithm='sha256').hexdigest(),
        'items': [
            {**{k: t[k] for k in ('number', 'seller', 'date', 'amount')}, 'file': names[t['sha256']]} for t in items
        ],
        'amount': f'{proof["ticket_total"]:.2f}',
        'expense_date': when,
        'title': title or label,
        'category': category,
        'category_label': label,
        'project': suggested.get('project'),
        'basis': suggested.get('basis', ''),
    }
    return preview, tokens


def claim(actor, key, data):
    fields(data, {'files', 'review_id', 'project', 'title'})
    raw = data.get('files')
    if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
        raise ValidationError('一次请选择 1 至 20 份报销原件。')
    ids = [identity(value, 'files') for value in raw]
    if len(set(ids)) != len(ids):
        raise ValidationError('请勿重复选择同一份文件。')
    actor = current_reader(actor)
    folder = inbox._file(actor, ids[0]).folder
    if 'review_id' not in data:
        fields(data, {'files'})
        preview, _ = _review(actor, folder, _owned(actor, ids, folder, lock=False))
        preview['projects'] = [
            {'id': p.pk, 'label': f'{p.code} · {p.name}'} for p in expenses.claim_projects(actor).order_by('code')
        ]
        return preview

    review_id = text(data, 'review_id', maximum=64)
    if 'project' not in data:
        raise ValidationError('请先选择费用归属。')
    project = identity(data['project'], 'project') if data['project'] is not None else None
    written = []
    context = {}

    def authorize(user):
        current = InboxFolder.objects.select_for_update().get(pk=folder.pk)
        files = _owned(current_reader(user), ids, current, lock=True)
        context.update(folder=current, files=files)

    def execute(user):
        files = context['files']
        preview, tokens = _review(user, context['folder'], files, lock=True)
        if review_id != preview['review_id']:
            raise Conflict('票据、目录或推荐项目已变化，请重新核对。')
        body = {k: preview[k] for k in ('amount', 'expense_date', 'category')}
        body.update(
            project=project,
            title=text(data, 'title', maximum=150),
            detail='\n'.join(f'发票号码 {item["number"]}' for item in preview['items']),
            ticket_tokens=tokens,
            submit=True,
        )
        result = expenses.create_claim(user, uuid4().hex, body)
        for file in files:
            doc = documents.upload(
                user, uuid4().hex, None, 'receipt', inbox._reopen(file), expense_claim_id=result['id']
            )
            written.append(Document.objects.get(pk=doc['id']).file)
            inbox._conclude(
                user,
                file,
                InboxFile.Status.DONE,
                f'已提交报销 {result["code"]}，原件已附上。',
                {'claim': result['id']},
                claim=result['id'],
                document=doc['id'],
            )
        return {'id': result['id'], 'code': result['code']}

    with inbox._exclusive(folder):
        try:
            return perform(
                actor=actor, key=key, operation='inbox.claim', payload=data, authorize=authorize, execute=execute
            )
        except Exception:
            # 数据库回滚不会撤销已写入的附件副本，收件原件保持不动。
            for stored in written:
                stored.storage.delete(stored.name)
            raise
