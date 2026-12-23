"""应用进程里的后台巡查：每隔几分钟看一次有没有到点要做的事。

随应用一起启动和停止，不需要另装定时任务，网页升级后自动生效。每件事自己保证重复执行不出错；
同一时间只有一个进程在做，某一件出错只写日志，不影响其他几件和网页。
"""

import logging
import threading

from django.conf import settings
from django.db import close_old_connections, connection
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

INTERVAL = 300
FIRST_WAIT = 60  # 启动后先让网页和健康检查正常
LOCK = 731960914
TASKS = (
    'apps.business.services.inbox_drop.scan',
    'apps.business.services.mailroom.collect',
    'apps.business.services.agents.runner.daily',
    'apps.business.services.autopilot.runner.run',
)


def tick():
    """做一轮；别的进程正在做就跳过。返回做完的件数。"""
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [LOCK])
        if not cursor.fetchone()[0]:
            return 0
    done = 0
    try:
        for path in TASKS:
            try:
                import_string(path)()
                done += 1
            except Exception:
                logger.exception('后台巡查 %s 失败', path)
    finally:
        # 连接中途断开时锁已经随连接释放。
        if connection.connection is not None and not connection.connection.closed:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [LOCK])
    return done


def _loop(stop):
    wait = FIRST_WAIT
    while not stop.wait(wait):
        wait = INTERVAL
        close_old_connections()
        try:
            tick()
        except Exception:
            logger.exception('后台巡查没有运行')
        finally:
            connection.close()


def start():
    """返回停止信号；没有启用时返回 None。"""
    if not settings.BACKGROUND_TASKS:
        return None
    stop = threading.Event()
    threading.Thread(target=_loop, args=(stop,), name='erp-background', daemon=True).start()
    return stop
