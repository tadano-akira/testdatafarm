"""テストユーザー(架空の個人情報)の生成。Django に依存しない。

- 氏名・ふりがな:よくある姓・名の組み合わせ。偶然に実在の人と同姓同名になることはある。
- 住所:日本郵便の郵便番号データ(実在の郵便番号・都道府県・市区町村・町域)に、架空の番地・建物名を付ける。
  番地の組み合わせが偶然に実在の住所と一致することはある。
- 電話番号:「固定のダミー番号」(既定)か「形式だけ正しいランダム番号」。ランダム番号は実在の番号に
  当たり得るため、SMS や電話をかけるサービスには使わない。
- メールアドレス:予約済みドメイン(example.com 等)。メールテストではテスト用アドレスに差し替える。
- 乱数の種(シード)と通し番号から1件ずつ決定的に作るため、同じ条件なら同じデータを再現できる。
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import json
import random
import re
import string
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterator

from .data.names import BUILDINGS, FEMALE_GIVEN, MALE_GIVEN, SURNAMES

DATA_DIR = Path(__file__).resolve().parent / "data"
GENERATOR_VERSION = "1.0.0"
MAX_COUNT = 100_000
EMAIL_DOMAINS = ("example.com", "example.org", "example.net")  # RFC 2606 の予約済みドメイン
DEFAULT_FIXED_PHONE = "03-0000-0000"  # 加入者番号が0から始まる番号は割り当てられていない
PHONE_RE = re.compile(r"^[0-9]{2,5}-?[0-9]{1,4}-?[0-9]{3,4}$")
PASSWORD_SYMBOLS = "!#$%&*+-=?@_"

# キー: (見出し, 説明)
FIELDS: dict[str, str] = {
    "last_name": "姓",
    "first_name": "名",
    "last_name_kana": "セイ",
    "first_name_kana": "メイ",
    "last_name_hira": "せい",
    "first_name_hira": "めい",
    "full_name": "氏名",
    "full_name_kana": "シメイ",
    "gender": "性別",
    "birth_date": "生年月日",
    "age": "年齢",
    "postal_code": "郵便番号",
    "prefecture": "都道府県",
    "city": "市区町村",
    "town": "町域",
    "street": "番地",
    "building": "建物名",
    "address": "住所",
    "phone": "電話番号",
    "email": "メールアドレス",
    "password": "パスワード",
}
DEFAULT_FIELDS = (
    "last_name", "first_name", "last_name_kana", "first_name_kana", "gender", "birth_date", "age",
    "postal_code", "prefecture", "city", "town", "street", "building", "phone", "email", "password",
)


# 都道府県コード(JIS X 0401)の順
PREFECTURES = (
    "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県", "茨城県", "栃木県", "群馬県",
    "埼玉県", "千葉県", "東京都", "神奈川県", "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県",
    "岐阜県", "静岡県", "愛知県", "三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県",
    "鳥取県", "島根県", "岡山県", "広島県", "山口県", "徳島県", "香川県", "愛媛県", "高知県", "福岡県",
    "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
)

# 登録フォームの分割入力などに合わせた派生項目(キー: 説明)
FORM_KEYS: dict[str, str] = {
    **FIELDS,
    "postal_code_digits": "郵便番号(ハイフンなし)",
    "phone_digits": "電話番号(ハイフンなし)",
    "postal_code_1": "郵便番号(前3桁)",
    "postal_code_2": "郵便番号(後4桁)",
    "phone_1": "電話番号(1つ目)",
    "phone_2": "電話番号(2つ目)",
    "phone_3": "電話番号(3つ目)",
    "birth_year": "生年月日(年)",
    "birth_month": "生年月日(月)",
    "birth_day": "生年月日(日)",
    "prefecture_code": "都道府県コード(01〜47)",
    "address_line1": "住所1(市区町村+町域+番地)",
    "address_line2": "住所2(建物名)",
}


def form_values(user: dict[str, str]) -> dict[str, str]:
    """ユーザー1件を、登録フォームへの入力に使うキー(FORM_KEYS)の値へ展開する。"""
    zipcode = user["postal_code"].replace("-", "")
    phone_parts = user["phone"].split("-") if "-" in user["phone"] else [user["phone"], "", ""]
    phone_parts += [""] * (3 - len(phone_parts))
    birth = dt.date.fromisoformat(user["birth_date"])
    values = dict(user)
    values.update(
        postal_code_digits=zipcode,
        phone_digits=user["phone"].replace("-", ""),
        postal_code_1=zipcode[:3],
        postal_code_2=zipcode[3:],
        phone_1=phone_parts[0],
        phone_2=phone_parts[1],
        phone_3=phone_parts[2],
        birth_year=str(birth.year),
        birth_month=str(birth.month),
        birth_day=str(birth.day),
        prefecture_code=f"{PREFECTURES.index(user['prefecture']) + 1:02d}",
        address_line1=f"{user['city']}{user['town']}{user['street']}",
        address_line2=user["building"],
    )
    return values


class SpecError(ValueError):
    pass


@dataclass(frozen=True)
class UserSpec:
    count: int
    seed: int
    reference_date: dt.date  # 年齢の基準日
    fields: tuple[str, ...] = DEFAULT_FIELDS
    age_min: int = 20
    age_max: int = 69
    female_ratio: float = 0.5
    phone_mode: str = "fixed"  # fixed / random
    fixed_phone: str = DEFAULT_FIXED_PHONE
    phone_hyphen: bool = True
    postal_hyphen: bool = True
    email_domain: str = "example.com"
    email_prefix: str = "user"

    def validate(self) -> None:
        errors = []
        if not 1 <= self.count <= MAX_COUNT:
            errors.append(f"件数は1〜{MAX_COUNT:,}で指定してください。")
        if not 0 <= self.seed <= 2**32 - 1:
            errors.append("乱数シードは0〜4294967295で指定してください。")
        unknown = [f for f in self.fields if f not in FIELDS]
        if unknown or not self.fields:
            errors.append("出力する項目を1つ以上選んでください。")
        if not 0 <= self.age_min <= self.age_max <= 120:
            errors.append("年齢の範囲が不正です(0〜120、下限≦上限)。")
        if not 0 <= self.female_ratio <= 1:
            errors.append("女性の割合は0〜1で指定してください。")
        if self.phone_mode not in ("fixed", "random"):
            errors.append("電話番号の方式が不正です。")
        if self.phone_mode == "fixed" and not PHONE_RE.match(self.fixed_phone):
            errors.append("固定の電話番号は、数字とハイフンで入力してください(例:03-0000-0000)。")
        if self.email_domain not in EMAIL_DOMAINS:
            errors.append("メールアドレスのドメインは予約済みドメインから選んでください。")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,30}", self.email_prefix):
            errors.append("メールアドレスの接頭辞は英小文字・数字・記号(._-)の31文字以内にしてください。")
        if errors:
            raise SpecError(" ".join(errors))

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["reference_date"] = self.reference_date.isoformat()
        d["fields"] = list(self.fields)
        d["generator_version"] = GENERATOR_VERSION
        d["postal_data"] = postal_meta()
        return d


@lru_cache(maxsize=1)
def postal_rows() -> tuple[tuple[str, str, str, str], ...]:
    with gzip.open(DATA_DIR / "postal.csv.gz", "rt", encoding="utf-8") as f:
        return tuple(tuple(r) for r in csv.reader(f))


@lru_cache(maxsize=1)
def postal_meta() -> dict:
    return json.loads((DATA_DIR / "postal_meta.json").read_text(encoding="utf-8"))


def hira_to_kata(text: str) -> str:
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in text)


def _password(rng: random.Random, length: int = 12) -> str:
    pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, PASSWORD_SYMBOLS]
    chars = [rng.choice(p) for p in pools]
    everything = "".join(pools)
    chars += [rng.choice(everything) for _ in range(length - len(chars))]
    rng.shuffle(chars)
    return "".join(chars)


def _phone(rng: random.Random, spec: UserSpec) -> str:
    if spec.phone_mode == "fixed":
        digits = spec.fixed_phone
    else:
        digits = f"{rng.choice(('090', '080', '070'))}-{rng.randint(1000, 9999)}-{rng.randint(0, 9999):04d}"
    return digits if spec.phone_hyphen else digits.replace("-", "")


def _street(rng: random.Random) -> str:
    if rng.random() < 0.7:
        return f"{rng.randint(1, 5)}-{rng.randint(1, 30)}-{rng.randint(1, 20)}"
    base = str(rng.randint(1, 2999))
    return base if rng.random() < 0.5 else f"{base}-{rng.randint(1, 9)}"


def _birth_date(rng: random.Random, spec: UserSpec) -> tuple[dt.date, int]:
    ref = spec.reference_date
    # 年齢が age_min〜age_max になる生年月日の範囲
    latest = _years_before(ref, spec.age_min)
    earliest = _years_before(ref, spec.age_max + 1) + dt.timedelta(days=1)
    birth = earliest + dt.timedelta(days=rng.randint(0, (latest - earliest).days))
    age = ref.year - birth.year - ((ref.month, ref.day) < (birth.month, birth.day))
    return birth, age


def _years_before(d: dt.date, years: int) -> dt.date:
    try:
        return d.replace(year=d.year - years)
    except ValueError:  # 2月29日
        return d.replace(year=d.year - years, day=28)


def generate_user(spec: UserSpec, index: int, email: str | None = None) -> dict[str, str]:
    """index 番目(1始まり)のユーザー。シードと番号から決定的に作る。"""
    rng = random.Random(f"testdatafarm-users:{spec.seed}:{index}")
    female = rng.random() < spec.female_ratio
    last, last_hira = rng.choice(SURNAMES)
    first, first_hira = rng.choice(FEMALE_GIVEN if female else MALE_GIVEN)
    birth, age = _birth_date(rng, spec)
    zipcode, pref, city, town = rng.choice(postal_rows())
    street = _street(rng)
    building = f"{rng.choice(BUILDINGS)} {rng.randint(1, 9)}0{rng.randint(1, 9)}" if rng.random() < 0.4 else ""
    phone = _phone(rng, spec)
    password = _password(rng)
    user = {
        "last_name": last,
        "first_name": first,
        "last_name_kana": hira_to_kata(last_hira),
        "first_name_kana": hira_to_kata(first_hira),
        "last_name_hira": last_hira,
        "first_name_hira": first_hira,
        "full_name": f"{last} {first}",
        "full_name_kana": f"{hira_to_kata(last_hira)} {hira_to_kata(first_hira)}",
        "gender": "女性" if female else "男性",
        "birth_date": birth.isoformat(),
        "age": str(age),
        "postal_code": f"{zipcode[:3]}-{zipcode[3:]}" if spec.postal_hyphen else zipcode,
        "prefecture": pref,
        "city": city,
        "town": town,
        "street": street,
        "building": building,
        "address": f"{pref}{city}{town}{street}" + (f" {building}" if building else ""),
        "phone": phone,
        "email": email or f"{spec.email_prefix}{index:06d}@{spec.email_domain}",
        "password": password,
    }
    return user


def iter_users(spec: UserSpec, email_for: Callable[[int], str] | None = None, start: int = 1) -> Iterator[dict[str, str]]:
    """start 番目から count 件。既存のセットへの追加では、続きの番号から作って重複を避ける。"""
    for i in range(start, start + spec.count):
        yield generate_user(spec, i, email_for(i) if email_for else None)


def iter_csv(spec: UserSpec, *, bom: bool = True) -> Iterator[bytes]:
    """CSV を少しずつ返す(大量件数でもメモリに溜めない)。Excel 向けに既定で BOM を付ける。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["no"] + [FIELDS[f] for f in spec.fields])
    first = True
    for i, user in enumerate(iter_users(spec), start=1):
        writer.writerow([i] + [user[f] for f in spec.fields])
        if i % 1000 == 0 or i == spec.count:
            data = buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate()
            if first and bom:
                data = b"\xef\xbb\xbf" + data
            first = False
            yield data



# ---------------------------------------------------------------------------
# 手作業で調整した CSV の取り込み
# ---------------------------------------------------------------------------

import unicodedata  # noqa: E402

REQUIRED_IMPORT_FIELDS = (
    "last_name", "first_name", "last_name_kana", "first_name_kana", "gender", "birth_date",
    "postal_code", "prefecture", "city", "town", "street", "phone", "password",
)
OPTIONAL_IMPORT_FIELDS = ("building", "email")
# 取り込み時に他の列から作り直す項目(CSV に含まれていても使わない)
DERIVED_FIELDS = ("last_name_hira", "first_name_hira", "full_name", "full_name_kana", "address", "age")
MAX_IMPORT_ERRORS = 100
_KATAKANA_RE = re.compile(r"^[ァ-ヶー]+$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_LABEL_TO_KEY = {label: key for key, label in FIELDS.items()}


class ImportError_(ValueError):
    """取り込みの誤り。errors は「N行目: …」の一覧。"""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(" / ".join(errors[:5]))


def kata_to_hira(text: str) -> str:
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in text)


def decode_csv(data: bytes) -> str:
    """UTF-8(BOM の有無を問わない)を優先し、読めなければ Excel 既定の Shift_JIS(cp932)として読む。"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp932")


def _parse_date(value: str) -> dt.date:
    value = value.strip()
    for sep in ("-", "/", "."):
        if sep in value:
            y, m, d = (int(x) for x in value.split(sep))
            return dt.date(y, m, d)
    if len(value) == 8 and value.isdigit():
        return dt.date(int(value[:4]), int(value[4:6]), int(value[6:]))
    raise ValueError


def normalize_row(raw: dict[str, str], today: dt.date) -> tuple[dict[str, str], list[str]]:
    """取り込む1行を検証して、生成データと同じ形(FIELDS)にそろえる。(データ, 誤りの一覧)を返す。"""
    v = {k: unicodedata.normalize("NFKC", (raw.get(k) or "")).strip() for k in REQUIRED_IMPORT_FIELDS + OPTIONAL_IMPORT_FIELDS}
    errors: list[str] = []
    for k in REQUIRED_IMPORT_FIELDS:
        if not v[k]:
            errors.append(f"{FIELDS[k]}が空です")
    for k in ("last_name_kana", "first_name_kana"):
        # ひらがなはカタカナに直す。NFKC で半角カナも全角になる
        v[k] = hira_to_kata(v[k].replace(" ", ""))
        if v[k] and not _KATAKANA_RE.match(v[k]):
            errors.append(f"{FIELDS[k]}はカタカナで入力してください")
    gender = {"男": "男性", "女": "女性"}.get(v["gender"], v["gender"])
    if v["gender"] and gender not in ("男性", "女性"):
        errors.append("性別は「男性」か「女性」にしてください")
    birth = None
    if v["birth_date"]:
        try:
            birth = _parse_date(v["birth_date"])
            if birth > today:
                errors.append("生年月日が未来の日付です")
        except (ValueError, TypeError):
            errors.append("生年月日は 1990-01-02 か 1990/1/2 の形で入力してください")
    zipcode = v["postal_code"].replace("-", "")
    if v["postal_code"]:
        if len(zipcode) == 6 and zipcode.isdigit():
            errors.append("郵便番号が6桁です(Excel で先頭の0が消えた可能性があります。ハイフン付きで入力してください)")
        elif not re.fullmatch(r"\d{7}", zipcode):
            errors.append("郵便番号は7桁の数字で入力してください")
    if v["prefecture"] and v["prefecture"] not in PREFECTURES:
        errors.append("都道府県名が正しくありません")
    if v["phone"]:
        if v["phone"].isdigit() and not v["phone"].startswith("0"):
            errors.append("電話番号の先頭が0ではありません(Excel で先頭の0が消えた可能性があります。ハイフン付きで入力してください)")
        elif not PHONE_RE.match(v["phone"]):
            errors.append("電話番号は数字とハイフンで入力してください")
    if v["email"] and not _EMAIL_RE.match(v["email"]):
        errors.append("メールアドレスの形式が正しくありません")
    if len(v["password"]) > 128:
        errors.append("パスワードが長すぎます(128文字まで)")
    for k in ("last_name", "first_name", "city", "town", "street", "building"):
        if len(v[k]) > 100:
            errors.append(f"{FIELDS[k]}が長すぎます(100文字まで)")
    if errors:
        return {}, errors

    age = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    postal = f"{zipcode[:3]}-{zipcode[3:]}" if "-" in v["postal_code"] else zipcode
    data = {
        "last_name": v["last_name"],
        "first_name": v["first_name"],
        "last_name_kana": v["last_name_kana"],
        "first_name_kana": v["first_name_kana"],
        "last_name_hira": kata_to_hira(v["last_name_kana"]),
        "first_name_hira": kata_to_hira(v["first_name_kana"]),
        "full_name": f"{v['last_name']} {v['first_name']}",
        "full_name_kana": f"{v['last_name_kana']} {v['first_name_kana']}",
        "gender": gender,
        "birth_date": birth.isoformat(),
        "age": str(age),
        "postal_code": postal,
        "prefecture": v["prefecture"],
        "city": v["city"],
        "town": v["town"],
        "street": v["street"],
        "building": v["building"],
        "address": f"{v['prefecture']}{v['city']}{v['town']}{v['street']}" + (f" {v['building']}" if v["building"] else ""),
        "phone": v["phone"],
        "email": v["email"],
        "password": v["password"],
    }
    return data, []


def parse_import_csv(data: bytes, today: dt.date, max_rows: int = MAX_COUNT) -> list[dict[str, str]]:
    """CSV 全体を検証する。1行でも誤りがあれば ImportError_(全件取り込まない)。"""
    try:
        text = decode_csv(data)
    except UnicodeDecodeError as exc:
        raise ImportError_(["文字コードを判別できません(UTF-8 か Shift_JIS で保存してください)"]) from exc
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        raise ImportError_(["CSV が空です"])
    keys = [_LABEL_TO_KEY.get(h.strip(), h.strip()) for h in header]
    missing = [FIELDS[k] for k in REQUIRED_IMPORT_FIELDS if k not in keys]
    if missing:
        raise ImportError_([f"必要な列がありません: {'、'.join(missing)}(テストユーザーの CSV の見出しを使ってください)"])
    rows, errors = [], []
    for line_no, values in enumerate(reader, start=2):
        if not any(x.strip() for x in values):
            continue  # 空行
        if len(rows) + len(errors) >= max_rows:
            errors.append(f"件数が上限({max_rows:,}件)を超えています")
            break
        row, row_errors = normalize_row(dict(zip(keys, values)), today)
        if row_errors:
            errors.append(f"{line_no}行目: " + "、".join(row_errors))
            if len(errors) >= MAX_IMPORT_ERRORS:
                errors.append("誤りが多いため、以降の確認を省略しました")
                break
        else:
            rows.append(row)
    if errors:
        raise ImportError_(errors)
    if not rows:
        raise ImportError_(["取り込むデータがありません"])
    return rows


def export_csv(rows: Iterator[dict[str, str]], *, bom: bool = True) -> Iterator[bytes]:
    """保存したテストユーザーを、編集して取り込み直せる形(全項目)で書き出す。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["no"] + list(FIELDS.values()))
    first = True
    for i, row in enumerate(rows, start=1):
        writer.writerow([i] + [row.get(k, "") for k in FIELDS])
        if i % 1000 == 0:
            chunk = buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate()
            yield (b"\xef\xbb\xbf" + chunk) if first and bom else chunk
            first = False
    chunk = buf.getvalue().encode("utf-8")
    yield (b"\xef\xbb\xbf" + chunk) if first and bom else chunk
