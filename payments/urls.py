from django.urls import path

from payments.views import razorpay_webhook

urlpatterns = [
    path("webhooks/razorpay/", razorpay_webhook, name="razorpay_webhook"),
]
