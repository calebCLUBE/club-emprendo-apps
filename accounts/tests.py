import re
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class AdminPasswordResetTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin@example.com", "Admin-password-739!")
        self.user = get_user_model().objects.create_user("person@example.com", "Original-password-739!")
        self.client.force_login(self.admin)
        self.url = reverse("admin:auth_user_password_change", args=[self.user.pk])

    def test_user_list_links_names_and_emails_and_shows_filter_choices(self):
        response = self.client.get(reverse("admin:accounts_user_changelist"))
        change_url = reverse("admin:accounts_user_change", args=[self.user.pk])
        self.assertContains(response, f'<a href="{change_url}">{self.user.email}</a>', count=2, html=True)
        self.assertContains(response, "By staff status")
        self.assertContains(response, "?is_active__exact=0")

    def test_account_page_links_to_email_reset_and_get_does_not_send(self):
        response = self.client.get(reverse("admin:accounts_user_change", args=[self.user.pk]))
        self.assertContains(response, "Send password reset email")
        self.assertContains(self.client.get(self.url), self.user.email)
        self.assertEqual(len(mail.outbox), 0)

    def test_email_link_changes_only_target_password_and_cannot_be_reused(self):
        original_password = self.user.password
        response = self.client.post(self.url, secure=True)
        self.assertRedirects(response, reverse("admin:accounts_user_change", args=[self.user.pk]))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, original_password)
        link = re.search(r"https://[^\s]+", mail.outbox[0].body).group()
        self.assertEqual(urlsplit(link).netloc, "testserver")
        visitor = Client()
        response = visitor.get(urlsplit(link).path, follow=True)
        self.assertContains(response, "Choose a new password")
        confirm_path = response.request["PATH_INFO"]
        response = visitor.post(confirm_path, {
            "new_password1": "New-password-4829!",
            "new_password2": "New-password-4829!",
        })
        self.assertRedirects(response, reverse("password_reset_complete"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("New-password-4829!"))
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password("Admin-password-739!"))
        self.assertContains(Client().get(urlsplit(link).path), "invalid or has expired")

    def test_accounts_without_a_password_can_set_one(self):
        self.user.set_unusable_password()
        self.user.save()
        self.client.post(self.url)
        self.assertEqual(len(mail.outbox), 1)
        link = re.search(r"http://[^\s]+", mail.outbox[0].body).group()
        self.assertContains(Client().get(urlsplit(link).path, follow=True), "Choose a new password")

    def test_staff_without_change_permission_cannot_send(self):
        staff = get_user_model().objects.create_user("staff@example.com", "Staff-password-739!", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.post(self.url).status_code, 403)
        self.assertEqual(len(mail.outbox), 0)

    def test_staff_with_change_permission_can_send(self):
        staff = get_user_model().objects.create_user("staff@example.com", "Staff-password-739!", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="accounts", codename="change_user"))
        self.client.force_login(staff)
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.assertEqual(len(mail.outbox), 1)

    def test_inactive_account_does_not_send(self):
        self.user.is_active = False
        self.user.save()
        self.assertContains(self.client.post(self.url), "An active account")
        self.assertEqual(len(mail.outbox), 0)

    @patch("accounts.admin.send_mail", side_effect=OSError("SMTP unavailable"))
    def test_email_failure_is_reported_without_changing_password(self, send):
        original_password = self.user.password
        with self.assertLogs("accounts.admin", level="ERROR"):
            response = self.client.post(self.url)
        self.assertContains(response, "The reset email could not be sent")
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, original_password)

    def test_csrf_is_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(self.url).status_code, 403)
        self.assertEqual(len(mail.outbox), 0)


class AdminAccessEditorTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import Group

        User = get_user_model()
        self.admin = User.objects.create_superuser("admin@example.com", "Admin-password-739!")
        self.user = User.objects.create_user("person@example.com", "Person-password-739!", full_name="Pat Person")
        self.role = Group.objects.create(name="Grader")
        self.role.permissions.add(Permission.objects.get(codename="change_applicationgradingconfig"))
        self.view_forms = Permission.objects.get(codename="view_formdefinition")
        self.client.force_login(self.admin)

    def change_url(self, user):
        return reverse("admin:accounts_user_change", args=[user.pk])

    def post_change(self, user, **overrides):
        data = {
            "email": user.email,
            "full_name": user.full_name,
            "first_name": "",
            "last_name": "",
            "access_level": "team",
            "is_active": "on",
            "_save": "Save",
        }
        data.update(overrides)
        return self.client.post(self.change_url(user), {k: v for k, v in data.items() if v is not None})

    def test_page_shows_access_levels_roles_and_plain_english_permissions(self):
        response = self.client.get(self.change_url(self.user))
        self.assertContains(response, "Access level")
        self.assertContains(response, 'name="access_level" value="team"')
        self.assertContains(response, "Grader")
        self.assertContains(response, "Application forms")
        self.assertContains(response, f'name="user_permissions" value="{self.view_forms.pk}"')
        self.assertNotContains(response, "Choose all user permissions")

    def test_saving_sets_staff_flags_roles_and_permissions(self):
        response = self.post_change(self.user, groups=[self.role.pk], user_permissions=[self.view_forms.pk])
        self.assertRedirects(response, reverse("admin:accounts_user_changelist"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_staff)
        self.assertFalse(self.user.is_superuser)
        self.assertEqual(list(self.user.groups.all()), [self.role])
        self.assertEqual(list(self.user.user_permissions.all()), [self.view_forms])
        self.assertTrue(self.user.has_perm("applications.change_applicationgradingconfig"))

        self.post_change(self.user, access_level="full")
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_staff and self.user.is_superuser)

        self.post_change(self.user, access_level="none")
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_staff or self.user.is_superuser)

    def test_cannot_remove_own_full_access_or_deactivate_self(self):
        response = self.post_change(self.admin, access_level="team")
        self.assertContains(response, "You can&#x27;t remove your own full access")
        response = self.post_change(self.admin, access_level="full", is_active=None)
        self.assertContains(response, "You can&#x27;t deactivate your own account")
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_superuser and self.admin.is_active)

    def test_only_full_access_admins_can_grant_full_access(self):
        manager = get_user_model().objects.create_user("manager@example.com", "Manager-password-739!", is_staff=True)
        manager.user_permissions.add(*Permission.objects.filter(content_type__app_label="accounts", codename__in=["view_user", "change_user"]))
        self.client.force_login(manager)
        response = self.post_change(self.user, access_level="full")
        self.assertContains(response, "Only full-access admins can give full access.")
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser)

    def test_add_user_uses_access_level(self):
        response = self.client.post(reverse("admin:accounts_user_add"), {
            "email": "new@example.com",
            "full_name": "New Person",
            "first_name": "",
            "last_name": "",
            "password1": "Brand-new-password-739!",
            "password2": "Brand-new-password-739!",
            "access_level": "team",
            "is_active": "on",
        })
        new_user = get_user_model().objects.get(email="new@example.com")
        self.assertRedirects(response, self.change_url(new_user))
        self.assertTrue(new_user.is_staff)
        self.assertFalse(new_user.is_superuser)

    def test_role_pages_use_the_permission_grid(self):
        self.user.groups.add(self.role)
        listing = self.client.get(reverse("admin:auth_group_changelist"))
        self.assertContains(listing, "Grading setup: edit")
        page = self.client.get(reverse("admin:auth_group_change", args=[self.role.pk]))
        self.assertContains(page, "What this role can do")
        self.assertContains(page, "Pat Person")
        response = self.client.post(reverse("admin:auth_group_change", args=[self.role.pk]), {
            "name": "Grader",
            "permissions": [self.view_forms.pk],
            "_save": "Save",
        })
        self.assertRedirects(response, reverse("admin:auth_group_changelist"))
        self.assertEqual(list(self.role.permissions.all()), [self.view_forms])

    def test_user_list_shows_access_and_roles(self):
        self.user.is_staff = True
        self.user.save()
        self.user.groups.add(self.role)
        response = self.client.get(reverse("admin:accounts_user_changelist"))
        self.assertContains(response, "Team member")
        self.assertContains(response, "Full access")
        self.assertContains(response, "Manage roles")
