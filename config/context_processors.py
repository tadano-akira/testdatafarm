from django.conf import settings


def service(request):
    """全テンプレートで使うサービス共通情報。"""
    return {
        "service_name": settings.SERVICE_NAME,
        "operator_name": settings.LEGAL_OPERATOR_NAME,
        "contact_form_url": settings.CONTACT_FORM_URL,
        "legal_version_label": settings.LEGAL_VERSION_LABEL,
    }
