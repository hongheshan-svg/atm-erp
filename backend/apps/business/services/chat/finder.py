"""按一句话找东西：等本人办的卡片，或要打开的项目、页面。只负责找出来，办不办由本人点。"""

from django.db.models import F
from django.utils import timezone

from ...models import ChatItem
from .. import field_notes
from ..ai_documents import _plain
from . import guide, skills
from .catalog import SKILLS
from .items import INFO, OPEN, tidy


def _pairs(text):
    text = _plain(text)
    return {text[i : i + 2] for i in range(len(text) - 1)} or {text}


def _hit(term, text):
    """单号、姓名要整个对上；“请假申请”和“请假：小陈”这类说法对上一半就算。"""
    if _plain(term) in _plain(text):
        return 2
    pairs = _pairs(term)
    return 1 if len(pairs & _pairs(text)) >= max(1, len(pairs) / 2) and not any(c.isdigit() for c in term) else 0


def cards(user, row):
    """“批准小陈的请假”：找到那张卡片放到最前，由本人核对后点；不替人点，免得听错了批错。"""
    tidy(user)
    waiting = list(ChatItem.objects.filter(user=user, status=OPEN).exclude(kind__in=INFO))
    if not waiting:
        return '现在没有等你处理的事。'
    terms = [row[name] for name in ('task', 'place', 'project', 'item') if row[name]]
    scored = [(sum(_hit(term, f'{item.title} {item.detail}') for term in terms), item) for item in waiting]
    best = max(score for score, _ in scored)
    # 说了是谁的、哪张单，就都要对得上；没说清的把等他办的都列出来。
    found = [
        item
        for score, item in scored
        if score == best and all(_hit(term, f'{item.title} {item.detail}') for term in terms)
    ]
    if not found:
        return f'没有找到对得上“{"、".join(terms)}”的卡片。还有 {len(waiting)} 件事等你处理，说“待办”可以全部看到。'
    ChatItem.objects.filter(pk__in=[item.pk for item in found]).update(
        sent_at=None, round=F('round') + 1, updated_at=timezone.now()
    )
    if len(found) == 1:
        reason = f'不同意的话，点按钮后把原因“{row["reason"]}”发给我。' if row['reason'] else ''
        return f'找到了：**{found[0].title}**。核对后点卡片上的按钮。{reason}'
    lines = '\n'.join(f'• {item.title}' for item in found[:10])
    return f'对得上 {len(found)} 件，核对后逐张点按钮：\n{lines}'


def places(user, row, words):
    """“打开 A 项目”“去发票台账”：给出链接，只列本岗位进得去的。"""
    if row['project']:
        project, choices, _ = field_notes._match_project(row['project'], visible := field_notes._visible_projects(user))
        rows = [project] if project else [p for p in visible if p.pk in choices][:5]
        if rows:
            return '\n'.join(f'[打开 {p.code} {p.name}](/projects/{p.pk})' for p in rows)
    wanted = guide.words_of(row['task'] or words)
    scored = []
    for skill in SKILLS:
        if skill.link and skills.usable(user, skill):
            score, matched = guide.rate(wanted, guide._grams(skill.when), guide._grams(skill.title))
            if matched >= 0.4:
                scored.append((score, skill))
    links = {}
    for _, skill in sorted(scored, key=lambda pair: -pair[0]):
        links.setdefault(skill.link, skill.title)
    if not links:
        return '没有找到这个项目或页面，或者不在你的岗位范围内。'
    return '\n'.join(f'[{title}]({link})' for link, title in list(links.items())[:3])
