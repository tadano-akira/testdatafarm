"""テスト用設定。"""

import os
import tempfile
from pathlib import Path

os.environ.setdefault("DJANGO_DEBUG", "1")
os.environ.setdefault("DJANGO_SECRET_KEY", "test-secret")
os.environ.pop("DATABASE_URL", None)

from .settings import *  # noqa: E402,F403

_tmp = Path(tempfile.mkdtemp(prefix="logsvc-test-"))
LOGSVC_DATA_DIR = _tmp / "files"
LOGSVC_WORK_DIR = _tmp / "work"
LOGSVC_MIN_FREE_BYTES = 0
LOGSVC_GENERATOR_WORKERS = 2
LOGSVC_CHUNK_SIZE = 1000
CELERY_TASK_ALWAYS_EAGER = True
CELERY_BROKER_URL = "memory://"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
