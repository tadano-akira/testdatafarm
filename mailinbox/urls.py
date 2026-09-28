from django.urls import path

from . import views

app_name = "mailinbox"

urlpatterns = [
    path("auth-check/", views.staff_check, name="staff_check"),
    path("runs/", views.run_list, name="run_list"),
    path("runs/new/", views.run_new, name="run_new"),
    path("connectors/suggest-mapping/", views.suggest_field_mapping, name="suggest_mapping"),
    path("runs/<slug:run_id>/", views.run_detail, name="run_detail"),
    path("runs/<slug:run_id>/accounts/<int:seq>/", views.account_detail, name="account_detail"),
    path("runs/<slug:run_id>/<slug:action>/", views.run_action, name="run_action"),
    path("runs/<slug:run_id>/result.csv", views.run_csv, name="run_csv"),
    path("runs/<slug:run_id>/addresses.txt", views.run_addresses, name="run_addresses"),
]
