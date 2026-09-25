from django.urls import path

from . import views

app_name = "logsvc"

urlpatterns = [
    path("", views.home, name="home"),
    path("mypage/", views.mypage, name="mypage"),
    path("presets/", views.preset_list, name="preset_list"),
    path("presets/<uuid:preset_id>/edit/", views.preset_edit, name="preset_edit"),
    path("presets/<uuid:preset_id>/delete/", views.preset_delete, name="preset_delete"),
    path("presets/<uuid:preset_id>/duplicate/", views.preset_duplicate, name="preset_duplicate"),
    path("jobs/new/", views.job_new, name="job_new"),
    path("jobs/preview/", views.job_preview, name="job_preview"),
    path("jobs/", views.job_create, name="job_create"),
    path("jobs/<uuid:job_id>/", views.job_detail, name="job_detail"),
    path("jobs/<uuid:job_id>/status/", views.job_status, name="job_status"),
    path("jobs/<uuid:job_id>/regenerate/", views.job_regenerate, name="job_regenerate"),
    path("files/<uuid:file_id>/download/", views.file_download, name="file_download"),
]
