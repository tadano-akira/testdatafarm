from django.urls import path

from . import views

app_name = "sampletarget"

urlpatterns = [
    path("signup/", views.signup, name="signup"),
    path("signup-profile/", views.signup_profile, name="signup_profile"),
    path("verify/", views.verify, name="verify"),
]
