"""保存したテストユーザー(セット)の作成・追加・取り込み・書き出し。"""

from __future__ import annotations

from typing import Iterable, Iterator

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from testdata import users

from .models import TestUser, TestUserSet


class SetError(ValueError):
    pass


def _source(existing: str | None, new: str) -> str:
    return new if existing in (None, new) else "mixed"


def _append(user_set: TestUserSet, rows: Iterable[dict], history: dict) -> int:
    """セットの末尾に行を追加する。呼び出し側でトランザクションとセットのロックを取る。"""
    start = (user_set.users.aggregate(m=Max("no"))["m"] or 0) + 1
    batch, added = [], 0
    for row in rows:
        batch.append(TestUser(user_set=user_set, no=start + added, data=row))
        added += 1
        if user_set.count + added > users.MAX_COUNT:
            # 呼び出し側のトランザクションごと取り消される(途中まで保存されない)
            raise SetError(f"1つのセットは{users.MAX_COUNT:,}名までです。")
        if len(batch) >= 1000:
            TestUser.objects.bulk_create(batch)
            batch = []
    if batch:
        TestUser.objects.bulk_create(batch)
    user_set.count += added
    user_set.history = [*user_set.history, {**history, "added": added, "at": timezone.now().isoformat(timespec="seconds")}]
    user_set.save(update_fields=["count", "history", "updated_at", "source"])
    return added


def _target_set(*, name: str | None, user_set: TestUserSet | None, source: str, user, memo: str = "") -> TestUserSet:
    if user_set is not None:
        locked = TestUserSet.objects.select_for_update().get(pk=user_set.pk)
        locked.source = _source(locked.source, source)
        return locked
    name = (name or "").strip()
    if not name:
        raise SetError("保存する名前を入力してください。")
    if TestUserSet.objects.filter(name=name).exists():
        raise SetError(f"「{name}」という名前のセットはすでにあります。")
    return TestUserSet.objects.create(name=name, memo=memo, source=source, created_by=user)


@transaction.atomic
def save_generated(spec: users.UserSpec, *, name: str | None = None, user_set: TestUserSet | None = None, user=None, memo: str = "") -> TestUserSet:
    """生成条件でユーザーを作って保存する。既存のセットへの追加では、続きの番号から作る(同じシードでも重複しない)。"""
    spec.validate()
    target = _target_set(name=name, user_set=user_set, source="generated", user=user, memo=memo)
    start = target.count + 1
    history = {"type": "generated", "spec": spec.to_dict(), "start_index": start}
    _append(target, users.iter_users(spec, start=start), history)
    return target


@transaction.atomic
def import_csv(data: bytes, *, filename: str, name: str | None = None, user_set: TestUserSet | None = None, user=None, memo: str = "") -> TestUserSet:
    """手作業で調整した CSV を取り込む。1行でも誤りがあれば全件取り込まない(users.ImportError_)。"""
    rows = users.parse_import_csv(data, timezone.localdate())
    target = _target_set(name=name, user_set=user_set, source="uploaded", user=user, memo=memo)
    _append(target, rows, {"type": "uploaded", "filename": filename[:200], "rows": len(rows)})
    return target


def iter_rows(user_set: TestUserSet) -> Iterator[dict]:
    for data in user_set.users.order_by("no").values_list("data", flat=True).iterator(chunk_size=2000):
        yield data


def profiles_for_run(user_set_id: int, count: int) -> list[dict]:
    """メールテストの実行で使う登録データ。人数と実行の件数が一致しなければ SetError。"""
    try:
        user_set = TestUserSet.objects.get(pk=user_set_id)
    except TestUserSet.DoesNotExist as exc:
        raise SetError("選択したテストユーザーのセットが見つかりません。") from exc
    if user_set.count != count:
        raise SetError(
            f"件数が一致しません(実行: {count:,}件、テストユーザー「{user_set.name}」: {user_set.count:,}名)。"
            "テストユーザーを追加・作成して人数をそろえるか、実行の件数を合わせてください。"
        )
    return list(iter_rows(user_set))
