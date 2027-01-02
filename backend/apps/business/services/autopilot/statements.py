"""供应商月度对账：收件目录里和系统逐笔一致的对账单，登记“已对账”，供应商再按确认的金额开票；不一致的发信请对方核对。

登记和发信前按原 PO 重新解析可见分单，并复核收退货、历史批次和来源。财务确认和付款仍由人办。
"""

from django.db import transaction
from django.utils import timezone

from apps.core.api import Conflict
from apps.core.permissions import PURCHASE_ROLES

from ...models import AutoRecord, AutoRule, InboxFile, InboxFolder, Partner, SupplierStatement
from .. import inbox, inbox_papers, mailroom, monthly, statement_reading
from .base import Rule, active_rule, child_key, note, reason_of, recorded, sweep
from .post import letter, working_hours

LISTED = 20


def _verify(setting, file, supplier, month, *, register=False):
    inbox.require_current(setting.actor, file)
    if not AutoRule.objects.filter(
        pk=setting.pk, actor=setting.actor, enabled=True, since=setting.since, updated_at=setting.updated_at
    ).exists():
        raise Conflict('自动办理人或启用时间已变化，请重新核对')
    if file.mailed_from:
        partners = mailroom._partners(file.mailed_from)
        if len(partners) != 1 or partners[0].pk != supplier.pk:
            raise Conflict('发件邮箱与供应商档案无法唯一对应，请核实来源')
    data = file.summary
    if not data.get('batches'):
        raise Conflict('旧文件没有分单比对依据，请在月度对账中人工核对')
    if data.get('statement_digest'):
        found, current, _ = inbox_papers.review_statement(setting.actor, file)
        if register:
            if current.get('waiting_orders'):
                raise Conflict(f'还有 {len(current["waiting_orders"])} 张采购单缺少本月收退货流水，暂不发信或登记')
            if not statement_reading.exact(found):
                raise Conflict('比对以后收退货有变动，原表与最新流水尚未逐笔一致，请核对差异')
        elif (
            current['receipts'] != data['receipts']
            or found['notices']
            or not found['complete']
            or [inbox_papers._difference_text(r) for r in found['differences']] != data['differences']
        ):
            raise Conflict('原件、差异或收退货有变动，暂停发送旧差异，请重新核对')
    else:
        # 升级前只存了分单和流水的指纹。不能凭旧差异重算新批次。
        inbox._reopen(file)
        _, current = statement_reading.batch_rows(setting.actor, supplier.pk, month, data['po_keys'])
        if (
            not current
            or any(data.get(key) != value for key, value in current.items())
            or (register and not data.get('matched'))
        ):
            raise Conflict('比对以后分单或收退货有变动，请在月度对账中核对原件')
    inbox.require_current(setting.actor, file)
    if (
        inbox._visible(setting.actor)
        .filter(
            pk__gt=file.pk,
            folder__is_active=True,
            folder__flow=InboxFolder.Flow.STATEMENT,
            summary__supplier=supplier.pk,
            summary__month=month,
        )
        .filter(summary__declared_po__has_any_keys=[*data['po_keys'], ''])
        .exists()
    ):
        raise Conflict('本批有更新的来件未核清采购单，请核对原件')
    for kind, purchases in data['batches'].items():
        selected = set(map(str, purchases))
        previous = SupplierStatement.objects.filter(supplier=supplier, month=month, kind__in=[kind, ''])
        for old in previous.only('order_checks', 'prior_checks', 'kind', 'void_reason', 'review_status'):
            if not old.kind or not old.order_checks:
                raise Conflict('本月已有整月对账或撤销记录，请人工核对')
            if selected & (old.order_checks.keys() | old.prior_checks.keys()):
                raise Conflict('本批包含已提交、已退回或已撤销的采购单，请核对历史批次')
            if not old.void_reason and old.review_status == SupplierStatement.ReviewStatus.PENDING_REVIEW:
                raise Conflict('上一批待采购经理复核，通过后系统会继续核对')
    return current


@transaction.atomic
def _check(setting, file, supplier, month, key, title, link):
    if month >= f'{timezone.localdate():%Y-%m}':
        raise Conflict('这个月还没结束，月底后再登记')
    if not active_rule(setting, RULE):
        raise Conflict('自动登记设置已变化')
    InboxFolder.objects.select_for_update().get(pk=file.folder_id)
    InboxFile.objects.select_for_update().get(pk=file.pk)
    monthly.lock_projects(supplier.pk)
    current = _verify(setting, file, supplier, month, register=True)
    pending = False
    for kind, purchases in sorted(file.summary['batches'].items()):
        report = monthly.summary(setting.actor, supplier.pk, month, kind)
        result = monthly.check(
            setting.actor,
            child_key('statement', file.pk, kind),
            {
                'supplier': supplier.pk,
                'month': month,
                'kind': kind,
                'purchases': purchases,
                'expected_snapshot': report['snapshot_hash'],
                'reason': f'自动对账：对账单与系统逐笔一致（{file.original_name[:100]}）',
            },
        )
        pending |= result['needs_pm_review']
    action = '已提交采购经理复核' if pending else '已完成采购经理复核，等待财务确认'
    changed = not file.summary.get('matched') or current['receipts'] != file.summary.get('receipts')
    detail = ('收退货更新后重新核对，' if changed else '') + f'对账单与系统逐笔一致，{action}。'
    if changed:
        refreshed = {**file.summary, **current, 'matched': True}
        refreshed.pop('differences', None)
        refreshed.pop('waiting_orders', None)
        refreshed.pop('link', None)
        inbox._conclude(
            setting.actor,
            file,
            InboxFile.Status.DONE,
            detail,
            refreshed,
            previous_receipts=file.summary.get('receipts'),
        )
    note(setting, key, title, detail, done=True, link=link)


def _ask(setting, file, supplier, month, link):
    """对账单和系统不一致：把差异列给对方。照片、有疑点的不发，免得把识别错误当成差异。"""
    rows = file.summary['differences']
    body = '\n'.join(
        [
            f'{supplier.contact or supplier.name}您好，贵司 {month} 的对账单与我方记录有 {len(rows)} 处不一致，请核对：',
            *(f'{n}. {text}' for n, text in enumerate(rows[:LISTED], 1)),
            *([f'另有 {len(rows) - LISTED} 处，核对时请一并检查。'] if len(rows) > LISTED else []),
            '核对后请重新发一份对账单（Excel），或回复说明，谢谢！',
        ]
    )
    letter(
        setting,
        f'diff:{file.pk}',
        supplier,
        title=f'{supplier.name} {month} 对账单有 {len(rows)} 处不一致',
        subject=f'{month} 对账单请核对',
        body=body,
        link=link,
    )


def run(setting):
    files = (
        inbox._visible(setting.actor)
        .filter(
            folder__is_active=True,
            folder__flow=InboxFolder.Flow.STATEMENT,
            status__in=[InboxFile.Status.PENDING, InboxFile.Status.DONE],
            created_at__gte=setting.since,
            summary__has_key='supplier',
        )
        .select_related('folder')
        .order_by('-id')
    )
    # 同一 PO 有更晚的来件，不能拿旧版登记或把过时的差异发出去。
    keys, seen, unresolved = [], {}, {}
    work = []
    completed = set(AutoRecord.objects.filter(rule=setting.name, done=True).values_list('key', flat=True))
    for file in files:
        data = file.summary
        group = (data['supplier'], data['month'])
        selected = {pk for ids in data.get('batches', {}).values() for pk in ids}
        covered = seen.setdefault(group, set())
        conflict = unresolved.setdefault(group, set())
        overlap = bool(covered & selected) or '' in conflict or bool(conflict.intersection(data.get('po_keys', [])))
        fully_covered = selected <= covered
        covered.update(selected)
        if not selected:
            conflict.update(data.get('declared_po', []))
        if data.get('matched') or data.get('differences') or data.get('waiting_orders'):
            key = f'batch:{file.pk}' if data.get('matched') or data.get('waiting_orders') else f'diff:{file.pk}'
            legacy = f'statement:{group[0]}:{group[1]}' + (':custom' if data.get('kind') == 'custom' else '')
            if f'batch:{file.pk}' in completed or (not selected and legacy in completed):
                continue
            if key in completed and (not data.get('statement_digest') or group[1] >= f'{timezone.localdate():%Y-%m}'):
                continue
            if overlap and fully_covered:
                continue
            work.append((file, key, overlap))
    for file, key, overlap in reversed(work):
        data = file.summary
        register = bool(data.get('matched') or data.get('waiting_orders'))
        before = recorded(setting.name, key)
        supplier = Partner.objects.filter(pk=data['supplier'], kind__in=['supplier', 'both'], is_active=True).first()
        month = data['month']
        if supplier is None or not month:
            continue
        link = f'/purchases?section=monthly&supplier={supplier.pk}&month={month}'
        if data.get('kind'):
            link += f'&kind={data["kind"]}'
        if data.get('statement_link'):
            link += f'&inbox={file.pk}'
        # 已发差异邮件只代表外发完成，不能将其当成已登记。外发结果不确定时仍需人工确认。
        if before and 'sending' in before.data:
            keys.append(key)
            continue
        count = sum(map(len, data.get('batches', {}).values()))
        title = f'{supplier.name} {month} 对账 · {count} 张采购单' if count else f'{supplier.name} {month} 旧对账单'
        try:
            if (
                not register
                and data.get('statement_digest')
                and month < f'{timezone.localdate():%Y-%m}'
                and data.get('batches')
            ):
                _, current = statement_reading.batch_rows(setting.actor, supplier.pk, month, data['po_keys'])
                if current.get('receipts') != data.get('receipts'):
                    register, key = True, f'batch:{file.pk}'
            if key in completed:
                continue
            keys.append(key)
            if overlap:
                raise Conflict('部分采购单有更新的来件，请核对未覆盖的分单')
            if not register and not working_hours():
                continue
            if data.get('waiting_orders') and month < f'{timezone.localdate():%Y-%m}':
                # 等待期间先查缺流水的单，避免每轮都锁住供应商全部项目、重读整份原件。
                waiting = set(data['waiting_orders'])
                rows = monthly.detail_rows(setting.actor, supplier.pk, month, purchases=waiting, with_orders=True)
                waiting.difference_update(row['order_id'] for row in rows)
                if waiting:
                    raise Conflict(f'还有 {len(waiting)} 张采购单缺少本月收退货流水，暂不发信或登记')
            with inbox._exclusive(file.folder):
                if register:
                    outgoing = recorded(setting.name, f'diff:{file.pk}')
                    if outgoing and 'sending' in outgoing.data:
                        raise Conflict('差异邮件发送结果尚未确认，请人工核实')
                latest = recorded(setting.name, key)
                if latest and (latest.done or 'sending' in latest.data):
                    continue
                if register:
                    _check(setting, file, supplier, month, key, title, link)
                else:
                    _verify(setting, file, supplier, month)
                    _ask(setting, file, supplier, month, link)
        except Exception as exc:
            latest = recorded(setting.name, key)
            if not latest or (not latest.done and 'sending' not in latest.data):
                if key not in keys:
                    keys.append(key)
                note(setting, key, title, f'未自动办理：{reason_of(exc)}。', done=False, link=link)
    sweep(setting, keys)


RULE = Rule(
    name='statement',
    label='供应商对账自动登记',
    brief='按原 PO 和分单号自动分批核对，提交采购复核',
    about='同月可以分多批来件。原 PO 包含关联项目的分单，逐笔一致后在次月提交采购复核，前一批复核前不覆盖。已批准但未收到货的采购单先等待本月收退货流水。补收货后复用原表重新核对，同批逐笔一致时继续提交，不重发旧差异。只向供应商发送本批已核实的差异。照片、扫描件和没写含税的留给人。只核对当月收退货，不核对对方写的期末欠款；财务确认和付款仍由人办。',
    actor_label='以谁的名义对账',
    roles=frozenset(PURCHASE_ROLES),
    run=run,
)
