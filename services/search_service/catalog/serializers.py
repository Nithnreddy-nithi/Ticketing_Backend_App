from rest_framework import serializers

# Elasticsearch refuses from + size > 10,000 (index.max_result_window): deep
# offset paging is expensive because every shard must collect from+size hits.
# Phase 9 adds search_after for deep, cheap pagination.
MAX_WINDOW = 10_000


class SearchParamsSerializer(serializers.Serializer):
    q = serializers.CharField(required=False, allow_blank=True, max_length=200, trim_whitespace=True)
    city = serializers.CharField(required=False, max_length=100)
    category = serializers.CharField(required=False, max_length=50)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=100, default=20)
    offset = serializers.IntegerField(required=False, min_value=0, default=0)

    def validate(self, attrs):
        if attrs["offset"] + attrs["limit"] > MAX_WINDOW:
            raise serializers.ValidationError(f"offset + limit must be <= {MAX_WINDOW}.")
        return attrs
