"""岗位助手每日巡查：可由 cron 定时执行，同一天重复执行不重复查；没有定时任务时负责人打开工作台会自动查。"""

from django.core.management.base import BaseCommand

from apps.business.services.agents import runner


class Command(BaseCommand):
    help = '运行已启用的岗位助手（按日幂等）。'

    def add_arguments(self, parser):
        parser.add_argument('--force', action='store_true', help='今天查过也重新查一遍。')

    def handle(self, *args, **options):
        for label, outcome in runner.run_all(force=options['force']):
            self.stdout.write(f'{label}：{outcome}')
