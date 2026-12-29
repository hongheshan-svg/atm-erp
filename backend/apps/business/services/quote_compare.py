"""多源供应商报价单 / 微信聊天报价文字 AI 横向比价与批量登记服务。

支持一次性上传多家供应商的 PDF / Excel / 照片报价单，或直接粘贴微信里的供应商文字报价，
自动对齐到询价单明细、统一含税口径、对比总价与交期并计算拆分授标节约额；确认后走 inquiries.quote 写入。
"""

import hashlib
import math
from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.core import ai
from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.permissions import PURCHASERS, require_project, require_role

from ..models import Inquiry, Partner
from . import buy_kinds, inquiries, quote_reading
from . import supplier_documents as sdocs
from .common import ZERO, fields, identity, price_text, rounded, text
from .paper_reading import _key, _object, _same_supplier
from .supplier_score import supplier_grades

MAX_SOURCES = 6

TEXT_QUOTE_RULES = (
    '你负责把采购粘贴的一段供应商微信/邮件报价文字整理为结构化报价单，供系统与询价明细比对。\n'
    '1. 原样提取供应商名称、含税/未税说明、税率、整单交期及每行物料名称、规格、数量、单价、交期；不要自行换算含税未税。\n'
    '2. 没有提到的字段填空字符串。'
)
TEXT_QUOTE_SCHEMA = _object(
    quote_reading.HEAD,
    lines={'type': 'array', 'items': _object(quote_reading.LINE)},
)


def _resolve_supplier(explicit_id, read_name, partners):
    if explicit_id not in (None, ''):
        pk = identity(explicit_id, 'supplier')
        found = next((p for p in partners if p.pk == pk), None)
        if not found:
            raise ValidationError({'supplier': '所选供应商不存在或未启用。'})
        return found
    if read_name:
        matches = [p for p in partners if _same_supplier(read_name, p.name)]
        exact = [p for p in matches if _key(p.name) == _key(read_name)]
        chosen = exact if len(exact) == 1 else (matches if len(matches) == 1 else [])
        if chosen:
            return chosen[0]
    return None


def _parse_text_quote(actor, supplier_hint, content, inquiry_lines):
    ref_items = [f'{ln.item.name} {ln.item.specification}'.strip() for ln in inquiry_lines[:50]]
    prompt = f'供应商提示：{supplier_hint}\n询价物料参考：{ref_items}\n报价原文：\n{content[:6000]}'
    ans = ai.ask(
        TEXT_QUOTE_RULES,
        [prompt],
        TEXT_QUOTE_SCHEMA,
        actor=actor,
        purpose='supplier-quote',
    )[0]
    head = {k: str(ans.get(k) or '').strip() for k in quote_reading.HEAD}
    if head.get('currency', '').upper() in {'CNY', 'RMB', '人民币', '元', '￥', '¥'}:
        head['currency'] = ''
    if supplier_hint and not head.get('supplier'):
        head['supplier'] = supplier_hint
    rows = [
        {**{k: str(r.get(k) or '').strip() for k in quote_reading.LINE}, 'row': idx, 'doubt': ''}
        for idx, r in enumerate(ans.get('lines') or [], 1)
        if any(str(r.get(k) or '').strip() for k in ('name', 'code', 'specification'))
    ]
    return sdocs.Read(rows=rows, head=head, by='document', scanned=False, provider=ai.status()['name'])


def compare_sources(actor, inquiry_id, uploads=(), text_quotes=(), supplier_ids=()):
    """解析多份报价文件或聊天报价文字，生成跨供应商横向比价矩阵与最优授标建议。"""
    require_role(actor, PURCHASERS)
    inquiry = get_object_or_404(Inquiry.objects.select_related('project'), pk=identity(inquiry_id, 'inquiry'))
    require_project(actor, inquiry.project, PURCHASERS)
    buy_kinds.require_purchase(actor, inquiry)
    if inquiry.status != 'open':
        raise Conflict('该询价单已定标或取消，不能再导入比价。')

    total_inputs = len(uploads) + len(text_quotes)
    if total_inputs == 0:
        raise ValidationError('请至少上传一份供应商报价单或粘贴一段报价文字。')
    if total_inputs > MAX_SOURCES:
        raise ValidationError(f'单次横向比价最多同时解析 {MAX_SOURCES} 家供应商报价。')

    inquiry_lines = list(inquiry.lines.select_related('item').order_by('pk'))
    partners = list(Partner.objects.filter(is_active=True, kind__in=['supplier', 'both']).order_by('pk'))

    parsed_suppliers = []
    for idx, upload in enumerate(uploads):
        sup_hint = supplier_ids[idx] if idx < len(supplier_ids) else None
        read_res = quote_reading.read_file(actor, upload)
        parsed_suppliers.append((sup_hint, getattr(upload, 'name', f'文件{idx + 1}'), read_res))

    for idx, tq in enumerate(text_quotes):
        if not isinstance(tq, dict):
            raise ValidationError({'text_quotes': {idx: '格式错误。'}})
        content = str(tq.get('content') or '').strip()
        if not content:
            continue
        sup_hint = tq.get('supplier')
        sup_name = str(tq.get('supplier_name') or '').strip()
        try:
            read_res = _parse_text_quote(actor, sup_name, content, inquiry_lines)
        except ai.AIError as exc:
            raise ValidationError(exc.message) from exc
        parsed_suppliers.append((sup_hint, sup_name or f'文字报价{idx + 1}', read_res))

    supplier_cards = []
    matched_partner_ids = set()
    for sup_hint, source_label, read_res in parsed_suppliers:
        basis, lines, unmatched, missing = quote_reading._lines(read_res, inquiry_lines)
        head = read_res.head
        sup_obj = _resolve_supplier(sup_hint, head.get('supplier', ''), partners)
        if sup_obj:
            matched_partner_ids.add(sup_obj.pk)
        lead_days, _ = quote_reading._lead(head.get('lead_time'), head.get('lead_header', ''))
        if lead_days is None:
            row_days = [
                d
                for d, _ in (
                    quote_reading._lead(r.get('lead_time'), head.get('lead_header', '')) for r in read_res.rows
                )
                if d is not None
            ]
            lead_days = max(row_days, default=None)

        line_map = {}
        total_amt = ZERO
        quoted_cnt = 0
        used_converted = False
        for ln in lines:
            eff_price = ln.get('price') or ln.get('converted') or ''
            is_conv = not ln.get('price') and bool(ln.get('converted'))
            if is_conv:
                used_converted = True
            dec_p = Decimal(eff_price) if eff_price else None
            inq_ln = next(x for x in inquiry_lines if x.pk == ln['line'])
            line_amt = rounded(inq_ln.quantity * dec_p) if dec_p is not None else None
            if line_amt is not None:
                total_amt += line_amt
                quoted_cnt += 1
            line_map[ln['line']] = {
                'line': ln['line'],
                'unit_price': eff_price,
                'converted_from_untaxed': is_conv,
                'formula': ln.get('formula') or '',
                'line_amount': f'{line_amt:.2f}' if line_amt is not None else None,
                'warnings': ln.get('warnings') or [],
            }

        warnings = []
        if not sup_obj:
            read_sup = head.get('supplier') or '未读出'
            warnings.append(f'未能自动唯一对应系统供应商（识别名称：{read_sup}），请在确认前选择供应商')
        if used_converted:
            warnings.append('原报价为未税价，已按报价单写明税率自动折算含税单价供比价，请复核')
        if basis == '' and quoted_cnt == 0:
            warnings.append('报价单未写明含税/未税，单价需人工确认')

        supplier_cards.append(
            {
                'source_label': source_label,
                'supplier': sup_obj.pk if sup_obj else None,
                'supplier_name': sup_obj.name if sup_obj else (head.get('supplier') or source_label),
                'supplier_read': head.get('supplier') or '',
                'basis': basis,
                'lead_days': None if lead_days is None else math.ceil(lead_days),
                'quoted_count': quoted_cnt,
                'total_lines': len(inquiry_lines),
                'complete': quoted_cnt == len(inquiry_lines) and len(inquiry_lines) > 0,
                'total_amount': f'{total_amt:.2f}' if quoted_cnt else None,
                '_total_dec': total_amt if quoted_cnt else None,
                'lines': [
                    line_map.get(il.pk, {'line': il.pk, 'unit_price': '', 'line_amount': None, 'warnings': []})
                    for il in inquiry_lines
                ],
                'unmatched_count': len(unmatched),
                'missing_count': len(missing),
                'warnings': warnings,
            }
        )

    grades = supplier_grades(matched_partner_ids) if matched_partner_ids else {}
    for card in supplier_cards:
        sid = card['supplier']
        card['grade'] = grades.get(sid, {}).get('grade', '') if sid else ''

    # 计算整单最低价、最快交期与拆单最优组合
    complete_cards = [c for c in supplier_cards if c['complete'] and c['_total_dec'] is not None]
    best_overall = min(complete_cards, key=lambda c: c['_total_dec'], default=None)
    with_lead = [c for c in supplier_cards if c['quoted_count'] > 0 and c['lead_days'] is not None]
    fastest = min(with_lead, key=lambda c: (c['lead_days'], c['_total_dec'] or ZERO), default=None)

    matrix_rows = []
    cherry_total = ZERO
    cherry_complete = True
    for idx, il in enumerate(inquiry_lines):
        offers = []
        best_p = None
        best_sup = ''
        for card in supplier_cards:
            cell = card['lines'][idx]
            up = Decimal(cell['unit_price']) if cell['unit_price'] else None
            if up is not None and (best_p is None or up < best_p):
                best_p = up
                best_sup = card['supplier_name']
            offers.append(
                {
                    'supplier': card['supplier'],
                    'supplier_name': card['supplier_name'],
                    'unit_price': cell['unit_price'],
                    'line_amount': cell['line_amount'],
                    'converted': cell.get('converted_from_untaxed', False),
                    'warnings': cell['warnings'],
                }
            )
        if best_p is not None:
            cherry_total += rounded(il.quantity * best_p)
        else:
            cherry_complete = False
        matrix_rows.append(
            {
                'line': il.pk,
                'item_code': il.item.code,
                'item_name': il.item.name,
                'specification': il.item.specification,
                'unit': il.item.unit,
                'quantity': f'{il.quantity.normalize():f}',
                'lowest_unit_price': price_text(best_p) if best_p is not None else None,
                'lowest_supplier': best_sup,
                'offers': offers,
            }
        )

    for c in supplier_cards:
        c.pop('_total_dec', None)

    savings = None
    if best_overall and cherry_complete:
        best_tot_dec = Decimal(best_overall['total_amount'])
        if best_tot_dec > cherry_total:
            savings = f'{(best_tot_dec - cherry_total):.2f}'

    return {
        'inquiry': inquiry.pk,
        'inquiry_code': inquiries.code(inquiry),
        'suppliers': supplier_cards,
        'matrix': matrix_rows,
        'recommendation': {
            'best_overall_supplier': best_overall['supplier_name'] if best_overall else None,
            'best_overall_total': best_overall['total_amount'] if best_overall else None,
            'fastest_supplier': fastest['supplier_name'] if fastest else None,
            'fastest_lead_days': fastest['lead_days'] if fastest else None,
            'cherry_pick_total': f'{cherry_total:.2f}' if cherry_complete else None,
            'split_savings': savings,
        },
    }


def register_compared_quotes(actor, key, inquiry_id, data):
    """将采购员核对确认后的多家报价一次性写入询价单。"""
    require_role(actor, PURCHASERS)
    inq_id = identity(inquiry_id, 'inquiry')
    inquiry = get_object_or_404(Inquiry.objects.select_related('project'), pk=inq_id)
    require_project(actor, inquiry.project, PURCHASERS)
    fields(data, {'quotes'})
    quotes = data.get('quotes')
    if not isinstance(quotes, list) or not 1 <= len(quotes) <= MAX_SOURCES:
        raise ValidationError({'quotes': f'请提交 1 至 {MAX_SOURCES} 家确认后的供应商报价。'})

    def execute(user):
        saved_suppliers = []
        with transaction.atomic():
            for idx, q in enumerate(quotes):
                if not isinstance(q, dict):
                    raise ValidationError({'quotes': {idx: '格式错误。'}})
                fields(q, {'supplier', 'lead_days', 'note', 'lines'})
                sup_id = identity(q.get('supplier'), 'supplier')
                sub_key = hashlib.sha256(f'{key}:q:{idx}:{sup_id}'.encode()).hexdigest()
                clean_lines = [
                    {'line': ln.get('line'), 'unit_price': ln.get('unit_price')}
                    for ln in (q.get('lines') or [])
                    if isinstance(ln, dict)
                ]
                inquiries.quote(
                    user,
                    f'ai-quote:{sub_key}',
                    inq_id,
                    {
                        'supplier': sup_id,
                        'lead_days': q.get('lead_days'),
                        'note': text(q, 'note', default='', maximum=500) or 'AI 横向比价登记',
                        'lines': clean_lines,
                    },
                )
                saved_suppliers.append(sup_id)
        return {'saved_count': len(saved_suppliers), 'suppliers': saved_suppliers}

    return perform(
        actor=actor,
        key=key,
        operation='inquiry.ai_register_quotes',
        payload={'inquiry': inq_id, 'data': data},
        authorize=lambda user: (require_role(user, PURCHASERS), require_project(user, inquiry.project, PURCHASERS)),
        execute=execute,
    )
