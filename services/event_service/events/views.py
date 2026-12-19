"""HTTP layer. Thin: authenticate → authorise → validate → call ONE service → render.

Authorisation is two-step (ticketing_auth.permissions):
  role   (has_permission)        IsOrganizerOrAdmin: may this KIND of user create events?
  owner  (has_object_permission) IsOwnerOrAdmin:     may THIS user change THIS event?
Objects are always fetched through get_object(), which is what triggers the
owner check, and from visible_*() querysets, so other people's drafts are 404.
"""

from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ticketing_auth.permissions import IsAdmin, IsOrganizerOrAdmin, IsOwnerOrAdmin

from . import services
from .models import Category, Event, Show, Venue
from .serializers import (
    CategorySerializer,
    EventCreateSerializer,
    EventSerializer,
    EventUpdateSerializer,
    ShowCreateSerializer,
    ShowSerializer,
    ShowUpdateSerializer,
    VenueCreateSerializer,
    VenueSerializer,
)


# ------------------------------------------------------------------ categories
class CategoryListCreateView(generics.ListCreateAPIView):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    pagination_class = None  # a short reference list

    def get_permissions(self):
        return [AllowAny()] if self.request.method == "GET" else [IsAdmin()]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        category = services.create_category(**serializer.validated_data)
        return Response(CategorySerializer(category).data, status=status.HTTP_201_CREATED)


# ------------------------------------------------------------------ venues
class VenueListCreateView(APIView):
    permission_classes = [IsOrganizerOrAdmin]

    def get(self, request):
        qs = Venue.objects.order_by("name", "id")
        if request.user.role != "admin":
            qs = qs.filter(organizer_id=request.user.id)
        page = generics.GenericAPIView.pagination_class()
        results = page.paginate_queryset(qs, request, view=self)
        return page.get_paginated_response(VenueSerializer(results, many=True).data)

    def post(self, request):
        serializer = VenueCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        venue = services.create_venue(organizer_id=request.user.id, **serializer.validated_data)
        return Response(VenueSerializer(venue).data, status=status.HTTP_201_CREATED)


class VenueDetailView(generics.RetrieveAPIView):
    queryset = Venue.objects.all()
    serializer_class = VenueSerializer
    permission_classes = [AllowAny]
    lookup_url_kwarg = "venue_id"


# ------------------------------------------------------------------ events
class EventListCreateView(APIView):
    permission_classes = [IsOrganizerOrAdmin]

    def get(self, request):
        qs = Event.objects.select_related("category").order_by("-created_at", "id")
        if request.user.role != "admin":
            qs = qs.filter(organizer_id=request.user.id)
        if status_filter := request.query_params.get("status"):
            qs = qs.filter(status=status_filter)
        page = generics.GenericAPIView.pagination_class()
        results = page.paginate_queryset(qs, request, view=self)
        return page.get_paginated_response(EventSerializer(results, many=True).data)

    def post(self, request):
        serializer = EventCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event = services.create_event(organizer_id=request.user.id, **serializer.validated_data)
        return Response(EventSerializer(event).data, status=status.HTTP_201_CREATED)


class _EventObjectMixin:
    """get_object() from the caller's VISIBLE events, then the owner check for writes."""

    owner_field = "organizer_id"
    lookup_url_kwarg = "event_id"

    def get_queryset(self):
        return services.visible_events(self.request.user)

    def get_permissions(self):
        if self.request.method == "GET":
            return [AllowAny()]
        return [IsAuthenticated(), IsOwnerOrAdmin()]


class EventDetailView(_EventObjectMixin, generics.GenericAPIView):
    def get(self, request, event_id):
        return Response(EventSerializer(self.get_object()).data)

    def patch(self, request, event_id):
        event = self.get_object()
        serializer = EventUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        version = data.pop("version")
        event = services.update_event(event_id=event.id, expected_version=version, changes=data)
        return Response(EventSerializer(event).data)


class EventPublishView(_EventObjectMixin, generics.GenericAPIView):
    def post(self, request, event_id):
        event = services.publish_event(event_id=self.get_object().id)
        return Response(EventSerializer(event).data)


class EventCancelView(_EventObjectMixin, generics.GenericAPIView):
    def post(self, request, event_id):
        event = services.cancel_event(event_id=self.get_object().id)
        return Response(EventSerializer(event).data)


class EventShowsView(_EventObjectMixin, generics.GenericAPIView):
    def get(self, request, event_id):
        event = self.get_object()
        shows = services.visible_shows(request.user).filter(event=event).order_by("starts_at")
        return Response(ShowSerializer(shows, many=True).data)

    def post(self, request, event_id):
        event = self.get_object()
        serializer = ShowCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        show = services.create_show(event_id=event.id, **serializer.validated_data)
        return Response(ShowSerializer(show).data, status=status.HTTP_201_CREATED)


# ------------------------------------------------------------------ shows
class _ShowObjectMixin(_EventObjectMixin):
    lookup_url_kwarg = "show_id"

    def get_queryset(self):
        return services.visible_shows(self.request.user)


class ShowDetailView(_ShowObjectMixin, generics.GenericAPIView):
    def get(self, request, show_id):
        return Response(ShowSerializer(self.get_object()).data)

    def patch(self, request, show_id):
        show = self.get_object()
        serializer = ShowUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        version, prices = data.pop("version"), data.pop("prices", None)
        show = services.update_show(show_id=show.id, expected_version=version, changes=data, prices=prices)
        return Response(ShowSerializer(Show.objects.get(pk=show.id)).data)


class ShowPublishView(_ShowObjectMixin, generics.GenericAPIView):
    def post(self, request, show_id):
        show = services.publish_show(show_id=self.get_object().id)
        return Response(ShowSerializer(show).data)


class ShowCancelView(_ShowObjectMixin, generics.GenericAPIView):
    def post(self, request, show_id):
        show = services.cancel_show(show_id=self.get_object().id)
        return Response(ShowSerializer(get_object_or_404(Show, pk=show.id)).data)
