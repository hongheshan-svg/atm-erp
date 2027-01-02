"""岗位助手的运行与处理：查一遍、留下建议，跟这件事的人确认后交给原业务服务。"""

import hashlib
import json
import logging
import time
from datetime import time as clock
from datetime import timedelta
from functools import partial

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.core.actions import perform
from apps.core.api import Conflict
from apps.core.models import AuditLog
from apps.core.periods import mutation_lock
from apps.core.permissions import ADMIN, has_role, require_role

from ...models import AgentRun, AgentSetting, AgentSuggestion
from ...serializers import ambiguous_people, person_name
from .. import buy_kinds
from ..common import audit, fields, identity, save, text
from . import notify, outbox
from .desk import choose, desk_for, eligible, lead, share_out, staff, team_of, uncovered, unseen
from .registry import AGENTS

logger = logging.getLogger(__name__)

FAILED = '这次没有查完。请稍后点“现在查一遍”，仍不行请联系管理员。'
REMIND_AGAIN_DAYS = 7  # 点了“已处理”但事情还在，过几天再提醒
AUTO_LIMIT = 3  # 同一件事自动办过几次还没解决，就交给人
REPEAT_DAYS = 30  # 解决后又出现的，这些天内办过的次数仍然算数
BUDGET = 120  # 一次最多连续办多少秒，其余下次再办
SEND_LIMIT = 30  # 一次最多发几条，其余下次再发
DAILY_AT = clock(8, 30)  # 工作日这个时间以后由后台自动查，负责人不用打开工作台
RECENT_DAYS = 7  # 工作台显示最近几天自动办的事
HANDLED = '这条建议已经处理过了，请刷新。'


def _nobody(count):
    return f'{count} 张单据的负责人已离职或换岗，没有别人看得到。请改派，或给一位同事设总经理岗位。'


def _uncovered(kinds):
    names = '、'.join(f'{buy_kinds.LABELS[kind][:-1]}采购员' for kind in kinds)
    return f'没有在职的{names}，这一类的缺料和催货没有人跟。请到“设置 → 用户管理”设置岗位。'


def vacancy(agent):
    # 老的“采购员”不能再选，不提示。
    names = dict(get_user_model().Role.choices)
    return f'没有在职的{"或".join(names[name] for name in agent.roles if name != "purchaser")}'


def fingerprint(item):
    # 只认要执行的内容。标题、原因、数据和消息里常带“已过几天”，天天在变，不能用来判断是不是新的事。
    raw = json.dumps([item.kind, item.payload], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _fill(row, item):
    row.kind, row.key, row.title, row.reason = item.kind, item.key, item.title[:300], item.reason
    row.facts = [[str(name), str(value)] for name, value in item.facts]
    row.link, row.message, row.payload, row.urgent = item.link[:300], item.message, item.payload, item.urgent
    row.members = list(item.members)
    row.buy_kind = item.buy
    row.digest = fingerprint(item)


def _close(row, actor, status=None):
    if status:
        row.status, row.handled_at = status, timezone.now()
    row.settled = True
    save(row, actor)


def _expire_open(agent_name, actor):
    for row in AgentSuggestion.objects.select_for_update().filter(agent=agent_name, settled=False):
        _close(row, actor, 'expired' if row.status == 'open' else None)


def _stays_handled(row, item, today):
    """处理过的不再提醒，除非变紧急、多了新的单据，或说已处理却过了几天还没解决。"""
    if item.urgent and not row.urgent:
        return False
    if set(item.members) - set(row.members):
        return False
    waited = (today - timezone.localdate(row.handled_at)).days
    return row.status == 'dismissed' or waited < REMIND_AGAIN_DAYS


def _sync(agent, default, team, today):
    # 先锁住还在跟踪的记录再查：查的过程中有人点了处理，不会被旧结果盖掉。
    # 同一件事按 (类别, key) 认，不管现在归谁：换了人跟，刚催过的也不会再催一遍。
    live = {
        (row.kind, row.key): row
        for row in AgentSuggestion.objects.select_for_update().filter(agent=agent.name, settled=False).order_by('id')
    }
    found = share_out(agent, default, team, today)
    for key, (item, owner, shared) in found.items():
        row = live.get(key)
        if row is not None and row.status != 'open':
            # 事情消失后再发生会是新记录。
            if _stays_handled(row, item, today):
                continue
            _close(row, default)
            row = None
        row = row or AgentSuggestion(agent=agent.name)
        row.owner, row.shared = owner, shared
        _fill(row, item)
        save(row, owner)
    for key, row in live.items():
        if key not in found:
            if row.status != 'open':
                row.result = {**row.result, 'solved': True}
            _close(row, default, 'expired' if row.status == 'open' else None)
    return len(found)


def _child_key(row):
    return hashlib.sha256(f'agent-suggestion-{row.pk}'.encode()).hexdigest()


def _reason(exc):
    detail = exc.detail
    while isinstance(detail, dict | list) and detail:
        detail = next(iter(detail.values())) if isinstance(detail, dict) else detail[0]
    return str(detail)[:200]


def tried(agent, kind, key, payload):
    """同一件事已经自动办过几次。

    发给外部的按总次数算，不反复打扰。内部的事解决后又出现算新的一件，但短期内反复出现仍累计，
    免得草稿被人删掉后又一遍遍生成。
    """
    done = AgentSuggestion.objects.filter(agent=agent.name, kind=kind, key=key, status='auto')
    if kind in agent.apply and 'times' not in payload:
        last = done.filter(result__solved=True).order_by('-pk').values_list('pk', flat=True).first() or 0
        done = done.filter(Q(pk__gt=last) | Q(handled_at__gte=timezone.now() - timedelta(days=REPEAT_DAYS)))
    return done.count()


def _plan(agent, requester=None):
    """挑出助手能办的事，办不了的写明原因留给负责人。返回提交后要办的建议，和每人名下要发出的建议。"""
    ready, outgoing, sending, deferred = [], {}, 0, False
    rows = (
        AgentSuggestion.objects.select_for_update(of=('self',))
        .filter(agent=agent.name, status='open')
        .select_related('owner')
    )
    for row in rows.order_by('-urgent', 'id'):
        action = agent.apply.get(row.kind)
        sends = row.kind in agent.send
        if not row.payload or not (action or sends):
            continue
        if action and row.kind in agent.manual_apply:
            continue
        # 人工检查和打开工作台不能借用另一位负责人的身份触发发信、审批、记账。
        if requester is not None and requester.pk != row.owner_id:
            deferred = True
            continue
        if 'sending' in row.result:
            if outbox.interrupted(row):
                row.result = {**row.result, 'blocked': outbox.UNSURE}
                save(row, row.owner)
            continue
        times = tried(agent, row.kind, row.key, row.payload)
        problem = ''
        if times >= row.payload.get('times', AUTO_LIMIT):
            problem = f'已经自动办过 {times} 次还没解决，请你跟进。'
        elif sends:
            problem = outbox.blocked(row.payload)
            if not problem and sending >= SEND_LIMIT:
                continue
            if not problem:
                row.result = {'sending': timezone.now().isoformat()}
                save(row, row.owner)
                outgoing.setdefault(row.owner, []).append(row.pk)
                sending += 1
                continue
        else:
            ready.append((row.pk, row.owner_id, row.digest))
            continue
        row.result = {'blocked': problem}
        save(row, row.owner)
    return ready, outgoing, deferred


def _act(agent, ids):
    """逐件办理，每件一个事务：款项、账户、流水有固定的加锁顺序，几件合在一起会打乱它，还会长时间占着锁。"""
    deadline = time.monotonic() + BUDGET
    for pk, owner_id, digest in ids:
        if time.monotonic() > deadline:
            return
        problem = ''
        try:
            with transaction.atomic():
                mutation_lock()
                row = AgentSuggestion.objects.select_for_update().get(pk=pk)
                # 查完到现在，可能已经有人处理了。
                if row.status != 'open' or row.owner_id != owner_id or row.digest != digest:
                    continue
                owner = row.owner
                if not eligible(owner, agent) or not buy_kinds.allowed(owner, row.buy_kind):
                    continue
                setting = AgentSetting.objects.filter(name=agent.name, enabled=True, auto=True).first()
                if not setting or row.kind in agent.manual_apply:
                    continue
                if agent.scope and not scoped_rows(owner, [row], [setting], staff()):
                    continue
                result = agent.apply[row.kind](owner, _child_key(row), row.payload)
                row.status, row.handled_at, row.result = 'auto', timezone.now(), result
                save(row, owner)
                audit(owner, 'agent.auto', row, agent=row.agent, kind=row.kind)
        except APIException as exc:
            problem = f'没有办成：{_reason(exc)}'
        except Exception:
            logger.exception('岗位助手 %s 自动办理失败', agent.name)
            problem = '没有办成，请到原页面处理。'
        if problem:
            AgentSuggestion.objects.filter(pk=pk, status='open', owner_id=owner_id, digest=digest).update(
                result={'blocked': problem}
            )


def _ran_today(setting, today):
    # 改过负责人或启用状态后要重新查，所以只认设置修改之后的记录。
    return AgentRun.objects.filter(agent=setting.name, day=today, created_at__gt=setting.updated_at)


def run(name, *, force=False, today=None, wait=True, retry_failed=False, requester=None):
    """查一个助手。返回本次运行记录；停用、没有合适的负责人、今天已查过或别人正在查时返回 None。"""
    agent = AGENTS[name]
    today = today or timezone.localdate()
    with transaction.atomic():
        # 与清空模块、锁定期间同一把锁，且先于行锁取得，避免互相等待。
        mutation_lock()
        setting = AgentSetting.objects.select_for_update(skip_locked=not wait).filter(name=name, enabled=True).first()
        if setting is None:
            return None
        users = staff()
        default = choose(agent, setting.owner, users)
        if default is None:
            _expire_open(name, None)
            return None
        if default.pk != setting.owner_id:
            before, setting.owner = setting.owner_id, default
            save(setting, default)
            audit(default, 'agent.owner', setting, agent=name, before=before, after=default.pk, automatic=True)
        ran = _ran_today(setting, today)
        if not force and requester is None and setting.auto:
            # 旧版本没有局部巡查标记，已完成的按完整运行保留，升级当天不重放。
            partial_ids = list(
                AuditLog.objects.filter(
                    operation='agent.partial', detail__agent=name, detail__day=today.isoformat()
                ).values_list('detail__run', flat=True)
            )
            ran = ran.exclude(pk__in=partial_ids)
        if not force and (ran.filter(error='') if retry_failed else ran).exists():
            return None
        started, count, error, deferred = timezone.now(), 0, '', False
        try:
            # 一个助手出错只撤销它自己的写入，不影响其他助手。
            with transaction.atomic():
                count = _sync(agent, default, team_of(agent, users), today)
                ready, outgoing, deferred = _plan(agent, requester) if setting.auto else ([], {}, False)
                if ready:
                    transaction.on_commit(partial(_act, agent, ready))
                for owner, ids in outgoing.items():
                    transaction.on_commit(partial(outbox.deliver, owner, ids))
        except Exception:
            logger.exception('岗位助手 %s 运行失败', name)
            error = FAILED
        record = AgentRun(
            agent=name,
            owner=default,
            day=today,
            started_at=started,
            finished_at=timezone.now(),
            count=count,
            error=error,
        )
        save(record, default)
        if deferred and not error:
            audit(requester, 'agent.partial', record, agent=name, day=today.isoformat(), run=record.pk)
        return record


def daily():
    """后台巡查：工作日到点后每个助手查一次。当天刚启用或改过设置的，从下一个工作日开始，免得一保存就发信。"""
    now = timezone.localtime()
    if now.weekday() > 4 or now.time() < DAILY_AT:
        return
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for name in AgentSetting.objects.filter(enabled=True, updated_at__lt=midnight).values_list('name', flat=True):
        if name in AGENTS:
            # 只重试已整体回滚的扫描。成功过或部分办理受阻都不重放。
            failures = AgentRun.objects.filter(agent=name, day=now.date()).exclude(error='').order_by('-pk')
            recent = list(failures.values_list('finished_at', flat=True)[:2])
            if len(recent) < 2 and (not recent or now - recent[0] >= timedelta(minutes=30)):
                run(name, wait=False, retry_failed=True)
    from . import priorities

    priorities.daily(now)


def run_all(*, force=False):
    results = []
    for name, agent in AGENTS.items():
        record = run(name, force=force, retry_failed=True)
        if record is None:
            outcome = '跳过（未启用、没有合适的负责人或今天已查过）'
        else:
            outcome = record.error or f'查到 {record.count} 条'
        results.append((agent.label, outcome))
    return results


def _visible(user, users=None):
    """user 能跟的助手，和其中他看得到的建议：归他的，加上同岗位共用的。"""
    users = staff() if users is None else users
    settings = [
        s
        for s in AgentSetting.objects.filter(enabled=True).select_related('owner')
        if s.name in AGENTS and eligible(user, AGENTS[s.name])
    ]
    seen = Q(owner=user, agent__in=[s.name for s in settings])
    direct = set()
    for setting in settings:
        if user.pk == setting.owner_id or user in lead(AGENTS[setting.name], users):
            direct.add(setting.name)
            seen |= Q(shared=True, agent=setting.name)
    rows = AgentSuggestion.objects.filter(seen)
    if kind := buy_kinds.limited(user):
        rows = rows.exclude(~Q(buy_kind=kind), agent__in=[name for name, agent in AGENTS.items() if agent.by_purchase])
    # 总经理、采购经理平时不用看到助手，名下有事时才出现。
    busy = (
        set(rows.filter(settled=False).values_list('agent', flat=True)) - direct
        if len(direct) < len(settings)
        else set()
    )
    return [s for s in settings if s.name in direct or s.name in busy], rows


def scoped_rows(user, rows, settings, users):
    """销售归属和项目分工可能在两轮巡检之间改变，不能继续展示旧分组内的单据。"""
    owners = {setting.name: setting.owner for setting in settings}
    live = {}
    result = []
    for row in rows:
        if row.agent not in owners:
            continue
        agent = AGENTS[row.agent]
        if agent.scope:
            if agent.name not in live:
                team = team_of(agent, users)
                desk = desk_for(agent, user, choose(agent, owners[agent.name], users), team)
                live[agent.name] = {
                    (item.kind, item.key): item for item in agent.collect(user, timezone.localdate(), desk)
                }
            current = live[agent.name].get((row.kind, row.key))
            if not current or set(row.members) != set(current.members) or row.digest != fingerprint(current):
                continue
        result.append(row)
    return result


def _row(row):
    agent = AGENTS[row.agent]
    return {
        'id': row.pk,
        'agent': row.agent,
        'agent_label': agent.label,
        'kind': row.kind,
        'kind_label': agent.kinds.get(row.kind, ''),
        'title': row.title,
        'documents': len(set(row.members or [])) or 1,
        'reason': row.reason,
        'facts': row.facts,
        'link': row.link,
        'message': row.message,
        'urgent': row.urgent,
        'shared': row.shared,
        'digest': row.digest,
        'blocked': row.result.get('blocked', ''),
        'actionable': bool(row.payload) and row.kind in agent.apply,
    }


def review(user):
    # 与后台巡查共用规则，但只查本人有权看的数据。不分派、不认领、不触发自动操作。
    from collections import Counter

    from .. import ask_data, inbox

    user = ask_data.current_reader(user)
    sources = ask_data.inventory(user)
    checks = []
    today = timezone.localdate()
    for agent in AGENTS.values():
        if not eligible(user, agent):
            continue
        counts, documents = Counter(), Counter()
        for item in agent.collect(user, today):
            if buy_kinds.allowed(user, item.buy) and item.holder in (None, user.pk):
                counts[item.kind] += 1
                documents[item.kind] += len(set(item.members)) or 1
        summary = '、'.join(
            f'{label} {counts[kind]} 组（{documents[kind]} 条）'
            if documents[kind] > counts[kind]
            else f'{label} {counts[kind]} 项'
            for kind, label in agent.kinds.items()
            if counts[kind]
        )
        checks.append({'label': agent.label, 'summary': summary or '本次未发现待跟进事项'})
    if has_role(user, inbox.ROLES):
        checks.append({'label': '收件目录', 'summary': f'待处理文件 {inbox.pending_files(user).count()} 份'})
    ask_data.current_reader(user)
    return {'sources': sources, 'checks': checks}


def mine(user):
    """工作台区块：本人跟的和同岗位共用的建议；管理员另外看到哪个助手停摆了。"""
    from ..ask_data import current_reader
    from . import priorities

    user = current_reader(user)
    today = timezone.localdate()
    users = staff()
    settings, visible = _visible(user, users)
    names = [setting.name for setting in settings]
    assistants, due = [], False
    for setting in settings:
        last = AgentRun.objects.filter(agent=setting.name).order_by('-id').first()
        due = due or not _ran_today(setting, today).exists()
        assistants.append(
            {
                'name': setting.name,
                'label': AGENTS[setting.name].label,
                'checked_at': last.finished_at.isoformat() if last else None,
                'error': last.error if last else '',
            }
        )
    rows = visible.filter(status='open', agent__in=names).order_by('-urgent', 'agent', 'id')
    recent = visible.filter(
        status='auto', agent__in=names, handled_at__gte=timezone.now() - timedelta(days=RECENT_DAYS)
    ).order_by('-handled_at')[:30]
    alerts = []
    if has_role(user, ADMIN):
        for setting in AgentSetting.objects.filter(enabled=True).select_related('owner'):
            agent = AGENTS.get(setting.name)
            default = agent and choose(agent, setting.owner, users)
            if agent and default is None:
                alerts.append(
                    f'{agent.label}已停止运行：{vacancy(agent)}。请到“设置 → 用户管理”设置岗位，设好后自动恢复。'
                )
            elif agent and (count := unseen(agent, default, team_of(agent, users))):
                alerts.append(f'{agent.label}：{_nobody(count)}')
            elif agent and (idle := uncovered(agent, default, team_of(agent, users))):
                alerts.append(f'{agent.label}：{_uncovered(idle)}')
    rows = scoped_rows(user, list(rows), settings, users)
    recent = scoped_rows(user, list(recent), settings, users)
    focus = priorities.summary(user, rows)
    current_reader(user)
    return {
        'focus': focus,
        'can_review': True,
        'enabled': bool(settings),
        'due': due,
        'assistants': assistants,
        'items': [_row(row) for row in rows],
        'recent': [
            {
                'id': row.pk,
                'title': row.title,
                'detail': row.result.get('detail', ''),
                'outcome': _outcome(row.agent, row.kind, row.result),
                'link': row.link,
                'handled_at': row.handled_at.isoformat(),
            }
            for row in recent
        ],
        'alerts': alerts,
    }


def check(actor, key, data):
    """同岗位的人查自己的助手：auto 为打开工作台时的当日首查，不等别人；否则是“现在查一遍”。"""
    fields(data, {'auto'})
    auto = data.get('auto', False)
    if not isinstance(auto, bool):
        raise ValidationError({'auto': '必须为布尔值。'})

    def authorize(user):
        if not _visible(user)[0]:
            raise PermissionDenied('你没有负责中的岗位助手。')

    def execute(user):
        records = [run(s.name, force=not auto, wait=not auto, requester=user) for s in _visible(user)[0]]
        return {'checked': sum(record is not None for record in records)}

    return perform(actor=actor, key=key, operation='agent.check', payload=data, authorize=authorize, execute=execute)


def _handle(actor, key, operation, pk, data, execute):
    pk = identity(pk, 'suggestion')

    def authorize(user):
        row = AgentSuggestion.objects.filter(pk=pk).first()
        settings, visible = _visible(user)
        if row and row.owner_id == user.pk and row.agent not in {setting.name for setting in settings}:
            raise PermissionDenied('你已不在这个岗位，或助手已停用。')
        if row is None or not visible.filter(pk=pk).exists():
            raise Http404

    def run_locked(user):
        row = AgentSuggestion.objects.select_for_update().get(pk=pk)
        if row.status != 'open':
            raise Conflict(HANDLED)
        # 共用的事谁先处理算谁的。
        row.owner = user
        return execute(user, row)

    return perform(
        actor=actor,
        key=key,
        operation=operation,
        payload={'suggestion': pk, 'data': data},
        authorize=authorize,
        execute=run_locked,
    )


def confirm(actor, key, pk, data):
    fields(data, {'digest'})

    def execute(user, row):
        agent = AGENTS[row.agent]
        action = agent.apply.get(row.kind)
        if not action or not row.payload:
            raise ValidationError('这条建议只作提醒，请到原页面处理。')
        if data.get('digest') != row.digest:
            raise Conflict('建议内容已经更新，请刷新后重新核对。')
        team = team_of(agent, staff())
        desk = desk_for(agent, user, AgentSetting.objects.get(name=row.agent).owner, team)
        # 确认前按现在的数据再查一次：业务已经变了就不照旧参数执行。
        current = next(
            (s for s in agent.collect(user, timezone.localdate(), desk) if (s.kind, s.key) == (row.kind, row.key)),
            None,
        )
        if current is None:
            _close(row, user, 'expired')
            return {'done': False, 'detail': '情况已经变化，这条建议已失效，没有执行任何操作。请点“现在查一遍”。'}
        if fingerprint(current) != row.digest:
            _fill(row, current)
            save(row, user)
            return {'done': False, 'detail': '数据已经变化，内容已更新，请核对后再确认。没有执行任何操作。'}
        result = action(user, _child_key(row), row.payload)
        row.status, row.handled_at, row.result = 'adopted', timezone.now(), result
        save(row, user)
        audit(user, 'agent.confirm', row, agent=row.agent, kind=row.kind)
        return {'done': True, 'detail': result.get('detail') or '已按建议办理。', 'result': result}

    return _handle(actor, key, 'agent.confirm', pk, data, execute)


def done(actor, key, pk, data):
    """负责人自己办完了：只提醒的记“已采用”，本可一键执行、改由本人处理的记“改后采用”。"""
    fields(data, set())

    def execute(user, row):
        actionable = bool(row.payload) and row.kind in AGENTS[row.agent].apply
        row.status, row.handled_at = 'edited' if actionable else 'adopted', timezone.now()
        save(row, user)
        return {'done': True, 'detail': f'已记为处理完；{REMIND_AGAIN_DAYS} 天后还没解决会再提醒。'}

    return _handle(actor, key, 'agent.done', pk, data, execute)


def dismiss(actor, key, pk, data):
    fields(data, {'reason'})
    reason = text(data, 'reason', default='')

    def execute(user, row):
        row.status, row.handled_at, row.handled_reason = 'dismissed', timezone.now(), reason
        save(row, user)
        return {'done': True, 'detail': '以后不再提醒，除非变紧急或多了新的单据。'}

    return _handle(actor, key, 'agent.dismiss', pk, data, execute)


def _setting_row(agent, setting, users, stats, ambiguous):
    last = AgentRun.objects.filter(agent=agent.name).order_by('-id').first()
    enabled = bool(setting and setting.enabled)
    owner = choose(agent, setting.owner if setting else None, users)
    team = team_of(agent, users)
    lost = unseen(agent, owner, team) if owner else 0
    idle = uncovered(agent, owner, team) if owner else []
    return {
        'name': agent.name,
        'label': agent.label,
        'about': agent.about,
        'enabled': enabled,
        'auto': setting.auto if setting else True,
        'owner': owner.pk if owner else None,
        'owner_name': person_name(owner, ambiguous) if owner else '',
        'people': [person_name(user, ambiguous) for user in lead(agent, users)],
        'split': agent.scope is not None,
        'problem': '' if owner else vacancy(agent),
        'gap': _nobody(lost) if lost else _uncovered(idle) if idle else '',
        'last_run': {'finished_at': last.finished_at.isoformat(), 'count': last.count, 'error': last.error}
        if last
        else None,
        'blocked': AgentSuggestion.objects.filter(agent=agent.name, status='open', result__has_key='blocked').count(),
        'stats': {status: stats.get((agent.name, status), 0) for status in AgentSuggestion.Status.values},
    }


def _outcome(agent, kind, result):
    if result.get('matches'):
        return '流水或承兑核销'
    if result.get('message_id'):
        return '邮件已提交'
    if kind in ('order_shortage', 'restock'):
        return '采购草稿'
    if kind == 'inquiry':
        return '询价'
    if AGENTS[agent].apply.get(kind) is notify.tell:
        return '项目内部提醒'
    if kind in AGENTS[agent].send:
        return '通知'
    return '其他处理'


def settings_view(user):
    """管理员看运行情况和采用数量，不看建议内容，也不能替负责人处理。"""
    require_role(user, ADMIN)
    settings = {s.name: s for s in AgentSetting.objects.select_related('owner')}
    users = staff()
    stats = {
        (row['agent'], row['status']): row['total']
        for row in AgentSuggestion.objects.values('agent', 'status').annotate(total=Count('pk')).order_by()
    }
    ambiguous = ambiguous_people()
    rows = [_setting_row(agent, settings.get(name), users, stats, ambiguous) for name, agent in AGENTS.items()]
    by_agent = {row['name']: row for row in rows}
    for row in rows:
        row['outcomes'] = {}
    for name, kind, result in (
        AgentSuggestion.objects.filter(status='auto', agent__in=by_agent)
        .values_list('agent', 'kind', 'result')
        .iterator()
    ):
        label = _outcome(name, kind, result)
        counts = by_agent[name]['outcomes']
        counts[label] = counts.get(label, 0) + 1
    return {'agents': rows}


def _configure(user, agent, enabled, auto):
    """保存一个助手的设置，兜底的人按岗位自动定；要启用却没有合适的人时返回 None。"""
    setting = AgentSetting.objects.select_for_update().filter(name=agent.name).first() or AgentSetting(name=agent.name)
    owner = choose(agent, setting.owner, staff())
    if enabled and owner is None:
        return None
    before = (setting.enabled, setting.owner_id, setting.auto)
    setting.enabled, setting.owner, setting.auto = enabled, owner, auto
    if (setting.enabled, setting.owner_id, setting.auto) != before or setting.pk is None:
        save(setting, user)
        if not enabled:
            _expire_open(agent.name, user)
        audit(user, 'agent.setting', setting, agent=agent.name, enabled=enabled, owner=setting.owner_id, auto=auto)
    return setting


def save_setting(actor, key, name, data):
    agent = AGENTS.get(name)
    if agent is None:
        raise Http404
    fields(data, {'enabled', 'auto'})
    enabled = data.get('enabled')
    if not isinstance(enabled, bool):
        raise ValidationError({'enabled': '必须为布尔值。'})
    auto = data.get('auto', True)
    if not isinstance(auto, bool):
        raise ValidationError({'auto': '必须为布尔值。'})

    def execute(user):
        setting = _configure(user, agent, enabled, auto)
        if setting is None:
            raise ValidationError({'enabled': f'{vacancy(agent)}，不能启用{agent.label}。请先到“用户管理”设置岗位。'})
        return {'name': name, 'enabled': enabled, 'owner': setting.owner_id, 'auto': auto}

    return perform(
        actor=actor,
        key=key,
        operation='agent.setting',
        payload={'agent': name, **data},
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )


def enable_all(actor, key, data):
    """一键启用：没启用的都按岗位定好负责人后启用，各自的“自动办理”不变；没有合适的人的跳过并说明。"""
    fields(data, set())

    def execute(user):
        enabled, skipped = [], []
        for name, agent in AGENTS.items():
            setting = AgentSetting.objects.filter(name=name).first()
            if setting and setting.enabled:
                continue
            done = _configure(user, agent, True, setting.auto if setting else True)
            if done:
                enabled.append(agent.label)
            else:
                skipped.append(f'{agent.label}：{vacancy(agent)}')
        return {'enabled': enabled, 'skipped': skipped}

    return perform(
        actor=actor,
        key=key,
        operation='agent.enable_all',
        payload=data,
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )
