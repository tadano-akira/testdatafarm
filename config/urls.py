from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from accounts.views import admin_login

admin.site.site_header = f"{settings.SERVICE_NAME} 管理"
admin.site.site_title = f"{settings.SERVICE_NAME} 管理"
admin.site.login = admin_login  # 管理画面もメールリンク / Google でログインする

urlpatterns = [
    path("admin/", admin.site.urls),
    path("auth/", include("accounts.urls")),
    path("", include("logsvc.urls")),
]
