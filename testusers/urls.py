from django.urls import path

from . import views

app_name = "testusers"

urlpatterns = [
    path("", views.users_page, name="users"),
    path("download.csv", views.users_download, name="download"),
    path("save/", views.users_save, name="save"),
    path("sets/", views.set_list, name="set_list"),
    path("sets/<int:pk>/", views.set_detail, name="set_detail"),
    path("sets/<int:pk>/download.csv", views.set_download, name="set_download"),
    path("sets/<int:pk>/delete/", views.set_delete, name="set_delete"),
]
