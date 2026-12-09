from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path

from .views import SignupView

urlpatterns = [
    path("signup/", SignupView.as_view(), name="signup"),
    path("login/", LoginView.as_view(extra_context={"heading": "Log in"}), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
]
