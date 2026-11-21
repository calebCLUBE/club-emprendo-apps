from datetime import timedelta
import importlib

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from unittest.mock import patch

from applications.models import Answer, Application, FormDefinition, FormGroup, Question


class CohortApplicationReviewTests(TestCase):
    def setUp(self):
        from applications.application_review import review_applicants, review_counts

        self.review_applicants = review_applicants
        self.review_counts = review_counts
        user = get_user_model().objects.create_superuser(
            email="cohort-review@example.com", password="password"
        )
        self.client.force_login(user)
        self.group = FormGroup.objects.create(
            number=18, start_day=1, start_month="enero", end_month="marzo",
            year=2027, custom_name="Corte 1 de 2027", use_combined_application=True,
        )
        self.form_def = FormDefinition.objects.create(
            slug="reclutamiento_enero_2027_E_A1", name="Emprendedoras",
            group=self.group,
        )
        self.business = Question.objects.create(
            form=self.form_def, text="Emprendimiento activo", slug="business_active",
            field_type=Question.CHOICE, position=1,
        )
        self.stage = Question.objects.create(
            form=self.form_def, text="Edad del emprendimiento", slug="comment",
            field_type=Question.CHOICE, position=2,
        )
        self.internet = Question.objects.create(
            form=self.form_def, text="Internet",
            slug="tengo_acceso_a_internet_y_un_dispositivo_computado",
            field_type=Question.CHOICE, position=3,
        )
        self.availability = Question.objects.create(
            form=self.form_def, text="Disponibilidad", slug="available_period",
            field_type=Question.CHOICE, position=4,
        )

        def apply(name, email, approved, *, business="yes", stage="", internet="yes", available="yes"):
            app = Application.objects.create(
                form=self.form_def, name=name, email=email,
                approved_for_grading=approved,
            )
            for question, value in (
                (self.business, business), (self.stage, stage),
                (self.internet, internet), (self.availability, available),
            ):
                if value:
                    Answer.objects.create(application=app, question=question, value=value)
            return app

        self.first_rejected = apply(
            "Applicant One", "one@example.com", False,
            business="no", stage="solo-tengo-una-idea-de-emprendimiento",
        )
        self.later_approved = apply("Applicant One", "ONE@example.com", True)
        self.internet_rejected = apply(
            "Applicant Two", "two@example.com", False,
            internet="no", available="no",
        )
        self.duplicate_a = apply("Applicant Three", "three@example.com", True)
        self.duplicate_b = apply("Applicant Three", "THREE@example.com", True)
        self.same_name_other_person = apply("Applicant Three", "other@example.com", True)

        base = timezone.now() - timedelta(days=2)
        Application.objects.filter(id=self.first_rejected.id).update(created_at=base)
        Application.objects.filter(id=self.later_approved.id).update(created_at=base + timedelta(days=1))

    def test_person_counts_reapplications_and_reason_overlap(self):
        apps = list(
            Application.objects.filter(form=self.form_def)
            .select_related("form", "form__group")
            .prefetch_related("answers__question")
        )
        summary = self.review_counts(self.review_applicants(apps))
        self.assertEqual(summary["submissions"], 6)
        self.assertEqual(summary["people"], 4)
        self.assertEqual(summary["approved"], 3)
        self.assertEqual(summary["not_approved"], 1)
        self.assertEqual(summary["reapplied_and_approved"], 1)
        self.assertEqual(summary["ever_rejected"], 2)
        self.assertEqual(summary["reasons"]["internet"], 1)
        self.assertEqual(summary["reasons"]["availability"], 1)
        self.assertEqual(summary["historical_reasons"]["idea_only"], 1)

    def test_group_18_review_has_clear_status_tabs_and_unique_default(self):
        url = reverse("admin_database_track_detail", args=["E"])
        page = self.client.get(url, {"group": 18, "approval": "approved"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Corte 1 de 2027")
        self.assertContains(page, "3 de 4")
        self.assertEqual(len(page.context["apps"]), 3)
        self.assertNotContains(page, "Show only A1")
        self.assertNotContains(page, "Applicant Two")

        raw = self.client.get(url, {"group": 18, "approval": "approved", "view": "submissions"})
        self.assertEqual(len(raw.context["apps"]), 4)
        recovered = self.client.get(url, {"group": 18, "approval": "approved", "reapplied": 1})
        self.assertEqual([app.id for app in recovered.context["apps"]], [self.later_approved.id])
        historical = self.client.get(url, {"group": 18, "approval": "ever_rejected"})
        self.assertEqual(
            {app.id for app in historical.context["apps"]},
            {self.later_approved.id, self.internet_rejected.id},
        )
        self.assertContains(historical, "2 aplicantes únicas con al menos un envío no aprobado")

        with patch("applications.admin_views._ensure_recruitment_pool_groups"):
            home = self.client.get(reverse("admin_database"))
        block = next(item for item in home.context["group_blocks"] if item["group"].number == 18)
        self.assertEqual(block["track_counts"]["E"], 4)
        self.assertEqual(block["raw_track_counts"]["E"], 6)

    def test_rejection_breakdown_filters_people_and_detail_explains_attempt(self):
        url = reverse("admin_database_track_detail", args=["E"])
        page = self.client.get(url, {"group": 18, "approval": "not_approved", "reason": "internet"})
        self.assertEqual([app.id for app in page.context["apps"]], [self.internet_rejected.id])
        self.assertContains(page, "Sin acceso a internet o dispositivo")
        self.assertContains(page, "No tiene la disponibilidad requerida")

        detail = self.client.get(
            reverse("admin_database_submission_detail", args=[self.first_rejected.id]),
            {"next": url + "?group=18&approval=not_approved"},
        )
        self.assertContains(detail, "Solo tiene una idea de emprendimiento")
        self.assertEqual(len(detail.context["submission_history"]), 2)
        self.assertEqual(detail.context["back_url"], url + "?group=18&approval=not_approved")

    def test_terminal_reason_uses_the_first_matching_form_rule(self):
        from applications.application_review import rejection_reasons

        self.stage.end_form_rules = [{"value": "solo-tengo-una-idea-de-emprendimiento"}]
        self.stage.save(update_fields=["end_form_rules"])
        self.internet.end_form_rules = [{"value": "no"}]
        self.internet.save(update_fields=["end_form_rules"])
        self.availability.end_form_rules = [{"value": "no"}]
        self.availability.save(update_fields=["end_form_rules"])
        first = Application.objects.select_related("form", "form__group").prefetch_related(
            "answers__question"
        ).get(id=self.first_rejected.id)
        second = Application.objects.select_related("form", "form__group").prefetch_related(
            "answers__question"
        ).get(id=self.internet_rejected.id)
        self.assertEqual(rejection_reasons(first), ("idea_only",))
        self.assertEqual(rejection_reasons(second), ("internet",))

    def test_conflicting_documents_do_not_merge_on_shared_email(self):
        document = Question.objects.create(
            form=self.form_def, text="Cédula", slug="cedula",
            field_type=Question.SHORT_TEXT, position=5,
        )
        first = Application.objects.create(
            form=self.form_def, name="First", email="shared@example.com",
            approved_for_grading=True,
        )
        second = Application.objects.create(
            form=self.form_def, name="Second", email="shared@example.com",
            approved_for_grading=False,
        )
        Answer.objects.create(application=first, question=document, value="123")
        Answer.objects.create(application=second, question=document, value="456")
        apps = list(
            Application.objects.filter(id__in=[first.id, second.id])
            .select_related("form", "form__group")
            .prefetch_related("answers__question")
        )
        summary = self.review_counts(self.review_applicants(apps))
        self.assertEqual(summary["people"], 2)
        self.assertEqual(summary["ambiguous"], 2)

    def test_group_18_document_links_a_later_email_change(self):
        document = Question.objects.create(
            form=self.form_def, text="Documento",
            slug="cual_es_tu_numero_de_documento_de_identidad_cedula",
            field_type=Question.SHORT_TEXT, position=5,
        )
        first = Application.objects.create(
            form=self.form_def, name="Same Applicant", email="old@example.com",
            approved_for_grading=False,
        )
        second = Application.objects.create(
            form=self.form_def, name="Same Applicant", email="new@example.com",
            approved_for_grading=True,
        )
        Answer.objects.create(application=first, question=document, value="AB-123")
        Answer.objects.create(application=second, question=document, value="ab123")
        Application.objects.filter(id=first.id).update(created_at=timezone.now() - timedelta(days=1))
        apps = list(
            Application.objects.filter(id__in=[first.id, second.id])
            .select_related("form", "form__group")
            .prefetch_related("answers__question")
        )
        summary = self.review_counts(self.review_applicants(apps))
        self.assertEqual(summary["people"], 1)
        self.assertEqual(summary["reapplied_and_approved"], 1)

    def test_group_label_migration_changes_only_generic_group_18_name(self):
        label_cohort = importlib.import_module(
            "applications.migrations.0072_label_first_2027_cohort"
        ).label_cohort
        self.group.custom_name = "grupo 18"
        self.group.save(update_fields=["custom_name"])
        label_cohort(django_apps, None)
        self.group.refresh_from_db()
        self.assertEqual(self.group.custom_name, "Corte 1 de 2027")

        self.group.custom_name = "Nombre elegido por el equipo"
        self.group.save(update_fields=["custom_name"])
        label_cohort(django_apps, None)
        self.group.refresh_from_db()
        self.assertEqual(self.group.custom_name, "Nombre elegido por el equipo")

    def test_next_single_form_cohort_gets_the_same_review(self):
        next_group = FormGroup.objects.create(
            number=19, start_day=1, start_month="junio", end_month="agosto",
            year=2027, custom_name="Corte 2 de 2027", use_combined_application=True,
        )
        next_form = FormDefinition.objects.create(
            slug="G19_E_A1", name="Emprendedoras", group=next_group,
        )
        Application.objects.create(
            form=next_form, name="Later applicant", email="later@example.com",
            approved_for_grading=True,
        )
        page = self.client.get(reverse("admin_database_track_detail", args=["E"]), {"group": 19})
        self.assertTrue(page.context["review_enabled"])
        self.assertContains(page, "Corte 2 de 2027")
        self.assertContains(page, "Una fila por aplicante")
