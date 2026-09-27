"""追加入力ありのコネクター:メールアドレスに加えて、氏名・住所・電話番号などを入力するフォーム(CAPTCHAなし)。

入力する値は、テストユーザー生成(testdata.users)でアカウントごとに作った架空データを使う。
フォームの欄と値の対応は、実行ごとに「対応付け」で指定する。

対応付けの書式(1行に1つ。# から後はコメント):
    sei = last_name                    生成データの項目(testdata.users.FORM_KEYS)を入れる
    sex = gender | 男性=1, 女性=2      値を変換してから入れる(ラジオボタン・選択肢の値に合わせる)
    agree = "1"                        固定値を入れる
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from django import forms

from testdata import users

from .email_form import EmailFormConfig, EmailFormConnector

_LINE_RE = re.compile(r"^\s*([^\s=]+)\s*=\s*(.+?)\s*$")


@dataclass(frozen=True)
class FieldRule:
    name: str  # フォームの欄の name
    key: str = ""  # 生成データの項目
    literal: str | None = None  # 固定値
    translate: tuple[tuple[str, str], ...] = ()  # 値の変換

    def value(self, values: dict[str, str]) -> str:
        if self.literal is not None:
            return self.literal
        value = values[self.key]
        return dict(self.translate).get(value, value)


def parse_mapping(text: str) -> list[FieldRule]:
    """対応付けを解析する。誤りは ValueError(複数ある場合はまとめて)。"""
    rules, errors, seen = [], [], set()
    for no, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = _LINE_RE.match(line)
        if not m:
            errors.append(f"{no}行目: 「欄の name = 項目」の形式で書いてください。")
            continue
        name, rhs = m.groups()
        if name in seen:
            errors.append(f"{no}行目: 欄 {name} が重複しています。")
            continue
        seen.add(name)
        if len(rhs) >= 2 and rhs[0] == rhs[-1] and rhs[0] in "\"'":
            rules.append(FieldRule(name=name, literal=rhs[1:-1]))
            continue
        key, _, trans = rhs.partition("|")
        key = key.strip()
        if key not in users.FORM_KEYS:
            errors.append(f"{no}行目: 項目 {key} はありません。")
            continue
        pairs = []
        for item in filter(None, (p.strip() for p in trans.split(","))):
            src, eq, dst = item.partition("=")
            if not eq:
                errors.append(f"{no}行目: 値の変換は「元の値=入力する値」の形式で書いてください。")
                break
            pairs.append((src.strip(), dst.strip()))
        rules.append(FieldRule(name=name, key=key, translate=tuple(pairs)))
    if errors:
        raise ValueError(" ".join(errors))
    if not rules:
        raise ValueError("対応付けを1行以上書いてください。")
    return rules


def _mapping_help() -> str:
    keys = "、".join(f"{k}({label})" for k, label in users.FORM_KEYS.items())
    return (
        "1行に1つ「フォームの欄の name = 項目」を書きます。値の変換は「sex = gender | 男性=1, 女性=2」、"
        f"固定値は「agree = \"1\"」のように書きます。使える項目: {keys}"
    )


class ProfileFormConfig(EmailFormConfig):
    field_mapping = forms.CharField(
        label="欄の対応付け",
        widget=forms.Textarea(attrs={"rows": 10, "class": "wide", "placeholder": "sei = last_name\nmei = first_name\ntel = phone"}),
        help_text=_mapping_help(),
    )
    phone_mode = forms.ChoiceField(
        label="電話番号", choices=[("fixed", "固定のダミー番号(推奨)"), ("random", "形式だけ正しいランダム番号")], initial="fixed",
        help_text="ランダム番号は実在の番号に当たる可能性があります。SMSや電話をかけるサービスには使わないでください。",
    )
    fixed_phone = forms.CharField(label="固定の番号", max_length=20, initial=users.DEFAULT_FIXED_PHONE)
    phone_hyphen = forms.BooleanField(label="電話番号にハイフンを付ける", required=False, initial=True)
    postal_hyphen = forms.BooleanField(label="郵便番号にハイフンを付ける", required=False, initial=True)
    age_min = forms.IntegerField(label="年齢(下限)", min_value=0, max_value=120, initial=20)
    age_max = forms.IntegerField(label="年齢(上限)", min_value=0, max_value=120, initial=69)
    female_percent = forms.IntegerField(label="女性の割合(%)", min_value=0, max_value=100, initial=50)
    seed = forms.IntegerField(
        label="乱数シード(任意)", min_value=0, max_value=2**32 - 1, required=False,
        help_text="空欄なら自動で決めます。同じシードなら同じ登録データになります。",
    )

    def clean_field_mapping(self):
        text = self.cleaned_data["field_mapping"]
        try:
            parse_mapping(text)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return text

    def clean(self):
        cd = super().clean()
        if cd.get("age_min") is not None and cd.get("age_max") is not None and cd["age_min"] > cd["age_max"]:
            self.add_error("age_max", "上限は下限以上にしてください。")
        if cd.get("phone_mode") == "fixed" and cd.get("fixed_phone") and not users.PHONE_RE.match(cd["fixed_phone"].strip()):
            self.add_error("fixed_phone", "数字とハイフンで入力してください(例:03-0000-0000)。")
        return cd


class ProfileFormConnector(EmailFormConnector):
    key = "profile_form"
    label = "追加入力ありのフォーム(氏名・住所・電話など、CAPTCHAなし)"
    description = (
        "メールアドレスに加えて、アカウントごとに生成した架空の氏名・住所・電話番号などを入力して送信し、"
        "届いた認証メールのURLを開きます。"
    )
    config_form_class = ProfileFormConfig
    needs_profile = True

    def summary(self):
        c = self.config
        rows = super().summary()
        rows += [
            ("欄の対応付け", c["field_mapping"]),
            ("電話番号", c.get("fixed_phone") if c.get("phone_mode") == "fixed" else "形式だけ正しいランダム番号"),
            ("年齢", f"{c.get('age_min')}〜{c.get('age_max')}歳 / 女性 {c.get('female_percent')}%"),
            ("乱数シード", str(c.get("seed"))),
        ]
        return rows

    def profile_spec(self, count: int, reference_date: dt.date) -> users.UserSpec:
        c = self.config
        return users.UserSpec(
            count=count,
            seed=c["seed"],
            reference_date=reference_date,
            fields=tuple(users.FIELDS),
            age_min=c.get("age_min", 20),
            age_max=c.get("age_max", 69),
            female_ratio=c.get("female_percent", 50) / 100,
            phone_mode=c.get("phone_mode", "fixed"),
            fixed_phone=(c.get("fixed_phone") or users.DEFAULT_FIXED_PHONE).strip(),
            phone_hyphen=c.get("phone_hyphen", True),
            postal_hyphen=c.get("postal_hyphen", True),
        )

    def extra_values(self, account, form):
        values = users.form_values(account["profile"]) if account.get("profile") else {}
        data: dict[str, str] = {}
        for rule in parse_mapping(self.config["field_mapping"]):
            try:
                value = rule.value(values)
            except KeyError:
                return {}, "登録データがありません(実行の作成時に生成されていません)"
            elements = form.find_all(["input", "select", "textarea"], attrs={"name": rule.name})
            if not elements:
                return {}, f"フォームに name={rule.name} の欄がありません"
            el = elements[0]
            if el.name == "select":
                option = next(
                    (o for o in el.find_all("option") if o.get("value", o.text.strip()) == value or o.text.strip() == value), None
                )
                if option is None:
                    return {}, f"欄 {rule.name} の選択肢に「{value}」がありません"
                data[rule.name] = option.get("value", option.text.strip())
            elif (el.get("type") or "").lower() == "radio":
                if not any(e.get("value") == value for e in elements):
                    return {}, f"欄 {rule.name} のラジオボタンに値「{value}」がありません"
                data[rule.name] = value
            else:
                data[rule.name] = value
        return data, None
