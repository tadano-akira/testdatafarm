"""メールテストの実行台帳(仕様書第5節・第6節)。

- 実行の作成時にアドレスを一括生成する: tdf-<実行ID>-<連番6桁>@<ドメイン>
- 受信メールは宛先でアカウントに関連付け、状態を進める。後から届いたメールで状態を巻き戻さない。
- 「受信のみ」モードでは、開始時に全アカウントを「メール待ち」にする(登録は手作業・別ツール)。
"""

from __future__ import annotations

import csv
import io
import logging
import re
import secrets
import string
from datetime import timedelta
from typing import Iterable, Iterator

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from . import connectors, mailpit
from .models import AccountEvent, AccountStatus, AllowedTargetDomain, InboundMail, RunMode, RunStatus, TestAccount, TestRun
from .net import allowed_domains_from, host_allowed

logger = logging.getLogger("mailinbox")

MAX_ACCOUNTS = 10_000
RUN_ID_RE = re.compile(r"^[a-z0-9]{1,24}$")

# メール受信で「メール受信済み」へ進めてよい状態。これより先の状態は巻き戻さない。
RECEIVABLE_STATUSES = (AccountStatus.PENDING, AccountStatus.REGISTERING, AccountStatus.AWAITING_MAIL, AccountStatus.RETRY_WAIT)


class RunError(Exception):
    pass


def make_address(run_id: str, seq: int, domain: str | None = None) -> str:
    return f"{settings.MAIL_ADDRESS_PREFIX}{run_id}-{seq:06d}@{domain or settings.MAIL_ADDRESS_DOMAIN}"


def next_run_id(now=None) -> str:
    """run20260927a, run20260927b, ... z, aa, ab ... の順に採番する。"""
    base = f"run{(now or timezone.localtime()):%Y%m%d}"
    used = set(TestRun.objects.filter(run_id__startswith=base).values_list("run_id", flat=True))
    letters = string.ascii_lowercase
    candidates = list(letters) + [a + b for a in letters for b in letters]
    for suffix in candidates:
        if base + suffix not in used:
            return base + suffix
    raise RunError("本日の実行IDの上限に達しました。")


def check_target_url(url: str) -> None:
    """URL が https で、許可ドメインに含まれることを確認する(名前解決による内部アドレスの確認は実アクセス時に行う)。"""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme != "https" and not settings.MAILTEST_ALLOW_HTTP:
        raise RunError(f"https のURLを指定してください: {url}")
    if not host_allowed(parts.hostname or "", allowed_domains_from(AllowedTargetDomain.objects.all())):
        raise RunError(f"許可ドメインに登録されていないドメインです: {parts.hostname}(管理画面の「許可ドメイン」で登録してください)")


def check_connector_targets(connector_key: str, config: dict) -> None:
    """コネクターがアクセスする URL が、すべて許可ドメインに含まれることを確認する。"""
    for url in connectors.get_connector(connector_key, config).target_urls():
        check_target_url(url)


@transaction.atomic
def create_run(
    *,
    count: int,
    user=None,
    memo: str = "",
    mail_timeout_minutes: int = 60,
    run_id: str | None = None,
    connector: str = "",
    connector_config: dict | None = None,
    register_rate: float = 1.0,
    register_concurrency: int = 2,
    verify_concurrency: int = 2,
    max_attempts: int = 3,
) -> TestRun:
    if not 1 <= count <= MAX_ACCOUNTS:
        raise RunError(f"件数は1〜{MAX_ACCOUNTS:,}で指定してください。")
    connector_config = dict(connector_config or {})
    connector_obj = None
    if connector:
        check_connector_targets(connector, connector_config)
        connector_obj = connectors.get_connector(connector, connector_config)
        if connector_obj.needs_profile and connector_config.get("profile_source") != "set":
            # 同じ登録データを再現できるよう、シードと年齢の基準日を設定に固定する
            if connector_config.get("seed") is None:
                connector_config["seed"] = secrets.randbelow(2**32)
            connector_config.setdefault("reference_date", timezone.localdate().isoformat())
            connector_obj = connectors.get_connector(connector, connector_config)
    run_id = run_id or next_run_id()
    if not RUN_ID_RE.match(run_id):
        raise RunError("実行IDは英小文字と数字の24文字以内にしてください。")
    domain = settings.MAIL_ADDRESS_DOMAIN
    run = TestRun.objects.create(
        run_id=run_id,
        memo=memo[:200],
        mode=RunMode.CONNECTOR if connector else RunMode.RECEIVE_ONLY,
        account_count=count,
        address_domain=domain,
        mail_timeout_minutes=mail_timeout_minutes,
        connector=connector,
        connector_config=connector_config,
        register_rate=register_rate,
        register_concurrency=register_concurrency,
        verify_concurrency=verify_concurrency,
        max_attempts=max_attempts,
        created_by=user,
    )
    profiles = _profiles(connector_obj, run_id, domain, count, connector_config)
    if connector_config.get("user_set_name"):
        run.connector_config = connector_config
        run.save(update_fields=["connector_config"])
    TestAccount.objects.bulk_create(
        [
            TestAccount(run=run, seq=i, email=make_address(run_id, i, domain), profile=profiles[i - 1] if profiles else {})
            for i in range(1, count + 1)
        ],
        batch_size=1000,
    )
    return run


def _profiles(connector_obj, run_id: str, domain: str, count: int, config: dict) -> list[dict] | None:
    """追加入力ありのコネクターのとき、アカウントごとの登録データを作る(メールはテスト用アドレス)。"""
    import datetime as dt

    from testdata import users

    if connector_obj is None or not connector_obj.needs_profile:
        return None
    if config.get("profile_source") == "set":
        # 保存したテストユーザーを写し取る(後でセットを編集・削除しても、この実行には影響しない)
        from testusers import sets
        from testusers.models import TestUserSet

        try:
            rows = sets.profiles_for_run(config.get("user_set"), count)
        except sets.SetError as exc:
            raise RunError(str(exc)) from exc
        user_set = TestUserSet.objects.get(pk=config["user_set"])
        config["user_set_name"], config["user_set_count"] = user_set.name, user_set.count
        return [dict(row, email=make_address(run_id, i, domain)) for i, row in enumerate(rows, start=1)]
    spec = connector_obj.profile_spec(count, dt.date.fromisoformat(config["reference_date"]))
    try:
        spec.validate()
    except users.SpecError as exc:
        raise RunError(str(exc)) from exc
    return list(users.iter_users(spec, email_for=lambda i: make_address(run_id, i, domain)))


# ---------------------------------------------------------------------------
# 実行の操作
# ---------------------------------------------------------------------------


@transaction.atomic
def start_run(run: TestRun) -> None:
    run = TestRun.objects.select_for_update().get(pk=run.pk)
    if run.status != RunStatus.DRAFT:
        raise RunError("準備中の実行だけを開始できます。")
    now = timezone.now()
    if run.mode == RunMode.CONNECTOR:
        # 作成後に許可ドメインが外された場合に備え、開始時にも確認する。登録は実行エンジンが順に行う。
        check_connector_targets(run.connector, run.connector_config)
    if run.mode == RunMode.RECEIVE_ONLY:
        # 登録は手作業・別ツールで行う前提。開始時点で全件を「メール待ち」にする。
        run.accounts.filter(status=AccountStatus.PENDING).update(status=AccountStatus.AWAITING_MAIL, registered_at=now)
    run.status, run.started_at = RunStatus.RUNNING, now
    run.save(update_fields=["status", "started_at"])


def _set_status(run: TestRun, allowed: tuple[str, ...], new: str, message: str, **fields) -> None:
    updated = TestRun.objects.filter(pk=run.pk, status__in=allowed).update(status=new, **fields)
    if not updated:
        raise RunError(message)


def pause_run(run: TestRun) -> None:
    _set_status(run, (RunStatus.RUNNING,), RunStatus.PAUSED, "実行中の実行だけを停止できます。", paused_at=timezone.now())


def resume_run(run: TestRun) -> None:
    _set_status(run, (RunStatus.PAUSED,), RunStatus.RUNNING, "停止中の実行だけを再開できます。", paused_at=None)


def finish_run(run: TestRun) -> None:
    _set_status(
        run, (RunStatus.RUNNING, RunStatus.PAUSED), RunStatus.FINISHED, "実行中・停止中の実行だけを終了できます。", finished_at=timezone.now()
    )


def retryable_accounts(run: TestRun):
    """「要確認」のうち、登録をやり直しても二重登録にならないアカウント。

    登録が一度も成功しておらず(registered_at が空)、結果不明の記録もないものに限る。
    結果不明のアカウントは相手側で登録済みの可能性があるため対象にしない。
    """
    unknown = (
        AccountEvent.objects.filter(account__run=run, ok__isnull=True)
        .exclude(kind="system", detail="再試行のため「登録待ち」に戻しました")
        .values("account_id")
    )
    return run.accounts.filter(status=AccountStatus.NEEDS_REVIEW, registered_at__isnull=True).exclude(id__in=unknown)


@transaction.atomic
def retry_unregistered(run: TestRun) -> int:
    """要確認のうち未登録のアカウントを「登録待ち」に戻す。終了した実行は「停止中」に戻す(再開で登録が始まる)。"""
    run = TestRun.objects.select_for_update().get(pk=run.pk)
    if run.mode != RunMode.CONNECTOR:
        raise RunError("コネクターの実行だけが対象です。")
    if run.status == RunStatus.DRAFT:
        raise RunError("開始前の実行は対象外です。")
    ids = list(retryable_accounts(run).values_list("id", flat=True))
    if not ids:
        raise RunError("やり直せるアカウントはありません(登録済み・結果不明のアカウントは対象外です)。")
    TestAccount.objects.filter(id__in=ids).update(
        status=AccountStatus.PENDING, attempts=0, next_attempt_at=None, last_error=""
    )
    AccountEvent.objects.bulk_create(
        [AccountEvent(account_id=i, kind="system", ok=None, detail="再試行のため「登録待ち」に戻しました") for i in ids]
    )
    if run.status == RunStatus.FINISHED:
        run.status, run.finished_at, run.paused_at = RunStatus.PAUSED, None, timezone.now()
        run.save(update_fields=["status", "finished_at", "paused_at"])
    return len(ids)


def delete_run(run: TestRun) -> dict:
    """実行とアカウント、関連する受信メール(HDD・Mailpit)を削除する(仕様書第8節「清掃」)。"""
    from .ingest import raw_path_for

    run = TestRun.objects.get(pk=run.pk)  # 呼び出し元の古い状態で判定しない
    if run.status == RunStatus.RUNNING:
        raise RunError("実行中の実行は削除できません。停止または終了してから削除してください。")
    mails = list(InboundMail.objects.filter(account__run=run))
    mailpit_ids = [m.mailpit_id for m in mails if m.mailpit_id]
    mailpit_deleted = 0
    if mailpit_ids:
        mailpit.delete_messages(mailpit_ids)  # 失敗したら例外。台帳を消す前に止める
        mailpit_deleted = len(mailpit_ids)
    files_deleted = 0
    for m in mails:
        try:
            raw_path_for(m.raw_path).unlink()
            files_deleted += 1
        except FileNotFoundError:
            pass
    with transaction.atomic():
        InboundMail.objects.filter(pk__in=[m.pk for m in mails]).delete()
        run.delete()
    return {"mails": len(mails), "files": files_deleted, "mailpit": mailpit_deleted}


# ---------------------------------------------------------------------------
# 受信メールとの関連付け・期限切れ
# ---------------------------------------------------------------------------


def link_mail(mail: InboundMail) -> TestAccount | None:
    """受信メールを宛先のアカウントに関連付け、必要なら「メール受信済み」へ進める。"""
    account = TestAccount.objects.select_related("run").filter(email=mail.envelope_to).first()
    if account is None:
        return None
    InboundMail.objects.filter(pk=mail.pk).update(account=account)
    mail.account = account
    run = account.run
    if run.mode == RunMode.CONNECTOR:
        # コネクターの実行では、指定した送信元・件名の認証メールだけで状態を進める
        try:
            connector = connectors.get_connector(run.connector, run.connector_config)
        except ValueError:
            return account
        if not connector.is_target_mail(envelope_from=mail.envelope_from, header_from=mail.header_from, subject=mail.subject):
            return account
    TestAccount.objects.filter(pk=account.pk, mail_received_at__isnull=True).update(mail_received_at=mail.received_at)
    # 状態は条件付きで更新し、認証完了などの先の状態を巻き戻さない
    TestAccount.objects.filter(pk=account.pk, status__in=RECEIVABLE_STATUSES).update(status=AccountStatus.MAIL_RECEIVED)
    # 期限切れで「要確認」にした後に届いた場合は、受信済みに戻す
    TestAccount.objects.filter(pk=account.pk, status=AccountStatus.NEEDS_REVIEW, last_error=TIMEOUT_ERROR).update(
        status=AccountStatus.MAIL_RECEIVED, last_error=""
    )
    return account


TIMEOUT_ERROR = "メール未着(期限切れ)"


def mark_timeouts(now=None) -> int:
    """実行中の実行で、期限内にメールが届かないアカウントを「要確認」にする。"""
    now = now or timezone.now()
    total = 0
    for run in TestRun.objects.filter(status=RunStatus.RUNNING):
        cutoff = now - timedelta(minutes=run.mail_timeout_minutes)
        total += run.accounts.filter(status=AccountStatus.AWAITING_MAIL, registered_at__lt=cutoff).update(
            status=AccountStatus.NEEDS_REVIEW, last_error=TIMEOUT_ERROR
        )
    return total


# ---------------------------------------------------------------------------
# 集計・出力
# ---------------------------------------------------------------------------


def run_connector(run: TestRun):
    return connectors.get_connector(run.connector, run.connector_config) if run.mode == RunMode.CONNECTOR else None


def status_summary(run: TestRun) -> list[dict]:
    counts = dict(run.accounts.values_list("status").annotate(n=Count("id")))
    return [{"status": value, "label": label, "count": counts.get(value, 0)} for value, label in AccountStatus.choices]


def _elapsed(start, end) -> str:
    if not start or not end:
        return ""
    return f"{(end - start).total_seconds():.0f}"


def _fmt(value) -> str:
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S") if value else ""


CSV_HEADER = ["seq", "email", "status", "registered_at", "mail_received_at", "verified_at", "seconds_to_mail", "seconds_to_verify", "mails", "attempts", "last_error"]
# 登録データの列(追加入力ありのコネクター)。パスワードは CSV に出さない(仕様書第6節)
PROFILE_CSV_FIELDS = [
    "last_name", "first_name", "last_name_kana", "first_name_kana", "gender", "birth_date",
    "postal_code", "prefecture", "city", "town", "street", "building", "phone",
]


def iter_csv(run: TestRun) -> Iterator[str]:
    """実行結果のCSV(仕様書第6節)。認証URL・トークンは含めない。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")

    def flush() -> str:
        value = buf.getvalue()
        buf.seek(0)
        buf.truncate()
        return value

    with_profile = bool(run_connector(run) and run_connector(run).needs_profile)
    writer.writerow(CSV_HEADER + (PROFILE_CSV_FIELDS if with_profile else []))
    yield flush()
    accounts = run.accounts.annotate(mail_count=Count("mails")).order_by("seq")
    for a in accounts.iterator(chunk_size=1000):
        profile_cols = [a.profile.get(k, "") for k in PROFILE_CSV_FIELDS] if with_profile else []
        writer.writerow(
            [
                a.seq,
                a.email,
                a.get_status_display(),
                _fmt(a.registered_at),
                _fmt(a.mail_received_at),
                _fmt(a.verified_at),
                _elapsed(a.registered_at, a.mail_received_at),
                _elapsed(a.registered_at, a.verified_at),
                a.mail_count,
                a.attempts,
                a.last_error,
            ]
            + profile_cols
        )
        yield flush()


def iter_addresses(run: TestRun) -> Iterable[str]:
    for email in run.accounts.order_by("seq").values_list("email", flat=True).iterator(chunk_size=2000):
        yield email + "\n"
