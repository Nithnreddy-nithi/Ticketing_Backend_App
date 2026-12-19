from django.urls import include, path
from ticketing_auth.views import WhoAmIView

urlpatterns = [
    path("", include("ticketing_common.health")),
    path("api/v1/auth/whoami", WhoAmIView.as_view(), name="whoami"),
    # Phase 10: path("api/v1/", include("booking.urls")),
]
