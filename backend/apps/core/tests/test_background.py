"""后台巡查：一件出错不影响别的，同一时间只有一个进程在做，测试和关闭时不启动。"""

from unittest.mock import Mock, patch

import psycopg2
from django.db import connection
from django.test import TestCase, override_settings

from apps.core import background


class BackgroundTests(TestCase):
    def test_one_failing_task_does_not_stop_the_others(self):
        good = Mock()
        with (
            patch.object(background, 'TASKS', ('bad', 'good')),
            patch.object(background, 'import_string', side_effect=lambda name: {'good': good}[name]),
            self.assertLogs('apps.core.background', 'ERROR'),
        ):
            self.assertEqual(background.tick(), 1)
            self.assertEqual(background.tick(), 1)
        self.assertEqual(good.call_count, 2)

    def test_nothing_runs_while_another_process_is_working(self):
        settings = connection.settings_dict
        other = psycopg2.connect(
            dbname=settings['NAME'], user=settings['USER'], password=settings['PASSWORD'],
            host=settings['HOST'], port=settings['PORT'],
        )  # fmt: skip
        task = Mock()
        try:
            other.cursor().execute('SELECT pg_advisory_lock(%s)', [background.LOCK])
            with (
                patch.object(background, 'TASKS', ('x',)),
                patch.object(background, 'import_string', return_value=task),
            ):
                self.assertEqual(background.tick(), 0)
        finally:
            other.close()
        task.assert_not_called()

    def test_every_task_exists_and_the_switch_works(self):
        for path in background.TASKS:
            self.assertTrue(callable(background.import_string(path)))
        self.assertIsNone(background.start())
        with override_settings(BACKGROUND_TASKS=True), patch.object(background, '_loop') as loop:
            stop = background.start()
        self.assertFalse(stop.is_set())
        loop.assert_called_once_with(stop)
