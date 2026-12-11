from django.contrib import admin
from django.urls import include, path

from accounts.views import home

urlpatterns = [
    path("", home, name="home"),
    path("", include("accounts.urls")),
    path("", include("chat.urls")),
    path("", include("payments.urls")),
    path("", include("expenses.urls")),
    path("", include("agent.urls")),
    path("admin/", admin.site.urls),
]
