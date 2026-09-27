import signal
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection

from mailinbox.runner import Runner


class Command(BaseCommand):
    help = "コネクターによる登録・認証を実行する(常駐)。"

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=1.0, help="処理の間隔(秒)")

    def handle(self, *args, interval: float, **options):
        stopping = False

        def stop(signum, frame):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)

        runner = Runner()
        recovered = runner.recover()
        if recovered:
            self.stderr.write(f"処理中のまま残っていた {recovered} 件を「要確認」にしました。")
        self.stdout.write("mailtest runner started")
        while not stopping:
            close_old_connections()
            try:
                runner.tick()
            except Exception as exc:  # 1回の失敗で止めない
                self.stderr.write(f"tick failed: {exc!r}")
                connection.close()
            time.sleep(interval)
        # 実行中のステップを最後まで終え、結果を反映してから終了する(docker stop の猶予内)
        runner.shutdown()
        self.stdout.write("mailtest runner stopped")
