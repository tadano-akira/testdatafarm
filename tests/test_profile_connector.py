"""追加入力ありのコネクターのテスト。"""

from __future__ import annotations

import hashlib

import pytest
from django.core import mail
from django.urls import reverse

from mailinbox import runs
from mailinbox.connectors.profile_form import parse_mapping
from mailinbox.models import AccountEvent, AccountStatus, TestRun
from sampletarget.models import SampleSignup
from testdata import users
from tests.test_connectors import BASE, deliver_outbox_to_ingest, make_runner, mail_dir, no_mailpit, target  # noqa: F401
from tests.test_web import make_user

pytestmark = pytest.mark.django_db

MAPPING = """
# サンプル対象サービス(詳細入力)の欄
sei = last_name
mei = first_name
sei_kana = last_name_kana
mei_kana = first_name_kana
sex = gender | 男性=1, 女性=2
birth_year = birth_year
birth_month = birth_month
birth_day = birth_day
zip1 = postal_code_1
zip2 = postal_code_2
pref = prefecture          # 選択肢の表示名で一致させる
address1 = address_line1
address2 = address_line2
tel = phone
password = password
password_confirm = password
agree = "1"
"""


@pytest.fixture
def profile_target(target):
    return dict(
        target,
        signup_url=f"{BASE}/sample-target/signup-profile/",
        field_mapping=MAPPING,
        phone_mode="random",
        fixed_phone="03-0000-0000",
        phone_hyphen=True,
        postal_hyphen=True,
        age_min=20,
        age_max=69,
        female_percent=50,
        seed=None,
        profile_source="generate",
        user_set=None,
    )


def _run(config, count=3):
    run = runs.create_run(
        count=count, connector="profile_form", connector_config=config, register_rate=100, register_concurrency=count, verify_concurrency=count
    )
    runs.start_run(run)
    return run


# ---- 対応付けの解析 ----


def test_parse_mapping():
    rules = parse_mapping(MAPPING)
    by_name = {r.name: r for r in rules}
    assert len(rules) == 17
    assert by_name["sex"].translate == (("男性", "1"), ("女性", "2")) and by_name["agree"].literal == "1"
    assert by_name["sex"].value({"gender": "女性"}) == "2"


@pytest.mark.parametrize(
    "text, message",
    [
        ("sei last_name", "形式"),
        ("sei = unknown_key", "項目 unknown_key はありません"),
        ("sei = last_name\nsei = first_name", "重複"),
        ("sex = gender | 男性", "元の値=入力する値"),
        ("# コメントだけ", "1行以上"),
    ],
)
def test_parse_mapping_errors(text, message):
    with pytest.raises(ValueError, match=message):
        parse_mapping(text)


# ---- 登録データの生成 ----


def test_profiles_are_generated_and_reproducible(profile_target):
    run = _run(dict(profile_target, seed=123))
    first = run.accounts.get(seq=1)
    assert first.profile["email"] == first.email and first.profile["last_name"]
    assert run.connector_config["seed"] == 123 and run.connector_config["reference_date"]
    again = runs.create_run(count=3, connector="profile_form", connector_config=dict(profile_target, seed=123))
    assert [a.profile["full_name"] for a in again.accounts.order_by("seq")] == [a.profile["full_name"] for a in run.accounts.order_by("seq")]
    auto = runs.create_run(count=1, connector="profile_form", connector_config=profile_target)
    assert isinstance(auto.connector_config["seed"], int)  # 未指定なら自動で決めて保存する


# ---- 登録から認証完了まで(サンプル対象サービス・詳細入力) ----


def test_end_to_end_profile_signup(profile_target, mail_dir, no_mailpit):
    run = _run(profile_target)
    runner = make_runner()
    runner.tick()
    runner._collect(wait=True)
    events = list(AccountEvent.objects.filter(kind="register").values_list("ok", "detail"))
    assert all(ok for ok, _ in events), events
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.AWAITING_MAIL}

    for account in run.accounts.all():
        p, got = account.profile, SampleSignup.objects.get(email=account.email).profile
        v = users.form_values(p)
        assert (got["sei"], got["mei"], got["sei_kana"], got["mei_kana"]) == (p["last_name"], p["first_name"], p["last_name_kana"], p["first_name_kana"])
        assert got["sex"] == ("1" if p["gender"] == "男性" else "2")
        assert (got["birth_year"], got["birth_month"], got["birth_day"]) == (v["birth_year"], v["birth_month"], v["birth_day"])
        assert (got["zip1"], got["zip2"], got["pref"]) == (v["postal_code_1"], v["postal_code_2"], v["prefecture_code"])
        assert (got["address1"], got["address2"], got["tel"]) == (v["address_line1"], v["address_line2"], p["phone"])
        assert got["password_sha256"] == hashlib.sha256(p["password"].encode()).hexdigest()

    deliver_outbox_to_ingest()
    runner.tick()
    runner._collect(wait=True)
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.VERIFIED}

    csv_text = "".join(runs.iter_csv(run))
    header = csv_text.split("\n")[0].split(",")
    assert "last_name" in header and "prefecture" in header and "password" not in header
    for account in run.accounts.all():
        assert account.profile["password"] not in csv_text  # パスワードは CSV に出さない


def test_missing_field_and_unmatched_option_need_review(profile_target, mail_dir):
    run = _run(dict(profile_target, field_mapping=MAPPING + "\nnickname = first_name\n"), count=1)
    make_runner().tick()
    acc = run.accounts.get()
    assert acc.status == AccountStatus.NEEDS_REVIEW and "name=nickname の欄がありません" in acc.last_error
    assert SampleSignup.objects.count() == 0 and len(mail.outbox) == 0  # 送信していない

    run2 = _run(dict(profile_target, field_mapping=MAPPING.replace("sex = gender | 男性=1, 女性=2", "sex = gender")), count=1)
    make_runner().tick()
    acc2 = run2.accounts.get()
    assert acc2.status == AccountStatus.NEEDS_REVIEW and "ラジオボタンに値" in acc2.last_error


# ---- 画面 ----


def test_run_new_with_profile_connector(client, profile_target):
    admin = make_user("admin@example.com")
    admin.is_staff = True
    admin.save()
    client.force_login(admin)
    data = {"count": 2, "mail_timeout_minutes": 30, "memo": "", "mode": "connector", "connector": "profile_form",
            "register_rate": 1, "register_concurrency": 1, "verify_concurrency": 1, "max_attempts": 2}
    cfg = {k: v for k, v in profile_target.items() if v is not None}
    cfg["phone_hyphen"] = "on"
    cfg["postal_hyphen"] = "on"
    data.update({f"profile_form-{k}": v for k, v in cfg.items()})
    resp = client.post(reverse("mailinbox:run_new"), data)
    assert resp.status_code == 302, resp.content.decode()[-3000:]
    run = TestRun.objects.get()
    assert run.connector == "profile_form" and run.accounts.get(seq=1).profile
    detail = client.get(reverse("mailinbox:account_detail", args=[run.run_id, 1])).content.decode()
    assert "登録データ" in detail and run.accounts.get(seq=1).profile["last_name"] in detail

    data["profile_form-field_mapping"] = "sei = no_such_key"
    resp = client.post(reverse("mailinbox:run_new"), data)
    assert resp.status_code == 200 and "項目 no_such_key はありません" in resp.content.decode()
