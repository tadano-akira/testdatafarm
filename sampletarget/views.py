"""サンプル対象サービス。コネクターの動作確認用に、一般的な会員登録の流れを最小限で再現する。

- 登録フォーム(CSRF 保護あり)→ 確認メール送信 → メール内の URL で認証完了。
- 悪用(任意の宛先へのメール送信の踏み台)を防ぐため、宛先はテスト用アドレス(tdf-…@mopeo.org)に限り、
  1日の送信数にも上限を設ける。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
import secrets
from datetime import timedelta

from django import forms
from django.conf import settings
from django.core.mail import send_mail
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from .models import SampleSignup

logger = logging.getLogger("sampletarget")

SUBJECT = "[TestDataFarm サンプル] ご登録の確認"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SignupForm(forms.Form):
    email = forms.EmailField(label="メールアドレス", max_length=254)

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        local, _, domain = email.partition("@")
        if domain != settings.MAIL_ADDRESS_DOMAIN or not local.startswith(settings.MAIL_ADDRESS_PREFIX):
            raise forms.ValidationError(
                f"このサンプルでは、テスト用アドレス({settings.MAIL_ADDRESS_PREFIX}…@{settings.MAIL_ADDRESS_DOMAIN})だけを受け付けます。"
            )
        return email


KATAKANA_RE = re.compile(r"^[ァ-ヶー]+$")
PREF_CHOICES = [(f"{i:02d}", name) for i, name in enumerate(
    ("北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県", "茨城県", "栃木県", "群馬県",
     "埼玉県", "千葉県", "東京都", "神奈川県", "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県",
     "岐阜県", "静岡県", "愛知県", "三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県",
     "鳥取県", "島根県", "岡山県", "広島県", "山口県", "徳島県", "香川県", "愛媛県", "高知県", "福岡県",
     "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県"), start=1)]


class ProfileSignupForm(SignupForm):
    """追加入力あり版。日本の会員登録フォームによくある分割入力・選択肢を再現し、サーバー側で検証する。"""

    sei = forms.CharField(max_length=20)
    mei = forms.CharField(max_length=20)
    sei_kana = forms.CharField(max_length=40)
    mei_kana = forms.CharField(max_length=40)
    sex = forms.ChoiceField(choices=[("1", "男性"), ("2", "女性")])
    birth_year = forms.IntegerField(min_value=1900, max_value=2100)
    birth_month = forms.IntegerField(min_value=1, max_value=12)
    birth_day = forms.IntegerField(min_value=1, max_value=31)
    zip1 = forms.RegexField(regex=r"^\d{3}$")
    zip2 = forms.RegexField(regex=r"^\d{4}$")
    pref = forms.ChoiceField(choices=PREF_CHOICES)
    address1 = forms.CharField(max_length=100)
    address2 = forms.CharField(max_length=100, required=False)
    tel = forms.RegexField(regex=r"^0\d{1,4}-?\d{1,4}-?\d{3,4}$")
    password = forms.CharField(min_length=8, max_length=64)
    password_confirm = forms.CharField(max_length=64)
    agree = forms.CharField()

    def clean(self):
        cd = super().clean()
        for f in ("sei_kana", "mei_kana"):
            if cd.get(f) and not KATAKANA_RE.match(cd[f]):
                self.add_error(f, "カタカナで入力してください。")
        if cd.get("password") and cd.get("password") != cd.get("password_confirm"):
            self.add_error("password_confirm", "パスワードが一致しません。")
        if cd.get("agree") != "1":
            self.add_error("agree", "利用規約への同意が必要です。")
        try:
            dt.date(cd["birth_year"], cd["birth_month"], cd["birth_day"])
        except (KeyError, TypeError, ValueError):
            self.add_error("birth_day", "存在する日付を選んでください。")
        return cd

    def profile(self) -> dict:
        cd = self.cleaned_data
        keys = ("sei", "mei", "sei_kana", "mei_kana", "sex", "birth_year", "birth_month", "birth_day",
                "zip1", "zip2", "pref", "address1", "address2", "tel")
        data = {k: str(cd[k]) for k in keys}
        data["password_sha256"] = hashlib.sha256(cd["password"].encode()).hexdigest()  # 照合用。平文は保存しない
        return data


def remaining_today() -> int:
    """直近24時間で、あと何通の確認メールを送れるか。"""
    sent = SampleSignup.objects.filter(mail_sent_at__gte=timezone.now() - timedelta(days=1)).count()
    return max(0, settings.SAMPLE_TARGET_DAILY_LIMIT - sent)


def _render(request, template, context=None, status=200):
    response = render(request, f"sampletarget/{template}", context or {}, status=status)
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@require_http_methods(["GET", "POST"])
def signup(request):
    return _signup(request, SignupForm, "signup.html")


@require_http_methods(["GET", "POST"])
def signup_profile(request):
    return _signup(request, ProfileSignupForm, "signup_profile.html")


def _signup(request, form_class, template):
    form = form_class(request.POST or None)
    if request.method == "GET" or not form.is_valid():
        context = {"form": form, "prefs": PREF_CHOICES, "years": range(2026, 1919, -1), "months": range(1, 13), "days": range(1, 32)}
        return _render(request, template, context, status=200 if request.method == "GET" else 400)

    email = form.cleaned_data["email"]
    if remaining_today() <= 0:
        return _render(request, "message.html", {"title": "受付停止中", "message": "本日の受付上限に達しました。"}, status=429)

    existing = SampleSignup.objects.filter(email=email).first()
    if existing and existing.verified_at:
        return _render(request, "message.html", {"title": "登録済み", "message": "このメールアドレスは登録済みです。"}, status=409)

    token = secrets.token_urlsafe(24)
    profile = form.profile() if isinstance(form, ProfileSignupForm) else {}
    signup_obj, _ = SampleSignup.objects.update_or_create(email=email, defaults={"token_hash": _hash(token), "profile": profile})
    base = settings.PUBLIC_BASE_URL.rstrip("/")
    context = {
        "verify_url": f"{base}{reverse('sampletarget:verify')}?token={token}",
        "top_url": f"{base}{reverse('sampletarget:signup')}",
        "privacy_url": f"{base}/privacy",
    }
    send_mail(SUBJECT, render_to_string("sampletarget/email.txt", context), settings.DEFAULT_FROM_EMAIL, [email])
    SampleSignup.objects.filter(pk=signup_obj.pk).update(mail_sent_at=timezone.now())
    return _render(request, "message.html", {"title": "確認メールを送信しました", "message": "メールに記載のURLを開いて登録を完了してください。"})


@require_GET
def verify(request):
    token = request.GET.get("token", "")
    obj = SampleSignup.objects.filter(token_hash=_hash(token), verified_at__isnull=True).first() if token else None
    if obj is None:
        return _render(request, "message.html", {"title": "無効なURL", "message": "URLが無効か、すでに使用されています。"}, status=400)
    SampleSignup.objects.filter(pk=obj.pk, verified_at__isnull=True).update(verified_at=timezone.now())
    return _render(request, "message.html", {"title": "登録が完了しました", "message": "ご登録ありがとうございました。"})
