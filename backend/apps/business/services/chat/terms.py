"""公司自己的叫法：“老厂那条线”“小气缸”指哪个项目、物料、单位。

助手没对上、由人在表单里选定并保存以后就记住，下次直接认得。只是帮忙对应：看不看得到、能不能用仍按本人权限和表单筛选，
填好的内容还要本人核对。选错了再选一次就改过来，管理员也可以删掉。
"""

from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.core.actions import perform
from apps.core.permissions import ADMIN, ALL_ROLES, require_role

from ...models import AssistantTerm, Item, Partner, Project
from ..ai_documents import _plain
from ..common import audit, save

MOST = 5000
KINDS = {
    '/business/projects/': ('project', '项目', Project),
    '/business/items/': ('item', '物料', Item),
    '/business/partners/': ('partner', '客户 / 供应商', Partner),
}
LABELS = {kind: label for kind, label, _ in KINDS.values()}


def lookup(path, phrase):
    """记住过的叫法对应的编号；没有返回 None。"""
    if path not in KINDS or len(_plain(phrase)) < 2:
        return None
    return (
        AssistantTerm.objects.filter(kind=KINDS[path][0], phrase=_plain(phrase))
        .values_list('target', flat=True)
        .first()
    )


def learn(actor, key, data):
    path, phrase, target = data.get('path'), data.get('phrase'), data.get('id')
    if path not in KINDS or not isinstance(phrase, str) or type(target) is not int:
        raise ValidationError('叫法参数不正确。')
    text = _plain(phrase)
    if not 2 <= len(text) <= 60 or text.isdigit():
        raise ValidationError('叫法要 2 到 60 个字，不能只有数字。')
    kind, _, model = KINDS[path]

    def execute(user):
        rows = model.objects.all()
        if model is Project:
            from apps.core.permissions import projects_for

            rows = projects_for(user, rows)
        record = get_object_or_404(rows, pk=target)
        row = AssistantTerm.objects.select_for_update().filter(kind=kind, phrase=text).first()
        if row is None:
            if AssistantTerm.objects.count() >= MOST:
                raise ValidationError(f'叫法最多记 {MOST} 条，请管理员删掉不用的。')
            row = AssistantTerm(kind=kind, phrase=text)
        row.target, row.label = record.pk, f'{record.code} {record.name}'[:200]
        save(row, user)
        audit(user, 'assistant.term', row, phrase=text, label=row.label)
        return {'id': row.pk}

    return perform(
        actor=actor,
        key=key,
        operation='assistant.term',
        payload={'path': path, 'phrase': text, 'id': target},
        authorize=lambda user: require_role(user, ALL_ROLES),
        execute=execute,
    )


def listing():
    return [
        {'id': row.pk, 'phrase': row.phrase, 'kind': LABELS.get(row.kind, row.kind), 'label': row.label}
        for row in AssistantTerm.objects.order_by('kind', 'phrase')[:500]
    ]


def forget(actor, key, pk):
    def execute(user):
        row = get_object_or_404(AssistantTerm.objects.select_for_update(), pk=pk)
        row.is_deleted = True
        save(row, user)
        audit(user, 'assistant.term_delete', row, phrase=row.phrase, label=row.label)
        return {'id': row.pk}

    return perform(
        actor=actor,
        key=key,
        operation='assistant.term_delete',
        payload={'term': pk},
        authorize=lambda user: require_role(user, ADMIN),
        execute=execute,
    )
