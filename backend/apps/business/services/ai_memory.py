"""全系统人工修正闭环记忆库：把人确认过的归类与映射沉淀为确定性规则，下次直接命中、0 Token 消耗。

存储分层（零新增表、零数据库迁移）：
1. 真实业务台账反哺：从已确认且未撤销的 BankMatch（非经营往来、公司费用类别）自动归纳对手方稳定规律；
2. 轻量配置记忆：保存在 Company(pk=1).ai_settings['learned_mappings']，每类上限 500 条（按最近更新保留），
   读取目标对象时一律重验对象仍存在且启用，防止指向已停用/已删除记录。
"""

import re
import unicodedata
from collections import Counter

from django.db import transaction

from apps.core.models import Company

from ..models import BankMatch, CompanyExpense, Item

MAX_BUCKET_SIZE = 500


def norm_text(value):
    text = unicodedata.normalize('NFKC', str(value or '')).strip().upper()
    text = re.sub(r'[×✕╳＊*]', 'X', text)
    return re.sub(r'[\s（）()\-_/\\.，、；;:："\'“”‘’\[\]【】]+', '', text)


def _load_mappings(company=None):
    comp = company or Company.objects.filter(pk=1).first()
    if not comp or not isinstance(comp.ai_settings, dict):
        return {}
    raw = comp.ai_settings.get('learned_mappings')
    return raw if isinstance(raw, dict) else {}


def _save_entry(bucket, key, payload):
    if not key:
        return
    with transaction.atomic():
        comp = Company.objects.select_for_update().filter(pk=1).first()
        if not comp:
            return
        settings = dict(comp.ai_settings or {})
        mappings = dict(settings.get('learned_mappings') or {})
        current = dict(mappings.get(bucket) or {})
        # 移到末尾保持最近更新顺序，超出上限时淘汰最早的键
        current.pop(key, None)
        current[key] = payload
        if len(current) > MAX_BUCKET_SIZE:
            overflow = len(current) - MAX_BUCKET_SIZE
            for old_key in list(current.keys())[:overflow]:
                current.pop(old_key, None)
        mappings[bucket] = current
        settings['learned_mappings'] = mappings
        comp.ai_settings = settings
        comp.save(update_fields=['ai_settings'])


def remember_bank_disposition(counterparty, disposition_type, category, title=''):
    """记住某个银行对手方户名对应的批量清淤归类（non_operating 或 company_expense）。"""
    key = norm_text(counterparty)
    if len(key) < 2:
        return
    _save_entry(
        'bank_counterparty',
        key,
        {'type': disposition_type, 'category': category, 'title': str(title or '')[:100]},
    )


def recall_bank_dispositions():
    """返回 {norm_text(counterparty): {'type': ..., 'category': ..., 'source': 'learned'|'history'}}。"""
    result = {}
    # 1. 从历史真实未冲销的 BankMatch 反哺归纳（同一对手方 100% 稳定归入同一非经营或公司费用类别）
    by_cp = {}
    live_matches = (
        BankMatch.objects.filter(
            reversal_of__isnull=True,
            reversal__isnull=True,
            bank__void_reason='',
            payment__isnull=True,
            payroll_period__isnull=True,
        )
        .select_related('bank', 'company_expense')
        .only(
            'non_operating_kind',
            'company_expense_id',
            'company_expense__category',
            'company_expense__title',
            'bank__counterparty',
        )
    )
    for bm in live_matches:
        cp_key = norm_text(bm.bank.counterparty)
        if len(cp_key) < 2:
            continue
        if bm.company_expense_id:
            tag = ('company_expense', bm.company_expense.category)
        elif bm.non_operating_kind:
            tag = ('non_operating', bm.non_operating_kind)
        else:
            continue
        by_cp.setdefault(cp_key, Counter())[tag] += 1

    for cp_key, counts in by_cp.items():
        if len(counts) == 1:
            (dtype, cat), cnt = next(iter(counts.items()))
            if cnt >= 1:
                result[cp_key] = {'type': dtype, 'category': cat, 'source': 'history', 'hits': cnt}

    # 2. 显式确认沉淀的规则覆盖在上面
    saved = _load_mappings().get('bank_counterparty') or {}
    if isinstance(saved, dict):
        for cp_key, info in saved.items():
            if not isinstance(info, dict):
                continue
            dtype, cat = info.get('type'), info.get('category')
            if dtype == 'non_operating' and cat in BankMatch.NonOperatingKind.values:
                result[cp_key] = {
                    'type': dtype,
                    'category': cat,
                    'title': info.get('title', ''),
                    'source': 'learned',
                }
            elif dtype == 'company_expense' and cat in CompanyExpense.Category.values:
                result[cp_key] = {
                    'type': dtype,
                    'category': cat,
                    'title': info.get('title', ''),
                    'source': 'learned',
                }
    return result


def remember_invoice_expense_partner(partner_id, category):
    """记住某供应商开具的无采购单进项票归属的公司费用类别（如水电、房租物业、审验服务）。"""
    if not partner_id or category not in CompanyExpense.Category.values:
        return
    _save_entry('invoice_expense_partner', str(int(partner_id)), {'category': category})


def recall_invoice_expense_partners():
    """返回 {int(partner_id): category}。"""
    saved = _load_mappings().get('invoice_expense_partner') or {}
    if not isinstance(saved, dict):
        return {}
    out = {}
    for k, v in saved.items():
        if str(k).isdigit() and isinstance(v, dict) and v.get('category') in CompanyExpense.Category.values:
            out[int(k)] = v['category']
    return out


def item_alias_key(name, specification=''):
    n_key = norm_text(name)
    s_key = norm_text(specification)
    if not n_key and not s_key:
        return ''
    return f'{n_key}||{s_key}'


def remember_item_alias(name, item_id_or_spec, item_id=None, *, spec='', specification=''):
    """记住工程师/采购确认过的「外来物料名称 + 规格 -> 系统物料 ID」映射。"""
    if item_id is None:
        target_id = item_id_or_spec
        final_spec = spec or specification
    else:
        final_spec = str(item_id_or_spec or '')
        target_id = item_id
    key = item_alias_key(name, final_spec)
    if len(key.replace('|', '')) < 2 or not target_id:
        return False
    _save_entry('item_alias', key, {'item_id': int(target_id)})
    return True


def recall_item_aliases(pairs):
    """批量查询 [(name, specification), ...] 已学习的启用物料，返回 {alias_key: Item}（单次 SQL 重验）。"""
    saved = _load_mappings().get('item_alias') or {}
    if not isinstance(saved, dict) or not saved:
        return {}
    wanted = {}
    for name, spec in pairs:
        k = item_alias_key(name, spec)
        info = saved.get(k)
        if k and isinstance(info, dict) and isinstance(info.get('item_id'), int):
            wanted[k] = info['item_id']
    if not wanted:
        return {}
    live_items = Item.objects.filter(pk__in=set(wanted.values()), is_active=True).in_bulk()
    return {k: live_items[iid] for k, iid in wanted.items() if iid in live_items}
