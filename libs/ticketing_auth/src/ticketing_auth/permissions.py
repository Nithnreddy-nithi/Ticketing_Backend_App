"""Role and ownership permissions, matching docs/requirements.md §3.

Role checks (has_permission) answer "may this KIND of caller use this endpoint?".
Ownership (has_object_permission) answers "may THIS caller touch THIS object?".
Both are needed: an organizer may update events (role) but only their own (ownership).
"""

from rest_framework.permissions import BasePermission


class HasRole(BasePermission):
    roles: tuple[str, ...] = ()
    message = "Your role does not allow this action."

    def has_permission(self, request, view):
        user = request.user
        return bool(user and getattr(user, "is_authenticated", False) and getattr(user, "role", None) in self.roles)


class IsCustomer(HasRole):
    roles = ("customer",)
    message = "Only customers can do this."


class IsOrganizerOrAdmin(HasRole):
    roles = ("organizer", "admin")
    message = "Only organizers or administrators can do this."


class IsAdmin(HasRole):
    roles = ("admin",)
    message = "Administrator role required."


class IsOwnerOrAdmin(BasePermission):
    """Object-level: obj.<owner_field> must equal the caller's id; admins bypass.

    The view sets `owner_field = "organizer_id"` (Event Service) or
    "user_id" (Booking Service). DRF calls this from get_object(), so views
    must fetch objects through get_object() for it to run.
    """

    message = "You can only manage your own resources."

    def has_permission(self, request, view):
        return bool(request.user and getattr(request.user, "is_authenticated", False))

    def has_object_permission(self, request, view, obj):
        if getattr(request.user, "role", None) == "admin":
            return True
        owner_field = getattr(view, "owner_field", "organizer_id")
        return str(getattr(obj, owner_field, None)) == str(request.user.id)
