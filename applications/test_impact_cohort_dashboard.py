from datetime import date

from django.test import TestCase

from applications.admin_dashboard_views import (
    _alumni_mentor_summary,
    _impact_cohort_overview,
    _impact_funnel_summary,
    _impact_started_group_chart_rows,
    _participant_summary,
)
from applications.models import FormGroup


class ImpactCohortDashboardTests(TestCase):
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
