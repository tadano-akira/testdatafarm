from django.urls import path

from . import views

app_name = "sampletarget"

urlpatterns = [
    path("signup/", views.signup, name="signup"),
    path("verify/", views.verify, name="verify"),
]
