"""Elasticsearch client, index bootstrap and error classification.

Index naming (prepares Phase 9's zero-downtime reindex):
    alias  "shows"  ──points to──►  concrete index "shows_v1"
Every read and write uses the ALIAS. Later we build "shows_v2" in the background
and atomically move the alias; clients never notice.
"""

import logging
from functools import lru_cache

from django.conf import settings
from elastic_transport import ConnectionError as TransportConnectionError
from elastic_transport import ConnectionTimeout
from elasticsearch import ApiError, BadRequestError, Elasticsearch

from .mapping import MAPPINGS, SETTINGS

logger = logging.getLogger(__name__)
TRANSIENT_STATUS = {429, 502, 503, 504}   # overloaded / gateway / unavailable: retry later


def alias() -> str:
    return settings.SEARCH_INDEX_ALIAS


def first_index() -> str:
    return f"{alias()}_v1"


@lru_cache(maxsize=1)
def get_client() -> Elasticsearch:
    # Short timeouts, no client-side retries: our consumer decides how to retry
    # (TransientError), and the search API should fail fast with a clear 503.
    return Elasticsearch(settings.ELASTICSEARCH_URL, request_timeout=5, max_retries=0, retry_on_timeout=False)


def ensure_index(es=None) -> bool:
    """Create the first index + alias if the alias doesn't exist. Idempotent and
    race-safe: two processes starting together → one creates, the other gets
    'resource_already_exists' and carries on. Returns True if it created."""
    es = es or get_client()
    if es.indices.exists_alias(name=alias()):
        return False
    try:
        es.indices.create(
            index=first_index(), settings=SETTINGS, mappings=MAPPINGS,
            aliases={alias(): {"is_write_index": True}},
        )
        logger.info("created search index", extra={"index": first_index(), "alias": alias()})
        return True
    except BadRequestError as exc:
        if getattr(exc, "error", "") == "resource_already_exists_exception":
            return False
        raise


def is_transient(exc: Exception) -> bool:
    """Outage-type failures (retry with back-off) vs. bugs / bad data (don't)."""
    if isinstance(exc, (TransportConnectionError, ConnectionTimeout)):
        return True
    return isinstance(exc, ApiError) and getattr(exc, "status_code", None) in TRANSIENT_STATUS
