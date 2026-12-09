"""个人界面偏好与单据评论。

- 偏好：每人若干键值（保存的列表视图、列显示、行高、主题、工作台卡片），只能读写自己的。
- 评论：挂在单据上（resource 与审计时间线同一标识），能看这张单据的人都能看、能评论；
  @同事时只通知同样有权查看这张单据的人，评论人可在 15 分钟内撤回自己的评论。
"""

import json
import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .actions import perform
from .models import Comment, UserPreference
from .permissions import ALL_ROLES, PermissionMixin, require_role

KEY = re.compile(r'^[a-z0-9][a-z0-9:_.\-]{0,79}$')
MAX_VALUE = 20_000
MAX_KEYS = 300
MAX_BODY = 2000
MAX_MENTIONS = 10
RECALL = timedelta(minutes=15)
# 评论通知里的跳转路径：有独立单据页的直接打开单据页。
PAGES = {'purchaseorder': '/purchases/{pk}', 'salesorder': '/sales/{pk}', 'project': '/projects/{pk}'}


class PreferenceView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def get(self, request):
        rows = UserPreference.objects.filter(user=request.user).values_list('key', 'value')
        return Response(dict(rows))


class PreferenceItemView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def put(self, request, key):
        if not KEY.match(key):
            raise ValidationError({'key': '偏好名称不正确。'})
        if set(request.data) != {'value'}:
            raise ValidationError('请提交 value。')
        value = request.data['value']
        if len(json.dumps(value, ensure_ascii=False)) > MAX_VALUE:
            raise ValidationError({'value': '内容过大，请减少保存的视图或列设置。'})
        with transaction.atomic():
            exists = UserPreference.objects.filter(user=request.user, key=key).exists()
            if not exists and UserPreference.objects.filter(user=request.user).count() >= MAX_KEYS:
                raise ValidationError('个人设置数量已达上限，请删除不用的视图。')
            UserPreference.objects.update_or_create(user=request.user, key=key, defaults={'value': value})
        return Response({'key': key, 'value': value})

    def delete(self, request, key):
        UserPreference.objects.filter(user=request.user, key=key).delete()
        return Response(status=204)


def _readable(user, resource):
    from .timeline import can_read_resource
    from .views import resource_key

    parsed = resource_key(resource)
    if not parsed:
        raise ValidationError({'resource': '请提供有效的对象标识（例如 purchaseorder:12）。'})
    if not can_read_resource(user, *parsed):
        raise PermissionDenied('无权查看该单据。')
    return parsed


def _row(comment, user, names):
    return {
        'id': comment.pk,
        'author': comment.author_id,
        'author_name': names.get(comment.author_id, ''),
        'body': comment.body,
        'mentions': [{'id': pk, 'name': names.get(pk, '')} for pk in comment.mentions],
        'created_at': comment.created_at.isoformat(),
        'can_recall': comment.author_id == user.pk and timezone.now() - comment.created_at <= RECALL,
    }


def _names(ids):
    User = get_user_model()
    return {row.pk: row.display_name or row.username for row in User.objects.filter(pk__in=set(ids))}


class CommentView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def get(self, request):
        resource = str(request.query_params.get('resource') or '').strip()
        _readable(request.user, resource)
        comments = list(Comment.objects.filter(resource=resource, deleted_at__isnull=True).order_by('id')[:200])
        names = _names([c.author_id for c in comments] + [pk for c in comments for pk in c.mentions])
        return Response({'resource': resource, 'results': [_row(c, request.user, names) for c in comments]})

    def post(self, request):
        if not set(request.data) <= {'resource', 'body', 'mentions'}:
            raise ValidationError('评论只能提交单据、内容和提及的同事。')
        resource = str(request.data.get('resource') or '').strip()
        body = str(request.data.get('body') or '').strip()
        if not body:
            raise ValidationError({'body': '请填写评论内容。'})
        if len(body) > MAX_BODY:
            raise ValidationError({'body': f'评论不能超过 {MAX_BODY} 字。'})
        raw = request.data.get('mentions') or []
        if not isinstance(raw, list) or len(raw) > MAX_MENTIONS:
            raise ValidationError({'mentions': f'一次最多提及 {MAX_MENTIONS} 位同事。'})
        try:
            wanted = sorted({int(value) for value in raw} - {request.user.pk})
        except (TypeError, ValueError) as exc:
            raise ValidationError({'mentions': '提及的同事不正确。'}) from exc

        def authorize(user):
            require_role(user, ALL_ROLES)
            _readable(user, resource)

        def execute(user):
            from . import wecom
            from .timeline import can_read_resource

            model_name, pk = _readable(user, resource)
            people = list(get_user_model().objects.filter(pk__in=wanted, is_active=True))
            if len(people) != len(wanted):
                raise ValidationError({'mentions': '提及的同事不存在或已停用。'})
            blocked = [p.display_name or p.username for p in people if not can_read_resource(p, model_name, pk)]
            if blocked:
                raise ValidationError({'mentions': f'{"、".join(blocked)} 无权查看这张单据，不能提及。'})
            comment = Comment.objects.create(resource=resource, author=user, body=body, mentions=wanted)
            if people:
                author = user.display_name or user.username
                wecom.notify_on_commit(
                    people, f'{author} 在单据评论中提到了你', body[:200], PAGES.get(model_name, '').format(pk=pk)
                )
            return _row(comment, user, _names([user.pk, *wanted]))

        result = perform(
            actor=request.user,
            key=request.headers.get('Idempotency-Key'),
            operation='comment.create',
            payload={'resource': resource, 'body': body, 'mentions': wanted},
            authorize=authorize,
            execute=execute,
        )
        return Response(result, status=201)


class CommentRecallView(PermissionMixin, APIView):
    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def post(self, request, pk):
        def execute(user):
            comment = Comment.objects.select_for_update().filter(pk=pk, deleted_at__isnull=True).first()
            if comment is None:
                raise NotFound('评论不存在或已撤回。')
            if comment.author_id != user.pk:
                raise PermissionDenied('只能撤回自己的评论。')
            if timezone.now() - comment.created_at > RECALL:
                raise ValidationError('评论发出超过 15 分钟，不能撤回。')
            comment.deleted_at = timezone.now()
            comment.save(update_fields=['deleted_at'])
            return {'id': comment.pk}

        return Response(
            perform(
                actor=request.user,
                key=request.headers.get('Idempotency-Key'),
                operation='comment.recall',
                payload={'id': pk},
                authorize=lambda user: require_role(user, ALL_ROLES),
                execute=execute,
            )
        )


class MentionView(PermissionMixin, APIView):
    """工作台「提到我的」：最近 30 天别人评论里 @我 的记录（仍有权查看的单据）。"""

    read_roles = ALL_ROLES
    write_roles = ALL_ROLES

    def get(self, request):
        from .timeline import can_read_resource
        from .views import resource_codes, resource_key

        since = timezone.now() - timedelta(days=30)
        rows = list(
            Comment.objects.filter(
                mentions__contains=[request.user.pk], deleted_at__isnull=True, created_at__gte=since
            ).order_by('-id')[:30]
        )
        rows = [row for row in rows if can_read_resource(request.user, *resource_key(row.resource))]
        names = _names([row.author_id for row in rows])
        codes = resource_codes(rows)
        results = []
        for row in rows:
            model_name, pk = resource_key(row.resource)
            results.append(
                {
                    'id': row.pk,
                    'resource': row.resource,
                    'code': codes.get((model_name, pk), ''),
                    'path': PAGES.get(model_name, '').format(pk=pk),
                    'author_name': names.get(row.author_id, ''),
                    'body': row.body[:120],
                    'created_at': row.created_at.isoformat(),
                }
            )
        return Response({'results': results})
