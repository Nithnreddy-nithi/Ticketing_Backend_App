from django.urls import path

from . import views

urlpatterns = [
    path("categories", views.CategoryListCreateView.as_view(), name="categories"),
    path("venues", views.VenueListCreateView.as_view(), name="venues"),
    path("venues/<uuid:venue_id>", views.VenueDetailView.as_view(), name="venue-detail"),
    path("events", views.EventListCreateView.as_view(), name="events"),
    path("events/<uuid:event_id>", views.EventDetailView.as_view(), name="event-detail"),
    path("events/<uuid:event_id>/publish", views.EventPublishView.as_view(), name="event-publish"),
    path("events/<uuid:event_id>/cancel", views.EventCancelView.as_view(), name="event-cancel"),
    path("events/<uuid:event_id>/shows", views.EventShowsView.as_view(), name="event-shows"),
    path("shows/<uuid:show_id>", views.ShowDetailView.as_view(), name="show-detail"),
    path("shows/<uuid:show_id>/publish", views.ShowPublishView.as_view(), name="show-publish"),
    path("shows/<uuid:show_id>/cancel", views.ShowCancelView.as_view(), name="show-cancel"),
]
