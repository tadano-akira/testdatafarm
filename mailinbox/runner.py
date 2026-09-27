"""コネクターによる登録・認証の実行エンジン(仕様書第5節・第7.2節)。

- 実行ごとに、登録の速度(件/秒)と同時実行数、認証の同時実行数を守る。
- HTTP 通信はワーカースレッド、DB の更新はすべてメインスレッドで行う。
- 状態は条件付き更新で進め、先の状態を巻き戻さない(受信処理と並行して動くため)。
- 一時的な失敗は回数を限って再試行する。結果不明(送信後に応答なし)はやり直さず「要確認」にする。
- 停止中の実行では新しい処理を始めない。再起動時、処理中のまま残ったアカウントは「要確認」にする。
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable

from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from . import connectors
from .connectors.base import FAILED, OK, RETRY, UNKNOWN, StepResult
from .models import AccountEvent, AccountStatus, AllowedTargetDomain, InboundMail, InboundMailStatus, RunMode, RunStatus, TestAccount, TestRun
from .net import HttpClient, HttpRetryable, HttpUnknown, RequestsTransport, TargetNotAllowed, allowed_domains_from

logger = logging.getLogger("mailinbox")

UNKNOWN_ON_RESTART = "結果不明(処理中に実行エンジンが停止)"


@dataclass
class _Task:
    kind: str  # register / verify
    account_id: int
    run_id: int
    future: Future


@dataclass
class _Bucket:
    tokens: float = 1.0
    updated: float = field(default_factory=time.monotonic)


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(1800, 30 * 2 ** max(0, attempts - 1)))


def _event(account_id: int, kind: str, result: StepResult) -> None:
    ok = {OK: True, FAILED: False, RETRY: False, UNKNOWN: None}[result.outcome]
    AccountEvent.objects.create(account_id=account_id, kind=kind, ok=ok, http_status=result.http_status, detail=result.detail[:300])


def run_step(func: Callable[[HttpClient], StepResult], allowed, transport_factory) -> StepResult:
    """ワーカースレッドで1ステップを実行し、例外を StepResult に変換する。"""
    client = HttpClient(allowed=allowed, transport=transport_factory())
    try:
        return func(client)
    except TargetNotAllowed as exc:
        return StepResult(FAILED, detail=f"アクセス拒否: {exc}")
    except HttpRetryable as exc:
        return StepResult(RETRY, detail=f"接続できませんでした: {exc}")
    except HttpUnknown as exc:
        return StepResult(UNKNOWN, detail=f"結果不明: {exc}")
    except Exception as exc:  # コネクターの想定外の例外
        logger.exception("connector step failed")
        return StepResult(UNKNOWN, detail=f"結果不明: {type(exc).__name__}")


class Runner:
    def __init__(self, transport_factory=RequestsTransport, max_workers: int | None = None, executor=None):
        self.transport_factory = transport_factory
        # executor はテストで同期実行に差し替えられるようにしている
        self.pool = executor or ThreadPoolExecutor(
            max_workers=max_workers or settings.MAILTEST_MAX_WORKERS, thread_name_prefix="mailtest"
        )
        self.tasks: list[_Task] = []
        self.buckets: dict[int, _Bucket] = {}

    # ---- 起動時の回復 ----
    def recover(self) -> int:
        """前回の停止で処理中のまま残ったアカウントを「要確認」にする。二重登録・二重認証を避けるため再実行しない。"""
        stuck = TestAccount.objects.filter(
            run__mode=RunMode.CONNECTOR, status__in=[AccountStatus.REGISTERING, AccountStatus.VERIFYING]
        )
        ids = list(stuck.values_list("id", flat=True))
        for account_id in ids:
            AccountEvent.objects.create(account_id=account_id, kind="system", ok=None, detail=UNKNOWN_ON_RESTART)
        return TestAccount.objects.filter(id__in=ids).update(status=AccountStatus.NEEDS_REVIEW, last_error=UNKNOWN_ON_RESTART)

    # ---- 1回分の処理 ----
    def tick(self) -> None:
        self._collect(wait=False)
        runs = list(TestRun.objects.filter(status=RunStatus.RUNNING, mode=RunMode.CONNECTOR))
        if not runs:
            return
        allowed = allowed_domains_from(AllowedTargetDomain.objects.all())
        for run in runs:
            try:
                connector = connectors.get_connector(run.connector, run.connector_config)
            except ValueError as exc:
                logger.error("run %s: %s", run.run_id, exc)
                continue
            self._schedule_registrations(run, connector, allowed)
            self._schedule_verifications(run, connector, allowed)
        # すぐ終わったステップの結果は、次の周回を待たずに反映する
        self._collect(wait=False)

    def shutdown(self) -> None:
        """実行中のステップの完了を待ち、結果を反映してから終了する。"""
        self._collect(wait=True)
        self.pool.shutdown(wait=True)

    # ---- 登録 ----
    def _inflight(self, run: TestRun, kind: str) -> int:
        return sum(1 for t in self.tasks if t.run_id == run.pk and t.kind == kind)

    def _take_tokens(self, run: TestRun, want: int) -> int:
        # 開始直後から1秒分(登録速度ぶん、最低1件)を使えるようにする
        bucket = self.buckets.setdefault(run.pk, _Bucket(tokens=max(1.0, run.register_rate)))
        now = time.monotonic()
        burst = max(1.0, run.register_rate)
        bucket.tokens = min(burst, bucket.tokens + (now - bucket.updated) * run.register_rate)
        bucket.updated = now
        n = min(want, int(bucket.tokens))
        bucket.tokens -= n
        return n

    def _schedule_registrations(self, run, connector, allowed) -> None:
        free = run.register_concurrency - self._inflight(run, "register")
        if free <= 0:
            return
        now = timezone.now()
        candidates = run.accounts.filter(
            Q(status=AccountStatus.PENDING) | Q(status=AccountStatus.RETRY_WAIT, next_attempt_at__lte=now)
        ).order_by("seq").values_list("id", "email", "status", "profile")[:free]
        candidates = list(candidates)
        n = self._take_tokens(run, len(candidates)) if candidates else 0
        for account_id, email, status, profile in candidates[:n]:
            claimed = TestAccount.objects.filter(id=account_id, status=status).update(
                status=AccountStatus.REGISTERING, attempts=F("attempts") + 1, next_attempt_at=None
            )
            if not claimed:
                continue
            account = {"email": email, "profile": profile or {}}
            fut = self.pool.submit(run_step, lambda c, a=account: connector.register(a, c), allowed, self.transport_factory)
            self.tasks.append(_Task("register", account_id, run.pk, fut))

    # ---- 認証 ----
    def _verification_url(self, account: TestAccount, connector) -> tuple[str | None, bool]:
        """(認証URL, 対象メールがあるか) を返す。"""
        from .ingest import raw_path_for

        found_target = False
        mails = account.mails.filter(status=InboundMailStatus.IMPORTED).order_by("received_at")
        for mail in mails:
            if not connector.is_target_mail(envelope_from=mail.envelope_from, header_from=mail.header_from, subject=mail.subject):
                continue
            found_target = True
            try:
                url = connector.find_verification_url(raw_path_for(mail.raw_path).read_bytes())
            except (OSError, ValueError):
                logger.exception("read mail failed receipt=%s", mail.receipt_id)
                continue
            if url:
                return url, True
        return None, found_target

    def _schedule_verifications(self, run, connector, allowed) -> None:
        free = run.verify_concurrency - self._inflight(run, "verify")
        if free <= 0:
            return
        now = timezone.now()
        candidates = run.accounts.filter(status=AccountStatus.MAIL_RECEIVED).filter(
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)
        ).order_by("mail_received_at")[: free * 3]
        started = 0
        for account in candidates:
            if started >= free:
                break
            url, has_target = self._verification_url(account, connector)
            if url is None:
                if has_target:
                    TestAccount.objects.filter(id=account.id, status=AccountStatus.MAIL_RECEIVED).update(
                        status=AccountStatus.NEEDS_REVIEW, last_error="認証メールに指定形式のURLが見つかりません"
                    )
                continue
            claimed = TestAccount.objects.filter(id=account.id, status=AccountStatus.MAIL_RECEIVED).update(
                status=AccountStatus.VERIFYING, verify_attempts=F("verify_attempts") + 1, next_attempt_at=None
            )
            if not claimed:
                continue
            fut = self.pool.submit(run_step, lambda c, u=url: connector.verify(u, c), allowed, self.transport_factory)
            self.tasks.append(_Task("verify", account.id, run.pk, fut))
            started += 1

    # ---- 結果の反映 ----
    def _collect(self, wait: bool) -> None:
        remaining = []
        for task in self.tasks:
            if not wait and not task.future.done():
                remaining.append(task)
                continue
            try:
                result = task.future.result()
            except Exception as exc:  # run_step 自体の想定外の失敗
                result = StepResult(UNKNOWN, detail=f"結果不明: {type(exc).__name__}")
            try:
                (self._apply_register if task.kind == "register" else self._apply_verify)(task, result)
            except Exception:
                logger.exception("apply result failed account=%s", task.account_id)
        self.tasks = remaining

    def _apply_register(self, task: _Task, result: StepResult) -> None:
        _event(task.account_id, "register", result)
        now = timezone.now()
        acc = TestAccount.objects.select_related("run").get(id=task.account_id)
        if result.outcome == OK:
            TestAccount.objects.filter(id=acc.id, registered_at__isnull=True).update(registered_at=now)
            # 登録の応答より先にメールが届いていれば「メール受信済み」のまま進める
            TestAccount.objects.filter(id=acc.id, status=AccountStatus.REGISTERING).update(
                status=AccountStatus.AWAITING_MAIL, last_error=""
            )
            return
        if result.outcome == RETRY and acc.attempts < acc.run.max_attempts:
            wait = timedelta(seconds=result.retry_after) if result.retry_after is not None else _backoff(acc.attempts)
            TestAccount.objects.filter(id=acc.id, status=AccountStatus.REGISTERING).update(
                status=AccountStatus.RETRY_WAIT, next_attempt_at=now + wait, last_error=result.detail[:500]
            )
            return
        TestAccount.objects.filter(id=acc.id, status=AccountStatus.REGISTERING).update(
            status=AccountStatus.NEEDS_REVIEW, last_error=result.detail[:500]
        )

    def _apply_verify(self, task: _Task, result: StepResult) -> None:
        _event(task.account_id, "verify", result)
        now = timezone.now()
        acc = TestAccount.objects.select_related("run").get(id=task.account_id)
        if result.outcome == OK:
            TestAccount.objects.filter(id=acc.id, status=AccountStatus.VERIFYING).update(
                status=AccountStatus.VERIFIED, verified_at=now, last_error=""
            )
            return
        if result.outcome == RETRY and acc.verify_attempts < acc.run.max_attempts:
            wait = timedelta(seconds=result.retry_after) if result.retry_after is not None else _backoff(acc.verify_attempts)
            TestAccount.objects.filter(id=acc.id, status=AccountStatus.VERIFYING).update(
                status=AccountStatus.MAIL_RECEIVED, next_attempt_at=now + wait, last_error=result.detail[:500]
            )
            return
        TestAccount.objects.filter(id=acc.id, status=AccountStatus.VERIFYING).update(
            status=AccountStatus.NEEDS_REVIEW, last_error=result.detail[:500]
        )
