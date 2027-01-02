"""小额报销自动通过：电子票据逐张核对无误、不重复、限额以内；核付仍由财务办。"""

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.periods import mutation_lock
from apps.core.permissions import BUSINESS_CLAIM_APPROVERS

from ...models import AutoRecord, ExpenseClaim
from .. import expenses, invoice_claims, paper_reading
from ..boss_approval import exceeded
from ..common import ZERO
from .base import Option, Rule, child_key, note, options_of, reason_of, sweep


def _month_total(setting, applicant_id):
    month = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = AutoRecord.objects.filter(
        rule=setting.name, done=True, created_at__gte=month, data__applicant=applicant_id
    ).values_list('data', flat=True)
    return sum((Decimal(data['amount']) for data in rows), ZERO)


def problem(setting, claim, options):
    if claim.applicant_id == setting.actor_id:
        return '审批人就是报销人'
    if not expenses.can_approve_claim(setting.actor, claim):
        return '审批人不负责这类报销'
    if not claim.ticket_numbers or claim.ticket_total is None:
        return '没有用“拍票识别”读取发票'
    if not claim.ticket_clean:
        return '票据要人核对：不是带文字的电子发票、抬头税号对不上或有疑点'
    if claim.amount > claim.ticket_total:
        return f'报销 {claim.amount:.2f} 元，超过票面合计 {claim.ticket_total:.2f} 元'
    used = paper_reading.used_tickets(
        paper_reading.claim_numbers(claim.ticket_numbers, claim.detail), viewer=setting.actor, exclude=claim.pk
    )
    if used:
        return f'发票在 {"、".join(sorted(set(used.values())))} 里报过'
    if invoice_claims.posted(invoice_claims.numbers(claim)):
        return '原票已有入账依据，请财务核对，避免重复记账'
    if evidence_problem := invoice_claims.automatic_problem(claim):
        return evidence_problem
    limit, monthly = Decimal(options['claim_limit']), Decimal(options['month_limit'])
    if claim.amount > limit:
        return f'金额超过单张限额 {limit:.2f} 元'
    if exceeded('boss_payment_amount', claim.amount) is not None:
        return '超过总经理审批金额，要总经理批准'
    spent = _month_total(setting, claim.applicant_id)
    if spent + claim.amount > monthly:
        return f'本人本月已自动通过 {spent:.2f} 元，加上这张超过每月限额 {monthly:.2f} 元'
    return ''


def _handle(setting, pk, options):
    key, title, link = f'claim:{pk}', '', '/hr?section=claims'
    try:
        with transaction.atomic():
            mutation_lock()
            claim = ExpenseClaim.objects.select_for_update().get(pk=pk)
            if claim.status != 'submitted':
                return
            title = f'{claim.code} {claim.applicant.display_name or claim.applicant.username}：{claim.title}'
            why = problem(setting, claim, options)
            if why:
                note(setting, key, title, f'没有自动通过：{why}。', done=False, link=link)
                return
            expenses.approve_claim(
                setting.actor,
                child_key('claim', pk),
                pk,
                {'reason': '自动通过：电子票据核对无误、没有重复，在限额以内'},
            )
            note(
                setting,
                key,
                title,
                f'已自动通过，{claim.amount:.2f} 元，待财务核付。',
                done=True,
                link=link,
                data={'claim': pk, 'applicant': claim.applicant_id, 'amount': str(claim.amount)},
            )
    except Exception as exc:
        note(setting, key, title, f'没有自动通过：{reason_of(exc)}', done=False, link=link)


def run(setting):
    options = options_of(setting, RULE)
    # 自动通过后又被财务退回的，改完由人审。
    finished = AutoRecord.objects.filter(rule=setting.name, done=True).values_list('data__claim', flat=True)
    waiting = list(
        ExpenseClaim.objects.filter(status='submitted', updated_at__gte=setting.since)
        .exclude(pk__in=list(finished))
        .order_by('pk')
        .values_list('pk', flat=True)
    )
    for pk in waiting:
        _handle(setting, pk, options)
    sweep(setting, [f'claim:{pk}' for pk in waiting])


RULE = Rule(
    name='claim',
    label='小额报销自动通过',
    brief='限额以内、票据齐全的电子发票报销，自动通过审核',
    about='用“拍票识别”读取的电子发票，抬头税号是本公司、每张都有号码、没有报过、报销额不超过票面合计，每份识别原件已上传、现有进项票逐张相符，并且在限额以内的自动通过审核，付款仍由财务办。照片、扫描件和没有号码的票要人审。系统不能到税务局查验真伪。要先在公司资料里填好税号。',
    actor_label='以谁的名义审核',
    roles=frozenset(BUSINESS_CLAIM_APPROVERS),
    run=run,
    options={
        'claim_limit': Option('单张限额（元）', 'amount', '500.00'),
        'month_limit': Option('每人每月限额（元）', 'amount', '2000.00'),
    },
)
