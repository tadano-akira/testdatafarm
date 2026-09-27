"""django-allauth からの移行。

1. 既存ユーザーの認証情報(メール確認済みか、Google 連携の識別子)を UserAuth へ移す。
2. allauth のテーブルを削除する。auth_user への外部キーを持つため、残すとユーザー削除が失敗する。
元に戻す操作はない(allauth のデータは UserAuth に移した分だけが残る)。
"""

from django.db import migrations
from django.utils import timezone

ALLAUTH_TABLES = [  # 外部キーの依存順(参照する側から先に削除)
    "socialaccount_socialtoken",
    "socialaccount_socialaccount",
    "socialaccount_socialapp_sites",
    "socialaccount_socialapp",
    "account_emailconfirmation",
    "account_emailaddress",
]


def forwards(apps, schema_editor):
    connection = schema_editor.connection
    tables = set(connection.introspection.table_names())
    User = apps.get_model("auth", "User")
    UserAuth = apps.get_model("accounts", "UserAuth")

    verified_ids = None
    google_subs = {}
    with connection.cursor() as cursor:
        if "account_emailaddress" in tables:
            cursor.execute("SELECT user_id FROM account_emailaddress WHERE verified = %s", [True])
            verified_ids = {row[0] for row in cursor.fetchall()}
        if "socialaccount_socialaccount" in tables:
            cursor.execute("SELECT user_id, uid FROM socialaccount_socialaccount WHERE provider = %s", ["google"])
            google_subs = {user_id: uid for user_id, uid in cursor.fetchall()}

    now = timezone.now()
    for user in User.objects.exclude(email=""):
        # allauth のテーブルがない環境(新規構築)では、既存ユーザーは管理者が作成したものとみなし確認済みにする
        verified = verified_ids is None or user.pk in verified_ids
        UserAuth.objects.get_or_create(
            user=user,
            defaults={"email_verified_at": now if verified else None, "google_sub": google_subs.get(user.pk)},
        )

    with connection.cursor() as cursor:
        for table in ALLAUTH_TABLES:
            if table in tables:
                cursor.execute(f"DROP TABLE {connection.ops.quote_name(table)}")
        cursor.execute("DELETE FROM django_migrations WHERE app IN (%s, %s)", ["account", "socialaccount"])


class Migration(migrations.Migration):
    dependencies = [("accounts", "0001_initial")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
