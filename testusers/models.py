"""保存したテストユーザー。メールテスト(追加入力ありのコネクター)の登録データの元として使う。"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class TestUserSet(models.Model):
    __test__ = False  # pytest にテストクラスと誤認させない

    SOURCE_CHOICES = [("generated", "生成"), ("uploaded", "取り込み"), ("mixed", "生成+取り込み")]

    name = models.CharField("名前", max_length=100, unique=True)
    memo = models.CharField("メモ", max_length=200, blank=True)
    source = models.CharField("作成方法", max_length=10, choices=SOURCE_CHOICES)
    history = models.JSONField("作成・追加の履歴", default=list, blank=True)  # 生成条件・取り込みファイル名など
    count = models.PositiveIntegerField("人数", default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = "保存したテストユーザー"
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"{self.name}({self.count:,}名)"


class TestUser(models.Model):
    __test__ = False

    user_set = models.ForeignKey(TestUserSet, on_delete=models.CASCADE, related_name="users")
    no = models.PositiveIntegerField("番号")
    data = models.JSONField()

    class Meta:
        verbose_name = verbose_name_plural = "テストユーザー"
        ordering = ["user_set", "no"]
        constraints = [models.UniqueConstraint(fields=["user_set", "no"], name="uniq_testuser_no_per_set")]

    def __str__(self) -> str:
        return f"{self.user_set.name} #{self.no}"
