from django.urls import path

from . import views

urlpatterns = [
    path("auth/register", views.RegisterView.as_view(), name="register"),
    path("users/me", views.MeView.as_view(), name="me"),
    path("users/me/password", views.PasswordChangeView.as_view(), name="password-change"),
    path("admin/users", views.AdminUserListView.as_view(), name="admin-users"),
    path("admin/users/<uuid:user_id>", views.AdminUserDetailView.as_view(), name="admin-user-detail"),
    path("admin/users/<uuid:user_id>/role", views.AdminUserRoleView.as_view(), name="admin-user-role"),
]
