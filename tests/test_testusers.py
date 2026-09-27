"""テストユーザー生成のテスト。"""

from __future__ import annotations

import csv
import datetime as dt
import io
import re
import string
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse

from testdata import users
from tests.test_web import make_user

REF = dt.date(2026, 9, 27)


def spec(**kw) -> users.UserSpec:
    base = {"count": 200, "seed": 7, "reference_date": REF}
    base.update(kw)
    s = users.UserSpec(**base)
    s.validate()
    return s


def test_same_seed_same_users_and_different_seed_differs():
    a = list(users.iter_users(spec()))
    assert a == list(users.iter_users(spec()))
    assert a != list(users.iter_users(spec(seed=8)))
    # 件数を変えても、同じ番号のユーザーは同じ(1件ずつ決定的に作る)
    assert list(users.iter_users(spec(count=10))) == a[:10]


def test_fields_are_consistent():
    postal: dict[str, set] = {}
    for r in users.postal_rows():
        postal.setdefault(r[0], set()).add(r[1:])  # 1つの郵便番号を複数の町域で共有していることがある
    for u in users.iter_users(spec(count=500)):
        assert u["last_name_kana"] == users.hira_to_kata(u["last_name_hira"])
        assert u["full_name"] == f"{u['last_name']} {u['first_name']}"
        birth = dt.date.fromisoformat(u["birth_date"])
        age = REF.year - birth.year - ((REF.month, REF.day) < (birth.month, birth.day))
        assert int(u["age"]) == age and 20 <= age <= 69
        zipcode = u["postal_code"].replace("-", "")
        assert re.fullmatch(r"\d{3}-\d{4}", u["postal_code"])
        assert (u["prefecture"], u["city"], u["town"]) in postal[zipcode]  # 実在の郵便番号と町域の組み合わせ
        assert u["address"].startswith(u["prefecture"] + u["city"] + u["town"] + u["street"])
        assert u["gender"] in ("男性", "女性")
        pw = u["password"]
        assert len(pw) == 12 and any(c in string.ascii_uppercase for c in pw) and any(c in string.digits for c in pw)
        assert any(c in users.PASSWORD_SYMBOLS for c in pw)
        assert u["email"].endswith("@example.com")


def test_gender_ratio_and_age_bounds():
    all_female = list(users.iter_users(spec(female_ratio=1.0, age_min=30, age_max=30)))
    assert {u["gender"] for u in all_female} == {"女性"} and {u["age"] for u in all_female} == {"30"}
    assert {u["gender"] for u in users.iter_users(spec(female_ratio=0.0))} == {"男性"}


def test_phone_modes():
    fixed = list(users.iter_users(spec(count=20)))
    assert {u["phone"] for u in fixed} == {users.DEFAULT_FIXED_PHONE}
    no_hyphen = list(users.iter_users(spec(count=20, phone_hyphen=False)))
    assert {u["phone"] for u in no_hyphen} == {"0300000000"}
    rand = [u["phone"] for u in users.iter_users(spec(count=200, phone_mode="random"))]
    assert all(re.fullmatch(r"0[789]0-[1-9]\d{3}-\d{4}", p) for p in rand) and len(set(rand)) > 150


@pytest.mark.parametrize(
    "kw",
    [
        {"count": 0}, {"count": users.MAX_COUNT + 1}, {"fields": ()}, {"fields": ("unknown",)},
        {"age_min": 50, "age_max": 40}, {"phone_mode": "fixed", "fixed_phone": "abc"},
        {"email_domain": "gmail.com"}, {"email_prefix": "Bad Prefix"}, {"female_ratio": 1.5},
    ],
)
def test_invalid_specs(kw):
    s = users.UserSpec(**{"count": 10, "seed": 1, "reference_date": REF, **kw})
    with pytest.raises(users.SpecError):
        s.validate()


def test_csv_output():
    s = spec(count=2500, fields=("full_name", "postal_code", "email"))
    data = b"".join(users.iter_csv(s))
    assert data.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert rows[0] == ["no", "氏名", "郵便番号", "メールアドレス"] and len(rows) == 2501
    assert rows[1][0] == "1" and rows[-1][0] == "2500"
    assert not b"".join(users.iter_csv(spec(count=1), bom=False)).startswith(b"\xef\xbb\xbf")


def test_postal_data_is_loaded():
    meta = users.postal_meta()
    assert meta["rows"] == len(users.postal_rows()) > 100_000
    assert len({r[1] for r in users.postal_rows()}) == 47


# ---- 画面 ----


@pytest.fixture
def staff_client(client, db):
    admin = make_user("admin@example.com")
    admin.is_staff = True
    admin.save()
    client.force_login(admin)
    return client


def test_page_is_staff_only(client, db):
    assert client.get(reverse("testusers:users")).status_code == 302
    client.force_login(make_user("plain@example.com"))
    assert client.get(reverse("testusers:users")).status_code == 302


def test_page_fixes_seed_then_previews_and_downloads(staff_client):
    url = reverse("testusers:users")
    assert staff_client.get(url).status_code == 200
    params = {"count": 30, "age_min": 20, "age_max": 69, "female_percent": 50, "phone_mode": "fixed",
              "fixed_phone": "03-0000-0000", "phone_hyphen": "on", "postal_hyphen": "on", "email_domain": "example.org",
              "email_prefix": "tester", "encoding": "utf8bom", "fields": ["full_name", "email", "phone"]}
    resp = staff_client.get(url, params)
    assert resp.status_code == 302  # シードと基準日を URL に固定する
    fixed = parse_qs(urlsplit(resp["Location"]).query)
    assert fixed["seed"][0].isdigit() and fixed["reference_date"][0]

    page = staff_client.get(resp["Location"])
    html = page.content.decode()
    assert page.status_code == 200 and "tester000001@example.org" in html and "先頭20件" in html

    dl = staff_client.get(reverse("testusers:download") + "?" + urlsplit(resp["Location"]).query)
    body = b"".join(dl.streaming_content).decode("utf-8-sig")
    assert dl["Content-Disposition"].startswith('attachment; filename="testusers_30_seed')
    assert body.count("\r\n") == 31 and body.startswith("no,氏名,電話番号,メールアドレス")
    # 同じ URL なら同じ内容
    again = b"".join(staff_client.get(reverse("testusers:download") + "?" + urlsplit(resp["Location"]).query).streaming_content)
    assert again.decode("utf-8-sig") == body


def test_page_shows_errors(staff_client):
    resp = staff_client.get(reverse("testusers:users"), {"count": 0, "fields": ["email"]})
    assert resp.status_code == 400
