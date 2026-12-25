"""助手属于岗位，不属于某个人：同岗位有几个人时，每件事归谁。

- 单据有主的归主人：销售单、项目归它的负责人，采购单归下单人，缺料归给这个项目下过单的采购。
- 没有主人、或主人已离职换岗的：销售单和项目归看得全的那个人（通常是总经理）；其余岗位内人人看得全，
  列为“同岗位共用”，谁先处理算谁的。
- 采购的事分标准件、非标件，只归能看这一类的人；兜底的人只管一类时，另一类由那一类的采购员兜底。
- 每个助手有一位兜底的人（AgentSetting.owner），共用的事由助手自动办时用他的账号。
"""

from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.db.models import Q, QuerySet

from apps.core.permissions import PURCHASER_ROLES, has_role

from .. import buy_kinds


@dataclass(frozen=True)
class Desk:
    """查一遍时某个人面前的单据：team 是能负责的全部同事；rows 是分给他的单据，None 为看得到的全部。"""

    team: tuple = ()
    rows: QuerySet | None = None

    def holder(self, *people):
        """这些人里第一个还在岗的；都不在返回 None，由同岗位共用。"""
        ids = {user.pk for user in self.team}
        return next((pk for pk in people if pk in ids), None)


def staff():
    return list(get_user_model().objects.filter(is_active=True).order_by('pk'))


def eligible(user, agent):
    return user is not None and user.is_active and has_role(user, set(agent.roles))


def team_of(agent, users):
    return tuple(user for user in users if eligible(user, agent))


def lead(agent, users):
    """直接经办的同事：岗位按先后排，前一个岗位有人时后面的只管自己名下的。"""
    for name in agent.roles:
        # 几种采购员都是直接经办的。
        names = PURCHASER_ROLES if name in PURCHASER_ROLES else {name}
        people = [user for user in users if user.is_active and has_role(user, names)]
        if people:
            return people
    return []


def choose(agent, current, users):
    """兜底的人，没有合适的返回 None。先要看得全，其次不换人，再选直接经办的岗位和账号早的。"""
    people = team_of(agent, users)
    if not people:
        return None
    total = agent.scope().count() if agent.scope else 0

    def rank(user):
        seen = agent.scope(user).count() if agent.scope else 0
        first = next(at for at, name in enumerate(agent.roles) if has_role(user, {name}))
        stays = current is not None and user.pk == current.pk
        return seen < total, not stays, -seen, first, user.pk

    return min(people, key=rank)


def desk_for(agent, user, default, team):
    if agent.scope is None:
        return Desk(team)
    mine = Q(manager=user)
    if user.pk == default.pk:
        mine |= ~Q(manager__in=[person.pk for person in team])
    return Desk(team, agent.scope(user).filter(mine))


def unseen(agent, default, team):
    """主人已不在岗、兜底的人又看不到的单据数：没有人跟。"""
    if agent.scope is None:
        return 0
    orphans = agent.scope().exclude(manager__in=[person.pk for person in team])
    return orphans.exclude(pk__in=agent.scope(default).values('pk')).count()


def watchers(agent, default, team):
    """查一遍要用哪几个人的账号，合起来两类采购都看得到。"""
    people = [default]
    kind = buy_kinds.limited(default) if agent.by_purchase else None
    if kind:
        ranked = sorted(
            team, key=lambda user: next(at for at, name in enumerate(agent.roles) if has_role(user, {name}))
        )
        people += [user for user in ranked if any(buy_kinds.allowed(user, other) for other in buy_kinds.KINDS if other != kind)][:1]  # fmt: skip
    return people


def uncovered(agent, default, team):
    """没有人跟的采购类别。"""
    if not agent.by_purchase:
        return []
    people = watchers(agent, default, team)
    return [kind for kind in buy_kinds.KINDS if not any(buy_kinds.allowed(user, kind) for user in people)]


def share_out(agent, default, team, today):
    """查一遍，返回 {(类别, key): (建议, 归谁, 是否共用)}。"""
    found = {}
    if agent.scope is None:
        people = {person.pk: person for person in team}
        for watcher in watchers(agent, default, team):
            for item in agent.collect(watcher, today, Desk(team)):
                holder = people.get(item.holder)
                if holder is not None and not buy_kinds.allowed(holder, item.buy):
                    holder = None
                found.setdefault((item.kind, item.key), (item, holder or watcher, holder is None))
        return found
    for person in team:
        for item in agent.collect(person, today, desk_for(agent, person, default, team)):
            found[item.kind, item.key] = item, person, False
    return found
