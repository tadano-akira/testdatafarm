#!/usr/bin/env python
"""日本郵便の郵便番号データ(utf_ken_all.zip)から、テストユーザー生成用の住所データを作る。

出典:日本郵便「郵便番号データダウンロード」(住所の郵便番号・UTF-8版)
     https://www.post.japanpost.jp/service/search/zipcode/download/utf-zip.html
     郵便番号データについて日本郵便は著作権を主張しておらず、自由に配布できるとしている。

出力:testdata/data/postal.csv.gz(郵便番号, 都道府県, 市区町村, 町域)と postal_meta.json
住所として使えない行(「以下に掲載がない場合」「〜の次に番地がくる場合」「一円」、ビルの階ごとの行)は除き、
町域の括弧書き(例:「（１～１９丁目）」)は取り除く。

使い方:
    python scripts/build_postal_data.py path/to/utf_ken_all.zip
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import json
import re
import sys
import zipfile
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent.parent / "testdata" / "data"
SKIP_PATTERNS = ("以下に掲載がない場合", "の次に番地がくる場合", "一円")
PAREN_RE = re.compile(r"（.*?）|\(.*?\)")


def clean_town(town: str) -> str | None:
    if any(p in town for p in SKIP_PATTERNS):
        return None
    if re.search(r"（[^）]*階[^）]*）|地階・階層不明", town):
        return None  # 高層ビルの階ごとの郵便番号
    town = PAREN_RE.sub("", town).strip()
    if not town or "、" in town or "～" in town or "「" in town:
        return None
    return town


def main(src: str) -> None:
    with zipfile.ZipFile(src) as zf:
        info = zf.infolist()[0]
        text = zf.read(info).decode("utf-8")
    rows = set()
    for r in csv.reader(io.StringIO(text)):
        zipcode, pref, city, town = r[2], r[6], r[7], r[8]
        cleaned = clean_town(town)
        if cleaned is None or not re.fullmatch(r"\d{7}", zipcode):
            continue
        rows.add((zipcode, pref, city, cleaned))
    ordered = sorted(rows)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(ordered)
    # mtime を固定し、同じ入力から同じバイト列を作る(再現性)
    with open(OUT_DIR / "postal.csv.gz", "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(buf.getvalue().encode("utf-8"))
    meta = {
        "source": "日本郵便 郵便番号データ(utf_ken_all.zip)",
        "source_url": "https://www.post.japanpost.jp/service/search/zipcode/download/utf-zip.html",
        "source_file_date": dt.datetime(*info.date_time).date().isoformat(),
        "rows": len(ordered),
    }
    (OUT_DIR / "postal_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(meta, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1])
