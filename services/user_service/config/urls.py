from django.urls import include, path

from tokens.views import jwks_view

urlpatterns = [
    path("", include("ticketing_common.health")),
    # Well-known URIs live at the root by convention (RFC 8615), not under /api/v1.
    path(".well-known/jwks.json", jwks_view, name="jwks"),
    path("api/v1/", include("accounts.urls")),
    path("api/v1/", include("tokens.urls")),
]
