from django.apps import AppConfig


class LogsvcConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "logsvc"
    verbose_name = "アクセスログ生成"
