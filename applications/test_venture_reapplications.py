from datetime import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from applications.models import (
    Answer,
    Application,
    ApplicationDraft,
    Choice,
    FormDefinition,
    FormGroup,
    Question,
)


class VentureReapplicationReportTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            email="venture-report@example.com", password="password"
        )
        self.client.force_login(user)
        self.group = FormGroup.objects.create(
            number=18, start_month="enero", end_month="marzo", year=2026,
            use_combined_application=True,
        )
        self.form = FormDefinition.objects.create(
            slug="G18_E_A1", name="Emprendedoras", group=self.group,
        )
        self.age = Question.objects.create(
            form=self.form, slug="comment", text="Edad del emprendimiento",
            field_type=Question.CHOICE, position=1,
        )
        Choice.objects.create(
            question=self.age, value="solo-tengo-una-idea-de-emprendimiento",
            label="Solo tengo una idea de emprendimiento", position=1,
        )
        Choice.objects.create(
            question=self.age, value="0-1-ano", label="0-1 año", position=2,
        )
        self.active = Question.objects.create(
            form=self.form, slug="business_active", text="¿Tienes un emprendimiento en funcionamiento?",
            field_type=Question.CHOICE, position=2,
        )

    def submit(self, name, email, at, *, age="", active="", form=None, age_question=None, approved=False):
        app = Application.objects.create(
            form=form or self.form, name=name, email=email,
            approved_for_grading=approved,
        )
        if age:
            Answer.objects.create(application=app, question=age_question or self.age, value=age)
        if active:
            Answer.objects.create(application=app, question=self.active, value=active)
        Application.objects.filter(pk=app.pk).update(created_at=timezone.make_aware(datetime.fromisoformat(at)))
        return app

    def test_report_counts_idea_answer_changed_on_later_application(self):
        first = self.submit(
            "Idea Applicant", "idea@example.com", "2026-01-10T09:00:00",
            age="solo-tengo-una-idea-de-emprendimiento",
        )
        self.submit(
            "Idea Applicant", "idea@example.com", "2026-01-20T09:00:00",
            age="solo-tengo-una-idea-de-emprendimiento",
        )
        later = self.submit(
            "Idea Applicant", "IDEA@example.com", "2026-02-10T09:00:00",
            age="0-1-ano", approved=False,
        )
        self.submit("Inactive Applicant", "inactive@example.com", "2026-03-01T09:00:00", active="no")
        self.submit("Inactive Applicant", "inactive@example.com", "2026-03-02T09:00:00", age="0-1-ano")
        self.submit("Active First", "active@example.com", "2026-04-01T09:00:00", active="yes")
        self.submit("Active First", "active@example.com", "2026-04-02T09:00:00", active="no")
        self.submit("Unknown First", "unknown@example.com", "2026-05-01T09:00:00")
        self.submit("Unknown First", "unknown@example.com", "2026-05-02T09:00:00", active="no")
        self.submit("Unknown First", "unknown@example.com", "2026-05-03T09:00:00", active="yes")
        self.submit("Same Name", "one@example.com", "2026-06-01T09:00:00", active="no")
        self.submit("Same Name", "two@example.com", "2026-06-02T09:00:00", active="yes")
        self.submit("Other Year", "year@example.com", "2025-12-30T09:00:00", active="no")
        self.submit("Other Year", "year@example.com", "2026-01-02T09:00:00", active="yes")

        document_question = Question.objects.create(
            form=self.form, slug="cedula", text="Documento",
            field_type=Question.SHORT_TEXT, position=3,
        )
        shared_first = self.submit("Shared Email", "shared@example.com", "2026-06-10T09:00:00", age="solo-tengo-una-idea-de-emprendimiento")
        shared_later = self.submit("Shared Email", "shared@example.com", "2026-06-11T09:00:00", age="0-1-ano")
        Answer.objects.create(application=shared_first, question=document_question, value="111")
        Answer.objects.create(application=shared_later, question=document_question, value="222")
        self.submit("First Name", "renamed@example.com", "2026-06-12T09:00:00", age="solo-tengo-una-idea-de-emprendimiento")
        renamed_later = self.submit("Other Name", "renamed@example.com", "2026-06-13T09:00:00", age="0-1-ano")
        Answer.objects.create(application=renamed_later, question=document_question, value="333")

        same_cohort_group = FormGroup.objects.create(
            number=20, start_day=1, start_month="enero", end_month="marzo", year=2026,
        )
        same_cohort_form = FormDefinition.objects.create(
            slug="G20_E_A1", name="Emprendedoras", group=same_cohort_group,
        )
        same_cohort_age = Question.objects.create(
            form=same_cohort_form, slug="comment", text="Edad del emprendimiento",
            field_type=Question.CHOICE,
        )
        Choice.objects.create(question=same_cohort_age, value="0-1-ano", label="0-1 año")
        across_first = self.submit("Across Groups", "across@example.com", "2026-02-14T09:00:00", age="solo-tengo-una-idea-de-emprendimiento")
        across_later = self.submit(
            "Across Groups", "across@example.com", "2026-02-15T09:00:00",
            form=same_cohort_form, age="0-1-ano", age_question=same_cohort_age,
        )

        other_group = FormGroup.objects.create(
            number=19, start_month="junio", end_month="agosto", year=2026,
        )
        other_form = FormDefinition.objects.create(
            slug="G19_E_A1", name="Emprendedoras", group=other_group,
        )
        self.submit("Cross Group", "cross@example.com", "2026-07-01T09:00:00", active="no")
        self.submit("Cross Group", "cross@example.com", "2026-07-02T09:00:00", form=other_form, active="yes")

        response = self.client.get(reverse("admin_venture_reapplications"), {"year": 2026})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["count"], 4)
        self.assertEqual(response.context["possible_count"], 0)
        self.assertEqual(response.context["ambiguous_count"], 2)
        self.assertEqual(response.context["cohort_rows"], [{
            "label": "1 enero 2026 – marzo 2026", "group_numbers": [18, 20],
            "idea_submissions": 5, "count": 4, "ambiguous_count": 2,
            "possible_count": 0, "phone_lead_count": 0,
        }])
        matches_by_first_id = {row["first"].id: row for row in response.context["matches"]}
        self.assertEqual(matches_by_first_id[first.id]["later"].id, later.id)
        self.assertEqual(matches_by_first_id[shared_first.id]["later"].id, shared_later.id)
        self.assertTrue(matches_by_first_id[shared_first.id]["ambiguous_identity"])
        self.assertEqual(matches_by_first_id[across_first.id]["later"].id, across_later.id)
        self.assertEqual(matches_by_first_id[across_first.id]["first_group_number"], 18)
        self.assertEqual(matches_by_first_id[across_first.id]["later_group_number"], 20)
        self.assertEqual(matches_by_first_id[first.id]["first_answer"], "Solo tengo una idea de emprendimiento")
        self.assertEqual(matches_by_first_id[first.id]["later_answer"], "0-1 año")
        self.assertContains(response, reverse("admin_database_submission_detail", args=[first.id]))
        self.assertContains(response, reverse("admin_database_submission_detail", args=[later.id]))
        self.assertContains(response, "Group 18 → Group 20")
        self.assertNotContains(response, "Unknown First")

    def test_same_cedula_links_changed_email_within_cohort(self):
        document_question = Question.objects.create(
            form=self.form, slug="cedula", text="Cédula",
            field_type=Question.SHORT_TEXT,
        )
        other_group = FormGroup.objects.create(
            number=20, start_day=1, start_month="enero", end_month="marzo", year=2026,
        )
        other_form = FormDefinition.objects.create(
            slug="G20_E_A1", name="Emprendedoras", group=other_group,
        )
        other_age = Question.objects.create(
            form=other_form, slug="comment", text="Edad del emprendimiento",
            field_type=Question.CHOICE,
        )
        Choice.objects.create(question=other_age, value="0-1-ano", label="0-1 año")
        other_document = Question.objects.create(
            form=other_form, slug="cedula", text="Cédula",
            field_type=Question.SHORT_TEXT,
        )
        first = self.submit(
            "Document Applicant", "old@example.com", "2026-01-10T09:00:00",
            age="solo-tengo-una-idea-de-emprendimiento",
        )
        later = self.submit(
            "Document Applicant", "new@example.com", "2026-01-11T09:00:00",
            form=other_form, age="0-1-ano", age_question=other_age,
        )
        Answer.objects.create(application=first, question=document_question, value="AB-123")
        Answer.objects.create(application=later, question=other_document, value="ab123")

        response = self.client.get(reverse("admin_venture_reapplications"), {"year": 2026})
        self.assertEqual(response.context["count"], 1)
        self.assertEqual(response.context["possible_count"], 0)
        self.assertEqual(response.context["matches"][0]["match_basis"], "Cédula")
        self.assertEqual(response.context["matches"][0]["later_group_number"], 20)

    def test_groups_with_different_end_months_are_different_cohorts(self):
        other_group = FormGroup.objects.create(
            number=21, start_day=1, start_month="enero", end_month="abril", year=2026,
        )
        other_form = FormDefinition.objects.create(
            slug="G21_E_A1", name="Emprendedoras", group=other_group,
        )
        other_age = Question.objects.create(
            form=other_form, slug="comment", text="Edad del emprendimiento",
            field_type=Question.CHOICE,
        )
        Choice.objects.create(question=other_age, value="0-1-ano", label="0-1 año")
        self.submit("Different Cohort", "different@example.com", "2026-01-10T09:00:00", age="solo-tengo-una-idea-de-emprendimiento")
        self.submit(
            "Different Cohort", "different@example.com", "2026-01-11T09:00:00",
            form=other_form, age="0-1-ano", age_question=other_age,
        )

        response = self.client.get(reverse("admin_venture_reapplications"), {"year": 2026})
        self.assertEqual(response.context["count"], 0)
        self.assertEqual(response.context["possible_count"], 0)
        self.assertEqual(len(response.context["cohort_rows"]), 1)
        self.assertEqual(response.context["cohort_rows"][0]["idea_submissions"], 1)
        self.assertEqual(response.context["cohort_rows"][0]["count"], 0)

    def test_changed_email_same_phone_is_review_lead_not_confirmed(self):
        phone_question = Question.objects.create(
            form=self.form, slug="whatsapp", text="WhatsApp",
            field_type=Question.SHORT_TEXT,
        )
        first = self.submit(
            "First Name", "first@example.com", "2026-01-10T09:00:00",
            age="solo-tengo-una-idea-de-emprendimiento",
        )
        later = self.submit(
            "Other Name", "later@example.com", "2026-01-11T09:00:00",
            age="0-1-ano",
        )
        for app in (first, later):
            Answer.objects.create(application=app, question=phone_question, value="+57 300 123 4567")

        response = self.client.get(reverse("admin_venture_reapplications"), {"year": 2026})
        self.assertEqual(response.context["count"], 0)
        self.assertEqual(response.context["possible_count"], 0)
        self.assertEqual(response.context["phone_lead_count"], 1)
        self.assertEqual(response.context["phone_leads"][0]["first"].id, first.id)
        self.assertEqual(response.context["phone_leads"][0]["later"].id, later.id)
        self.assertContains(response, "Changed-email phone leads")

    def test_legacy_age_choices_and_reused_industry_slug(self):
        legacy_form = FormDefinition.objects.create(
            slug="G18_E_A2", name="Second application", group=self.group,
        )
        legacy_age = Question.objects.create(
            form=legacy_form, slug="business_age", text="Edad del negocio:",
            field_type=Question.CHOICE,
        )
        Choice.objects.create(question=legacy_age, value="idea", label="Idea en desarrollo")
        Choice.objects.create(question=legacy_age, value="1_3y", label="En crecimiento (1-3 años)")
        first = self.submit("Legacy Applicant", "legacy@example.com", "2026-01-01T09:00:00", form=legacy_form)
        later = self.submit("Legacy Applicant", "legacy@example.com", "2026-01-02T09:00:00", form=legacy_form)
        Answer.objects.create(application=first, question=legacy_age, value="idea")
        Answer.objects.create(application=later, question=legacy_age, value="1_3y")

        industry_group = FormGroup.objects.create(
            number=19, start_month="junio", end_month="agosto", year=2026,
        )
        industry_form = FormDefinition.objects.create(
            slug="G19_E_A1", name="Emprendedoras", group=industry_group,
        )
        industry = Question.objects.create(
            form=industry_form, slug="business_active", text="Industria de tu emprendimiento.",
            field_type=Question.SHORT_TEXT,
        )
        industry_age = Question.objects.create(
            form=industry_form, slug="comment", text="Edad del emprendimiento",
            field_type=Question.CHOICE,
        )
        Choice.objects.create(question=industry_age, value="0-1-ano", label="0-1 año")
        first_industry = self.submit("Industry Applicant", "industry@example.com", "2026-03-01T09:00:00", form=industry_form)
        later_industry = self.submit("Industry Applicant", "industry@example.com", "2026-03-02T09:00:00", form=industry_form)
        Answer.objects.create(application=first_industry, question=industry, value="no")
        Answer.objects.create(application=later_industry, question=industry_age, value="0-1-ano")

        response = self.client.get(reverse("admin_venture_reapplications"), {"year": 2026})
        self.assertEqual(response.context["count"], 1)
        self.assertEqual(response.context["matches"][0]["first"].id, first.id)
        self.assertEqual(response.context["matches"][0]["later"].id, later.id)

    def test_autosaved_draft_is_not_a_first_submission(self):
        ApplicationDraft.objects.create(
            form=self.form, name="Draft Applicant", email="draft@example.com",
            answers={"q_comment": "solo-tengo-una-idea-de-emprendimiento"},
        )
        self.submit("Draft Applicant", "draft@example.com", "2026-02-10T09:00:00", age="0-1-ano")

        response = self.client.get(reverse("admin_venture_reapplications"), {"year": 2026})
        self.assertEqual(response.context["count"], 0)

    def test_dashboard_shows_current_year_count_and_report_link(self):
        self.submit("Applicant", "person@example.com", "2026-01-01T09:00:00", age="solo-tengo-una-idea-de-emprendimiento")
        self.submit("Applicant", "person@example.com", "2026-01-02T09:00:00", age="0-1-ano")
        with self.settings(TIME_ZONE="America/Bogota"):
            from unittest.mock import patch
            with patch("applications.admin_dashboard_views.timezone.localdate", return_value=datetime(2026, 11, 30).date()):
                response = self.client.get(reverse("admin_applications_dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["venture_reapplication_count"], 1)
        self.assertContains(response, reverse("admin_venture_reapplications") + "?year=2026")
