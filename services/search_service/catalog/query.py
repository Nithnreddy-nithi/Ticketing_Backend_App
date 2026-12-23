"""Translate search parameters into an Elasticsearch query (pure function, unit-testable).

    bool
     ├─ must:   what the user typed   → SCORED (relevance)
     └─ filter: hard constraints     → NOT scored, CACHED by Elasticsearch, cheap
"""

SEARCH_FIELDS = [
    "title^3",          # ^3 = a match in the title counts 3× more than in the description
    "performer^2",
    "venue.name",
    "description",
]


def build_search(*, q: str | None, city: str | None, category: str | None, limit: int, offset: int) -> dict:
    filters = [
        # Only shows that haven't started. "now" is evaluated by Elasticsearch;
        # rounding to the minute ("now/m") lets ES cache this filter for a minute.
        {"range": {"starts_at": {"gte": "now/m"}}},
    ]
    if city:
        filters.append({"term": {"venue.city": city}})       # keyword + lowercase normalizer: case-insensitive
    if category:
        filters.append({"term": {"category": category}})

    if q:
        must = [{
            "multi_match": {
                "query": q,
                "fields": SEARCH_FIELDS,
                "type": "best_fields",       # score = the best matching field
                "fuzziness": "AUTO",         # tolerate typos: "coldply" still finds "Coldplay"
                "operator": "and",           # every word must match somewhere ("coldplay bengaluru" narrows)
            }
        }]
        sort = ["_score", {"starts_at": "asc"}]          # most relevant first, then soonest
    else:
        must = [{"match_all": {}}]
        sort = [{"starts_at": "asc"}, {"show_id": "asc"}]  # browsing: soonest first; show_id = stable tiebreak

    return {
        "query": {"bool": {"must": must, "filter": filters}},
        "sort": sort,
        "from": offset,
        "size": limit,
        "track_total_hits": True,          # exact count (ES stops counting at 10,000 by default)
        "_source": ["show_id", "event_id", "title", "performer", "category", "venue", "starts_at",
                    "ends_at", "min_price", "max_price", "currency", "high_demand"],
    }


def hit_to_result(hit: dict) -> dict:
    src = hit["_source"]
    return {
        "show_id": src["show_id"],
        "event_id": src["event_id"],
        "title": src.get("title"),
        "performer": src.get("performer"),
        "category": src.get("category"),
        "venue": {"name": src.get("venue", {}).get("name"), "city": src.get("venue", {}).get("city")},
        "starts_at": src.get("starts_at"),
        "ends_at": src.get("ends_at"),
        "price_from": src.get("min_price"),
        "currency": src.get("currency"),
        "high_demand": src.get("high_demand"),
        "score": hit.get("_score"),
    }
