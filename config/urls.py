from django.conf import settings
from django.urls import include, path

urlpatterns = [
    path("accounts/", include("allauth.urls")),
    path("", include("wayfare.urls")),
]

if settings.ADMIN_ENABLED is True:
    from django.contrib import admin
    urlpatterns += [path("admin/", admin.site.urls)]
