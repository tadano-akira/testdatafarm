"""保存したテストユーザー(セット)と、メールテストでの利用のテスト。"""

from __future__ import annotations

import csv
import datetime as dt
import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from mailinbox import runs
from mailinbox.models import AccountStatus, TestRun
from sampletarget.models import SampleSignup
from testdata import users
from testusers import sets
from testusers.models import TestUser, TestUserSet
from tests.test_connectors import BASE, make_runner, mail_dir, target  # noqa: F401
from tests.test_profile_connector import MAPPING
from tests.test_web import make_user

pytestmark = pytest.mark.django_db

REF = dt.date(2026, 9, 28)


def spec(count=5, seed=11) -> users.UserSpec:
    return users.UserSpec(count=count, seed=seed, reference_date=REF)


def edited_csv(user_set: TestUserSet, edit=None, encoding="utf-8-sig") -> bytes:
    """セットを書き出し、Excel で編集したつもりで一部を書き換えた CSV を返す。"""
    text = b"".join(users.export_csv(sets.iter_rows(user_set))).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    if edit:
        edit(rows)
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    return buf.getvalue().encode(encoding)


# ---- 保存・追加 ----


def test_save_and_append_continue_numbering():
    s = sets.save_generated(spec(count=5), name="顧客テスト")
    assert s.count == 5 and s.source == "generated"
    sets.save_generated(spec(count=3), user_set=s)  # 同じシードで追加
    s.refresh_from_db()
    assert s.count == 8 and list(s.users.values_list("no", flat=True)) == list(range(1, 9))
    names = [u["email"] for u in sets.iter_rows(s)]
    assert len(set(names)) == 8  # 番号の続きから作るので重複しない
    assert list(sets.iter_rows(s))[:5] == list(users.iter_users(spec(count=5)))
    assert len(s.history) == 2 and s.history[1]["start_index"] == 6
    with pytest.raises(sets.SetError, match="すでにあります"):
        sets.save_generated(spec(), name="顧客テスト")


# ---- 取り込み ----


def test_import_edited_csv_recomputes_derived_fields():
    src = sets.save_generated(spec(count=3), name="元データ")

    def edit(rows):
        rows[1][1] = "試験"  # 1人目の姓を書き換え
        rows[1][3] = "シケン"  # セイ
        rows[2][10] = "1990/1/2"  # Excel 形式の日付

    imported = sets.import_csv(edited_csv(src, edit), filename="edited.csv", name="手作業で調整")
    first, second = list(sets.iter_rows(imported))[:2]
    assert first["last_name"] == "試験" and first["full_name"].startswith("試験 ") and first["last_name_hira"] == "しけん"
    assert second["birth_date"] == "1990-01-02"
    assert imported.source == "uploaded" and imported.count == 3


def test_import_shift_jis_and_append():
    src = sets.save_generated(spec(count=2), name="元")
    sets.import_csv(edited_csv(src, encoding="cp932"), filename="sjis.csv", user_set=src)
    src.refresh_from_db()
    assert src.count == 4 and src.source == "mixed"


def test_import_is_all_or_nothing():
    src = sets.save_generated(spec(count=3), name="元")

    def edit(rows):
        rows[2][12] = rows[2][12].replace("-", "")[1:]  # 郵便番号の先頭の0が消えたつもり(6桁)
        rows[3][19] = "3000000000"  # 電話番号の先頭の0が消えたつもり

    with pytest.raises(users.ImportError_) as info:
        sets.import_csv(edited_csv(src, edit), filename="bad.csv", name="失敗")
    joined = " ".join(info.value.errors)
    assert "3行目" in joined and "4行目" in joined and "先頭の0" in joined
    assert not TestUserSet.objects.filter(name="失敗").exists() and TestUser.objects.count() == 3


def test_import_requires_columns():
    with pytest.raises(users.ImportError_, match="必要な列がありません"):
        sets.import_csv("姓,名\n山田,太郎\n".encode(), filename="x.csv", name="x")


# ---- メールテストでの利用 ----


@pytest.fixture
def set_config(target):
    return dict(target, signup_url=f"{BASE}/sample-target/signup-profile/", field_mapping=MAPPING, profile_source="set")


def test_run_count_must_match_set(set_config):
    s = sets.save_generated(spec(count=100), name="100名")
    with pytest.raises(runs.RunError, match="件数が一致しません"):
        runs.create_run(count=200, connector="profile_form", connector_config=dict(set_config, user_set=s.pk))
    assert not TestRun.objects.exists()


def test_run_copies_set_and_is_isolated_from_later_changes(set_config):
    s = sets.save_generated(spec(count=3), name="3名")
    run = runs.create_run(count=3, connector="profile_form", connector_config=dict(set_config, user_set=s.pk))
    acc = run.accounts.get(seq=1)
    original = list(sets.iter_rows(s))[0]
    assert acc.profile["last_name"] == original["last_name"] and acc.email == acc.profile["email"] != original["email"]
    assert run.connector_config["user_set_name"] == "3名" and run.connector_config["user_set_count"] == 3
    TestUser.objects.filter(user_set=s, no=1).update(data={**original, "last_name": "変更後"})
    s.delete()
    acc.refresh_from_db()
    assert acc.profile["last_name"] == original["last_name"]  # 作成時に写し取っている


def test_edited_set_is_submitted_end_to_end(set_config, mail_dir):
    src = sets.save_generated(spec(count=2), name="元")

    def edit(rows):
        rows[1][1], rows[1][3] = "試験", "シケン"

    edited = sets.import_csv(edited_csv(src, edit), filename="e.csv", name="調整済み")
    run = runs.create_run(count=2, connector="profile_form", connector_config=dict(set_config, user_set=edited.pk),
                          register_rate=100, register_concurrency=2)
    runs.start_run(run)
    make_runner().tick()
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.AWAITING_MAIL}
    first = SampleSignup.objects.get(email=run.accounts.get(seq=1).email).profile
    assert (first["sei"], first["sei_kana"]) == ("試験", "シケン")


# ---- 画面 ----


@pytest.fixture
def staff_client(client):
    admin = make_user("admin@example.com")
    admin.is_staff = True
    admin.save()
    client.force_login(admin)
    return client


def test_pages_flow(staff_client):
    query = "count=4&seed=5&reference_date=2026-09-28&age_min=20&age_max=69&female_percent=50&phone_mode=fixed" \
            "&fixed_phone=03-0000-0000&phone_hyphen=on&postal_hyphen=on&email_domain=example.com&email_prefix=user&encoding=utf8bom" \
            "&fields=full_name&fields=email"
    page = staff_client.get(reverse("testusers:users") + "?" + query)
    assert "保存する" in page.content.decode()
    resp = staff_client.post(reverse("testusers:save") + "?" + query, {"target": "new", "name": "画面から保存"})
    s = TestUserSet.objects.get(name="画面から保存")
    assert resp.status_code == 302 and s.count == 4

    detail = staff_client.get(reverse("testusers:set_detail", args=[s.pk])).content.decode()
    assert "画面から保存" in detail and "1 / 1ページ" in detail
    data = b"".join(staff_client.get(reverse("testusers:set_download", args=[s.pk])).streaming_content)
    assert data.startswith(b"\xef\xbb\xbf") and data.decode("utf-8-sig").count("\r\n") == 5

    upload = SimpleUploadedFile("up.csv", data, content_type="text/csv")
    resp = staff_client.post(reverse("testusers:set_list"), {"target": "append", "user_set": str(s.pk), "file": upload})
    s.refresh_from_db()
    assert resp.status_code == 302 and s.count == 8

    bad = SimpleUploadedFile("bad.csv", "姓,名\n山田,太郎\n".encode(), content_type="text/csv")
    resp = staff_client.post(reverse("testusers:set_list"), {"target": "new", "name": "失敗", "file": bad})
    assert resp.status_code == 400 and "必要な列がありません" in resp.content.decode()

    assert staff_client.post(reverse("testusers:set_delete", args=[s.pk])).status_code == 302
    assert not TestUserSet.objects.exists()


def test_run_new_with_set_mismatch_shows_error(staff_client, set_config):
    s = sets.save_generated(spec(count=3), name="3名")
    data = {"count": 5, "mail_timeout_minutes": 30, "memo": "", "mode": "connector", "connector": "profile_form",
            "register_rate": 1, "register_concurrency": 1, "verify_concurrency": 1, "max_attempts": 2}
    cfg = {k: v for k, v in set_config.items() if v is not None}
    cfg.update({"user_set": str(s.pk), "phone_mode": "fixed", "fixed_phone": "03-0000-0000", "age_min": 20, "age_max": 69,
                "female_percent": 50})
    data.update({f"profile_form-{k}": v for k, v in cfg.items()})
    resp = staff_client.post(reverse("mailinbox:run_new"), data)
    assert resp.status_code == 200 and "件数が一致しません" in resp.content.decode()
    data["count"] = 3
    assert staff_client.post(reverse("mailinbox:run_new"), data).status_code == 302
