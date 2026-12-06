"""每日异常早报管理命令：可由宿主机/容器 cron 定时触发，按日幂等推送企业微信。"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from apps.business.services import exceptions_radar


class Command(BaseCommand):
    help = '计算全链路例外风险并向企业微信推送每日异常早报（按日幂等）。'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='仅计算并输出当日异常摘要，不实际推送企业微信也不写幂等回执。',
        )

    def handle(self, *args, **options):
        user_model = get_user_model()
        actor = (
            user_model.objects.filter(is_active=True)
            .filter(Q(role='admin') | Q(is_superuser=True))
            .order_by('pk')
            .first()
        )
        if actor is None:
            self.stderr.write(self.style.WARNING('未找到可用的管理员账号，已跳过每日异常早报。'))
            return

        if options.get('dry_run'):
            report = exceptions_radar.radar(actor)
            self.stdout.write(
                f'[dry-run] {report["date"]}: 共 {report["total_count"]} 项例外（高危 {report["high_count"]} 项）'
            )
            return

        day = timezone.localdate().isoformat()
        result = exceptions_radar.push_daily_brief(actor, f'cron-daily-brief-{day}')
        self.stdout.write(
            self.style.SUCCESS(
                f'每日异常早报处理完成（{result["date"]}）：异常 {result["total_exceptions"]} 项，'
                f'高危 {result["high_exceptions"]} 项，发送卡片 {result["sent_cards"]} 组，'
                f'触达 {result["total_recipients"]} 人次（企微启用={result["enabled"]}）。'
            )
        )
