from django.urls import include, path

urlpatterns = [
    path("", include("ticketing_common.health")),
    # Phase 8: path("api/v1/", include("search.urls")),
]
