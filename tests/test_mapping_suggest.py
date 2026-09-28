"""登録画面から「欄の対応付け」を自動作成する機能のテスト。"""

from __future__ import annotations

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from mailinbox import views
from mailinbox.connectors.mapping_suggest import suggest_mapping
from mailinbox.connectors.profile_form import parse_mapping
from sampletarget.views import PREF_CHOICES
from testdata.users import PREFECTURES
from tests.test_connectors import BASE, DjangoTransport, target  # noqa: F401
from tests.test_profile_connector import MAPPING
from tests.test_web import make_user


def rules(text: str) -> dict:
    return {r.name: (r.key, r.literal, r.translate) for r in parse_mapping(text)}


def test_sample_profile_form_matches_hand_written_mapping():
    html = render_to_string(
        "sampletarget/signup_profile.html",
        {"form": None, "prefs": PREF_CHOICES, "years": range(2026, 1919, -1), "months": range(1, 13), "days": range(1, 32)},
    )
    result = suggest_mapping(html)
    assert rules(result.mapping) == rules(MAPPING)
    assert result.unmatched == [] and result.notes == []


OTHER_FORM = """
<form method="post" action="/join">
  <input type="hidden" name="token" value="x">
  <table>
    <tr><th>メールアドレス</th><td><input type="email" name="mail"></td></tr>
    <tr><th>お名前(姓)</th><td><input type="text" name="family_name"></td></tr>
    <tr><th>お名前(名)</th><td><input type="text" name="given_name"></td></tr>
    <tr><th>フリガナ(セイ)</th><td><input type="text" name="family_name_kana"></td></tr>
    <tr><th>フリガナ(メイ)</th><td><input type="text" name="given_name_kana"></td></tr>
    <tr><th>性別</th><td><select name="gender"><option value="">選択</option><option value="M">男性</option><option value="F">女性</option></select></td></tr>
    <tr><th>生年月日</th><td><input type="date" name="birthday"></td></tr>
    <tr><th>郵便番号</th><td><input type="text" name="postcode" maxlength="7"></td></tr>
    <tr><th>都道府県</th><td><select name="state">{options}</select></td></tr>
    <tr><th>市区町村</th><td><input type="text" name="city"></td></tr>
    <tr><th>番地</th><td><input type="text" name="street_address"></td></tr>
    <tr><th>電話番号</th><td><input name="tel1" maxlength="4">-<input name="tel2" maxlength="4">-<input name="tel3" maxlength="4"></td></tr>
    <tr><th>ニックネーム</th><td><input type="text" name="nickname"></td></tr>
    <tr><th>パスワード</th><td><input type="password" name="pw"></td></tr>
    <tr><th>パスワード(確認)</th><td><input type="password" name="pw_check"></td></tr>
  </table>
  <label><input type="checkbox" name="accept_terms" value="yes"> 利用規約に同意する</label>
  <button type="submit">登録</button>
</form>
""".replace("{options}", "".join(f'<option value="{i}">{p}</option>' for i, p in enumerate(PREFECTURES, start=1)))


def test_other_style_form():
    result = suggest_mapping(OTHER_FORM)
    r = rules(result.mapping)
    assert r["family_name"][0] == "last_name" and r["given_name"][0] == "first_name"
    assert r["family_name_kana"][0] == "last_name_kana" and r["given_name_kana"][0] == "first_name_kana"
    assert r["gender"] == ("gender", None, (("男性", "M"), ("女性", "F")))
    assert r["birthday"][0] == "birth_date"
    assert r["postcode"][0] == "postal_code_digits"  # 最大7文字 → ハイフンなし
    assert r["state"][0] == "prefecture"
    assert r["city"][0] == "city" and r["street_address"][0] == "address_line1"
    assert (r["tel1"][0], r["tel2"][0], r["tel3"][0]) == ("phone_1", "phone_2", "phone_3")
    assert r["pw"][0] == "password" and r["pw_check"][0] == "password"
    assert r["accept_terms"] == ("", "yes", ())
    assert "mail" not in r and "token" not in r  # メール欄・隠し項目は対象外
    assert result.unmatched == ["nickname"] and "# nickname = ?" in result.mapping
    assert any("市区町村の欄と住所1" in n for n in result.notes)


# ---- 画面からの呼び出し ----


@pytest.fixture
def staff_client(client, db):
    admin = make_user("admin@example.com")
    admin.is_staff = True
    admin.save()
    client.force_login(admin)
    return client


def test_suggest_endpoint(staff_client, target, monkeypatch):
    monkeypatch.setattr(views, "suggest_transport_factory", DjangoTransport)
    url = reverse("mailinbox:suggest_mapping")
    resp = staff_client.post(url, {"signup_url": f"{BASE}/sample-target/signup-profile/"})
    assert resp.status_code == 200, resp.content
    assert rules(resp.json()["mapping"]) == rules(MAPPING)

    resp = staff_client.post(url, {"signup_url": "https://not-allowed.example.com/signup"})
    assert resp.status_code == 400 and "許可ドメイン" in resp.json()["error"]
    assert staff_client.post(url, {"signup_url": ""}).status_code == 400


def test_suggest_endpoint_is_staff_only(client, db):
    assert client.post(reverse("mailinbox:suggest_mapping"), {"signup_url": "https://x"}).status_code == 302
