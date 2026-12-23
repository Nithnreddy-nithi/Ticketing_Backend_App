from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from ticketing_common.errors import ApiError

from .es import alias, get_client, is_transient
from .query import build_search, hit_to_result
from .serializers import SearchParamsSerializer


class SearchUnavailable(ApiError):
    status_code = 503
    default_code = "search_unavailable"
    default_detail = "Search is temporarily unavailable. Please retry."


class SearchView(APIView):
    """GET /api/v1/search?q=coldplay&city=bengaluru&category=music&limit=20&offset=0

    Public: browsing events needs no account (explicit opt-out of the
    service's secure-by-default IsAuthenticated)."""

    permission_classes = [AllowAny]

    def get(self, request):
        params = SearchParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        body = build_search(
            q=params.validated_data.get("q") or None,
            city=params.validated_data.get("city"),
            category=params.validated_data.get("category"),
            limit=params.validated_data["limit"],
            offset=params.validated_data["offset"],
        )
        try:
            resp = get_client().search(index=alias(), **body)
        except Exception as exc:
            if is_transient(exc):
                raise SearchUnavailable() from exc
            raise
        return Response({
            "count": resp["hits"]["total"]["value"],
            "limit": body["size"],
            "offset": body["from"],
            "took_ms": resp.get("took"),
            "results": [hit_to_result(h) for h in resp["hits"]["hits"]],
        })
