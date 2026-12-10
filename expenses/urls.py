from django.urls import path

from . import views

app_name = "expenses"
urlpatterns = [
    path("groups/<int:group_id>/expenses/", views.dashboard, name="dashboard"),
    path("groups/<int:group_id>/expenses/partial/", views.dashboard_partial, name="dashboard_partial"),
    path("groups/<int:group_id>/expenses/new/", views.expense_new, name="expense_new"),
    path("groups/<int:group_id>/expenses/preview/<uuid:request_id>/", views.expense_preview, name="expense_preview"),
    path("groups/<int:group_id>/expenses/confirm/", views.expense_confirm, name="expense_confirm"),
    path("groups/<int:group_id>/expenses/drafts/<uuid:request_id>/qr/", views.draft_qr, name="draft_qr"),
    path("groups/<int:group_id>/expenses/<int:expense_id>/cancel/", views.expense_cancel, name="expense_cancel"),
    path("groups/<int:group_id>/expenses/<int:expense_id>/qr/", views.expense_qr, name="expense_qr"),
]
