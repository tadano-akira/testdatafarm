from django.core.management.base import BaseCommand, CommandError

from accounts.login_flow import find_user_by_email, get_or_create_verified_user, normalize_email_address


class Command(BaseCommand):
    help = "ユーザーを作成する(パスワードなし)。ログインはメールのリンクかGoogleで行う。"

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--superuser", action="store_true", help="管理画面を使える管理者にする")

    def handle(self, *args, email: str, superuser: bool, **options):
        email = normalize_email_address(email)
        if "@" not in email:
            raise CommandError("メールアドレスを指定してください。")
        existed = find_user_by_email(email) is not None
        user = get_or_create_verified_user(email)
        if superuser:
            user.is_staff = user.is_superuser = True
            user.save(update_fields=["is_staff", "is_superuser"])
        state = "既存ユーザーを更新しました" if existed else "作成しました"
        self.stdout.write(self.style.SUCCESS(f"{email} を{state}{'(管理者)' if superuser else ''}。"))
