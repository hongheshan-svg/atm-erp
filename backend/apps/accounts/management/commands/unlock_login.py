from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from apps.accounts.login_guard import clear_login_lock, login_username
from apps.core.models import AuditLog


class Command(BaseCommand):
    help = '解除账号因连续输错密码造成的密码登录暂停（不改密码）；管理员本人被暂停、无法登录网页时在服务器执行。'

    def add_arguments(self, parser):
        parser.add_argument('username', help='要解除暂停的用户名')

    def handle(self, *args, **options):
        username = login_username(options['username'])
        if not username:
            raise CommandError('请提供用户名。')
        locked = clear_login_lock(username)
        users = get_user_model().objects
        user = users.filter(username=username).first()
        if user is not None:
            # 审计须有操作人：服务器命令没有登录身份，按惯例记在最早的启用管理员名下，并注明经服务器命令。
            actor = (
                users.filter(Q(role='admin') | Q(additional_roles__contains=['admin']) | Q(is_superuser=True))
                .filter(is_active=True)
                .order_by('pk')
                .first()
                or user
            )
            AuditLog.objects.create(
                actor=actor,
                operation='user.unlock_login',
                resource=f'user:{user.pk}',
                detail={'locked': locked, 'via': 'command'},
            )
        if locked:
            self.stdout.write(f'已解除 {username} 的登录暂停，可以立即用密码登录。')
        else:
            self.stdout.write(f'{username} 当前没有登录暂停，已清零失败计数。')
