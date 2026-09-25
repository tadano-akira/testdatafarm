import getpass

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = "メール確認済みのユーザーを作成する(SMTP未設定の環境や、管理者によるユーザー追加に使う)。"

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--superuser", action="store_true", help="管理画面を使える管理者として作成する")

    def handle(self, *args, email: str, superuser: bool, **options):
        email = email.strip().lower()
        User = get_user_model()
        if User.objects.filter(email__iexact=email).exists() or EmailAddress.objects.filter(email__iexact=email).exists():
            raise CommandError(f"{email} は登録済みです。")
        password = getpass.getpass("パスワード: ")
        if password != getpass.getpass("パスワード(確認): "):
            raise CommandError("パスワードが一致しません。")
        user = User(username=email, email=email, is_staff=superuser, is_superuser=superuser)
        try:
            validate_password(password, user)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages))
        with transaction.atomic():
            user.set_password(password)
            user.save()
            EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
        self.stdout.write(self.style.SUCCESS(f"{email} を作成しました(メール確認済み{'、管理者' if superuser else ''})。"))
