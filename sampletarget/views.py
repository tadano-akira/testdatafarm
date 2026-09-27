"""サンプル対象サービス。コネクターの動作確認用に、一般的な会員登録の流れを最小限で再現する。

- 登録フォーム(CSRF 保護あり)→ 確認メール送信 → メール内の URL で認証完了。
- 悪用(任意の宛先へのメール送信の踏み台)を防ぐため、宛先はテスト用アドレス(tdf-…@mopeo.org)に限り、
  1日の送信数にも上限を設ける。
"""

from __future__ import annotations

import hashlib
import logging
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


def _render(request, template, context=None, status=200):
    response = render(request, f"sampletarget/{template}", context or {}, status=status)
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@require_http_methods(["GET", "POST"])
def signup(request):
    form = SignupForm(request.POST or None)
    if request.method == "GET" or not form.is_valid():
        return _render(request, "signup.html", {"form": form}, status=200 if request.method == "GET" else 400)

    email = form.cleaned_data["email"]
    sent_today = SampleSignup.objects.filter(mail_sent_at__gte=timezone.now() - timedelta(days=1)).count()
    if sent_today >= settings.SAMPLE_TARGET_DAILY_LIMIT:
        return _render(request, "message.html", {"title": "受付停止中", "message": "本日の受付上限に達しました。"}, status=429)

    existing = SampleSignup.objects.filter(email=email).first()
    if existing and existing.verified_at:
        return _render(request, "message.html", {"title": "登録済み", "message": "このメールアドレスは登録済みです。"}, status=409)

    token = secrets.token_urlsafe(24)
    signup_obj, _ = SampleSignup.objects.update_or_create(email=email, defaults={"token_hash": _hash(token)})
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
