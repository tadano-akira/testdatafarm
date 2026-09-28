"""登録画面のフォームから「欄の対応付け」を推定する(追加入力ありのコネクター用)。

欄の name・id・ラベル・プレースホルダー・選択肢から、テストユーザーの項目(testdata.users.FORM_KEYS)を当てる。
推定は補助であり、結果は利用者が確認・修正してから使う前提。判定できない欄はコメント行で知らせる。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from bs4 import BeautifulSoup

from testdata.users import PREFECTURES

MALE_WORDS = ("男性", "男", "male", "man", "m")
FEMALE_WORDS = ("女性", "女", "female", "woman", "f")


@dataclass
class Field:
    name: str
    kind: str  # text / select / radio / checkbox / date / textarea など
    text: str  # 判定に使う文字列(name・id・ラベル・プレースホルダーを小文字で連結)
    maxlength: int | None = None
    options: list[tuple[str, str]] = field(default_factory=list)  # (値, 表示名)


@dataclass
class Suggestion:
    mapping: str
    matched: int
    unmatched: list[str]
    notes: list[str]


def _label_text(soup, form, el) -> str:
    parts = []
    if el.get("id"):
        label = soup.find("label", attrs={"for": el["id"]})
        if label:
            parts.append(label.get_text(" ", strip=True))
    parent_label = el.find_parent("label")
    if parent_label:
        parts.append(parent_label.get_text(" ", strip=True))
    # 表形式のフォーム(<th>項目名</th><td><input></td>)
    cell = el.find_parent(["td", "dd"])
    if cell is not None:
        head = cell.find_previous_sibling(["th", "dt"])
        if head is not None:
            parts.append(head.get_text(" ", strip=True))
    return " ".join(parts)


def extract_fields(html: str, email_field: str = "") -> list[Field]:
    soup = BeautifulSoup(html, "html.parser")
    form = next(
        (f for f in soup.find_all("form") if f.find("input", attrs={"type": "email"}) or (email_field and f.find(attrs={"name": email_field}))),
        None,
    ) or soup.find("form")
    if form is None:
        return []
    fields: dict[str, Field] = {}
    for el in form.find_all(["input", "select", "textarea"]):
        name = el.get("name")
        kind = (el.get("type") or el.name).lower() if el.name == "input" else el.name
        if not name or kind in ("hidden", "submit", "button", "image", "reset", "file", "email") or name == email_field:
            continue
        text = " ".join([name, el.get("id", ""), el.get("placeholder", ""), el.get("aria-label", ""), _label_text(soup, form, el)]).lower()
        if name in fields:  # ラジオボタンなど同じ name の欄は選択肢としてまとめる
            if kind in ("radio",):
                fields[name].options.append((el.get("value", ""), _label_text(soup, form, el)))
            continue
        f = Field(name=name, kind=kind, text=text)
        if el.get("maxlength", "").isdigit():
            f.maxlength = int(el["maxlength"])
        if el.name == "select":
            f.options = [(o.get("value", o.get_text(strip=True)), o.get_text(strip=True)) for o in el.find_all("option")]
        elif kind == "radio":
            f.options = [(el.get("value", ""), _label_text(soup, form, el))]
        elif kind == "checkbox":
            f.options = [(el.get("value", "on"), "")]
        fields[name] = f
    return list(fields.values())


def _has(text: str, *patterns: str) -> bool:
    return any(re.search(p, text) for p in patterns)


def _short(f: Field, max_len: int) -> bool:
    """選択肢・数値の欄、または最大文字数が max_len 以下の欄。"""
    return f.kind in ("select", "number") or (f.maxlength is not None and f.maxlength <= max_len)


def _gender_translation(f: Field) -> str:
    male = female = None
    for value, label in f.options:
        words = f"{value} {label}".lower()
        tokens = set(re.split(r"[\s/・()()]+", words))
        if male is None and (tokens & {w.lower() for w in MALE_WORDS} or "男" in words):
            male = value
        elif female is None and (tokens & {w.lower() for w in FEMALE_WORDS} or "女" in words):
            female = value
    if male is None or female is None:
        return ""
    if (male, female) == ("男性", "女性"):
        return ""
    return f" | 男性={male}, 女性={female}"


def _is_prefecture_select(f: Field) -> bool:
    labels = {label for _, label in f.options}
    return sum(1 for p in PREFECTURES if p in labels) >= 40


def suggest_mapping(html: str, email_field: str = "") -> Suggestion:
    fields = extract_fields(html, email_field)
    lines: list[str] = []
    notes: list[str] = []
    unmatched: list[str] = []
    used: set[str] = set()

    zip_fields = [f for f in fields if _has(f.text, r"zip", r"postal", r"post_?code", r"郵便")]
    tel_fields = [f for f in fields if _has(f.text, r"\btel", r"tel\d", r"phone", r"電話")]

    def add(f: Field, value: str, comment: str = "") -> None:
        lines.append(f"{f.name} = {value}" + (f"    # {comment}" if comment else ""))
        used.add(f.name)

    for f in fields:
        t = f.text
        if f.name in used:
            continue
        if _has(t, r"pass", r"pwd", r"パスワード"):
            add(f, "password", "確認用" if _has(t, r"confirm", r"again", r"re_?pass", r"check", r"確認") else "")
        elif _has(t, r"kana", r"furi", r"カナ", r"フリガナ", r"ふりがな", r"ｶﾅ"):
            if _has(t, r"sei", r"last", r"family", r"姓", r"セイ"):
                add(f, "last_name_kana")
            elif _has(t, r"mei", r"first", r"given", r"(?<!氏)名", r"メイ"):
                add(f, "first_name_kana")
            else:
                add(f, "full_name_kana", "姓と名の間は半角スペース")
        elif f.kind in ("radio", "select") and _has(t, r"sex", r"gender", r"性別"):
            translation = _gender_translation(f)
            add(f, "gender" + translation)
            if not translation and {v for v, _ in f.options} - {"男性", "女性", ""}:
                notes.append(f"欄 {f.name}: 性別の選択肢の値を判定できませんでした。「| 男性=値, 女性=値」を書き足してください。")
        elif f.kind == "date":
            add(f, "birth_date", "YYYY-MM-DD")
        # 年・月・日の分割入力は、選択肢か短い欄に限る(「birthday」1欄を日と誤認しないため)
        elif _short(f, 4) and _has(t, r"year", r"(生年|誕生).*年", r"^年"):
            add(f, "birth_year")
        elif _short(f, 2) and _has(t, r"mon", r"(生年|誕生).*月", r"^月"):
            add(f, "birth_month")
        elif _short(f, 2) and _has(t, r"day", r"(生年|誕生).*日", r"^日"):
            add(f, "birth_day")
        elif _has(t, r"birth", r"生年月日", r"誕生日", r"\bdob\b"):
            add(f, "birth_date", "YYYY-MM-DD")
        elif f in zip_fields:
            if len(zip_fields) >= 2:
                add(f, "postal_code_1" if f is zip_fields[0] else "postal_code_2")
            else:
                add(f, "postal_code_digits" if f.maxlength and f.maxlength <= 7 else "postal_code")
        elif f.kind == "select" and _is_prefecture_select(f) or _has(t, r"pref", r"todofuken", r"都道府県"):
            add(f, "prefecture")
        elif f in tel_fields:
            if len(tel_fields) >= 3:
                add(f, f"phone_{tel_fields.index(f) + 1}")
            else:
                add(f, "phone_digits" if f.maxlength and f.maxlength <= 11 else "phone")
        # 欄の name に addr を含む場合は、ラベルの「市区町村・番地」などより住所として優先する
        elif _has(f.name.lower(), r"addr(ess)?_?2", r"building", r"bldg") or _has(t, r"建物", r"部屋番号"):
            add(f, "address_line2")
        elif _has(f.name.lower(), r"addr", r"street") or _has(t, r"住所", r"番地"):
            add(f, "address_line1")
        elif _has(t, r"city", r"市区町村"):
            add(f, "city")
        elif _has(t, r"^(sei|last_?name|family_?name|lname)\b", r"\bsei\b", r"last", r"family", r"姓") :
            add(f, "last_name")
        elif _has(t, r"^(mei|first_?name|given_?name|fname)\b", r"\bmei\b", r"first", r"given", r"^名$|\s名(\s|$)"):
            add(f, "first_name")
        elif _has(t, r"full_?name", r"氏名", r"お名前", r"^name\b"):
            add(f, "full_name", "姓と名の間は半角スペース")
        elif f.kind == "checkbox" and _has(t, r"agree", r"terms", r"consent", r"privacy", r"policy", r"規約", r"同意", r"承諾"):
            add(f, f'"{f.options[0][0] if f.options else "on"}"', "同意のチェック")
        else:
            unmatched.append(f.name)

    if any("birth_date" in line for line in lines) and any("birth_year" in line for line in lines):
        notes.append("生年月日が一括と年月日別の両方に割り当てられています。どちらかを削除してください。")
    city_used = any(line.split(" = ")[1].startswith("city") for line in lines)
    if city_used and any(" = address_line1" in line for line in lines):
        notes.append("市区町村の欄と住所1の欄の両方があります。住所1に市区町村が重複して入るため、住所1を town / street に変更するなど確認してください。")
    for name in unmatched:
        lines.append(f"# {name} = ?    # 未判定。必要なら項目を指定してください")
    if unmatched:
        notes.append(f"判定できなかった欄が{len(unmatched)}件あります(# で始まる行)。")
    return Suggestion(mapping="\n".join(lines) + "\n", matched=len(fields) - len(unmatched), unmatched=unmatched, notes=notes)
