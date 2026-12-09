from django.contrib.auth import login
from django.contrib.auth.views import RedirectURLMixin
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import FormView

from .forms import SignupForm
from .services import register_user


def home(request):
    if request.user.is_authenticated:
        return redirect("chat:group_list")
    return render(request, "home.html")


@method_decorator(sensitive_post_parameters("password1", "password2"), name="dispatch")
class SignupView(RedirectURLMixin, FormView):
    template_name = "accounts/signup.html"
    extra_context = {"heading": "Sign up"}
    form_class = SignupForm
    next_page = reverse_lazy("chat:group_list")

    def get_context_data(self, **kwargs):
        return super().get_context_data(next=self.get_redirect_url(), **kwargs)

    def form_valid(self, form):
        user = register_user(form)
        if user is None:
            return self.form_invalid(form)
        login(self.request, user)
        return redirect(self.get_success_url())
