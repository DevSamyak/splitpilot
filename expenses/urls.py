from django.urls import path

from . import views

app_name = "expenses"
urlpatterns = [
    path("groups/<int:group_id>/expenses/", views.dashboard, name="dashboard"),
    path("groups/<int:group_id>/expenses/new/", views.expense_new, name="expense_new"),
    path("groups/<int:group_id>/expenses/<int:expense_id>/cancel/", views.expense_cancel, name="expense_cancel"),
    path("groups/<int:group_id>/expenses/<int:expense_id>/qr/", views.expense_qr, name="expense_qr"),
]
