from django.urls import path

from . import views

app_name = "testusers"

urlpatterns = [
    path("", views.users_page, name="users"),
    path("download.csv", views.users_download, name="download"),
]
