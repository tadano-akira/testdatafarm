"""Django設定。値は環境変数から読み込む(.env.example 参照)。"""

from __future__ import annotations

import os
from pathlib import Path

import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

SERVICE_NAME = "TestDataFarm"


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
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "logsvc",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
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
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

LANGUAGE_CODE = "ja"
TIME_ZONE = "Asia/Tokyo"  # 画面表示・ログ日時はJST固定。DBの管理用日時はUTCで保持する(USE_TZ)。
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = Path(os.environ.get("DJANGO_STATIC_ROOT", BASE_DIR / "staticfiles"))
STATICFILES_DIRS = [BASE_DIR / "static"]  # サービス共通の静的ファイル(ロゴ等)
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "account_login"
LOGIN_REDIRECT_URL = "logsvc:mypage"
LOGOUT_REDIRECT_URL = "account_login"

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

# ---- 認証(django-allauth) ----
# メールでの新規登録を受け付けるか。SMTP設定前は確認メールが届かないため 0 にする。
ACCOUNT_SIGNUP_OPEN = env_bool("ACCOUNT_SIGNUP_OPEN", True)
ACCOUNT_ADAPTER = "config.adapters.AccountAdapter"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "mandatory"  # 確認リンク通過前は利用不可
ACCOUNT_CONFIRM_EMAIL_ON_GET = False
ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS = 1
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION = True
ACCOUNT_EMAIL_SUBJECT_PREFIX = f"[{SERVICE_NAME}] "
ACCOUNT_DEFAULT_HTTP_PROTOCOL = "http" if DEBUG else "https"
ACCOUNT_RATE_LIMITS = {
    "login": "30/m/ip",
    "login_failed": "10/m/ip,5/5m/key",
    "signup": "10/h/ip",
    "confirm_email": "1/3m/key",
    "reset_password": "10/h/ip,3/h/key",
    "reset_password_from_key": "20/m/ip",
    "change_password": "5/m/user",
    "manage_email": "10/m/user",
}
# 同じメール文字列だけで既存アカウントへ自動連結しない。連結は既存アカウントでログイン後に行う。
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = False
SOCIALACCOUNT_EMAIL_VERIFICATION = "mandatory"
SOCIALACCOUNT_LOGIN_ON_GET = False
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "SCOPE": ["openid", "profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
        "OAUTH_PKCE_ENABLED": True,
        "VERIFIED_EMAIL": False,  # Google側の email_verified クレームに従う
    }
}
if os.environ.get("GOOGLE_CLIENT_ID"):
    SOCIALACCOUNT_PROVIDERS["google"]["APPS"] = [
        {"client_id": os.environ["GOOGLE_CLIENT_ID"], "secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""), "key": ""}
    ]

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
