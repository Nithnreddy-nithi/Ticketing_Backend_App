"""Elasticsearch index definition for show documents (one document = one published show).

Field types decide what queries are possible:
  text     → analysed: split into words, lower-cased, stemmed → full-text search ("coldply" ~ "coldplay")
  keyword  → stored as one exact token → filters, sorting, aggregations ("Bengaluru")
  date / scaled_float / integer / boolean → range filters and sorting
  geo_point → distance filters (Phase 9)
"""

SETTINGS = {
    "number_of_shards": 1,        # small dataset: one shard is fastest; more shards = more overhead
    "number_of_replicas": 0,      # single-node dev cluster; production would use ≥ 1
    "refresh_interval": "1s",     # new documents become searchable within ~1 s (near-real-time)
    "analysis": {
        "normalizer": {
            # For keyword fields: "BENGALURU", "Bengaluru", "bengaluru" all match.
            "lowercase_ascii": {"type": "custom", "filter": ["lowercase", "asciifolding"]},
        },
    },
}

KEYWORD = {"type": "keyword"}
NORMALISED_KEYWORD = {"type": "keyword", "normalizer": "lowercase_ascii"}
MONEY = {"type": "scaled_float", "scaling_factor": 100}   # stored as integer paise: exact, compact

MAPPINGS = {
    # strict: a document with an unknown field is REJECTED instead of silently
    # creating a new field. Protects against "mapping explosion" from bad data.
    "dynamic": "strict",
    "properties": {
        "show_id": KEYWORD,
        "event_id": KEYWORD,
        "organizer_id": KEYWORD,
        "version": {"type": "long"},
        "event_version": {"type": "long"},
        "title": {"type": "text", "fields": {"raw": KEYWORD}},    # text for search, .raw for exact sort
        "performer": {"type": "text"},
        "description": {"type": "text", "analyzer": "english"},   # stemming: "touring" ~ "tour"
        "category": NORMALISED_KEYWORD,
        "venue": {
            "properties": {
                "id": KEYWORD,
                "name": {"type": "text", "fields": {"raw": KEYWORD}},
                "city": NORMALISED_KEYWORD,
                "capacity": {"type": "integer"},
            }
        },
        "location": {"type": "geo_point"},
        "starts_at": {"type": "date"},
        "ends_at": {"type": "date"},
        "high_demand": {"type": "boolean"},
        "min_price": MONEY,
        "max_price": MONEY,
        "currency": KEYWORD,
        "prices": {"properties": {"category_code": KEYWORD, "amount": MONEY}},
        "indexed_at": {"type": "date"},
    },
}
