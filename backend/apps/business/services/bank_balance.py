"""银行流水余额核对：文件里的每一笔要首尾相接，并接上系统里这个账号已登记的流水。

每一行当作从「余额减本笔金额」走到「余额」的一步；漏导一段、删改过某一行，步子就接不上。
同一秒的几笔在银行文件里顺序可能是乱的，所以不要求文件按时间排好，只要求所有步子能连成一串。
它挡得住漏行和随手改动，挡不住把余额也一起改对的伪造文件，所以收件目录另外限定谁能放文件。
"""

from collections import Counter, namedtuple
from datetime import datetime
from decimal import Decimal

from rest_framework.exceptions import ValidationError

from ..models import BankRecord
from .bank_import import fingerprint

OK, FIRST, GAP = 'ok', 'first', 'gap'
Step = namedtuple('Step', 'opening closing stamp row')


def _step(amount, source, row=None):
    closing = Decimal(source['balance'])
    return Step(closing - Decimal(amount), closing, datetime.strptime(source['timestamp'], '%Y-%m-%d %H:%M:%S'), row)


def check(records):
    """核对 bank_import 的预览行，返回 (结论, 说明)。

    ok：文件内部连贯，也接上了已登记的流水；first：内部连贯，但该账号还没有可比的流水；gap：接不上。
    """
    steps = [_step(record['data']['amount'], record['source'], record['row']) for record in records]
    span = _chain(steps)
    if span is None:
        row = _first_break(steps).row
        return GAP, f'第 {row} 行的余额和相邻的一笔接不上，文件可能漏了行或被改过'
    opening, closing = span
    first, last = min(step.stamp for step in steps), max(step.stamp for step in steps)
    others = _registered(records, first.date(), last.date())
    inside = sorted(step.stamp for step in others if first < step.stamp < last)
    if inside:
        return GAP, f'系统里 {inside[0]:%Y-%m-%d} 起有 {len(inside)} 笔已登记的流水不在这份文件里，文件可能不完整'
    before = _nearest([step for step in others if step.stamp <= first], max)
    after = _nearest([step for step in others if step.stamp >= last and step not in before], min)
    if before and opening not in {step.closing for step in before}:
        prior = before[-1]
        return GAP, (
            f'系统里上一笔（{prior.stamp:%Y-%m-%d}）余额 {prior.closing:,.2f}，这份文件从 {opening:,.2f} 开始，'
            f'差 {opening - prior.closing:,.2f}，中间可能漏了一段'
        )
    if after and closing not in {step.opening for step in after}:
        following = after[0]
        return GAP, (
            f'这份文件最后余额 {closing:,.2f}，系统里下一笔（{following.stamp:%Y-%m-%d}）从 {following.opening:,.2f} 开始，'
            f'差 {following.opening - closing:,.2f}；补更早的流水请从紧挨着已登记的那一段补起'
        )
    if before or after:
        return OK, ''
    return FIRST, '这是该账号的第一份流水，期初余额没有可以核对的记录'


def _registered(records, start, end):
    """该账号已登记、不在这份文件里的流水：文件日期范围内的全部，加上前后各最近的一天。"""
    mine = {record['fingerprint'] for record in records}
    known = BankRecord.objects.filter(account=records[0]['data']['account'], void_reason='').order_by('pk')
    earlier = known.filter(date__lt=start).order_by('-date').values_list('date', flat=True).first()
    later = known.filter(date__gt=end).order_by('date').values_list('date', flat=True).first()
    steps = []
    for bank in known.filter(date__gte=earlier or start, date__lte=later or end).only('account', 'amount', 'source'):
        try:
            if fingerprint(bank.account, bank.amount, bank.source) not in mine:
                steps.append(_step(bank.amount, bank.source))
        except (KeyError, TypeError, ValueError, ValidationError):
            continue  # 手工登记的流水没有银行余额，没有可比的内容。
    return steps


def _nearest(steps, pick):
    stamp = pick((step.stamp for step in steps), default=None)
    return [step for step in steps if step.stamp == stamp]


def _chain(steps):
    """所有步子能否连成一串：能则返回 (期初余额, 期末余额)，不能返回 None。"""
    degree, links = Counter(), {}
    for step in steps:
        degree[step.opening] += 1
        degree[step.closing] -= 1
        links.setdefault(step.opening, set()).add(step.closing)
        links.setdefault(step.closing, set()).add(step.opening)
    seen, queue = set(), [steps[0].opening]
    while queue:
        node = queue.pop()
        if node not in seen:
            seen.add(node)
            queue.extend(links[node] - seen)
    # 一笔画：除起点多走出一次、终点多走进一次外，每个余额走进和走出的次数相等，且全部连通。
    ends = {node: count for node, count in degree.items() if count}
    if len(seen) != len(links) or sorted(ends.values()) not in ([], [-1, 1]):
        return None
    if not ends:
        start = steps[0] if steps[0].stamp <= steps[-1].stamp else steps[-1]
        return start.opening, start.opening
    return max(ends, key=ends.get), min(ends, key=ends.get)


def _first_break(steps):
    """接不上时指出是哪一行：正序、倒序各走一遍，取走得更远的那个方向断开的位置。"""
    reached, broken = 0, steps[-1]
    for rows in (steps, steps[::-1]):
        for index in range(1, len(rows)):
            if rows[index - 1].closing != rows[index].opening:
                if index > reached:
                    reached, broken = index, rows[index]
                break
    return broken
