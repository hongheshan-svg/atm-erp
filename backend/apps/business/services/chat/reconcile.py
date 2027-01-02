"""一键自动匹配与 AI 智能对账：在聊天里预览并出确认卡片，点一下后按本人权限入账。

包含两个财务技能：
1. reconcile（一键自动匹配流水和票据）：调用 bank_suggest / bill_suggest / smart_reconcile.combo_candidates，
   只处理 sure=True（单笔确定规则 + 银行流水与承兑汇票确定联合结算）；疑点项、待对账项与人工撤销记录留给人工核对。
2. ai_reconcile（AI 智能对账）：调用 smart_reconcile.ai_analyze 与 apply_ai，对规则未命中记录识别代付/简称/摘要语义与部分收付款，
   所有建议经服务端硬校验后出确认卡片，支持仅确认高置信无风险项或确认全部，确认后走原有事务写入并自动反哺规则层学习。
卡片发出后若原记录余额或状态有变化，卡片自动作废、不入账。
"""

import re
from decimal import Decimal

from apps.core.permissions import FINANCE, has_role

from ...models import AcceptanceBill, BankRecord
from .. import bank_suggest, banking, bill_suggest, bills, smart_reconcile
from .items import DETAIL_LIMIT, offer, register

BANK_WORDS = r'银行流水|流水|回款|到账'
BILL_WORDS = r'承兑汇票|承兑|汇票|票据'
COMBO_WORDS = r'联合结算|联合核销|流水和承兑|流水加承兑|现金加承兑'
AUTO_WORDS = r'自动匹配|一键匹配|自动入账|自动核销|一键核销|自动认领|自动对账'
AI_WORDS = r'AI|智能'
SPOKEN = re.compile(
    rf'(?:{AUTO_WORDS})[^，。；]{{0,10}}(?:{BANK_WORDS}|{BILL_WORDS}|{COMBO_WORDS})'
    rf'|(?:{BANK_WORDS}|{BILL_WORDS}|{COMBO_WORDS})[^，。；]{{0,10}}(?:{AUTO_WORDS})'
    rf'|^(?:一键)?(?:自动匹配|自动入账|自动核销|自动对账)[。！]?$'
)
SPOKEN_AI = re.compile(
    rf'(?:用\s*)?(?:{AI_WORDS})[^，。；]{{0,6}}(?:对账|自动对账|智能对账|匹配|核销|认领)'
    rf'|(?:{BANK_WORDS}|{BILL_WORDS})[^，。；]{{0,10}}(?:{AI_WORDS})[^，。；]{{0,6}}(?:对账|匹配|核销|认领)'
)
NOT_ACTION = re.compile(r'怎么|如何|怎样|能不能|可以吗|为什么|是什么|规则|撤销|解除|作废|[?？]')
MOST = 20
AI_CARD_LIMIT = 15


def spoken(user, words):
    """“把确定的银行流水自动匹配了”“自动匹配承兑汇票”“联合结算核销”；问句和撤销不当成执行指令。"""
    if NOT_ACTION.search(words) or SPOKEN_AI.search(words):
        return ''
    if not SPOKEN.search(words):
        return ''
    return request(user, words)


def spoken_ai(user, words):
    """“用 AI 智能对账”“AI 匹配银行流水”“智能对账承兑汇票”；问句和撤销不当成执行指令。"""
    if NOT_ACTION.search(words) or not SPOKEN_AI.search(words):
        return ''
    return ai_request(user, words)


def _scope(words):
    if re.search(COMBO_WORDS, words):
        return 'both'
    has_bank = bool(re.search(BANK_WORDS, words))
    has_bill = bool(re.search(BILL_WORDS, words))
    if has_bank and not has_bill:
        return 'bank'
    if has_bill and not has_bank:
        return 'bills'
    return 'both'


def _snapshot(row):
    return [row['id'], row['remaining'], row['action'], row['label'], row['plan']]


def request(user, words):
    from .talk import _once

    if not has_role(user, FINANCE):
        return '银行流水和承兑汇票自动匹配由财务或管理员办理，请找财务处理。'
    scope = _scope(words)
    bank_preview = bank_suggest.auto_preview(include_extras=False) if scope in {'bank', 'both'} else None
    bill_preview = bill_suggest.auto_preview(include_extras=False) if scope in {'bills', 'both'} else None
    combos = (
        smart_reconcile.combo_candidates() if scope == 'both' else {'ready_count': 0, 'doubt_count': 0, 'ready': []}
    )

    bank_ready = bank_preview['ready'][:MOST] if bank_preview else []
    bill_ready = bill_preview['ready'][:MOST] if bill_preview else []
    combo_ready = combos['ready'][:MOST]
    total_ready = (
        (bank_preview['ready_count'] if bank_preview else 0)
        + (bill_preview['ready_count'] if bill_preview else 0)
        + combos['ready_count']
    )
    total_doubt = (
        (bank_preview['doubt_count'] if bank_preview else 0)
        + (bill_preview['doubt_count'] if bill_preview else 0)
        + combos['doubt_count']
    )
    total_pending = (bank_preview['pending_reconciliation_count'] if bank_preview else 0) + (
        bill_preview['pending_reconciliation_count'] if bill_preview else 0
    )
    total_manual = (bank_preview['manual_count'] if bank_preview else 0) + (
        bill_preview['manual_count'] if bill_preview else 0
    )
    total_unmatched = (bank_preview['unmatched_count'] if bank_preview else 0) + (
        bill_preview['unmatched_count'] if bill_preview else 0
    )

    noun = '银行流水' if scope == 'bank' else '承兑汇票' if scope == 'bills' else '银行流水和承兑汇票'
    link = '/finance?section=bills' if scope == 'bills' else '/finance?section=bank'
    if not total_ready:
        notes = []
        if total_doubt:
            notes.append(f'有 {total_doubt} 笔存在疑点（如账号差异或多重组合）需人工核对')
        if total_pending:
            notes.append(f'有 {total_pending} 笔应付需先确认付款对账单')
        if total_manual:
            notes.append(f'已跳过 {total_manual} 笔人工撤销记录')
        ai_tip = '；若需识别代付、简称、摘要语义或部分收付款，可直接说「用 AI 智能对账」' if total_unmatched else ''
        extra = f'；{"，".join(notes)}{ai_tip}，请到[收付款页面]({link})查看。' if (notes or ai_tip) else '。'
        return f'当前没有可直接自动匹配的确定{noun}{extra}'

    lines = []
    bank_snap, bill_snap, combo_snap = [], [], []

    def include(block, snapshots, snapshot):
        if len('\n'.join([*lines, block])) <= DETAIL_LIMIT - 360:
            lines.append(block)
            snapshots.append(snapshot)

    for tag, records, snapshots in [('流水', bank_ready, bank_snap), ('票据', bill_ready, bill_snap)]:
        for row in records:
            include(
                f'• [{tag}] {row["date"]} {row["counterparty"] or "无户名"} {row["amount"]} 元\n→ {row["label"]}',
                snapshots,
                _snapshot(row),
            )
    for row in combo_ready:
        include(
            f'• [联合结算] {row["partner_name"]} 合计 {row["total"]} 元\n→ {row["label"]}',
            combo_snap,
            [row['key'], row['total'], row['label']],
        )

    listed = len(lines)
    if not listed:
        return f'明细过长，没有入账。请到[收付款页面]({link})核对完整清单。'
    if total_ready > listed:
        lines.append(f'另有 {total_ready - listed} 笔确定记录未展开，请到收付款页面或分批处理。')
    if total_pending:
        lines.append(f'另有 {total_pending} 笔应付已匹配到采购单或草稿对账单，确认付款对账单后可自动核销。')
    if total_doubt:
        lines.append(f'已跳过 {total_doubt} 笔存在疑点的记录（需人工核对）。')
    if total_manual:
        lines.append(f'已跳过 {total_manual} 笔人工撤销过的记录。')
    lines.append('入账后有误可在对应行随时撤销匹配、撤销内部互转或撤销票据核销。')

    payload = {'scope': scope, 'bank': bank_snap, 'bills': bill_snap, 'combos': combo_snap}
    title = f'自动匹配 {listed} 笔确定{noun}'
    offer(
        user,
        'reconcile',
        _once(user, 'reconcile', payload),
        title,
        '\n'.join(lines),
        buttons=[['ok', f'自动匹配这 {listed} 笔', 1], ['no', '先不匹配', 2]],
        payload=payload,
        link=link,
        again=True,
    )
    return '请核对下面的确定匹配清单，点确认后按你的权限入账；疑点项与人工撤销记录不会自动处理。'


def _same(user, item):
    if not has_role(user, FINANCE):
        return False
    expected_bank = item.payload.get('bank') or []
    expected_bills = item.payload.get('bills') or []
    expected_combos = item.payload.get('combos') or []
    if expected_bank:
        current = {row['id']: _snapshot(row) for row in bank_suggest.auto_preview(include_extras=False)['ready']}
        if any(current.get(entry[0]) != entry for entry in expected_bank):
            return False
    if expected_bills:
        current = {row['id']: _snapshot(row) for row in bill_suggest.auto_preview(include_extras=False)['ready']}
        if any(current.get(entry[0]) != entry for entry in expected_bills):
            return False
    if expected_combos:
        current = {
            row['key']: [row['key'], row['total'], row['label']] for row in smart_reconcile.combo_candidates()['ready']
        }
        if any(current.get(entry[0]) != entry for entry in expected_combos):
            return False
    return bool(expected_bank or expected_bills or expected_combos)


@register('reconcile', waiting=_same, visible=lambda user, item: has_role(user, FINANCE))
def _reconcile(user, item, button, words, key):
    if button == 'no':
        return '好的，一笔都没有匹配。'
    if not has_role(user, FINANCE):
        return '银行流水和承兑汇票自动匹配由财务或管理员办理。'
    if not _same(user, item):
        return '这些流水或票据的状态已经变化，没有入账，请重新查看后再匹配。'

    bank_ids = [entry[0] for entry in item.payload.get('bank') or []]
    bill_ids = [entry[0] for entry in item.payload.get('bills') or []]
    combo_keys = [entry[0] for entry in item.payload.get('combos') or []]
    done_parts, skipped_count, failed_reasons = [], 0, []

    if bank_ids:
        res = bank_suggest.auto_apply(
            user,
            f'{key}:bank',
            {'ids': bank_ids, 'reason': '小岗助手自动匹配入账'},
            expected={entry[0]: entry[-1] for entry in item.payload['bank']},
        )
        if res['count']:
            done_parts.append(f'{res["count"]} 笔银行流水')
        skipped_count += len(res['skipped'])
        failed_reasons.extend(row['reason'] for row in res['failed'])
    if bill_ids:
        res = bill_suggest.auto_apply(
            user,
            f'{key}:bills',
            {'ids': bill_ids, 'reason': '小岗助手自动匹配核销'},
            expected={entry[0]: entry[-1] for entry in item.payload['bills']},
        )
        if res['count']:
            done_parts.append(f'{res["count"]} 张承兑汇票')
        skipped_count += len(res['skipped'])
        failed_reasons.extend(row['reason'] for row in res['failed'])
    if combo_keys:
        res = smart_reconcile.apply_combos(
            user, f'{key}:combos', {'keys': combo_keys, 'reason': '小岗助手联合结算核销'}
        )
        if res['count']:
            done_parts.append(f'{res["count"]} 组联合结算')
        failed_reasons.extend(row['reason'] for row in res['failed'])

    parts = [f'已自动匹配 {"、".join(done_parts)}' if done_parts else '没有入账新的记录']
    if skipped_count:
        parts.append(f'{skipped_count} 笔存在疑点已留给人工核对')
    if failed_reasons:
        parts.append(f'未入账原因：{"；".join(dict.fromkeys(failed_reasons))}'[:300])
    return '；'.join(parts) + '。如有误可在对应行随时撤销。'


def _pack_ai_item(row):
    return {
        'source_kind': row['source_kind'],
        'source_id': row['source_id'],
        'remaining': row['remaining'],
        'action': row['action'],
        'target': row.get('target'),
        'kind': row.get('kind', ''),
        'amount_to_apply': row.get('amount_to_apply', ''),
        'items': row.get('items') or [],
        'reason': f'{row["match_type"]}：{row["reason"]}',
        'clean': bool(row.get('default_checked')),
    }


def _visible_ai_rows(rows):
    # 卡片标题和按钮的笔数必须与能看到的完整建议一致，分摊超过三项也要列全。
    confidence = {'high': '高置信', 'medium': '中置信', 'low': '低置信'}
    visible, blocks = [], []
    for row in rows:
        n = len(visible) + 1
        source = '流水' if row['source_kind'] == 'bank' else '票据'
        who = row['counterparty'] or '无户名'
        target = row.get('items') or []
        lines = [
            f'{n}. {source} · {row["date"]} · {who}',
            f'待匹配 ¥{row["remaining"]} · {confidence.get(row["confidence"], "待核")} · {row["match_type"]}',
        ]
        if target:
            lines.extend(f'→ {part["label"]} · ¥{part["amount"]}' for part in target)
        else:
            lines.append(f'→ {row["label"]}')
        lines.append(f'依据：{row["reason"]}')
        lines.extend(f'⚠️ 第 {n} 笔（{who}） {warn}' for warn in row.get('warnings') or [])
        block = '\n'.join(lines)
        # 预留底部操作说明和待核记录提示。省略的行不送到确认接口。
        if len('\n\n'.join([*blocks, block])) > DETAIL_LIMIT - 360:
            continue
        visible.append(row)
        blocks.append(block)
    return visible, blocks


def ai_request(user, words, *, cursor='', scope=None):
    """财务用 AI 智能对账：分析未匹配流水与承兑汇票，出带风险提醒的确认卡片，确认后按本人权限入账。"""
    if not has_role(user, FINANCE):
        return 'AI 智能对账由财务或管理员办理，请找财务处理。'
    scope = scope or _scope(words)
    result = smart_reconcile.ai_analyze(
        user, {'scope': scope, 'limit': AI_CARD_LIMIT, **({'cursor': cursor} if cursor else {})}
    )
    return offer_analysis(user, scope, result)


def offer_analysis(user, scope, result, *, scheduled=None, analyzed_at=None):
    from .talk import _once

    link = '/finance?section=bills' if scope == 'bills' else '/finance?section=bank'
    if not result['ai_ready']:
        return f'{result["message"]} 确定规则匹配的流水与票据仍可直接说「自动匹配银行流水」处理。'

    more = None if scheduled else result.get('next_cursor')
    held = result.get('registered_review', 0)
    review = f'另有 {held} 笔已登记收付款需核对原记录，未送模型。' if held else ''
    suggestions = result['suggestions']
    executable = [row for row in suggestions if row.get('executable')]
    advisory = [row for row in suggestions if not row.get('executable')]
    if not executable:
        if scheduled and advisory:
            hints = []
            pending = []
            for row in advisory:
                hint = f'• {row["date"]} {row["counterparty"]} ¥{row["remaining"]}\n{row["label"]}'
                if len('\n\n'.join([*hints, hint])) > DETAIL_LIMIT - 100:
                    break
                hints.append(hint)
                pending.append({k: row[k] for k in ('source_kind', 'source_id', 'remaining')})
            if hints:
                payload = {
                    'scope': scope,
                    'fund_review': scheduled,
                    'analyzed_at': analyzed_at,
                    'items': [],
                    'review': pending,
                }
                offer(
                    user,
                    'ai_reconcile',
                    _once(user, 'ai_reconcile', payload),
                    f'{len(pending)} 笔资金需核对原单',
                    '\n\n'.join(hints) + '\n\n仅提示，不入账。',
                    buttons=[['no', '知道了', 1]],
                    payload=payload,
                    link=link,
                )
            return '本批只提示核对原单，没有入账。'
        if more:
            payload = {'scope': scope, 'cursor': more, 'items': []}
            offer(
                user,
                'ai_reconcile',
                _once(user, 'ai_reconcile', payload),
                '本批没有可直接核销的建议',
                '\n'.join(
                    filter(
                        None,
                        [
                            result['message'],
                            review,
                            *[f'• {row["counterparty"]} {row["label"]}' for row in advisory[:4]],
                        ],
                    )
                ),
                buttons=[['next', '分析下一批', 1], ['no', '结束', 2]],
                payload=payload,
                link=link,
                again=True,
            )
            return '本批没有入账，可点卡片继续分析。'
        if advisory:
            hints = [f'• {row["counterparty"]} {row["remaining"]} 元：{row["label"]}' for row in advisory[:5]]
            return (
                f'AI 分析了 {result["analyzed_count"]} 条未匹配记录，暂没有可直接入账的建议，请先复核原单余额或付款对账单：\n'
                + '\n'.join(hints)
                + f'\n请到[收付款页面]({link})处理。'
            )
        return f'{result["message"]}{review} 请到[收付款页面]({link})人工核对。'

    visible, blocks = _visible_ai_rows(executable)
    if not visible:
        return f'建议明细过长，没有入账。请到[收付款页面]({link})核对完整分摊。'
    lines = ['\n\n'.join(blocks), '']
    if len(visible) < len(executable):
        lines.append(f'另有 {len(executable) - len(visible)} 笔明细较长，未包含在本次确认中，请到收付款页面核对。')
    if advisory:
        lines.append(f'另有 {len(advisory)} 笔需核对原单余额或付款对账单。')
    lines.append('请逐笔核对金额与去向。确认后才入账。')

    packed = [_pack_ai_item(row) for row in visible]
    clean_count = sum(1 for row in packed if row['clean'])
    total = len(packed)
    if 0 < clean_count < total:
        buttons = [
            ['ok_clean', f'仅确认 {clean_count} 笔高置信无风险项', 1],
            ['ok', f'确认全部 {total} 笔 AI 建议', 2],
            ['no', '先不入账', 3],
        ]
    else:
        buttons = [['ok', f'确认入账这 {total} 笔 AI 建议', 1], ['no', '先不入账', 2]]

    if review:
        lines.append(review)
    if more:
        buttons.append(['next', '暂缓看下一批', 2])
        lines.append('点「暂缓看下一批」将跳过本批，保留原记录，不入账。')
    payload = {'scope': scope, 'items': packed, **({'cursor': more} if more else {})}
    if scheduled:
        payload['fund_review'] = scheduled
        payload['analyzed_at'] = analyzed_at
    offer(
        user,
        'ai_reconcile',
        _once(user, 'ai_reconcile', payload),
        f'AI 智能对账建议（{total} 笔）',
        '\n'.join(lines),
        buttons=buttons,
        payload=payload,
        link=link,
        again=True,
    )
    return 'AI 已完成分析并通过服务端余额与对账单校验，请仔细核对下方建议与风险提醒，点击确认后才入账。'


def _ai_visible(user, item):
    if not user.is_active or not has_role(user, FINANCE):
        return False
    if version := item.payload.get('fund_review'):
        from ..autopilot.fund_review import card_version

        return version == card_version(user)
    return True


def _ai_same(user, item):
    if not has_role(user, FINANCE):
        return False
    rows = item.payload.get('items') or item.payload.get('review') or []
    if not rows:
        from datetime import timedelta

        from django.utils import timezone

        return bool(item.payload.get('cursor')) and item.updated_at > timezone.now() - timedelta(hours=1)
    started = None
    if item.payload.get('fund_review'):
        from datetime import datetime

        from ..autopilot.fund_review import still_pending

        started = datetime.fromisoformat(item.payload['analyzed_at'])
        if not _ai_visible(user, item) or not still_pending(rows, started):
            return False
    for row in rows:
        expected = Decimal(str(row['remaining']))
        if row['source_kind'] == 'bank':
            source = BankRecord.objects.filter(pk=row['source_id'], void_reason='', needs_review=False).first()
            remaining = banking.remaining
        else:
            source = AcceptanceBill.objects.filter(pk=row['source_id'], void_reason='').first()
            remaining = bills.remaining
        if source is None or remaining(source) != expected:
            return False
        if started and (source.updated_at > started or smart_reconcile._registered_or_held(source, row['source_kind'])):
            return False
    return True


def _after_analysis(user, item, button):
    from .talk import _once

    cursor = item.payload.get('cursor')
    if not cursor or not has_role(user, FINANCE):
        return ''
    scope = item.payload['scope']
    if button == 'next':
        return ai_request(user, '', cursor=cursor, scope=scope)
    if button in {'ok', 'ok_clean'}:
        payload = {'scope': scope, 'cursor': cursor, 'items': []}
        offer(
            user,
            'ai_reconcile',
            _once(user, 'ai_reconcile', payload),
            '还有下一批待核对记录',
            '可继续分析剩余流水或票据。未确认的建议不会自动入账。',
            buttons=[['next', '分析下一批', 1], ['no', '结束', 2]],
            payload=payload,
            link='/finance?section=bills' if scope == 'bills' else '/finance?section=bank',
            again=True,
        )
    return ''


@register('ai_reconcile', waiting=_ai_same, visible=_ai_visible, after=_after_analysis)
def _ai_reconcile(user, item, button, words, key):
    if button == 'next':
        return '本批已暂缓，没有入账。' if item.payload.get('items') else '继续分析下一批。'
    if not item.payload.get('items'):
        return '已结束本次分析。'
    if button == 'no':
        return '好的，AI 建议一笔都没有入账。'
    if not has_role(user, FINANCE):
        return 'AI 智能对账由财务或管理员办理。'
    if not _ai_same(user, item):
        return '这些流水或票据的余额已经变化，没有入账，请重新发起 AI 智能对账。'

    rows = item.payload.get('items') or []
    chosen = [row for row in rows if row.get('clean')] if button == 'ok_clean' else rows
    if not chosen:
        return '没有可确认的 AI 建议。'

    apply_items = [
        {
            'source_kind': row['source_kind'],
            'source_id': row['source_id'],
            'remaining': row['remaining'],
            'action': row['action'],
            'target': row.get('target'),
            'kind': row.get('kind', ''),
            'amount_to_apply': row.get('amount_to_apply', ''),
            'items': row.get('items') or [],
            'reason': row.get('reason', ''),
        }
        for row in chosen
    ]
    res = smart_reconcile.apply_ai(user, f'{key}:ai', {'items': apply_items, 'reason': '小岗 AI 智能对账确认'})
    parts = [f'已按 AI 建议确认入账 {res["count"]} 笔' if res['count'] else '没有入账新的记录']
    if res['failed']:
        reasons = '；'.join(dict.fromkeys(row['reason'] for row in res['failed']))
        parts.append(f'{len(res["failed"])} 笔未入账：{reasons}'[:300])
    if res['count']:
        parts.append('已记录确认过的代付或简称。有误可在对应行撤销。')
    return '\n'.join(parts)


INVOICE_WORDS = re.compile(
    r'(?:帮我|请|把)?(?:用)?(?:AI|智能)?(?:自动|批量|一键)?'
    r'(?:(?:匹配|关联|核对)(?:全部|未关联|历史|存量)?发票|(?:全部|未关联|历史|存量)?发票(?:自动|智能|批量)?(?:匹配|关联|归属))'
    r'(?:一下|到原单|到单据)?[。！!]*',
    re.I,
)


def spoken_invoices(user, words):
    compact = re.sub(r'\s', '', words)
    if compact.rstrip('。！!') in ('发票查账期', '核对发票账期'):
        from .. import invoices

        if not user.is_active or not has_role(user, FINANCE):
            return '发票账期核对仅限财务或管理员使用。'
        report = invoices.match_suggestions(user)
        exact = [r for r in report['results'] if r.get('period_check')]
        pending = [r for r in report['unmatched'] if r.get('billing_month') or r['category'] == '采购账期待核']
        lines = [f'进项发票 · 月度对账\n按月匹配 {len(exact)} 张，账期待核 {len(pending)} 张。']
        for row in (exact + pending)[:5]:
            basis = row.get('basis') or row['action_hint']
            lines.append(f'{row["partner_name"]} · {row["invoice_number"]}\n¥{row["amount"]} · {basis}')
        lines.append('本次只读核对。说“匹配历史发票”可查看关联建议，或打开[发票台账](/finance?section=invoices)。')
        return '\n\n'.join(lines)
    if compact.rstrip('。！!') in ('发票查采购单', '发票缺单'):
        from .. import invoices

        if not user.is_active or not has_role(user, FINANCE):
            return '发票查采购单仅限财务或管理员使用。'
        rows = invoices.match_suggestions(user)['unmatched']
        groups = invoices.purchase_gaps(rows)
        count = sum(bool(row.get('missing_pos')) for row in rows)
        lines = [f'进项发票 · 采购单号待查\n{count} 张票涉及 {len(groups)} 组供应商和单号。']
        for g in groups[:5]:
            numbers = g['numbers']
            lines.append(
                f'{g["supplier"]} · {g["code"]}\n{g["status"]} · {len(numbers)} 张票\n'
                + '、'.join(numbers[:3])
                + ('…' if len(numbers) > 3 else '')
            )
        lines.append('仅核对原号，勿重复建单或付款。完整清单见[发票台账](/finance?section=invoices)的「自动匹配」。')
        return '\n\n'.join(lines)
    if compact.rstrip('。！!') in ('报销查发票', '报销发票核对', '核对报销发票', '报销缺票'):
        from .. import invoice_claims, invoices

        if not user.is_active or not has_role(user, FINANCE):
            return '报销与进项台账核对仅限财务或管理员使用。'
        issues = []
        paid = invoice_claims.paid_review(invoices.expense_sources(), issues=issues)
        conflicts = [r for r in paid.values() if r['conflict']]
        lines = [
            f'已核付报销 · 进项票核对\n逐票吻合 {len(paid)} 张，其中另有入账依据 {len(conflicts)} 张。\n已导入部分或全部票据、尚未核齐的报销单 {len(issues)} 张。'
        ]
        lines.extend(f'{r["claim"]} · {r["invoice_number"]}\n另有采购或费用记录，请先核实。' for r in conflicts[:4])
        for row in issues[:5]:
            missing = '、'.join(row['missing'][:3])
            lines.append(
                f'{row["claim"]} · {row["reason"]}'
                + (f'\n缺票 {len(row["missing"])} 张，含 {missing}' if missing else '')
            )
        lines.append('只读核对，不新增费用。完整清单见[发票台账](/finance?section=invoices)的「自动匹配」。')
        return '\n\n'.join(lines)
    if compact.rstrip('。！!') in ('发票查流水', '核对发票流水', '发票与流水核对'):
        from .. import invoice_funds, invoices

        if not has_role(user, FINANCE):
            return '发票与流水核对仅限财务或管理员使用。'
        rows = invoices.waiting_rows()
        hints = invoice_funds.index(user, rows)
        lines = [
            f'待归单发票 {len(rows)} 张。',
            invoice_funds.summary([{'funds': h} for h in hints.values()]) or '暂无同户名、同方向且同额的有效流水。',
        ]
        for inv in sorted(rows, key=lambda row: not hints.get(row.pk, {}).get('distributions')):
            hint = hints.get(inv.pk, {})
            if hint.get('label'):
                line = f'{inv.invoice_number} · ¥{inv.amount:.2f}\n{hint["label"]}'
                parts = hint.get('distributions', [])
                for part in parts[:3]:
                    line += f'\n  {part["order"] or part["project"]} · 核销 ¥{part["amount"]}'
                    if part['has_invoice']:
                        line += ' · 原款项已有票'
                if len(parts) > 3:
                    line += f'\n  另有 {len(parts) - 3} 笔，详见发票台账。'
                if len(lines) >= 10 or len('\n'.join(lines)) + len(line) > DETAIL_LIMIT - 160:
                    lines.append('其余线索请在自动匹配中筛选。')
                    break
                lines.append(line)
        lines.append('[查看发票台账](/finance?section=invoices)')
        return '\n\n'.join(lines)
    if not INVOICE_WORDS.fullmatch(compact):
        return ''
    return invoice_request(user, use_ai=bool(re.search(AI_WORDS, compact, re.I)))


def invoice_request(user, *, use_ai=False, completed=()):
    """网页、企微复用台账建议。只确认用户能看到的整张原票，费用另行核对。"""
    from .. import invoice_ai

    if not has_role(user, FINANCE):
        return '发票关联由财务或管理员在收付款 → 发票台账办理。'
    report = invoice_ai.analyze(user, {'use_ai': use_ai, 'completed': list(completed)})
    return offer_invoices(user, report, use_ai=use_ai, completed=completed)


def offer_invoices(user, report, *, use_ai=False, completed=(), scheduled=None):
    from .. import invoice_ai
    from .talk import _once

    meta = report['ai']
    lines, visible = [], []
    proposals = [row for row in report['results'] if row['action'] != 'company_expense']
    expenses = len(report['results']) - len(proposals)
    # 先展示本次调用模型才得到的建议，避免翻页时反复请求相同票据。
    proposals.sort(key=lambda row: row['source'] != 'ai')
    for row in proposals:
        model = row['source'] == 'ai'
        target = row.get('parts') or [
            ' · '.join(filter(None, [row['target_code'], row['target_name'], row.get('entry_title')]))
        ]
        block = '\n'.join(
            [
                f'{len(visible) + 1}. {row["direction_label"]} {row["invoice_number"]} · ¥{row["amount"]}',
                f'{row["invoice_date"]} · {row["partner_name"]}',
                *[f'→ {part}' for part in target],
                ('模型建议，请复核：' if model else '依据：') + row['basis'],
                *([f'流水线索（仅供核对）：{row["funds"]["label"]}'] if row.get('funds', {}).get('label') else []),
            ]
        )
        if len(visible) >= 10 or len('\n\n'.join([*lines, block])) > DETAIL_LIMIT - 420:
            continue
        lines.append(block)
        visible.append(row)
    notices = ['只关联原票，不登记收付款或费用。']
    if expenses:
        notices.append(f'{expenses} 张可能属于公司费用，请到发票台账核实原凭证。')
    if len(proposals) > len(visible):
        notices.append(f'另有 {len(proposals) - len(visible)} 张不在确认范围，请到发票台账查看。')
    if report['unmatched']:
        from collections import Counter

        from .. import invoice_funds

        if summary := invoice_funds.summary(report['unmatched']):
            notices.append(summary)
        counts = Counter(row.get('category') for row in report['unmatched'] if row.get('category'))
        notices.append(f'{len(report["unmatched"])} 张尚未匹配，暂不关联。')
        if counts:
            notices.append(' · '.join(f'{label} {n} 张' for label, n in counts.most_common()))
            notices.append('在发票台账点「自动匹配」可查看待核原因、单票差额和处理建议。')
    if use_ai and (meta['error'] or meta['retry'] or not meta['ready']):
        notices.append('模型未就绪或有结果缺失，请到发票台账重试。')
    more = not scheduled and bool(
        (visible and len(proposals) > len(visible)) or (meta['pending'] and meta['completed'] and not meta['retry'])
    )
    if not visible and not more:
        return '没有可直接关联的发票。\n' + '\n'.join(notices) + '\n[查看发票台账](/finance?section=invoices)'
    actions = [{**invoice_ai.confirm_item(row), 'preview': row['preview']} for row in visible]
    rule_ids = [row['invoice'] for row in visible if row['source'] == 'rule']
    payload = {'items': actions, 'rules': rule_ids}
    if scheduled:
        payload['filing'] = scheduled
        notices.insert(0, '自动巡检发现的模型建议，未写入台账。')
    buttons = []
    if visible:
        if 0 < len(rule_ids) < len(visible):
            buttons.append(['rules', f'仅规则{len(rule_ids)}张', 1])
        buttons.append(['ok', f'关联这{len(visible)}张', 2 if len(rule_ids) < len(visible) else 1])
    if more:
        payload['use_ai'] = use_ai
        payload['completed'] = sorted({*completed, *meta['completed'], *[row['invoice'] for row in visible]})
        buttons.append(['next', '暂缓看下一批' if visible else '分析下一批', 2])
    buttons.append(['no', '结束', 3])
    detail = '\n\n'.join([*lines, '\n'.join(notices)])
    offer(
        user,
        'invoice_link',
        _once(user, 'invoice_link', payload),
        f'发票归属核对 · {len(visible)} 张',
        detail,
        buttons=buttons,
        payload=payload,
        link='/finance?section=invoices',
        again=True,
    )
    return '请核对票号、金额和关联单据。确认后整批保存。' if visible else '本批没有可直接关联的发票。'


def _invoice_visible(user, item):
    if not user.is_active or not has_role(user, FINANCE):
        return False
    if version := item.payload.get('filing'):
        from ..autopilot.filing import card_version

        return version == card_version(user)
    return True


def _invoice_current(user, item):
    from .. import invoice_ai, invoice_funds, invoices

    if not has_role(user, FINANCE):
        return False
    rows = item.payload.get('items') or []
    if not rows:
        return bool(item.payload.get('completed'))
    pending = (
        invoices.waiting_invoices()
        .filter(pk__in=[row['invoice'] for row in rows])
        .select_related('partner', 'created_by')
    )
    live = {inv.pk: inv for inv in pending}
    evidence = invoice_funds.index(user, live.values())
    return all(
        row['invoice'] in live
        and row['preview'] == invoice_ai.preview_id(user, live[row['invoice']], row, evidence_map=evidence)
        for row in rows
    )


def _after_invoices(user, item, button):
    completed = item.payload.get('completed')
    if button == 'next' and completed:
        return invoice_request(user, use_ai=item.payload.get('use_ai', False), completed=completed)
    if button in ('ok', 'rules') and completed and has_role(user, FINANCE):
        from .talk import _once

        payload = {'completed': completed, 'items': [], 'use_ai': item.payload.get('use_ai', False)}
        offer(
            user,
            'invoice_link',
            _once(user, 'invoice_link', payload),
            '发票还有下一批',
            '继续分析剩余发票，未选择的建议不会自动关联。',
            buttons=[['next', '分析下一批', 1], ['no', '结束', 2]],
            payload=payload,
            link='/finance?section=invoices',
            again=True,
        )
    return ''


@register('invoice_link', visible=_invoice_visible, waiting=_invoice_current, after=_after_invoices)
def _invoice_link(user, item, button, words, key):
    from .. import invoice_ai

    if button == 'no':
        return '已结束，没有关联本批发票。'
    if button == 'next':
        return '本次没有关联发票，继续分析下一批。'
    if not _invoice_current(user, item):
        return '原票已变更，没有关联，请重新匹配发票。'
    rows = item.payload['items']
    if button == 'rules':
        rows = [r for r in rows if r['invoice'] in item.payload['rules']]
    if not rows or any(r['action'] not in ('link_sale', 'link_purchase', 'allocate_purchases') for r in rows):
        return '请到发票台账核对原单。'
    result = invoice_ai.apply(user, key, {'items': rows})
    return f'已关联 {result["linked_count"]} 张原发票。\n没有新增收付款或费用。'
