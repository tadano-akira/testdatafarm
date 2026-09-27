from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView

from accounts.views import admin_login

admin.site.site_header = f"{settings.SERVICE_NAME} 管理"
admin.site.site_title = f"{settings.SERVICE_NAME} 管理"
admin.site.login = admin_login  # 管理画面もメールリンク / Google でログインする

urlpatterns = [
    path("admin/", admin.site.urls),
    path("auth/", include("accounts.urls")),
    path("mail/", include("mailinbox.urls")),
    path("sample-target/", include("sampletarget.urls")),
    path("testdata/users/", include("testusers.urls")),
    path("terms", TemplateView.as_view(template_name="legal/terms.html"), name="terms"),
    path("privacy", TemplateView.as_view(template_name="legal/privacy.html"), name="privacy"),
    path("", include("logsvc.urls")),
]
