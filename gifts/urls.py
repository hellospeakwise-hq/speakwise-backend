"""URL routing for gifts app."""

from django.urls import path

from gifts import views

app_name = "gifts"

urlpatterns = [
    path("gifts/wallet/", views.SpeakerWalletView.as_view(), name="wallet"),
    path(
        "gifts/stellar/intent/",
        views.StellarGiftIntentView.as_view(),
        name="stellar-intent",
    ),
    path(
        "gifts/momo/intent/",
        views.MobileMoneyGiftIntentView.as_view(),
        name="momo-intent",
    ),
    path(
        "gifts/stellar/verify/",
        views.StellarGiftVerifyView.as_view(),
        name="stellar-verify",
    ),
    path(
        "gifts/stellar/status/<uuid:gift_id>/",
        views.StellarGiftStatusView.as_view(),
        name="stellar-status",
    ),
    path(
        "gifts/stellar/speakers/<str:identifier>/",
        views.SpeakerGiftOptionsView.as_view(),
        name="speaker-options",
    ),
    path("gifts/me/", views.SpeakerGiftListView.as_view(), name="my-gifts"),
]
