from django.urls import path

from . import views

app_name = "mailinbox"

urlpatterns = [
    path("auth-check/", views.staff_check, name="staff_check"),
]
