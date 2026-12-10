from django.urls import path

from payments.views import (
    razorpay_webhook,
    share_check_payment,
    share_pay_razorpay,
    share_pay_return,
)

urlpatterns = [
    path("webhooks/razorpay/", razorpay_webhook, name="razorpay_webhook"),
    path(
        "groups/<int:group_id>/shares/<int:share_id>/pay/razorpay/",
        share_pay_razorpay,
        name="share_pay_razorpay",
    ),
    path(
        "pay/return/<int:share_id>/",
        share_pay_return,
        name="share_pay_return",
    ),
    path(
        "groups/<int:group_id>/shares/<int:share_id>/pay/check/",
        share_check_payment,
        name="share_check_payment",
    ),
]
