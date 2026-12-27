"""一键自动匹配确定流水和承兑汇票：在聊天里预览并出确认卡片，点一下后按本人权限入账。

只调用 bank_suggest / bill_suggest 的 auto_preview 和 auto_apply，不另写匹配逻辑：
只处理 sure=True（只有一种确定对法、账号无差异、未被人工撤销）的记录；疑点项留给人工核对。
卡片发出后若原记录状态有变化，卡片作废、不入账。
"""

import re

from apps.core.permissions import FINANCE, has_role

from .. import bank_suggest, bill_suggest
from .items import offer, register

BANK_WORDS = r'银行流水|流水|回款|到账'
BILL_WORDS = r'承兑汇票|承兑|汇票|票据'
AUTO_WORDS = r'自动匹配|一键匹配|自动入账|自动核销|一键核销|自动认领'
SPOKEN = re.compile(
    rf'(?:{AUTO_WORDS})[^，。；]{{0,10}}(?:{BANK_WORDS}|{BILL_WORDS})'
    rf'|(?:{BANK_WORDS}|{BILL_WORDS})[^，。；]{{0,10}}(?:{AUTO_WORDS})'
    rf'|^(?:一键)?(?:自动匹配|自动入账|自动核销)[。！]?$'
)
NOT_ACTION = re.compile(r'怎么|如何|怎样|能不能|可以吗|为什么|是什么|规则|撤销|解除|作废|[?？]')
MOST = 20


def spoken(user, words):
    """“把确定的银行流水自动匹配了”“自动匹配承兑汇票”；问句和撤销不当成执行指令。"""
    if not SPOKEN.search(words) or NOT_ACTION.search(words):
        return ''
    return request(user, words)


def _scope(words):
    has_bank = bool(re.search(BANK_WORDS, words))
    has_bill = bool(re.search(BILL_WORDS, words))
    if has_bank and not has_bill:
        return 'bank'
    if has_bill and not has_bank:
        return 'bills'
    return 'both'


def _snapshot(preview):
    return [[row['id'], row['remaining'], row['action'], row['label']] for row in preview['ready'][:MOST]]


def request(user, words):
    from .talk import _once

    if not has_role(user, FINANCE):
        return '银行流水和承兑汇票自动匹配由财务或管理员办理，请找财务处理。'
    scope = _scope(words)
    bank_preview = bank_suggest.auto_preview() if scope in {'bank', 'both'} else None
    bill_preview = bill_suggest.auto_preview() if scope in {'bills', 'both'} else None

    bank_ready = bank_preview['ready'][:MOST] if bank_preview else []
    bill_ready = bill_preview['ready'][:MOST] if bill_preview else []
    total_ready = (bank_preview['ready_count'] if bank_preview else 0) + (
        bill_preview['ready_count'] if bill_preview else 0
    )
    total_doubt = (bank_preview['doubt_count'] if bank_preview else 0) + (
        bill_preview['doubt_count'] if bill_preview else 0
    )
    total_manual = (bank_preview['manual_count'] if bank_preview else 0) + (
        bill_preview['manual_count'] if bill_preview else 0
    )

    noun = '银行流水' if scope == 'bank' else '承兑汇票' if scope == 'bills' else '银行流水和承兑汇票'
    link = '/finance?section=bills' if scope == 'bills' else '/finance?section=bank'
    if not total_ready:
        notes = []
        if total_doubt:
            notes.append(f'有 {total_doubt} 笔存在疑点（如账号差异或多重组合）需人工核对')
        if total_manual:
            notes.append(f'已跳过 {total_manual} 笔人工撤销记录')
        extra = f'；{"，".join(notes)}，请到[收付款页面]({link})查看。' if notes else '。'
        return f'当前没有可直接自动匹配的确定{noun}{extra}'

    lines = []
    for row in bank_ready:
        lines.append(f'• [流水] {row["date"]} {row["counterparty"] or "无户名"} {row["amount"]} 元 → {row["label"]}')
    for row in bill_ready:
        lines.append(f'• [票据] {row["date"]} {row["counterparty"] or "无对手方"} {row["amount"]} 元 → {row["label"]}')

    listed = len(bank_ready) + len(bill_ready)
    if total_ready > listed:
        lines.append(f'另有 {total_ready - listed} 笔确定记录未展开，请到收付款页面或分批处理。')
    if total_doubt:
        lines.append(f'已跳过 {total_doubt} 笔存在疑点的记录（需人工核对）。')
    if total_manual:
        lines.append(f'已跳过 {total_manual} 笔人工撤销过的记录。')
    lines.append('入账后有误可在对应行随时撤销匹配、撤销内部互转或撤销票据核销。')

    bank_snap = _snapshot(bank_preview) if bank_preview else []
    bill_snap = _snapshot(bill_preview) if bill_preview else []
    payload = {'scope': scope, 'bank': bank_snap, 'bills': bill_snap}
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
    if expected_bank:
        current = {
            row['id']: [row['id'], row['remaining'], row['action'], row['label']]
            for row in bank_suggest.auto_preview()['ready']
        }
        if any(current.get(entry[0]) != entry for entry in expected_bank):
            return False
    if expected_bills:
        current = {
            row['id']: [row['id'], row['remaining'], row['action'], row['label']]
            for row in bill_suggest.auto_preview()['ready']
        }
        if any(current.get(entry[0]) != entry for entry in expected_bills):
            return False
    return bool(expected_bank or expected_bills)


@register('reconcile', waiting=_same)
def _reconcile(user, item, button, words, key):
    if button == 'no':
        return '好的，一笔都没有匹配。'
    if not has_role(user, FINANCE):
        return '银行流水和承兑汇票自动匹配由财务或管理员办理。'
    if not _same(user, item):
        return '这些流水或票据的状态已经变化，没有入账，请重新查看后再匹配。'

    bank_ids = [entry[0] for entry in item.payload.get('bank') or []]
    bill_ids = [entry[0] for entry in item.payload.get('bills') or []]
    done_parts, skipped_count, failed_reasons = [], 0, []

    if bank_ids:
        res = bank_suggest.auto_apply(user, f'{key}:bank', {'ids': bank_ids, 'reason': '小岗助手自动匹配入账'})
        if res['count']:
            done_parts.append(f'{res["count"]} 笔银行流水')
        skipped_count += len(res['skipped'])
        failed_reasons.extend(row['reason'] for row in res['failed'])
    if bill_ids:
        res = bill_suggest.auto_apply(user, f'{key}:bills', {'ids': bill_ids, 'reason': '小岗助手自动匹配核销'})
        if res['count']:
            done_parts.append(f'{res["count"]} 张承兑汇票')
        skipped_count += len(res['skipped'])
        failed_reasons.extend(row['reason'] for row in res['failed'])

    parts = [f'已自动匹配 {"、".join(done_parts)}' if done_parts else '没有入账新的记录']
    if skipped_count:
        parts.append(f'{skipped_count} 笔存在疑点已留给人工核对')
    if failed_reasons:
        parts.append(f'未入账原因：{"；".join(dict.fromkeys(failed_reasons))}'[:300])
    return '；'.join(parts) + '。如有误可在对应行随时撤销。'
