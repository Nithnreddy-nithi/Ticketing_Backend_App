"""Input validation (shape, ranges, duplicates) and output formatting.

Rule of thumb: serializers check what can be decided from the REQUEST alone.
Anything that needs other rows, locks or the current state lives in services.py.
"""

from decimal import Decimal

from rest_framework import serializers

from .models import Category, Event, Show, Venue

CODE_FIELD = {"max_length": 30, "allow_blank": False}


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "slug", "name"]
        # ModelSerializer auto-adds a UniqueValidator for unique fields. It runs
        # SELECT ... WHERE slug = ? BEFORE the INSERT: a check-then-act race
        # (two requests both pass it). The DB UNIQUE constraint is the only
        # race-proof check; services.create_category turns it into 409.
        extra_kwargs = {"slug": {"validators": []}}


# ------------------------------------------------------------------ venues
class RowInputSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=10)
    seat_from = serializers.IntegerField(min_value=1, max_value=10_000)
    seat_to = serializers.IntegerField(min_value=1, max_value=10_000)

    def validate(self, attrs):
        if attrs["seat_to"] < attrs["seat_from"]:
            raise serializers.ValidationError("seat_to must be >= seat_from.")
        return attrs


class SectionInputSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=20)
    name = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    category_code = serializers.RegexField(r"^[A-Z0-9_]{2,30}$", help_text="e.g. PLATINUM, GOLD")
    rows = RowInputSerializer(many=True, allow_empty=False)

    def validate_rows(self, rows):
        labels = [r["label"] for r in rows]
        if len(labels) != len(set(labels)):
            raise serializers.ValidationError("Row labels must be unique within a section.")
        return rows


class VenueCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    city = serializers.CharField(max_length=100)
    address = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False, allow_null=True,
                                        min_value=Decimal("-90"), max_value=Decimal("90"))
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False, allow_null=True,
                                         min_value=Decimal("-180"), max_value=Decimal("180"))
    sections = SectionInputSerializer(many=True, allow_empty=False)

    def validate_sections(self, sections):
        codes = [s["code"] for s in sections]
        if len(codes) != len(set(codes)):
            raise serializers.ValidationError("Section codes must be unique within a venue.")
        return sections


class VenueSerializer(serializers.ModelSerializer):
    layout = serializers.SerializerMethodField()

    class Meta:
        model = Venue
        fields = ["id", "organizer_id", "name", "city", "address", "latitude", "longitude", "capacity",
                  "layout", "created_at"]

    def get_layout(self, venue):
        return venue.compact_layout()


class VenueSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = Venue
        fields = ["id", "name", "city", "capacity"]


# ------------------------------------------------------------------ events
class EventSerializer(serializers.ModelSerializer):
    category = CategorySerializer(read_only=True)

    class Meta:
        model = Event
        fields = ["id", "organizer_id", "category", "title", "description", "performer", "status",
                  "version", "published_at", "cancelled_at", "created_at", "updated_at"]


class EventCreateSerializer(serializers.Serializer):
    category_id = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all(), source="category")
    title = serializers.CharField(max_length=200)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    performer = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    # NOTE: no organizer_id field. The owner is ALWAYS the caller (token sub).
    # Accepting it from the body would let anyone create events "as" someone else.


class EventUpdateSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1, help_text="The version you last read (optimistic locking).")
    category_id = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all(), source="category",
                                                     required=False)
    title = serializers.CharField(max_length=200, required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    performer = serializers.CharField(max_length=200, required=False, allow_blank=True)

    def validate(self, attrs):
        if len(attrs) == 1:
            raise serializers.ValidationError("Nothing to update.")
        return attrs


# ------------------------------------------------------------------ shows
class PriceSerializer(serializers.Serializer):
    category_code = serializers.RegexField(r"^[A-Z0-9_]{2,30}$")
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))
    currency = serializers.CharField(read_only=True, default="INR")


def _prices_to_dict(prices):
    codes = [p["category_code"] for p in prices]
    if len(codes) != len(set(codes)):
        raise serializers.ValidationError("Each category may appear only once.")
    return {p["category_code"]: p["amount"] for p in prices}


class ShowSerializer(serializers.ModelSerializer):
    event_id = serializers.UUIDField(read_only=True)
    venue = VenueSummarySerializer(read_only=True)
    prices = PriceSerializer(many=True, read_only=True)

    class Meta:
        model = Show
        fields = ["id", "event_id", "venue", "starts_at", "ends_at", "status", "high_demand", "version",
                  "prices", "published_at", "cancelled_at"]


class ShowCreateSerializer(serializers.Serializer):
    venue_id = serializers.PrimaryKeyRelatedField(queryset=Venue.objects.all(), source="venue")
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    high_demand = serializers.BooleanField(default=False)
    prices = PriceSerializer(many=True, allow_empty=False)

    def validate_prices(self, prices):
        return _prices_to_dict(prices)

    def validate(self, attrs):
        if attrs["ends_at"] <= attrs["starts_at"]:
            raise serializers.ValidationError({"ends_at": "Must be after starts_at."})
        return attrs


class ShowUpdateSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    starts_at = serializers.DateTimeField(required=False)
    ends_at = serializers.DateTimeField(required=False)
    high_demand = serializers.BooleanField(required=False)
    prices = PriceSerializer(many=True, required=False, allow_empty=False)

    def validate_prices(self, prices):
        return _prices_to_dict(prices)
