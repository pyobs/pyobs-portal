"""
URL configuration for pyobs_portal project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.contrib import admin
from django.urls import path, include
from django.http import HttpResponsePermanentRedirect
from django.templatetags.static import static
from pyobs_auth.views import admin_login
from rest_framework.authtoken import views


def _favicon(request):
    # static() includes the URL prefix (FORCE_SCRIPT_NAME), a literal "/static/..." would not.
    return HttpResponsePermanentRedirect(static("img/favicon.ico"))


urlpatterns = [
    path("admin/login/", admin_login),
    path("admin/", admin.site.urls),
    path("api/", include("pyobs_portal.api.urls")),
    path("api/instruments/", include("pyobs_portal.instruments.urls")),
    path("api-token-auth/", views.obtain_auth_token),
    # also without the frontend: the admin needs it once password logins are off
    path("accounts/keycloak/", include("pyobs_auth.urls")),
]

if settings.FRONTEND_ENABLED:
    urlpatterns += [
        # Browsers request this at the site root regardless of STATIC_URL; redirect rather than
        # duplicate static-serving machinery. Only present with the frontend app itself, since
        # that's what collects this icon into STATIC_ROOT.
        path("favicon.ico", _favicon),
        path("", include("pyobs_portal.frontend.urls")),
    ]
