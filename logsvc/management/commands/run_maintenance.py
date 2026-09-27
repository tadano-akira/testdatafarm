import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection

from accounts.maintenance import purge_auth_records
from logsvc import services
from mailinbox.runs import mark_timeouts


class Command(BaseCommand):
    help = "期限切れ処理・ファイル削除・停滞ジョブ検出・取りこぼし回収・孤立ファイル回収・認証記録の期限削除を実行する(1分間隔で実行する想定)。"

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=int, default=0, help="指定秒ごとに繰り返す(コンテナ常駐用)。0なら1回だけ実行。")

    def handle(self, *args, loop: int, **options):
        while True:
            # 常駐ループではリクエスト単位の接続整理が働かないため、毎回ここで行う(DB再起動後の復帰)
            close_old_connections()
            try:
                summary = services.run_maintenance()
                summary["auth_purged"] = purge_auth_records()
                summary["mail_timeouts"] = mark_timeouts()
                self.stdout.write(str(summary))
            except Exception as exc:  # 常駐時は1回の失敗で止めない
                if not loop:
                    raise
                self.stderr.write(f"maintenance failed: {exc!r}")
                connection.close()
            if not loop:
                return
            time.sleep(loop)
