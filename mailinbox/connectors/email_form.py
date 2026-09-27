"""基本コネクター:メールアドレスだけを入力するフォーム(CAPTCHAなし)。"""

from __future__ import annotations

from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from django import forms

from ..net import HttpClient, safe_label
from .base import FAILED, Connector, StepResult, extract_urls, judge


class EmailFormConfig(forms.Form):
    signup_url = forms.URLField(assume_scheme="https", label="登録画面のURL", max_length=500, widget=forms.URLInput(attrs={"class": "wide"}))
    email_field = forms.CharField(
        label="メール欄の name(任意)", max_length=100, required=False,
        help_text="空欄なら、フォーム内の type=\"email\" の欄、または name に mail を含む欄を探します。",
    )
    register_success_text = forms.CharField(
        label="登録成功の判定(任意)", max_length=200, required=False,
        help_text="送信後の画面に含まれる文言。空欄ならエラー(4xx・5xx)でなければ成功とします。",
    )
    sender_contains = forms.CharField(
        label="認証メールの送信元", max_length=200,
        help_text="From またはエンベロープの送信者に含まれる文字列。例: noreply@service.example.com",
    )
    subject_contains = forms.CharField(label="認証メールの件名", max_length=200, required=False, help_text="件名に含まれる文字列(任意)。")
    verify_url_prefix = forms.URLField(assume_scheme="https", 
        label="認証URLの形式", max_length=500, widget=forms.URLInput(attrs={"class": "wide"}),
        help_text="この文字列で始まるURLだけを認証URLとして開きます。例: https://service.example.com/verify?",
    )
    verify_success_text = forms.CharField(
        label="認証成功の判定(任意)", max_length=200, required=False,
        help_text="認証URLを開いた後の画面に含まれる文言。空欄ならエラーでなければ成功とします。",
    )


class EmailFormConnector(Connector):
    key = "email_form"
    label = "メールアドレスのみのフォーム(CAPTCHAなし)"
    description = "登録画面のフォームにメールアドレスだけを入力して送信し、届いた認証メールのURLを開きます。"
    config_form_class = EmailFormConfig

    def target_urls(self) -> list[str]:
        return [self.config["signup_url"], self.config["verify_url_prefix"]]

    def summary(self):
        c = self.config
        return [
            ("登録画面", c["signup_url"]),
            ("メール欄", c.get("email_field") or "自動検出"),
            ("登録成功の判定", c.get("register_success_text") or "エラーでなければ成功"),
            ("認証メールの送信元", c["sender_contains"]),
            ("認証メールの件名", c.get("subject_contains") or "指定なし"),
            ("認証URLの形式", c["verify_url_prefix"]),
            ("認証成功の判定", c.get("verify_success_text") or "エラーでなければ成功"),
        ]

    # ---- メール ----
    def is_target_mail(self, *, envelope_from, header_from, subject):
        sender = self.config["sender_contains"].lower()
        if sender not in (envelope_from or "").lower() and sender not in (header_from or "").lower():
            return False
        return (self.config.get("subject_contains") or "") in (subject or "")

    def find_verification_url(self, raw):
        prefix = self.config["verify_url_prefix"]
        return next((u for u in extract_urls(raw) if u.startswith(prefix)), None)

    # ---- 対象サービスへのアクセス ----
    def _find_form(self, soup: BeautifulSoup):
        name = self.config.get("email_field")
        for form in soup.find_all("form"):
            if name:
                if form.find(["input", "textarea"], attrs={"name": name}):
                    return form, name
                continue
            field = form.find("input", attrs={"type": "email"}) or next(
                (i for i in form.find_all("input") if "mail" in (i.get("name") or "").lower()), None
            )
            if field is not None and field.get("name"):
                return form, field["name"]
        return None, None

    @staticmethod
    def _form_data(form) -> dict[str, str]:
        """ブラウザーが送信するのと同じ既定値(隠し項目・CSRF トークン等)を集める。"""
        data: dict[str, str] = {}
        for el in form.find_all(["input", "textarea", "select"]):
            name = el.get("name")
            if not name or el.has_attr("disabled"):
                continue
            if el.name == "textarea":
                data[name] = el.text
            elif el.name == "select":
                opt = el.find("option", selected=True) or el.find("option")
                data[name] = (opt.get("value") if opt and opt.has_attr("value") else (opt.text if opt else "")) or ""
            else:
                kind = (el.get("type") or "text").lower()
                if kind in ("submit", "button", "image", "reset", "file"):
                    continue
                if kind in ("checkbox", "radio") and not el.has_attr("checked"):
                    continue
                data[name] = el.get("value", "on" if kind in ("checkbox", "radio") else "")
        return data

    def extra_values(self, account: dict, form) -> tuple[dict[str, str], str | None]:
        """メール以外に入力する値。(値, エラー)を返す。基本コネクターは何も足さない。"""
        return {}, None

    def register(self, account, client: HttpClient) -> StepResult:
        page = client.get(self.config["signup_url"])
        if page.status >= 400:
            return judge(page, "", "登録画面の取得")
        form, field_name = self._find_form(BeautifulSoup(page.text, "html.parser"))
        if form is None:
            return StepResult(FAILED, page.status, "登録画面にメール欄のあるフォームが見つかりません")
        data = self._form_data(form)
        data[field_name] = account["email"]
        extra, error = self.extra_values(account, form)
        if error:
            return StepResult(FAILED, page.status, error)
        data.update(extra)
        action = urljoin(page.url, form.get("action") or page.url)
        method = (form.get("method") or "get").lower()
        if method == "post":
            resp = client.post(action, data, referer=page.url)
        else:
            resp = client.get(f"{action}{'&' if urlsplit(action).query else '?'}{urlencode(data)}", referer=page.url)
        return judge(resp, self.config.get("register_success_text", ""), f"登録({safe_label(action)})")

    def verify(self, url, client: HttpClient) -> StepResult:
        resp = client.get(url)
        return judge(resp, self.config.get("verify_success_text", ""), f"認証({safe_label(url)})")
