from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.template.loader import render_to_string
from django.urls import reverse

from applications.admin_dashboard_views import (
    _alumni_mentor_summary,
    _application_summary,
    _build_impact_dataset,
    _build_nps_rows,
    _build_wellbeing_rows,
    _conversion_summary,
    _filter_records_by_impact_scope,
    _impact_cohort_overview,
    _impact_combined_group_summary,
    _impact_funnel_summary,
    _impact_started_group_chart_rows,
    _participant_records,
    _participant_summary,
    _nps_metric_summary,
    _impact_report_group_options,
    _wellbeing_metric_summary,
)
from applications.models import Answer, Application, FormDefinition, FormGroup, GroupParticipantList, Question


class ImpactCohortDashboardTests(TestCase):
    def test_started_percent_includes_nonstarters_and_transfers_in_roster_base(self):
        group = FormGroup.objects.create(
            number=51, start_day=1, start_month="enero", end_month="marzo", year=2025,
        )
        rows = []
        for status, email in (
            ("Graduada", "graduate@example.com"),
            ("No Capacitacion", "no-training@example.com"),
            ("Cambio de Grupo", "transfer@example.com"),
            ("Siguiente Grupo", "next@example.com"),
        ):
            row = [""] * 18
            row[1], row[3], row[4], row[5] = status, email, email, email
            rows.append(row)
        GroupParticipantList.objects.create(
            group=group,
            google_sheet_url="https://docs.google.com/spreadsheets/d/impact-start-base/edit",
            mentoras_sheet_rows=rows,
        )

        roster_records: list[dict] = []
        records = _participant_records(roster_records=roster_records)
        scoped_records = _filter_records_by_impact_scope(records, group_numbers={51})
        scoped_roster = _filter_records_by_impact_scope(roster_records, group_numbers={51})
        summary = _impact_combined_group_summary(
            scoped_records, records, roster_records=scoped_roster,
        )
        cells = {row["key"]: row["cells"][0] for row in summary["rows"]}

        self.assertEqual({record["status"] for record in scoped_records}, {"G", "NC"})
        self.assertEqual({record["status"] for record in scoped_roster}, {"G", "NC", "CG", "SG"})
        self.assertEqual(cells["started"], {"count": 1, "base": 4, "pct": 25.0})
        self.assertEqual(cells["graduated"], {"count": 1, "pct": 100.0})
        html = render_to_string("admin_dash/impact_dashboard.html", {
            "impact_dashboard_base_template": "admin_dash/impact_dashboard_pdf_base.html",
            "is_pdf_export": True,
            "combined_group_summary": summary,
        })
        self.assertIn("1 of 4 listed (25.0%)", html)

    def test_multi_group_emprendedoras_exclude_mentor_only_and_unstarted_entries(self):
        def record(person, track, group, *, started=True, email=None):
            person_key = f"email:{person}" if email is not None else f"id:{person}"
            return {
                "person_key": person_key,
                "email": email or "",
                "participation_key": (group, track, person_key),
                "track": track,
                "group_number": group,
                "group_start_date": date(2024 + group - 51, 1, 1),
                "started": started,
                "graduated": False,
            }

        summary = _alumni_mentor_summary([
            record("repeat-e", "e", 51, email="repeat@example.com"),
            record("repeat-e", "e", 52, email="repeat@example.com"),
            record("cross-role", "e", 51, email="cross@example.com"),
            record("cross-role", "m", 52, email="cross@example.com"),
            record("mentor-only", "m", 51, email="mentor@example.com"),
            record("mentor-only", "m", 52, email="mentor@example.com"),
            record("unstarted", "e", 51, started=False, email="unstarted@example.com"),
            record("unstarted", "e", 52, email="unstarted@example.com"),
            record("document-only", "e", 51),
            record("document-only", "e", 53),
            record("one-group", "e", 51, email="once@example.com"),
            record("one-group", "e", 51, email="once@example.com"),
        ])

        self.assertEqual(summary["multi_group_emprendedora_count"], 2)

    def test_export_form_can_preselect_several_numbered_groups(self):
        with patch("applications.admin_dashboard_views._impact_group_options", return_value=[
            {"number": 16, "label": "Group 16"},
            {"number": 17, "label": "Group 17"},
            {"number": 18, "label": "Group 18"},
        ]):
            options = _impact_report_group_options({16, 18})
        html = render_to_string("admin_dash/impact_dashboard.html", {
            "impact_dashboard_base_template": "admin_dash/impact_dashboard_pdf_base.html",
            "impact_filters": {"groups": [16, 18], "track": "all"},
            "impact_report_group_label": "Groups 16, 18",
            "impact_report_group_options": options,
        })

        self.assertIn('name="groups" value="16" checked', html)
        self.assertIn('name="groups" value="17"', html)
        self.assertNotIn('name="groups" value="17" checked', html)
        self.assertIn('name="groups" value="18" checked', html)
        self.assertIn("Showing: Groups 16, 18", html)

    @patch("applications.admin_dashboard_views._render_impact_dashboard_html_pdf", return_value=b"%PDF-test")
    @patch("applications.admin_dashboard_views._impact_dashboard_context_from_payload", return_value={})
    @patch("applications.admin_dashboard_views._build_group_impact_report_payload", return_value={})
    @patch("applications.admin_dashboard_views._impact_allowed_group_numbers", return_value={16, 17, 18})
    def test_pdf_export_receives_all_selected_groups(self, _allowed, mock_payload, _context, _render):
        user = get_user_model().objects.create_superuser(
            email="impact-export@example.com", password="testpass",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("admin_impact_dashboard_pdf"), {
            "groups": ["16", "18"],
        })

        self.assertEqual(response.status_code, 200)
        mock_payload.assert_called_once_with({16, 18}, year=None, track_filter="all")
        self.assertIn("impact_report_groups_16-18.pdf", response["Content-Disposition"])

        unavailable = self.client.get(reverse("admin_impact_dashboard_pdf"), {
            "groups": ["99"],
        })
        self.assertEqual(unavailable.status_code, 400)
        self.assertEqual(mock_payload.call_count, 1)

        mock_payload.reset_mock()
        all_groups = self.client.get(reverse("admin_impact_dashboard_pdf"))
        self.assertEqual(all_groups.status_code, 200)
        mock_payload.assert_called_once_with(None, year=None, track_filter="all")
        self.assertIn("impact_report_all_groups.pdf", all_groups["Content-Disposition"])

    @patch("applications.admin_dashboard_views._load_database_encuestas_grid")
    def test_survey_dataset_carries_group_counts_into_metric_rows(self, mock_grid):
        mock_grid.return_value = (
            "Survey", [
                "Correo electronico", "Selecciona tu grupo", "NPS",
                "¿Te sientes satisfecha con tu vida en general?",
            ], [
                ["a@example.com", "Grupo 16", "10", "5"],
                ["b@example.com", "Grupo 17", "0", "3"],
                ["c@example.com", "Grupo 18", "11", "4"],
            ], "survey.csv", "survey-id",
        )
        dataset, _emails = _build_impact_dataset(
            "group-count-test", "Survey", "unused", refresh=True,
        )

        self.assertEqual(dataset["nps_rows"][0]["group_counts"], {16: 1, 17: 1})
        self.assertEqual(dataset["wellbeing_rows"][0]["group_counts"], {16: 1, 17: 1, 18: 1})

    def test_survey_evidence_counts_only_valid_answers_in_their_groups(self):
        headers = [
            "Selecciona tu grupo", "NPS", "¿Te sientes satisfecha con tu vida en general?",
        ]
        rows = [
            ["Grupo 16", "10", "5"],
            ["Grupo 16", "11", "4"],
            ["G17", "0", ""],
            ["G18", "", "3"],
            ["", "9", "2"],
        ]
        nps = _nps_metric_summary(_build_nps_rows(headers, rows, {0}, group_index=0))
        wellbeing = _wellbeing_metric_summary(
            _build_wellbeing_rows(headers, rows, {0}, group_index=0)
        )

        self.assertEqual(nps["responses"], 3)
        self.assertEqual(nps["group_label"], "Groups 16–17")
        self.assertEqual(nps["group_rows"], [
            {"number": 16, "responses": 1}, {"number": 17, "responses": 1},
        ])
        self.assertEqual(nps["unknown_group_responses"], 1)
        self.assertEqual(wellbeing["responses"], 4)
        self.assertEqual(wellbeing["group_label"], "Groups 16, 18")
        self.assertEqual(wellbeing["group_rows"], [
            {"number": 16, "responses": 2}, {"number": 18, "responses": 1},
        ])
        self.assertEqual(wellbeing["unknown_group_responses"], 1)

    def test_applicants_link_by_email_or_document_or_whatsapp_including_a2(self):
        group = FormGroup.objects.create(
            number=51, start_day=1, start_month="enero", end_month="marzo", year=2025,
        )
        a1 = FormDefinition.objects.create(slug="G51_E_A1", name="E A1", group=group)
        a2 = FormDefinition.objects.create(slug="G51_E_A2", name="E A2", group=group)
        document_a1 = Question.objects.create(form=a1, slug="cedula", text="Cédula", field_type=Question.SHORT_TEXT)
        document_a2 = Question.objects.create(form=a2, slug="cedula", text="Cédula", field_type=Question.SHORT_TEXT)
        phone_a1 = Question.objects.create(form=a1, slug="whatsapp", text="WhatsApp", field_type=Question.SHORT_TEXT)

        first = Application.objects.create(form=a1, name="First", email="old@example.com")
        second = Application.objects.create(form=a2, name="First", email="new@example.com")
        email_repeat = Application.objects.create(form=a1, name="First", email="old@example.com")
        phone_first = Application.objects.create(form=a1, name="Phone", email="phone-old@example.com")
        phone_later = Application.objects.create(form=a1, name="Phone", email="phone-new@example.com")
        Application.objects.create(form=a2, name="Second only", email="second-only@example.com")
        Answer.objects.create(application=first, question=document_a1, value="AB-1234")
        Answer.objects.create(application=second, question=document_a2, value="ab1234")
        Answer.objects.create(application=email_repeat, question=document_a1, value="DIFFERENT-9")
        Answer.objects.create(application=phone_first, question=phone_a1, value="+57 300 123 4567")
        Answer.objects.create(application=phone_later, question=phone_a1, value="3001234567")

        with patch("applications.admin_dashboard_views._impact_allowed_group_numbers", return_value={51}):
            summary = _application_summary({51}, track_filter="e")

        self.assertEqual(summary["overall"]["raw"], 6)
        self.assertEqual(summary["overall"]["unique"], 3)
        self.assertEqual(summary["tracks"][0]["a2_unique"], 2)
        records = [
            {
                "track": "e", "person_key": person, "email": f"unmatched-{person}@example.com",
                "document_id": document, "whatsapp": phone, "status": "A",
                "started": True, "graduated": False,
            }
            for person, document, phone in (
                ("document-person", "ab1234", ""),
                ("phone-person", "", "3001234567"),
            )
        ]
        funnel = _impact_funnel_summary(records, summary, track_filter="e")
        conversion = _conversion_summary({}, summary, records)
        self.assertEqual(funnel["summary"]["applicants"], 3)
        self.assertEqual(funnel["summary"]["selected"], 2)
        self.assertEqual(conversion[0]["started_from_app"], 2)
        self.assertEqual(
            [stage["label"] for stage in funnel["stages"]],
            ["Applied", "Selected", "Signed Acta", "Completed training", "Started program", "Still active", "Dropped out", "Graduated"],
        )

    def test_cohorts_combine_numbered_groups_with_the_same_dates(self):
        for number, end_month in ((51, "marzo"), (52, "Marzo"), (53, "abril")):
            FormGroup.objects.create(
                number=number, start_day=8, start_month="febrero",
                end_month=end_month, year=2025,
            )
        records = [
            {"group_number": number}
            for number in (51, 52, 53)
        ]

        overview = _impact_cohort_overview(records)

        self.assertEqual(overview["cohort_count"], 2)
        self.assertEqual(overview["group_count"], 3)
        self.assertEqual(overview["rows"][0]["group_numbers"], [51, 52])
        self.assertEqual(overview["rows"][0]["group_count"], 2)
        self.assertEqual(overview["rows"][1]["group_numbers"], [53])

    def test_participants_and_group_chart_only_count_starters(self):
        def record(person, group, track, started):
            return {
                "person_key": f"email:{person}@example.com",
                "email": f"{person}@example.com",
                "group_number": group,
                "group_label": f"Group {group}",
                "track": track,
                "status": "G" if started else "NFA",
                "started": started,
                "graduated": started,
                "country": "Colombia",
                "initial_survey": False,
                "final_survey": False,
            }

        records = [
            record("one", 51, "e", True),
            record("one", 52, "m", True),
            record("two", 51, "e", False),
        ]
        started = [row for row in records if row["started"]]

        self.assertEqual(_participant_summary(started)["overall"]["unique"], 1)
        self.assertEqual(_participant_summary(started)["overall"]["rows"], 2)
        self.assertEqual(
            {row["group_number"]: row["participants"] for row in _impact_started_group_chart_rows(records)},
            {51: 1, 52: 1},
        )

    def test_return_and_repeat_rates_use_all_starters_in_each_role(self):
        def record(email, track, group, start, *, started=True):
            return {
                "email": email,
                "person_key": f"email:{email}",
                "participation_key": (group, track, f"email:{email}"),
                "track": track,
                "group_number": group,
                "group_start_date": start,
                "started": started,
                "graduated": False,
            }

        summary = _alumni_mentor_summary([
            record("one@example.com", "e", 51, date(2024, 1, 1)),
            record("two@example.com", "e", 51, date(2024, 1, 1)),
            record("three@example.com", "e", 51, date(2024, 1, 1), started=False),
            record("one@example.com", "m", 52, date(2025, 1, 1)),
            record("one@example.com", "m", 53, date(2026, 1, 1)),
            record("four@example.com", "m", 52, date(2025, 1, 1)),
        ])

        self.assertEqual(summary["returnee_count"], 1)
        self.assertEqual(summary["emprendedora_count"], 2)
        self.assertEqual(summary["returnee_rate"], 50.0)
        self.assertEqual(summary["repeated_mentor_count"], 1)
        self.assertEqual(summary["mentora_count"], 2)
        self.assertEqual(summary["repeat_mentor_rate"], 50.0)

    def test_dropout_reasons_partition_distinct_dropouts(self):
        def record(person, status, group, start):
            return {
                "email": f"{person}@example.com",
                "person_key": person,
                "track": "e",
                "group_number": group,
                "group_start_date": start,
                "status": status,
                "started": status in {"A", "G", "NCP", "NCPP", "NCSR"},
                "graduated": status == "G",
            }

        funnel = _impact_funnel_summary([
            record("one", "NCP", 51, date(2024, 1, 1)),
            record("one", "NCPP", 52, date(2025, 1, 1)),
            record("two", "NCSR", 51, date(2024, 1, 1)),
            record("three", "NCP", 51, date(2024, 1, 1)),
            record("four", "NCP", 51, date(2024, 1, 1)),
            record("four", "G", 52, date(2025, 1, 1)),
            record("five", "A", 52, date(2025, 1, 1)),
        ], {"email_sets": {"e": set(), "m": set()}}, track_filter="e")

        self.assertEqual(funnel["summary"]["dropped_out"], 3)
        self.assertEqual(
            [(row["label"], row["count"]) for row in funnel["dropout_reasons"]],
            [("Problems with program", 1), ("No response", 1), ("Personal problems", 1)],
        )
        self.assertEqual(sum(row["count"] for row in funnel["dropout_reasons"]), 3)
