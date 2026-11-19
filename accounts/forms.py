"""Admin forms for user accounts and roles with a plain-English permission editor."""
from __future__ import annotations

from django import forms
from django.contrib.auth.forms import AdminUserCreationForm, UserChangeForm
from django.contrib.auth.models import Group

from .models import User
from .permission_catalog import ACTIONS, build_catalog, summarize

ACCESS_NONE = "none"
ACCESS_TEAM = "team"
ACCESS_FULL = "full"

ACCESS_LEVELS = (
    (
        ACCESS_NONE,
        "No admin access",
        "Can't sign in to the admin site. Use this for people who only fill in forms or surveys.",
    ),
    (
        ACCESS_TEAM,
        "Team member",
        "Can use Applications, Profiles, Database, Dashboards and Tasks. You choose what they can change in the built-in editors.",
    ),
    (
        ACCESS_FULL,
        "Full access",
        "Can do everything, including managing other people's accounts and permissions.",
    ),
)
ACCESS_LABELS = {key: label for key, label, _hint in ACCESS_LEVELS}


def access_level_of(user) -> str:
    if user.is_superuser:
        return ACCESS_FULL
    if user.is_staff:
        return ACCESS_TEAM
    return ACCESS_NONE


class AccessLevelWidget(forms.RadioSelect):
    template_name = "accounts/widgets/access_level.html"

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        hints = {key: hint for key, _label, hint in ACCESS_LEVELS}
        current = str(value[0]) if isinstance(value, (list, tuple)) and value else str(value or "")
        context["widget"]["levels"] = [
            {
                "value": key,
                "label": label,
                "hint": hints[key],
                "checked": key == current,
                "id": f"{attrs.get('id', 'id_' + name)}_{index}",
            }
            for index, (key, label, _hint) in enumerate(ACCESS_LEVELS)
        ]
        return context


class PermissionMatrixWidget(forms.CheckboxSelectMultiple):
    """Areas x View/Add/Edit/Delete grid; the real checkboxes are one per Django permission."""

    template_name = "accounts/widgets/permission_matrix.html"

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        selected = {str(v) for v in (value or [])}
        areas, other = build_catalog()

        def model_rows(area):
            rows = []
            for row in area.models:
                cells = []
                for action, label in ACTIONS:
                    perm = row.perms.get(action)
                    cells.append({
                        "action": action,
                        "label": label,
                        "perm": perm,
                        "checked": perm is not None and str(perm.pk) in selected,
                    })
                rows.append({
                    "label": row.label,
                    "cells": cells,
                    "extra": [
                        {"perm": perm, "checked": str(perm.pk) in selected}
                        for perm in row.extra
                    ],
                })
            return rows

        def area_context(area):
            cells = []
            for action, label in ACTIONS:
                ids = area.ids_for(action)
                chosen = sum(1 for pk in ids if str(pk) in selected)
                cells.append({
                    "action": action,
                    "label": label,
                    "available": bool(ids),
                    "checked": bool(ids) and chosen == len(ids),
                    "mixed": 0 < chosen < len(ids),
                })
            all_ids = area.all_ids
            return {
                "key": area.key,
                "title": area.title,
                "description": area.description,
                "warning": area.warning,
                "cells": cells,
                "rows": model_rows(area),
                "selected_count": sum(1 for pk in all_ids if str(pk) in selected),
                "total": len(all_ids),
            }

        context["widget"]["areas"] = [area_context(area) for area in areas]
        context["widget"]["other"] = area_context(other) if other.models else None
        context["widget"]["actions"] = ACTIONS
        return context


class RolePickerWidget(forms.CheckboxSelectMultiple):
    template_name = "accounts/widgets/role_picker.html"

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        selected = {str(v) for v in (value or [])}
        roles = []
        for group in Group.objects.order_by("name").prefetch_related("permissions"):
            perm_ids = [perm.pk for perm in group.permissions.all()]
            roles.append({
                "pk": group.pk,
                "name": group.name,
                "checked": str(group.pk) in selected,
                "perm_ids": ",".join(str(pk) for pk in perm_ids),
                "summary": summarize(perm_ids),
                "member_count": group.user_set.count(),
            })
        context["widget"]["roles"] = roles
        return context


class AccessLevelFormMixin(forms.Form):
    """Replaces the is_staff / is_superuser checkboxes with one three-way choice."""

    access_level = forms.ChoiceField(
        label="Access level",
        choices=[(key, label) for key, label, _hint in ACCESS_LEVELS],
        widget=AccessLevelWidget,
    )

    # Set by UserAdmin.get_form so the form can stop people locking themselves out.
    request_user = None

    def _init_access_level(self, default):
        if "access_level" in self.fields:
            self.fields["access_level"].initial = (
                access_level_of(self.instance) if self.instance.pk else default
            )

    def clean(self):
        cleaned = super().clean()
        level = cleaned.get("access_level")
        requester = self.request_user
        if level is None or requester is None:
            return cleaned
        editing_self = self.instance.pk is not None and self.instance.pk == requester.pk
        if editing_self and requester.is_superuser and level != ACCESS_FULL:
            self.add_error(
                "access_level",
                "You can't remove your own full access. Ask another full-access admin to change it.",
            )
        if editing_self and "is_active" in cleaned and not cleaned["is_active"]:
            self.add_error("is_active", "You can't deactivate your own account.")
        if level == ACCESS_FULL and not requester.is_superuser and not self.instance.is_superuser:
            self.add_error("access_level", "Only full-access admins can give full access.")
        return cleaned

    def _apply_access_level(self):
        level = self.cleaned_data.get("access_level")
        if level is None:
            return
        self.instance.is_staff = level in (ACCESS_TEAM, ACCESS_FULL)
        self.instance.is_superuser = level == ACCESS_FULL


class AdminUserChangeForm(AccessLevelFormMixin, UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = User
        fields = "__all__"
        widgets = {
            "user_permissions": PermissionMatrixWidget,
            "groups": RolePickerWidget,
        }
        labels = {
            "groups": "Roles",
            "user_permissions": "Permissions",
            "is_active": "Account is active",
        }
        help_texts = {
            "is_active": "Turn this off to block sign-in without deleting the account or its history.",
            "groups": "",
            "user_permissions": "",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_access_level(ACCESS_TEAM)

    def save(self, commit=True):
        self._apply_access_level()
        return super().save(commit=commit)


class AdminUserAddForm(AccessLevelFormMixin, AdminUserCreationForm):
    class Meta(AdminUserCreationForm.Meta):
        model = User
        fields = ("email",)
        labels = {"is_active": "Account is active"}
        help_texts = {"is_active": "Turn this off to block sign-in without deleting the account or its history."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_access_level(ACCESS_TEAM)

    def save(self, commit=True):
        self._apply_access_level()
        return super().save(commit=commit)


class RoleAdminForm(forms.ModelForm):
    class Meta:
        model = Group
        fields = ("name", "permissions")
        widgets = {"permissions": PermissionMatrixWidget}
        labels = {"name": "Role name", "permissions": "What this role can do"}
        help_texts = {"name": "For example “Grader” or “Program coordinator”."}
