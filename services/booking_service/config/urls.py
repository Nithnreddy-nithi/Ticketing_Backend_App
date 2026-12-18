from django.urls import include, path

urlpatterns = [
    path("", include("ticketing_common.health")),
    # Phase 10: path("api/v1/", include("booking.urls")),
]
