from django.conf import settings


def service(request):
    """全テンプレートで使うサービス共通情報。"""
    return {"service_name": settings.SERVICE_NAME}
