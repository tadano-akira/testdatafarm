"""Django設定。値は環境変数から読み込む(.env.example 参照)。"""

from __future__ import annotations

import os
from pathlib import Path

import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

SERVICE_NAME = "TestDataFarm"
# 利用規約・プライバシーポリシー(templates/legal/)。本文を改定したら LEGAL_VERSION_LABEL も更新する。
LEGAL_OPERATOR_NAME = "モペオ合同会社"
LEGAL_VERSION_LABEL = "2026年9月27日制定"
CONTACT_FORM_URL = os.environ.get(
    "CONTACT_FORM_URL",
    "https://docs.google.com/forms/d/e/1FAIpQLSeoXiV2DVbKyJY3slivORh2P4bu9rgEXyfjnhfGMllAVTpVkg/viewform?usp=dialog",
)


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def env_list(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in os.environ.get(name, default).split(",") if v.strip()]


DEBUG = env_bool("DJANGO_DEBUG", False)
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or ("dev-insecure-key" if DEBUG else "")
if not SECRET_KEY:
    raise RuntimeError("DJANGO_SECRET_KEY を設定してください。")
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "accounts",
    "logsvc",
    "mailinbox",
    "sampletarget",
    "testusers",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "config.context_processors.service",
            ],
        },
    },
]

DATABASES = {
    "default": dj_database_url.parse(
        os.environ.get("DATABASE_URL", f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
        conn_max_age=60,
    )
}

REDIS_URL = os.environ.get("REDIS_URL", "")
if REDIS_URL:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": REDIS_URL}}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]

LANGUAGE_CODE = "ja"
TIME_ZONE = "Asia/Tokyo"  # 画面表示・ログ日時はJST固定。DBの管理用日時はUTCで保持する(USE_TZ)。
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = Path(os.environ.get("DJANGO_STATIC_ROOT", BASE_DIR / "staticfiles"))
STATICFILES_DIRS = [BASE_DIR / "static"]  # サービス共通の静的ファイル(ロゴ等)
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "logsvc:mypage"
LOGOUT_REDIRECT_URL = "accounts:login"

# ---- セキュリティ(第9節) ----
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", True)
    SECURE_HSTS_SECONDS = env_int("DJANGO_HSTS_SECONDS", 3600)

# ---- 認証(kaikei-django と同じ方式: Google OAuth とメールマジックリンク、パスワードなし) ----
# メール内のリンクと OAuth の redirect URI はこの値から組み立てる(リクエストの Host は使わない)。
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000")
MAGIC_LINK_TTL_MINUTES = env_int("MAGIC_LINK_TTL_MINUTES", 15)
AUTH_LOG_RETENTION_DAYS = env_int("AUTH_LOG_RETENTION_DAYS", 90)  # プライバシーポリシーに記載した保存期間
GOOGLE_OAUTH_CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
GOOGLE_OAUTH_REDIRECT_URI = os.environ.get("GOOGLE_OAUTH_REDIRECT_URI") or f"{PUBLIC_BASE_URL.rstrip('/')}/auth/google/callback/"
# メール送信サービスの1日あたり上限(Brevo 無料枠は300通/日)。警告値を超えたらログに警告を出す。
EMAIL_DAILY_LIMIT = env_int("EMAIL_DAILY_LIMIT", 300)
EMAIL_DAILY_WARN = env_int("EMAIL_DAILY_WARN", 250)

# ---- テスト用メール受信(docs/Test_Mail_Service_Specification.md) ----
# R2 のキーは tdf-mail-inbox バケット限定のもの(Object Read & Write)を使う。未設定なら取り込みは待機する。
R2_ENDPOINT_URL = os.environ.get("R2_ENDPOINT_URL", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET = os.environ.get("R2_BUCKET", "tdf-mail-inbox")
MAIL_DATA_DIR = Path(os.environ.get("MAIL_DATA_DIR", BASE_DIR / "data" / "mail"))  # 元メール(HDD)
MAILPIT_SMTP_HOST = os.environ.get("MAILPIT_SMTP_HOST", "mailpit")
MAILPIT_SMTP_PORT = env_int("MAILPIT_SMTP_PORT", 1025)
MAILPIT_API_URL = os.environ.get("MAILPIT_API_URL", "http://mailpit:8025/mailpit")
# テスト用アドレスの形式: <接頭辞><実行ID>-<連番>@<ドメイン>。Worker の ADDRESS_PREFIX / ADDRESS_DOMAIN と一致させる。
MAIL_ADDRESS_PREFIX = os.environ.get("MAIL_ADDRESS_PREFIX", "tdf-")
MAIL_ADDRESS_DOMAIN = os.environ.get("MAIL_ADDRESS_DOMAIN", "mopeo.org")
# コネクター(対象サービスへの自動登録・認証)
MAILTEST_USER_AGENT = os.environ.get("MAILTEST_USER_AGENT", "TestDataFarm-MailTest/1.0 (+https://farm.mopeo.org)")
MAILTEST_HTTP_TIMEOUT = env_int("MAILTEST_HTTP_TIMEOUT", 30)
MAILTEST_MAX_WORKERS = env_int("MAILTEST_MAX_WORKERS", 16)
MAILTEST_ALLOW_HTTP = env_bool("MAILTEST_ALLOW_HTTP", False)  # 開発専用。本番は https のみ
MAILTEST_CHECK_PUBLIC_IP = env_bool("MAILTEST_CHECK_PUBLIC_IP", True)  # 内部アドレスへのアクセスを拒否する
# サンプル対象サービス(動作確認用)の1日あたりの確認メール送信上限。Brevo の送信枠を他と共用するため小さくする。
SAMPLE_TARGET_DAILY_LIMIT = env_int("SAMPLE_TARGET_DAILY_LIMIT", 250)
MAIL_INGEST_BATCH = env_int("MAIL_INGEST_BATCH", 200)  # 1回の取り込みで処理する最大件数
MAIL_INGEST_MAX_ATTEMPTS = env_int("MAIL_INGEST_MAX_ATTEMPTS", 8)

# ---- メール ----
if os.environ.get("EMAIL_HOST"):
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = os.environ["EMAIL_HOST"]
    EMAIL_PORT = env_int("EMAIL_PORT", 587)
    EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
    EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
    EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "no-reply@localhost")
SERVER_EMAIL = DEFAULT_FROM_EMAIL
ADMINS = [("admin", a) for a in env_list("DJANGO_ADMINS")]

# ---- Celery(第10節) ----
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", REDIS_URL or "redis://localhost:6379/0")
CELERY_TASK_ROUTES = {"logsvc.run_job": {"queue": "generate"}}
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_ALWAYS_EAGER = env_bool("LOGSVC_DEV_EAGER", False)  # 開発専用: リクエスト内で同期実行する
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

# ---- ログ生成サービス固有設定(第11・13・14・15節) ----
# 保存先バックエンド。"local" はローカルディスク(LOGSVC_DATA_DIR)。S3等は実装クラスのパスを指定する。
LOGSVC_STORAGE_BACKEND = os.environ.get("LOGSVC_STORAGE_BACKEND", "local")
LOGSVC_DATA_DIR = Path(os.environ.get("LOGSVC_DATA_DIR", BASE_DIR / "data" / "files"))  # 完成ファイル(local時)
LOGSVC_WORK_DIR = Path(os.environ.get("LOGSVC_WORK_DIR", BASE_DIR / "data" / "work"))  # 生成中の一時領域(常にローカル)
# HDDのマウント確認用の目印ファイル。設定時、このファイルが見えなければ書き込み・削除を行わない。
LOGSVC_STORAGE_MARKER_PATH = os.environ.get("LOGSVC_STORAGE_MARKER_PATH", "")
LOGSVC_GENERATOR_WORKERS = env_int("LOGSVC_GENERATOR_WORKERS", 3)
LOGSVC_CHUNK_SIZE = env_int("LOGSVC_CHUNK_SIZE", 50_000)
LOGSVC_ZIP_COMPRESSLEVEL = env_int("LOGSVC_ZIP_COMPRESSLEVEL", 6)
LOGSVC_CSV_INCLUDE_URL = env_bool("LOGSVC_CSV_INCLUDE_URL", True)  # False: 元の5列固定
LOGSVC_STRICT_HOURLY_CAP = env_bool("LOGSVC_STRICT_HOURLY_CAP", False)  # True: 各時間10万件超を入力エラー
LOGSVC_RETENTION_HOURS = env_int("LOGSVC_RETENTION_HOURS", 24)
LOGSVC_JOB_HISTORY_DAYS = env_int("LOGSVC_JOB_HISTORY_DAYS", 90)
LOGSVC_MAX_ACTIVE_JOBS_PER_USER = env_int("LOGSVC_MAX_ACTIVE_JOBS_PER_USER", 1)
LOGSVC_USER_DAILY_ROW_QUOTA = env_int("LOGSVC_USER_DAILY_ROW_QUOTA", 24_000_000)
LOGSVC_MAX_QUEUED_JOBS = env_int("LOGSVC_MAX_QUEUED_JOBS", 20)
LOGSVC_MAX_PRESETS_PER_USER = env_int("LOGSVC_MAX_PRESETS_PER_USER", 100)
LOGSVC_MIN_FREE_BYTES = env_int("LOGSVC_MIN_FREE_BYTES", 20 * 1024**3)
LOGSVC_DISK_ESTIMATE_FACTOR = float(os.environ.get("LOGSVC_DISK_ESTIMATE_FACTOR", "2.2"))  # CSV+ZIP+一時領域
LOGSVC_MAX_RUNTIME_SECONDS = env_int("LOGSVC_MAX_RUNTIME_SECONDS", 3600)  # 個人サーバー実測の最悪ケース28分に対して余裕を持たせた値
LOGSVC_HEARTBEAT_INTERVAL = env_int("LOGSVC_HEARTBEAT_INTERVAL", 15)
LOGSVC_HEARTBEAT_TIMEOUT = env_int("LOGSVC_HEARTBEAT_TIMEOUT", 180)
LOGSVC_ORPHAN_GRACE_SECONDS = env_int("LOGSVC_ORPHAN_GRACE_SECONDS", 600)
# nginx の internal location 接頭辞(例: /protected-files/)。未設定時はDjangoが直接配信する。
LOGSVC_X_ACCEL_REDIRECT_PREFIX = os.environ.get("LOGSVC_X_ACCEL_REDIRECT_PREFIX", "")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"std": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "std"}},
    "loggers": {"logsvc": {"handlers": ["console"], "level": os.environ.get("LOGSVC_LOG_LEVEL", "INFO")}},
}
