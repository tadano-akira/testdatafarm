from celery import shared_task
from django.db import InterfaceError, OperationalError

from . import services


@shared_task(name="logsvc.run_job", bind=True, acks_late=True, max_retries=3)
def run_job(self, job_id: str) -> str:
    """生成キュー専用ワーカー(solo プール、1プロセス)で実行する。

    solo プールのワーカーは非デーモンのため、この中から ProcessPoolExecutor を起動できる。
    自動再試行はジョブ取得時のDB接続障害など一時的なものに限る。生成中の失敗は failed とし再試行しない。
    """
    try:
        return services.execute_job(job_id)
    except (OperationalError, InterfaceError) as exc:
        raise self.retry(exc=exc, countdown=30)
