"""One URL table: Django's auth views, the three health-mcp pages, and the admin."""

from __future__ import annotations

from pathlib import Path

import django
from django.contrib import admin
from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path
from django.views.static import serve

from . import views

urlpatterns = [
    path("", views.root),
    path("healthz", views.healthz),
    path("static/app.css", views.stylesheet),
    path(
        "static/admin/<path:path>",
        serve,
        {"document_root": Path(django.__file__).parent / "contrib/admin/static/admin"},
    ),
    path(
        "accounts/login/",
        LoginView.as_view(template_name="registration/login.html"),
        name="login",
    ),
    path("accounts/logout/", LogoutView.as_view(), name="logout"),
    path("settings", views.settings_page),
    path("sources", views.sources_page),
    path("tokens", views.tokens_page),
    path("admin/", admin.site.urls),
]
