# accounts/admin.py

import logging

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.http import Http404
from django.shortcuts import redirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.debug import sensitive_post_parameters
from django.utils.decorators import method_decorator
from django.contrib.auth.admin import GroupAdmin as DjangoGroupAdmin
from django.contrib.auth.models import Group
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from .forms import (
    ACCESS_FULL,
    ACCESS_LABELS,
    ACCESS_TEAM,
    AdminUserAddForm,
    AdminUserChangeForm,
    PermissionMatrixWidget,
    RoleAdminForm,
    RolePickerWidget,
    access_level_of,
)
from .models import User
from .permission_catalog import summarize

logger = logging.getLogger(__name__)


class RoleListFilter(admin.RelatedFieldListFilter):
    title = "role"


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    """
    Basic admin for your custom user model.
    Adjust fields if your User model differs.
    """

    model = User
    form = AdminUserChangeForm
    add_form = AdminUserAddForm
    change_form_template = "admin/accounts/user/change_form.html"
    add_form_template = "admin/accounts/user/change_form.html"
    filter_horizontal = ()
    readonly_fields = ("last_login", "date_joined")

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        # Lets the form stop people removing their own access.
        return type(form.__name__, (form,), {"request_user": request.user})

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "user_permissions":
            kwargs["widget"] = PermissionMatrixWidget
        elif db_field.name == "groups":
            kwargs["widget"] = RolePickerWidget
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # Skip the "+" related-object wrapper: it only works with <select> widgets.
        if db_field.name in ("groups", "user_permissions"):
            return self.formfield_for_manytomany(db_field, request, **kwargs)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("groups")

    def changelist_view(self, request, extra_context=None):
        extra_context = {"title": "Team accounts", **(extra_context or {})}
        return super().changelist_view(request, extra_context)

    @admin.display(description="Access", ordering="is_superuser")
    def access_badge(self, obj):
        level = access_level_of(obj)
        tone = {ACCESS_FULL: "green", ACCESS_TEAM: "info"}.get(level, "outline")
        return format_html('<span class="ce-work-badge ce-work-badge--{}">{}</span>', tone, ACCESS_LABELS[level])

    @admin.display(description="Roles")
    def role_names(self, obj):
        names = [group.name for group in obj.groups.all()]
        return ", ".join(names) if names else "—"

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        context["access_labels"] = ACCESS_LABELS
        if obj is not None:
            # The summary card shows the name, so the page heading stays short.
            context["title"] = "Account and permissions"
            context["subtitle"] = None
            context["access_level"] = access_level_of(obj)
            context["direct_permission_summary"] = summarize(obj.user_permissions.values_list("pk", flat=True))
        context["can_manage_roles"] = request.user.has_perm("auth.view_group")
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    @method_decorator(sensitive_post_parameters())
    def user_change_password(self, request, id, form_url=""):
        user = self.get_object(request, id)
        if user is None:
            raise Http404("User not found")
        if not self.has_change_permission(request, user):
            raise PermissionDenied

        if request.method == "POST":
            if not user.is_active or not user.email:
                self.message_user(request, "An active account with an email address is required.", messages.ERROR)
            else:
                reset_url = request.build_absolute_uri(reverse(
                    "password_reset_confirm",
                    kwargs={
                        "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
                        "token": default_token_generator.make_token(user),
                    },
                ))
                try:
                    sent = send_mail(
                        "Reset your Club Emprendo password",
                        render_to_string("emails/password_reset.txt", {"user": user, "reset_url": reset_url}),
                        settings.DEFAULT_FROM_EMAIL,
                        [user.email],
                        fail_silently=False,
                    )
                    if not sent:
                        raise RuntimeError("Email backend did not accept the message")
                except Exception:
                    logger.exception("Password reset email failed for user %s", user.pk)
                    self.message_user(request, "The reset email could not be sent. Please try again or check the email configuration.", messages.ERROR)
                else:
                    self.log_change(request, user, "Sent password reset email.")
                    self.message_user(request, f"Password reset email sent to {user.email}.", messages.SUCCESS)
                    return redirect("admin:accounts_user_change", user.pk)

        context = {
            **self.admin_site.each_context(request),
            "title": "Send password reset email",
            "opts": self.model._meta,
            "original": user,
        }
        return TemplateResponse(request, "admin/accounts/user/send_password_reset.html", context)
    list_display = ("display_name", "email", "access_badge", "role_names", "is_active", "last_login")
    list_display_links = ("display_name", "email")
    list_filter = ("is_staff", "is_superuser", "is_active", ("groups", RoleListFilter))
    ordering = ("email",)

    fieldsets = (
        ("Account details", {"fields": ("email", "password", "full_name", "first_name", "last_name")}),
        ("Access", {"fields": ("access_level", "is_active", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )

    add_fieldsets = (
        ("Account details", {
            "classes": ("wide",),
            "fields": (
                "email",
                "full_name",
                "first_name",
                "last_name",
                "password1",
                "password2",
            ),
        }),
        ("Access", {"fields": ("access_level", "is_active")}),
    )

    search_fields = ("email", "full_name", "first_name", "last_name")


admin.site.unregister(Group)


@admin.register(Group)
class RoleAdmin(DjangoGroupAdmin):
    """Django groups, presented as roles: a named set of permissions."""

    form = RoleAdminForm
    filter_horizontal = ()
    list_display = ("name", "member_count", "permission_summary")
    change_form_template = "admin/auth/group/change_form.html"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("permissions", "user_set")

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "permissions":
            kwargs["widget"] = PermissionMatrixWidget
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "permissions":
            return self.formfield_for_manytomany(db_field, request, **kwargs)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @admin.display(description="Members")
    def member_count(self, obj):
        return len(obj.user_set.all())

    @admin.display(description="What this role can do")
    def permission_summary(self, obj):
        phrases = summarize(perm.pk for perm in obj.permissions.all())
        if not phrases:
            return "No permissions yet"
        return format_html_join(mark_safe("<br>"), "{}", ((phrase,) for phrase in phrases))

    def changelist_view(self, request, extra_context=None):
        extra_context = {"title": "Roles", "subtitle": None, **(extra_context or {})}
        return super().changelist_view(request, extra_context)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        context["title"] = "New role" if add else "Edit role"
        if obj is not None:
            context["role_members"] = list(obj.user_set.order_by("email"))
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)
