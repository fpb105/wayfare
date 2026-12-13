from django.urls import path

from . import views

urlpatterns = [
    path("after_login", views.after_login, name="after_login"),
    path("profile", views.profile, name="profile"),
    path("make_profile", views.edit_profile, name="edit_profile"),
    path("search", views.search, name="search"),
    path("form_validate", views.form_validate, name="form_validate"),
    path("build_flights_url", views.build_flights_url, name="build_flights_url"),
    path("api/airports/search", views.airport_search, name="airport_search"),
]
