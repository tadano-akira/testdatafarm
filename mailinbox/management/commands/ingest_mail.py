import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection

from logsvc.storage import StorageUnavailable
from mailinbox import ingest, r2


class Command(BaseCommand):
    help = "R2 に保存された受信メールを HDD と Mailpit へ取り込む。"

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=int, default=0, help="指定秒ごとに繰り返す(コンテナ常駐用)。0なら1回だけ実行。")

    def handle(self, *args, loop: int, **options):
        warned = False
        while True:
            close_old_connections()
            if not r2.is_configured():
                if not warned:
                    self.stderr.write("R2 の接続設定(R2_*)がないため、取り込みを待機します。")
                    warned = True
            else:
                try:
                    result = ingest.ingest_once(r2.get_store())
                    if result.imported or result.failed or result.cleaned or result.errors or not loop:
                        self.stdout.write(
                            f"imported={result.imported} failed={result.failed} skipped={result.skipped} "
                            f"cleaned={result.cleaned} errors={len(result.errors)}"
                        )
                except StorageUnavailable as exc:
                    self.stderr.write(f"保存領域が利用できないため取り込みを見送りました: {exc}")
                except Exception as exc:  # 常駐時は1回の失敗で止めない
                    if not loop:
                        raise
                    self.stderr.write(f"ingest failed: {exc!r}")
                    connection.close()
            if not loop:
                return
            time.sleep(loop)
