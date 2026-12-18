from django.urls import include, path

urlpatterns = [
    path("", include("ticketing_common.health")),
    # Phase 6: path("api/v1/", include("events.urls")),
]
