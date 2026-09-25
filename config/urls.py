from django.conf import settings
from django.contrib import admin
from django.urls import include, path

admin.site.site_header = f"{settings.SERVICE_NAME} 管理"
admin.site.site_title = f"{settings.SERVICE_NAME} 管理"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("allauth.urls")),
    path("", include("logsvc.urls")),
]
