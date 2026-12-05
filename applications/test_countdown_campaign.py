from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from .countdown_campaign import CAMPAIGN_KEY, MESSAGES, recipient_snapshot, send_due_messages
from .models import CountdownCampaign, CountdownDelivery, FormGroup, GroupParticipantList


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", COUNTDOWN_CRON_TOKEN="test-secret")
class CountdownCampaignTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(email="admin@example.com", password="password")
        self.client.force_login(user)

    def test_pdf_dates_exclude_november_30_and_test_sends_six_separate_messages(self):
        self.assertEqual(len(MESSAGES), 6)
        self.assertEqual(MESSAGES[0]["key"], "2026-12-07")
        self.assertEqual(MESSAGES[-1]["key"], "2027-01-11")
        response = self.client.post(reverse("admin_countdown_campaign"), {
            "action": "test", "test_email": "me@example.com",
        }, follow=True)
        self.assertContains(response, "Sent 6 separate test emails")
        self.assertEqual(len(mail.outbox), 6)
        self.assertTrue(all(email.to == ["me@example.com"] for email in mail.outbox))
        self.assertTrue(all(email.subject.startswith("[PRUEBA]") for email in mail.outbox))
        self.assertEqual(CountdownDelivery.objects.count(), 0)

    def test_activation_snapshots_selected_participants_in_both_roles(self):
        group = FormGroup.objects.create(number=987, start_day=18, start_month="Enero", end_month="Mayo", year=2027)
        GroupParticipantList.objects.create(
            group=group,
            mentoras_sheet_rows=[["", "Activa", "", "A", "", "one@example.com"], ["", "Cambio de Grupo", "", "B", "", "skip@example.com"]],
            emprendedoras_sheet_rows=[["", "No Capacitacion", "", "C", "", "TWO@EXAMPLE.COM"], ["", "Activa", "", "D", "", "one@example.com"]],
        )
        self.assertEqual(recipient_snapshot([987]), ["one@example.com", "two@example.com"])
        response = self.client.post(reverse("admin_countdown_campaign"), {
            "action": "activate", "groups": ["987"], "send_hour": "9",
        }, follow=True)
        self.assertContains(response, "Scheduled six emails for 2 unique addresses")
        campaign = CountdownCampaign.objects.get(key=CAMPAIGN_KEY)
        self.assertEqual(campaign.recipient_emails, ["one@example.com", "two@example.com"])

    def test_activation_keeps_pdf_schedule_even_if_group_date_differs(self):
        group = FormGroup.objects.create(number=988, start_day=8, start_month="Febrero", end_month="Mayo", year=2027)
        GroupParticipantList.objects.create(group=group, mentoras_sheet_rows=[["", "Activa", "", "A", "", "one@example.com"]])
        response = self.client.post(reverse("admin_countdown_campaign"), {
            "action": "activate", "groups": ["988"], "send_hour": "9",
        }, follow=True)
        self.assertContains(response, "Scheduled six emails for 1 unique addresses")
        self.assertTrue(CountdownCampaign.objects.get(key=CAMPAIGN_KEY).is_active)

    @override_settings(COUNTDOWN_CRON_TOKEN="")
    def test_activation_waits_for_scheduler_connection(self):
        response = self.client.post(reverse("admin_countdown_campaign"), {
            "action": "activate", "groups": ["18"], "send_hour": "9",
        }, follow=True)
        self.assertContains(response, "Scheduled delivery is not connected yet")
        self.assertFalse(CountdownCampaign.objects.get(key=CAMPAIGN_KEY).is_active)

    @override_settings(COUNTDOWN_CRON_TOKEN="test-secret")
    def test_scheduler_hook_requires_secret(self):
        url = reverse("run_countdown_campaign")
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertEqual(self.client.post(url, HTTP_X_COUNTDOWN_TOKEN="wrong").status_code, 403)
        self.assertContains(self.client.post(url, HTTP_X_COUNTDOWN_TOKEN="test-secret"), "Sent 0")

    @patch("applications.countdown_campaign.send_message", return_value=1)
    def test_due_dispatch_is_date_limited_and_idempotent(self, send):
        campaign = CountdownCampaign.objects.create(key=CAMPAIGN_KEY, is_active=True, recipient_emails=["one@example.com"])
        bogota = ZoneInfo("America/Bogota")
        self.assertEqual(send_due_messages(datetime(2026, 12, 7, 8, 59, tzinfo=bogota)), 0)
        self.assertEqual(send_due_messages(datetime(2026, 12, 7, 9, 0, tzinfo=bogota)), 1)
        self.assertEqual(send_due_messages(datetime(2026, 12, 7, 10, 0, tzinfo=bogota)), 0)
        self.assertEqual(send_due_messages(datetime(2026, 12, 14, 9, 0, tzinfo=bogota)), 1)
        self.assertEqual(send_due_messages(datetime(2026, 12, 15, 9, 0, tzinfo=bogota)), 0)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(CountdownDelivery.objects.filter(campaign=campaign).count(), 2)

    def test_live_batch_hides_addresses_and_records_every_recipient(self):
        CountdownCampaign.objects.create(
            key=CAMPAIGN_KEY, is_active=True,
            recipient_emails=[f"person{i}@example.com" for i in range(41)],
        )
        now = datetime(2026, 12, 7, 9, 0, tzinfo=ZoneInfo("America/Bogota"))
        self.assertEqual(send_due_messages(now), 41)
        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(all(email.to == [] for email in mail.outbox))
        self.assertEqual([len(email.bcc) for email in mail.outbox], [40, 1])
        self.assertEqual(CountdownDelivery.objects.count(), 41)
        self.assertEqual(send_due_messages(now), 0)
