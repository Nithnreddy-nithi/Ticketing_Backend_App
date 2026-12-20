"""Account use-cases. Views stay thin: parse -> call one function here -> render.

Keeping the logic here (not in serializers.save() or views) means the same
rules apply whether the caller is an API view, a management command or a test.
"""

import logging

from django.contrib.auth import password_validation
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers, status
from ticketing_common.errors import ApiError

from django.utils import timezone
from ticketing_events.outbox import record_event

from tokens.revocation import revoke_all_sessions

from .models import Role, User, normalize_email

logger = logging.getLogger(__name__)


class EmailAlreadyRegistered(ApiError):
    status_code = status.HTTP_409_CONFLICT
    default_code = "email_taken"
    default_detail = "An account with this email already exists."


class CannotModifySelf(ApiError):
    status_code = status.HTTP_409_CONFLICT
    default_code = "cannot_modify_self"
    default_detail = "Administrators cannot change their own role or status."


class InvalidCurrentPassword(ApiError):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "invalid_current_password"
    default_detail = "Current password is incorrect."


def register_user(*, email: str, password: str, full_name: str = "") -> User:
    """Create a customer account.

    No "SELECT ... WHERE email = ?" pre-check: two concurrent registrations
    could both pass it and then both INSERT. The UNIQUE constraint is the
    only check that cannot race, so we INSERT and translate the violation.
    The savepoint (atomic) keeps an outer transaction usable after the error.
    """
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                email=normalize_email(email), password=password, full_name=full_name, role=Role.CUSTOMER
            )
    except IntegrityError as exc:
        raise EmailAlreadyRegistered() from exc
    logger.info("user registered", extra={"user_id": str(user.pk)})
    return user


def change_password(*, user: User, current_password: str, new_password: str) -> None:
    if not user.check_password(current_password):
        raise InvalidCurrentPassword()
    try:
        password_validation.validate_password(new_password, user=user)
    except DjangoValidationError as exc:
        # Django's ValidationError is not a DRF exception: unconverted it
        # becomes a 500. Translate it into the standard 400 shape.
        raise serializers.ValidationError({"new_password": list(exc.messages)}) from exc
    with transaction.atomic():
        user.set_password(new_password)
        user.save(update_fields=["password", "updated_at"])
        # Anyone holding the old password may also hold tokens: kill them all.
        revoke_all_sessions(user, reason="password_changed")


def set_user_active(*, actor: User, target_id, is_active: bool) -> User:
    with transaction.atomic():
        # Row lock: two admins toggling the same user serialise here.
        target = User.objects.select_for_update().get(pk=target_id)
        if target.pk == actor.pk:
            raise CannotModifySelf()
        if target.is_active == is_active:
            return target  # idempotent no-op: no revocation, no event
        target.is_active = is_active
        target.save(update_fields=["is_active", "updated_at"])
        if not is_active:
            revoke_all_sessions(target, reason="deactivated")
            # Booking listens for this to release the user's active seat holds (Phase 13).
            record_event(
                "user.deactivated",
                aggregate_type="user",
                aggregate_id=target.pk,
                aggregate_version=int(timezone.now().timestamp()),
                payload={"user_id": str(target.pk)},
            )
    logger.info("user status changed", extra={"user_id": str(target.pk), "is_active": is_active})
    return target


def change_role(*, actor: User, target_id, role: str) -> User:
    with transaction.atomic():
        target = User.objects.select_for_update().get(pk=target_id)
        if target.pk == actor.pk:
            # Also guarantees at least one admin always remains: the actor.
            raise CannotModifySelf()
        if target.role == role:
            return target
        target.role = role
        target.save(update_fields=["role", "updated_at"])
        # The old role is baked into every outstanding access token. Without
        # this, a demoted organizer keeps organizer powers until expiry.
        revoke_all_sessions(target, reason="role_changed")
    logger.info("user role changed", extra={"user_id": str(target.pk), "role": role})
    return target
