"""要確認の再試行・エラー記録の文言・サンプル対象サービスの上限表示のテスト。"""

from __future__ import annotations

import pytest
from django.conf import settings as django_settings
from django.urls import reverse

from mailinbox import runs
from mailinbox.connectors.base import page_hint
from mailinbox.models import AccountEvent, AccountStatus, RunStatus
from sampletarget.views import remaining_today
from tests.test_connectors import deliver_outbox_to_ingest, make_runner, mail_dir, no_mailpit, target  # noqa: F401
from tests.test_web import make_user

pytestmark = pytest.mark.django_db


def test_default_sample_limit_is_250():
    assert django_settings.SAMPLE_TARGET_DAILY_LIMIT == 250


def test_page_hint_extracts_title_and_message():
    html = "<html><head><title>受付停止中</title></head><body><h1>受付停止中</h1><p>本日の受付上限に達しました。</p></body></html>"
    assert page_hint(html) == "受付停止中 / 本日の受付上限に達しました。"
    assert page_hint("plain text body") == "plain text body"


def test_limit_hit_then_retry_after_reset(target, mail_dir, no_mailpit, settings):
    settings.SAMPLE_TARGET_DAILY_LIMIT = 2
    run = runs.create_run(count=4, connector="email_form", connector_config=target, register_rate=100,
                          register_concurrency=4, verify_concurrency=4, max_attempts=1)
    runs.start_run(run)
    runner = make_runner()
    runner.tick()
    runner._collect(wait=True)
    summary = {s["status"]: s["count"] for s in runs.status_summary(run)}
    assert summary[AccountStatus.AWAITING_MAIL] == 2 and summary[AccountStatus.NEEDS_REVIEW] == 2
    failed = run.accounts.filter(status=AccountStatus.NEEDS_REVIEW).first()
    assert "429" in failed.last_error and "本日の受付上限に達しました" in failed.last_error  # 相手の画面の文言も残す

    runs.finish_run(run)
    settings.SAMPLE_TARGET_DAILY_LIMIT = 10  # 上限が戻ったつもり
    assert runs.retry_unregistered(run) == 2
    run.refresh_from_db()
    assert run.status == RunStatus.PAUSED  # 終了した実行は停止中に戻る
    assert run.accounts.filter(status=AccountStatus.PENDING).count() == 2
    runs.resume_run(run)
    runner.tick()
    runner._collect(wait=True)
    assert run.accounts.filter(status=AccountStatus.AWAITING_MAIL).count() == 4
    deliver_outbox_to_ingest()
    runner.tick()
    runner._collect(wait=True)
    assert run.accounts.filter(status=AccountStatus.VERIFIED).count() == 4

    with pytest.raises(runs.RunError, match="やり直せるアカウントはありません"):
        runs.retry_unregistered(run)


def test_retry_skips_registered_and_unknown(target):
    run = runs.create_run(count=3, connector="email_form", connector_config=target)
    runs.start_run(run)
    a1, a2, a3 = run.accounts.order_by("seq")
    run.accounts.update(status=AccountStatus.NEEDS_REVIEW, last_error="x")
    type(a1).objects.filter(pk=a2.pk).update(registered_at=a2.updated_at)  # 登録済み(認証で失敗した等)
    AccountEvent.objects.create(account=a3, kind="register", ok=None, detail="結果不明")  # 相手側で登録済みかもしれない
    assert runs.retry_unregistered(run) == 1
    assert list(run.accounts.filter(status=AccountStatus.PENDING).values_list("seq", flat=True)) == [1]


def test_retry_not_for_receive_only_or_draft(target):
    receive = runs.create_run(count=1)
    with pytest.raises(runs.RunError):
        runs.retry_unregistered(receive)
    draft = runs.create_run(count=1, connector="email_form", connector_config=target)
    with pytest.raises(runs.RunError):
        runs.retry_unregistered(draft)


def test_pages_show_remaining_and_retry_button(client, target, settings):
    settings.SAMPLE_TARGET_DAILY_LIMIT = 1
    admin = make_user("admin@example.com")
    admin.is_staff = True
    admin.save()
    client.force_login(admin)
    assert "あと <strong>1通</strong>" in client.get(reverse("mailinbox:run_new")).content.decode()
    assert remaining_today() == 1

    data = {"count": 3, "mail_timeout_minutes": 30, "memo": "", "mode": "connector", "connector": "email_form",
            "register_rate": 1, "register_concurrency": 1, "verify_concurrency": 1, "max_attempts": 1}
    data.update({f"email_form-{k}": v for k, v in target.items()})
    target_url = django_settings.PUBLIC_BASE_URL
    assert target["signup_url"].startswith(target_url)
    resp = client.post(reverse("mailinbox:run_new"), data, follow=True)
    assert "あと1通しか送れません" in resp.content.decode()

    run = runs.TestRun.objects.get()
    runs.start_run(run)
    run.accounts.update(status=AccountStatus.NEEDS_REVIEW)
    html = client.get(reverse("mailinbox:run_detail", args=[run.run_id])).content.decode()
    assert "3件を「登録待ち」に戻す" in html
    resp = client.post(reverse("mailinbox:run_action", args=[run.run_id, "retry"]), follow=True)
    assert "3件を「登録待ち」に戻しました" in resp.content.decode()
