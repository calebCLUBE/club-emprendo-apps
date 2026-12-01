from datetime import date, datetime, timedelta, timezone as dt_timezone
import importlib
import uuid
import zipfile
from django.apps import apps as django_apps
from django.test import TestCase, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib import admin as django_admin
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError
from django.utils import timezone
import json
import re
from io import BytesIO, StringIO
from PIL import Image
from types import SimpleNamespace
from unittest.mock import Mock, patch

from applications import admin_dashboard_views, drive_sync
from applications import admin_profiles_views
from applications.grader_m import MENTORA_EXACT_OUTPUT_COLUMNS
from applications import meta_marketing
from applications.admin import (
    FormDefinitionAdmin,
    FormDefinitionAdminForm,
    PairingRuleAdminForm,
    QuestionAdminForm,
    QuestionInlineFormSet,
    SectionAdminForm,
)
from applications.admin_views import (
    _build_second_stage_reminder_payload,
    _clone_form,
    _combined_application_entries,
    _application_email_recipients_for_form,
    _parse_bulk_email_recipients,
    _sync_group_form_names,
)
from applications.email_templates import build_form_email_context, resolve_form_email_template
from applications.forms import build_application_form
from applications.grading_config import runtime_grading_config_for_form_slug
from applications.grader_e import _disqualification_reasons as emprendedora_disqualification_reasons
from applications.grader_m import _disqualification_reasons as mentor_disqualification_reasons
from applications.templatetags.app_extras import format_help_text, format_rich_text
from applications.mentora_application_schema import apply_mentora_schema
from applications.emprendedora_a1_autograde import (
    autograde_and_email_emprendedora_a1,
    emprendedora_a1_passes,
)
from applications.views import (
    _hydrate_approval_image,
    _mentor_a1_autograde_and_email,
    _mentor_a1_is_eligible,
    _schedule_a1_to_a2_reminder,
    _thanks_override_payload,
)
from applications.models import (
    Answer,
    Application,
    ApplicationDraft,
    Choice,
    DropboxSignWebhookEvent,
    FormDefinition,
    FormGroup,
    GradedFile,
    GradingJob,
    ApplicationGradingConfig,
    GradingCriterion,
    GradingResponseWeight,
    GroupParticipantList,
    HistoricalGroupImport,
    HistoricalParticipant,
    PairingAIComparison,
    PairingConfig,
    PairingPriorityRule,
    ParticipantSheetVersion,
    ParticipantEmailStatus,
    Question,
    Section,
    StoredEmailTemplate,
    WebsiteTrafficVisit,
)


class ParticipantStatusNamingTests(TestCase):
    def test_current_and_legacy_statuses_keep_their_meanings(self):
        from applications.participant_statuses import normalize_participant_status, PARTICIPANT_STATUS_DROPPED_OUT
        for raw, expected in (
            ("No firmó acta", "NFA"), ("No Firmo A", "NFA"), ("No Capacitacion", "NC"),
            ("NC Personal", "NCPP"), ("NC - Personal", "NCPP"), ("No Continua PP", "NCPP"),
            ("NC - Programa", "NCP"), ("No Continua P", "NCP"),
            ("NC Sin respuesta", "NCSR"), (" NC - Sin Respuesta ", "NCSR"),
            ("Activa", "A"), ("Graduada", "G"),
            ("Siguiente grupo", "SG"), ("Cambio de Grupo", "CG"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_participant_status(raw), expected)
        self.assertEqual(PARTICIPANT_STATUS_DROPPED_OUT, {"NCP", "NCPP", "NCSR"})

    def test_pairing_uses_linked_estatus_and_ignores_info_and_stale_status(self):
        from applications.pairing_forms import active_pairing_participant_emails
        group = FormGroup.objects.create(number=995, start_day=1, start_month="enero", end_month="marzo", year=2026)
        GroupParticipantList.objects.create(
            group=group, google_sheet_url="https://docs.google.com/spreadsheets/d/status-pairing/edit",
            mentoras_sheet_rows=[["", "Activa", 1, "Stale", "1", "stale@example.com"]],
            google_sheet_tabs=[{"track": "mentoras", "title": "Mentoras",
                                "headers": ["Estatus", "Info", "Email"],
                                "rows": [["NC - Sin Respuesta", "Activa", "stale@example.com"],
                                         ["Activa", "No Capacitacion", "active@example.com"]]}],
        )
        self.assertEqual(active_pairing_participant_emails(group, "M"), {"active@example.com"})


class GoogleSheetsCredentialScopeTests(TestCase):
    @patch("applications.drive_sync._upsert_google_sheet_file")
    @patch("applications.drive_sync._build_group_track_rows")
    @patch("applications.drive_sync._resolve_track_target_folder_id")
    @patch("applications.drive_sync._service_and_root")
    def test_group_response_sync_targets_matching_track_folder_and_sheet(
        self,
        mock_service_and_root,
        mock_resolve_folder,
        mock_build_rows,
        mock_upsert_sheet,
    ):
        service = Mock()
        mock_service_and_root.return_value = (service, "groups-root")
        mock_resolve_folder.return_value = "emprendedoras-folder"
        mock_build_rows.return_value = (
            ["email", "business"],
            [["founder@example.com", "Bakery"]],
        )
        mock_upsert_sheet.return_value = {"id": "sheet-1"}

        result = drive_sync.sync_group_track_responses_csv(12, "E")

        self.assertEqual(result.status, "updated")
        mock_resolve_folder.assert_called_once_with(service, "groups-root", 12, "E")
        mock_upsert_sheet.assert_called_once_with(
            service,
            "emprendedoras-folder",
            "G12 Aplicaciones Emprendedoras",
            ["email", "business"],
            [["founder@example.com", "Bakery"]],
        )

    @patch("applications.drive_sync._service_for_sheets")
    @patch("applications.drive_sync._find_child_item_by_name")
    def test_response_snapshot_is_written_as_native_google_sheet(
        self,
        mock_find_item,
        mock_sheets_factory,
    ):
        drive_service = Mock()
        drive_service.files.return_value.create.return_value.execute.return_value = {
            "id": "response-sheet-1",
            "name": "G12 Aplicaciones Mentoras",
            "mimeType": drive_sync.SPREADSHEET_MIMETYPE,
        }
        mock_find_item.return_value = None
        sheets_service = Mock()
        mock_sheets_factory.return_value = sheets_service
        sheets_service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}}]
        }

        result = drive_sync._upsert_google_sheet_file(
            drive_service,
            "mentoras-folder",
            "G12 Aplicaciones Mentoras",
            ["email", "name"],
            [["mentor@example.com", "Mentora"]],
        )

        self.assertEqual(result["id"], "response-sheet-1")
        create_body = drive_service.files.return_value.create.call_args.kwargs["body"]
        self.assertEqual(create_body["mimeType"], drive_sync.SPREADSHEET_MIMETYPE)
        self.assertEqual(create_body["parents"], ["mentoras-folder"])
        update_call = sheets_service.spreadsheets.return_value.values.return_value.update
        self.assertEqual(update_call.call_args.kwargs["range"], "'Sheet1'!A1")
        self.assertEqual(
            update_call.call_args.kwargs["body"]["values"],
            [["email", "name"], ["mentor@example.com", "Mentora"]],
        )

    @patch("applications.drive_sync._ensure_child_folder")
    @patch("applications.drive_sync._create_folder")
    @patch("applications.drive_sync._find_existing_group_folder")
    @patch("applications.drive_sync._build_service")
    @patch("applications.drive_sync._oauth_env_config")
    @patch("applications.drive_sync._load_config")
    def test_group_drive_tree_matches_requested_folder_contract(
        self,
        mock_load_config,
        mock_oauth_config,
        mock_build_service,
        mock_find_group,
        mock_create_folder,
        mock_ensure_folder,
    ):
        service = Mock()
        mock_load_config.return_value = (
            "",
            '{"type":"service_account"}',
            drive_sync.DEFAULT_GROUPS_ROOT_FOLDER_ID,
        )
        mock_oauth_config.return_value = ("", "", "")
        mock_build_service.return_value = service
        mock_find_group.return_value = None
        mock_create_folder.return_value = {
            "id": "group-folder",
            "name": "G12 Mentorias - Junio a Agosto",
        }

        def ensured_folder(_service, parent_id, name):
            if name == "G12 Aplicaciones":
                return {"id": "applications-folder", "name": name}
            return {"id": f"folder-{name}", "name": name}

        mock_ensure_folder.side_effect = ensured_folder

        result = drive_sync.ensure_group_drive_tree(
            group_num=12,
            start_month="junio",
            end_month="agosto",
            year=2026,
        )

        self.assertEqual(result.status, "created")
        mock_create_folder.assert_called_once_with(
            service,
            "G12 Mentorias - Junio a Agosto",
            drive_sync.DEFAULT_GROUPS_ROOT_FOLDER_ID,
        )
        self.assertEqual(
            [call.args[2] for call in mock_ensure_folder.call_args_list[:6]],
            [
                "Participants",
                "G12 Recursos Usados",
                "G12 Emparejamiento",
                "G12 Certificados",
                "G12 Aplicaciones",
                "Actas de Compromiso",
            ],
        )
        self.assertEqual(
            [(call.args[1], call.args[2]) for call in mock_ensure_folder.call_args_list[6:]],
            [
                ("applications-folder", "Mentoras"),
                ("applications-folder", "Emprendedoras"),
            ],
        )

    @patch("applications.drive_sync._service_for_sheets")
    def test_duplicate_checkbox_columns_are_deleted_rightmost_first(
        self,
        mock_service_factory,
    ):
        service = Mock()
        mock_service_factory.return_value = service

        deleted = drive_sync.delete_google_spreadsheet_columns(
            "https://docs.google.com/spreadsheets/d/sheet-123/edit",
            [
                {"sheet_id": 7, "column_index": 12},
                {"sheet_id": 7, "column_index": 18},
            ],
        )

        self.assertEqual(deleted, 2)
        requests = service.spreadsheets.return_value.batchUpdate.call_args.kwargs[
            "body"
        ]["requests"]
        self.assertEqual(
            [request["deleteDimension"]["range"]["startIndex"] for request in requests],
            [18, 12],
        )

    @patch("applications.drive_sync._service_for_sheets")
    def test_missing_checkbox_column_is_created_and_formatted(self, mock_service_factory):
        service = Mock()
        mock_service_factory.return_value = service

        created = drive_sync.ensure_google_spreadsheet_checkbox_columns(
            "https://docs.google.com/spreadsheets/d/sheet-123/edit",
            [
                {
                    "sheet_id": 7,
                    "column_index": 20,
                    "column_count": 18,
                    "header": "Encuesta inicial",
                }
            ],
        )

        self.assertEqual(created, 1)
        requests = service.spreadsheets.return_value.batchUpdate.call_args.kwargs["body"][
            "requests"
        ]
        self.assertEqual(requests[0]["appendDimension"]["length"], 3)
        self.assertEqual(
            requests[1]["updateCells"]["rows"][0]["values"][0]["userEnteredValue"],
            {"stringValue": "Encuesta inicial"},
        )
        self.assertEqual(
            requests[2]["setDataValidation"]["rule"]["condition"]["type"],
            "BOOLEAN",
        )

    @patch("applications.drive_sync._service_for_sheets")
    def test_status_dropdown_only_updates_the_status_validation(self, mock_service_factory):
        drive_sync.ensure_google_spreadsheet_status_columns(
            "sheet-123", [{"sheet_id": 7, "column_index": 2}],
            admin_profiles_views.MENTORAS_STATUS_OPTIONS,
        )
        requests = mock_service_factory.return_value.spreadsheets.return_value.batchUpdate.call_args.kwargs["body"]["requests"]
        self.assertEqual(len(requests), 1)
        rule = requests[0]["setDataValidation"]
        self.assertEqual(rule["range"], {"sheetId": 7, "startRowIndex": 1, "startColumnIndex": 2, "endColumnIndex": 3})
        self.assertEqual(rule["rule"]["condition"]["type"], "ONE_OF_LIST")
        self.assertEqual([value["userEnteredValue"] for value in rule["rule"]["condition"]["values"]],
                         admin_profiles_views.MENTORAS_STATUS_OPTIONS)

    def _typed_table_metadata(self):
        return {"sheets": [{"properties": {"sheetId": 7, "gridProperties": {"rowCount": 100}}, "tables": [{
            "tableId": "participants-table",
            "range": {"sheetId": 7, "startRowIndex": 5, "endRowIndex": 20,
                      "startColumnIndex": 3, "endColumnIndex": 6},
            "columnProperties": [
                {"columnIndex": 0, "columnName": "Info", "columnType": "TEXT"},
                {"columnIndex": 1, "columnName": "Estatus", "columnType": "DROPDOWN",
                 "dataValidationRule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Old label"}]}}},
                {"columnIndex": 2, "columnName": "Acta", "columnType": "BOOLEAN"},
            ],
        }]}]}

    def _sheets_error(self, status, message):
        from googleapiclient.errors import HttpError
        from httplib2 import Response
        return HttpError(Response({"status": str(status)}), json.dumps({
            "error": {"code": status, "message": message},
        }).encode())

    @patch("applications.drive_sync._service_for_sheets")
    def test_typed_status_error_retries_with_table_dropdown_and_preserves_other_columns(self, mock_service_factory):
        sheets = mock_service_factory.return_value.spreadsheets.return_value
        error = self._sheets_error(400, "Invalid requests[0].setDataValidation: This operation is not allowed on cells in typed columns.")
        sheets.batchUpdate.return_value.execute.side_effect = [error, {}]
        metadata = self._typed_table_metadata()
        original = json.loads(json.dumps(metadata))
        sheets.get.return_value.execute.return_value = metadata
        options = admin_profiles_views.MENTORAS_STATUS_OPTIONS
        self.assertEqual(drive_sync.ensure_google_spreadsheet_status_columns(
            "sheet-123", [{"sheet_id": 7, "column_index": 4}, {"sheet_id": 8, "column_index": 2}], options,
        ), 2)
        self.assertEqual(sheets.batchUpdate.call_count, 2)
        retry = sheets.batchUpdate.call_args.kwargs["body"]["requests"]
        table = next(request["updateTable"] for request in retry if "updateTable" in request)
        self.assertEqual(table["fields"], "columnProperties")
        props = table["table"]["columnProperties"]
        self.assertEqual(props[0], original["sheets"][0]["tables"][0]["columnProperties"][0])
        self.assertEqual(props[2], original["sheets"][0]["tables"][0]["columnProperties"][2])
        self.assertEqual(props[1]["columnType"], "DROPDOWN")
        self.assertEqual([value["userEnteredValue"] for value in props[1]["dataValidationRule"]["condition"]["values"]], options)
        ranges = [request["setDataValidation"]["range"] for request in retry if "setDataValidation" in request]
        self.assertEqual(ranges, [
            {"sheetId": 7, "startRowIndex": 1, "endRowIndex": 5, "startColumnIndex": 4, "endColumnIndex": 5},
            {"sheetId": 7, "startRowIndex": 20, "endRowIndex": 100, "startColumnIndex": 4, "endColumnIndex": 5},
            {"sheetId": 8, "startRowIndex": 1, "startColumnIndex": 2, "endColumnIndex": 3},
        ])
        self.assertTrue(all(set(request) <= {"setDataValidation", "updateTable"} for request in retry))
        self.assertEqual(metadata, original)

    @patch("applications.drive_sync._service_for_sheets")
    def test_typed_status_retry_respects_52_row_sheet_boundary(self, mock_service_factory):
        sheets = mock_service_factory.return_value.spreadsheets.return_value
        for table_end in (52, 51):
            with self.subTest(table_end=table_end):
                sheets.reset_mock()
                sheets.batchUpdate.return_value.execute.side_effect = [
                    self._sheets_error(400, "This operation is not allowed on cells in typed columns."), {},
                ]
                metadata = self._typed_table_metadata()
                sheet = metadata["sheets"][0]
                sheet["properties"]["gridProperties"]["rowCount"] = 52
                sheet["tables"][0]["range"].update(
                    startRowIndex=0, endRowIndex=table_end, startColumnIndex=1, endColumnIndex=4,
                )
                sheets.get.return_value.execute.return_value = metadata
                drive_sync.ensure_google_spreadsheet_status_columns(
                    "sheet-123", [{"sheet_id": 7, "column_index": 2}], ["Activa", "Graduada"],
                )
                retry = sheets.batchUpdate.call_args.kwargs["body"]["requests"]
                ranges = [request["setDataValidation"]["range"] for request in retry if "setDataValidation" in request]
                if table_end == 52:
                    self.assertEqual(ranges, [])  # No invalid C53:C remainder after a full-height table.
                else:
                    self.assertEqual(ranges, [{"sheetId": 7, "startRowIndex": 51, "endRowIndex": 52,
                                               "startColumnIndex": 2, "endColumnIndex": 3}])
                self.assertTrue(any("updateTable" in request for request in retry))
                self.assertIn("rowCount", sheets.get.call_args.kwargs["fields"])

    def test_table_validation_clamps_explicit_ranges_and_skips_empty_ranges(self):
        metadata = self._typed_table_metadata()
        metadata["sheets"][0]["properties"]["gridProperties"]["rowCount"] = 52
        base = {"range": {"sheetId": 7, "startRowIndex": 1, "endRowIndex": 100,
                           "startColumnIndex": 4, "endColumnIndex": 5},
                "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Activa"}]}}}
        requests = drive_sync._table_compatible_validation_requests([{"setDataValidation": base}], metadata["sheets"])
        ranges = [request["setDataValidation"]["range"] for request in requests if "setDataValidation" in request]
        self.assertTrue(all(0 <= r["startRowIndex"] < r["endRowIndex"] <= 52 for r in ranges))
        self.assertEqual(ranges[-1]["endRowIndex"], 52)
        base["range"]["startRowIndex"] = 52
        self.assertEqual(drive_sync._table_compatible_validation_requests(
            [{"setDataValidation": base}], metadata["sheets"],
        ), [])

    @patch("applications.drive_sync._service_for_sheets")
    def test_typed_checkbox_recovery_keeps_checkbox_type_and_header_write(self, mock_service_factory):
        sheets = mock_service_factory.return_value.spreadsheets.return_value
        sheets.batchUpdate.return_value.execute.side_effect = [
            self._sheets_error(400, "This operation is not allowed on cells in typed columns."), {},
        ]
        sheets.get.return_value.execute.return_value = self._typed_table_metadata()
        drive_sync.ensure_google_spreadsheet_checkbox_columns(
            "sheet-123", [{"sheet_id": 7, "column_index": 5, "column_count": 10, "header": "Acta"}],
        )
        retry = sheets.batchUpdate.call_args.kwargs["body"]["requests"]
        self.assertEqual(retry[0]["updateCells"]["rows"][0]["values"][0],
                         {"userEnteredValue": {"stringValue": "Acta"}})
        table = next(request["updateTable"]["table"] for request in retry if "updateTable" in request)
        self.assertEqual(table["columnProperties"][2]["columnType"], "BOOLEAN")
        self.assertNotIn("dataValidationRule", table["columnProperties"][2])
        self.assertEqual(table["columnProperties"][1]["dataValidationRule"]["condition"]["values"],
                         [{"userEnteredValue": "Old label"}])

    @patch("applications.drive_sync._service_for_sheets")
    def test_validation_errors_are_not_silenced_or_retried_without_table_match(self, mock_service_factory):
        sheets = mock_service_factory.return_value.spreadsheets.return_value
        for status, message in ((403, "Permission denied"), (400, "Invalid range"),
                                (400, "This operation is not allowed on cells in typed columns.")):
            with self.subTest(status=status, message=message):
                sheets.reset_mock()
                sheets.batchUpdate.return_value.execute.side_effect = self._sheets_error(status, message)
                sheets.get.return_value.execute.return_value = {"sheets": []}
                with self.assertRaises(RuntimeError):
                    drive_sync.ensure_google_spreadsheet_status_columns(
                        "sheet-123", [{"sheet_id": 7, "column_index": 4}], ["Activa"],
                    )
                self.assertEqual(sheets.batchUpdate.call_count, 1)
                self.assertEqual(sheets.get.call_count, int("typed columns" in message))

    @patch("applications.drive_sync._service_for_sheets")
    def test_move_historial_to_first_column_preserves_existing_cells(self, mock_service_factory):
        service = mock_service_factory.return_value
        self.assertEqual(drive_sync.move_google_spreadsheet_columns_first(
            "sheet-123", [{"sheet_id": 7, "column_index": 19}],
        ), 1)
        requests = service.spreadsheets.return_value.batchUpdate.call_args.kwargs["body"]["requests"]
        self.assertEqual(requests, [{"moveDimension": {
            "source": {"sheetId": 7, "dimension": "COLUMNS", "startIndex": 19, "endIndex": 20},
            "destinationIndex": 0,
        }}])

    @patch("applications.drive_sync._service_for_sheets")
    def test_historial_column_expands_grid_and_has_no_checkbox_validation(self, mock_service_factory):
        service = mock_service_factory.return_value
        drive_sync.ensure_google_spreadsheet_checkbox_columns(
            "sheet-123",
            [{"sheet_id": 7, "column_index": 19, "column_count": 19,
              "header": "Historial", "checkbox": False}],
        )
        requests = service.spreadsheets.return_value.batchUpdate.call_args.kwargs["body"]["requests"]
        self.assertEqual(requests[0]["appendDimension"]["length"], 1)
        self.assertEqual(requests[1]["updateCells"]["rows"][0]["values"][0],
                         {"userEnteredValue": {"stringValue": "Historial"}})
        self.assertFalse(any("setDataValidation" in request for request in requests))

    @patch("applications.drive_sync._service_for_sheets")
    def test_tab_read_preserves_exact_google_title_whitespace(self, mock_service_factory):
        service = Mock()
        spreadsheets = service.spreadsheets.return_value
        spreadsheets.get.return_value.execute.return_value = {
            "spreadsheetId": "sheet-123",
            "properties": {"title": "Participants"},
            "sheets": [
                {"properties": {"sheetId": 1, "title": "Mentoras ", "index": 0},
                 "tables": [{"range": {"startColumnIndex": 2}, "columnProperties": [
                     {"columnIndex": 1, "columnType": "BOOLEAN"},
                 ]}]},
            ],
        }
        spreadsheets.values.return_value.batchGetByDataFilter.return_value.execute.return_value = {
            "valueRanges": [
                {
                    "dataFilters": [{"gridRange": {"sheetId": 1}}],
                    "valueRange": {"values": [["Email"], ["person@example.com"]]},
                }
            ],
        }
        spreadsheets.getByDataFilter.return_value.execute.return_value = {
            "sheets": [
                {
                    "properties": {"sheetId": 1},
                    "data": [
                        {
                            "startColumn": 0,
                            "rowData": [
                                {
                                    "values": [
                                        {},
                                        {
                                            "dataValidation": {
                                                "condition": {"type": "BOOLEAN"}
                                            }
                                        },
                                    ]
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        mock_service_factory.return_value = service

        result = drive_sync.fetch_google_spreadsheet_tabs(
            "https://docs.google.com/spreadsheets/d/sheet-123/edit"
        )

        self.assertEqual(result["tabs"][0]["title"], "Mentoras ")
        self.assertEqual(result["tabs"][0]["checkbox_column_indexes"], [1, 3])
        self.assertEqual(
            spreadsheets.values.return_value.batchGetByDataFilter.call_args.kwargs["body"]["dataFilters"],
            [{"gridRange": {"sheetId": 1}}],
        )

    @patch("applications.drive_sync._service_for_sheets")
    def test_tab_read_preserves_grid_and_typed_table_dropdown_choices(self, mock_service_factory):
        spreadsheets = mock_service_factory.return_value.spreadsheets.return_value
        classic_options = ["Activa", "NC Personal", " Estado nuevo "]
        table_options = ["NC - Sin Respuesta", "Reubicación pendiente", "Graduada"]

        def validation(options):
            return {"condition": {"type": "ONE_OF_LIST", "values": [
                {"userEnteredValue": option} for option in options
            ]}}

        spreadsheets.get.return_value.execute.return_value = {
            "spreadsheetId": "sheet-123",
            "properties": {"title": "Participants"},
            "sheets": [{
                "properties": {"sheetId": 7, "title": "G10 Mentoras", "index": 0},
                "tables": [{
                    "range": {"startColumnIndex": 3},
                    "columnProperties": [
                        {"columnIndex": 1, "columnType": "DROPDOWN",
                         "dataValidationRule": validation(table_options)},
                        {"columnIndex": 2, "columnType": "BOOLEAN"},
                    ],
                }],
            }],
        }
        raw_values = [
            ["Email", "Estatus", "Notas", "Owner", "Estado", "Acta"],
            ["mentor@example.com", " Estado nuevo ", "", "", "Reubicación pendiente", True],
        ]
        spreadsheets.values.return_value.batchGetByDataFilter.return_value.execute.return_value = {
            "valueRanges": [{
                "dataFilters": [{"gridRange": {"sheetId": 7}}],
                "valueRange": {"values": raw_values},
            }],
        }
        spreadsheets.getByDataFilter.return_value.execute.return_value = {
            "sheets": [{"properties": {"sheetId": 7}, "data": [{
                "startColumn": 1,
                "startRow": 1,
                "rowData": [{"values": [
                    {"dataValidation": validation(classic_options)}, {}, {},
                    {"dataValidation": validation(["Old table status"])},
                ]}],
            }]}],
        }

        result = drive_sync.fetch_google_spreadsheet_tabs("sheet-123")

        tab = result["tabs"][0]
        self.assertEqual(tab["dropdown_columns"], [
            {"index": 1, "options": classic_options},
            {"index": 4, "options": table_options},
        ])
        self.assertEqual(tab["checkbox_column_indexes"], [5])
        self.assertEqual(tab["values"], raw_values)
        self.assertEqual(tab["values"][1][1], " Estado nuevo ")
        self.assertEqual(tab["values"][1][4], "Reubicación pendiente")

    @patch("googleapiclient.discovery.build")
    @patch("google.oauth2.credentials.Credentials")
    def test_sheets_service_reuses_existing_drive_oauth_scope(
        self,
        mock_user_credentials,
        mock_build,
    ):
        drive_sync._build_sheets_service(
            "",
            oauth_client_id="client-id",
            oauth_client_secret="client-secret",
            oauth_refresh_token="refresh-token",
        )

        self.assertEqual(
            mock_user_credentials.call_args.kwargs["scopes"],
            ["https://www.googleapis.com/auth/drive"],
        )
        mock_build.assert_called_once_with(
            "sheets",
            "v4",
            credentials=mock_user_credentials.return_value,
            cache_discovery=False,
        )

    def test_disabled_sheets_api_error_is_actionable(self):
        raw_error = (
            "SERVICE_DISABLED: Google Sheets API has not been used in project 1052922067631 "
            "before or it is disabled. service=sheets.googleapis.com "
            "activationUrl=https://console.developers.google.com/apis/api/"
            "sheets.googleapis.com/overview?project=1052922067631"
        )

        message = drive_sync._friendly_sheets_error(RuntimeError(raw_error))

        self.assertIn("Google Sheets API is disabled for project 1052922067631", message)
        self.assertIn("overview?project=1052922067631", message)


class BulkEmailComposeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            email="bulk-admin@example.com",
            password="password",
        )
        self.client.force_login(self.user)

    def test_recipient_parser_deduplicates_and_reports_invalid_addresses(self):
        valid, invalid = _parse_bulk_email_recipients(
            "One@Example.com; two@example.com\none@example.com bad-address"
        )
        self.assertEqual(valid, ["one@example.com", "two@example.com"])
        self.assertEqual(invalid, ["bad-address"])

    def test_bulk_email_hides_recipients_and_sends_in_batches(self):
        recipients = [f"person{index}@example.com" for index in range(41)]
        response = self.client.post(
            reverse("admin_bulk_email_compose"),
            {
                "recipients": "\n".join(recipients),
                "reply_to": "team@example.com",
                "subject": "Program update",
                "message_body": "Hello everyone,\n\nThis is an update.",
                "confirm_send": "yes",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Email queued for 41 recipient(s)")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [])
        self.assertEqual(len(mail.outbox[0].bcc), 40)
        self.assertEqual(len(mail.outbox[1].bcc), 1)
        self.assertEqual(mail.outbox[0].reply_to, ["team@example.com"])

    def test_send_requires_explicit_confirmation(self):
        response = self.client.post(
            reverse("admin_bulk_email_compose"),
            {
                "recipients": "person@example.com",
                "subject": "Subject",
                "message_body": "Message",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Confirm that you are ready", status_code=400)
        self.assertEqual(len(mail.outbox), 0)

    def test_application_update_email_sends_to_people_who_filled_specific_form(self):
        target_form = FormDefinition.objects.create(slug="G991_M_A1", name="Mentoras junio")
        other_form = FormDefinition.objects.create(slug="G992_M_A1", name="Other")
        Application.objects.create(form=target_form, name="One", email="one@example.com")
        Application.objects.create(form=target_form, name="Duplicate", email="One@Example.com")
        Application.objects.create(form=target_form, name="Two", email="two@example.com")
        Application.objects.create(form=other_form, name="Other", email="other@example.com")

        self.assertEqual(
            _application_email_recipients_for_form(target_form),
            ["one@example.com", "two@example.com"],
        )

        response = self.client.post(
            reverse("admin_send_application_update_email", args=[target_form.slug]),
            {"message_body": "Seguimos trabajando en la selección."},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Correo enviado para G991_M_A1: 2 destinataria(s).")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, "contacto@clubemprendo.org")
        self.assertEqual(mail.outbox[0].to, [])
        self.assertEqual(mail.outbox[0].bcc, ["one@example.com", "two@example.com"])
        self.assertIn("Seguimos trabajando", mail.outbox[0].body)


class SubmissionApprovalFilterTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            email="submission-filter@example.com",
            password="password",
        )
        self.client.force_login(user)
        self.form_def = FormDefinition.objects.create(
            slug="G990_M_A1",
            name="Approval filter test",
        )
        Application.objects.create(
            form=self.form_def,
            name="Approved Person",
            email="approved@example.com",
            approved_for_grading=True,
        )
        Application.objects.create(
            form=self.form_def,
            name="Rejected Person",
            email="rejected@example.com",
            approved_for_grading=False,
        )

    def test_form_submission_view_filters_for_approval_page(self):
        response = self.client.get(
            reverse("admin_database_form_detail", args=[self.form_def.slug]),
            {"approval": "approved"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Received approval page")
        self.assertContains(response, "approved@example.com")
        self.assertNotContains(response, "rejected@example.com")
        self.assertContains(response, "Showing <strong>1</strong> of <strong>2</strong> submissions.", html=True)

    def test_form_submission_view_filters_for_non_approved_page(self):
        response = self.client.get(
            reverse("admin_database_form_detail", args=[self.form_def.slug]),
            {"approval": "not_approved"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "rejected@example.com")
        self.assertNotContains(response, "approved@example.com")


class MentorGradingRequirementSchemaTests(TestCase):
    def test_current_aggregate_schema_passes_when_both_confirmations_are_yes(self):
        row = {"meets_requirements": "yes", "available_period": "yes"}
        self.assertEqual(mentor_disqualification_reasons(row), [])

    def test_current_aggregate_schema_reports_only_explicit_failed_confirmation(self):
        row = {"meets_requirements": "yes", "availability_ok": "no"}
        self.assertEqual(mentor_disqualification_reasons(row), ["availability_ok"])

    def test_legacy_individual_schema_supports_dated_period_slug(self):
        row = {
            "req_basic_woman": "yes",
            "req_basic_latam": "yes",
            "req_basic_business_exp": "yes",
            "req_basic_punctual": "yes",
            "req_basic_internet_device": "yes",
            "req_basic_training": "yes",
            "req_basic_surveys": "yes",
            "req_avail_sept_dec": "yes",
            "req_avail_2hrs_week": "yes",
            "req_avail_kickoff": "yes",
        }
        self.assertEqual(mentor_disqualification_reasons(row), [])

    def test_unknown_schema_does_not_disqualify_for_missing_legacy_fields(self):
        self.assertEqual(mentor_disqualification_reasons({"email": "person@example.com"}), [])


class EmprendedoraGradingRequirementSchemaTests(TestCase):
    def test_current_aggregate_schema_passes_when_confirmations_are_affirmative(self):
        row = {"meets_requirements": "sí", "available_period": "yes_ok"}
        self.assertEqual(emprendedora_disqualification_reasons(row), [])

    def test_current_aggregate_schema_reports_explicit_failed_confirmation(self):
        row = {"meets_requirements": "yes", "available_period": "no"}
        self.assertEqual(emprendedora_disqualification_reasons(row), ["available_period"])

    def test_missing_legacy_fields_do_not_disqualify_current_form(self):
        self.assertEqual(emprendedora_disqualification_reasons({"email": "person@example.com"}), [])

    def test_legacy_fields_are_checked_when_present(self):
        row = {"internet_access": "no", "commit_3_months": "yes"}
        self.assertEqual(emprendedora_disqualification_reasons(row), ["internet_access"])


class GradedFileDownloadTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            email="graded-download@example.com",
            password="password",
        )
        self.client.force_login(self.user)

    def test_latest_download_routes_use_latest_file_for_slug(self):
        GradedFile.objects.create(
            form_slug="G997_E_A1",
            csv_text="Status,score\nold,1%\n",
        )
        latest = GradedFile.objects.create(
            form_slug="G997_E_A1",
            csv_text="Status,score\nnew,99%\n",
        )

        response = self.client.get(
            reverse("admin_grading_download_latest_csv", args=["G997_E_A1"])
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("new,99%", response.content.decode())
        self.assertNotIn("old,1%", response.content.decode())
        self.assertIn(f'filename="G997_E_A1_graded.csv"', response["Content-Disposition"])

        excel_response = self.client.get(
            reverse("admin_grading_download_latest_excel", args=["G997_E_A1"])
        )
        self.assertEqual(excel_response.status_code, 200)
        self.assertEqual(
            excel_response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn(str(latest.form_slug), excel_response["Content-Disposition"])

    def test_sheet_view_warns_when_saved_graded_file_has_legacy_layout(self):
        GradedFile.objects.create(
            form_slug="G998_E_A1",
            csv_text="Status,score,score_exp,full_name,email,grading_rubric\nN/A,NA,Disqualified,x,x@example.com,old\n",
        )

        response = self.client.get(reverse("admin_grading_live_sheet", args=["G998_E_A1"]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "old grading layout")
        self.assertContains(response, "Grade (live)")


class TermsAndConditionsQuestionTests(TestCase):
    def setUp(self):
        self.form_def = FormDefinition.objects.create(
            slug="terms_test",
            name="Terms Test",
        )
        self.question = Question.objects.create(
            form=self.form_def,
            text="¿Aceptas los términos y condiciones?",
            slug="terms",
            field_type=Question.TERMS_ACCEPTANCE,
            terms_content=(
                "<div data-ce-rich-text=\"1\"><h2>Uso de información</h2>"
                "<p>Utilizaremos la información para gestionar la aplicación.</p></div>"
            ),
            required=True,
            position=1,
        )

    def test_application_renders_unselected_yes_no_and_terms_link(self):
        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )
        html = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Selecciona")
        self.assertContains(response, "si aceptas los términos y condiciones.")
        self.assertContains(response, "Haz clic aquí para ver los detalles.")
        self.assertContains(
            response,
            reverse(
                "application_terms",
                kwargs={
                    "form_slug": self.form_def.slug,
                    "question_id": self.question.id,
                },
            ),
        )
        self.assertNotIn('checked="checked"', html)
        self.assertEqual(html.count('name="q_terms"'), 2)

    def test_terms_page_shows_content_for_the_exact_question(self):
        response = self.client.get(
            reverse(
                "application_terms",
                kwargs={
                    "form_slug": self.form_def.slug,
                    "question_id": self.question.id,
                },
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Términos y condiciones")
        self.assertContains(response, "Uso de información")
        self.assertContains(
            response,
            "Utilizaremos la información para gestionar la aplicación.",
        )

    def test_terms_page_can_be_shown_in_the_application_viewer(self):
        url = reverse(
            "application_terms",
            kwargs={"form_slug": self.form_def.slug, "question_id": self.question.id},
        )
        embedded = self.client.get(url, {"embed": "1"})

        self.assertEqual(embedded.status_code, 200)
        self.assertEqual(embedded["X-Frame-Options"], "SAMEORIGIN")
        self.assertContains(embedded, 'class="ce-embed"')
        self.assertContains(embedded, "Uso de información")
        self.assertNotContains(self.client.get(url), 'class="ce-embed"')

    def test_terms_page_rejects_question_from_another_application(self):
        other_form = FormDefinition.objects.create(slug="other_terms", name="Other")

        response = self.client.get(
            reverse(
                "application_terms",
                kwargs={
                    "form_slug": other_form.slug,
                    "question_id": self.question.id,
                },
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_admin_fills_complete_terms_defaults_when_fields_are_blank(self):
        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "",
                "slug": "",
                "field_type": Question.TERMS_ACCEPTANCE,
                "terms_content": "",
                "required": "on",
                "position": "2",
                "active": "on",
                "show_if_conditions": "[]",
                "end_form_rules": "[]",
            },
            instance=Question(),
        )

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.text, "¿Aceptas los términos y condiciones?")
        self.assertIn("Términos y condiciones de participación", saved.terms_content)
        self.assertIn("Uso de la información", saved.terms_content)
        self.assertEqual(saved.slug, "aceptas_los_terminos_y_condiciones")


class ApplicationPageImageTests(TestCase):
    @staticmethod
    def _uploaded_image(name="page-image.png"):
        buffer = BytesIO()
        Image.new("RGB", (640, 360), color=(72, 106, 59)).save(
            buffer,
            format="PNG",
        )
        return SimpleUploadedFile(
            name,
            buffer.getvalue(),
            content_type="image/png",
        )

    def setUp(self):
        self.form_def = FormDefinition.objects.create(
            slug="page_image_test",
            name="Page Image Test",
            thanks_approved_message="Tu aplicación fue recibida.",
        )
        Question.objects.create(
            form=self.form_def,
            text="Optional response",
            slug="optional_response",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=1,
        )

    def test_forward_application_buttons_are_floating(self):
        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="ce-application-form"')
        self.assertContains(response, "ce-floating-forward")
        self.assertContains(response, "Enviar")

    def test_previous_application_button_is_floating(self):
        first_section = Section.objects.create(
            form=self.form_def,
            title="First section",
            position=1,
        )
        second_section = Section.objects.create(
            form=self.form_def,
            title="Second section",
            position=2,
        )
        self.form_def.questions.update(section=first_section)
        Question.objects.create(
            form=self.form_def,
            section=second_section,
            text="Second response",
            slug="second_response",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=2,
        )

        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ce-floating-back")
        self.assertContains(response, "Anterior")

    def test_editor_optimizes_and_stores_both_page_images(self):
        form = FormDefinitionAdminForm(
            data={
                "slug": self.form_def.slug,
                "name": self.form_def.name,
                "description": "",
                "default_section_title": "Questions",
                "thanks_approved_title": "",
                "thanks_approved_message": self.form_def.thanks_approved_message,
                "approval_email_name": "",
                "thanks_rejected_title": "",
                "thanks_rejected_message": "",
            },
            files={
                "intro_image_upload": self._uploaded_image("intro.png"),
                "approval_image_upload": self._uploaded_image("approval.png"),
            },
            instance=self.form_def,
        )

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertTrue(saved.intro_image_data.startswith("data:image/webp;base64,"))
        self.assertTrue(
            saved.thanks_approved_image_data.startswith("data:image/webp;base64,")
        )

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_editor_visibly_renders_both_upload_controls(self):
        user = get_user_model().objects.create_superuser(
            email="page-images-admin@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get(
            reverse(
                "admin:applications_formdefinition_change",
                args=[self.form_def.id],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Page images")
        self.assertContains(response, 'name="intro_page_title"')
        self.assertContains(response, "Intro page title")
        self.assertContains(response, 'name="intro_image_upload"')
        self.assertContains(response, 'name="approval_image_upload"')
        self.assertContains(response, "Intro page image")
        self.assertContains(response, "Approval page image")
        self.assertContains(response, 'name="intro_image_position"')
        self.assertContains(response, 'name="intro_image_alignment"')
        self.assertContains(response, 'name="intro_image_width"')
        self.assertContains(response, 'name="thanks_approved_image_position"')
        self.assertContains(response, 'name="thanks_approved_image_alignment"')
        self.assertContains(response, 'name="thanks_approved_image_width"')
        self.assertContains(response, "Available value keys")
        for placeholder in (
            "#(group number)",
            "#(day)",
            "#(month)",
            "#(year)",
            "#(respond_day)",
            "#(respond_month)",
        ):
            self.assertContains(response, placeholder)
        self.assertContains(response, "Below the intro text and questions")

    def test_intro_image_renders_on_the_intro_step(self):
        Question.objects.create(
            form=self.form_def,
            text="Email address",
            slug="email",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=0,
        )
        self.form_def.intro_image_data = "data:image/webp;base64,INTROIMAGE"
        self.form_def.intro_image_position = "below"
        self.form_def.intro_image_alignment = "right"
        self.form_def.intro_image_width = "small"
        self.form_def.save(update_fields=[
            "intro_image_data",
            "intro_image_position",
            "intro_image_alignment",
            "intro_image_width",
        ])

        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ce-page-image--intro")
        self.assertContains(response, "ce-page-image--small")
        self.assertContains(response, "ce-page-image--align-right")
        self.assertContains(response, "data:image/webp;base64,INTROIMAGE")
        self.assertContains(response, "Antes de comenzar")
        html = response.content.decode()
        self.assertGreater(
            html.index("data:image/webp;base64,INTROIMAGE"),
            html.index("Email address"),
        )

    def test_custom_intro_page_title_renders_on_public_application(self):
        self.form_def.intro_page_title = "Información importante"
        self.form_def.description = "Lee esto antes de continuar."
        self.form_def.save(update_fields=["intro_page_title", "description"])

        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Información importante")
        self.assertNotContains(response, ">Antes de comenzar</h2>")

    def test_inline_intro_image_suppresses_duplicate_standalone_image(self):
        self.form_def.description = (
            '<div data-ce-rich-text="1"><p>Welcome</p>'
            '<img src="data:image/webp;base64,INLINEIMAGE" '
            'style="width: 30%; float: right;"></div>'
        )
        self.form_def.intro_image_data = "data:image/webp;base64,STANDALONEIMAGE"
        self.form_def.save(update_fields=["description", "intro_image_data"])

        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "data:image/webp;base64,INLINEIMAGE")
        self.assertNotContains(response, "data:image/webp;base64,STANDALONEIMAGE")

    def test_inline_intro_image_moves_below_intro_questions(self):
        Question.objects.create(
            form=self.form_def,
            text="Email address",
            slug="email",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=0,
        )
        self.form_def.description = (
            '<div data-ce-rich-text="1"><p>Welcome</p>'
            '<img src="data:image/webp;base64,INLINEIMAGE" alt=""></div>'
        )
        self.form_def.intro_image_position = "below"
        self.form_def.save(update_fields=["description", "intro_image_position"])

        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertContains(response, "data:image/webp;base64,INLINEIMAGE", count=1)
        self.assertLess(html.index("Welcome"), html.index("Email address"))
        self.assertLess(
            html.index("Email address"),
            html.index("data:image/webp;base64,INLINEIMAGE"),
        )

    def test_existing_inline_and_uploaded_intro_images_are_backfilled_below(self):
        inline_form = FormDefinition.objects.create(
            slug="old_inline_image",
            name="Old inline image",
            description=(
                '<div data-ce-rich-text="1">'
                '<img src="data:image/webp;base64,OLDINLINE"></div>'
            ),
            intro_image_position="above",
        )
        uploaded_form = FormDefinition.objects.create(
            slug="old_uploaded_image",
            name="Old uploaded image",
            intro_image_data="data:image/webp;base64,OLDUPLOADED",
            intro_image_position="above",
        )
        image_free_form = FormDefinition.objects.create(
            slug="old_without_image",
            name="Old without image",
            intro_image_position="above",
        )
        migration = importlib.import_module(
            "applications.migrations.0067_backfill_all_intro_image_positions"
        )

        migration.move_all_existing_intro_images_below(django_apps, None)

        inline_form.refresh_from_db()
        uploaded_form.refresh_from_db()
        image_free_form.refresh_from_db()
        self.assertEqual(inline_form.intro_image_position, "below")
        self.assertEqual(uploaded_form.intro_image_position, "below")
        self.assertEqual(image_free_form.intro_image_position, "above")

    def test_approval_image_renders_from_small_session_reference(self):
        self.form_def.thanks_approved_image_data = (
            "data:image/webp;base64,APPROVALIMAGE"
        )
        self.form_def.thanks_approved_image_position = "below"
        self.form_def.thanks_approved_image_alignment = "left"
        self.form_def.thanks_approved_image_width = "medium"
        self.form_def.save(update_fields=[
            "thanks_approved_image_data",
            "thanks_approved_image_position",
            "thanks_approved_image_alignment",
            "thanks_approved_image_width",
        ])
        payload = _thanks_override_payload(
            form_def=self.form_def,
            kind="a1",
            approved=True,
            disqualified=False,
            group_num="",
            track="",
        )
        self.assertEqual(payload["approval_image_form_id"], self.form_def.id)
        self.assertNotIn("approval_image_data", payload)
        session = self.client.session
        session["ce_thanks_payload"] = payload
        session.save()

        response = self.client.get(reverse("application_thanks"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ce-page-image--approval")
        self.assertContains(response, "ce-page-image--medium")
        self.assertContains(response, "ce-page-image--align-left")
        self.assertContains(response, "data:image/webp;base64,APPROVALIMAGE")
        self.assertContains(response, "Tu aplicación fue recibida.")
        html = response.content.decode()
        self.assertGreater(
            html.index("data:image/webp;base64,APPROVALIMAGE"),
            html.index("Tu aplicación fue recibida."),
        )

    def test_google_ads_tag_loads_and_conversion_fires_once_from_session(self):
        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )
        self.assertContains(
            response,
            "https://www.googletagmanager.com/gtag/js?id=AW-18266463644",
        )
        self.assertNotContains(response, "fNUjCPOq5tocEJy7kIZE")

        session = self.client.session
        session["ce_thanks_payload"] = {
            "kind": "a1",
            "approved": True,
            "google_ads_conversion_transaction_id": "application-987",
        }
        session.save()

        response = self.client.get(reverse("application_thanks"))
        self.assertContains(
            response,
            r"AW\u002D18266463644/fNUjCPOq5tocEJy7kIZE",
        )
        self.assertContains(response, r"'transaction_id': 'application\u002D987'")

        response = self.client.get(reverse("application_thanks"))
        self.assertNotContains(response, "fNUjCPOq5tocEJy7kIZE")

    def test_inline_approval_image_suppresses_duplicate_standalone_image(self):
        payload = {
            "custom_message_body": (
                '<div data-ce-rich-text="1"><p>Received</p>'
                '<img src="data:image/webp;base64,INLINEAPPROVAL"></div>'
            ),
            "approval_image_form_id": self.form_def.id,
        }
        self.form_def.thanks_approved_image_data = (
            "data:image/webp;base64,STANDALONEAPPROVAL"
        )
        self.form_def.save(update_fields=["thanks_approved_image_data"])

        hydrated = _hydrate_approval_image(payload)

        self.assertNotIn("approval_image_data", hydrated)
        self.assertNotIn("approval_image_form_id", hydrated)


class ApplicationDraftTrackingTests(TestCase):
    def setUp(self):
        self.form_def = FormDefinition.objects.create(slug="draft_test", name="Draft Test")
        self.question = Question.objects.create(
            form=self.form_def,
            text="Tell us about yourself",
            slug="about",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=1,
        )

    def test_autosave_creates_and_updates_same_draft(self):
        url = reverse("application_draft_autosave", args=[self.form_def.slug])
        response = self.client.post(
            url,
            data=json.dumps({
                "answers": {"q_about": "Started answer"},
                "email": "person@example.com",
                "current_section": 2,
                "total_sections": 4,
                "answered_questions": 1,
                "total_questions": 8,
                "progress_percent": 13,
                "last_question_slug": "about",
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        token = response.json()["token"]
        response = self.client.post(
            url,
            data=json.dumps({"token": token, "answers": {"q_about": "Updated"}, "progress_percent": 25}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ApplicationDraft.objects.count(), 1)
        draft = ApplicationDraft.objects.get()
        self.assertEqual(draft.answers["q_about"], "Updated")
        self.assertEqual(draft.progress_percent, 25)

    def test_autosave_ignores_page_load_without_real_interaction(self):
        response = self.client.post(
            reverse("application_draft_autosave", args=[self.form_def.slug]),
            data=json.dumps({
                "token": str(uuid.uuid4()),
                "visitor_id": str(uuid.uuid4()),
                "answers": {},
                "answered_questions": 0,
                "progress_percent": 0,
                "current_section": 1,
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ignored"])
        self.assertFalse(ApplicationDraft.objects.exists())

    def test_autosave_reuses_incomplete_draft_for_same_browser(self):
        visitor_id = uuid.uuid4()
        url = reverse("application_draft_autosave", args=[self.form_def.slug])
        first = self.client.post(
            url,
            data=json.dumps({
                "token": str(uuid.uuid4()),
                "visitor_id": str(visitor_id),
                "interacted": True,
                "answers": {"q_about": "First"},
            }),
            content_type="application/json",
        )
        second = self.client.post(
            url,
            data=json.dumps({
                "token": str(uuid.uuid4()),
                "visitor_id": str(visitor_id),
                "interacted": True,
                "answers": {"q_about": "Returned"},
            }),
            content_type="application/json",
        )

        self.assertEqual(ApplicationDraft.objects.count(), 1)
        self.assertEqual(second.json()["token"], first.json()["token"])
        self.assertEqual(ApplicationDraft.objects.get().answers["q_about"], "Returned")

    def test_public_form_waits_for_interaction_before_autosaving(self):
        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug])
        )

        self.assertContains(response, "const visitorStorageKey")
        self.assertContains(response, "if (!interacted) return;")
        self.assertNotContains(response, "window.setTimeout(save, 1000)")

    def test_successful_submission_marks_draft_completed(self):
        draft = ApplicationDraft.objects.create(form=self.form_def, progress_percent=50)
        response = self.client.post(
            reverse("apply_by_slug", args=[self.form_def.slug]),
            {"q_about": "Finished", "_draft_token": str(draft.token)},
        )
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertIsNotNone(draft.completed_at)
        self.assertIsNotNone(draft.application)
        self.assertEqual(draft.application.answers.get().value, "Finished")

    def test_immediate_submission_creates_completed_draft_without_prior_autosave(self):
        token = uuid.uuid4()
        response = self.client.post(
            reverse("apply_by_slug", args=[self.form_def.slug]),
            {"q_about": "Fast finish", "_draft_token": str(token)},
        )
        self.assertEqual(response.status_code, 302)
        draft = ApplicationDraft.objects.get(token=token)
        self.assertIsNotNone(draft.completed_at)
        self.assertIsNotNone(draft.application_id)

    def test_admin_progress_dashboard_shows_abandoned_location(self):
        draft = ApplicationDraft.objects.create(
            form=self.form_def,
            email="person@example.com",
            current_section=3,
            total_sections=5,
            progress_percent=45,
            last_question_slug="about",
        )
        ApplicationDraft.objects.filter(pk=draft.pk).update(
            updated_at=timezone.now() - timedelta(hours=25)
        )
        user = get_user_model().objects.create_superuser(email="admin@example.com", password="password")
        self.client.force_login(user)
        response = self.client.get(reverse("admin_application_progress_dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "person@example.com")
        self.assertContains(response, "Section 3 of 5")
        self.assertContains(response, "Tell us about yourself")

    def test_draft_resume_link_restores_saved_answers(self):
        draft = ApplicationDraft.objects.create(
            form=self.form_def,
            answers={"q_about": "Saved introduction answer"},
            email="person@example.com",
            progress_percent=20,
        )

        response = self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug]),
            {"draft": str(draft.token)},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Saved introduction answer")
        self.assertContains(response, str(draft.token).replace("-", "\\u002D"))

    def test_incomplete_reminder_candidates_exclude_completed_and_rejected_people(self):
        group = FormGroup.objects.create(
            number=914,
            start_month="August",
            end_month="November",
            year=2026,
        )
        self.form_def.group = group
        self.form_def.save(update_fields=["group"])
        ApplicationDraft.objects.create(
            form=self.form_def,
            name="Older duplicate",
            email="eligible@example.com",
            progress_percent=10,
        )
        eligible = ApplicationDraft.objects.create(
            form=self.form_def,
            name="Eligible Person",
            email="eligible@example.com",
            progress_percent=40,
        )
        for email, approved in (
            ("completed@example.com", True),
            ("rejected@example.com", False),
        ):
            app = Application.objects.create(
                form=self.form_def,
                name=email,
                email=email,
                approved_for_grading=approved,
            )
            ApplicationDraft.objects.create(
                form=self.form_def,
                application=app,
                name=email,
                email=email,
                completed_at=timezone.now(),
            )
            ApplicationDraft.objects.create(
                form=self.form_def,
                name=f"Old {email}",
                email=email,
                progress_percent=30,
            )
        ApplicationDraft.objects.create(
            form=self.form_def,
            name="No Email",
            email="",
            progress_percent=50,
        )

        candidates = (
            admin_dashboard_views._incomplete_application_reminder_drafts(
                group.id,
            )
        )

        self.assertEqual([draft.id for draft in candidates], [eligible.id])

    @patch("applications.admin_dashboard_views.threading.Thread")
    def test_group_reminder_button_starts_email_with_secure_resume_link(
        self,
        mock_thread,
    ):
        group = FormGroup.objects.create(
            number=915,
            start_month="August",
            end_month="November",
            year=2026,
        )
        self.form_def.group = group
        self.form_def.save(update_fields=["group"])
        draft = ApplicationDraft.objects.create(
            form=self.form_def,
            name="Reminder Person",
            email="reminder@example.com",
            progress_percent=45,
        )
        user = get_user_model().objects.create_superuser(
            email="reminder-admin@example.com",
            password="password",
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse("admin_send_incomplete_application_reminders"),
            {"group": str(group.id), "form": self.form_def.slug},
        )

        self.assertEqual(response.status_code, 302)
        mock_thread.return_value.start.assert_called_once()
        candidates = mock_thread.call_args.kwargs.get("args", ())[0]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["email"], "reminder@example.com")
        self.assertIn(f"?draft={draft.token}", candidates[0]["resume_url"])
        cache.delete(
            f"admin:incomplete-application-reminders:{group.id}:{self.form_def.slug}"
        )

    def test_admin_can_save_incomplete_reminder_template_for_group(self):
        group = FormGroup.objects.create(
            number=918,
            start_month="August",
            end_month="November",
            year=2026,
        )
        user = get_user_model().objects.create_superuser(
            email="reminder-template-admin@example.com",
            password="password",
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse("admin_save_incomplete_application_reminder_template"),
            {
                "group": group.id,
                "status": "abandoned",
                "reminder_subject": "Termina {{ form_name }}",
                "reminder_body": "{{ greeting }}\n\nContinúa aquí:\n{{ resume_url }}",
                "template_action": "save",
            },
        )

        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.incomplete_reminder_subject, "Termina {{ form_name }}")
        self.assertIn("{{ resume_url }}", group.incomplete_reminder_body)

    def test_incomplete_reminder_worker_renders_saved_placeholders(self):
        lock_key = "test:incomplete-reminder-template"
        cache.set(lock_key, "1", timeout=60)

        admin_dashboard_views._send_incomplete_application_reminders_worker(
            [
                {
                    "email": "recipient@example.com",
                    "name": "Ana",
                    "form_name": "Aplicación Mentora",
                    "resume_url": "https://example.com/resume?draft=abc",
                }
            ],
            "Grupo Prueba",
            "Termina {{ form_name }} — {{ group_label }}",
            "{{ greeting }}\n\nRetoma tu solicitud:\n{{ resume_url }}",
            lock_key,
        )

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "Termina Aplicación Mentora — Grupo Prueba")
        self.assertIn("Hola Ana,", message.body)
        self.assertIn("https://example.com/resume?draft=abc", message.body)
        self.assertIn("Continuar mi aplicación", message.alternatives[0].content)
        self.assertIsNone(cache.get(lock_key))

    def test_group_dashboard_separates_rejected_and_shows_progress_funnel(self):
        group = FormGroup.objects.create(
            number=916,
            start_month="August",
            end_month="November",
            year=2026,
        )
        self.form_def.group = group
        self.form_def.save(update_fields=["group"])
        ApplicationDraft.objects.create(
            form=self.form_def,
            name="Incomplete Person",
            email="incomplete@example.com",
            progress_percent=62,
            current_section=3,
            total_sections=6,
        )
        rejected_app = Application.objects.create(
            form=self.form_def,
            name="Rejected Person",
            email="rejected@example.com",
            approved_for_grading=False,
        )
        ApplicationDraft.objects.create(
            form=self.form_def,
            application=rejected_app,
            name="Rejected Person",
            email="rejected@example.com",
            progress_percent=30,
            completed_at=timezone.now(),
        )
        user = get_user_model().objects.create_superuser(
            email="progress-admin@example.com",
            password="password",
        )
        self.client.force_login(user)

        response = self.client.get(
            reverse("admin_application_progress_dashboard"),
            {"group": group.id, "status": "all"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Progress funnel")
        self.assertContains(response, "Where incomplete applicants stopped")
        self.assertContains(response, "Edit and preview reminder email")
        self.assertContains(response, 'id="edit-reminder-email-button"')
        self.assertContains(response, "Edit reminder email</button>")
        self.assertContains(response, 'id="reminder-email-editor"')
        self.assertContains(response, "Save reminder email")
        self.assertContains(response, "Rejected")
        self.assertContains(response, "Section 3 of 6")
        self.assertEqual(response.context["summary"]["rejected"], 1)
        self.assertEqual(response.context["reminder_count"], 1)

    def test_dashboard_excludes_empty_opens_and_dedupes_browser_email_chain(self):
        visitor_id = uuid.uuid4()
        ApplicationDraft.objects.create(form=self.form_def)
        ApplicationDraft.objects.create(
            form=self.form_def,
            visitor_id=visitor_id,
            answers={"q_about": "Browser draft"},
            progress_percent=25,
        )
        ApplicationDraft.objects.create(
            form=self.form_def,
            visitor_id=visitor_id,
            email="same@example.com",
            answers={"q_about": "Identified draft"},
            progress_percent=50,
        )
        ApplicationDraft.objects.create(
            form=self.form_def,
            email="same@example.com",
            answers={"q_about": "Other browser"},
            progress_percent=75,
        )
        user = get_user_model().objects.create_superuser(
            email="dedupe-admin@example.com",
            password="password",
        )
        self.client.force_login(user)

        response = self.client.get(
            reverse("admin_application_progress_dashboard"),
            {"form": self.form_def.slug, "status": "all"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["summary"]["started"], 1)
        self.assertEqual(response.context["summary"]["empty_drafts"], 1)
        self.assertContains(response, "Genuine starts")
        self.assertContains(response, "Empty drafts excluded")
        self.assertContains(response, "Active within 24h")

    def test_dashboard_keeps_different_emails_on_shared_browser_separate(self):
        visitor_id = uuid.uuid4()
        for email in ("first@example.com", "second@example.com"):
            ApplicationDraft.objects.create(
                form=self.form_def,
                visitor_id=visitor_id,
                email=email,
                answers={"q_about": email},
                progress_percent=25,
            )
        user = get_user_model().objects.create_superuser(
            email="shared-browser-admin@example.com",
            password="password",
        )
        self.client.force_login(user)

        response = self.client.get(
            reverse("admin_application_progress_dashboard"),
            {"form": self.form_def.slug, "status": "all"},
        )

        self.assertEqual(response.context["summary"]["started"], 2)


class WebsiteTrafficTrackingTests(TestCase):
    def setUp(self):
        self.form_def = FormDefinition.objects.create(
            slug="traffic_test",
            name="Traffic Test",
            is_public=True,
        )

    def test_public_pageviews_use_one_anonymous_browser_cookie(self):
        url = reverse("apply_by_slug", args=[self.form_def.slug])

        first = self.client.get(url, HTTP_USER_AGENT="Mozilla/5.0")
        second = self.client.get(url, HTTP_USER_AGENT="Mozilla/5.0")

        self.assertEqual(first.status_code, 200)
        self.assertIn("ce_traffic_visitor", first.cookies)
        self.assertEqual(WebsiteTrafficVisit.objects.count(), 1)
        visit = WebsiteTrafficVisit.objects.get()
        self.assertEqual(visit.path, url)
        self.assertEqual(visit.pageviews, 2)
        self.assertEqual(
            str(visit.visitor_id),
            self.client.cookies["ce_traffic_visitor"].value,
        )
        self.assertNotIn("?", visit.path)
        self.assertEqual(second.status_code, 200)

    def test_admin_and_bot_requests_are_excluded(self):
        self.client.get(
            reverse("apply_by_slug", args=[self.form_def.slug]),
            HTTP_USER_AGENT="Googlebot/2.1",
        )
        self.client.get("/admin/", HTTP_USER_AGENT="Mozilla/5.0")

        self.assertFalse(WebsiteTrafficVisit.objects.exists())

    def test_heartbeat_updates_activity_without_adding_pageview(self):
        page_url = reverse("apply_by_slug", args=[self.form_def.slug])
        self.client.get(page_url, HTTP_USER_AGENT="Mozilla/5.0")
        visit = WebsiteTrafficVisit.objects.get()
        original_pageviews = visit.pageviews

        response = self.client.get(
            reverse("website_traffic_heartbeat"),
            {"path": page_url},
            HTTP_USER_AGENT="Mozilla/5.0",
        )

        visit.refresh_from_db()
        self.assertEqual(response.status_code, 204)
        self.assertEqual(visit.pageviews, original_pageviews)

    def test_admin_dashboard_reports_active_daily_weekly_and_monthly_metrics(self):
        now = timezone.now()
        today = now.astimezone(admin_dashboard_views.BOGOTA_TIMEZONE).date()
        visitors = [uuid.uuid4(), uuid.uuid4()]
        WebsiteTrafficVisit.objects.create(
            visitor_id=visitors[0],
            visit_date=today,
            path="/apply/emprendedora/",
            pageviews=3,
            first_seen_at=now,
            last_seen_at=now,
        )
        WebsiteTrafficVisit.objects.create(
            visitor_id=visitors[1],
            visit_date=today - timedelta(days=3),
            path="/apply/mentora/",
            pageviews=2,
            first_seen_at=now - timedelta(days=3),
            last_seen_at=now - timedelta(days=3),
        )
        user = get_user_model().objects.create_superuser(
            email="traffic-admin@example.com",
            password="password",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("admin_website_traffic_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Website Traffic")
        self.assertContains(response, "Active now")
        self.assertEqual(response.context["active_visitors"], 1)
        cards = {card["label"]: card for card in response.context["period_cards"]}
        self.assertEqual(cards["Today"]["visitors"], 1)
        self.assertEqual(cards["Today"]["pageviews"], 3)
        self.assertEqual(cards["Last 7 days"]["visitors"], 2)
        self.assertEqual(cards["Last 7 days"]["pageviews"], 5)


class QuestionAdminFormTests(TestCase):
    def setUp(self):
        self.form_def = FormDefinition.objects.create(
            slug="test_form",
            name="Test Form",
        )
        self.controller = Question.objects.create(
            form=self.form_def,
            text="Controller",
            slug="controller",
            field_type=Question.BOOLEAN,
            required=False,
            position=1,
        )

    def test_new_question_form_uses_initial_form_for_show_if_queryset(self):
        form = QuestionAdminForm(instance=Question(), initial={"form": self.form_def.id})
        self.assertIn(self.controller, form.fields["show_if_question"].queryset)

    def test_new_question_post_with_show_if_question_is_valid(self):
        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "Dependent",
                "slug": "dependent",
                "field_type": Question.SHORT_TEXT,
                "required": "on",
                "position": "2",
                "active": "on",
                "show_if_question": str(self.controller.id),
                "show_if_value": "yes",
                "show_if_conditions": "[]",
            },
            instance=Question(),
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        self.assertEqual(obj.show_if_question_id, self.controller.id)
        self.assertEqual(obj.show_if_value, "yes")

    def test_new_question_generates_internal_slug_when_editor_leaves_it_blank(self):
        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "¿Cuál es tu experiencia profesional?",
                "slug": "",
                "field_type": Question.SHORT_TEXT,
                "required": "on",
                "position": "2",
                "active": "on",
                "show_if_conditions": "[]",
                "end_form_rules": "[]",
            },
            instance=Question(),
        )

        self.assertTrue(form.is_valid(), form.errors)
        question = form.save()
        self.assertEqual(question.slug, "cual_es_tu_experiencia_profesional")

    def test_question_help_text_preserves_resizable_inline_image(self):
        rich_help = (
            '<div data-ce-rich-text="1"><p>Review this example:</p>'
            '<img src="data:image/webp;base64,UklGRg==" '
            'data-ce-align="center" data-ce-width="75" data-ce-free-resize="1" '
            'style="display:block;width:75%;max-width:100%;height:420px;'
            'margin-left:auto;margin-right:auto"></div>'
        )
        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "Question with visual guidance",
                "slug": "visual_guidance",
                "field_type": Question.SHORT_TEXT,
                "required": "on",
                "position": "2",
                "active": "on",
                "help_text_clean": rich_help,
                "show_if_conditions": "[]",
                "end_form_rules": "[]",
            },
            instance=Question(),
        )

        self.assertTrue(form.is_valid(), form.errors)
        question = form.save()
        self.assertEqual(question.help_text, rich_help)
        rendered = str(format_help_text(question.help_text))
        self.assertIn('data-ce-align="center"', rendered)
        self.assertIn('data-ce-width="75"', rendered)
        self.assertIn('data-ce-free-resize="1"', rendered)
        self.assertIn("height:420px", rendered.replace(" ", ""))

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_admin_editor_saves_new_questions_without_manual_slugs(self):
        empty_form = FormDefinition.objects.create(
            slug="empty_editor_form",
            name="Empty editor form",
        )
        user = get_user_model().objects.create_superuser(
            email="editor-save@example.com",
            password="test-password",
        )
        self.client.force_login(user)
        data = {
            "name": empty_form.name,
            "description": "",
            "slug": empty_form.slug,
            "group": "",
            "default_section_title": "Información",
            "questions-TOTAL_FORMS": "2",
            "questions-INITIAL_FORMS": "0",
            "questions-MIN_NUM_FORMS": "0",
            "questions-MAX_NUM_FORMS": "1000",
            "questions-0-id": "",
            "questions-0-form": str(empty_form.pk),
            "questions-0-position": "1",
            "questions-0-active": "on",
            "questions-0-slug": "",
            "questions-0-text": "New editor question",
            "questions-0-field_type": Question.SHORT_TEXT,
            "questions-0-answer_options": "",
            "questions-0-help_text_clean": "",
            "questions-0-section_token": "",
            "questions-0-required": "on",
            "questions-0-show_if_conditions": "[]",
            "questions-0-end_form_rules": "[]",
            "questions-0-pre_text": "",
            "_save": "Save",
        }
        for key, value in list(data.items()):
            if key.startswith("questions-0-"):
                data[key.replace("questions-0-", "questions-1-")] = value
        for prefix in ("stored_emails", "sections"):
            data.update({
                f"{prefix}-TOTAL_FORMS": "0",
                f"{prefix}-INITIAL_FORMS": "0",
                f"{prefix}-MIN_NUM_FORMS": "0",
                f"{prefix}-MAX_NUM_FORMS": "1000",
            })

        response = self.client.post(
            reverse("admin:applications_formdefinition_change", args=[empty_form.pk]),
            data,
        )

        self.assertEqual(response.status_code, 302, response.context and response.context["errors"])
        questions = list(empty_form.questions.order_by("position", "id"))
        self.assertEqual(len(questions), 2)
        self.assertEqual({question.text for question in questions}, {"New editor question"})
        self.assertEqual(
            {question.slug for question in questions},
            {"new_editor_question", "new_editor_question_2"},
        )

    def test_inline_delete_cleans_answers_choices_and_json_condition_references(self):
        controller = Question.objects.create(
            form=self.form_def,
            text="Controller to delete",
            slug="controller_to_delete",
            field_type=Question.CHOICE,
            position=2,
        )
        Choice.objects.create(question=controller, label="Yes", value="yes", position=1)
        dependent = Question.objects.create(
            form=self.form_def,
            text="Dependent",
            slug="dependent_on_deleted",
            field_type=Question.SHORT_TEXT,
            position=3,
            show_if_conditions=[{"question_id": controller.pk, "value": "yes"}],
        )
        section = Section.objects.create(
            form=self.form_def,
            title="Conditional on deleted question",
            position=1,
            show_if_conditions=[{"question_id": controller.pk, "value": "yes"}],
        )
        application = Application.objects.create(
            form=self.form_def,
            name="Existing applicant",
            email="applicant@example.com",
        )
        Answer.objects.create(application=application, question=controller, value="yes")

        formset = object.__new__(QuestionInlineFormSet)
        formset.delete_existing(controller, commit=True)

        self.assertFalse(Question.objects.filter(pk=controller.pk).exists())
        self.assertFalse(Answer.objects.filter(application=application).exists())
        dependent.refresh_from_db()
        section.refresh_from_db()
        self.assertEqual(dependent.show_if_conditions, [])
        self.assertEqual(section.show_if_conditions, [])
    def test_new_question_post_preserves_show_if_question_without_value(self):
        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "Dependent 2",
                "slug": "dependent_2",
                "field_type": Question.SHORT_TEXT,
                "required": "on",
                "position": "3",
                "active": "on",
                "show_if_question": str(self.controller.id),
                "show_if_value": "",
                "show_if_conditions": "[]",
            },
            instance=Question(),
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        self.assertEqual(obj.show_if_question_id, self.controller.id)
        self.assertEqual(obj.show_if_value, "")
        self.assertEqual(obj.show_if_conditions, [])

    def test_existing_question_updates_first_condition_from_legacy_fields(self):
        dependent = Question.objects.create(
            form=self.form_def,
            text="Dependent existing",
            slug="dependent_existing",
            field_type=Question.SHORT_TEXT,
            required=True,
            active=True,
            position=2,
            show_if_question=self.controller,
            show_if_value="yes",
            show_if_conditions=[{"question_id": self.controller.id, "value": "yes"}],
        )
        original_conditions = '[{"question_id": %d, "value": "yes"}]' % self.controller.id

        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "Dependent existing",
                "slug": "dependent_existing",
                "field_type": Question.SHORT_TEXT,
                "required": "on",
                "position": "2",
                "active": "on",
                "show_if_question": str(self.controller.id),
                "show_if_value": "no",
                "show_if_conditions": original_conditions,
            },
            instance=dependent,
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        self.assertEqual(obj.show_if_question_id, self.controller.id)
        self.assertEqual(obj.show_if_value, "no")
        self.assertEqual(obj.show_if_conditions[0]["value"], "no")

    def test_existing_question_keeps_widget_value_when_conditions_json_changes(self):
        dependent = Question.objects.create(
            form=self.form_def,
            text="Dependent widget",
            slug="dependent_widget",
            field_type=Question.SHORT_TEXT,
            required=True,
            active=True,
            position=3,
            show_if_question=self.controller,
            show_if_value="yes",
            show_if_conditions=[{"question_id": self.controller.id, "value": "yes"}],
        )
        changed_conditions = '[{"question_id": %d, "value": "no"}]' % self.controller.id

        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "Dependent widget",
                "slug": "dependent_widget",
                "field_type": Question.SHORT_TEXT,
                "required": "on",
                "position": "3",
                "active": "on",
                "show_if_question": str(self.controller.id),
                "show_if_value": "yes",
                "show_if_conditions": changed_conditions,
            },
            instance=dependent,
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        self.assertEqual(obj.show_if_value, "no")
        self.assertEqual(obj.show_if_conditions[0]["value"], "no")

    def test_legacy_first_condition_wins_when_both_inputs_change(self):
        dependent = Question.objects.create(
            form=self.form_def,
            text="Dependent both",
            slug="dependent_both",
            field_type=Question.SHORT_TEXT,
            required=True,
            active=True,
            position=4,
            show_if_question=self.controller,
            show_if_value="yes",
            show_if_conditions=[{"question_id": self.controller.id, "value": "yes"}],
        )

        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": "Dependent both",
                "slug": "dependent_both",
                "field_type": Question.SHORT_TEXT,
                "required": "on",
                "position": "4",
                "active": "on",
                "show_if_question": str(self.controller.id),
                "show_if_value": "no",
                "show_if_conditions": '[{"question_id": %d, "value": "yes"}, {"question_id": %d, "value": "yes"}]'
                % (self.controller.id, self.controller.id),
            },
            instance=dependent,
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        self.assertEqual(obj.show_if_value, "no")
        self.assertEqual(obj.show_if_conditions[0]["value"], "no")

    def test_answer_options_preserve_existing_values_and_add_unique_values(self):
        question = Question.objects.create(
            form=self.form_def,
            text="Pick one",
            slug="pick_one",
            field_type=Question.CHOICE,
            position=5,
        )
        Choice.objects.create(
            question=question,
            label="Old label",
            value="stable-grading-value",
            position=0,
        )
        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.id),
                "text": question.text,
                "slug": question.slug,
                "field_type": Question.CHOICE,
                "required": "on",
                "position": "5",
                "active": "on",
                "show_if_conditions": "[]",
                "answer_options": "Updated label\nUpdated label",
            },
            instance=question,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        choices = list(question.choices.order_by("position"))
        self.assertEqual([c.label for c in choices], ["Updated label", "Updated label"])
        self.assertEqual(choices[0].value, "stable-grading-value")
        self.assertEqual(choices[1].value, "updated-label")

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_form_editor_renders_simplified_builder_assets(self):
        StoredEmailTemplate.objects.create(
            form=self.form_def,
            name="Requirements rejection",
            subject="Your application",
            body="Thank you for applying.",
        )
        user = get_user_model().objects.create_superuser(
            email="builder@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get(
            reverse("admin:applications_formdefinition_change", args=[self.form_def.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Club Emprendo Forms")
        self.assertContains(response, "applications/css/form_builder.css")
        self.assertContains(response, "applications/js/form_builder.js")
        self.assertContains(response, "Show this question based on an answer")
        self.assertContains(response, "Dropdown")
        self.assertContains(response, "Stored emails")
        self.assertContains(response, "Approval page")
        self.assertContains(response, "Approval email")
        self.assertContains(response, "Rejection page")
        self.assertContains(response, "Rejection email")
        self.assertContains(response, 'name="approval_email_name"')
        self.assertContains(response, 'name="rejection_email_name"')
        self.assertContains(response, "Requirements rejection")
        self.assertContains(response, "End the application based on this answer")
        self.assertContains(
            response,
            "Uses the shared Rejection page and default Rejection email configured at the top of the editor",
        )
        self.assertNotContains(response, "Final page message")
        self.assertNotContains(response, "Confirmation messages")
        self.assertNotContains(response, "Email messages")
        self.assertNotContains(
            response,
            reverse("admin:applications_question_change", args=[self.controller.pk]),
        )
        self.assertContains(response, 'name="questions-0-section_token"')
        self.assertNotContains(response, 'name="questions-0-section"')


    def test_section_logic_widget_saves_google_style_answer_rule(self):
        section = Section.objects.create(
            form=self.form_def,
            title="Conditional section",
            position=1,
        )
        form = SectionAdminForm(
            data={
                "form": str(self.form_def.id),
                "title": section.title,
                "description": "",
                "position": "1",
                "show_if_logic": "AND",
                "show_if_conditions": json.dumps([
                    {"question_id": self.controller.id, "value": "yes"}
                ]),
            },
            instance=section,
        )

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.show_if_conditions, [
            {"question_id": self.controller.id, "value": "yes"}
        ])
        self.assertEqual(saved.show_if_question, self.controller)
        self.assertEqual(saved.show_if_value, "yes")

    def test_new_inline_section_token_assigns_question_after_formsets_save(self):
        section = Section.objects.create(form=self.form_def, title="Inserted section", position=1)
        question = Question.objects.create(
            form=self.form_def,
            text="Question after section",
            slug="question_after_section",
            field_type=Question.SHORT_TEXT,
            position=2,
        )
        section_form = SimpleNamespace(
            cleaned_data={"DELETE": False},
            instance=section,
            prefix="sections-0",
        )
        question_form = SimpleNamespace(
            cleaned_data={"DELETE": False, "section_token": "sections-0"},
            instance=question,
        )
        formsets = [
            SimpleNamespace(model=Section, forms=[section_form]),
            SimpleNamespace(model=Question, forms=[question_form]),
        ]
        model_admin = FormDefinitionAdmin(FormDefinition, django_admin.site)

        with patch("django.contrib.admin.ModelAdmin.save_related"):
            model_admin.save_related(Mock(), Mock(), formsets, True)

        question.refresh_from_db()
        self.assertEqual(question.section, section)


class ApplicationsDashboardPreviewTests(TestCase):
    def test_apps_list_orders_groups_and_forms_by_newest_created(self):
        older_group = FormGroup.objects.create(
            number=901,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        newer_group = FormGroup.objects.create(
            number=902,
            start_day=1,
            start_month="mayo",
            end_month="agosto",
            year=2026,
        )
        FormDefinition.objects.create(slug="G902_E_A1", name="Older form", group=newer_group)
        FormDefinition.objects.create(slug="G902_M_A1", name="Newer form", group=newer_group)
        FormDefinition.objects.create(slug="G901_E_A1", name="Old group form", group=older_group)

        FormGroup.objects.filter(pk=older_group.pk).update(
            created_at=datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        )
        FormGroup.objects.filter(pk=newer_group.pk).update(
            created_at=datetime(2026, 2, 1, tzinfo=dt_timezone.utc)
        )

        user = get_user_model().objects.create_superuser(
            email="apps-order@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("admin_apps_list"))

        self.assertEqual(response.status_code, 200)
        target_groups = [
            (group, forms)
            for group, forms in response.context["group_list"]
            if group.number in {901, 902}
        ]
        self.assertEqual([group.number for group, _forms in target_groups], [902, 901])
        newest_group_forms = target_groups[0][1]
        self.assertEqual([form.slug for form in newest_group_forms[:2]], ["G902_M_A1", "G902_E_A1"])

    def test_master_preview_uses_current_master_a1_form_only(self):
        a1 = FormDefinition.objects.create(slug="E_A1", name="Current E A1", is_master=True)
        a2 = FormDefinition.objects.create(slug="E_A2", name="Current E A2", is_master=True)
        Question.objects.create(
            form=a1, text="Current master first question", slug="current_first",
            field_type=Question.SHORT_TEXT, position=1,
        )
        Question.objects.create(
            form=a2, text="Current master second question", slug="current_second",
            field_type=Question.SHORT_TEXT, position=1,
        )
        user = get_user_model().objects.create_superuser(
            email="preview-master@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("admin_apps_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/apply/E_A1/?preview=1")
        self.assertContains(response, ">\n                Preview\n              </a>", html=False)
        self.assertNotContains(response, "Preview combined")

        preview = self.client.get("/apply/E_A1/?preview=1")
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Current master first question")
        self.assertNotContains(preview, "Current master second question")


class ProfileMemoryBoundedBuildTests(TestCase):
    def setUp(self):
        cache.clear()
        admin_profiles_views._formgroup_number_from_id.cache_clear()

    def test_profile_build_ignores_unneeded_answers_and_uses_latest_grade(self):
        group = FormGroup.objects.create(
            number=903,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        form = FormDefinition.objects.create(slug="G903_E_A1", name="Group 903 E", group=group)
        app = Application.objects.create(form=form, name="Ada", email="ada@example.com")
        name_question = Question.objects.create(
            form=form,
            text="Full name",
            slug="full_name",
            field_type=Question.SHORT_TEXT,
        )
        essay_question = Question.objects.create(
            form=form,
            text="Long essay",
            slug="long_business_essay",
            field_type=Question.LONG_TEXT,
        )
        Answer.objects.create(application=app, question=name_question, value="Ada Lovelace")
        Answer.objects.create(application=app, question=essay_question, value="unused-essay " * 10000)
        GradedFile.objects.create(
            form_slug=form.slug,
            csv_text="email,recommendation,overall_score\nada@example.com,Maybe,50\n",
        )
        GradedFile.objects.create(
            form_slug=form.slug,
            csv_text="email,recommendation,overall_score\nada@example.com,Recommended,95\n",
        )

        profiles = admin_profiles_views._build_profiles_uncached()

        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["applicant_name"], "Ada Lovelace")
        self.assertEqual(profiles[0]["recommendation"], "Recommended")
        self.assertEqual(profiles[0]["overall_score"], "95")
        self.assertNotIn("unused-essay", profiles[0]["search_text"])


class ProfilesParticipationFilterTests(TestCase):
    def _profile(self, email):
        return {
            "email": email,
            "search_text": email,
            "group_num": None,
            "is_graded": False,
        }

    @patch("applications.admin_profiles_views._participant_list_email_keys")
    @patch("applications.admin_profiles_views._build_profiles")
    def test_participation_filter_includes_only_matching_profiles(
        self,
        mock_build_profiles,
        mock_participant_emails,
    ):
        mock_build_profiles.return_value = [
            self._profile("participated@example.com"),
            self._profile("new@example.com"),
        ]
        mock_participant_emails.return_value = {"participated@example.com"}

        yes_payload = admin_profiles_views._profiles_filtered_payload(
            SimpleNamespace(GET={"participation": "yes"})
        )
        no_payload = admin_profiles_views._profiles_filtered_payload(
            SimpleNamespace(GET={"participation": "no"})
        )

        self.assertEqual(
            [row["email"] for row in yes_payload["filtered"]],
            ["participated@example.com"],
        )
        self.assertEqual(
            [row["email"] for row in no_payload["filtered"]],
            ["new@example.com"],
        )
        self.assertEqual(yes_payload["participation_filter"], "yes")
        self.assertEqual(no_payload["participation_filter"], "no")


class ParticipantHistoryLookupTests(TestCase):
    @staticmethod
    def _row(status, name, identity, email):
        return [
            "",
            status,
            1,
            name,
            identity,
            email,
            "",
            "",
            "",
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            False,
        ]

    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            email="participant-history@example.com",
            password="test-password",
        )
        self.client.force_login(self.user)
        group_12 = FormGroup.objects.create(
            number=12,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2025,
        )
        group_14 = FormGroup.objects.create(
            number=14,
            start_day=1,
            start_month="mayo",
            end_month="agosto",
            year=2025,
        )
        group_15 = FormGroup.objects.create(
            number=15,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        GroupParticipantList.objects.create(
            group=group_12,
            emprendedoras_sheet_rows=[
                self._row(
                    "Graduada",
                    "Ana Pérez",
                    "101010",
                    "ana@example.com",
                ),
                self._row(
                    "Activa",
                    "Bea Torres",
                    "404040",
                    "bea@example.com",
                ),
            ],
            mentoras_sheet_rows=[
                self._row(
                    "Activa",
                    "Bea Torres",
                    "404040",
                    "bea@example.com",
                ),
            ],
        )
        GroupParticipantList.objects.create(
            group=group_14,
            mentoras_sheet_rows=[
                self._row(
                    "Graduada",
                    "Ana Pérez",
                    "101010",
                    "ana@example.com",
                ),
                self._row(
                    "Graduada",
                    "Bea Torres",
                    "404040",
                    "bea@example.com",
                ),
            ],
        )
        GroupParticipantList.objects.create(
            group=group_15,
            mentoras_sheet_rows=[
                self._row(
                    "Activa",
                    "Ana Pérez",
                    "101010",
                    "ana@example.com",
                ),
                self._row(
                    "Activa",
                    "Nombre Duplicado",
                    "202020",
                    "first@example.com",
                ),
                self._row(
                    "Activa",
                    "Nombre Duplicado",
                    "303030",
                    "second@example.com",
                ),
            ],
        )

    def test_lookup_reports_prior_mentor_graduation_and_role_transition(self):
        report = admin_profiles_views._participant_history_lookup(
            "ana@example.com",
            current_group=15,
        )

        self.assertEqual(report["matched_count"], 1)
        row = report["results"][0]
        self.assertEqual(row["mentor_groups"], [14, 15])
        self.assertEqual(row["prior_mentor_groups"], [14])
        self.assertEqual(row["previous_mentor_count"], 1)
        self.assertEqual(row["entrepreneur_groups"], [12])
        self.assertEqual(row["prior_entrepreneur_groups"], [12])
        self.assertEqual(row["previous_entrepreneur_count"], 1)
        self.assertTrue(row["became_mentor"])
        self.assertTrue(row["currently_active"])
        self.assertTrue(row["graduated"])
        self.assertEqual(row["graduated_groups"], [12, 14])
        self.assertEqual(row["latest_status"], "Activa")

    def test_prior_entrepreneur_filter_uses_selected_current_group(self):
        report = admin_profiles_views._participant_history_lookup(
            "ana@example.com",
            current_group=15,
            history_filter="prior_entrepreneur",
        )

        self.assertEqual(report["visible_count"], 1)
        self.assertEqual(report["prior_entrepreneur_count"], 1)
        self.assertEqual(
            report["results"][0]["prior_entrepreneur_groups"],
            [12],
        )

    def test_currently_active_filter_uses_latest_status_only(self):
        report = admin_profiles_views._participant_history_lookup(
            "ana@example.com\nbea@example.com",
            current_group=15,
            history_filter="currently_active",
        )

        self.assertEqual(report["currently_active_count"], 1)
        self.assertEqual(report["visible_count"], 1)
        self.assertEqual(report["results"][0]["database_email"], "ana@example.com")

        historical_active_report = admin_profiles_views._participant_history_lookup(
            "bea@example.com",
            current_group=15,
            status_filter="A",
        )
        self.assertEqual(historical_active_report["visible_count"], 1)
        self.assertFalse(historical_active_report["results"][0]["currently_active"])
        self.assertEqual(
            historical_active_report["results"][0]["latest_status"],
            "Graduada",
        )

    def test_selected_role_scopes_previous_active_status_and_graduation(self):
        entrepreneur_report = admin_profiles_views._participant_history_lookup(
            "ana@example.com\nbea@example.com",
            current_group=15,
            role_code="E",
            history_filter="prior_role",
        )

        self.assertEqual(entrepreneur_report["role_label"], "Emprendedora")
        self.assertEqual(entrepreneur_report["visible_count"], 2)
        rows = {
            row["database_email"]: row for row in entrepreneur_report["results"]
        }
        self.assertEqual(rows["ana@example.com"]["selected_role_groups"], [12])
        self.assertEqual(
            rows["ana@example.com"]["prior_selected_role_groups"],
            [12],
        )
        self.assertTrue(rows["ana@example.com"]["selected_role_graduated"])
        self.assertFalse(rows["ana@example.com"]["currently_active"])
        self.assertFalse(rows["bea@example.com"]["selected_role_graduated"])
        self.assertTrue(rows["bea@example.com"]["currently_active"])

        active_report = admin_profiles_views._participant_history_lookup(
            "ana@example.com\nbea@example.com",
            current_group=15,
            role_code="E",
            history_filter="currently_active",
        )
        self.assertEqual(active_report["visible_count"], 1)
        self.assertEqual(active_report["results"][0]["database_email"], "bea@example.com")

    def test_name_collision_requires_email_or_identity(self):
        report = admin_profiles_views._participant_history_lookup(
            "Nombre Duplicado",
            current_group=15,
        )

        self.assertEqual(report["matched_count"], 0)
        self.assertEqual(report["unmatched_count"], 1)
        self.assertTrue(report["results"][0]["ambiguous"])
        self.assertIn("Varias personas", report["results"][0]["latest_status"])

    def test_participant_history_page_renders_pasted_report_and_filters(self):
        response = self.client.post(
            reverse("admin_profiles_participant_history"),
            {
                "action": "participant_history",
                "participant_lookup": "Ana Pérez\nmissing@example.com",
                "history_role": "E",
                "history_current_group": "15",
                "history_filter": "prior_role",
                "history_status": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Participant history")
        self.assertContains(response, "Previous emprendedoras")
        self.assertContains(response, "Emprendedora → Mentora")
        self.assertContains(response, "Currently active")
        self.assertContains(response, "Participated previously in selected role")
        self.assertContains(response, "Ana Pérez")
        self.assertContains(response, "missing@example.com")
        self.assertContains(response, "G14")
        self.assertContains(response, "Activa")
        html = response.content.decode()
        self.assertIn('<option value="E" selected>Emprendedora</option>', html)

    def test_participant_history_has_its_own_page(self):
        history_url = reverse("admin_profiles_participant_history")
        history_response = self.client.get(history_url)
        profiles_response = self.client.get(reverse("admin_profiles_list"))

        self.assertEqual(history_response.status_code, 200)
        self.assertContains(history_response, "Participant history")
        self.assertContains(history_response, "Participant list")
        self.assertNotContains(profiles_response, "Participant history lookup")
        self.assertContains(profiles_response, history_url)

    def test_profiles_options_include_participant_history(self):
        response = self.client.get(reverse("admin_profiles_list"))

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        actions_match = re.search(
            r'<nav class="ce-actions" aria-label="Profiles options">(.*?)</nav>',
            html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(actions_match)
        labels = re.findall(r">\s*([^<>]+?)\s*</a>", actions_match.group(1))
        hrefs = re.findall(r'href="([^"]+)"', actions_match.group(1))

        self.assertEqual(
            labels,
            ["Graded", "Emparejamiento", "Grupos", "Participant history"],
        )
        self.assertEqual(
            hrefs,
            [
                reverse("admin_grading_home"),
                reverse("admin_emparejamiento_home"),
                reverse("admin_profiles_participants"),
                reverse("admin_profiles_participant_history"),
            ],
        )

    def test_admin_home_no_longer_has_grading_or_pairing_tiles(self):
        response = self.client.get("/admin/")

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        tile_labels = re.findall(
            r'<div class="ce-admin-tile-title">\s*([^<>]+?)\s*</div>',
            html,
        )
        self.assertNotIn("Grading", tile_labels)
        self.assertNotIn("Emparejamiento", tile_labels)
        self.assertIn("Profiles", tile_labels)


class GradingAndPairingConfigEditorTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            email="config-editor@example.com",
            password="test-password",
        )
        self.client.force_login(self.user)

    def test_grading_home_lists_current_a1_forms_and_hides_retired_a2_forms(self):
        FormDefinition.objects.create(slug="E_A1", name="Current entrepreneur application")
        FormDefinition.objects.create(slug="M_A1", name="Current mentor application")
        FormDefinition.objects.create(slug="E_A2", name="Retired entrepreneur application")
        FormDefinition.objects.create(slug="M_A2", name="Retired mentor application")

        response = self.client.get(reverse("admin_grading_home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Grading - Current Application")
        self.assertContains(response, "E_A1")
        self.assertContains(response, "M_A1")
        self.assertNotContains(response, "E_A2")
        self.assertNotContains(response, "M_A2")

    def test_grading_home_requires_staff_login(self):
        self.client.logout()

        response = self.client.get(reverse("admin_grading_home"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

    def test_grading_home_groups_forms_and_filters_by_group(self):
        group_6 = FormGroup.objects.create(number=6, start_month="Febrero", end_month="Mayo", year=2026)
        group_7 = FormGroup.objects.create(number=7, start_month="Junio", end_month="Septiembre", year=2026)
        FormDefinition.objects.create(slug="G6_E_A1", name="G6 E", group=group_6)
        FormDefinition.objects.create(slug="G7_E_A1", name="G7 E", group=group_7)
        FormDefinition.objects.create(slug="G7_M_A1", name="G7 M", group=group_7)
        FormDefinition.objects.create(slug="E_A1", name="Base E")
        GradedFile.objects.create(form_slug="G7_E_A1", csv_text="Status,email\nSeleccionada,a@example.com\n")
        GradingJob.objects.create(form_slug="G7_M_A1", status=GradingJob.STATUS_FAILED)

        response = self.client.get(reverse("admin_grading_home"))

        self.assertEqual(response.status_code, 200)
        # Only the newest group is shown until another one is picked.
        sections = response.context["sections"]
        self.assertEqual([section["number"] for section in sections], [7])
        self.assertEqual([row["slug"] for row in sections[0]["forms"]], ["G7_E_A1", "G7_M_A1"])
        self.assertEqual(
            [option["value"] for option in response.context["group_options"]],
            ["7", "6", "none"],
        )
        self.assertContains(response, '<option value="7" selected>Group 7 · Junio 2026</option>', html=True)
        self.assertNotContains(response, "G6_E_A1")
        self.assertContains(response, reverse("admin_grading_live_sheet", args=["G7_E_A1"]))

        # A group that is receiving applications wins over a higher test-group number.
        group_800 = FormGroup.objects.create(number=800, start_month="Abril", end_month="Junio", year=2026)
        FormDefinition.objects.create(slug="G800_E_A1", name="Test group", group=group_800)
        Application.objects.create(form=FormDefinition.objects.get(slug="G6_E_A1"), email="new@example.com")
        latest = self.client.get(reverse("admin_grading_home"))
        self.assertEqual([row["slug"] for row in latest.context["forms"]], ["G6_E_A1"])
        self.assertEqual(latest.context["group"], "6")
        self.assertContains(response, "Last run failed")
        self.assertContains(response, 'data-ce-regrade="G7_E_A1"')
        # Cards are titled by group and track, not by the form's slug or name.
        self.assertContains(response, "Group 7 · Emprendedoras")
        self.assertContains(response, "Group 7 · Mentoras")
        self.assertNotContains(response, "G7 M")

        filtered = self.client.get(reverse("admin_grading_home"), {"group": "6"})
        self.assertEqual([row["slug"] for row in filtered.context["forms"]], ["G6_E_A1"])
        ungrouped = self.client.get(reverse("admin_grading_home"), {"group": "none"})
        self.assertEqual([row["slug"] for row in ungrouped.context["forms"]], ["E_A1"])
        invalid = self.client.get(reverse("admin_grading_home"), {"group": "abc"})
        self.assertEqual(invalid.status_code, 200)
        self.assertEqual(invalid.context["forms"], [])

    def test_application_counts_remove_duplicates_per_group(self):
        group_9 = FormGroup.objects.create(number=9, start_month="Enero", end_month="Abril", year=2027)
        group_8 = FormGroup.objects.create(number=8, start_month="Octubre", end_month="Enero", year=2026)
        e_a1 = FormDefinition.objects.create(slug="G9_E_A1", name="G9 E", group=group_9)
        e_a2 = FormDefinition.objects.create(slug="G9_E_A2", name="G9 E second stage", group=group_9)
        m_a1 = FormDefinition.objects.create(slug="G9_M_A1", name="G9 M", group=group_9)
        g8_e = FormDefinition.objects.create(slug="G8_E_A1", name="G8 E", group=group_8)
        cedula = Question.objects.create(form=e_a1, text="Cédula", slug="cedula", field_type=Question.SHORT_TEXT)

        def apply(form, email, document=""):
            app = Application.objects.create(form=form, email=email)
            if document:
                Answer.objects.create(application=app, question=cedula, value=document)

        apply(e_a1, "ana@example.com")
        apply(e_a1, "ANA@example.com ")  # duplicate, different casing
        apply(e_a2, "ana@example.com")  # second stage, same person
        apply(e_a1, "bea@example.com")
        apply(e_a1, "", document="1.234.567")
        apply(e_a1, "", document="1234567")  # same ID number, no email
        apply(m_a1, "bea@example.com")
        apply(m_a1, "cami@example.com")
        apply(g8_e, "ana@example.com")  # a different group counts separately

        response = self.client.get(reverse("admin_application_counts"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(row["number"], row["emprendedoras"], row["mentoras"], row["total"]) for row in response.context["rows"]],
            [(9, 3, 2, 5), (8, 1, 0, 1)],
        )
        self.assertContains(response, '<tr id="group-9">')
        self.assertEqual(
            [(slice_["label"], slice_["value"], slice_["percent"]) for slice_ in response.context["pie"]],
            [("Group 9", 5, 83), ("Group 8", 1, 17)],
        )

        # The pie keeps the newest five groups and folds older ones together.
        for number in range(1, 6):
            older = FormGroup.objects.create(number=number, start_month="Enero", end_month="Abril", year=2020)
            apply(FormDefinition.objects.create(slug=f"G{number}_E_A1", name=f"G{number}", group=older), f"p{number}@example.com")
        pie = self.client.get(reverse("admin_application_counts")).context["pie"]
        self.assertEqual(
            [(slice_["label"], slice_["value"]) for slice_ in pie],
            [("Group 9", 5), ("Group 8", 1), ("Group 5", 1), ("Group 4", 1), ("Group 3", 1), ("Earlier groups", 2)],
        )
        self.assertContains(
            self.client.get(reverse("admin_grading_home"), {"group": "9"}),
            f'{reverse("admin_application_counts")}#group-9',
        )

    def test_grading_job_status_links_to_results_when_done(self):
        GradedFile.objects.create(form_slug="G7_E_A1", csv_text="Status,email\nSeleccionada,a@example.com\n")
        done = GradingJob.objects.create(
            form_slug="G7_E_A1",
            status=GradingJob.STATUS_DONE,
            log_text="✅ Grading completed successfully\n",
        )
        running = GradingJob.objects.create(form_slug="G7_M_A1", status=GradingJob.STATUS_RUNNING)

        done_response = self.client.get(reverse("admin_grading_job_status", args=[done.id]))
        running_response = self.client.get(reverse("admin_grading_job_status", args=[running.id]))

        self.assertContains(done_response, "Grading completed successfully")
        self.assertContains(done_response, reverse("admin_grading_live_sheet", args=["G7_E_A1"]))
        self.assertNotContains(done_response, 'http-equiv="refresh"')
        self.assertContains(running_response, 'http-equiv="refresh"')
        self.assertNotContains(running_response, reverse("admin_grading_live_sheet", args=["G7_M_A1"]))

    def test_grading_config_editor_creates_default_criteria_for_form(self):
        form = FormDefinition.objects.create(slug="G901_E_A1", name="E A1")

        response = self.client.get(reverse("admin_grading_config_editor", args=[form.slug]))

        self.assertEqual(response.status_code, 200)
        config = ApplicationGradingConfig.objects.get(form=form)
        self.assertContains(response, "Grading rules")
        self.assertContains(response, "Paragraph questions scored by AI")
        self.assertContains(response, "Dropdown, checkbox, and structured question scores")
        self.assertContains(response, "Existing grading flow and OpenAI requests")
        self.assertContains(response, "One user message; no system message")
        flow = response.context["openai_flow"]
        self.assertEqual(flow["model"], "gpt-5.2")
        self.assertEqual(flow["moderation_model"], "omni-moderation-latest")
        self.assertEqual(
            flow["moderation_fields"],
            ["business_description", "growth_how", "biggest_challenge"],
        )
        self.assertEqual(len(flow["ai_requests"]), 3)
        self.assertIn("Be strict but fair", flow["ai_requests"][0]["prompt"])
        self.assertIn(
            "<applicant response for business_description>",
            flow["ai_requests"][0]["prompt"],
        )
        self.assertEqual(config.max_total_score, 64)
        self.assertTrue(GradingCriterion.objects.filter(config=config, question_slug="growth_how").exists())
        self.assertTrue(GradingCriterion.objects.filter(config=config, question_slug="business_age", weight=5).exists())

    def test_grading_config_editor_creates_response_weights_for_dropdown_choices(self):
        form = FormDefinition.objects.create(slug="G902_E_A1", name="E A1")
        Question.objects.create(
            form=form,
            text="Business description",
            slug="business_description",
            field_type=Question.LONG_TEXT,
            position=1,
        )
        Question.objects.create(
            form=form,
            text="Tell us your business story",
            slug="business_story",
            field_type=Question.LONG_TEXT,
            position=2,
        )
        business_age = Question.objects.create(
            form=form,
            text="Business age",
            slug="business_age",
            field_type=Question.CHOICE,
            position=2,
        )
        Choice.objects.create(question=business_age, label="Idea", value="idea", position=1)
        selected_choice = Choice.objects.create(question=business_age, label="1-3 years", value="1_3y", position=2)

        response = self.client.get(reverse("admin_grading_config_editor", args=[form.slug]))

        self.assertEqual(response.status_code, 200)
        config = ApplicationGradingConfig.objects.get(form=form)
        self.assertContains(response, "Business age")
        self.assertEqual(response.content.decode().count("Business age"), 1)
        self.assertContains(response, "Question option")
        self.assertContains(response, "1-3 years")
        self.assertContains(response, "Tell us your business story")
        self.assertNotContains(response, "business_age=1_3y")
        self.assertTrue(
            GradingCriterion.objects.filter(
                config=config,
                question_slug="business_description",
                criterion_type=GradingCriterion.TYPE_AI_TEXT,
            ).exists()
        )
        extra_paragraph = GradingCriterion.objects.get(config=config, question_slug="business_story")
        self.assertEqual(extra_paragraph.criterion_type, GradingCriterion.TYPE_AI_TEXT)
        self.assertFalse(extra_paragraph.active)
        structured_group = next(
            group for group in response.context["structured_groups"]
            if group["question"].slug == "business_age"
        )
        self.assertEqual(structured_group["criterion"].question_slug, "business_age")
        self.assertEqual(
            GradingResponseWeight.objects.filter(config=config, question=business_age).count(),
            2,
        )

        GradingResponseWeight.objects.filter(config=config, choice=selected_choice).update(weight=7.5)
        runtime_config = runtime_grading_config_for_form_slug(form.slug)
        self.assertEqual(runtime_config.response_score("business_age", "1_3y"), 7.5)
        self.assertEqual(runtime_config.response_score("business_age", "idea"), 0.0)

    def test_grading_config_editor_saves_prompt_and_grouped_response_weights(self):
        form = FormDefinition.objects.create(slug="G903_E_A1", name="E A1")
        Question.objects.create(
            form=form,
            text="Growth plan",
            slug="growth_how",
            field_type=Question.LONG_TEXT,
            position=1,
        )
        stage = Question.objects.create(
            form=form,
            text="Stage",
            slug="business_age",
            field_type=Question.CHOICE,
            position=2,
        )
        choice = Choice.objects.create(question=stage, label="1-3 years", value="1_3y", position=1)
        self.client.get(reverse("admin_grading_config_editor", args=[form.slug]))
        config = ApplicationGradingConfig.objects.get(form=form)
        paragraph = GradingCriterion.objects.get(config=config, question_slug="growth_how")
        response_weight = GradingResponseWeight.objects.get(config=config, question=stage, choice=choice)

        response = self.client.post(
            reverse("admin_grading_config_editor", args=[form.slug]),
            {
                "model_name": "gpt-test",
                "max_total_score": "42",
                "rubric_note": "Custom rubric",
                f"criterion_{paragraph.id}_active": "on",
                f"criterion_{paragraph.id}_weight": "8",
                f"criterion_{paragraph.id}_prompt": "Score {{ response }}",
                f"response_weight_{response_weight.id}_active": "on",
                f"response_weight_{response_weight.id}_weight": "9.5",
            },
        )

        self.assertEqual(response.status_code, 302)
        config.refresh_from_db()
        paragraph.refresh_from_db()
        response_weight.refresh_from_db()
        self.assertEqual(config.model_name, "gpt-test")
        self.assertEqual(config.rubric_note, "Custom rubric")
        self.assertEqual(paragraph.prompt, "Score {{ response }}")
        self.assertEqual(str(response_weight.weight), "9.50")

        preview_response = self.client.get(reverse("admin_grading_config_editor", args=[form.slug]))
        flow = preview_response.context["openai_flow"]
        growth_preview = next(item for item in flow["ai_requests"] if item["slug"] == "growth_how")
        self.assertEqual(flow["model"], "gpt-test")
        self.assertTrue(flow["using_override"])
        self.assertTrue(growth_preview["uses_custom_prompt"])
        self.assertEqual(growth_preview["prompt"], "Score <applicant response for growth_how>")

    def test_grading_config_editor_saves_no_code_prompt_around_automatic_answer(self):
        form = FormDefinition.objects.create(slug="G905_E_A1", name="E A1")
        self.client.get(reverse("admin_grading_config_editor", args=[form.slug]))
        config = ApplicationGradingConfig.objects.get(form=form)
        criterion = GradingCriterion.objects.get(config=config, question_slug="growth_how")

        response = self.client.post(
            reverse("admin_grading_config_editor", args=[form.slug]),
            {
                "max_total_score": "64",
                f"criterion_{criterion.id}_active": "on",
                f"criterion_{criterion.id}_weight": "4",
                f"criterion_{criterion.id}_instructions": "Evaluate whether the growth plan is specific and realistic.",
            },
        )

        self.assertEqual(response.status_code, 302)
        criterion.refresh_from_db()
        self.assertEqual(
            criterion.prompt,
            "Evaluate whether the growth plan is specific and realistic.",
        )

        editor = self.client.get(reverse("admin_grading_config_editor", args=[form.slug]))
        self.assertContains(editor, "No code, placeholders, response labels, or special formatting are needed.")
        saved = next(
            item for item in editor.context["openai_flow"]["ai_requests"]
            if item["slug"] == "growth_how"
        )
        self.assertEqual(
            saved["prompt"],
            "\nCriterion: growth_how\n\nInstructions:\n"
            "Evaluate whether the growth plan is specific and realistic.\n\n"
            "Response:\n\"\"\"<applicant response for growth_how>\"\"\"\n\n"
            "Output EXACTLY:\nScore: <int>\n"
            "Explanation: <2–3 sentences justifying the score>\n",
        )

    def test_mentor_grading_editor_shows_exact_openai_fields_and_requirements(self):
        form = FormDefinition.objects.create(slug="G904_M_A1", name="M A1")

        response = self.client.get(reverse("admin_grading_config_editor", args=[form.slug]))

        self.assertEqual(response.status_code, 200)
        flow = response.context["openai_flow"]
        self.assertEqual(
            flow["moderation_fields"],
            [
                "business_description",
                "mentoring_exp_detail",
                "motivation",
                "professional_expertise",
            ],
        )
        self.assertEqual(len(flow["ai_requests"]), 4)
        self.assertIn("req_basic_woman", flow["disqualification_rules"])
        self.assertIn("Use a negative score only when it is justified", flow["ai_requests"][0]["prompt"])

    def test_enabled_additional_paragraph_is_used_by_runtime_grader(self):
        from applications import grader_e

        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content="Score: 4\nExplanation: Strong and specific story."
            ))]
        )
        config = SimpleNamespace(
            weights={**grader_e.W, "business_story": 2},
            max_total_score=100,
            model_name="",
            rubric_note="",
            ai_criteria=("business_story",),
            structured_criteria=(),
            prompt=lambda slug: "Evaluate how specific and credible the story is." if slug == "business_story" else "",
            response_score=lambda _slug, _value, default=None: default,
        )

        result = grader_e.grade_single_row(
            {
                "internet_access": "yes_ok",
                "commit_3_months": "yes",
                "business_age": "lt_1",
                "business_story": "I started selling products locally two years ago.",
            },
            client,
            grading_config=config,
        )

        self.assertEqual(result[1], "8.60%")
        self.assertIn("business_story - Strong and specific story.", result[2])
        request = client.chat.completions.create.call_args.kwargs
        self.assertIn("Evaluate how specific and credible the story is.", request["messages"][0]["content"])
        self.assertIn("I started selling products locally two years ago.", request["messages"][0]["content"])

    def test_mentor_runtime_ignores_stale_fields_and_uses_current_form_denominator(self):
        import pandas as pd
        from applications import grader_m
        from applications.grading_config import ensure_grading_config_for_form

        form = FormDefinition.objects.create(slug="G904_M_A1", name="Current mentor form")
        for position, slug in enumerate(("descripcion_del_negocio", "motivacion_para_ser_mentora"), start=1):
            Question.objects.create(
                form=form,
                text=slug.replace("_", " "),
                slug=slug,
                field_type=Question.LONG_TEXT,
                position=position,
            )
        config_model = ensure_grading_config_for_form(form)
        config_model.criteria.filter(
            question_slug__in={"descripcion_del_negocio", "motivacion_para_ser_mentora"}
        ).update(active=True)

        runtime = runtime_grading_config_for_form_slug(form.slug)
        self.assertEqual(
            set(runtime.ai_criteria),
            {"descripcion_del_negocio", "motivacion_para_ser_mentora"},
        )
        self.assertEqual(runtime.max_total_score, 10)

        source = pd.DataFrame([{
            "application_id": 1,
            "full_name": "Current Applicant",
            "email": "current@example.com",
            "meets_requirements": "yes",
            "available_period": "yes",
            "descripcion_del_negocio": "Detailed business response",
            "motivacion_para_ser_mentora": "Detailed motivation response",
        }])
        with patch("applications.grader_m.detect_red_flags", return_value=""), patch(
            "applications.grader_m.grade_unstructured",
            return_value=(4.0, "Relevant current response."),
        ):
            result = grader_m.grade_from_dataframe(source, Mock(), grading_config=runtime)

        self.assertEqual(result.iloc[0]["score"], "80.00%")
        self.assertNotIn("business_description - Blank", result.iloc[0]["score_exp"])
        self.assertEqual(result.iloc[0]["descripcion_del_negocio"], "Detailed business response")
        self.assertEqual(
            list(result.columns),
            MENTORA_EXACT_OUTPUT_COLUMNS + [
                "meets_requirements",
                "available_period",
                "descripcion_del_negocio",
                "motivacion_para_ser_mentora",
            ],
        )
        self.assertNotIn("business_description", result.columns)

    def test_mentor_grading_removes_duplicate_submission_rows_after_scoring(self):
        import pandas as pd
        from applications import grader_m

        runtime = SimpleNamespace(
            uses_configured_criteria=True,
            weights={"current_story": 5},
            max_total_score=5,
            ai_criteria=("current_story",),
            structured_criteria=(),
            prompt=lambda _slug: "",
            allows_negative=lambda _slug, fallback=False: fallback,
            response_score=lambda _slug, _value, default=None: default,
            rubric_note="",
            model_name="",
        )
        source = pd.DataFrame([
            {
                "application_id": 1,
                "full_name": "Duplicate Applicant",
                "email": "duplicate@example.com",
                "meets_requirements": "yes",
                "available_period": "yes",
                "current_story": "First response",
            },
            {
                "application_id": 2,
                "full_name": "Duplicate Applicant",
                "email": "duplicate@example.com",
                "meets_requirements": "yes",
                "available_period": "yes",
                "current_story": "Second response",
            },
        ])

        logs = []
        with patch("applications.grader_m.detect_red_flags", return_value=""), patch(
            "applications.grader_m.grade_unstructured",
            side_effect=[(3.0, "Lower response."), (5.0, "Higher response.")],
        ):
            result = grader_m.grade_from_dataframe(
                source,
                Mock(),
                log_fn=logs.append,
                question_labels={
                    "meets_requirements": "¿Cumples todos los requisitos?",
                    "available_period": "¿Tienes disponibilidad?",
                    "current_story": "Cuéntanos tu experiencia",
                },
                grading_config=runtime,
            )

        self.assertEqual(len(result), 1)
        self.assertEqual(list(result["Cuéntanos tu experiencia"]), ["Second response"])
        self.assertEqual(
            list(result.columns),
            MENTORA_EXACT_OUTPUT_COLUMNS + [
                "¿Cumples todos los requisitos?",
                "¿Tienes disponibilidad?",
                "Cuéntanos tu experiencia",
            ],
        )
        self.assertTrue(
            any("Removed 1 duplicate mentora row(s) after grading" in msg for msg in logs)
        )

    def test_mentor_grading_uses_exact_selection_column_order(self):
        import pandas as pd
        from applications import grader_m

        runtime = SimpleNamespace(
            uses_configured_criteria=True,
            weights={"descripcion_del_negocio": 5},
            max_total_score=5,
            ai_criteria=("descripcion_del_negocio",),
            structured_criteria=(),
            prompt=lambda _slug: "",
            allows_negative=lambda _slug, fallback=False: fallback,
            response_score=lambda _slug, _value, default=None: default,
            rubric_note="Rubric note",
            model_name="",
        )
        source = pd.DataFrame([{
            "created_at": "2026-07-08T12:00:00",
            "application_id": 99,
            "full_name": "Fallback Name",
            "email": "fallback@example.com",
            "nombre_completo": "Applicant Name",
            "correo_electronico": "applicant@example.com",
            "whatsapp": "+573000000000",
            "ID": "ABC123",
            "Reside": "Colombia",
            "Nacionalidad": "Venezuela",
            "edad": "31-40",
            "meets_requirements": "yes",
            "available_period": "yes",
            "descripcion_del_negocio": "Detailed business response",
            "acepto_que_los_datos_proporcionados_sean_tratados": "yes",
        }])

        with patch("applications.grader_m.detect_red_flags", return_value=""), patch(
            "applications.grader_m.grade_unstructured",
            return_value=(4.0, "Relevant response."),
        ):
            result = grader_m.grade_from_dataframe(
                source,
                Mock(),
                question_labels={
                    "nombre_completo": "¿Cuál es tu nombre completo?",
                    "correo_electronico": "¿Cuál es tu correo electrónico?",
                    "whatsapp": "¿Cuál es tu WhatsApp?",
                    "ID": "Documento de identidad",
                    "Reside": "¿Dónde resides?",
                    "Nacionalidad": "¿Cuál es tu nacionalidad?",
                    "edad": "¿Cuál es tu edad?",
                    "meets_requirements": "¿Cumples todos los requisitos?",
                    "available_period": "¿Tienes disponibilidad?",
                    "descripcion_del_negocio": "Describe tu negocio",
                    "acepto_que_los_datos_proporcionados_sean_tratados": "¿Aceptas el tratamiento de datos?",
                },
                grading_config=runtime,
            )

        self.assertEqual(list(result.columns[:len(MENTORA_EXACT_OUTPUT_COLUMNS)]), MENTORA_EXACT_OUTPUT_COLUMNS)
        self.assertEqual(result.iloc[0]["nombre_completo"], "Applicant Name")
        self.assertEqual(result.iloc[0]["correo_electronico"], "applicant@example.com")
        self.assertEqual(result.iloc[0]["¿Cuál es tu nombre completo?"], "Applicant Name")
        self.assertEqual(result.iloc[0]["¿Cuál es tu correo electrónico?"], "applicant@example.com")
        self.assertEqual(result.iloc[0]["Describe tu negocio"], "Detailed business response")
        self.assertEqual(result.iloc[0]["¿Aceptas el tratamiento de datos?"], "yes")
        self.assertNotIn("grading_rubric", result.columns)
        self.assertNotIn("created_at", result.columns)
        self.assertNotIn("application_id", result.columns)
        self.assertNotIn("full_name", result.columns)
        self.assertNotIn("email", result.columns)
        self.assertNotIn(
            "tienes_alguna_experiencia_previa_con_mentoria_para",
            result.columns,
        )

    def test_mentor_previous_participation_column_uses_group_database_email_match(self):
        import pandas as pd
        from applications import grader_m

        runtime = SimpleNamespace(
            uses_configured_criteria=True,
            weights={"current_story": 5},
            max_total_score=5,
            ai_criteria=("current_story",),
            structured_criteria=(),
            prompt=lambda _slug: "",
            allows_negative=lambda _slug, fallback=False: fallback,
            response_score=lambda _slug, _value, default=None: default,
            rubric_note="",
            model_name="",
        )
        source = pd.DataFrame([
            {
                "full_name": "Previous Participant",
                "email": "PAST@EXAMPLE.COM",
                "current_story": "Detailed response",
                "has_participado_anteriormente_en_club_emprendo_pue": "no",
            },
            {
                "full_name": "New Participant",
                "email": "new@example.com",
                "current_story": "Detailed response",
                "has_participado_anteriormente_en_club_emprendo_pue": "yes",
            },
        ])

        with patch("applications.grader_m.detect_red_flags", return_value=""), patch(
            "applications.grader_m.grade_unstructured",
            return_value=(4.0, "Relevant response."),
        ):
            result = grader_m.grade_from_dataframe(
                source,
                Mock(),
                previous_group_participant_emails={"past@example.com"},
                grading_config=runtime,
            )

        history_column = "has_participado_anteriormente_en_club_emprendo_pue"
        self.assertEqual(list(result[history_column]), ["yes", "no"])
        self.assertNotIn(
            "tienes_alguna_experiencia_previa_con_mentoria_para",
            result.columns,
        )

    def test_prior_group_participant_emails_checks_both_tracks_and_excludes_current_group(self):
        from applications.admin_views import _prior_group_participant_emails

        prior_group = FormGroup.objects.create(
            number=920,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2025,
        )
        current_group = FormGroup.objects.create(
            number=921,
            start_day=1,
            start_month="mayo",
            end_month="agosto",
            year=2026,
        )
        GroupParticipantList.objects.create(
            group=prior_group,
            mentoras_emails_text="mentor.text@example.com",
            emprendedoras_sheet_rows=[
                ["", "CP", 1, "Founder", "123", "Founder.Row@Example.com"]
            ],
        )
        GroupParticipantList.objects.create(
            group=current_group,
            mentoras_sheet_rows=[
                ["", "CP", 1, "Current", "456", "current@example.com"]
            ],
        )

        self.assertEqual(
            _prior_group_participant_emails(current_group.number),
            {"mentor.text@example.com", "founder.row@example.com"},
        )

    def test_mentor_current_spanish_slugs_make_openai_calls_and_fill_output(self):
        import pandas as pd
        from applications import grader_m

        source = pd.DataFrame([{
            "application_id": 4413,
            "full_name": "Reko",
            "email": "andre@example.com",
            "nombre_completo": "Andrea Campaña",
            "correo_electronico": "andre@example.com",
            "numero_de_whatsapp_incluye_el_indicativo_de_tu_pai": "+593992919395",
            "cual_es_tu_numero_de_documento_de_identidad_cedula": "1803541505",
            "edad": "25-34",
            "pais_donde_vives_ahora": "ecuador",
            "pais_donde_naciste": "ecuador",
            "has_dirigido_tu_propio_negocio": "si",
            "industria_de_tu_emprendimiento": "productos-ropa-artesanias",
            "descripcion_del_negocio": "Cafetería con productos locales.",
            "cuanto_tiempo_has_estado_operando_o_por_cuanto_tie": "1-5-anos",
            "cual_es_tu_area_de_experiencia_profesional_mas_rel": "Experiencia en proyectos sociales.",
            "que_te_motiva_a_ser_mentora_en_este_programa_de_cl": "Apoyar a más mujeres.",
            "por_que_crees_que_serias_una_buena_mentora_para_un": "Tengo aprendizajes profesionales útiles.",
            "en_que_horario_te_resulta_mas_conveniente_particip": '[{"row":"Lunes","value":"lunes","label":"Tarde"}]',
            "te_gustaria_dejarnos_algun_comentario_duda_o_suger": "Gracias.",
        }])

        logs = []
        with patch("applications.grader_m.detect_red_flags", return_value=""), patch(
            "applications.grader_m.grade_unstructured",
            return_value=(4.0, "Relevant response."),
        ) as grade_response:
            result = grader_m.grade_from_dataframe(source, Mock(), log_fn=logs.append)

        row = result.iloc[0]
        self.assertEqual(grade_response.call_count, 4)
        self.assertNotEqual(row["score"], "-4.94%")
        self.assertNotIn("Blank or insufficient response", row["score_exp"])
        self.assertEqual(row["full_name"], "Andrea Campaña")
        self.assertEqual(row["whatsapp"], "+593992919395")
        self.assertEqual(row["ID"], "1803541505")
        self.assertEqual(row["business_description"], "Cafetería con productos locales.")
        self.assertEqual(row["professional_expertise"], "Experiencia en proyectos sociales.")
        self.assertEqual(row["motivation"], "Apoyar a más mujeres.")
        self.assertEqual(row["why_good_mentor"], "Tengo aprendizajes profesionales útiles.")
        self.assertEqual(row["availability_grid"], "Lunes - Tarde")
        self.assertTrue(any("will make 4 request(s)" in message for message in logs))

    def test_mentor_grading_refuses_silent_zero_openai_request_output(self):
        import pandas as pd
        from applications import grader_m

        with self.assertRaisesMessage(RuntimeError, "No nonblank responses matched"):
            grader_m.grade_from_dataframe(
                pd.DataFrame([{"full_name": "Blank Schema", "email": "blank@example.com"}]),
                Mock(),
            )

    def test_emprendedora_runtime_exports_source_columns_and_dedupes_people(self):
        import pandas as pd
        from applications import grader_e

        runtime = SimpleNamespace(
            uses_configured_criteria=True,
            weights={"descripcion_del_negocio": 5},
            max_total_score=5,
            ai_criteria=("descripcion_del_negocio",),
            structured_criteria=(),
            prompt=lambda _slug: "",
            response_score=lambda _slug, _value, default=None: default,
            rubric_note="",
            model_name="",
        )
        source = pd.DataFrame([
            {
                "application_id": 1,
                "full_name": "Applicant One",
                "email": "same@example.com",
                "internet_access": "yes_ok",
                "commit_3_months": "yes",
                "business_age": "1_3y",
                "descripcion_del_negocio": "Respuesta detallada uno",
            },
            {
                "application_id": 2,
                "full_name": "Applicant Two",
                "email": "same@example.com",
                "internet_access": "yes_ok",
                "commit_3_months": "yes",
                "business_age": "1_3y",
                "descripcion_del_negocio": "Respuesta detallada dos",
            },
        ])

        logs = []
        with patch("applications.grader_e.detect_red_flags", return_value=""), patch(
            "applications.grader_e.grade_unstructured",
            side_effect=[(3.0, "Lower response."), (5.0, "Higher response.")],
        ):
            result = grader_e.grade_from_dataframe(source, Mock(), log_fn=logs.append, grading_config=runtime)

        self.assertEqual(len(result), 1)
        self.assertEqual(
            list(result.columns[:6]),
            ["Status", "score", "score_exp", "application_id", "full_name", "email"],
        )
        self.assertEqual(result.iloc[0]["application_id"], 2)
        self.assertEqual(result.iloc[0]["descripcion_del_negocio"], "Respuesta detallada dos")
        self.assertNotIn("business_description", result.columns)
        self.assertTrue(
            any("Removed 1 duplicate emprendedora row(s) after grading" in msg for msg in logs)
        )

    def test_emprendedora_legacy_output_has_no_duplicate_columns(self):
        import pandas as pd
        from applications import grader_e

        source = pd.DataFrame([{
            "full_name": "Applicant",
            "email": "applicant@example.com",
            "internet_access": "yes_ok",
            "commit_3_months": "yes",
            "business_age": "1_3y",
            "business_description": "Business description",
            "growth_how": "Growth plan",
            "biggest_challenge": "Challenge",
        }])

        with patch("applications.grader_e.detect_red_flags", return_value=""), patch(
            "applications.grader_e.grade_unstructured",
            return_value=(4.0, "Relevant response."),
        ):
            result = grader_e.grade_from_dataframe(source, Mock())

        self.assertEqual(result.columns.tolist().count("business_age"), 1)
        self.assertEqual(len(result.columns), len(set(result.columns)))

    def test_emprendedora_current_spanish_slugs_feed_default_grader(self):
        import pandas as pd
        from applications import grader_e

        source = pd.DataFrame([{
            "application_id": 4412,
            "full_name": "Compuoffice",
            "email": "giosmara@example.com",
            "nombre_completo": "Giosmara Cañarte",
            "correo_electronico": "giosmara@example.com",
            "numero_de_whatsapp_con_indicativo_de_pais_ej_57_pa": "+593981139942",
            "cual_es_tu_numero_de_documento_de_identidad_cedula": "0915593545",
            "edad": "55",
            "pais_donde_vives_ahora_2": "ecuador",
            "pais_donde_vives_ahora": "ecuador",
            "comment": "10-anos",
            "descripcion_del_emprendimiento": "Venta de equipos y suministros de oficina.",
            "como_crees_que_este_programa_puede_ayudarte_a_crec": "Quiero aprender nuevas estrategias.",
            "cual_es_tu_mayor_desafio_actualmente_como_emprende": "Impulsar las ventas de mi negocio.",
            "te_gustaria_dejarnos_algun_comentario_duda_o_suger": "Gracias.",
            "test": '[{"row":"Lunes","value":"lunes","label":"Noche"}]',
        }])

        with patch("applications.grader_e.detect_red_flags", return_value=""), patch(
            "applications.grader_e.grade_unstructured",
            return_value=(4.0, "Relevant response."),
        ) as grade_response:
            result = grader_e.grade_from_dataframe(source, Mock())

        row = result.iloc[0]
        self.assertEqual(grade_response.call_count, 3)
        self.assertNotEqual(row["score"], "0.00%")
        self.assertNotIn("Blank or insufficient response", row["score_exp"])
        self.assertEqual(row["full_name"], "Giosmara Cañarte")
        self.assertEqual(row["whatsapp"], "+593981139942")
        self.assertEqual(row["ID"], "0915593545")
        self.assertEqual(row["business_age"], "10-anos")
        self.assertEqual(row["business_description"], "Venta de equipos y suministros de oficina.")
        self.assertEqual(row["growth_how"], "Quiero aprender nuevas estrategias.")
        self.assertEqual(row["biggest_challenge"], "Impulsar las ventas de mi negocio.")
        self.assertEqual(row["availability_grid"], "Lunes - Noche")

    def test_emprendedora_canonical_values_win_over_current_slug_aliases(self):
        from applications import grader_e

        normalized = grader_e._normalize_current_emprendedora_row({
            "business_description": "Canonical response",
            "descripcion_del_emprendimiento": "Alias response",
        })

        self.assertEqual(normalized["business_description"], "Canonical response")

    def test_pairing_config_editor_creates_default_priority_and_ai_rules(self):
        group = FormGroup.objects.create(
            number=901,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )

        response = self.client.get(reverse("admin_pairing_config_editor", args=[group.number]))

        self.assertEqual(response.status_code, 302)
        config = PairingConfig.objects.get(group=group)
        self.assertIn(f"/admin/applications/pairingconfig/{config.id}/change/", response["Location"])
        self.assertTrue(
            PairingPriorityRule.objects.filter(
                config=config,
                comparison_type="availability_overlap",
                required=True,
            ).exists()
        )
        self.assertTrue(
            PairingAIComparison.objects.filter(
                config=config,
                emprendedora_question_slug="growth_how",
                mentora_question_slug="professional_expertise",
            ).exists()
        )

    def test_pairing_editor_uses_question_dropdowns_from_current_group_a1_forms(self):
        group = FormGroup.objects.create(
            number=906,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        other_group = FormGroup.objects.create(
            number=907,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        entrepreneur_form = FormDefinition.objects.create(
            slug="G906_E_A1", name="Group 906 Emprendedora", group=group
        )
        mentor_form = FormDefinition.objects.create(
            slug="G906_M_A1", name="Group 906 Mentora", group=group
        )
        retired_form = FormDefinition.objects.create(
            slug="G906_E_A2", name="Retired Group 906 form", group=group
        )
        other_form = FormDefinition.objects.create(
            slug="G907_E_A1", name="Other group form", group=other_group
        )
        stage = Question.objects.create(
            form=entrepreneur_form,
            text="Current business stage",
            slug="business_stage_current",
            field_type=Question.CHOICE,
            position=1,
        )
        Choice.objects.create(question=stage, label="Idea", value="idea", position=1)
        Choice.objects.create(question=stage, label="Operating", value="operating", position=2)
        Question.objects.create(
            form=mentor_form,
            text="Current mentoring expertise",
            slug="mentoring_expertise_current",
            field_type=Question.LONG_TEXT,
            position=1,
        )
        Question.objects.create(
            form=retired_form,
            text="Retired application question",
            slug="retired_question",
            field_type=Question.SHORT_TEXT,
        )
        Question.objects.create(
            form=other_form,
            text="Other group question",
            slug="other_group_question",
            field_type=Question.SHORT_TEXT,
        )

        response = self.client.get(
            reverse("admin_pairing_config_editor", args=[group.number]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Group 906 pairing rules")
        self.assertContains(response, 'class="ce-pairing-question-select"')
        self.assertContains(response, "Current business stage")
        self.assertContains(response, "Current mentoring expertise")
        self.assertContains(response, "Idea (stored as idea) / Operating (stored as operating)")
        self.assertContains(response, "Group 906 Emprendedora (G906_E_A1)")
        self.assertContains(response, "Group 906 Mentora (G906_M_A1)")
        self.assertNotContains(response, "Retired application question")
        self.assertNotContains(response, "Other group question")
        self.assertContains(response, "ce-pairing-guide")
        self.assertContains(response, "ce-pairing-answer-preview")
        self.assertNotContains(response, "Top k for ai")

    def test_pairing_editor_materializes_group_mentora_form_from_shared_recruitment(self):
        group = FormGroup.objects.create(
            number=917,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2026,
        )
        source_group = FormGroup.objects.create(
            number=916,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2026,
        )
        unrelated_group = FormGroup.objects.create(
            number=915,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        FormDefinition.objects.create(
            slug="reclutamiento_agosto_2026_E_A1",
            name="August recruitment Emprendedoras",
            group=group,
        )
        shared_mentor_form = FormDefinition.objects.create(
            slug="reclutamiento_agosto_2026_M_A1",
            name="August recruitment Mentoras",
            group=source_group,
        )
        shared_question = Question.objects.create(
            form=shared_mentor_form,
            text="Shared mentoring expertise",
            slug="shared_mentor_expertise",
            field_type=Question.LONG_TEXT,
            position=1,
        )
        shared_application = Application.objects.create(
            form=shared_mentor_form,
            name="Shared Mentor",
            email="mentor.shared@example.com",
            approved_for_grading=True,
        )
        Answer.objects.create(
            application=shared_application,
            question=shared_question,
            value="Sales and strategy",
        )

        unrelated_form = FormDefinition.objects.create(
            slug="unrelated_newer_M_A1",
            name="Unrelated newer Mentoras",
            group=unrelated_group,
        )
        Question.objects.create(
            form=unrelated_form,
            text="Unrelated mentor question",
            slug="unrelated_mentor_question",
            field_type=Question.SHORT_TEXT,
            position=1,
        )
        Application.objects.create(
            form=unrelated_form,
            name="Other Mentor",
            email="other@example.com",
        )
        GroupParticipantList.objects.create(
            group=group,
            mentoras_sheet_rows=[
                ["", "A", 1, "Shared Mentor", "M1", "MENTOR.SHARED@EXAMPLE.COM"],
                ["", "A", 2, "Missing Mentor", "M2", "missing@example.com"],
            ],
        )

        from applications.pairing_forms import resolve_pairing_application_form

        before = resolve_pairing_application_form(group, "M")
        self.assertEqual(before.form, shared_mentor_form)
        self.assertEqual(before.source, "shared_application_sibling")
        self.assertEqual(before.matched_email_count, 1)

        response = self.client.post(
            reverse("admin_pairing_config_editor", args=[group.number]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Shared mentoring expertise")
        self.assertContains(response, "Grupo 917 — Aplicación para mentoras")
        self.assertContains(response, "G917_M_A1")
        self.assertContains(response, "copied 1 selected application(s)")
        self.assertContains(response, "1 selected mentora email(s) did not have a copyable A1 application")
        self.assertContains(response, "missing@example.com")
        self.assertContains(response, "missing@example.com")
        self.assertNotContains(response, "shared from the recruitment source")
        self.assertNotContains(response, "No current Mentora A1 application")
        self.assertNotContains(response, "Unrelated mentor question")

        target_form = FormDefinition.objects.get(slug="G917_M_A1", group=group)
        self.assertFalse(target_form.is_public)
        self.assertFalse(target_form.accepting_responses)
        copied_application = Application.objects.get(
            form=target_form,
            email__iexact="mentor.shared@example.com",
        )
        self.assertTrue(copied_application.approved_for_grading)
        self.assertEqual(
            Answer.objects.get(
                application=copied_application,
                question__slug="shared_mentor_expertise",
            ).value,
            "Sales and strategy",
        )
        self.assertFalse(
            Application.objects.filter(form=target_form, email__iexact="missing@example.com").exists()
        )
        self.assertEqual(Application.objects.filter(form=shared_mentor_form).count(), 1)

        resolution = resolve_pairing_application_form(group, "M")
        self.assertEqual(resolution.form, target_form)
        self.assertEqual(resolution.source, "group")

        # A second click is a strict no-op for forms, applications, and answers.
        self.client.post(reverse("admin_pairing_config_editor", args=[group.number]))
        self.assertEqual(FormDefinition.objects.filter(slug="G917_M_A1").count(), 1)
        self.assertEqual(Application.objects.filter(form=target_form).count(), 1)
        self.assertEqual(Answer.objects.filter(application=copied_application).count(), 1)

    def test_pairing_form_resolver_prefers_direct_group_form_over_shared_source(self):
        group = FormGroup.objects.create(
            number=918,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2026,
        )
        source_group = FormGroup.objects.create(
            number=919,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2026,
        )
        shared_form = FormDefinition.objects.create(
            slug="reclutamiento_otro_M_A1",
            name="Shared Mentora application",
            group=source_group,
        )
        direct_form = FormDefinition.objects.create(
            slug="G918_M_A1",
            name="Group 918 Mentora application",
            group=group,
        )
        Application.objects.create(
            form=shared_form,
            name="Repeated Mentor",
            email="repeat@example.com",
        )
        Application.objects.create(
            form=direct_form,
            name="Current Mentor",
            email="repeat@example.com",
        )

        from applications.pairing_forms import resolve_pairing_application_form

        resolution = resolve_pairing_application_form(
            group,
            "M",
            ["REPEAT@EXAMPLE.COM"],
        )

        self.assertEqual(resolution.form, direct_form)
        self.assertEqual(resolution.source, "group")

    def test_pairing_runtime_resolves_shared_form_from_posted_mentor_emails(self):
        group = FormGroup.objects.create(
            number=923,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2026,
        )
        source_group = FormGroup.objects.create(
            number=924,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2026,
        )
        entrepreneur_form = FormDefinition.objects.create(
            slug="G923_E_A1",
            name="Group 923 Emprendedora application",
            group=group,
        )
        shared_mentor_form = FormDefinition.objects.create(
            slug="reclutamiento_agosto_runtime_M_A1",
            name="August runtime Mentoras",
            group=source_group,
        )
        Application.objects.create(
            form=shared_mentor_form,
            name="Shared Mentor",
            email="runtime.mentor@example.com",
        )

        from applications.admin_views import _pair_one_group

        pairing_config = SimpleNamespace(priority_rules=[], ai_comparisons=[])
        with patch(
            "applications.admin_views.runtime_pairing_config_for_group",
            return_value=pairing_config,
        ), patch(
            "applications.admin_views._build_master_df_for_form",
            side_effect=[object(), RuntimeError("resolved both forms")],
        ) as build_master:
            with self.assertRaisesRegex(RuntimeError, "resolved both forms"):
                _pair_one_group(
                    group.number,
                    ["founder@example.com"],
                    ["RUNTIME.MENTOR@EXAMPLE.COM"],
                )

        self.assertEqual(build_master.call_args_list[0].args[0], entrepreneur_form)
        self.assertEqual(build_master.call_args_list[1].args[0], shared_mentor_form)

    def test_pairing_home_prefills_selected_groups_participant_emails(self):
        group = FormGroup.objects.create(
            number=908,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        other_group = FormGroup.objects.create(
            number=909,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        GroupParticipantList.objects.create(
            group=group,
            mentoras_sheet_rows=[
                ["", "A", 1, "Mentor One", "M1", "mentor.one@example.com"],
                ["", "A", 2, "Mentor Two", "M2", "mentor.two@example.com"],
            ],
            emprendedoras_sheet_rows=[
                ["", "A", 1, "Founder", "E1", "founder@example.com"],
            ],
        )
        GroupParticipantList.objects.create(
            group=other_group,
            mentoras_emails_text="other.mentor@example.com",
            emprendedoras_emails_text="other.founder@example.com",
        )
        selected_output = GradedFile.objects.create(
            form_slug="PAIR_G908",
            csv_text="mentor,founder\nmentor.one@example.com,founder@example.com",
        )
        GradedFile.objects.create(
            form_slug="PAIR_G909",
            csv_text="mentor,founder\nother.mentor@example.com,other.founder@example.com",
        )

        response = self.client.get(
            reverse("admin_emparejamiento_home"),
            {"group": group.number},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "mentor.one@example.com")
        self.assertContains(response, "mentor.two@example.com")
        self.assertContains(response, "founder@example.com")
        self.assertNotContains(response, "other.mentor@example.com")
        self.assertContains(response, "2 emails")
        self.assertContains(response, "1 email")
        self.assertContains(response, reverse("admin_grading_live_sheet_file", args=[selected_output.id]))
        self.assertContains(response, "These emails are loaded from Group 908")
        self.assertContains(response, 'id="ce-pairing-group"')
        self.assertContains(
            response,
            f'action="{reverse("admin_pairing_config_editor", args=[group.number])}"',
        )
        self.assertContains(response, "If one application type is still in a shared recruitment source")

    def test_pairing_only_includes_active_participants_and_rechecks_at_job_start(self):
        from applications.admin_views import _run_pair_job
        from applications.models import PairingJob
        from applications.pairing_forms import active_pairing_participant_emails
        import pandas as pd

        group = FormGroup.objects.create(
            number=919, start_day=1, start_month="enero", end_month="abril", year=2026,
        )
        rows = [
            ["", status, i, "Person", "ID", f"person{i}@example.com"]
            for i, status in enumerate([
                "Activa", " a ", "Graduada", "No Continua P", "No Continua PP",
                "Siguiente grupo", "Cambio de grupo", "", "unknown", "Exelente",
            ])
        ]
        participants = GroupParticipantList.objects.create(
            group=group, mentoras_sheet_rows=rows, emprendedoras_sheet_rows=rows,
            mentoras_emails_text="legacy@example.com",
            emprendedoras_emails_text="legacy@example.com",
        )
        active = {"person0@example.com", "person1@example.com"}
        for track in ("M", "E"):
            self.assertEqual(active_pairing_participant_emails(group, track), active)
        response = self.client.get(reverse("admin_emparejamiento_home"), {"group": group.number})
        self.assertEqual(set(response.context["mentoras_emails"].splitlines()), active)
        self.assertEqual(set(response.context["emprendedoras_emails"].splitlines()), active)

        submitted = "\n".join([row[5] for row in rows] + ["legacy@example.com", "outsider@example.com"])
        with patch("applications.admin_views.threading.Thread") as thread:
            self.client.post(reverse("admin_emparejamiento_run", args=[group.number]), {
                "mentoras_emails": submitted, "emprendedoras_emails": submitted,
            })
        job_id, number, emp_emails, mentor_emails = thread.call_args.kwargs["args"]
        self.assertEqual(set(emp_emails), active)
        self.assertEqual(set(mentor_emails), active)

        rows[0][1] = "Graduada"
        participants.mentoras_sheet_rows = rows
        participants.emprendedoras_sheet_rows = rows
        participants.save()
        with patch("applications.admin_views._pair_one_group", return_value=pd.DataFrame()) as pair, patch(
            "applications.admin_views.sync_generated_csv_artifact"
        ):
            _run_pair_job(job_id, number, emp_emails, mentor_emails)
            self.assertEqual(pair.call_args.kwargs["emp_emails"], ["person1@example.com"])
            self.assertEqual(pair.call_args.kwargs["mentor_emails"], ["person1@example.com"])

        participants.mentoras_sheet_rows = []
        participants.save()
        self.assertEqual(active_pairing_participant_emails(group, "M"), set())
        existing_output = GradedFile.objects.get(form_slug=f"PAIR_G{group.number}")
        with patch("applications.admin_views._pair_one_group") as pair:
            _run_pair_job(job_id, number, emp_emails, mentor_emails)
        pair.assert_not_called()
        self.assertEqual(PairingJob.objects.get(pk=job_id).status, PairingJob.STATUS_FAILED)
        self.assertTrue(GradedFile.objects.filter(pk=existing_output.pk).exists())
        count = PairingJob.objects.count()
        with patch("applications.admin_views.threading.Thread") as thread:
            self.client.post(reverse("admin_emparejamiento_run", args=[group.number]), {
                "mentoras_emails": submitted, "emprendedoras_emails": submitted,
            })
        thread.assert_not_called()
        self.assertEqual(PairingJob.objects.count(), count)

    def test_pairing_rule_form_accepts_only_selected_groups_current_questions(self):
        group = FormGroup.objects.create(
            number=910,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        other_group = FormGroup.objects.create(
            number=911,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        entrepreneur_form = FormDefinition.objects.create(
            slug="G910_E_A1", name="Group 910 Emprendedora", group=group
        )
        mentor_form = FormDefinition.objects.create(
            slug="G910_M_A1", name="Group 910 Mentora", group=group
        )
        other_form = FormDefinition.objects.create(
            slug="G911_E_A1", name="Group 911 Emprendedora", group=other_group
        )
        entrepreneur_question = Question.objects.create(
            form=entrepreneur_form,
            text="Business goal",
            slug="group_910_business_goal",
            field_type=Question.LONG_TEXT,
        )
        mentor_question = Question.objects.create(
            form=mentor_form,
            text="Mentoring experience",
            slug="group_910_mentoring_experience",
            field_type=Question.LONG_TEXT,
        )
        other_question = Question.objects.create(
            form=other_form,
            text="Other group question",
            slug="group_911_question",
            field_type=Question.LONG_TEXT,
        )
        config = PairingConfig.objects.create(group=group)
        form_data = {
            "config": config.id,
            "label": "Goals and experience",
            "emprendedora_question_slug": entrepreneur_question.slug,
            "mentora_question_slug": mentor_question.slug,
            "comparison_type": PairingPriorityRule.COMPARE_EXACT,
            "weight": "2.00",
            "required": False,
            "output_key": "goals_experience",
            "active": True,
            "position": 1,
        }

        form = PairingRuleAdminForm(data=form_data, pairing_config=config)
        self.assertTrue(form.is_valid(), form.errors)
        saved_rule = form.save()
        self.assertEqual(saved_rule.config, config)

        form_data["emprendedora_question_slug"] = other_question.slug
        cross_group_form = PairingRuleAdminForm(data=form_data, pairing_config=config)
        self.assertFalse(cross_group_form.is_valid())
        self.assertIn("emprendedora_question_slug", cross_group_form.errors)

    def test_pairing_job_uses_current_a1_forms_instead_of_retired_a2_forms(self):
        from applications.admin_views import PAIR_HEADERS, _pair_one_group

        group = FormGroup.objects.create(
            number=912,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        current_e = FormDefinition.objects.create(
            slug="G912_E_A1", name="Current entrepreneur application", group=group
        )
        current_m = FormDefinition.objects.create(
            slug="G912_M_A1", name="Current mentor application", group=group
        )
        FormDefinition.objects.create(
            slug="G912_E_A2", name="Retired entrepreneur application", group=group
        )
        FormDefinition.objects.create(
            slug="G912_M_A2", name="Retired mentor application", group=group
        )
        Question.objects.create(
            form=current_e,
            text="Current entrepreneur answer",
            slug="current_entrepreneur_answer",
            field_type=Question.LONG_TEXT,
        )
        Question.objects.create(
            form=current_m,
            text="Current mentor answer",
            slug="current_mentor_answer",
            field_type=Question.LONG_TEXT,
        )
        logs = []

        result = _pair_one_group(
            group_num=group.number,
            emp_emails=["founder@example.com"],
            mentor_emails=["mentor@example.com"],
            log_fn=logs.append,
        )

        self.assertTrue(result.empty)
        self.assertEqual(
            list(result.columns),
            PAIR_HEADERS
            + [
                "current_entrepreneur_answer_emprendedora",
                "current_mentor_answer_mentora",
            ],
        )
        self.assertTrue(
            any("G912_E_A1 and G912_M_A1" in message for message in logs),
            logs,
        )
        self.assertFalse(any("G912_E_A2" in message or "G912_M_A2" in message for message in logs))

    def test_pairing_uses_configured_a1_grid_questions_for_availability(self):
        from applications.admin_views import (
            PAIR_HEADERS,
            _pair_one_group,
            _parse_emp_availability,
        )

        group = FormGroup.objects.create(
            number=913,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2026,
        )
        entrepreneur_form = FormDefinition.objects.create(
            slug="G913_E_A1", name="Current entrepreneur application", group=group
        )
        mentor_form = FormDefinition.objects.create(
            slug="G913_M_A1", name="Current mentor application", group=group
        )
        entrepreneur_full_name = Question.objects.create(
            form=entrepreneur_form,
            text="Nombre completo",
            slug="nombre_completo",
            field_type=Question.SHORT_TEXT,
        )
        mentor_full_name = Question.objects.create(
            form=mentor_form,
            text="Nombre completo",
            slug="nombre_completo",
            field_type=Question.SHORT_TEXT,
        )
        entrepreneur_schedule = Question.objects.create(
            form=entrepreneur_form,
            text="When can you participate?",
            slug="current_entrepreneur_schedule",
            field_type=Question.MULTIPLE_CHOICE_GRID,
            grid_rows="Mañana\nTarde\nNoche",
        )
        mentor_schedule = Question.objects.create(
            form=mentor_form,
            text="When can you participate?",
            slug="current_mentor_schedule",
            field_type=Question.MULTIPLE_CHOICE_GRID,
            grid_rows="Mañana\nTarde\nNoche",
        )
        entrepreneur_industry = Question.objects.create(
            form=entrepreneur_form,
            text="Do you have an active active business?",
            slug="business_active",
            field_type=Question.SHORT_TEXT,
        )
        entrepreneur_description = Question.objects.create(
            form=entrepreneur_form,
            text="Business description",
            slug="descripcion_del_emprendimiento",
            field_type=Question.LONG_TEXT,
        )
        mentor_industry = Question.objects.create(
            form=mentor_form,
            text="Business industry",
            slug="industria_de_tu_emprendimiento",
            field_type=Question.SHORT_TEXT,
        )
        entrepreneur_country = Question.objects.create(
            form=entrepreneur_form,
            text="Country",
            slug="pais_donde_vives_ahora_2",
            field_type=Question.SHORT_TEXT,
        )
        mentor_country = Question.objects.create(
            form=mentor_form,
            text="Country",
            slug="pais_donde_vives_ahora",
            field_type=Question.SHORT_TEXT,
        )
        entrepreneur_whatsapp = Question.objects.create(
            form=entrepreneur_form,
            text="WhatsApp",
            slug="whatsapp",
            field_type=Question.SHORT_TEXT,
        )
        mentor_whatsapp_consent = Question.objects.create(
            form=mentor_form,
            text="¿Aceptas recibir información por WhatsApp?",
            slug="contacto_whatsapp_autorizado",
            field_type=Question.CHOICE,
        )
        mentor_whatsapp = Question.objects.create(
            form=mentor_form,
            text="Número de WhatsApp para recibir información",
            slug="numero_de_whatsapp_incluye_el_indicativo_de_tu_pai",
            # Imported Group 15 fields can carry an unexpected type. The exact
            # slug and phone-shaped value must still win.
            field_type=Question.CHOICE,
        )
        Question.objects.create(
            form=mentor_form,
            text="New WhatsApp field without historical answers",
            slug="whatsapp",
            field_type=Question.SHORT_TEXT,
        )
        entrepreneur_age = Question.objects.create(
            form=entrepreneur_form,
            text="Business age",
            slug="comment",
            field_type=Question.SHORT_TEXT,
        )
        mentor_age = Question.objects.create(
            form=mentor_form,
            text="Business age",
            slug="cuanto_tiempo_has_estado_operando_o_por_cuanto_tie",
            field_type=Question.SHORT_TEXT,
        )
        entrepreneur_growth = Question.objects.create(
            form=entrepreneur_form,
            text="Growth plan",
            slug="como_crees_que_este_programa_puede_ayudarte_a_crec",
            field_type=Question.LONG_TEXT,
        )
        mentor_expertise = Question.objects.create(
            form=mentor_form,
            text="Professional expertise",
            slug="cual_es_tu_area_de_experiencia_profesional_mas_rel",
            field_type=Question.LONG_TEXT,
        )
        entrepreneur_challenge = Question.objects.create(
            form=entrepreneur_form,
            text="Biggest challenge",
            slug="cual_es_tu_mayor_desafio_actualmente_como_emprende",
            field_type=Question.LONG_TEXT,
        )
        mentor_motivation = Question.objects.create(
            form=mentor_form,
            text="Mentor motivation",
            slug="que_te_motiva_a_ser_mentora_en_este_programa_de_cl",
            field_type=Question.LONG_TEXT,
        )
        entrepreneur = Application.objects.create(
            form=entrepreneur_form,
            name="Nombre del negocio incorrecto",
            email="founder@example.com",
        )
        mentor = Application.objects.create(
            form=mentor_form,
            name="Empresa de la mentora incorrecta",
            email="mentor@example.com",
        )
        second_mentor = Application.objects.create(
            form=mentor_form,
            name="Second Mentor",
            email="second.mentor@example.com",
        )
        lower_priority_mentor = Application.objects.create(
            form=mentor_form,
            name="Negocio de Lucía incorrecto",
            email="lower.priority.mentor@example.com",
        )
        fallback_mentor_form = FormDefinition.objects.create(
            slug="M_A2",
            name="Historical mentor application after second-stage migration",
        )
        fallback_mentor_whatsapp = Question.objects.create(
            form=fallback_mentor_form,
            text="Número de WhatsApp",
            slug="numero_de_whatsapp_con_indicativo_de_pais_ej_57_pa",
            field_type=Question.CHOICE,
        )
        fallback_mentor = Application.objects.create(
            form=fallback_mentor_form,
            name="Lower Priority Mentor",
            email=lower_priority_mentor.email.upper(),
        )
        Answer.objects.create(
            application=fallback_mentor,
            question=fallback_mentor_whatsapp,
            value="+51 900 123 456",
        )
        Answer.objects.create(
            application=entrepreneur,
            question=entrepreneur_full_name,
            value="Ana Emprendedora",
        )
        Answer.objects.create(
            application=mentor,
            question=mentor_full_name,
            value="María Mentora",
        )
        Answer.objects.create(
            application=lower_priority_mentor,
            question=mentor_full_name,
            value="Lucía Mentora",
        )
        Answer.objects.create(
            application=entrepreneur,
            question=entrepreneur_schedule,
            value=json.dumps([
                # Current G16 layout: row is the day and label is the time.
                {"row": "Martes", "value": "martes", "label": "Tarde"},
            ]),
        )
        Answer.objects.create(
            application=mentor,
            question=mentor_schedule,
            value=json.dumps([
                {"row": "Tarde", "value": "martes", "label": "Martes"},
                {"row": "Noche", "value": "viernes", "label": "Viernes"},
            ]),
        )
        Answer.objects.create(
            application=second_mentor,
            question=mentor_schedule,
            value=json.dumps([
                {"row": "Tarde", "value": "martes", "label": "Martes"},
            ]),
        )
        Answer.objects.create(
            application=lower_priority_mentor,
            question=mentor_schedule,
            value=json.dumps([
                {"row": "Tarde", "value": "martes", "label": "Martes"},
            ]),
        )
        for application, answers in (
            (
                entrepreneur,
                (
                    (entrepreneur_industry, "yes"),
                    (entrepreneur_description, "Ofrezco servicios de consultoría para empresas."),
                    (entrepreneur_country, "colombia"),
                    (entrepreneur_whatsapp, "+57 300 111 2233"),
                    (entrepreneur_age, "1-5-anos"),
                    (entrepreneur_growth, "I need a practical growth plan."),
                    (entrepreneur_challenge, "I need to find more customers."),
                ),
            ),
            (
                mentor,
                (
                    (mentor_industry, "services"),
                    (mentor_country, "colombia"),
                    (mentor_whatsapp_consent, "Sí"),
                    (mentor_whatsapp, "+57 300 444 5566"),
                    (mentor_age, "5-10nanos"),
                    (mentor_expertise, "I help companies grow their sales."),
                    (mentor_motivation, "I want to help founders find customers."),
                ),
            ),
            (
                second_mentor,
                (
                    (mentor_industry, "services"),
                    (mentor_country, "colombia"),
                    (mentor_whatsapp_consent, "Sí"),
                    (mentor_whatsapp, "+57 300 777 8899"),
                    (mentor_age, "5-10nanos"),
                    (mentor_expertise, "I help companies build growth plans."),
                    (mentor_motivation, "I want to help founders solve challenges."),
                ),
            ),
            (
                lower_priority_mentor,
                (
                    (mentor_industry, "services"),
                    (mentor_country, "peru"),
                    (mentor_whatsapp_consent, "Sí"),
                    (mentor_age, "5-10nanos"),
                    (mentor_expertise, "I help product companies."),
                    (mentor_motivation, "I want to help entrepreneurs."),
                ),
            ),
        ):
            for question, value in answers:
                Answer.objects.create(
                    application=application,
                    question=question,
                    value=value,
                )
        config = PairingConfig.objects.create(
            group=group,
            availability_required=True,
            # This retired value must not limit or trigger AI candidates.
            top_k_for_ai=1,
        )
        PairingPriorityRule.objects.create(
            config=config,
            label="Availability",
            emprendedora_question_slug=entrepreneur_schedule.slug,
            mentora_question_slug=mentor_schedule.slug,
            comparison_type=PairingPriorityRule.COMPARE_AVAILABILITY,
            weight=50,
            required=True,
            # Runtime must not let a stale/swapped output key move schedules
            # into the industry CSV column.
            output_key="industry",
        )
        PairingPriorityRule.objects.create(
            config=config,
            label="Industry",
            emprendedora_question_slug="industry",
            mentora_question_slug="business_industry",
            comparison_type=PairingPriorityRule.COMPARE_EXACT,
            weight=20,
            output_key="availability",
        )
        PairingPriorityRule.objects.create(
            config=config,
            label="Country",
            emprendedora_question_slug="country_residence",
            mentora_question_slug="country_residence",
            comparison_type=PairingPriorityRule.COMPARE_EXACT,
            weight=10,
            output_key="country",
        )
        PairingPriorityRule.objects.create(
            config=config,
            label="Business age",
            emprendedora_question_slug="business_age",
            mentora_question_slug="business_years",
            comparison_type=PairingPriorityRule.COMPARE_BUSINESS_AGE,
            weight=5,
            output_key="biz_age",
        )
        PairingAIComparison.objects.create(
            config=config,
            label="Expertise and growth",
            emprendedora_question_slug="growth_how",
            mentora_question_slug="professional_expertise",
            weight=40,
            prompt=(
                "Compare the entrepreneur's growth needs with the mentor's "
                "specific growth expertise."
            ),
            output_key="llm1",
        )
        PairingAIComparison.objects.create(
            config=config,
            label="Motivation and challenge",
            emprendedora_question_slug="biggest_challenge",
            mentora_question_slug="motivation",
            weight=30,
            prompt=(
                "Compare the entrepreneur's current challenge with the mentor's "
                "specific motivation for helping."
            ),
            output_key="llm2",
        )
        logs = []

        def summarize_dataset_once(_client, participants, **_kwargs):
            profiles = {}
            for participant in participants:
                participant_id = participant["participant_id"]
                is_best_mentor = participant_id == f"M:{lower_priority_mentor.email}"
                is_entrepreneur = participant_id == f"E:{entrepreneur.email}"
                for comparison in participant["comparisons"]:
                    index = comparison["index"]
                    if is_entrepreneur or is_best_mentor:
                        tags = (
                            ["growth-strategy", "sales-planning"]
                            if index == 1
                            else ["customer-acquisition", "marketing-strategy"]
                        )
                    else:
                        tags = ["operations", "leadership"]
                    profiles[(participant_id, index)] = {
                        "tags": tags,
                        "summary": "Normalized participant themes.",
                    }
            return profiles

        def embed_dataset_once(_client, participants, **_kwargs):
            vectors = {}
            for participant in participants:
                participant_id = participant["participant_id"]
                is_semantic_match = participant_id in {
                    f"E:{entrepreneur.email}",
                    f"M:{lower_priority_mentor.email}",
                }
                for comparison in participant["comparisons"]:
                    vectors[(participant_id, comparison["index"])] = (
                        [1.0, 0.0] if is_semantic_match else [0.0, 1.0]
                    )
            return vectors

        with override_settings(OPENAI_API_KEY="test-key"), patch(
            "applications.admin_views.OpenAI"
        ), patch(
            "applications.admin_views._llm_dataset_pairing_profiles",
            side_effect=summarize_dataset_once,
        ) as mock_dataset_summary, patch(
            "applications.admin_views._pairing_embedding_vectors",
            side_effect=embed_dataset_once,
        ) as mock_embedding_vectors:
            result = _pair_one_group(
                group_num=group.number,
                emp_emails=[entrepreneur.email],
                mentor_emails=[
                    mentor.email,
                    second_mentor.email,
                    lower_priority_mentor.email,
                ],
                log_fn=logs.append,
            )

        self.assertEqual(len(result), 1)
        self.assertEqual(list(result.columns[:16]), PAIR_HEADERS)
        self.assertEqual(result.iloc[0]["emprendedora_name"], "Ana Emprendedora")
        self.assertEqual(result.iloc[0]["mentora_name"], "Lucía Mentora")
        self.assertEqual(
            result.iloc[0]["whatsapp_emprendedora"],
            "+57 300 111 2233",
        )
        self.assertEqual(
            result.iloc[0]["country_residence_emprendedora"],
            "colombia",
        )
        self.assertEqual(result.iloc[0]["whatsapp_mentora"], "+51 900 123 456")
        self.assertEqual(result.iloc[0]["country_residence_mentora"], "peru")
        self.assertNotIn("whatsapp_emprendedora", result.columns[16:])
        self.assertNotIn(
            "pais_donde_vives_ahora_2_emprendedora",
            result.columns[16:],
        )
        self.assertNotIn(
            "numero_de_whatsapp_incluye_el_indicativo_de_tu_pai_mentora",
            result.columns[16:],
        )
        self.assertNotIn(
            "pais_donde_vives_ahora_mentora",
            result.columns[16:],
        )
        self.assertIn("business_active_emprendedora", result.columns[16:])
        self.assertIn(
            "cual_es_tu_area_de_experiencia_profesional_mas_rel_mentora",
            result.columns[16:],
        )
        self.assertTrue(
            any(
                "numero_de_whatsapp_incluye_el_indicativo_de_tu_pai "
                "(2 phone value(s))" in message
                for message in logs
            ),
            logs,
        )
        self.assertTrue(
            any(
                "Mentor WhatsApp cross-form fallback: 1 output row(s) recovered"
                in message
                for message in logs
            ),
            logs,
        )
        self.assertEqual(
            result.iloc[0]["mentora_email"],
            lower_priority_mentor.email,
        )
        self.assertEqual(result.iloc[0]["matching_availability"], "tue_afternoon")
        self.assertNotEqual(result.iloc[0]["matching_availability"], "NO MATCH FOUND")
        self.assertEqual(
            result.iloc[0]["matching_industry"],
            "Sí — Emprendedora: Servicios / consultoría / turismo / marketing "
            "(inferida de la descripción); "
            "Mentora: Servicios / consultoría / turismo / marketing",
        )
        self.assertEqual(
            result.iloc[0]["emprendedora_industry"],
            "Servicios / consultoría / turismo / marketing (inferida de la descripción)",
        )
        self.assertEqual(
            result.iloc[0]["mentora_industry"],
            "Servicios / consultoría / turismo / marketing",
        )
        self.assertEqual(result.iloc[0]["matching_country"], "none")
        self.assertEqual(
            result.iloc[0]["business_age_matching"],
            "Sí — Emprendedora: 1–5 años; Mentora: 5–10 años",
        )
        self.assertEqual(
            result.iloc[0]["expertise_growth_matching"],
            "Expertise and growth comparison — Entrepreneur: Normalized participant "
            "themes; Mentor: Normalized participant themes. "
            "Semantic complementarity: 100/100 based on the configured criterion.",
        )
        self.assertEqual(
            result.iloc[0]["motivation_challenge_match"],
            "Motivation and challenge comparison — Entrepreneur: Normalized participant "
            "themes; Mentor: Normalized participant themes. "
            "Semantic complementarity: 100/100 based on the configured criterion.",
        )
        self.assertEqual(mock_dataset_summary.call_count, 1)
        self.assertEqual(mock_embedding_vectors.call_count, 1)
        profile_inputs = mock_dataset_summary.call_args.args[1]
        profile_criteria = mock_dataset_summary.call_args.kwargs["criteria"]
        self.assertEqual(len(profile_inputs), 4)
        self.assertEqual(len(profile_criteria), 2)
        self.assertIn(
            "growth",
            profile_criteria[0]["configured_prompt"].lower(),
        )
        self.assertEqual(
            sum(len(participant["comparisons"]) for participant in profile_inputs),
            8,
        )
        self.assertTrue(
            any(
                "emprendedora=current_entrepreneur_schedule, "
                "mentora=current_mentor_schedule" in message
                for message in logs
            ),
            logs,
        )
        self.assertTrue(
            any("Resolved legacy standard rule 'Industry'" in message for message in logs),
            logs,
        )
        self.assertTrue(
            any("Resolved legacy AI comparison 'Expertise and growth'" in message for message in logs),
            logs,
        )
        self.assertTrue(
            any(
                "Building semantic matches for 4 participants and summarizing "
                "2 AI criterion dataset(s) in parallel before pairing"
                in message
                for message in logs
            ),
            logs,
        )
        self.assertTrue(
            any(
                "Expertise and growth (40) narrowed 3 candidates to 1" in message
                for message in logs
            ),
            logs,
        )
        self.assertTrue(
            any(
                "Availability (50) → Expertise and growth (40) → "
                "Motivation and challenge (30) → Industry (20) → Country (10)"
                in message
                for message in logs
            ),
            logs,
        )
        self.assertEqual(
            _parse_emp_availability(
                '[{"row":"Mañana","value":"test","label":"Lunes"}]'
            ),
            {"mon_morning"},
        )
        self.assertEqual(
            _parse_emp_availability(
                '[{"row":"Lunes","value":"miercoles","label":"Noche"}]'
            ),
            {"mon_night"},
        )

    def test_dataset_pairing_ai_summarizes_everyone_in_one_request(self):
        from applications.admin_views import _llm_dataset_pairing_profiles

        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "profiles": [
                    {
                        "participant_id": "E:founder@example.com",
                        "comparisons": [
                            {
                                "index": 1,
                                "tags": ["Sales Growth", "Digital Marketing"],
                                "summary": "Needs help growing sales.",
                            },
                        ],
                    },
                    {
                        "participant_id": "M:mentor@example.com",
                        "comparisons": [
                            {
                                "index": 1,
                                "tags": ["sales-growth", "digital-marketing"],
                                "summary": "Experienced in sales growth.",
                            },
                        ],
                    },
                ],
            })))]
        )
        participants = [
            {
                "participant_id": "E:founder@example.com",
                "role": "entrepreneur",
                "comparisons": [{"index": 1, "response": "I need more sales."}],
            },
            {
                "participant_id": "M:mentor@example.com",
                "role": "mentor",
                "comparisons": [{"index": 1, "response": "I grow online sales."}],
            },
        ]

        configured_prompt = (
            "Compare only customer acquisition and digital sales strategy in "
            "{{ entrepreneur_text }} and {{ mentor_text }}."
        )
        result = _llm_dataset_pairing_profiles(
            client,
            participants,
            criteria=[{
                "index": 1,
                "label": "Expertise and growth",
                "configured_prompt": configured_prompt,
            }],
        )

        self.assertEqual(
            result[("E:founder@example.com", 1)]["tags"],
            ["sales-growth", "digital-marketing"],
        )
        self.assertEqual(
            result[("M:mentor@example.com", 1)]["tags"],
            ["sales-growth", "digital-marketing"],
        )
        client.chat.completions.create.assert_called_once()
        request_prompt = (
            client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
        )
        self.assertIn(configured_prompt, request_prompt)
        self.assertIn("That prompt is authoritative", request_prompt)

    def test_dataset_pairing_ai_runs_criteria_in_parallel_batches(self):
        from applications.admin_views import _llm_dataset_pairing_profiles

        client = Mock()

        def criterion_response(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            index = 2 if "Compare challenges." in prompt else 1
            tag = "sales-growth" if index == 1 else "customer-acquisition"
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                    "profiles": [{
                        "participant_id": "E:founder@example.com",
                        "comparisons": [{
                            "index": index,
                            "tags": [tag],
                            "summary": f"Criterion {index} summary.",
                        }],
                    }],
                })))]
            )

        client.chat.completions.create.side_effect = criterion_response
        participants = [{
            "participant_id": "E:founder@example.com",
            "role": "entrepreneur",
            "comparisons": [
                {"index": 1, "response": "I need a sales plan."},
                {"index": 2, "response": "I need more customers."},
            ],
        }]
        criteria = [
            {"index": 1, "label": "Growth", "configured_prompt": "Compare growth."},
            {"index": 2, "label": "Challenge", "configured_prompt": "Compare challenges."},
        ]

        result = _llm_dataset_pairing_profiles(
            client,
            participants,
            criteria=criteria,
        )

        self.assertEqual(client.chat.completions.create.call_count, 2)
        self.assertEqual(
            result[("E:founder@example.com", 1)]["tags"],
            ["sales-growth"],
        )
        self.assertEqual(
            result[("E:founder@example.com", 2)]["tags"],
            ["customer-acquisition"],
        )

    def test_pairing_embeddings_batch_answers_for_semantic_comparison(self):
        from applications.admin_views import (
            _pairing_cosine_similarity,
            _pairing_embedding_vectors,
        )

        client = Mock()
        client.embeddings.create.return_value = SimpleNamespace(data=[
            SimpleNamespace(index=0, embedding=[1.0, 0.0]),
            SimpleNamespace(index=1, embedding=[0.8, 0.2]),
        ])
        participants = [
            {
                "participant_id": "E:founder@example.com",
                "role": "entrepreneur",
                "comparisons": [{
                    "index": 1,
                    "label": "Expertise and growth",
                    "response": "Necesito capital de trabajo.",
                }],
            },
            {
                "participant_id": "M:mentor@example.com",
                "role": "mentor",
                "comparisons": [{
                    "index": 1,
                    "label": "Expertise and growth",
                    "response": "Tengo experiencia en finanzas.",
                }],
            },
        ]
        configured_prompt = "Match business needs to complementary mentor expertise."

        vectors = _pairing_embedding_vectors(
            client,
            participants,
            criteria=[{
                "index": 1,
                "label": "Expertise and growth",
                "configured_prompt": configured_prompt,
            }],
        )

        self.assertEqual(client.embeddings.create.call_count, 1)
        embedding_inputs = client.embeddings.create.call_args.kwargs["input"]
        self.assertEqual(len(embedding_inputs), 2)
        self.assertTrue(all(configured_prompt not in item for item in embedding_inputs))
        self.assertIn("Necesito capital de trabajo.", embedding_inputs[0])
        self.assertIn("Tengo experiencia en finanzas.", embedding_inputs[1])
        self.assertGreater(
            _pairing_cosine_similarity(
                vectors[("E:founder@example.com", 1)],
                vectors[("M:mentor@example.com", 1)],
            ),
            0.9,
        )

    def test_semantic_score_requires_specific_theme_evidence_for_high_score(self):
        from applications.admin_views import _pairing_calibrated_semantic_score

        broad_match = _pairing_calibrated_semantic_score(
            0.92,
            {"sales-growth", "national-market-positioning"},
            {"personal-growth", "entrepreneurship-development"},
            [],
        )
        concrete_match = _pairing_calibrated_semantic_score(
            0.92,
            {"sales-growth", "national-market-positioning"},
            {"sales-growth", "national-market-positioning"},
            ["national-market-positioning", "sales-growth"],
        )

        self.assertLessEqual(broad_match, 2.5)
        self.assertGreater(concrete_match, 4.5)

    def test_local_pairing_summary_prioritizes_prompt_specific_phrases(self):
        from applications.admin_views import _pairing_local_summary_tags

        tags = _pairing_local_summary_tags(
            "Necesito mejorar adquisicion de clientes y marketing digital.",
            "Focus on customer acquisition and digital marketing.",
        )

        self.assertIn("marketing-digital", tags[:4])

    def test_pairing_explanation_compares_actual_answers_during_local_fallback(self):
        from applications.admin_views import _pairing_match_explanation

        explanation = _pairing_match_explanation(
            "Motivation and challenge",
            [],
            entrepreneur_summary=(
                "Prompt-guided local themes: acompanada-herramientas, "
                "falta-presupuesto"
            ),
            mentor_summary="Prompt-guided local themes: compartir-inspirar",
            entrepreneur_response=(
                "Necesito herramientas y presupuesto para sentirme acompañada."
            ),
            mentor_response=(
                "Me encanta compartir mi experiencia e inspirar a otras personas."
            ),
        )

        self.assertEqual(
            explanation,
            "Motivation and challenge comparison — Entrepreneur: Necesito herramientas "
            "y presupuesto para sentirme acompañada; Mentor: Me encanta compartir mi "
            "experiencia e inspirar a otras personas. "
            "No specific overlap was identified for this criterion.",
        )
        self.assertNotIn("Prompt-guided local themes", explanation)
        self.assertNotIn("|", explanation)

    def test_pairing_explanation_ignores_generic_shared_theme(self):
        from applications.admin_views import _normalize_pairing_tags

        self.assertEqual(
            _normalize_pairing_tags([
                "parte",
                "mayor",
                "growth",
                "personal-growth",
                "business-development",
                "customer-acquisition",
            ]),
            ["customer-acquisition"],
        )

    def test_local_pairing_summary_does_not_match_mayor_across_contexts(self):
        from applications.admin_views import _pairing_local_summary_tags

        entrepreneur_tags = set(_pairing_local_summary_tags(
            "Nuestro mayor desafío es conseguir un pequeño capital de trabajo "
            "para lanzar una nueva línea de productos.",
        ))
        mentor_tags = set(_pairing_local_summary_tags(
            "Me motiva conectar con una comunidad de emprendedoras mayor a nivel "
            "nacional y brindar un mensaje con propósito.",
        ))

        self.assertNotIn("mayor", entrepreneur_tags)
        self.assertNotIn("mayor", mentor_tags)
        self.assertFalse(entrepreneur_tags.intersection(mentor_tags))

    @patch("applications.admin_views.sync_generated_csv_artifact")
    @patch("applications.admin_views.OpenAI")
    def test_grade_job_pulls_second_stage_answers_for_combined_applications(
        self, mock_openai_cls, mock_drive_sync
    ):
        import csv

        from applications.admin_views import _run_grade_job
        from applications.models import GradedFile, GradingJob

        mock_client = Mock()
        mock_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content="Score: 4\nExplanation: Clara y especifica."
            ))]
        )
        mock_openai_cls.return_value = mock_client
        mock_drive_sync.return_value = SimpleNamespace(status="skipped", detail="test")

        form_a1 = FormDefinition.objects.create(slug="G950_E_A1", name="A1")
        Question.objects.create(
            form=form_a1, slug="whatsapp", text="WhatsApp",
            field_type=Question.SHORT_TEXT, position=1, active=True,
        )
        form_a2 = FormDefinition.objects.create(slug="G950_E_A2", name="A2")
        for position, slug in enumerate(
            ("business_description", "growth_how", "biggest_challenge"), start=1
        ):
            Question.objects.create(
                form=form_a2, slug=slug, text=slug,
                field_type=Question.LONG_TEXT, position=position, active=True,
            )

        # Simulates a combined A1+A2 submission: the same Application row is
        # promoted to the A2 form once both stages are completed, and its
        # Answer rows include both stages' questions.
        app = Application.objects.create(
            form=form_a2,
            name="Ana Test",
            email="ana@example.com",
            approved_for_grading=True,
        )
        Answer.objects.create(
            application=app,
            question=Question.objects.get(form=form_a1, slug="whatsapp"),
            value="+57 3000000000",
        )
        for slug, value in (
            ("business_description", "Vendo artesanías locales hechas a mano."),
            ("growth_how", "Quiero aprender a escalar mis ventas en línea."),
            ("biggest_challenge", "Conseguir clientes nuevos de forma constante."),
        ):
            Answer.objects.create(
                application=app,
                question=Question.objects.get(form=form_a2, slug=slug),
                value=value,
            )

        job = GradingJob.objects.create(form_slug="G950_E_A1")
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}):
            _run_grade_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, GradingJob.STATUS_DONE, job.log_text)

        graded = GradedFile.objects.get(form_slug="G950_E_A1")
        self.assertIn("Vendo artesanías locales hechas a mano.", graded.csv_text)
        self.assertNotIn("0.00%", graded.csv_text)
        headers, row = list(csv.reader(StringIO(graded.csv_text)))[:2]
        self.assertIn("info", headers)
        self.assertIn("Participó: No", row[headers.index("info")])

    @patch("applications.admin_views.sync_generated_csv_artifact")
    @patch("applications.admin_views.OpenAI")
    def test_mentor_grade_job_exports_actual_question_text_and_answers(
        self, mock_openai_cls, mock_drive_sync
    ):
        import csv

        from applications.admin_views import _run_grade_job
        from applications.models import GradedFile, GradingJob

        mock_client = Mock()
        mock_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content="Score: 4\nExplanation: Clara y especifica."
            ))]
        )
        mock_openai_cls.return_value = mock_client
        mock_drive_sync.return_value = SimpleNamespace(status="skipped", detail="test")

        group = FormGroup.objects.create(
            number=951,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2026,
        )
        form = FormDefinition.objects.create(
            slug="G951_M_A1",
            name="Mentora actual",
            group=group,
        )
        question_specs = [
            (
                "nombre_completo",
                "Nombre completo",
                "Andrea Persona",
            ),
            (
                "cual_es_tu_area_de_experiencia_profesional_mas_rel",
                "¿Cuál es tu área de experiencia profesional más relevante?",
                "Tengo experiencia en finanzas.",
            ),
            (
                "que_te_motiva_a_ser_mentora_en_este_programa_de_cl",
                "¿Qué te motiva a ser mentora en este programa?",
                "Quiero apoyar a otras mujeres.",
            ),
            (
                "por_que_crees_que_serias_una_buena_mentora_para_un",
                "¿Por qué crees que serías una buena mentora?",
                "Escucho y comparto experiencia práctica.",
            ),
            (
                "descripcion_del_negocio",
                "Describe el negocio que diriges o dirigiste",
                "Una consultora financiera.",
            ),
            (
                "soy_mujer",
                "¿Te identificas como mujer?",
                "yes",
            ),
            (
                "tienes_alguna_experiencia_previa_con_mentoria_para",
                "¿Tienes experiencia previa con mentoría?",
                "yes",
            ),
        ]
        app = Application.objects.create(
            form=form,
            name="Nombre del emprendimiento incorrecto",
            email="mentora@example.com",
            approved_for_grading=True,
        )
        for position, (slug, text, value) in enumerate(question_specs, start=1):
            question = Question.objects.create(
                form=form,
                slug=slug,
                text=text,
                field_type=Question.LONG_TEXT,
                position=position,
                active=True,
            )
            Answer.objects.create(application=app, question=question, value=value)

        job = GradingJob.objects.create(form_slug=form.slug)
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}):
            _run_grade_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, GradingJob.STATUS_DONE, job.log_text)
        graded = GradedFile.objects.get(form_slug=form.slug)
        headers, row = list(csv.reader(StringIO(graded.csv_text)))[:2]

        self.assertIn("¿Cuál es tu área de experiencia profesional más relevante?", headers)
        self.assertIn("Tengo experiencia en finanzas.", row)
        self.assertEqual(row[headers.index("nombre_completo")], "Andrea Persona")
        self.assertEqual(row[headers.index("Nombre completo")], "Andrea Persona")
        self.assertIn("¿Te identificas como mujer?", headers)
        self.assertIn("yes", row)
        self.assertIn("info", headers)
        self.assertIn("Participó: No", row[headers.index("info")])
        self.assertNotIn("soy_mujer", headers)
        self.assertNotIn("grading_rubric", headers)
        self.assertNotIn("created_at", headers)
        self.assertNotIn("application_id", headers)
        self.assertNotIn("full_name", headers)
        self.assertNotIn("email", headers)
        self.assertNotIn(
            "tienes_alguna_experiencia_previa_con_mentoria_para",
            headers,
        )
        self.assertNotIn("¿Tienes experiencia previa con mentoría?", headers)


class GradedParticipantHistoryInfoTests(TestCase):
    def test_adds_full_group_and_graduation_history_by_email(self):
        import pandas as pd

        from applications.admin_views import _add_participant_history_info

        entrepreneur_group = FormGroup.objects.create(
            number=12,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2024,
        )
        mentor_group = FormGroup.objects.create(
            number=14,
            start_day=1,
            start_month="agosto",
            end_month="noviembre",
            year=2025,
        )
        GroupParticipantList.objects.create(
            group=entrepreneur_group,
            emprendedoras_sheet_rows=[[
                "", "Graduada", 1, "Ana Histórica", "123", "ANA@example.com"
            ]],
        )
        GroupParticipantList.objects.create(
            group=mentor_group,
            mentoras_sheet_rows=[[
                "", "Activa", 1, "Ana Histórica", "123", "ana@example.com"
            ]],
        )
        source = pd.DataFrame([
            {
                "Status": "N/A",
                "correo_electronico": " ana@example.com ",
                "score": "90%",
            },
            {
                "Status": "N/A",
                "correo_electronico": "new@example.com",
                "score": "80%",
            },
        ])

        result = _add_participant_history_info(source)

        self.assertEqual(
            list(result.columns),
            ["Status", "correo_electronico", "info", "score"],
        )
        history = result.iloc[0]["info"]
        self.assertIn("Participó: Sí", history)
        self.assertIn("Se graduó: Sí — G12", history)
        self.assertIn("G12 Emprendedora (Graduada)", history)
        self.assertIn("G14 Mentora (Activa)", history)
        self.assertEqual(
            result.iloc[1]["info"],
            "Participó: No | Se graduó: No | Historial: Sin participación registrada",
        )


class HelpTextFormattingTests(TestCase):
    def test_pasted_help_text_keeps_paragraphs_and_auto_links_url(self):
        rendered = str(format_help_text(
            "Soy mujer.\n\n"
            "Hablo espanol.\n\n"
            "Revisé el PDF que ofrece una breve introducción.\n\n"
            "https://drive.google.com/file/d/1MPN5JD6WoAsEnkgyUOtEEzfUtiMytD3s/view"
        ))

        self.assertIn("<p>Soy mujer.</p>", rendered)
        self.assertIn("<p>Hablo espanol.</p>", rendered)
        self.assertIn(
            'href="https://drive.google.com/file/d/1MPN5JD6WoAsEnkgyUOtEEzfUtiMytD3s/view"',
            rendered,
        )
        self.assertIn('target="_blank"', rendered)

    def test_legacy_anchor_help_text_is_normalized_without_showing_html(self):
        rendered = str(format_help_text(
            '📄 <a href="https://example.com/file">Abrir PDF</a>'
        ))

        self.assertIn("📄 Abrir PDF", rendered)
        self.assertIn('href="https://example.com/file"', rendered)
        self.assertNotIn("&lt;a", rendered)

    def test_toolbar_rich_text_keeps_safe_formatting_and_removes_scripts(self):
        rendered = str(format_rich_text(
            '<div data-ce-rich-text="1"><div style="line-height: 1.5">'
            '<font size="5"><strong>Important</strong></font>'
            '<script>alert(1)</script></div></div>'
        ))

        self.assertIn('style="line-height: 1.5;"', rendered)
        self.assertIn('<span style="font-size: 1.5em;"><strong>Important</strong></span>', rendered)
        self.assertNotIn("<script", rendered)

    def test_toolbar_rich_text_keeps_safe_inline_images_and_sizing(self):
        rendered = str(format_rich_text(
            '<div data-ce-rich-text="1"><p>Before</p>'
            '<img src="data:image/webp;base64,UklGRg==" alt="Example" '
            'data-ce-align="center" data-ce-width="75" '
            'style="display:block;width:50%;max-width:100%;height:auto;'
            'margin-left:auto;margin-right:0px" onerror="alert(1)">'
            '<p>After</p></div>'
        ))

        self.assertIn('src="data:image/webp;base64,UklGRg=="', rendered)
        self.assertIn('alt="Example"', rendered)
        self.assertIn('data-ce-align="center"', rendered)
        self.assertIn('data-ce-width="75"', rendered)
        self.assertIn("width:50%", rendered.replace(" ", ""))
        self.assertIn("margin-right:0px", rendered.replace(" ", ""))
        self.assertNotIn("onerror", rendered)

    def test_toolbar_rich_text_rejects_unsafe_image_sources(self):
        rendered = str(format_rich_text(
            '<div data-ce-rich-text="1">'
            '<img src="javascript:alert(1)" onload="alert(2)">'
            '<img src="data:text/html;base64,PHNjcmlwdD4=">'
            '</div>'
        ))

        self.assertNotIn("javascript:", rendered)
        self.assertNotIn("data:text/html", rendered)
        self.assertNotIn("onload", rendered)

    def test_toolbar_rich_text_keeps_safe_oversized_image_metadata(self):
        rendered = str(format_rich_text(
            '<div data-ce-rich-text="1">'
            '<img src="data:image/webp;base64,UklGRg==" '
            'data-ce-align="center" data-ce-width="150" data-ce-oversize="1" '
            'data-ce-free-resize="1" '
            'style="width:150%;max-width:none;height:1800px">'
            '</div>'
        ))

        self.assertIn('data-ce-width="150"', rendered)
        self.assertIn('data-ce-oversize="1"', rendered)
        self.assertIn('data-ce-free-resize="1"', rendered)
        self.assertIn("width:150%", rendered.replace(" ", ""))
        self.assertIn("height:1800px", rendered.replace(" ", ""))


class ApplicationEmailValidationTests(TestCase):
    def test_email_and_correo_questions_reject_random_text(self):
        form_def = FormDefinition.objects.create(slug="email_validation", name="Email validation")
        Question.objects.create(
            form=form_def,
            text="Correo electrónico",
            slug="correo_electronico",
            field_type=Question.SHORT_TEXT,
            position=1,
        )
        ApplicationForm = build_application_form(form_def.slug)

        invalid = ApplicationForm({"q_correo_electronico": "random characters"})
        self.assertFalse(invalid.is_valid())
        self.assertIn("correo electrónico válida", str(invalid.errors))

        valid = ApplicationForm({"q_correo_electronico": "person@example.com"})
        self.assertTrue(valid.is_valid(), valid.errors)


class YesNoChoiceRenderingTests(TestCase):
    def setUp(self):
        self.form_def = FormDefinition.objects.create(
            slug="yes_no_rendering",
            name="Yes/no rendering",
            is_public=True,
            accepting_responses=True,
        )
        self.question = Question.objects.create(
            form=self.form_def,
            text="¿Tienes experiencia previa?",
            slug="prior_experience",
            field_type=Question.CHOICE,
            required=True,
            position=1,
        )
        Choice.objects.create(
            question=self.question,
            value="yes",
            label="Sí",
            position=1,
        )
        Choice.objects.create(
            question=self.question,
            value="no",
            label="No",
            position=2,
        )

    def test_yes_no_choice_is_an_unselected_horizontal_radio_group(self):
        form = build_application_form(self.form_def.slug)()
        html = str(form["q_prior_experience"])

        self.assertEqual(html.count('type="radio"'), 2)
        self.assertIn('class="ce-yes-no-options"', html)
        self.assertNotIn("<select", html)
        self.assertNotIn("Selecciona", html)
        self.assertNotIn("checked", html)
        self.assertIsNone(form["q_prior_experience"].value())

    def test_existing_yes_no_answer_is_still_rendered_as_selected(self):
        form = build_application_form(self.form_def.slug)(
            initial={"q_prior_experience": "yes"}
        )
        html = str(form["q_prior_experience"])

        self.assertRegex(html, r'value="yes"[^>]*checked')

    def test_non_yes_no_choice_renders_large_radio_options_instead_of_dropdown(self):
        question = Question.objects.create(
            form=self.form_def,
            text="Selecciona una etapa",
            slug="stage",
            field_type=Question.CHOICE,
            required=True,
            position=2,
        )
        Choice.objects.create(
            question=question,
            value="starting",
            label="Iniciando",
            position=1,
        )
        Choice.objects.create(
            question=question,
            value="growing",
            label="Creciendo",
            position=2,
        )

        form = build_application_form(self.form_def.slug)()
        html = str(form["q_stage"])

        self.assertNotIn("<select", html)
        self.assertNotIn("— Selecciona —", html)
        self.assertIn('class="ce-choice-options"', html)
        self.assertEqual(html.count('type="radio"'), 2)
        self.assertIn('value="starting"', html)
        self.assertIn("Creciendo", html)

        bound = build_application_form(self.form_def.slug)(data={"q_stage": "growing"})
        bound.is_valid()
        self.assertNotIn("q_stage", bound.errors)
        self.assertEqual(bound.cleaned_data["q_stage"], "growing")

    def test_long_choice_lists_use_a_dropdown(self):
        question = Question.objects.create(
            form=self.form_def,
            text="País",
            slug="country",
            field_type=Question.CHOICE,
            required=True,
            position=6,
        )
        for position, (value, label) in enumerate(
            [("ar", "Argentina"), ("bo", "Bolivia"), ("cl", "Chile"), ("co", "Colombia"), ("mx", "México"), ("pe", "Perú")],
            start=1,
        ):
            Choice.objects.create(question=question, value=value, label=label, position=position)

        form_class = build_application_form(self.form_def.slug)
        html = str(form_class()["q_country"])
        self.assertIn("<select", html)
        self.assertIn("Selecciona una opción", html)
        self.assertNotIn('type="radio"', html)

        bound = form_class(data={"q_country": "pe"})
        bound.is_valid()
        self.assertNotIn("q_country", bound.errors)
        self.assertEqual(bound.cleaned_data["q_country"], "pe")

    def test_phone_and_email_questions_are_validated_and_use_mobile_keyboards(self):
        Question.objects.create(
            form=self.form_def, text="Número de WhatsApp", slug="whatsapp",
            field_type=Question.SHORT_TEXT, required=True, position=3,
        )
        Question.objects.create(
            form=self.form_def, text="WhatsApp (con indicativo)", slug="numero_de_whatsapp",
            field_type=Question.INTEGER, required=True, position=4,
        )
        Question.objects.create(
            form=self.form_def, text="Correo electrónico", slug="correo",
            field_type=Question.SHORT_TEXT, required=True, position=5,
        )
        form_class = build_application_form(self.form_def.slug)

        html = str(form_class()["q_numero_de_whatsapp"])
        self.assertIn('type="tel"', html)
        self.assertIn('inputmode="tel"', html)
        self.assertIn('type="email"', str(form_class()["q_correo"]))

        bad = form_class(data={"q_whatsapp": "12345", "q_numero_de_whatsapp": "hola", "q_correo": "ana@gmail"})
        bad.is_valid()
        self.assertIn("q_whatsapp", bad.errors)
        self.assertIn("q_numero_de_whatsapp", bad.errors)
        self.assertIn("q_correo", bad.errors)

        good = form_class(data={
            "q_whatsapp": "+57 300 123 4567",
            "q_numero_de_whatsapp": "+57 (300) 123-4567",
            "q_correo": "ana@gmail.com",
        })
        good.is_valid()
        for name in ("q_whatsapp", "q_numero_de_whatsapp", "q_correo"):
            self.assertNotIn(name, good.errors)
        self.assertEqual(good.cleaned_data["q_numero_de_whatsapp"], 573001234567)

    def test_boolean_editor_type_uses_the_same_unselected_radio_layout(self):
        Question.objects.create(
            form=self.form_def,
            text="¿Confirmas?",
            slug="confirm",
            field_type=Question.BOOLEAN,
            required=True,
            position=2,
        )

        form = build_application_form(self.form_def.slug)()
        html = str(form["q_confirm"])

        self.assertEqual(html.count('type="radio"'), 2)
        self.assertIn('class="ce-yes-no-options"', html)
        self.assertNotIn("Selecciona", html)
        self.assertNotIn("checked", html)


class ApplicationProgressRenderingTests(TestCase):
    def test_progress_label_only_displays_percentage(self):
        form_def = FormDefinition.objects.create(
            slug="percentage_only_progress",
            name="Percentage-only progress",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
        )
        Question.objects.create(
            form=form_def,
            text="Nombre",
            slug="name",
            field_type=Question.SHORT_TEXT,
            required=True,
            position=1,
        )

        response = self.client.get(
            reverse("apply_by_slug", kwargs={"form_slug": form_def.slug}),
            HTTP_HOST="localhost",
        )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn("<span data-progress-label>0%</span>", html)
        self.assertIn("label.textContent = `${percent}%`;", html)
        self.assertNotIn("Sección ${safeCompleted}", html)
        self.assertIn(
            "<em>Guardamos temporalmente tu progreso para entender dónde "
            "se interrumpen las aplicaciones incompletas.</em>",
            html,
        )


class ApplicationIntroContactTests(TestCase):
    def test_name_email_and_whatsapp_are_moved_to_intro_step_once(self):
        form_def = FormDefinition.objects.create(
            slug="intro_identity_fields",
            name="Application with identity intro",
            description="Lee esta introducción antes de comenzar.",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
        )
        personal = Section.objects.create(
            form=form_def,
            title="Datos personales",
            position=1,
        )
        for position, slug, text, confirm in (
            (1, "full_name", "Nombre completo", False),
            (2, "cedula", "Número de cédula", True),
            (3, "email", "Correo electrónico", True),
            (4, "whatsapp", "Número de WhatsApp", True),
        ):
            Question.objects.create(
                form=form_def,
                section=personal,
                text=text,
                slug=slug,
                field_type=Question.SHORT_TEXT,
                required=True,
                confirm_value=confirm,
                position=position,
            )

        response = self.client.get(
            reverse("apply_by_slug", kwargs={"form_slug": form_def.slug}),
            HTTP_HOST="localhost",
        )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        intro_start = html.index('data-section-index="0"')
        personal_start = html.index('data-section-index="1"')
        intro_html = html[intro_start:personal_start]
        personal_html = html[personal_start:]

        expected_intro_names = [
            "q_full_name",
            "q_email",
            "q_email__confirm",
            "q_whatsapp",
            "q_whatsapp__confirm",
        ]
        for field_name in expected_intro_names:
            self.assertIn(f'name="{field_name}"', intro_html)
            self.assertNotIn(f'name="{field_name}"', personal_html)
            self.assertEqual(html.count(f'name="{field_name}"'), 1)
        self.assertIn('name="q_cedula"', personal_html)
        self.assertIn('name="q_cedula__confirm"', personal_html)
        self.assertNotIn('name="q_cedula"', intro_html)
        self.assertNotIn('name="q_cedula__confirm"', intro_html)
        self.assertLess(
            intro_html.index('name="q_full_name"'),
            intro_html.index('name="q_email"'),
        )
        self.assertLess(
            intro_html.index('name="q_email"'),
            intro_html.index('name="q_whatsapp"'),
        )


class MultipleChoiceGridTests(TestCase):
    def setUp(self):
        self.form_def = FormDefinition.objects.create(
            slug="grid_form",
            name="Grid form",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
        )
        self.question = Question.objects.create(
            form=self.form_def,
            text="Califica cada área",
            slug="area_grid",
            field_type=Question.MULTIPLE_CHOICE_GRID,
            grid_rows="Ventas\nFinanzas",
            required=True,
            position=1,
        )
        Choice.objects.create(question=self.question, value="low", label="Bajo", position=1)
        Choice.objects.create(question=self.question, value="high", label="Alto", position=2)

    def test_grid_renders_independent_checkboxes_for_every_cell(self):
        form = build_application_form(self.form_def.slug)()
        html = str(form["q_area_grid"])

        self.assertIn("Ventas", html)
        self.assertIn("Finanzas", html)
        self.assertIn("Bajo", html)
        self.assertIn("Alto", html)
        self.assertIn('name="q_area_grid__row_0"', html)
        self.assertIn('name="q_area_grid__row_1"', html)
        self.assertEqual(html.count('type="checkbox"'), 4)
        self.assertNotIn('type="radio"', html)
        self.assertEqual(html.count('class="ce-grid-choice__mark"'), 4)

    def test_grid_keeps_semantic_row_and_column_table(self):
        form = build_application_form(self.form_def.slug)()
        html = str(form["q_area_grid"])

        self.assertIn('class="ce-grid-question__table"', html)
        self.assertEqual(html.count('scope="col"'), 3)
        self.assertEqual(html.count('scope="row"'), 2)
        self.assertNotIn("ce-grid-choice__mobile-label", html)

    def test_required_grid_accepts_one_checkbox_anywhere_and_multiple_per_row(self):
        ApplicationForm = build_application_form(self.form_def.slug)
        empty = ApplicationForm({})
        self.assertFalse(empty.is_valid())
        self.assertIn("q_area_grid", empty.errors)

        one_selection = ApplicationForm({"q_area_grid__row_1": "high"})
        self.assertTrue(one_selection.is_valid(), one_selection.errors)

        multiple = ApplicationForm({
            "q_area_grid__row_0": ["low", "high"],
        })
        self.assertTrue(multiple.is_valid(), multiple.errors)
        answers = json.loads(multiple.cleaned_data["q_area_grid"])
        self.assertEqual(answers, [
            {"row": "Ventas", "value": "low", "label": "Bajo"},
            {"row": "Ventas", "value": "high", "label": "Alto"},
        ])

    def test_admin_requires_grid_rows_and_columns(self):
        form = QuestionAdminForm(
            data={
                "form": str(self.form_def.pk),
                "text": "Grid without configuration",
                "slug": "grid_without_configuration",
                "field_type": Question.MULTIPLE_CHOICE_GRID,
                "grid_rows": "",
                "answer_options": "",
                "required": "on",
                "active": "on",
                "position": "2",
                "show_if_conditions": "[]",
                "end_form_rules": "[]",
            },
            instance=Question(),
        )

        self.assertFalse(form.is_valid())
        self.assertIn("grid_rows", form.errors)
        self.assertIn("answer_options", form.errors)

    def test_form_description_is_a_question_free_intro_page(self):
        self.form_def.description = "Description shown only on page one."
        self.form_def.save(update_fields=["description"])
        first = Section.objects.create(form=self.form_def, title="First section", position=1)
        second = Section.objects.create(form=self.form_def, title="Second section", position=2)
        self.question.section = first
        self.question.save(update_fields=["section"])
        Question.objects.create(
            form=self.form_def,
            section=second,
            text="Second-page question",
            slug="second_page_question",
            field_type=Question.SHORT_TEXT,
            position=2,
        )

        response = self.client.get(reverse("apply_by_slug", args=[self.form_def.slug]))
        html = response.content.decode()
        first_panel = html.index('data-section-index="0"')
        description = html.index("Description shown only on page one.")
        second_panel = html.index('data-section-index="1"')
        first_question = html.index('name="q_area_grid__row_0"')

        self.assertLess(first_panel, description)
        self.assertLess(description, second_panel)
        self.assertLess(second_panel, first_question)
        self.assertEqual(html.count("Description shown only on page one."), 1)
        self.assertContains(response, "Antes de comenzar")


class SingleCombinedApplicationTests(TestCase):
    def setUp(self):
        self.group = FormGroup.objects.create(
            number=990,
            start_day=1,
            start_month="junio",
            end_month="junio",
            year=2026,
            use_combined_application=True,
        )
        self.a1 = FormDefinition.objects.create(
            slug="G990_E_A1",
            name="Combined application",
            group=self.group,
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
        )
        self.a2 = FormDefinition.objects.create(
            slug="G990_E_A2",
            name="Combined application details",
            group=self.group,
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
        )
        for position, slug in enumerate(
            ("full_name", "email", "meets_requirements", "available_period", "business_active"),
            start=1,
        ):
            Question.objects.create(
                form=self.a1,
                text=slug.replace("_", " ").title(),
                slug=slug,
                field_type=Question.BOOLEAN if position > 2 else Question.SHORT_TEXT,
                position=position,
            )
        self.a2_question = Question.objects.create(
            form=self.a2,
            text="Tell us about the business",
            slug="business_story",
            field_type=Question.LONG_TEXT,
            position=1,
        )

    def test_current_group_get_renders_a1_only_even_when_a2_exists(self):
        response = self.client.get(reverse("apply_by_slug", args=[self.a1.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="q_meets_requirements"')
        self.assertNotContains(response, 'name="q_business_story"')
        self.assertContains(response, "data-application-progress")
        self.assertEqual(response.content.count(b'type="submit"'), 1)

    @patch("applications.views.schedule_group_track_responses_sync")
    @patch("applications.views.autograde_and_email_emprendedora_a1")
    def test_localized_person_name_does_not_use_business_name_as_identity(
        self, mock_a1_grade, mock_sync
    ):
        localized_group = FormGroup.objects.create(
            number=989,
            start_day=1,
            start_month="junio",
            end_month="junio",
            year=2026,
        )
        localized_form = FormDefinition.objects.create(
            slug="G989_E_A1",
            name="Localized identity application",
            group=localized_group,
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
        )
        for position, (slug, text) in enumerate(
            (
                ("nombre_de_tu_emprendimiento", "Nombre de tu emprendimiento"),
                ("nombre_completo", "Nombre completo"),
                ("correo_electronico", "Correo electrónico"),
            ),
            start=1,
        ):
            Question.objects.create(
                form=localized_form,
                text=text,
                slug=slug,
                field_type=Question.SHORT_TEXT,
                position=position,
            )

        response = self.client.post(
            reverse("apply_by_slug", args=[localized_form.slug]),
            {
                "q_nombre_de_tu_emprendimiento": "Empresa Ejemplo",
                "q_nombre_completo": "Persona Correcta",
                "q_correo_electronico": "persona@example.com",
            },
        )

        self.assertEqual(response.status_code, 302)
        application = Application.objects.get(form=localized_form)
        self.assertEqual(application.name, "Persona Correcta")
        self.assertEqual(application.email, "persona@example.com")
        mock_a1_grade.assert_called_once()
        mock_sync.assert_called_with(localized_group.number, "E")

    @patch("applications.views.schedule_group_track_responses_sync")
    @patch("applications.views._send_a2_submission_email")
    @patch("applications.views.autograde_and_email_emprendedora_a1")
    def test_current_group_post_creates_one_a1_application_without_a2_answers(
        self, mock_a1_grade, mock_a2_email, mock_sync
    ):
        response = self.client.post(
            reverse("apply_by_slug", args=[self.a1.slug]),
            {
                "q_full_name": "One Applicant",
                "q_email": "one@example.com",
                "q_meets_requirements": "yes",
                "q_available_period": "yes",
                "q_business_active": "yes",
                "q_business_story": "A running business",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Application.objects.count(), 1)
        app = Application.objects.get()
        self.assertEqual(app.form, self.a1)
        self.assertFalse(app.invited_to_second_stage)
        self.assertEqual(app.answers.count(), 5)
        self.assertFalse(app.answers.filter(question=self.a2_question).exists())
        mock_a1_grade.assert_called_once()
        mock_a2_email.assert_not_called()
        mock_sync.assert_called_with(self.group.number, "E")


class TerminalAnswerRuleTests(TestCase):
    def test_matching_answer_ends_form_shows_message_and_sends_plain_email(self):
        form_def = FormDefinition.objects.create(
            slug="terminal_rule_test",
            name="Terminal rule test",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
        )
        Question.objects.create(
            form=form_def,
            text="Name",
            slug="full_name",
            field_type=Question.SHORT_TEXT,
            position=1,
        )
        Question.objects.create(
            form=form_def,
            text="Email",
            slug="email",
            field_type=Question.SHORT_TEXT,
            position=2,
        )
        gate = Question.objects.create(
            form=form_def,
            text="Do you meet the requirements?",
            slug="requirements",
            field_type=Question.CHOICE,
            position=3,
            end_form_rules=[{
                "value": "no",
                "email_name": "Requirements rejection",
                "page_title": "Application ended",
                "page_message": "You do not currently meet the requirements.",
            }],
        )
        Choice.objects.create(question=gate, value="yes", label="Yes", position=1)
        Choice.objects.create(question=gate, value="no", label="No", position=2)
        later = Question.objects.create(
            form=form_def,
            text="Required later question",
            slug="later_required",
            field_type=Question.LONG_TEXT,
            position=4,
            required=True,
        )
        StoredEmailTemplate.objects.create(
            form=form_def,
            name="Requirements rejection",
            subject="Update for {{ name }}",
            body="Hello {{ name }},\n\nYou do not meet the requirements.",
        )

        response = self.client.post(
            reverse("apply_by_slug", args=[form_def.slug]),
            {
                "q_full_name": "Applicant One",
                "q_email": "applicant@example.com",
                "q_requirements": "no",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Application ended")
        self.assertContains(response, "You do not currently meet the requirements.")
        app = Application.objects.get(form=form_def)
        self.assertFalse(app.approved_for_grading)
        self.assertEqual(app.answers.get(question=later).value, "")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Update for Applicant One")
        self.assertEqual(mail.outbox[0].content_subtype, "plain")

    def test_normal_completion_uses_default_approval_page_and_email(self):
        form_def = FormDefinition.objects.create(
            slug="default_approval_test",
            name="Default approval test",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
            thanks_approved_title="Approved for consideration",
            thanks_approved_message="We received your application.\nWe will review it shortly.",
            approval_email_name="Application received",
        )
        Question.objects.create(
            form=form_def,
            text="Name",
            slug="full_name",
            field_type=Question.SHORT_TEXT,
            position=1,
        )
        Question.objects.create(
            form=form_def,
            text="Email",
            slug="email",
            field_type=Question.SHORT_TEXT,
            position=2,
        )
        StoredEmailTemplate.objects.create(
            form=form_def,
            name="Application received",
            subject="Application received for {{ name }}",
            body=(
                '<div data-ce-rich-text="1"><div style="line-height: 1.5">'
                '<strong>Hello {{ name }}</strong><br>Your application is under consideration.'
                '</div></div>'
            ),
        )

        response = self.client.post(
            reverse("apply_by_slug", args=[form_def.slug]),
            {"q_full_name": "Applicant Two", "q_email": "two@example.com"},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Approved for consideration")
        self.assertContains(response, "We received your application.")
        self.assertTrue(Application.objects.get(form=form_def).approved_for_grading)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Application received for Applicant Two")
        self.assertIn("Hello Applicant Two", mail.outbox[0].body)
        self.assertEqual(len(mail.outbox[0].alternatives), 1)
        self.assertIn("<strong>Hello Applicant Two</strong>", mail.outbox[0].alternatives[0].content)

    def test_a1_success_sends_nothing_when_approval_email_is_disabled(self):
        form_def = FormDefinition.objects.create(
            slug="G991_E_A1",
            name="Configured entrepreneur application",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
            approval_email_name="",
        )
        Question.objects.create(
            form=form_def,
            text="Name",
            slug="full_name",
            field_type=Question.SHORT_TEXT,
            position=1,
        )
        Question.objects.create(
            form=form_def,
            text="Email",
            slug="email",
            field_type=Question.SHORT_TEXT,
            position=2,
        )
        gate = Question.objects.create(
            form=form_def,
            text="Do you meet the requirements?",
            slug="meets_requirements",
            field_type=Question.CHOICE,
            position=3,
            end_form_rules=[{
                "value": "no",
                "email_name": "Rechazo E",
                "page_title": "Not eligible",
                "page_message": "The application ended.",
            }],
        )
        Choice.objects.create(question=gate, value="yes", label="Yes", position=1)
        Choice.objects.create(question=gate, value="no", label="No", position=2)
        StoredEmailTemplate.objects.create(
            form=form_def,
            name="Rechazo E",
            subject="Not eligible",
            body="Not eligible",
        )

        response = self.client.post(
            reverse("apply_by_slug", args=[form_def.slug]),
            {
                "q_full_name": "Successful Applicant",
                "q_email": "success@example.com",
                "q_meets_requirements": "yes",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_a1_rejection_rule_uses_form_default_rejection_email(self):
        form_def = FormDefinition.objects.create(
            slug="G992_E_A1",
            name="Configured entrepreneur rejection",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
            approval_email_name="",
            rejection_email_name="Rechazo E",
        )
        Question.objects.create(
            form=form_def,
            text="Name",
            slug="full_name",
            field_type=Question.SHORT_TEXT,
            position=1,
        )
        Question.objects.create(
            form=form_def,
            text="Email",
            slug="email",
            field_type=Question.SHORT_TEXT,
            position=2,
        )
        gate = Question.objects.create(
            form=form_def,
            text="Do you meet the requirements?",
            slug="meets_requirements",
            field_type=Question.CHOICE,
            position=3,
            end_form_rules=[{
                "value": "no",
                "email_name": "",
                "page_title": "Not eligible",
                "page_message": "The application ended.",
            }],
        )
        Choice.objects.create(question=gate, value="yes", label="Yes", position=1)
        Choice.objects.create(question=gate, value="no", label="No", position=2)
        StoredEmailTemplate.objects.create(
            form=form_def,
            name="Rechazo E",
            subject="Not eligible",
            body="Not eligible",
        )

        response = self.client.post(
            reverse("apply_by_slug", args=[form_def.slug]),
            {
                "q_full_name": "Rejected Applicant",
                "q_email": "rejected@example.com",
                "q_meets_requirements": "no",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Not eligible")
        self.assertFalse(Application.objects.get(form=form_def).approved_for_grading)
        self.assertEqual([message.subject for message in mail.outbox], ["Not eligible"])

    def test_terminal_completion_does_not_send_default_approval_email(self):
        form_def = FormDefinition.objects.create(
            slug="terminal_overrides_approval",
            name="Terminal overrides approval",
            is_public=True,
            accepting_responses=True,
            manual_open_override=True,
            thanks_approved_message="Approved message",
            thanks_rejected_title="Shared rejection",
            thanks_rejected_message="This shared page is used for every rejection rule.",
            approval_email_name="Approval",
        )
        Question.objects.create(
            form=form_def,
            text="Name",
            slug="full_name",
            field_type=Question.SHORT_TEXT,
            position=1,
        )
        Question.objects.create(
            form=form_def,
            text="Email",
            slug="email",
            field_type=Question.SHORT_TEXT,
            position=2,
        )
        gate = Question.objects.create(
            form=form_def,
            text="Eligible?",
            slug="eligible",
            field_type=Question.CHOICE,
            position=3,
            end_form_rules=[{
                "value": "no",
                "email_name": "Rejection",
                "page_title": "Not eligible",
                "page_message": "The application ended.",
            }],
        )
        Choice.objects.create(question=gate, value="no", label="No", position=1)
        StoredEmailTemplate.objects.create(
            form=form_def, name="Approval", subject="Approved", body="Approved"
        )
        StoredEmailTemplate.objects.create(
            form=form_def, name="Rejection", subject="Not eligible", body="Not eligible"
        )

        response = self.client.post(
            reverse("apply_by_slug", args=[form_def.slug]),
            {
                "q_full_name": "Applicant Three",
                "q_email": "three@example.com",
                "q_eligible": "no",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Shared rejection")
        self.assertContains(response, "This shared page is used for every rejection rule.")
        self.assertNotContains(response, "The application ended.")
        self.assertNotContains(response, "Approved message")
        self.assertEqual([message.subject for message in mail.outbox], ["Not eligible"])


class CurrentEmprendedoraApplicationSchemaTests(TestCase):
    def test_command_updates_masters_and_empty_groups_but_preserves_history(self):
        master_a1 = FormDefinition.objects.create(slug="E_A1", name="Old A1", is_master=True)
        master_a2 = FormDefinition.objects.create(slug="E_A2", name="Old A2", is_master=True)
        empty_group = FormGroup.objects.create(
            number=991, start_day=3, start_month="julio", end_month="octubre", year=2026
        )
        empty_a1 = FormDefinition.objects.create(slug="G991_E_A1", name="Old", group=empty_group)
        empty_a2 = FormDefinition.objects.create(slug="G991_E_A2", name="Old", group=empty_group)
        historical_group = FormGroup.objects.create(
            number=992, start_day=1, start_month="enero", end_month="abril", year=2025
        )
        historical_a1 = FormDefinition.objects.create(slug="G992_E_A1", name="Historical", group=historical_group)
        FormDefinition.objects.create(slug="G992_E_A2", name="Historical", group=historical_group)
        sentinel = Question.objects.create(
            form=historical_a1,
            text="Historical question",
            slug="historical_question",
            field_type=Question.SHORT_TEXT,
        )
        Application.objects.create(form=historical_a1, name="Past", email="past@example.com")

        call_command("apply_emprendedora_application", stdout=StringIO())

        master_a1.refresh_from_db()
        self.assertEqual(master_a1.name, "Aplicación para emprendedoras")
        self.assertEqual(master_a1.sections.count() + master_a2.sections.count(), 7)
        self.assertTrue(master_a1.questions.get(slug="cedula").confirm_value)
        self.assertTrue(master_a1.questions.get(slug="email").confirm_value)
        self.assertTrue(master_a1.questions.get(slug="whatsapp").confirm_value)
        self.assertEqual(empty_a1.sections.count() + empty_a2.sections.count(), 7)
        empty_a1.refresh_from_db()
        self.assertIn("julio", empty_a1.description)
        self.assertTrue(Question.objects.filter(pk=sentinel.pk).exists())

    def test_docx_mentor_schema_uses_conditional_business_questions(self):
        m1 = FormDefinition.objects.create(slug="M_A1", name="Old M1", is_master=True)
        m2 = FormDefinition.objects.create(slug="M_A2", name="Old M2", is_master=True)

        apply_mentora_schema(m1, m2)

        self.assertEqual(m1.sections.count() + m2.sections.count(), 7)
        requirements = m1.questions.get(slug="meets_requirements")
        self.assertIn("mínimo de 2 horas", requirements.help_text)
        self.assertNotIn("reunión de lanzamiento", requirements.help_text)
        self.assertTrue(all(section.show_if_logic == "AND" for section in m2.sections.all()))
        self.assertTrue(all(len(section.show_if_conditions) == 2 for section in m2.sections.all()))
        controller = m2.questions.get(slug="owned_business")
        for slug in ("business_name", "industry", "business_description", "business_age", "has_employees"):
            question = m2.questions.get(slug=slug)
            self.assertEqual(question.show_if_question, controller)
            self.assertEqual(question.show_if_value, "yes")
        self.assertEqual(
            m2.questions.get(slug="professional_expertise").text,
            "¿Cuál es tu área de experiencia profesional más relevante para la mentoría de mujeres microempresarias? (Ej. Marketing, Finanzas, etc.)",
        )

    def test_docx_emprendedora_schema_keeps_exact_commented_questions(self):
        e1 = FormDefinition.objects.create(slug="E_A1", name="Old E1", is_master=True)
        e2 = FormDefinition.objects.create(slug="E_A2", name="Old E2", is_master=True)

        from applications.emprendedora_application_schema import apply_emprendedora_schema
        apply_emprendedora_schema(e1, e2)

        requirements = e1.questions.get(slug="meets_requirements")
        requirements_section = e1.sections.get(title="Confirmación de cumplimiento de requisitos")
        self.assertIn(
            "Estoy disponible el lunes #(day) de #(month) del #(year) para asistir a la reunión de lanzamiento",
            requirements_section.description,
        )
        self.assertIn("Hablo espanol.", requirements_section.description)
        self.assertEqual(requirements.help_text, "")
        self.assertTrue(all(len(section.show_if_conditions) == 2 for section in e2.sections.all()))
        self.assertFalse(e1.questions.filter(slug="business_active").exists())
        self.assertTrue(emprendedora_a1_passes({
            "meets_requirements": "yes",
            "available_period": "yes",
        }))
        self.assertTrue(e2.questions.filter(text="¿Tienes empleados?").exists())
        self.assertEqual(
            e2.questions.get(slug="community_contribution").text,
            "¿Qué crees que aportarás de manera única a la comunidad de emprendedoras si eres aceptada?",
        )


class GroupFormNamingTests(TestCase):
    def setUp(self):
        self.master_e_a1 = FormDefinition.objects.create(
            slug="E_A1",
            name="Aplicacion Emprendedora 1",
            is_master=True,
            is_public=True,
            accepting_responses=True,
        )
        self.master_m_a1 = FormDefinition.objects.create(
            slug="M_A1",
            name="Aplicacion Mentora 1",
            is_master=True,
            is_public=True,
            accepting_responses=True,
        )

    @patch("applications.admin_views.sync_group_track_responses_csv")
    @patch("applications.admin_views.ensure_group_drive_tree")
    def test_create_group_clones_only_current_single_app_masters(
        self,
        mock_drive,
        mock_response_sync,
    ):
        FormDefinition.objects.create(slug="E_A2", name="Retired E A2", is_master=True)
        FormDefinition.objects.create(slug="M_A2", name="Retired M A2", is_master=True)
        user = get_user_model().objects.create_superuser(
            email="create-group@example.com",
            password="test-password",
        )
        self.client.force_login(user)
        mock_drive.return_value = SimpleNamespace(
            status="created",
            folder_name="G1 Mentorias - Junio a Agosto",
            detail="created",
        )
        mock_response_sync.return_value = SimpleNamespace(
            status="updated",
            detail="sheet synced",
        )

        response = self.client.post(
            reverse("admin_create_group"),
            {
                "group_name": "June Group",
                "start_day": "1",
                "start_month": "junio",
                "end_month": "agosto",
                "year": "2026",
                "end_year": "2027",
            },
        )

        self.assertEqual(response.status_code, 302)
        group = FormGroup.objects.get(custom_name="June Group")
        self.assertEqual(group.year, 2026)
        self.assertEqual(group.end_year, 2027)
        slugs = set(FormDefinition.objects.filter(group=group).values_list("slug", flat=True))
        self.assertEqual(slugs, {"june_group_E_A1", "june_group_M_A1"})
        mock_drive.assert_called_once_with(
            group_num=group.number,
            start_month="junio",
            end_month="agosto",
            year=2026,
        )
        self.assertEqual(
            [call.args for call in mock_response_sync.call_args_list],
            [(group.number, "E"), (group.number, "M")],
        )

    @patch("applications.admin_views.ensure_group_drive_tree")
    def test_create_group_skips_drive_when_name_does_not_contain_group(self, mock_drive):
        user = get_user_model().objects.create_superuser(
            email="create-cohort@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse("admin_create_group"),
            {
                "group_name": "Cohorte Junio",
                "start_day": "1",
                "start_month": "junio",
                "end_month": "agosto",
                "year": "2026",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(FormGroup.objects.filter(custom_name="Cohorte Junio").exists())
        mock_drive.assert_not_called()

    def test_response_rows_include_custom_group_name_form_slugs(self):
        group = FormGroup.objects.create(
            number=812,
            start_day=1,
            start_month="junio",
            end_month="agosto",
            year=2026,
            custom_name="June Group",
            use_combined_application=True,
        )
        form = FormDefinition.objects.create(
            slug="june_group_M_A1",
            name="June Group Mentoras",
            group=group,
            is_master=False,
        )
        question = Question.objects.create(
            form=form,
            text="Experience",
            slug="experience",
            field_type=Question.LONG_TEXT,
            position=1,
        )
        application = Application.objects.create(
            form=form,
            name="Mentora Example",
            email="mentor@example.com",
        )
        Answer.objects.create(
            application=application,
            question=question,
            value="Ten years",
        )

        headers, rows = drive_sync._build_group_track_rows(group.number, "M")

        self.assertIn("experience", headers)
        self.assertEqual(len(rows), 1)
        self.assertIn("mentor@example.com", rows[0])
        self.assertIn("Ten years", rows[0])

    def test_clone_form_uses_custom_group_name_token_for_form_name(self):
        group = FormGroup.objects.create(
            number=811,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
            custom_name="April Group",
            use_combined_application=True,
        )

        self.master_m_a1.rejection_email_name = "Default rejection"
        self.master_m_a1.intro_page_title = "Antes de aplicar al grupo"
        self.master_m_a1.save(
            update_fields=["rejection_email_name", "intro_page_title"]
        )

        clone = _clone_form(self.master_m_a1, group)

        self.assertEqual(clone.slug, "april_group_M_A1")
        self.assertEqual(clone.name, "april_group_m_1")
        self.assertEqual(clone.rejection_email_name, "Default rejection")
        self.assertEqual(clone.intro_page_title, "Antes de aplicar al grupo")

    def test_clone_form_remaps_question_and_section_conditional_logic(self):
        group = FormGroup.objects.create(
            number=814,
            start_day=1,
            start_month="abril",
            end_month="julio",
            year=2026,
            custom_name="Conditional Group",
            use_combined_application=True,
        )
        first_section = Section.objects.create(
            form=self.master_m_a1,
            title="General",
            position=1,
        )
        conditional_section = Section.objects.create(
            form=self.master_m_a1,
            title="Business details",
            position=2,
            show_if_logic=Section.LOGIC_OR,
        )
        controller = Question.objects.create(
            form=self.master_m_a1,
            section=first_section,
            text="Do you own a business?",
            slug="owns_business",
            field_type=Question.BOOLEAN,
            position=1,
        )
        dependent = Question.objects.create(
            form=self.master_m_a1,
            section=conditional_section,
            text="Business name",
            slug="business_name",
            field_type=Question.SHORT_TEXT,
            position=2,
            show_if_question=controller,
            show_if_value="yes",
            show_if_conditions=[
                {"question_id": controller.id, "value": "yes"},
            ],
        )
        conditional_section.show_if_question = controller
        conditional_section.show_if_value = "yes"
        conditional_section.show_if_question_2 = dependent
        conditional_section.show_if_value_2 = "Acme"
        conditional_section.show_if_conditions = [
            {"question_id": controller.id, "value": "yes"},
            {"question_id": dependent.id, "value": "Acme"},
        ]
        conditional_section.save()

        clone = _clone_form(self.master_m_a1, group)

        cloned_controller = clone.questions.get(slug="owns_business")
        cloned_dependent = clone.questions.get(slug="business_name")
        cloned_section = clone.sections.get(title="Business details")
        self.assertNotEqual(cloned_controller.id, controller.id)
        self.assertEqual(
            cloned_dependent.show_if_question_id,
            cloned_controller.id,
        )
        self.assertEqual(cloned_dependent.show_if_value, "yes")
        self.assertEqual(
            cloned_dependent.show_if_conditions,
            [{"question_id": cloned_controller.id, "value": "yes"}],
        )
        self.assertEqual(cloned_section.show_if_logic, Section.LOGIC_OR)
        self.assertEqual(cloned_section.show_if_question_id, cloned_controller.id)
        self.assertEqual(cloned_section.show_if_question_2_id, cloned_dependent.id)
        self.assertEqual(
            cloned_section.show_if_conditions,
            [
                {"question_id": cloned_controller.id, "value": "yes"},
                {"question_id": cloned_dependent.id, "value": "Acme"},
            ],
        )

    def test_repair_migration_restores_logic_to_an_untouched_broken_clone(self):
        group = FormGroup.objects.create(
            number=815,
            start_day=1,
            start_month="abril",
            end_month="julio",
            year=2026,
            custom_name="Repair Group",
        )
        master_first = Section.objects.create(
            form=self.master_e_a1,
            title="General",
            position=1,
        )
        master_conditional = Section.objects.create(
            form=self.master_e_a1,
            title="Conditional",
            position=2,
        )
        master_controller = Question.objects.create(
            form=self.master_e_a1,
            section=master_first,
            text="Continue?",
            slug="continue_answer",
            field_type=Question.BOOLEAN,
            position=1,
        )
        master_dependent = Question.objects.create(
            form=self.master_e_a1,
            section=master_conditional,
            text="More information",
            slug="more_information",
            field_type=Question.LONG_TEXT,
            position=2,
            show_if_question=master_controller,
            show_if_value="yes",
            show_if_conditions=[
                {"question_id": master_controller.id, "value": "yes"},
            ],
        )
        master_conditional.show_if_question = master_controller
        master_conditional.show_if_value = "yes"
        master_conditional.show_if_conditions = [
            {"question_id": master_controller.id, "value": "yes"},
        ]
        master_conditional.save()

        broken_clone = FormDefinition.objects.create(
            slug="repair_group_E_A1",
            name="Repair Group E",
            group=group,
            is_master=False,
        )
        clone_first = Section.objects.create(
            form=broken_clone,
            title="General",
            position=1,
        )
        clone_conditional = Section.objects.create(
            form=broken_clone,
            title="Conditional",
            position=2,
        )
        clone_controller = Question.objects.create(
            form=broken_clone,
            section=clone_first,
            text=master_controller.text,
            slug=master_controller.slug,
            field_type=master_controller.field_type,
            position=1,
        )
        clone_dependent = Question.objects.create(
            form=broken_clone,
            section=clone_conditional,
            text=master_dependent.text,
            slug=master_dependent.slug,
            field_type=master_dependent.field_type,
            position=2,
        )

        migration = importlib.import_module(
            "applications.migrations.0062_repair_cloned_conditional_logic"
        )
        migration.repair_missing_clone_conditions(django_apps, None)

        clone_dependent.refresh_from_db()
        clone_conditional.refresh_from_db()
        self.assertEqual(clone_dependent.show_if_question_id, clone_controller.id)
        self.assertEqual(
            clone_dependent.show_if_conditions,
            [{"question_id": clone_controller.id, "value": "yes"}],
        )
        self.assertEqual(clone_conditional.show_if_question_id, clone_controller.id)
        self.assertEqual(
            clone_conditional.show_if_conditions,
            [{"question_id": clone_controller.id, "value": "yes"}],
        )

    def test_sync_group_form_names_updates_existing_group_forms_after_rename(self):
        group = FormGroup.objects.create(
            number=812,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
            custom_name="",
            use_combined_application=True,
        )
        clone_e = _clone_form(self.master_e_a1, group)
        clone_m = _clone_form(self.master_m_a1, group)

        self.assertEqual(clone_e.name, "Grupo 812 — Aplicacion Emprendedora 1")
        self.assertEqual(clone_m.name, "Grupo 812 — Aplicacion Mentora 1")

        group.custom_name = "April Group"
        group.save(update_fields=["custom_name"])
        _sync_group_form_names(group)

        clone_e.refresh_from_db()
        clone_m.refresh_from_db()
        self.assertEqual(clone_e.name, "april_group_e_1")
        self.assertEqual(clone_m.name, "april_group_m_1")

    def test_combined_group_exposes_one_application_per_track(self):
        group = FormGroup.objects.create(
            number=813,
            start_day=1,
            start_month="abril",
            end_month="julio",
            year=2026,
            use_combined_application=True,
        )
        forms = [
            FormDefinition.objects.create(
                slug=f"G813_{suffix}", name=suffix, group=group
            )
            for suffix in ("E_A1", "E_A2", "M_A1", "M_A2")
        ]

        entries = _combined_application_entries(forms)

        self.assertEqual(len(entries), 2)
        self.assertEqual(
            [entry.combined_display_name for entry in entries],
            ["Aplicación para emprendedoras", "Aplicación para mentoras"],
        )
        self.assertIsNone(entries[0].companion_form)
        self.assertIsNone(entries[1].companion_form)


class ApplicationFormRenderTests(TestCase):
    def test_question_wrapper_carries_multi_show_if_conditions(self):
        form_def = FormDefinition.objects.create(
            slug="test_render_form",
            name="Test Render Form",
            is_public=True,
            accepting_responses=True,
        )
        controller_1 = Question.objects.create(
            form=form_def,
            text="Controller 1",
            slug="controller_1",
            field_type=Question.BOOLEAN,
            required=False,
            position=1,
            active=True,
        )
        controller_2 = Question.objects.create(
            form=form_def,
            text="Controller 2",
            slug="controller_2",
            field_type=Question.BOOLEAN,
            required=False,
            position=2,
            active=True,
        )
        Question.objects.create(
            form=form_def,
            text="Dependent",
            slug="dependent",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=3,
            active=True,
            show_if_question=controller_1,
            show_if_value="yes",
            show_if_conditions=[
                {"question_id": controller_1.id, "value": "yes"},
                {"question_id": controller_2.id, "value": "yes"},
            ],
        )

        response = self.client.get(
            reverse("apply_by_slug", kwargs={"form_slug": form_def.slug}),
            HTTP_HOST="localhost",
        )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertRegex(
            html,
            re.compile(
                r'class="form-question"[^>]*data-show-if-question="q_controller_1"[^>]*data-show-if-conditions=',
                re.DOTALL,
            ),
        )

    def test_default_section_renders_form_description_intro(self):
        form_def = FormDefinition.objects.create(
            slug="test_default_section_intro",
            name="Test Default Section Intro",
            description="Descripción visible para sección por defecto.",
            is_public=True,
            accepting_responses=True,
        )
        explicit_section = Section.objects.create(
            form=form_def,
            title="Sección explícita",
            description="Intro explícita",
            position=1,
        )

        Question.objects.create(
            form=form_def,
            text="Pregunta en sección explícita",
            slug="q_in_section",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=1,
            active=True,
            section=explicit_section,
        )
        Question.objects.create(
            form=form_def,
            text="Pregunta sin sección",
            slug="q_unassigned",
            field_type=Question.SHORT_TEXT,
            required=False,
            position=2,
            active=True,
            section=None,
        )

        response = self.client.get(
            reverse("apply_by_slug", kwargs={"form_slug": form_def.slug}),
            HTTP_HOST="localhost",
        )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn("Descripción visible para sección por defecto.", html)


class ConfirmValueNormalizationTests(TestCase):
    def test_confirm_email_accepts_case_and_spacing_differences(self):
        form_def = FormDefinition.objects.create(
            slug="test_confirm_email",
            name="Test Confirm Email",
            is_public=True,
            accepting_responses=True,
        )
        Question.objects.create(
            form=form_def,
            text="Correo",
            slug="correo",
            field_type=Question.SHORT_TEXT,
            required=True,
            confirm_value=True,
            position=1,
            active=True,
        )

        FormCls = build_application_form(form_def.slug)
        form = FormCls(
            data={
                "q_correo": "  Ana.Example@Gmail.com ",
                "q_correo__confirm": "ana.example@gmail.com",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_confirm_phone_accepts_punctuation_differences(self):
        form_def = FormDefinition.objects.create(
            slug="test_confirm_phone",
            name="Test Confirm Phone",
            is_public=True,
            accepting_responses=True,
        )
        Question.objects.create(
            form=form_def,
            text="WhatsApp",
            slug="whatsapp",
            field_type=Question.SHORT_TEXT,
            required=True,
            confirm_value=True,
            position=1,
            active=True,
        )

        FormCls = build_application_form(form_def.slug)
        form = FormCls(
            data={
                "q_whatsapp": "+57 311-234-5678",
                "q_whatsapp__confirm": "+57 (311) 234 5678",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)


class ThanksOverrideTests(TestCase):
    def test_custom_rejected_message_renders_placeholders(self):
        form_def = FormDefinition.objects.create(
            slug="G8_E_A1",
            name="Aplicación Emprendedoras A1",
            is_public=True,
            accepting_responses=True,
            thanks_rejected_title="Resultado para {{ group_label }}",
            thanks_rejected_message=(
                "No quedaste en {{ group_label }} de {{ track_label }}.\n"
                "Formulario: {{ form_name }}."
            ),
        )

        payload = _thanks_override_payload(
            form_def=form_def,
            kind="a1",
            approved=False,
            disqualified=False,
            group_num="8",
            track="emprendedoras",
        )

        self.assertEqual(payload.get("custom_message_title"), "Resultado para Grupo 8")
        self.assertIn("Grupo 8 de emprendedoras", payload.get("custom_message_body", ""))
        self.assertIn("Aplicación Emprendedoras A1", payload.get("custom_message_body", ""))
        self.assertEqual(payload.get("custom_message_variant"), "intro")

    def test_custom_message_title_stays_blank_when_not_provided(self):
        form_def = FormDefinition.objects.create(
            slug="G8_M_A1",
            name="Aplicación Mentoras A1",
            is_public=True,
            accepting_responses=True,
            thanks_approved_title="",
            thanks_approved_message="Mensaje aprobado",
        )

        payload = _thanks_override_payload(
            form_def=form_def,
            kind="a1",
            approved=True,
            disqualified=False,
            group_num="8",
            track="mentoras",
        )

        self.assertEqual(payload.get("custom_message_title"), "")
        self.assertEqual(payload.get("custom_message_variant"), "alert")


class EmailTemplateTests(TestCase):
    def test_email_template_replaces_group_deadline_and_link_placeholders(self):
        group = FormGroup.objects.create(
            number=8,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
            a2_deadline=date(2026, 5, 20),
        )
        form_def = FormDefinition.objects.create(
            slug="G8_E_A1",
            name="Aplicación Emprendedoras A1",
            group=group,
            email_a1_approved_subject="Paso 2 - {{ group_label }}",
            email_a1_approved_body="Link: {{ a2_link }} | Fecha: {{ deadline_text }}",
        )
        replacements = build_form_email_context(
            form_def=form_def,
            role_word="emprendedora",
            a2_link="https://apply.clubemprendo.org/apply/emprendedora/abc/",
            deadline=group.a2_deadline,
        )

        subject = resolve_form_email_template(
            form_def=form_def,
            field_name="email_a1_approved_subject",
            default_text="Default subject",
            replacements=replacements,
            is_subject=True,
        )
        body = resolve_form_email_template(
            form_def=form_def,
            field_name="email_a1_approved_body",
            default_text="Default body",
            replacements=replacements,
        )

        self.assertEqual(subject, "Paso 2 - Grupo 8")
        self.assertIn("https://apply.clubemprendo.org/apply/emprendedora/abc/", body)
        self.assertIn("20 de mayo de 2026", body)


class A1EmailBehaviorTests(TestCase):
    def test_emprendedora_a1_approved_does_not_send_email(self):
        form_def = FormDefinition.objects.create(
            slug="G8_E_A1",
            name="Aplicación Emprendedoras A1",
            is_public=True,
            accepting_responses=True,
        )
        app = Application.objects.create(
            form=form_def,
            name="Ana",
            email="ana@example.com",
        )
        q_reqs = Question.objects.create(
            form=form_def,
            text="Requisitos",
            slug="meets_requirements",
            field_type=Question.CHOICE,
            required=True,
            position=1,
            active=True,
        )
        q_avail = Question.objects.create(
            form=form_def,
            text="Disponibilidad",
            slug="available_period",
            field_type=Question.CHOICE,
            required=True,
            position=2,
            active=True,
        )
        q_business = Question.objects.create(
            form=form_def,
            text="Emprendimiento activo",
            slug="business_active",
            field_type=Question.CHOICE,
            required=True,
            position=3,
            active=True,
        )
        Answer.objects.create(application=app, question=q_reqs, value="yes")
        Answer.objects.create(application=app, question=q_avail, value="yes")
        Answer.objects.create(application=app, question=q_business, value="yes")

        with patch("applications.emprendedora_a1_autograde._send_html_email") as mocked_send:
            autograde_and_email_emprendedora_a1(None, app)

        app.refresh_from_db()
        self.assertTrue(app.invited_to_second_stage)
        self.assertIsNotNone(app.invite_token)
        mocked_send.assert_not_called()

    def test_mentora_a1_approved_does_not_send_email(self):
        form_def = FormDefinition.objects.create(
            slug="G8_M_A1",
            name="Aplicación Mentoras A1",
            is_public=True,
            accepting_responses=True,
        )
        app = Application.objects.create(
            form=form_def,
            name="Mara",
            email="mara@example.com",
        )
        q_reqs = Question.objects.create(
            form=form_def,
            text="Requisitos",
            slug="meets_requirements",
            field_type=Question.CHOICE,
            required=True,
            position=1,
            active=True,
        )
        q_avail = Question.objects.create(
            form=form_def,
            text="Disponibilidad",
            slug="available_period",
            field_type=Question.CHOICE,
            required=True,
            position=2,
            active=True,
        )
        Answer.objects.create(application=app, question=q_reqs, value="yes")
        Answer.objects.create(application=app, question=q_avail, value="yes")

        with patch("applications.views._send_html_email") as mocked_send:
            _mentor_a1_autograde_and_email(None, app)

        app.refresh_from_db()
        self.assertTrue(app.invited_to_second_stage)
        self.assertIsNotNone(app.invite_token)
        mocked_send.assert_not_called()

    def test_mentora_a1_individual_requirements_are_eligible(self):
        answers = {
            "req_basic_woman": "yes",
            "req_basic_latam": "yes",
            "req_basic_business_exp": "yes",
            "req_basic_punctual": "yes",
            "req_basic_internet_device": "yes",
            "req_basic_training": "yes",
            "req_basic_surveys": "yes",
            "req_avail_period": "yes",
            "req_avail_2hrs_week": "yes",
            "req_avail_kickoff": "yes",
        }

        self.assertTrue(_mentor_a1_is_eligible(answers))
        answers["req_avail_2hrs_week"] = "no"
        self.assertFalse(_mentor_a1_is_eligible(answers))

    def test_emprendedora_a1_individual_requirements_are_eligible(self):
        answers = {
            "req_basic_woman": "yes",
            "req_basic_latam": "yes",
            "req_basic_business_active": "yes",
            "req_basic_internet_device": "yes",
            "req_avail_period": "yes",
            "req_avail_3hrs_week": "yes",
        }

        self.assertTrue(emprendedora_a1_passes(answers))
        answers["req_basic_business_active"] = "no"
        self.assertFalse(emprendedora_a1_passes(answers))

    def test_a1_unknown_question_layout_does_not_send_false_rejection(self):
        answers = {"full_name": "Configuración nueva", "email": "test@example.com"}

        self.assertTrue(_mentor_a1_is_eligible(answers))
        self.assertTrue(emprendedora_a1_passes(answers))

    def test_schedule_a1_reminder_clears_existing_values(self):
        form_def = FormDefinition.objects.create(
            slug="G8_E_A1",
            name="Aplicación Emprendedoras A1",
            is_public=True,
            accepting_responses=True,
        )
        app = Application.objects.create(
            form=form_def,
            name="Reminder",
            email="reminder@example.com",
            invited_to_second_stage=True,
            second_stage_reminder_due_at=timezone.now(),
            second_stage_reminder_sent_at=timezone.now(),
        )

        _schedule_a1_to_a2_reminder(app)
        app.refresh_from_db()

        self.assertIsNone(app.second_stage_reminder_due_at)
        self.assertIsNone(app.second_stage_reminder_sent_at)


class A2ReminderRecipientSelectionTests(TestCase):
    def setUp(self):
        self.group = FormGroup.objects.create(
            number=820,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
            a2_deadline=date(2026, 5, 25),
        )
        self.form_a1_e = FormDefinition.objects.create(
            slug="G820_E_A1",
            name="G820 Emprendedoras A1",
            group=self.group,
            is_public=True,
            accepting_responses=True,
        )
        self.form_a2_e = FormDefinition.objects.create(
            slug="G820_E_A2",
            name="G820 Emprendedoras A2",
            group=self.group,
            is_public=False,
            accepting_responses=True,
        )
        self.q_reqs = Question.objects.create(
            form=self.form_a1_e,
            text="Requisitos",
            slug="meets_requirements",
            field_type=Question.CHOICE,
            required=True,
            position=1,
            active=True,
        )
        self.q_avail = Question.objects.create(
            form=self.form_a1_e,
            text="Disponibilidad",
            slug="available_period",
            field_type=Question.CHOICE,
            required=True,
            position=2,
            active=True,
        )
        self.q_business = Question.objects.create(
            form=self.form_a1_e,
            text="Emprendimiento activo",
            slug="business_active",
            field_type=Question.CHOICE,
            required=True,
            position=3,
            active=True,
        )
        self.q_a2 = Question.objects.create(
            form=self.form_a2_e,
            text="Motivación",
            slug="motivation",
            field_type=Question.SHORT_TEXT,
            required=True,
            position=1,
            active=True,
        )

    def _create_a1_submission(self, *, email: str, invited: bool, req: str, avail: str, business: str):
        app = Application.objects.create(
            form=self.form_a1_e,
            name="Applicant",
            email=email,
            invited_to_second_stage=invited,
        )
        Answer.objects.create(application=app, question=self.q_reqs, value=req)
        Answer.objects.create(application=app, question=self.q_avail, value=avail)
        Answer.objects.create(application=app, question=self.q_business, value=business)
        return app

    def test_reminder_targets_include_passed_a1_even_if_invite_flag_is_false(self):
        self._create_a1_submission(
            email="passed@example.com",
            invited=False,
            req="yes",
            avail="yes",
            business="yes",
        )

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], ["passed@example.com"])

    def test_reminder_keeps_email_if_any_a1_submission_is_eligible(self):
        self._create_a1_submission(
            email="latest-wins@example.com",
            invited=True,
            req="yes",
            avail="yes",
            business="yes",
        )
        self._create_a1_submission(
            email="latest-wins@example.com",
            invited=False,
            req="no",
            avail="yes",
            business="yes",
        )

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], ["latest-wins@example.com"])

    def test_placeholder_a2_row_without_answers_does_not_count_as_completed(self):
        self._create_a1_submission(
            email="needs-reminder@example.com",
            invited=True,
            req="yes",
            avail="yes",
            business="yes",
        )
        Application.objects.create(
            form=self.form_a2_e,
            name="Needs Reminder",
            email="needs-reminder@example.com",
        )

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], ["needs-reminder@example.com"])

    def test_a2_row_marked_as_submitted_counts_as_completed(self):
        a1_app = self._create_a1_submission(
            email="done@example.com",
            invited=True,
            req="yes",
            avail="yes",
            business="yes",
        )
        a1_app.name = "Done Person"
        a1_app.save(update_fields=["name"])
        a2_app = Application.objects.create(
            form=self.form_a2_e,
            name="Done Person",
            email="done@example.com",
            second_stage_reminder_sent_at=timezone.now(),
        )
        Answer.objects.create(application=a2_app, question=self.q_a2, value="Ya contesté")

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], [])

    def test_completed_a2_match_uses_name_when_available(self):
        a1_app = self._create_a1_submission(
            email="candidate@example.com",
            invited=True,
            req="yes",
            avail="yes",
            business="yes",
        )
        a1_app.name = "María Pérez"
        a1_app.save(update_fields=["name"])

        Application.objects.create(
            form=self.form_a2_e,
            name="Maria Perez",
            email="different@example.com",
            second_stage_reminder_sent_at=timezone.now(),
        )

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], [])

    def test_name_mismatch_does_not_mark_completed_even_if_email_matches(self):
        a1_app = self._create_a1_submission(
            email="shared@example.com",
            invited=True,
            req="yes",
            avail="yes",
            business="yes",
        )
        a1_app.name = "Ana Uno"
        a1_app.save(update_fields=["name"])

        Application.objects.create(
            form=self.form_a2_e,
            name="Otra Persona",
            email="shared@example.com",
            second_stage_reminder_sent_at=timezone.now(),
        )

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], ["shared@example.com"])

    def test_legacy_scored_a2_row_counts_as_completed(self):
        a1_app = self._create_a1_submission(
            email="legacy-complete@example.com",
            invited=True,
            req="yes",
            avail="yes",
            business="yes",
        )
        a1_app.name = "Legacy Person"
        a1_app.save(update_fields=["name"])
        a2_app = Application.objects.create(
            form=self.form_a2_e,
            name="Legacy Person",
            email="legacy-complete@example.com",
            overall_score=7.5,
            recommendation="CP",
        )
        Answer.objects.create(application=a2_app, question=self.q_a2, value="Completado")

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], [])

    def test_combined_group_ignores_a2_identity_matching_and_uses_a1_pending(self):
        self.group.use_combined_application = True
        self.group.save(update_fields=["use_combined_application"])

        a1_app = self._create_a1_submission(
            email="combined@example.com",
            invited=True,
            req="yes",
            avail="yes",
            business="yes",
        )
        a1_app.name = "Combined Person"
        a1_app.save(update_fields=["name"])

        Application.objects.create(
            form=self.form_a2_e,
            name="Combined Person",
            email="combined@example.com",
            second_stage_reminder_sent_at=timezone.now(),
        )

        payload, error = _build_second_stage_reminder_payload("G820_E_A2")

        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["targets"], ["combined@example.com"])


class ImpactDashboardMetricTests(TestCase):
    def setUp(self):
        cache.clear()
        self.group1 = FormGroup.objects.create(
            number=981,
            start_day=1,
            start_month="enero",
            end_month="marzo",
            year=2026,
        )
        self.group2 = FormGroup.objects.create(
            number=982,
            start_day=1,
            start_month="abril",
            end_month="junio",
            year=2026,
        )
        self.non_program_group = FormGroup.objects.create(
            number=984,
            start_day=1,
            start_month="julio",
            end_month="agosto",
            year=2025,
            custom_name="Pilot Cohort",
        )
        self.e_a1 = FormDefinition.objects.create(
            slug="G981_E_A1",
            name="G981 E A1",
            group=self.group1,
        )
        self.e_a2 = FormDefinition.objects.create(
            slug="G981_E_A2",
            name="G981 E A2",
            group=self.group1,
        )
        self.m_g1 = FormDefinition.objects.create(
            slug="G981_M_A1",
            name="G981 M A1",
            group=self.group1,
        )
        self.m_g2 = FormDefinition.objects.create(
            slug="G982_M_A1",
            name="G982 M A1",
            group=self.group2,
        )
        self.non_program_form = FormDefinition.objects.create(
            slug="G984_E_A1",
            name="G984 E A1",
            group=self.non_program_group,
        )

        Application.objects.create(form=self.e_a1, name="Founder", email="founder@example.com")
        Application.objects.create(form=self.e_a2, name="Founder Repeat", email="founder@example.com")
        Application.objects.create(form=self.e_a1, name="No Start", email="no-start@example.com")
        Application.objects.create(form=self.m_g1, name="Mentor", email="mentor@example.com")
        Application.objects.create(form=self.m_g1, name="Repeated Mentor", email="repeat@example.com")
        Application.objects.create(form=self.m_g2, name="Founder Mentor", email="founder@example.com")
        Application.objects.create(form=self.non_program_form, name="Pilot", email="pilot@example.com")

        GroupParticipantList.objects.create(
            group=self.group1,
            google_sheet_url="https://docs.google.com/spreadsheets/d/group981/edit",
            emprendedoras_sheet_rows=[
                ["", "G", 1, "Founder", "E1", "founder@example.com", "", "Colombia", "", True, True, True, True, True],
                ["", "NFA", 2, "No Start", "E2", "no-start@example.com", "", "Peru", "", False, False, False, False, False],
            ],
            mentoras_sheet_rows=[
                ["", "G", 1, "Mentor", "M1", "mentor@example.com", "", "Venezuela", "", True, True, True, True, True],
                ["", "A", 2, "Repeated Mentor", "M2", "repeat@example.com", "", "Colombia", "", True, True, True, True, False],
            ],
        )
        GroupParticipantList.objects.create(
            group=self.group2,
            google_sheet_url="https://docs.google.com/spreadsheets/d/group982/edit",
            mentoras_sheet_rows=[
                ["", "A", 1, "Founder Mentor", "M3", "founder@example.com", "", "Colombia", "", True, True, True, True, False],
                ["", "CP", 2, "Repeated Mentor", "M2", "repeat@example.com", "", "Peru", "", True, False, True, False, False],
            ],
        )
        GroupParticipantList.objects.create(
            group=self.non_program_group,
            google_sheet_url="https://docs.google.com/spreadsheets/d/group984/edit",
            emprendedoras_sheet_rows=[
                ["", "G", 1, "Pilot", "P1", "pilot@example.com", "", "Colombia", "", True, True, True, True, True],
            ],
        )

    def _participant_source_csv(self):
        return "\n".join(
            [
                "Grupo,Track,Estatus,Nombre,Id,Email,WhatsApp,Reside,Edad,Acta,Website,Capacitacion,Encuesta inicial,Encuesta final",
                "981,Emprendedoras,Graduada,Founder From Sheet,E1,founder@example.com,+57,Colombia,31,true,true,true,true,true",
                "981,Emprendedoras,No Firmo A,No Start From Sheet,E2,no-start@example.com,+51,Peru,29,false,false,false,false,false",
                "981,Mentoras,Graduada,Mentor From Sheet,M1,mentor@example.com,+58,Venezuela,35,true,true,true,true,true",
                "981,Mentoras,Activa,Repeated Mentor From Sheet,M2,repeat@example.com,+57,Colombia,36,true,true,true,true,false",
                "982,Mentoras,Activa,Founder Mentor From Sheet,M3,founder@example.com,+57,Colombia,37,true,true,true,true,false",
                "982,Mentoras,Cambio de pareja,Repeated Mentor G2 From Sheet,M2,repeat@example.com,+51,Peru,38,true,false,true,false,false",
            ]
        )

    @patch("applications.admin_dashboard_views._load_database_encuestas_grid")
    def test_impact_dataset_reuses_cached_drive_grid(self, mock_load_grid):
        mock_load_grid.return_value = (
            "Initial survey",
            ["Email", "Quality of life"],
            [["person@example.com", "8"]],
            "survey.csv",
            "drive-id",
        )

        first, _emails = admin_dashboard_views._build_impact_dataset(
            "emprendedoras",
            "Initial survey",
            "admin_database_encuestas_sheet",
        )
        second, _emails = admin_dashboard_views._build_impact_dataset(
            "emprendedoras",
            "Initial survey",
            "admin_database_encuestas_sheet",
        )

        self.assertEqual(first["responses_count"], 1)
        self.assertEqual(second["responses_count"], 1)
        mock_load_grid.assert_called_once_with("emprendedoras")

    @patch("applications.admin_dashboard_views._load_database_encuestas_grid")
    def test_impact_dataset_uses_stale_cache_when_drive_fails(self, mock_load_grid):
        mock_load_grid.return_value = (
            "Initial survey",
            ["Email"],
            [["person@example.com"]],
            "survey.csv",
            "drive-id",
        )
        admin_dashboard_views._build_impact_dataset(
            "emprendedoras",
            "Initial survey",
            "admin_database_encuestas_sheet",
        )
        cache.delete("admin:impact:grid:emprendedoras:v1")
        mock_load_grid.side_effect = RuntimeError("Drive timed out")

        dataset, _emails = admin_dashboard_views._build_impact_dataset(
            "emprendedoras",
            "Initial survey",
            "admin_database_encuestas_sheet",
        )

        self.assertTrue(dataset["stale"])
        self.assertEqual(dataset["responses_count"], 1)

    @patch("applications.admin_dashboard_views._load_database_encuestas_grid")
    def test_impact_dataset_survives_wiped_cache_with_saved_copy(self, mock_load_grid):
        from applications.models import ImpactSurveySnapshot

        mock_load_grid.return_value = (
            "Initial survey",
            ["Email"],
            [["person@example.com"], ["other@example.com"]],
            "survey.csv",
            "drive-id",
        )
        admin_dashboard_views._build_impact_dataset(
            "emprendedoras", "Initial survey", "admin_database_encuestas_sheet",
        )
        self.assertTrue(ImpactSurveySnapshot.objects.filter(kind="emprendedoras").exists())

        # A deploy wipes the file cache; the recent saved copy is used without Drive.
        cache.clear()
        mock_load_grid.side_effect = RuntimeError("The read operation timed out")
        dataset, _emails = admin_dashboard_views._build_impact_dataset(
            "emprendedoras", "Initial survey", "admin_database_encuestas_sheet",
        )
        self.assertEqual(mock_load_grid.call_count, 1)
        self.assertFalse(dataset["stale"])
        self.assertEqual(dataset["responses_count"], 2)

        # An older saved copy is shown right away (marked stale) while a background
        # refresh is started, so the page never waits on Drive.
        cache.clear()
        ImpactSurveySnapshot.objects.filter(kind="emprendedoras").update(
            fetched_at=timezone.now() - timedelta(days=2)
        )
        with patch.object(admin_dashboard_views, "_start_impact_background_refresh") as start_refresh:
            dataset, _emails = admin_dashboard_views._build_impact_dataset(
                "emprendedoras", "Initial survey", "admin_database_encuestas_sheet",
            )
        start_refresh.assert_called_once_with("emprendedoras")
        self.assertEqual(mock_load_grid.call_count, 1)
        self.assertTrue(dataset["stale"])
        self.assertEqual(dataset["responses_count"], 2)

    @patch("applications.admin_dashboard_views._load_database_encuestas_grid")
    def test_impact_background_refresh_runs_once_at_a_time(self, mock_load_grid):
        cache.set("admin:impact:grid:emprendedoras:refreshing", 1, timeout=60)
        with patch("applications.admin_dashboard_views.threading.Thread") as thread_cls:
            admin_dashboard_views._start_impact_background_refresh("emprendedoras")
        thread_cls.assert_not_called()
        cache.delete("admin:impact:grid:emprendedoras:refreshing")

    def test_participant_aggregates_exclude_stored_group_workbooks_without_google_link(self):
        unlinked_group = FormGroup.objects.create(
            number=985,
            custom_name="Group 985",
            start_day=1,
            start_month="enero",
            end_month="marzo",
            year=2026,
        )
        GroupParticipantList.objects.create(
            group=unlinked_group,
            mentoras_emails_text="unlinked@example.com",
            mentoras_sheet_rows=[
                ["", "A", 1, "Unlinked", "U1", "unlinked@example.com"]
            ],
        )

        records = admin_dashboard_views._participant_records()
        profile_email_keys = admin_profiles_views._participant_list_email_keys()

        # Unlinked lists without a completed historical import remain excluded.
        self.assertNotIn("unlinked@example.com", {row["email"] for row in records})
        self.assertNotIn(985, admin_dashboard_views._impact_allowed_group_numbers())
        self.assertNotIn("unlinked@example.com", profile_email_keys)
        self.assertIn("founder@example.com", profile_email_keys)

    def test_uploaded_historical_group_is_included_without_linked_sheet(self):
        historical_group = FormGroup.objects.create(
            number=986,
            custom_name="Cohorte histórica 986",
            start_day=1,
            start_month="noviembre",
            end_month="febrero",
            year=2024,
            end_year=2025,
        )
        historical_import = HistoricalGroupImport.objects.create(
            group_number=986,
            group_name="Cohorte histórica 986",
            start_day=1,
            start_month="noviembre",
            end_month="febrero",
            year=2024,
            end_year=2025,
            status=HistoricalGroupImport.STATUS_IMPORTED,
            group=historical_group,
        )
        row = [""] * 18
        row[1] = "Graduada"
        row[3] = "Historical Founder"
        row[4] = "H986"
        row[5] = "historical986@example.com"
        row[7] = "Colombia"
        historical_list = GroupParticipantList.objects.create(
            group=historical_group,
            emprendedoras_sheet_rows=[row],
        )
        HistoricalParticipant.objects.create(
            group=historical_group,
            source_import=historical_import,
            track="emprendedoras",
            name="Historical Founder",
            email="historical986@example.com",
            document_id="H986",
            status="Graduada",
            source_row_number=2,
        )

        def historical_records():
            return [
                record
                for record in admin_dashboard_views._participant_records()
                if record["email"] == "historical986@example.com"
            ]

        matching = historical_records()
        self.assertEqual(historical_list.google_sheet_url, "")
        self.assertIn(986, admin_dashboard_views._impact_allowed_group_numbers())

        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["source"], "historical_import")
        self.assertTrue(matching[0]["group_completed"])
        self.assertIn(986, {row["number"] for row in admin_dashboard_views._impact_group_options()})
        self.assertIn(2024, admin_dashboard_views._impact_year_options())

    @patch("applications.admin_dashboard_views._load_impact_survey_datasets", return_value=({}, {}))
    @patch("applications.admin_dashboard_views._final_completed_wellbeing_data", return_value=([], {}))
    def test_five_legacy_groups_feed_year_filters_totals_and_source_audit(self, *_mocks):
        for number, year in enumerate(range(2020, 2025), start=990):
            group = FormGroup.objects.create(number=number, year=year, start_day=1,
                start_month="enero", end_month="abril", end_year=year)
            HistoricalGroupImport.objects.create(group=group, group_number=number, year=year,
                end_year=year, start_month="enero", end_month="abril", status="imported")
            GroupParticipantList.objects.create(group=group,
                mentoras_sheet_rows=[["", "G", 1, "Legacy mentor", f"M{number}", f"m{number}@example.com"]],
                emprendedoras_sheet_rows=[["", "G", 1, "Legacy founder", f"E{number}", f"e{number}@example.com"]])
        records = admin_dashboard_views._participant_records()
        legacy = [row for row in records if row["source"] == "historical_import"]
        self.assertEqual(len(legacy), 10)
        self.assertTrue(set(range(2020, 2025)) <= set(admin_dashboard_views._impact_year_options()))
        self.assertTrue(set(range(990, 995)) <= admin_dashboard_views._impact_allowed_group_numbers())
        notes = admin_dashboard_views._impact_scope_notes(records, {})
        self.assertEqual(notes["historical_group_count"], 5)
        self.assertEqual(notes["historical_participations"], 10)
        self.assertEqual({row["year"] for row in notes["historical_rows"]}, set(range(2020, 2025)))
        summary = admin_dashboard_views._participant_summary(records)
        self.assertEqual(summary["overall"]["historical_participations"], 10)
        self.assertEqual(summary["overall"]["graduated"], 13)
        user = get_user_model().objects.create_superuser(email="history-impact@example.com", password="testpass")
        self.client.force_login(user)
        response = self.client.get(reverse("admin_impact_dashboard"), {"year": 2021, "track": "m"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Historical data included: 1 group")
        self.assertEqual(response.context["participant_summary"]["overall"]["rows"], 1)
        self.assertEqual(response.context["combined_group_summary"]["rows"][1]["cells"][0]["count"], 1)
        payload = admin_dashboard_views._build_group_impact_report_payload({991}, year=2021, track_filter="m")
        self.assertEqual(payload["scope_notes"]["historical_participations"], 1)
        self.assertEqual(payload["participant_summary"]["overall"]["graduated"], 1)
        # Preview imports are excluded; finished groups remain included even when archived.
        HistoricalGroupImport.objects.filter(group_number=990).update(status="preview")
        FormGroup.objects.filter(number=994).update(is_active=False)
        self.assertNotIn(2020, admin_dashboard_views._impact_year_options())
        self.assertIn(2024, admin_dashboard_views._impact_year_options())
        self.assertEqual(len([r for r in admin_dashboard_views._participant_records() if r["source"] == "historical_import"]), 8)

    def test_dashboard_participants_use_the_same_rows_and_acta_overlay_as_group_page(self):
        ParticipantEmailStatus.objects.update_or_create(
            email="no-start@example.com",
            defaults={"contract_signed": True},
        )
        participant_list = GroupParticipantList.objects.get(group=self.group1)
        duplicate_visible_row = list(participant_list.emprendedoras_sheet_rows[0])
        duplicate_visible_row[2] = 99
        id_only_visible_row = [""] * len(admin_profiles_views.EMPRENDEDORAS_HEADERS)
        id_only_visible_row[4] = "ONLY-ID"
        participant_list.emprendedoras_sheet_rows = [
            *participant_list.emprendedoras_sheet_rows,
            duplicate_visible_row,
            id_only_visible_row,
        ]
        participant_list.save(update_fields=["emprendedoras_sheet_rows", "updated_at"])
        page_configs = admin_profiles_views._participant_track_sheet_configs()
        expected = []
        for track_slug, track_key in (("mentoras", "m"), ("emprendedoras", "e")):
            rows, _repaired = admin_profiles_views._participant_track_rows_for_group(
                self.group1,
                participant_list,
                page_configs[track_slug],
            )
            expected.extend(
                (
                    track_key,
                    admin_dashboard_views._metric_email(row[5]),
                    admin_dashboard_views._metric_bool(row[9]),
                )
                for row in rows
            )

        actual = [
            (record["track"], record["email"], record["acta"])
            for record in admin_dashboard_views._participant_records()
            if record["group_number"] == self.group1.number
        ]

        self.assertCountEqual(actual, expected)
        self.assertEqual(len(actual), len(expected))
        self.assertIn(("e", "no-start@example.com", True), actual)

    def test_country_charts_merge_aliases_and_include_every_participant_country(self):
        country_group = FormGroup.objects.create(
            number=989,
            start_day=1,
            start_month="enero",
            end_month="marzo",
            year=2026,
        )
        country_values = [
            "Colombia",
            "colombia",
            "CO",
            "República Dominicana",
            "republica dominicana",
            "Argentina",
            "argentina",
            "Peru",
            "México",
            "Ecuador",
            "Chile",
            "Venezuela",
            "Panamá",
            "Costa Rica",
            "Estados unidos",
            "Bolivia",
        ]
        rows = []
        for index, country in enumerate(country_values, start=1):
            row = [""] * len(admin_profiles_views.MENTORAS_HEADERS)
            row[1] = "A"
            row[2] = index
            row[3] = f"Country {index}"
            row[5] = f"country-{index}@example.com"
            row[7] = country
            rows.append(row)
        GroupParticipantList.objects.create(
            group=country_group,
            google_sheet_url="https://docs.google.com/spreadsheets/d/country/edit",
            mentoras_sheet_rows=rows,
        )

        records = [
            record
            for record in admin_dashboard_views._participant_records()
            if record["group_number"] == country_group.number
        ]
        summary = admin_dashboard_views._participant_summary(records)
        country_rows = summary["tracks"]["m"]["country_rows"]
        country_counts = {row["country"]: row["count"] for row in country_rows}

        self.assertEqual(country_counts["Colombia"], 3)
        self.assertEqual(country_counts["República Dominicana"], 2)
        self.assertEqual(country_counts["Argentina"], 2)
        self.assertNotIn("colombia", country_counts)
        self.assertNotIn("CO", country_counts)
        self.assertEqual(len(country_rows), 12)
        self.assertEqual(sum(country_counts.values()), len(records))

        chart_rows = admin_dashboard_views._participant_country_chart_data(summary)["m"]
        donut = admin_dashboard_views._impact_dashboard_donut(chart_rows)
        self.assertEqual(len(chart_rows), 12)
        self.assertEqual(len(donut["legend"]), 12)
        self.assertEqual(donut["total"], str(len(records)))

    def test_dashboard_country_uses_visible_linked_sheet_headers_not_stale_positions(self):
        linked_group = FormGroup.objects.create(
            number=990,
            start_day=1,
            start_month="enero",
            end_month="marzo",
            year=2026,
        )
        stale_row = [""] * len(admin_profiles_views.MENTORAS_HEADERS)
        stale_row[1] = "A"
        stale_row[3] = "Stale participant"
        stale_row[5] = "stale@example.com"
        stale_row[7] = "119086585"
        GroupParticipantList.objects.create(
            group=linked_group,
            google_sheet_url="https://docs.google.com/spreadsheets/d/group990/edit",
            mentoras_sheet_rows=[stale_row],
            google_sheet_tabs=[
                {
                    "title": "G990 Mentoras",
                    "track": "mentoras",
                    "headers": [
                        "Certificacion",
                        "Email",
                        "Encuesta final",
                        "Recide",
                        "Id",
                        "Estatus",
                        "Acta",
                        "Capacitacion",
                        "Website",
                        "Encuesta inicial",
                        "Nombre",
                        "Nacionalidad",
                        "Edad",
                        "WhatsApp",
                        "#",
                    ],
                    "rows": [
                        [
                            True,
                            "visible@example.com",
                            True,
                            "República Dominicana",
                            "119086585",
                            "Graduada",
                            True,
                            True,
                            True,
                            True,
                            "Lissy Roman",
                            "República Dominicana",
                            "25_34",
                            "18094208072",
                            1,
                        ],
                        [
                            False,
                            "review@example.com",
                            False,
                            "123456789",
                            "ID2",
                            "Activa",
                            False,
                            False,
                            False,
                            False,
                            "Invalid country value",
                            "Colombia",
                            "25_34",
                            "",
                            2,
                        ],
                    ],
                }
            ],
        )

        records = [
            record
            for record in admin_dashboard_views._participant_records()
            if record["group_number"] == linked_group.number
        ]

        self.assertEqual(len(records), 2)
        records_by_email = {record["email"]: record for record in records}
        self.assertNotIn("stale@example.com", records_by_email)
        visible = records_by_email["visible@example.com"]
        self.assertEqual(visible["document_id"], "119086585")
        self.assertEqual(visible["status"], "G")
        self.assertTrue(visible["started"])
        self.assertTrue(visible["graduated"])
        self.assertEqual(visible["country"], "República Dominicana")
        self.assertTrue(visible["acta"])
        self.assertTrue(visible["website"])
        self.assertTrue(visible["capacitacion"])
        self.assertTrue(visible["certificacion"])
        self.assertTrue(visible["initial_survey"])
        self.assertTrue(visible["final_survey"])
        self.assertEqual(
            records_by_email["review@example.com"]["country"],
            "País por revisar",
        )

    def test_history_table_alone_does_not_create_dashboard_participant_rows(self):
        historical_group = FormGroup.objects.create(
            number=988,
            custom_name="Cohorte histórica 988",
            start_day=1,
            start_month="enero",
            end_month="marzo",
            year=2024,
        )
        historical_import = HistoricalGroupImport.objects.create(
            group_number=988,
            group_name="Cohorte histórica 988",
            start_day=1,
            start_month="enero",
            end_month="marzo",
            year=2024,
            end_year=2024,
            status=HistoricalGroupImport.STATUS_IMPORTED,
            group=historical_group,
        )
        HistoricalParticipant.objects.create(
            group=historical_group,
            source_import=historical_import,
            track="emprendedoras",
            name="History Only",
            email="history-only@example.com",
            source_row_number=2,
        )

        emails = {record["email"] for record in admin_dashboard_views._participant_records()}

        self.assertNotIn("history-only@example.com", emails)

    def test_group_completion_uses_end_month_not_archive_or_first_graduate(self):
        as_of = date(2026, 9, 13)
        cases = (
            (SimpleNamespace(is_active=True, end_month="agosto", end_year=2026, year=2026), True),
            (SimpleNamespace(is_active=True, end_month="septiembre", end_year=2026, year=2026), False),
            (SimpleNamespace(is_active=True, end_month="febrero", end_year=2027, year=2026), False),
            (SimpleNamespace(is_active=False, end_month="diciembre", end_year=2027, year=2027), False),
            (SimpleNamespace(is_active=True, end_month="unknown", end_year=2025, year=2025), False),
        )
        for group, expected in cases:
            with self.subTest(group=group, expected=expected):
                self.assertEqual(
                    admin_dashboard_views._impact_group_is_completed(group, as_of=as_of),
                    expected,
                )

    def test_returnees_use_group_start_dates_instead_of_group_numbers(self):
        def record(email, track, group_number, start_date, *, graduated=False):
            person_key = f"email:{email}"
            return {
                "email": email,
                "person_key": person_key,
                "participation_key": (group_number, track, person_key),
                "track": track,
                "group_number": group_number,
                "group_start_date": start_date,
                "graduated": graduated,
            }

        summary = admin_dashboard_views._alumni_mentor_summary(
            [
                record("later@example.com", "e", 990, date(2024, 3, 15), graduated=True),
                record("later@example.com", "m", 5, date(2025, 1, 1)),
                record("earlier@example.com", "m", 991, date(2023, 1, 1)),
                record("earlier@example.com", "e", 6, date(2025, 1, 1)),
                record("same@example.com", "e", 7, date(2025, 6, 1)),
                record("same@example.com", "m", 8, date(2025, 6, 1)),
            ]
        )

        self.assertEqual(summary["cross_role_overlap_count"], 3)
        self.assertEqual(summary["returnee_count"], 1)
        self.assertEqual(summary["returnee_preview"][0]["email"], "later@example.com")
        self.assertEqual(summary["graduated_e_returnee_count"], 1)

    def test_current_and_pre_certification_rows_keep_survey_column_meanings(self):
        group = FormGroup.objects.create(
            number=987,
            start_day=1,
            start_month="enero",
            end_month="febrero",
            year=2026,
        )
        current = [""] * 18
        current[1] = "A"
        current[3] = "Current"
        current[5] = "current-columns@example.com"
        current[12] = True
        current[13] = False
        current[14] = True
        legacy = [""] * 17
        legacy[1] = "A"
        legacy[3] = "Legacy"
        legacy[5] = "legacy-columns@example.com"
        legacy[12] = True
        legacy[13] = False
        GroupParticipantList.objects.create(
            group=group,
            google_sheet_url="https://docs.google.com/spreadsheets/d/columns/edit",
            emprendedoras_sheet_rows=[current, legacy],
        )

        records = {
            item["email"]: item
            for item in admin_dashboard_views._participant_records()
            if item["email"] in {
                "current-columns@example.com",
                "legacy-columns@example.com",
            }
        }

        self.assertTrue(records["current-columns@example.com"]["certificacion"])
        self.assertFalse(records["current-columns@example.com"]["initial_survey"])
        self.assertTrue(records["current-columns@example.com"]["final_survey"])
        self.assertFalse(records["legacy-columns@example.com"]["certificacion"])
        self.assertTrue(records["legacy-columns@example.com"]["initial_survey"])
        self.assertFalse(records["legacy-columns@example.com"]["final_survey"])

    def test_linked_statuses_drive_new_dropout_and_started_counts_without_info(self):
        group = FormGroup.objects.create(
            number=994, start_day=1, start_month="enero", end_month="marzo", year=2025,
        )
        statuses = admin_profiles_views.MENTORAS_STATUS_OPTIONS
        GroupParticipantList.objects.create(
            group=group, google_sheet_url="https://docs.google.com/spreadsheets/d/status-source/edit",
            mentoras_sheet_rows=[["", "Graduada", i, "Person", str(i), f"status{i}@example.com"]
                                 for i in range(len(statuses))],
            google_sheet_tabs=[{
                "title": "G994 M", "track": "mentoras", "sheet_id": 1,
                "headers": ["Info", "Estatus", "Email", "Nombre"],
                "rows": [["Graduada", status, f"status{i}@example.com", "Person"]
                         for i, status in enumerate(statuses)],
                "checkbox_columns": [], "email_index": 2,
            }],
        )
        records = [record for record in admin_dashboard_views._participant_records()
                   if record["group_number"] == 994]
        self.assertEqual(len(records), 7)  # Transfers remain excluded from this group's totals.
        self.assertEqual(sum(record["started"] for record in records), 5)
        self.assertEqual({record["status"] for record in records}, {"NFA", "NC", "A", "G", "NCP", "NCPP", "NCSR"})
        overall = admin_dashboard_views._participant_summary(records)["overall"]
        self.assertEqual(overall["graduation_started"], 5)
        self.assertEqual(overall["graduation_dropped_out"], 3)
        self.assertEqual(overall["graduation_rate"], 20.0)
        summary = admin_dashboard_views._impact_combined_group_summary(records, records)
        no_response = next(row for row in summary["rows"] if row["key"] == "drop_no_response")
        self.assertEqual(no_response["cells"], [{"count": 1, "pct": 20.0}])

    def test_participant_sheet_status_options_use_requested_default_labels(self):
        expected = [
            "No firmo acta", "No Capacitacion", "Activa", "Graduada",
            "NC - Personal", "NC - Programa", "NC - Sin Respuesta",
            "Siguiente Grupo", "Cambio de Grupo",
        ]

        self.assertEqual(admin_profiles_views.MENTORAS_STATUS_OPTIONS, expected)
        self.assertEqual(admin_profiles_views.EMPRENDEDORAS_STATUS_OPTIONS, expected)

    def test_status_codes_and_sheet_labels_drive_started_metric_semantics(self):
        status_group = FormGroup.objects.create(
            number=983,
            start_day=1,
            start_month="julio",
            end_month="septiembre",
            year=2025,
        )
        GroupParticipantList.objects.create(
            group=status_group,
            google_sheet_url="https://docs.google.com/spreadsheets/d/group983/edit",
            emprendedoras_sheet_rows=[
                ["", "NCP", 1, "Started by status", "E3", "started-status@example.com", "", "Colombia", "", False, False, False, False, False],
                ["", "NC", 2, "Not started by status", "E4", "not-started-status@example.com", "", "Colombia", "", True, True, True, False, False],
                ["", "Graduada", 3, "Graduated by status", "E5", "graduated-status@example.com", "", "Colombia", "", False, False, False, False, False],
                ["", "No Firmo A", 4, "No acta", "E6", "no-acta@example.com", "", "Colombia", "", True, True, True, False, False],
                ["", "Siguiente grupo", 5, "Next group", "E7", "next-group@example.com", "", "Colombia", "", False, False, False, False, False],
                ["", "Cambio de grupo", 6, "Changed group", "E8", "changed-group@example.com", "", "Colombia", "", False, False, False, False, False],
                ["", "No Continua PP", 7, "Personal dropout", "E9", "personal-dropout@example.com", "", "Colombia", "", False, False, False, False, False],
                ["", "Activa", 8, "Active", "E10", "active-status@example.com", "", "Colombia", "", False, False, False, False, False],
            ],
        )

        target_emails = {
            "started-status@example.com",
            "not-started-status@example.com",
            "graduated-status@example.com",
            "no-acta@example.com",
            "next-group@example.com",
            "changed-group@example.com",
            "personal-dropout@example.com",
            "active-status@example.com",
        }
        records_by_email = {
            record["email"]: record
            for record in admin_dashboard_views._participant_records()
            if record["email"] in target_emails
        }

        self.assertTrue(records_by_email["started-status@example.com"]["started"])
        self.assertFalse(records_by_email["not-started-status@example.com"]["started"])
        self.assertFalse(records_by_email["no-acta@example.com"]["started"])
        self.assertTrue(records_by_email["graduated-status@example.com"]["started"])
        self.assertTrue(records_by_email["graduated-status@example.com"]["graduated"])
        # Siguiente grupo / Cambio de grupo are not counted in the group at all.
        self.assertNotIn("next-group@example.com", records_by_email)
        self.assertNotIn("changed-group@example.com", records_by_email)
        self.assertTrue(records_by_email["personal-dropout@example.com"]["started"])
        self.assertTrue(records_by_email["active-status@example.com"]["started"])

        participant_summary = admin_dashboard_views._participant_summary(records_by_email.values())
        overall = participant_summary["overall"]
        # Activa is a starter alongside Graduada and the NC dropout categories.
        self.assertEqual(overall["graduation_eligible"], 4)
        self.assertEqual(overall["graduation_started"], 4)
        self.assertEqual(overall["graduation_graduated"], 1)
        self.assertEqual(overall["graduation_rate"], 25.0)
        self.assertEqual(overall["graduation_dropped_out"], 2)
        self.assertEqual(overall["graduation_dropout_rate"], 50.0)
        self.assertNotIn("graduation_transferred", overall)
        status_labels = {
            row["status"]: row["label"]
            for row in participant_summary["tracks"]["e"]["status_rows"]
        }
        self.assertEqual(status_labels["NCP"], "NC - Programa")
        self.assertEqual(status_labels["NC"], "No Capacitacion")
        self.assertEqual(status_labels["G"], "Graduada")

        chart_labels = {
            row["label"]
            for row in admin_dashboard_views._participant_status_chart_data(participant_summary)["e"]
        }
        self.assertIn("NC - Programa", chart_labels)
        self.assertIn("No Capacitacion", chart_labels)
        self.assertIn("Graduada", chart_labels)

        status_key = {
            row["code"]: row["label"]
            for row in admin_dashboard_views._participant_status_key()
        }
        self.assertEqual(status_key["G"], "Graduada")
        self.assertEqual(status_key["A"], "Activa")

    def test_metric_summaries_use_all_groups_visible_on_participants_page(self):
        records = admin_dashboard_views._participant_records()
        participant_summary = admin_dashboard_views._participant_summary(records)
        application_summary = admin_dashboard_views._application_summary()
        conversion_rows = admin_dashboard_views._conversion_summary(
            participant_summary,
            application_summary,
        )
        alumni_summary = admin_dashboard_views._alumni_mentor_summary(records)
        group_source_rows = admin_dashboard_views._group_recruitment_source_rows(records)

        self.assertEqual(participant_summary["overall"]["rows"], 7)
        self.assertEqual(participant_summary["overall"]["started"], 5)
        self.assertEqual(participant_summary["overall"]["graduated"], 3)
        self.assertEqual(participant_summary["overall"]["unique"], 5)
        self.assertEqual(participant_summary["overall"]["graduation_eligible"], 5)
        self.assertEqual(participant_summary["overall"]["graduation_started"], 5)
        self.assertEqual(participant_summary["overall"]["graduation_graduated"], 3)
        self.assertEqual(participant_summary["overall"]["graduation_rate"], 60.0)
        self.assertEqual(participant_summary["tracks"]["e"]["started"], 2)
        self.assertEqual(participant_summary["tracks"]["e"]["graduation_rate"], 100.0)
        self.assertEqual(participant_summary["tracks"]["m"]["graduated"], 1)
        self.assertEqual(participant_summary["tracks"]["m"]["graduation_eligible"], 3)
        self.assertEqual(participant_summary["tracks"]["m"]["graduation_started"], 3)
        self.assertEqual(participant_summary["tracks"]["m"]["graduation_rate"], 33.3)

        self.assertEqual(application_summary["overall"]["raw"], 7)
        self.assertEqual(application_summary["overall"]["unique"], 5)
        self.assertEqual(application_summary["overall"]["duplicate_or_repeat"], 2)
        self.assertEqual(application_summary["tracks"][0]["unique"], 3)
        group_application_summary = admin_dashboard_views._application_summary({981})
        self.assertEqual(group_application_summary["overall"]["raw"], 5)
        self.assertEqual(group_application_summary["overall"]["unique"], 4)

        e_conversion = next(row for row in conversion_rows if row["track"] == "Emprendedoras")
        self.assertEqual(e_conversion["unique_applicants"], 3)
        self.assertEqual(e_conversion["started_from_app"], 2)
        self.assertEqual(e_conversion["listed_from_app"], 3)
        self.assertEqual(e_conversion["graduated_from_app"], 2)
        self.assertEqual(e_conversion["app_to_start_rate"], 66.7)
        self.assertEqual(e_conversion["app_to_listed_rate"], 100.0)

        self.assertEqual(alumni_summary["returnee_count"], 1)
        self.assertEqual(alumni_summary["later_returnee_count"], 1)
        # The second group has Cambio de pareja, so this woman did not start twice.
        self.assertEqual(alumni_summary["repeated_mentor_count"], 0)
        self.assertEqual(alumni_summary["repeat_mentor_rate"], 0)
        group1_source = next(row for row in group_source_rows if row["group_number"] == 981)
        group2_source = next(row for row in group_source_rows if row["group_number"] == 982)
        self.assertEqual(group1_source["source_label"], "Group 981")
        self.assertEqual(group2_source["source_label"], "Group 981")
        self.assertIn(984, {row["number"] for row in admin_dashboard_views._impact_group_options()})

    def test_impact_dashboard_scope_filters_group_year_and_track(self):
        records = admin_dashboard_views._participant_records()

        filtered = admin_dashboard_views._filter_records_by_impact_scope(
            records,
            group_numbers={981},
            year=2026,
            track_filter="e",
        )

        self.assertEqual(len(filtered), 2)
        self.assertTrue(all(record["group_number"] == 981 for record in filtered))
        self.assertTrue(all(record["group_year"] == 2026 for record in filtered))
        self.assertTrue(all(record["track"] == "e" for record in filtered))

        app_summary = admin_dashboard_views._application_summary({981}, track_filter="e")
        self.assertEqual(app_summary["overall"]["raw"], 3)
        self.assertEqual(app_summary["tracks"][0]["track"], "Emprendedoras")
        self.assertEqual(app_summary["tracks"][0]["raw"], 3)
        self.assertEqual(app_summary["tracks"][1]["track"], "Mentoras")
        self.assertEqual(app_summary["tracks"][1]["raw"], 0)

    def test_impact_dashboard_includes_custom_named_groups_visible_on_participants_page(self):
        records = admin_dashboard_views._participant_records()
        self.assertIn("pilot@example.com", {record["email"] for record in records})

        group_options = admin_dashboard_views._impact_group_options()
        self.assertIn(self.group1.number, {option["number"] for option in group_options})
        self.assertIn(self.non_program_group.number, {option["number"] for option in group_options})
        self.assertIn(2025, admin_dashboard_views._impact_year_options())
        self.assertEqual(
            admin_dashboard_views._impact_allowed_group_filter({self.non_program_group.number}),
            {self.non_program_group.number},
        )

        application_summary = admin_dashboard_views._application_summary()
        self.assertEqual(application_summary["overall"]["raw"], 7)

    def test_survey_nps_and_quality_of_life_rows_exclude_financial_columns(self):
        headers = [
            "Timestamp",
            "Email",
            "Que tan probable es que recomiendes Club Emprendo NPS",
            "Bienestar financiero",
            "¿Te sientes satisfecha con tu vida en general?",
            "¿Qué tanta confianza tienes en este momento en la gestión de tu emprendimiento?",
            "Other",
        ]
        rows = [
            ["2026-01-01", "one@example.com", "10", "500", "3", "5", "x"],
            ["2026-01-02", "two@example.com", "9", "700", "5", "5", "x"],
            ["2026-01-03", "three@example.com", "6", "900", "4", "5", "x"],
        ]
        metadata_indices = {0, 1}

        nps_rows = admin_dashboard_views._build_nps_rows(headers, rows, metadata_indices)
        wellbeing_rows = admin_dashboard_views._build_wellbeing_rows(
            headers,
            rows,
            metadata_indices,
        )

        self.assertEqual(len(nps_rows), 1)
        self.assertEqual(nps_rows[0]["score"], 33.3)
        self.assertEqual(nps_rows[0]["promoters"], 2)
        self.assertEqual(nps_rows[0]["detractors"], 1)
        self.assertEqual(len(wellbeing_rows), 1)
        self.assertEqual(
            wellbeing_rows[0]["label"],
            "¿Te sientes satisfecha con tu vida en general?",
        )
        self.assertEqual(wellbeing_rows[0]["avg"], 4.0)

    @patch("applications.admin_dashboard_views._load_database_encuestas_grid")
    def test_survey_dataset_filters_email_and_group_before_calculating_metrics(self, mock_grid):
        mock_grid.return_value = (
            "Survey",
            [
                "Timestamp",
                "Correo electronico",
                "Selecciona tu grupo",
                "NPS",
                "¿Te sientes satisfecha con tu vida en general?",
            ],
            [
                ["2026-01-01", "repeat@example.com", "G16", "10", "5"],
                ["2026-02-01", "repeat@example.com", "Grupo 17", "0", "1"],
                ["2026-02-02", "unique17@example.com", "17", "9", "4"],
                ["2026-03-01", "unique18@example.com", "G18", "10", "5"],
            ],
            "survey.csv",
            "survey-id",
        )

        dataset, emails = admin_dashboard_views._build_impact_dataset(
            "cohort-test",
            "Cohort survey",
            "unused-setting",
            scoped_emails={"repeat@example.com", "unique17@example.com"},
            scoped_group_numbers={17},
            refresh=True,
        )

        self.assertEqual(dataset["responses_count"], 2)
        self.assertEqual(emails, {"repeat@example.com", "unique17@example.com"})
        self.assertEqual(dataset["nps_rows"][0]["responses"], 2)
        self.assertEqual(dataset["nps_rows"][0]["score"], 0.0)
        self.assertEqual(dataset["wellbeing_rows"][0]["avg"], 2.5)
        self.assertEqual(dataset["group_column_label"], "Selecciona tu grupo")
        self.assertFalse(dataset["scope_warning"])

    @patch("applications.admin_dashboard_views._load_database_encuestas_grid")
    def test_group_scoped_survey_without_group_column_fails_closed(self, mock_grid):
        mock_grid.return_value = (
            "Survey",
            ["Timestamp", "Email", "NPS"],
            [["2026-01-01", "repeat@example.com", "10"]],
            "survey.csv",
            "survey-id",
        )

        dataset, emails = admin_dashboard_views._build_impact_dataset(
            "cohort-without-group",
            "Cohort survey",
            "unused-setting",
            scoped_emails={"repeat@example.com"},
            scoped_group_numbers={17},
            refresh=True,
        )

        self.assertEqual(dataset["responses_count"], 0)
        self.assertEqual(emails, set())
        self.assertTrue(dataset["scope_warning"])
        self.assertEqual(dataset["nps_rows"], [])

    def test_quality_of_life_summary_splits_initial_final_and_change(self):
        summary = admin_dashboard_views._wellbeing_comparison_summary(
            [
                {"label": "Life", "responses": 2, "avg": 4.0},
                {"label": "Life", "responses": 2, "avg": 3.0},
            ],
            [
                {"label": "Life", "responses": 3, "avg": 4.5},
            ],
        )

        self.assertEqual(summary["initial"]["avg"], 3.5)
        self.assertEqual(summary["initial"]["responses"], 4)
        self.assertEqual(summary["final"]["avg"], 4.5)
        self.assertEqual(summary["final"]["responses"], 3)
        self.assertEqual(summary["change"], 1.0)
        self.assertEqual(
            [row["label"] for row in summary["chart_data"]],
            ["Initial", "Final completed groups"],
        )

    def test_quality_of_life_change_prefers_paired_participants(self):
        summary = admin_dashboard_views._wellbeing_comparison_summary(
            [{"label": "Life", "responses": 2, "avg": 2.0}],
            [{"label": "Life", "responses": 2, "avg": 4.5}],
            initial_scores={"a@example.com": 1.0, "b@example.com": 3.0},
            final_scores={"a@example.com": 4.0, "c@example.com": 5.0},
        )

        self.assertEqual(summary["population_change"], 2.5)
        self.assertEqual(summary["paired_change"], 3.0)
        self.assertEqual(summary["change"], 3.0)
        self.assertEqual(summary["paired_responses"], 1)
        self.assertEqual(summary["change_method"], "paired participants")

    def test_survey_response_rate_uses_survey_email_matches_not_workbook_checks(self):
        records = [
            {
                "track": "e",
                "email": "founder@example.com",
                "group_number": 1,
                "group_completed": True,
                "graduated": True,
                "initial_survey": False,
                "final_survey": False,
            },
            {
                "track": "e",
                "email": "active-founder@example.com",
                "group_number": 2,
                "group_completed": False,
                "graduated": False,
                "initial_survey": False,
                "final_survey": False,
            },
            {
                "track": "m",
                "email": "mentor@example.com",
                "group_number": 1,
                "group_completed": True,
                "graduated": False,
                "initial_survey": False,
                "final_survey": False,
            },
        ]
        rows, summary = admin_dashboard_views._survey_response_rate_data(
            records,
            {
                "emprendedoras": {"founder@example.com", "active-founder@example.com"},
                "mentoras": {"mentor@example.com"},
                "emprendedoras_final": {"founder@example.com", "active-founder@example.com"},
                "mentoras_final": {"mentor@example.com"},
            },
        )

        self.assertEqual(summary["initial_rate"], 100.0)
        self.assertEqual(summary["initial_responses"], 3)
        self.assertEqual(summary["initial_eligible"], 3)
        self.assertEqual(summary["final_rate"], 100.0)
        self.assertEqual(summary["final_responses"], 2)
        self.assertEqual(summary["final_eligible"], 2)
        final_all = next(row for row in rows if row["label"] == "All: final check-in")
        self.assertEqual(final_all["eligible"], 2)
        self.assertEqual(final_all["responses"], 2)

    @patch("applications.admin_dashboard_views._load_impact_survey_datasets")
    def test_final_quality_of_life_rows_use_completed_group_email_scope(self, mock_load):
        completed_emails = {"founder@example.com", "mentor@example.com"}
        mock_load.return_value = (
            {
                "emprendedoras": {
                    "wellbeing_rows": [{"label": "Initial ignored", "responses": 9, "avg": 2.0}]
                },
                "emprendedoras_final": {
                    "title": "Final E",
                    "wellbeing_rows": [{"label": "Final E Life", "responses": 1, "avg": 5.0}],
                },
                "mentoras_final": {
                    "title": "Final M",
                    "wellbeing_rows": [{"label": "Final M Life", "responses": 1, "avg": 4.0}],
                },
            },
            {},
        )

        rows = admin_dashboard_views._final_completed_wellbeing_rows(
            top_n=10,
            completed_emails=completed_emails,
        )

        mock_load.assert_called_once_with(
            top_n=10,
            scoped_emails=completed_emails,
            request=None,
        )
        self.assertEqual([row["dataset"] for row in rows], ["Final E", "Final M"])
        self.assertEqual([row["avg"] for row in rows], [5.0, 4.0])

    def test_nps_rows_ignore_open_ended_recommendation_change_fields(self):
        headers = [
            "Timestamp",
            "Email",
            "¿Qué recomendarías cambiar (si es que hay algo) en la capacitación de mentores?",
            "¿Qué tan probable es que recomiendes este programa de mentoría a una amiga?",
        ]
        rows = [
            ["2026-01-01", "one@example.com", "1 cosa", "10"],
            ["2026-01-02", "two@example.com", "2 cambios", "9"],
            ["2026-01-03", "three@example.com", "3 temas", "6"],
        ]

        nps_rows = admin_dashboard_views._build_nps_rows(headers, rows, {0, 1})

        self.assertEqual(len(nps_rows), 1)
        self.assertEqual(
            nps_rows[0]["label"],
            "¿Qué tan probable es que recomiendes este programa de mentoría a una amiga?",
        )
        self.assertEqual(nps_rows[0]["score"], 33.3)

    @patch("applications.admin_dashboard_views._build_impact_dataset")
    def test_impact_dashboard_renders_requested_metric_sections(self, mock_build_dataset):
        def fake_dataset(kind, title, sheet_url_name, scoped_emails=None):
            return (
                {
                    "kind": kind,
                    "title": title,
                    "label": title,
                    "sheet_url_name": sheet_url_name,
                    "source_name": "test.csv",
                    "source_file_id": "test-file",
                    "responses_count": 0,
                    "headers_count": 0,
                    "question_count": 0,
                    "unique_emails_count": 0,
                    "email_column_label": "",
                    "completion_rows": [],
                    "nps_rows": [],
                    "wellbeing_rows": [],
                },
                set(),
            )

        mock_build_dataset.side_effect = fake_dataset
        user_model = get_user_model()
        staff_user = user_model.objects.create_superuser(
            email="impact-admin@example.com",
            password="testpass123",
        )
        self.client.force_login(staff_user)

        response = self.client.get(reverse("admin_impact_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Number of Participants")
        self.assertContains(response, "From Application to Graduation")
        self.assertContains(response, "Data notes")
        self.assertNotContains(response, "Program dropouts")
        self.assertContains(response, "Participations by Group")
        self.assertContains(response, "Groups within each cohort")
        self.assertContains(response, "Why women left the program")
        self.assertContains(response, "Problems with program")
        self.assertContains(response, "Personal problems")
        self.assertContains(response, "Status and participation guide")
        self.assertContains(response, "<em>Activa</em>", html=False)
        self.assertNotContains(response, "↳ first application")
        self.assertNotContains(response, "↳ also sent second application")
        self.assertContains(response, "of row above")
        self.assertContains(response, "Only finished groups are displayed")
        self.assertNotContains(response, "Showing: All finished groups")
        self.assertNotContains(response, '<div class="ce-kpi-k">Still active</div>')
        self.assertContains(response, "Alumni and Returning Volunteers")
        self.assertContains(response, "Repeat Mentoras")
        self.assertContains(response, "Known graduates")
        self.assertContains(response, "Quality of Life")
        self.assertContains(response, "Survey Response Rate")
        self.assertContains(response, "Completion Checks")
        self.assertNotContains(response, "Website, Social and Courses")
        self.assertNotContains(response, "Social followers")
        self.assertNotContains(response, "Course completions outside mentoring")
        self.assertContains(response, "Difficult / no contact")
        self.assertContains(response, "Automation jobs completed")
        self.assertContains(response, "Metrics awaiting a reliable source")
        self.assertContains(response, "Group scope")
        self.assertContains(response, "Download PDF report")
        self.assertContains(response, "Where Participants Live")
        self.assertNotContains(response, "Matched intake source")
        self.assertNotContains(response, "Emprendedoras by Estatus")
        self.assertNotContains(response, "Mentoras by Estatus")

    def test_cohort_summary_uses_starters_and_finds_later_mentoring_outside_filters(self):
        from datetime import date
        from applications.admin_dashboard_views import _impact_combined_group_summary

        def rec(person, status, track="m", number=981, start=date(2026, 1, 1)):
            return {
                "person_key": person, "track": track, "group_number": number,
                "group_label": f"Group {number}", "group_start_date": start,
                "group_completed": True, "status": status,
                "started": status in {"G", "NCP", "NCPP"},
                "graduated": status == "G", "acta": True,
            }

        records = [rec("grad", "G"), rec("active", "A"), rec("drop1", "NCP"),
                   rec("drop2", "NCPP"), rec("excluded", "NFA"),
                   rec("founder", "G", "e"), rec("grad", "G")]
        history = records + [
            rec("grad", "A", number=982, start=date(2027, 1, 1)),
            rec("grad", "G", number=983, start=date(2028, 1, 1)),
            rec("founder", "A", number=982, start=date(2027, 1, 1)),
            rec("active", "A", number=980, start=date(2025, 1, 1)),
            rec("drop1", "A", number=983, start=date(2026, 1, 1)),
            rec("drop2", "NFA", number=982, start=date(2027, 1, 1)),
        ]
        summary = _impact_combined_group_summary(records, history)
        self.assertEqual(summary["group_count"], 1)
        rows = {row["key"]: row["cells"] for row in summary["rows"]}
        self.assertEqual(rows["started"][0], {"count": 3, "pct": 60.0, "base": 5})
        for key in ("graduated", "drop_program", "drop_personal"):
            self.assertEqual(rows[key][0], {"count": 1, "pct": 33.3})
        self.assertEqual(rows["later_mentor"], [{"count": 1, "pct": 33.3}, {"count": 1, "pct": 100.0}])
        # Pool counts, not group percentages: 2 graduates / 4 starts = 50%.
        combined = _impact_combined_group_summary(
            records + [rec("other", "G", number=982, start=date(2027, 1, 1))], history,
        )
        self.assertEqual(combined["group_count"], 2)
        combined_rows = {row["key"]: row["cells"] for row in combined["rows"]}
        self.assertEqual(combined_rows["started"][0], {"count": 4, "pct": 66.7, "base": 6})
        self.assertEqual(combined_rows["graduated"][0], {"count": 2, "pct": 50.0})
        founders_only = _impact_combined_group_summary([r for r in records if r["track"] == "e"], history)
        self.assertEqual(len(founders_only["columns"]), 1)
        self.assertEqual(founders_only["rows"][-1]["cells"][0]["count"], 1)
        no_starters = _impact_combined_group_summary([rec("none", "NFA")], history)
        self.assertEqual(no_starters["rows"][0]["cells"], [{"count": 0, "pct": 0.0, "base": 1}])
        unknown_date = rec("founder", "G", "e", start=None)
        self.assertEqual(_impact_combined_group_summary([unknown_date], history)["rows"][-1]["cells"][0]["count"], 0)
        self.assertEqual(_impact_combined_group_summary([], history), {})

    @patch("applications.admin_dashboard_views._load_impact_survey_datasets", return_value=({}, {}))
    @patch("applications.admin_dashboard_views._final_completed_wellbeing_data", return_value=([], {}))
    def test_cohort_summary_is_shared_by_dashboard_and_pdf_payload(self, *_mocks):
        from applications.admin_dashboard_views import (
            _build_group_impact_report_payload, _impact_dashboard_context_from_payload,
        )
        user = get_user_model().objects.create_superuser(email="cohort@example.com", password="testpass")
        self.client.force_login(user)
        response = self.client.get(reverse("admin_impact_dashboard"), {"group": 981, "year": 2026, "track": "e"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Group Summary")
        self.assertContains(response, "Mentored in a later group")
        summary = response.context["combined_group_summary"]
        self.assertEqual(summary["group_count"], 1)
        self.assertEqual(summary["rows"][-1]["cells"][0], {"count": 1, "pct": 100.0})
        combined_response = self.client.get(reverse("admin_impact_dashboard"), {"year": 2026})
        combined = combined_response.context["combined_group_summary"]
        self.assertEqual(combined["group_count"], 2)
        self.assertContains(combined_response, 'class="ce-cohort-summary"', count=1)
        self.assertEqual(combined["rows"][0]["cells"][0]["count"], 3)
        earlier_year = self.client.get(reverse("admin_impact_dashboard"), {"year": 2025})
        self.assertEqual(earlier_year.context["combined_group_summary"]["group_count"], 1)
        payload = _build_group_impact_report_payload({981}, year=2026, track_filter="e")
        self.assertEqual(payload["combined_group_summary"], summary)
        self.assertEqual(_impact_dashboard_context_from_payload(payload)["combined_group_summary"], summary)

    @patch("applications.admin_dashboard_views.timezone.localdate", return_value=date(2026, 9, 30))
    @patch("applications.admin_dashboard_views._load_impact_survey_datasets", return_value=({}, {}))
    @patch("applications.admin_dashboard_views._final_completed_wellbeing_data", return_value=([], {}))
    def test_finished_groups_use_status_starters_and_cross_reference_current_groups(self, *_mocks):
        self.group1.year = 2025
        self.group1.end_year = 2025
        self.group1.save()
        self.group2.end_month = "diciembre"
        self.group2.end_year = 2026
        self.group2.save()
        # A future cohort must neither appear in results nor count as currently active.
        self.non_program_group.year = 2027
        self.non_program_group.end_year = 2027
        self.non_program_group.save()
        old_list = GroupParticipantList.objects.get(group=self.group1)
        old_list.emprendedoras_sheet_rows = [
            ["", status, i, email, f"ID{i}", email]
            for i, (status, email) in enumerate([
                ("Graduada", "founder@example.com"),
                ("Graduada", "graduate@example.com"),
                ("No Continua PP", "drop@example.com"),
                ("Activa", "stale-active@example.com"),
            ])
        ]
        old_list.mentoras_sheet_rows = []
        old_list.save()
        current_list = GroupParticipantList.objects.get(group=self.group2)
        current_list.mentoras_sheet_rows = [
            ["", "Activa", 1, "Founder now mentor", "E1", "founder@example.com"],
            ["", "No Continua P", 2, "Not active", "E2", "drop@example.com"],
        ]
        current_list.save()
        future_list = GroupParticipantList.objects.get(group=self.non_program_group)
        future_list.emprendedoras_sheet_rows = [["", "Activa", 1, "Future", "E3", "graduate@example.com"]]
        future_list.save()
        Application.objects.all().delete()  # Imported participant history without applications.
        user = get_user_model().objects.create_superuser(email="finished-impact@example.com", password="testpass")
        self.client.force_login(user)
        response = self.client.get(reverse("admin_impact_dashboard"), {"year": 2025, "track": "e"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["impact_year_options"], [2025])
        self.assertEqual([r["number"] for r in response.context["impact_group_options"]], [981])
        summary = response.context["funnel"]["summary"]
        self.assertEqual(summary["applicants"], 0)
        self.assertEqual(summary["started"], 4)
        self.assertEqual(summary["started_all"], 4)
        self.assertEqual(summary["graduated"], 2)
        self.assertEqual(summary["graduated_pct"], 50.0)
        self.assertEqual(summary["dropped_out"], 1)
        self.assertEqual(summary["active"], 1)
        self.assertEqual(summary["active_pct"], 25.0)
        combined = {r["key"]: r["cells"][0] for r in response.context["combined_group_summary"]["rows"]}
        self.assertEqual(combined["started"]["count"], 4)
        self.assertEqual(combined["active"], {"count": 1, "pct": 25.0})
        self.assertNotContains(response, "0 of 0 applicants")
        payload = admin_dashboard_views._build_group_impact_report_payload(year=2025, track_filter="e")
        self.assertEqual(payload["funnel"]["summary"], summary)
        self.assertEqual(payload["participant_summary"]["overall"]["groups_with_participants"], 1)
        # The ending month is inclusive: a group ending this month stays out until next month.
        self.group2.end_month = "septiembre"
        self.group2.save()
        self.assertNotIn(982, admin_dashboard_views._impact_allowed_group_numbers())
        self.group2.end_month = "agosto"
        self.group2.save()
        self.assertIn(982, admin_dashboard_views._impact_allowed_group_numbers())
        self.assertFalse(any(r["active_elsewhere"] for r in admin_dashboard_views._participant_records()))

    def test_impact_funnel_outcomes_add_up_to_everyone_who_started(self):
        def rec(email, status, **extra):
            base = {
                "track": "e",
                "email": email,
                "person_key": f"email:{email}",
                "status": status,
                "started": status in {"G", "NCP", "NCPP"},
                "graduated": status == "G",
                "acta": False,
                "capacitacion": False,
            }
            base.update(extra)
            return base

        records = [
            rec("a@x.com", "G"),
            rec("b@x.com", "NCP"),
            rec("c@x.com", "NFA"),
            rec("d@x.com", "NC"),
            rec("e@x.com", "A"),
            rec("nomatch@x.com", "G"),
        ]
        application_summary = {
            "email_sets": {"e": {"a@x.com", "b@x.com", "c@x.com", "d@x.com", "e@x.com", "z@x.com"}, "m": set()},
            "a1_email_sets": {"e": {"a@x.com", "b@x.com", "c@x.com", "d@x.com", "e@x.com", "z@x.com"}, "m": set()},
            "a2_email_sets": {"e": {"a@x.com"}, "m": set()},
            "two_stage_groups": [3],
        }

        funnel = admin_dashboard_views._impact_funnel_summary(
            records, application_summary, track_filter="e"
        )

        column = funnel["columns"][0]
        self.assertEqual(column["applicants"], 6)
        self.assertEqual(column["first_applicants"], 6)
        self.assertEqual(column["second_applicants"], 1)
        # Everyone matched to an application is Selected, regardless of status.
        self.assertEqual(column["selected"], 5)
        # Only status-based starters and NFA imply completed training.
        self.assertEqual(column["training"], 3)
        self.assertEqual(column["acta"], 2)
        self.assertEqual(column["started"], 3)
        self.assertEqual(column["unmatched_participants"], 1)
        # Outcomes cover all women who started, applicant match or not.
        self.assertEqual(column["started_all"], 3)
        self.assertEqual(column["graduated"], 2)
        self.assertEqual(column["active"], 0)
        self.assertEqual(column["dropped_out"], 1)
        self.assertEqual(
            column["graduated"] + column["active"] + column["dropped_out"],
            column["started_all"],
        )
        summary = funnel["summary"]
        self.assertEqual(
            summary["graduated_pct"] + summary["active_pct"] + summary["dropped_out_pct"],
            100.0,
        )

    @patch("applications.admin_dashboard_views._build_impact_dataset")
    def test_impact_dashboard_pdf_download_for_specific_group(self, mock_build_dataset):
        def fake_dataset(kind, title, sheet_url_name, scoped_emails=None):
            return (
                {
                    "kind": kind,
                    "title": title,
                    "label": title,
                    "sheet_url_name": sheet_url_name,
                    "source_name": "test.csv",
                    "source_file_id": "test-file",
                    "responses_count": 0,
                    "headers_count": 0,
                    "question_count": 0,
                    "unique_emails_count": 0,
                    "email_column_label": "",
                    "completion_rows": [],
                    "nps_rows": [],
                    "wellbeing_rows": [],
                },
                set(),
            )

        mock_build_dataset.side_effect = fake_dataset
        user_model = get_user_model()
        staff_user = user_model.objects.create_superuser(
            email="impact-pdf-admin@example.com",
            password="testpass123",
        )
        self.client.force_login(staff_user)

        response = self.client.get(
            reverse("admin_impact_dashboard_pdf"),
            {"groups": [str(self.group1.number)]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("impact_report_groups_981.pdf", response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))


class MarketingDashboardTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff_user = user_model.objects.create_superuser(
            email="marketing-admin@example.com",
            password="testpass123",
        )
        self.client.force_login(self.staff_user)

    def test_meta_ad_summary_helpers(self):
        rows = [
            {
                "campaign_name": "Campaign A",
                "spend": "10.50",
                "impressions": "1000",
                "reach": "800",
                "clicks": "25",
            },
            {
                "campaign_name": "Campaign A",
                "spend": "4.50",
                "impressions": "500",
                "reach": "300",
                "clicks": "5",
            },
        ]

        summary = meta_marketing.summarize_ad_insights(rows)
        campaign_rows = meta_marketing.campaign_rows(rows)

        self.assertEqual(summary["spend"], 15.0)
        self.assertEqual(summary["impressions"], 1500)
        self.assertEqual(summary["clicks"], 30)
        self.assertEqual(summary["ctr"], 2.0)
        self.assertEqual(campaign_rows[0]["name"], "Campaign A")
        self.assertEqual(campaign_rows[0]["spend"], 15.0)

    def test_zernio_account_resolution_and_campaign_normalization(self):
        config = meta_marketing.ZernioMarketingConfig(api_key="test-key")
        client = meta_marketing.ZernioMarketingClient(config)
        client.accounts = Mock(
            return_value=[
                {"id": "fb_1", "platform": "facebook"},
                {"id": "ads_1", "platform": "metaads"},
            ]
        )
        client._get = Mock(
            return_value={
                "data": [
                    {
                        "name": "Zernio Campaign",
                        "metrics": {
                            "spend": "30",
                            "impressions": "3000",
                            "reach": "2100",
                            "clicks": "60",
                        },
                    }
                ]
            }
        )

        rows = client.ad_insights(
            date_from=date(2026, 1, 1),
            date_to=date(2026, 1, 31),
        )

        self.assertEqual(rows[0]["campaign_name"], "Zernio Campaign")
        self.assertEqual(rows[0]["spend"], "30")
        client._get.assert_called_once()
        self.assertEqual(client._get.call_args.args[0], "ads/campaigns")
        self.assertEqual(client._get.call_args.args[1]["accountId"], "ads_1")
        self.assertEqual(client._get.call_args.args[1]["source"], "all")
        self.assertEqual(client._get.call_args.args[1]["fromDate"], "2026-01-01")
        self.assertEqual(client._get.call_args.args[1]["toDate"], "2026-01-31")

    def test_zernio_campaign_reporting_follows_pagination(self):
        config = meta_marketing.ZernioMarketingConfig(api_key="test-key", account_id="fb_1")
        client = meta_marketing.ZernioMarketingClient(config)
        first_page = [
            {"name": f"Campaign {idx}", "metrics": {"spend": 1}}
            for idx in range(100)
        ]
        client._get = Mock(side_effect=[
            {"data": first_page, "pagination": {"hasNextPage": True}},
            {
                "data": [{"name": "Last Campaign", "metrics": {"spend": 2}}],
                "pagination": {"hasNextPage": False},
            },
        ])

        rows = client.ad_insights(
            date_from=date(2026, 1, 1),
            date_to=date(2026, 1, 31),
        )

        self.assertEqual(len(rows), 101)
        self.assertEqual(rows[-1]["campaign_name"], "Last Campaign")
        self.assertEqual(client._get.call_args_list[1].args[1]["page"], 2)

    def test_zernio_extracts_nested_campaign_tree(self):
        rows = meta_marketing._extract_zernio_campaign_nodes(
            {
                "tree": {
                    "adAccounts": [
                        {
                            "campaigns": [
                                {
                                    "name": "Nested Campaign",
                                    "metrics": {"spend": "12"},
                                }
                            ]
                        }
                    ]
                }
            }
        )

        self.assertEqual(rows[0]["name"], "Nested Campaign")

    def test_zernio_account_analytics_summary(self):
        config = meta_marketing.ZernioMarketingConfig(api_key="test-key")
        client = meta_marketing.ZernioMarketingClient(config)
        client._get = Mock(
            side_effect=[
                {
                    "metrics": {
                        "page_media_view": {"total": 1000},
                        "page_post_engagements": {"total": 80},
                        "followers_gained": {"total": 12},
                    }
                },
                {
                    "metrics": {
                        "reach": {"total": 500},
                        "views": {"total": 900},
                        "total_interactions": {"total": 45},
                        "profile_links_taps": {"total": 7},
                    }
                },
            ]
        )

        summary = client.account_analytics(
            date_from=date(2026, 1, 1),
            date_to=date(2026, 1, 31),
            accounts=[
                {"_id": "fb_1", "platform": "facebook", "name": "Facebook Page"},
                {"_id": "ig_1", "platform": "instagram", "name": "Instagram"},
            ],
        )

        self.assertEqual(summary["account_count"], 2)
        self.assertEqual(summary["media_views"], 1000)
        self.assertEqual(summary["reach"], 500)
        self.assertEqual(summary["views"], 900)
        self.assertEqual(summary["engagements"], 125)
        self.assertEqual(summary["followers_gained"], 12)
        self.assertEqual(summary["clicks"], 7)

    def test_zernio_posting_analytics_matches_dashboard_metrics(self):
        summary = meta_marketing.summarize_zernio_posting_analytics(
            daily_data={
                "dailyData": [
                    {
                        "date": "2026-06-02",
                        "postCount": 2,
                        "metrics": {"reach": 1000, "likes": 9, "comments": 1, "shares": 0, "saves": 0},
                    },
                    {
                        "date": "2026-06-09",
                        "postCount": 3,
                        "metrics": {"reach": 2000, "likes": 21, "comments": 2, "shares": 1, "saves": 1},
                    },
                ],
                "platformBreakdown": [
                    {"platform": "facebook", "postCount": 5, "reach": 3000, "likes": 30},
                ],
            },
            follower_data={"accounts": [{"currentFollowers": 582, "growth": 79}]},
            best_post_data={
                "overview": {"engagementRate": 0.9, "totalReach": 4800, "totalPosts": 11},
                "posts": [{
                    "content": "Best post",
                    "platformPostUrl": "https://example.com/post",
                    "analytics": {"likes": 7, "comments": 2},
                }],
            },
        )

        self.assertEqual(summary["post_count"], 11)
        self.assertEqual(summary["reach"], 4800)
        self.assertEqual(summary["followers"], 582)
        self.assertEqual(summary["follower_growth"], 79)
        self.assertEqual(summary["engagement_rate"], 0.9)
        self.assertEqual(summary["best_post"]["engagements"], 9)
        self.assertEqual(summary["platforms"][0]["post_width"], 100.0)

    @patch.dict(
        "os.environ",
        {
            "META_ACCESS_TOKEN": "test-token",
            "META_AD_ACCOUNT_ID": "123456",
            "META_INSTAGRAM_BUSINESS_ACCOUNT_ID": "987654",
        },
    )
    @patch("applications.admin_dashboard_views.MetaMarketingClient")
    def test_marketing_dashboard_renders_with_mocked_meta_data(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_client.ad_insights.return_value = [
            {
                "campaign_name": "Campaign A",
                "spend": "20",
                "impressions": "2000",
                "reach": "1500",
                "clicks": "40",
            }
        ]
        mock_client.instagram_user_insights.return_value = [
            {"name": "reach", "values": [{"value": 100}]},
            {"name": "profile_views", "values": [{"value": 12}]},
        ]

        response = self.client.get(reverse("admin_marketing_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Marketing Dashboard")
        self.assertContains(response, "Campaign A")
        self.assertContains(response, "$20.0")
        mock_client.ad_insights.assert_called_once()

    def test_marketing_dashboard_shows_setup_message_without_env(self):
        response = self.client.get(reverse("admin_marketing_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ZERNIO_API_KEY")

    @patch.dict("os.environ", {"ZERNIO_API_KEY": "test-key"}, clear=True)
    @patch("applications.admin_dashboard_views.ZernioMarketingClient")
    def test_marketing_dashboard_prefers_zernio_when_configured(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_client.accounts.return_value = []
        mock_client.posting_analytics.return_value = {
            "engagement_rate": 0.9,
            "reach": 4800,
            "followers": 582,
            "follower_growth": 79,
            "post_count": 11,
            "platforms": [],
            "daily": [],
            "best_post": {},
        }

        response = self.client.get(reverse("admin_marketing_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Posting performance from Zernio Analytics")
        self.assertContains(response, "4800")
        self.assertContains(response, "582")
        self.assertContains(response, "11")
        mock_client.posting_analytics.assert_called_once()
        mock_client.ad_insights.assert_not_called()
        impact_social = admin_dashboard_views._impact_social_summary()
        self.assertTrue(impact_social["available"])
        self.assertEqual(impact_social["followers"], 582)


class WixCapacitacionPayloadTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_certificacion_program_names_match_wix_titles(self):
        self.assertEqual(
            admin_profiles_views._wix_certificacion_program_name("mentoras"),
            "Certificado de Voluntariado como Mentora",
        )
        self.assertEqual(
            admin_profiles_views._wix_certificacion_program_name("emprendedoras"),
            "Certificado de programa de mentoria emprendedora",
        )

    def test_legacy_participant_row_inserts_blank_certificacion_column(self):
        legacy_row = [""] * 18
        legacy_row[5] = "mentor@example.com"
        legacy_row[12] = True
        legacy_row[13] = False

        normalized = admin_profiles_views._normalize_sheet_rows(
            [legacy_row],
            admin_profiles_views.MENTORAS_HEADERS,
        )

        self.assertFalse(
            normalized[0][admin_profiles_views.MENTORAS_CERTIFICACION_COL]
        )
        self.assertTrue(
            normalized[0][admin_profiles_views.MENTORAS_ENCUESTAS_INICIAL_COL]
        )
        self.assertFalse(
            normalized[0][admin_profiles_views.MENTORAS_ENCUESTAS_FINAL_COL]
        )

    def test_impact_course_usage_excludes_current_and_legacy_participant_emails(self):
        mentor_program = admin_profiles_views._wix_capacitacion_program_name("mentoras")
        entrepreneur_program = admin_profiles_views._wix_capacitacion_program_name("emprendedoras")
        cache.set(
            admin_profiles_views._wix_completion_cache_key(mentor_program),
            {
                "emails": ["known@example.com", "outside-mentor@example.com"],
                "fetched_at": "2026-09-13 10:00",
            },
        )
        cache.set(
            admin_profiles_views._wix_completion_cache_key(entrepreneur_program),
            {
                "emails": ["legacy@example.com", "outside-founder@example.com"],
                "fetched_at": "2026-09-13 10:00",
            },
        )

        summary = admin_dashboard_views._impact_course_usage_summary(
            [
                {"email": "known@example.com"},
                {"email": "legacy@example.com", "source": "historical_import"},
            ]
        )

        self.assertTrue(summary["available"])
        self.assertEqual(summary["completed"], 4)
        self.assertEqual(summary["participant_completions"], 2)
        self.assertEqual(summary["outside_program"], 2)

    def test_extracts_nested_contact_email_from_completed_enrollment(self):
        payload = {
            "enrollments": [
                {
                    "status": "COMPLETED",
                    "member": {"contactDetails": {"email": "nested@example.com"}},
                },
                {
                    "status": "IN_PROGRESS",
                    "member": {"contactDetails": {"email": "pending@example.com"}},
                },
            ]
        }

        completed = admin_profiles_views._extract_completed_emails_from_wix_payload(payload)

        self.assertEqual(completed, {"nested@example.com"})

    def test_recognizes_eighty_percent_and_completed_step_shapes(self):
        payload = {
            "participants": [
                {"email": "percent@example.com", "completionPercentage": 80},
                {"email": "percent-string@example.com", "progressPercent": "80%"},
                {"email": "ratio@example.com", "progress": 0.8},
                {"email": "steps@example.com", "completedSteps": 4, "totalSteps": 5},
                {
                    "email": "in-progress@example.com",
                    "status": "IN_PROGRESS",
                    "isComplete": False,
                    "completionPercentage": 80,
                },
                {"email": "below-percent@example.com", "completionPercentage": 79.99},
                {"email": "below-steps@example.com", "completedSteps": 79, "totalSteps": 100},
            ]
        }

        completed = admin_profiles_views._extract_completed_emails_from_wix_payload(payload)

        self.assertEqual(
            completed,
            {
                "percent@example.com",
                "percent-string@example.com",
                "ratio@example.com",
                "steps@example.com",
                "in-progress@example.com",
            },
        )

    def test_completed_aggregate_count_does_not_mark_every_nested_email(self):
        payload = {
            "completed": 2,
            "participants": [
                {"email": "one@example.com"},
                {"email": "two@example.com"},
            ],
        }

        completed = admin_profiles_views._extract_completed_emails_from_wix_payload(payload)

        self.assertEqual(completed, set())

    def test_extracts_explicit_completed_members_list(self):
        payload = {
            "completedMembers": [
                {"contact": {"primaryEmail": "member@example.com"}},
            ]
        }

        completed = admin_profiles_views._extract_completed_emails_from_wix_payload(payload)

        self.assertEqual(completed, {"member@example.com"})


class HistoricalGroupImportTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff_user = user_model.objects.create_superuser(
            email="historical-admin@example.com",
            password="testpass123",
        )
        self.client.force_login(self.staff_user)

    @patch(
        "applications.admin_profiles_views.HistoricalGroupImport.objects.select_related",
        side_effect=DatabaseError("missing historical import table"),
    )
    def test_get_reports_database_schema_error_instead_of_server_500(self, _select_related):
        response = self.client.get(reverse("admin_historical_group_import"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "historical-import database tables are not available")
        self.assertContains(response, "missing historical import table")

    def test_csv_preview_and_confirm_create_historical_group_without_forms(self):
        mentor_csv = (
            "Nombre de tu emprendimiento,Nombre completo,Correo electronico,Cedula,Acta,Pregunta antigua\n"
            "Empresa Uno,Ana Persona,ANA@example.com,ABC-123,Si,Respuesta original\n"
            "Empresa repetida,Ana Duplicada,ana@example.com,ABC-999,No,Otra respuesta\n"
        ).encode("utf-8")
        preview_response = self.client.post(
            reverse("admin_historical_group_import"),
            data={
                "action": "preview",
                "group_number": "4",
                "group_name": "Grupo historico 4",
                "start_day": "15",
                "start_month": "enero",
                "end_month": "abril",
                "year": "2023",
                "end_year": "2024",
                "mentoras_file": SimpleUploadedFile(
                    "mentoras-g4.csv",
                    mentor_csv,
                    content_type="text/csv",
                ),
            },
        )

        self.assertEqual(preview_response.status_code, 302)
        draft = HistoricalGroupImport.objects.get()
        self.assertEqual(draft.status, HistoricalGroupImport.STATUS_PREVIEW)
        self.assertEqual(draft.year, 2023)
        self.assertEqual(draft.end_year, 2024)
        self.assertIn(f"draft={draft.id}", preview_response["Location"])

        preview_page = self.client.get(preview_response["Location"])
        self.assertEqual(preview_page.status_code, 200)
        self.assertContains(preview_page, "Nombre completo")
        name_field = next(
            item
            for item in preview_page.context["track_previews"][0]["mapping_fields"]
            if item["name"] == "name"
        )
        self.assertEqual(name_field["selected"], "Nombre completo")

        confirm_response = self.client.post(
            reverse("admin_historical_group_import"),
            data={
                "action": "import",
                "draft_id": str(draft.id),
                "mentoras_name": "Nombre completo",
                "mentoras_email": "Correo electronico",
                "mentoras_id": "Cedula",
                "mentoras_acta": "Acta",
            },
        )

        self.assertEqual(confirm_response.status_code, 302)
        group = FormGroup.objects.get(number=4)
        self.assertEqual(group.custom_name, "Grupo historico 4")
        self.assertEqual(group.year, 2023)
        self.assertEqual(group.end_year, 2024)
        self.assertEqual(group.forms.count(), 0)
        participant_list = GroupParticipantList.objects.get(group=group)
        self.assertEqual(len(participant_list.mentoras_sheet_rows), 1)
        self.assertEqual(participant_list.mentoras_sheet_rows[0][3], "Ana Persona")
        self.assertEqual(participant_list.mentoras_sheet_rows[0][5], "ANA@example.com")
        self.assertTrue(participant_list.mentoras_sheet_rows[0][9])
        self.assertEqual(HistoricalParticipant.objects.filter(group=group).count(), 2)
        original = HistoricalParticipant.objects.get(source_row_number=2)
        self.assertEqual(original.answers["Pregunta antigua"], "Respuesta original")
        self.assertEqual(original.answers["Nombre de tu emprendimiento"], "Empresa Uno")
        self.assertTrue(ParticipantEmailStatus.objects.get(email="ana@example.com").participated)
        draft.refresh_from_db()
        self.assertEqual(draft.status, HistoricalGroupImport.STATUS_IMPORTED)
        self.assertEqual(draft.import_summary["mentoras"]["duplicates_skipped"], 1)
        self.assertEqual(participant_list.google_sheet_url, "")
        self.assertIn(2023, admin_dashboard_views._impact_year_options())
        self.assertIn(4, admin_dashboard_views._impact_allowed_group_numbers())
        imported_records = [r for r in admin_dashboard_views._participant_records() if r["group_number"] == 4]
        self.assertEqual(len(imported_records), 1)
        self.assertEqual(imported_records[0]["source"], "historical_import")
        self.assertEqual(imported_records[0]["group_year"], 2023)


        cache.clear()
        profiles_response = self.client.get(reverse("admin_profiles_list"))
        self.assertEqual(profiles_response.status_code, 200)
        historical_profile = next(
            profile
            for profile in profiles_response.context["profiles"]
            if profile.get("is_historical")
        )
        self.assertEqual(historical_profile["group_num"], 4)
        self.assertEqual(historical_profile["form_slug"], "Historical import")
        detail_response = self.client.get(
            reverse("admin_profile_detail", args=[historical_profile["profile_key"]])
        )
        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, "Original Historical Fields")
        self.assertContains(detail_response, "Pregunta antigua")

    def test_xlsx_parser_reads_first_worksheet_without_optional_library(self):
        from applications.historical_import import parse_uploaded_table

        workbook = BytesIO()
        with zipfile.ZipFile(workbook, "w") as archive:
            archive.writestr(
                "xl/workbook.xml",
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Mentoras" sheetId="1" r:id="rId1"/></sheets></workbook>',
            )
            archive.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
            )
            archive.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetData>'
                '<row r="1"><c r="A1" t="inlineStr"><is><t>Nombre completo</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>Email</t></is></c></row>'
                '<row r="2"><c r="A2" t="inlineStr"><is><t>Ana Persona</t></is></c>'
                '<c r="B2" t="inlineStr"><is><t>ana@example.com</t></is></c></row>'
                '</sheetData></worksheet>',
            )
        upload = SimpleUploadedFile(
            "historical.xlsx",
            workbook.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        parsed = parse_uploaded_table(upload)

        self.assertEqual(parsed["headers"], ["Nombre completo", "Email"])
        self.assertEqual(parsed["rows"], [["Ana Persona", "ana@example.com"]])

    def test_import_refuses_existing_group_number(self):
        FormGroup.objects.create(
            number=8,
            start_day=1,
            start_month="enero",
            end_month="abril",
            year=2022,
        )
        response = self.client.post(
            reverse("admin_historical_group_import"),
            data={
                "action": "preview",
                "group_number": "8",
                "group_name": "Duplicate",
                "start_day": "1",
                "start_month": "enero",
                "end_month": "abril",
                "year": "2022",
                "mentoras_file": SimpleUploadedFile(
                    "mentoras.csv",
                    b"Email\nmentor@example.com\n",
                    content_type="text/csv",
                ),
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Group 8 already exists", status_code=400)
        self.assertFalse(HistoricalGroupImport.objects.exists())


class ParticipantsPageSafetyTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff_user = user_model.objects.create_superuser(
            email="admin@example.com",
            password="testpass123",
        )
        self.client.force_login(self.staff_user)

        self.group = FormGroup.objects.create(
            number=991,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
        )
        self.form_def = FormDefinition.objects.create(
            slug="G991_E_A1",
            name="Group 991 E A1",
            is_master=False,
            group=self.group,
            is_public=True,
            accepting_responses=True,
        )
        self.app = Application.objects.create(
            form=self.form_def,
            name="Applicant One",
            email="applicant@example.com",
        )
        self.participant_list = GroupParticipantList.objects.create(
            group=self.group,
            mentoras_emails_text="mentor@example.com",
            emprendedoras_emails_text="founder@example.com",
            mentoras_sheet_rows=[["", "CP", 1, "Mentor", "111", "mentor@example.com"]],
            emprendedoras_sheet_rows=[["", "CP", 1, "Founder", "222", "founder@example.com"]],
        )

    def test_clear_group_participants_only_clears_participant_sheet_data(self):
        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "group": str(self.group.number),
                "action": "clear_group_participants",
            },
        )
        self.assertEqual(response.status_code, 302)

        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_emails_text, "")
        self.assertEqual(self.participant_list.emprendedoras_emails_text, "")
        self.assertEqual(self.participant_list.mentoras_sheet_rows, [])
        self.assertEqual(self.participant_list.emprendedoras_sheet_rows, [])

        self.assertTrue(FormGroup.objects.filter(id=self.group.id).exists())
        self.assertTrue(FormDefinition.objects.filter(id=self.form_def.id).exists())
        self.assertTrue(Application.objects.filter(id=self.app.id).exists())
        self.group.refresh_from_db()
        if hasattr(self.group, "is_active"):
            self.assertFalse(self.group.is_active)

        list_response = self.client.get(reverse("admin_profiles_participants"))
        self.assertEqual(list_response.status_code, 200)
        self.assertNotContains(list_response, f"?group={self.group.number}")

    def test_participants_page_rejects_group_delete_actions(self):
        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "group": str(self.group.number),
                "action": "delete_group",
            },
        )
        self.assertEqual(response.status_code, 302)

        self.assertTrue(FormGroup.objects.filter(id=self.group.id).exists())
        self.assertTrue(FormDefinition.objects.filter(id=self.form_def.id).exists())
        self.assertTrue(Application.objects.filter(id=self.app.id).exists())
        self.group.refresh_from_db()
        if hasattr(self.group, "is_active"):
            self.assertTrue(self.group.is_active)

        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_emails_text, "mentor@example.com")
        self.assertEqual(self.participant_list.emprendedoras_emails_text, "founder@example.com")

    def test_participants_page_can_rename_group_without_changing_participant_data(self):
        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "group": str(self.group.number),
                "action": "rename_group",
                "custom_name": "  Grupo de Liderazgo  ",
            },
        )

        self.assertRedirects(
            response,
            f"{reverse('admin_profiles_participants')}?group={self.group.number}",
        )
        self.group.refresh_from_db()
        self.assertEqual(self.group.custom_name, "Grupo de Liderazgo")
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_emails_text, "mentor@example.com")
        self.assertEqual(self.participant_list.emprendedoras_emails_text, "founder@example.com")

        page = self.client.get(
            f"{reverse('admin_profiles_participants')}?group={self.group.number}"
        )
        self.assertContains(page, "Group 991 · Grupo de Liderazgo")
        self.assertContains(page, 'value="Grupo de Liderazgo"')

    def test_participants_page_can_clear_group_custom_name(self):
        self.group.custom_name = "Old name"
        self.group.save(update_fields=["custom_name"])

        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "group": str(self.group.number),
                "action": "rename_group",
                "custom_name": "   ",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.group.refresh_from_db()
        self.assertEqual(self.group.custom_name, "")

    def test_participants_page_rejects_group_name_over_120_characters(self):
        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "group": str(self.group.number),
                "action": "rename_group",
                "custom_name": "x" * 121,
            },
            follow=True,
        )

        self.assertContains(response, "Group names must be 120 characters or fewer.")
        self.group.refresh_from_db()
        self.assertEqual(self.group.custom_name, "")


class ParticipantsGroupsOverviewTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.client.force_login(
            user_model.objects.create_superuser(email="admin@example.com", password="testpass123")
        )

        def group(number, start_month, end_month, year, end_year=None, **extra):
            return FormGroup.objects.create(
                number=number, start_day=1, start_month=start_month, end_month=end_month,
                year=year, end_year=end_year, **extra,
            )

        self.running = group(21, "febrero", "mayo", 2026, custom_name="Cohorte Norte")
        self.upcoming = group(22, "junio", "septiembre", 2026)
        self.recent = group(20, "octubre", "enero", 2025, end_year=2026)
        group(10, "enero", "abril", 2024)  # Ended long ago: left off the timeline.
        group(23, "marzo", "junio", 2026, is_active=False)  # Archived groups never count.
        group(24, "marzo", "", 2026)  # No ending month: listed as undated.
        GroupParticipantList.objects.create(
            group=self.running,
            mentoras_sheet_rows=[["", "A", 1, "M1"], ["", "A", 2, "M2"]],
            emprendedoras_emails_text="a@example.com\nb@example.com\nc@example.com",
        )

    def test_overview_counts_running_groups_and_orders_timeline_by_start(self):
        overview = admin_profiles_views._participant_groups_overview(today=date(2026, 3, 15))

        self.assertEqual(overview["running_count"], 1)
        self.assertEqual(overview["upcoming_count"], 1)
        self.assertEqual(overview["running_participants"], 5)
        self.assertEqual(
            [(row["number"], row["state"]) for row in overview["rows"]],
            [(20, "completed"), (21, "running"), (22, "upcoming")],
        )
        running = overview["rows"][1]
        self.assertEqual((running["mentoras"], running["emprendedoras"]), (2, 3))
        self.assertEqual(running["dates"], "1 Feb – 31 May 2026")
        self.assertEqual(overview["rows"][0]["dates"], "1 Oct 2025 – 31 Jan 2026")
        self.assertEqual(overview["undated"], [24])
        # The axis runs Oct 2025 – Sep 2026, so mid-March sits a little under halfway.
        self.assertEqual(overview["rows"][0]["left"], 0)
        self.assertTrue(0 < running["left"] < overview["today_left"] < 50)

        # Still running throughout its ending month, completed the month after.
        self.assertEqual(
            admin_profiles_views._participant_groups_overview(today=date(2026, 5, 31))["running_count"], 1
        )
        self.assertEqual(
            admin_profiles_views._participant_groups_overview(today=date(2026, 6, 1))["running_count"], 1
        )
        self.assertEqual(
            [row["number"] for row in
             admin_profiles_views._participant_groups_overview(today=date(2026, 6, 1))["running_groups"]],
            [22],
        )

    def test_participants_landing_shows_overview_but_group_page_does_not(self):
        with patch("applications.admin_profiles_views.timezone.localdate", return_value=date(2026, 3, 15)):
            response = self.client.get(reverse("admin_profiles_participants"))
        self.assertContains(response, "Groups running now")
        self.assertEqual(response.context["groups_overview"]["running_count"], 1)
        self.assertContains(response, 'href="?group=21"')
        self.assertNotContains(response, 'href="?group=23"')

        group_page = self.client.get(reverse("admin_profiles_participants"), {"group": 21})
        self.assertIsNone(group_page.context["groups_overview"])
        self.assertNotContains(group_page, "Groups running now")

    def test_profiles_page_counts_active_groups_and_unique_participants(self):
        sheet = "https://docs.google.com/spreadsheets/d/test/edit"
        GroupParticipantList.objects.create(
            group=self.recent,
            google_sheet_url=sheet,
            mentoras_sheet_rows=[
                ["", "G", 1, "Grad", "", "grad@example.com"],
                ["", "NCPP", 2, "Dropped", "", "drop@example.com"],
                # Activa left on a finished group is not "currently active".
                ["", "A", 3, "Stale", "", "stale@example.com"],
                # Siguiente grupo never counts as starting.
                ["", "SG", 4, "Moved", "", "moved@example.com"],
            ],
        )
        GroupParticipantList.objects.filter(group=self.running).update(
            google_sheet_url=sheet,
            mentoras_sheet_rows=[["", "A", 1, "Grad", "", "grad@example.com"]],
            emprendedoras_sheet_rows=[["", "A", 1, "Active", "", "active@example.com"]],
        )
        # Lists without a linked sheet stay out of the totals, as on the Impact dashboard.
        GroupParticipantList.objects.create(
            group=self.upcoming,
            emprendedoras_sheet_rows=[["", "A", 1, "Unlinked", "", "unlinked@example.com"]],
        )

        with patch("applications.admin_profiles_views.timezone.localdate", return_value=date(2026, 3, 15)):
            response = self.client.get(reverse("admin_profiles_list"))

        self.assertEqual(
            response.context["program_stats"],
            {
                "active_groups": 1,
                "active_group_numbers": [21],
                # grad, drop, stale and active; grad counts once despite two groups.
                "started": 4,
                "graduated": 1,
                "active_now": 2,
            },
        )
        self.assertContains(response, '<div class="ce-work-stat__label">Active groups</div>')
        self.assertContains(response, '<div class="ce-work-stat__label">Currently active</div>')
        self.assertNotContains(response, "Contracts signed")


class ParticipantsCapacitacionCheckTests(TestCase):
    def setUp(self):
        self.real_verify_writeback = admin_profiles_views._verify_linked_participant_sheet_writeback
        verify_patcher = patch("applications.admin_profiles_views._verify_linked_participant_sheet_writeback")
        self.mock_verify_writeback = verify_patcher.start()
        self.addCleanup(verify_patcher.stop)
        status_patcher = patch("applications.drive_sync.ensure_google_spreadsheet_status_columns")
        self.mock_status_columns = status_patcher.start()
        self.addCleanup(status_patcher.stop)
        move_patcher = patch("applications.admin_profiles_views.move_google_spreadsheet_columns_first")
        self.mock_move_columns = move_patcher.start()
        self.addCleanup(move_patcher.stop)
        user_model = get_user_model()
        self.staff_user = user_model.objects.create_superuser(
            email="cap-admin@example.com",
            password="testpass123",
        )
        self.client.force_login(self.staff_user)

        self.group = FormGroup.objects.create(
            number=993,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
        )
        self.participant_list = GroupParticipantList.objects.create(
            group=self.group,
            mentoras_sheet_rows=[
                ["", "CP", 1, "Mentora 1", "M1", "m1@example.com", "", "", "", False, False, False, False, False, False, False],
                ["", "CP", 2, "Mentora 2", "M2", "m2@example.com", "", "", "", False, False, False, False, False, False, False],
            ],
            emprendedoras_sheet_rows=[
                ["", "CP", 1, "Emprendedora 1", "E1", "e1@example.com", "", "", "", False, False, False, False, False, False, False],
            ],
        )

    def test_track_sheet_renders_check_capacitacion_button(self):
        response = self.client.get(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "mentoras"],
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Check Capacitacion")
        self.assertContains(response, "Check Certificacion")
        self.assertContains(response, "Check Encuesta final")
        self.assertContains(response, "Saved versions")

    def test_track_sheet_renders_exact_status_validation_options(self):
        expected = [
            "No firmo acta", "No Capacitacion", "Activa", "Graduada",
            "NC - Personal", "NC - Programa", "NC - Sin Respuesta",
            "Siguiente Grupo", "Cambio de Grupo",
        ]
        response = self.client.get(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "mentoras"],
            )
        )
        self.assertEqual(response.status_code, 200)

        content = response.content.decode()
        match = re.search(
            r'<script id="participants-track-sheet-xsheet-status-options" type="application/json">(.*?)</script>',
            content,
            flags=re.S,
        )
        self.assertIsNotNone(match)
        self.assertEqual(json.loads(match.group(1)), expected)
        self.assertNotContains(response, '"NFA"')
        self.assertNotContains(response, '"NC"')
        self.assertNotContains(response, '"NCC"')
        self.assertNotContains(response, '"INCP"')
        self.assertNotContains(response, '"INCPP"')
        self.assertNotContains(response, '"E/T"')

    def test_participants_page_links_to_combined_workbook(self):
        response = self.client.get(
            f"{reverse('admin_profiles_participants')}?group={self.group.number}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Open participant workbook")
        self.assertContains(response, f"/profiles/participants/{self.group.number}/all/")
        self.assertContains(response, "assembled only from each group's linked Google Sheet")
        self.assertNotContains(response, reverse("admin_profiles_participants_google_sheet"))
        self.assertNotContains(response, "11TXU8gmcTPqfoEhc4JKIaRuOjhKnVLTnhAJfDR2Lxr8")
        self.assertNotContains(response, "Open Mentoras sheet")
        self.assertNotContains(response, "Open Emprendedoras sheet")

    @patch("applications.admin_profiles_views.fetch_drive_csv_file_text")
    def test_participants_page_uses_saved_data_until_manual_refresh(self, mock_fetch):
        response = self.client.get(reverse("admin_profiles_participants"))

        self.assertEqual(response.status_code, 200)
        mock_fetch.assert_not_called()
        self.assertFalse(FormGroup.objects.filter(number=994).exists())

    @patch("applications.admin_profiles_views.fetch_drive_csv_file_text")
    def test_retired_global_participant_sheet_view_redirects_without_fetching(self, mock_fetch):
        response = self.client.get(reverse("admin_profiles_participants_google_sheet"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("admin_profiles_participants"))
        mock_fetch.assert_not_called()

    @patch("applications.admin_profiles_views.fetch_drive_csv_file_text")
    def test_retired_global_participant_sync_action_does_not_import(self, mock_fetch):
        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={"action": "sync_from_google_sheet"},
        )

        self.assertEqual(response.status_code, 302)
        mock_fetch.assert_not_called()
        self.assertFalse(FormGroup.objects.filter(number=994).exists())

    def test_combined_track_sheet_renders_both_tabs(self):
        response = self.client.get(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "all"],
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "participants-track-sheet-xsheet-tabs")
        self.assertContains(response, "Mentoras")
        self.assertContains(response, "Emprendedoras")
        self.assertContains(response, "ce-mentoras-sheet-data")
        self.assertContains(response, "ce-emprendedoras-sheet-data")

    def test_stale_sheet_cannot_overwrite_saved_status_and_refresh_keeps_edit(self):
        for track in ("mentoras", "all"):
            with self.subTest(track=track):
                url = reverse("admin_profiles_participants_track_sheet", args=[self.group.number, track])
                page = self.client.get(url)
                revision = page.context["sheet_revision"]
                self.participant_list.refresh_from_db()
                rows = [list(row) for row in self.participant_list.mentoras_sheet_rows]
                rows[0][1] = "Graduada" if track == "mentoras" else "Activa"
                field = "sheet_data" if track == "mentoras" else "mentoras_sheet_data"
                data = {"action": "save_sheet", "sheet_revision": revision, field: json.dumps(rows)}
                saved = self.client.post(url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(saved.status_code, 200)
                self.assertTrue(saved.json()["ok"])
                self.assertNotEqual(saved.json()["revision"], revision)
                rows[0][1] = "No Continua P"
                data[field] = json.dumps(rows)
                stale = self.client.post(url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(stale.status_code, 409)
                self.assertFalse(stale.json()["ok"])
                cache.clear()
                self.client.get(url)
                self.participant_list.refresh_from_db()
                self.assertEqual(self.participant_list.mentoras_sheet_rows[0][1], "Graduada" if track == "mentoras" else "Activa")
                version = ParticipantSheetVersion.objects.filter(group=self.group, track="mentoras").latest("id")
                self.assertEqual(version.rows[0][1], self.participant_list.mentoras_sheet_rows[0][1])

    def test_old_autosave_client_without_revision_is_rejected(self):
        url = reverse("admin_profiles_participants_track_sheet", args=[self.group.number, "mentoras"])
        original_rows = self.participant_list.mentoras_sheet_rows
        response = self.client.post(url, {"sheet_data": "[]"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 409)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows, original_rows)

    def test_combined_track_sheet_autosave_updates_both_tracks(self):
        url = reverse(
            "admin_profiles_participants_track_sheet",
            args=[self.group.number, "all"],
        )
        mentoras_rows = [
            ["", "CP", 1, "Mentora Combined", "M1", "m1@example.com", "", "", "", False, False, False, False, False, False, False],
        ]
        emprendedoras_rows = [
            ["", "CP", 1, "Emprendedora Combined", "E1", "e1@example.com", "", "", "", False, False, False, False, False, False, False],
            ["", "CP", 2, "Emprendedora 2", "E2", "e2@example.com", "", "", "", False, False, False, False, False, False, False],
        ]
        response = self.client.post(
            url,
            data={
                "action": "save_sheet", "sheet_revision": self.client.get(url).context["sheet_revision"],
                "mentoras_sheet_data": json.dumps(mentoras_rows),
                "emprendedoras_sheet_data": json.dumps(emprendedoras_rows),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][3], "Mentora Combined")
        self.assertEqual(
            self.participant_list.emprendedoras_sheet_rows[0][3],
            "Emprendedora Combined",
        )
        self.assertEqual(len(self.participant_list.emprendedoras_sheet_rows), 2)
        self.assertTrue(
            ParticipantSheetVersion.objects.filter(group=self.group, track="mentoras").exists()
        )
        self.assertTrue(
            ParticipantSheetVersion.objects.filter(group=self.group, track="emprendedoras").exists()
        )

    def test_track_sheet_autosave_creates_version_and_restore_reloads_it(self):
        url = reverse(
            "admin_profiles_participants_track_sheet",
            args=[self.group.number, "mentoras"],
        )
        first_rows = [
            ["", "CP", 1, "Mentora Version 1", "M1", "m1@example.com", "", "", "", False, False, False, False, False, False, False],
        ]
        response = self.client.post(
            url,
            data={"action": "save_sheet", "sheet_revision": self.client.get(url).context["sheet_revision"], "sheet_data": json.dumps(first_rows)},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        version = ParticipantSheetVersion.objects.filter(group=self.group, track="mentoras", action="autosave").latest("id")
        self.assertEqual(version.action, "autosave")

        second_rows = [
            ["", "CP", 1, "Mentora Version 2", "M1", "m1@example.com", "", "", "", False, False, False, False, False, False, False],
        ]
        response = self.client.post(
            url,
            data={"action": "save_sheet", "sheet_revision": self.client.get(url).context["sheet_revision"], "sheet_data": json.dumps(second_rows)},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            ParticipantSheetVersion.objects.filter(group=self.group, track="mentoras", action="autosave").count(),
            2,
        )

        response = self.client.post(
            url,
            data={"action": "restore_version", "version_id": str(version.id)},
        )
        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][3], "Mentora Version 1")

    @patch("applications.admin_profiles_views._fetch_wix_capacitacion_completed_emails")
    def test_check_capacitacion_marks_only_matching_rows(self, mock_fetch):
        mock_fetch.return_value = (
            True,
            {"m1@example.com"},
            "Wix completions fetched for mentoras.",
        )

        response = self.client.post(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "mentoras"],
            ),
            data={"action": "check_capacitacion"},
        )
        self.assertEqual(response.status_code, 302)

        self.participant_list.refresh_from_db()
        self.assertTrue(bool(self.participant_list.mentoras_sheet_rows[0][11]))
        self.assertFalse(bool(self.participant_list.mentoras_sheet_rows[1][11]))
        self.assertTrue(
            ParticipantSheetVersion.objects.filter(
                group=self.group,
                track="mentoras",
                action="check_capacitacion",
            ).exists()
        )

    @patch("applications.admin_profiles_views._fetch_wix_capacitacion_completed_emails")
    def test_check_certificacion_uses_track_program_and_marks_only_matching_rows(
        self,
        mock_fetch,
    ):
        mock_fetch.return_value = (
            True,
            {"m1@example.com"},
            "Wix certificate completions fetched for mentoras.",
        )

        response = self.client.post(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "mentoras"],
            ),
            data={"action": "check_certificacion"},
        )

        self.assertEqual(response.status_code, 302)
        mock_fetch.assert_called_once()
        self.assertEqual(
            mock_fetch.call_args.kwargs["program_name"],
            "Certificado de Voluntariado como Mentora",
        )
        self.participant_list.refresh_from_db()
        self.assertTrue(
            self.participant_list.mentoras_sheet_rows[0][
                admin_profiles_views.MENTORAS_CERTIFICACION_COL
            ]
        )
        self.assertFalse(
            self.participant_list.mentoras_sheet_rows[1][
                admin_profiles_views.MENTORAS_CERTIFICACION_COL
            ]
        )
        self.assertTrue(
            ParticipantSheetVersion.objects.filter(
                group=self.group,
                track="mentoras",
                action="check_certificacion",
            ).exists()
        )

    @patch("applications.admin_profiles_views._fetch_encuestas_emails_for_group")
    def test_check_encuesta_final_marks_only_matching_rows(self, mock_fetch):
        mock_fetch.return_value = (
            True,
            {"m1@example.com"},
            "Encuesta final source scanned.",
        )

        response = self.client.post(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "mentoras"],
            ),
            data={"action": "check_encuestas_final"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(mock_fetch.called)
        self.assertEqual(mock_fetch.call_args.kwargs.get("survey_stage"), "final")

        self.participant_list.refresh_from_db()
        self.assertTrue(
            bool(self.participant_list.mentoras_sheet_rows[0][admin_profiles_views.MENTORAS_ENCUESTAS_FINAL_COL])
        )
        self.assertFalse(
            bool(self.participant_list.mentoras_sheet_rows[1][admin_profiles_views.MENTORAS_ENCUESTAS_FINAL_COL])
        )
        self.assertTrue(
            ParticipantSheetVersion.objects.filter(
                group=self.group,
                track="mentoras",
                action="check_encuesta_final",
            ).exists()
        )

    @patch("applications.admin_profiles_views._fetch_encuestas_emails_for_group")
    def test_check_encuesta_uses_posted_current_sheet_before_marking(self, mock_fetch):
        mock_fetch.return_value = (
            True,
            {"new@example.com"},
            "Encuesta inicial source scanned.",
        )
        posted_rows = [
            ["", "CP", 1, "Unsaved Current", "M9", "new@example.com", "", "", "", False, False, False, False, False, False, False],
        ]

        response = self.client.post(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "mentoras"],
            ),
            data={
                "action": "check_encuestas",
                "sheet_data": json.dumps(posted_rows),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][3], "Unsaved Current")
        self.assertTrue(
            self.participant_list.mentoras_sheet_rows[0][admin_profiles_views.MENTORAS_ENCUESTAS_INICIAL_COL]
        )
        self.assertTrue(
            ParticipantSheetVersion.objects.filter(
                group=self.group,
                track="mentoras",
                action="pre_check_save",
            ).exists()
        )
        self.assertTrue(
            ParticipantSheetVersion.objects.filter(
                group=self.group,
                track="mentoras",
                action="check_encuesta_inicial",
            ).exists()
        )

    @patch("applications.admin_profiles_views._fetch_encuestas_emails_for_group")
    def test_combined_check_encuesta_uses_posted_current_tabs(self, mock_fetch):
        mock_fetch.return_value = (
            True,
            {"m-new@example.com", "e-new@example.com"},
            "Encuesta final source scanned.",
        )
        mentoras_rows = [
            ["", "CP", 1, "Mentora Current", "M9", "m-new@example.com", "", "", "", False, False, False, False, False, False, False],
        ]
        emprendedoras_rows = [
            ["", "CP", 1, "Emprendedora Current", "E9", "e-new@example.com", "", "", "", False, False, False, False, False, False, False],
        ]

        response = self.client.post(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "all"],
            ),
            data={
                "action": "check_encuestas_final",
                "mentoras_sheet_data": json.dumps(mentoras_rows),
                "emprendedoras_sheet_data": json.dumps(emprendedoras_rows),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][3], "Mentora Current")
        self.assertEqual(
            self.participant_list.emprendedoras_sheet_rows[0][3],
            "Emprendedora Current",
        )
        self.assertTrue(
            self.participant_list.mentoras_sheet_rows[0][admin_profiles_views.MENTORAS_ENCUESTAS_FINAL_COL]
        )
        self.assertTrue(
            self.participant_list.emprendedoras_sheet_rows[0][admin_profiles_views.EMPRENDEDORAS_ENCUESTAS_FINAL_COL]
        )

    def test_historial_matches_profiles_history_in_both_sheet_views(self):
        prior_group = FormGroup.objects.create(
            number=992, start_day=1, start_month="marzo", end_month="marzo", year=2026,
        )
        GroupParticipantList.objects.create(
            group=prior_group,
            emprendedoras_sheet_rows=[
                ["", "G", 1, "Mentora 1", "M1", "m1@example.com"],
            ],
        )
        # The workbook leaves out the participant's own role in its group (G993 Mentora).
        expected = "G992 · Emprendedora · Graduada"
        report = admin_profiles_views._participant_history_lookup("m1@example.com")
        self.assertEqual(len(report["results"][0]["history"]), 2)
        for track in ("mentoras", "all"):
            response = self.client.get(reverse(
                "admin_profiles_participants_track_sheet", args=[993, track],
            ))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["sheet_rows"][0][0], expected)
            self.assertEqual(response.context["sheet_headers"][0], "Historial")

    def test_participant_export_has_historial_in_column_a(self):
        import xml.etree.ElementTree as ET
        workbook = admin_profiles_views._participants_workbook_bytes(
            self.participant_list.mentoras_sheet_rows,
            self.participant_list.emprendedoras_sheet_rows,
        )
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        with zipfile.ZipFile(BytesIO(workbook)) as archive:
            for index in (1, 2):
                sheet = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
                self.assertEqual(sheet.find(".//s:c[@r='A1']/s:is/s:t", ns).text, "Historial")
                self.assertEqual(sheet.find(".//s:c[@r='G1']/s:is/s:t", ns).text,
                                 "Email" if index == 1 else "Correo")

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values", return_value=0)
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_linked_download_preserves_google_layout_statuses_and_website_checks(
        self, mock_fetch, mock_update,
    ):
        import xml.etree.ElementTree as ET
        headers = ["Historial", "Estatus", "Notas", "Email", "Nombre", "W/C"]
        mock_fetch.return_value = {
            "spreadsheet_id": "linked-sheet-123",
            "tabs": [
                {"title": "G993 Emparejamiento & notas", "sheet_id": 3,
                 "values": [["Participante", "Observación"], ["Mentora 1", "Conservar texto", "Referencia", 123]]},
                {"title": "G993 E", "sheet_id": 2, "checkbox_column_indexes": [5],
                 "values": [headers, ["old history", "NC - Programa", "Nota E", "e1@example.com", "Nombre E", True]]},
                {"title": "G993 M", "sheet_id": 1, "checkbox_column_indexes": [5],
                 "values": [headers, ["old history", "NC - Personal", "Nota M", "m1@example.com", "Nombre M", False]]},
            ],
        }
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.participant_list.mentoras_sheet_rows[0][0] = "Legacy info must disappear"
        self.participant_list.mentoras_sheet_rows[0][11] = True
        self.participant_list.mentoras_sheet_rows[0][14] = True
        self.participant_list.save()

        response = self.client.get(reverse("admin_profiles_participants_download", args=[993]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        mock_fetch.assert_called_once_with(self.participant_list.google_sheet_url)
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        def worksheet_values(archive, index):
            sheet = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
            result = []
            for row in sheet.findall("s:sheetData/s:row", ns):
                values = []
                for cell in row.findall("s:c", ns):
                    if cell.get("t") == "b":
                        values.append(cell.find("s:v", ns).text == "1")
                    elif cell.find("s:v", ns) is not None:
                        values.append(float(cell.find("s:v", ns).text))
                    else:
                        text = cell.find("s:is/s:t", ns)
                        values.append(text.text or "" if text is not None else "")
                result.append(values)
            return result
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            self.assertEqual(
                [sheet.get("name") for sheet in workbook.findall("s:sheets/s:sheet", ns)],
                ["G993 Emparejamiento & notas", "G993 E", "G993 M"],
            )
            self.assertEqual(worksheet_values(archive, 1),
                             [["Participante", "Observación", "", ""], ["Mentora 1", "Conservar texto", "Referencia", 123]])
            expected_headers = headers + ["Acta", "Capacitacion", "Certificacion", "Encuesta inicial", "Encuesta final"]
            for index, role, status, note, email, name, checks in (
                (2, "Emprendedora", "NC - Programa", "Nota E", "e1@example.com", "Nombre E", [True, False, False, False, False, False]),
                (3, "Mentora", "NC - Personal", "Nota M", "m1@example.com", "Nombre M", [False, False, True, False, False, True]),
            ):
                exported = worksheet_values(archive, index)
                self.assertEqual(exported[0], expected_headers)
                self.assertNotIn("Info", exported[0])
                self.assertEqual(exported[1],
                                 ["Sin otras participaciones", status, note, email, name] + checks)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.google_sheet_sync_error, "")
        self.assertEqual(self.participant_list.google_sheet_tabs[0]["headers"], ["Participante", "Observación"])

    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs", side_effect=RuntimeError("Google read unavailable"))
    def test_linked_download_reports_sync_failure_instead_of_exporting_legacy_rows(self, mock_fetch):
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.participant_list.save()

        response = self.client.get(reverse("admin_profiles_participants_download", args=[993]))

        self.assertRedirects(response, reverse("admin_profiles_participants_track_sheet", args=[993, "all"]),
                             fetch_redirect_response=False)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.google_sheet_sync_error, "Google read unavailable")
        self.assertIsNone(self.participant_list.google_sheet_last_synced_at)
        self.assertNotIn("Content-Disposition", response)

    def test_pre_historial_rows_preserve_all_checkbox_positions(self):
        for headers, boolean_cols in (
            (admin_profiles_views.MENTORAS_HEADERS, admin_profiles_views.MENTORAS_BOOLEAN_COLS),
            (admin_profiles_views.EMPRENDEDORAS_HEADERS, admin_profiles_views.EMPRENDEDORAS_BOOLEAN_COLS),
        ):
            row = [""] * (len(headers) - 1)
            row[5] = "person@example.com"
            for index in boolean_cols:
                row[index] = index % 2 == 0
            normalized = admin_profiles_views._normalize_sheet_rows([row], headers)[0]
            self.assertEqual(normalized[:-1], row)
            self.assertEqual(normalized[-1], "")

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_group_10_source_repair_imports_status_from_correct_workbook(self, mock_fetch, mock_update):
        from copy import deepcopy
        repair = importlib.import_module("applications.migrations.0070_relink_group_10_participant_workbook")
        self.group.number = 10
        self.group.save(update_fields=["number"])
        self.participant_list.google_sheet_url = f"https://docs.google.com/spreadsheets/d/{repair.PREVIOUS_SPREADSHEET_ID}/edit"
        self.participant_list.google_sheet_id = repair.PREVIOUS_SPREADSHEET_ID
        self.participant_list.google_sheet_tabs = [{"headers": ["Info", "Estatus"], "rows": [["NC Sin respuesta", "No Continua PP"]]}]
        self.participant_list.mentoras_sheet_rows[0][0:2] = ["NC Sin respuesta", "No Continua PP"]
        self.participant_list.mentoras_sheet_rows[0][11] = True
        self.participant_list.save()
        other_group = FormGroup.objects.create(number=11, start_day=1, start_month="abril", end_month="abril", year=2026)
        other = GroupParticipantList.objects.create(group=other_group, google_sheet_id=repair.PREVIOUS_SPREADSHEET_ID,
                                                    google_sheet_url=self.participant_list.google_sheet_url)
        source = {"spreadsheet_id": repair.SPREADSHEET_ID, "title": "Current participant workbook", "tabs": [
            {"title": "G10 M", "sheet_id": 1, "values": [
                ["Historial", "Estatus", "Notas", "Email"],
                ["", "NC - Sin respuesta", "Nota de la fuente actual", "m1@example.com"],
            ]},
            {"title": "G10 E", "sheet_id": 2, "values": [
                ["Historial", "Estatus", "Notas", "Email"], ["", "Activa", "", "e1@example.com"],
            ]},
        ]}
        def fetch(url):
            self.assertEqual(url, repair.SPREADSHEET_URL)
            return deepcopy(source)
        def update(url, updates):
            self.assertEqual(url, repair.SPREADSHEET_URL)
            for item in updates:
                match = re.fullmatch(r"'([^']+)'!A2:A2", item["range"])
                self.assertIsNotNone(match)  # Never write current status/notes into another column.
                tab = next(tab for tab in source["tabs"] if tab["title"] == match.group(1))
                tab["values"][1][0] = item["values"][0][0]
            return len(updates)
        mock_fetch.side_effect = fetch
        mock_update.side_effect = update
        self.mock_verify_writeback.side_effect = self.real_verify_writeback
        repair.relink_group_10(django_apps, SimpleNamespace(connection=SimpleNamespace(alias="default")))
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.google_sheet_url, repair.SPREADSHEET_URL)
        self.assertEqual(self.participant_list.google_sheet_id, repair.SPREADSHEET_ID)
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][:2],
                         ["Nota de la fuente actual", "NC - Sin respuesta"])
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][11])
        display = admin_profiles_views._participant_google_tabs_for_display(self.participant_list)[0]
        self.assertEqual(display["headers"][:4], ["Historial", "Estatus", "Notas", "Email"])
        self.assertNotIn("Info", display["headers"])
        self.assertEqual(display["rows"][0][1], "NC - Sin respuesta")
        self.assertEqual(display["rows"][0][0], "Sin otras participaciones")
        self.assertEqual(source["tabs"][0]["values"][1][1], "NC - Sin respuesta")
        self.assertEqual(self.participant_list.google_sheet_sync_error, "")
        self.assertIsNotNone(self.participant_list.google_sheet_last_synced_at)
        other.refresh_from_db()
        self.assertEqual(other.google_sheet_id, repair.PREVIOUS_SPREADSHEET_ID)
        self.assertEqual(mock_fetch.call_count, 2)  # New source import and actual history read-back.
        repair.relink_group_10(django_apps, SimpleNamespace(connection=SimpleNamespace(alias="default")))
        self.assertEqual(mock_fetch.call_count, 2)

    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs", side_effect=RuntimeError("Editor access required"))
    def test_group_10_source_repair_keeps_new_link_and_checks_when_google_is_unavailable(self, mock_fetch):
        repair = importlib.import_module("applications.migrations.0070_relink_group_10_participant_workbook")
        self.group.number = 10
        self.group.save(update_fields=["number"])
        self.participant_list.google_sheet_id = repair.PREVIOUS_SPREADSHEET_ID
        self.participant_list.google_sheet_tabs = [{"headers": ["Info", "Estatus"], "rows": []}]
        self.participant_list.mentoras_sheet_rows[0][11] = True
        self.participant_list.google_sheet_last_synced_at = timezone.now()
        self.participant_list.save()
        with self.assertLogs(repair.logger, level="WARNING"):
            repair.relink_group_10(django_apps, SimpleNamespace(connection=SimpleNamespace(alias="default")))
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.google_sheet_url, repair.SPREADSHEET_URL)
        self.assertEqual(self.participant_list.google_sheet_id, repair.SPREADSHEET_ID)
        self.assertEqual(self.participant_list.google_sheet_tabs, [])
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][11])
        self.assertIsNone(self.participant_list.google_sheet_last_synced_at)
        self.assertIn("Editor access required", self.participant_list.google_sheet_sync_error)
        mock_fetch.assert_called_once_with(repair.SPREADSHEET_URL)

    @patch("applications.admin_profiles_views._sync_group_from_linked_google_sheet")
    def test_group_10_source_repair_preserves_a_different_admin_selected_link(self, mock_sync):
        repair = importlib.import_module("applications.migrations.0070_relink_group_10_participant_workbook")
        self.group.number = 10
        self.group.save(update_fields=["number"])
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/different-admin-selected-workbook/edit"
        for sheet_id in ("different-admin-selected-workbook", repair.PREVIOUS_SPREADSHEET_ID):
            with self.subTest(sheet_id=sheet_id):
                self.participant_list.google_sheet_id = sheet_id
                self.participant_list.save()
                repair.relink_group_10(django_apps, SimpleNamespace(connection=SimpleNamespace(alias="default")))
                self.participant_list.refresh_from_db()
                self.assertEqual(self.participant_list.google_sheet_id, sheet_id)
                self.assertIn("different-admin-selected-workbook", self.participant_list.google_sheet_url)
        mock_sync.assert_not_called()

    @patch("applications.admin_profiles_views.ensure_google_spreadsheet_checkbox_columns")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_sync_creates_historial_and_writes_current_cross_role_history(
        self, mock_fetch, mock_update, mock_ensure,
    ):
        payload = self._linked_google_workbook_payload()
        for tab in payload["tabs"][:2]:
            tab["values"][0] = list(tab["values"][0][:-1])
            tab["column_count"] = len(tab["values"][0])
        # An interior blank row must retain its exact A1 position.
        payload["tabs"][0]["values"].insert(1, [])
        payload["tabs"][0]["values"][2][1] = "A"
        payload["tabs"][1]["values"][1][5] = "m1@example.com"
        payload["tabs"][1]["values"][1][1] = "G"
        mock_fetch.return_value = payload
        url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        admin_profiles_views._sync_group_from_linked_google_sheet(
            group=self.group, participant_list=self.participant_list, sheet_url=url,
        )
        created = mock_ensure.call_args.args[1]
        self.assertEqual([item["header"] for item in created], ["Historial", "Historial"])
        self.assertTrue(all(item["checkbox"] is False for item in created))
        # Each row keeps the other role in this group but omits its own.
        mentora_history = "G993 · Emprendedora · Graduada"
        emprendedora_history = "G993 · Mentora · Activa"
        updates = {item["range"]: item["values"] for call in mock_update.call_args_list for item in call.args[1]}
        self.assertEqual(updates["'Mentoras'!T2:T3"], [[""], [mentora_history]])
        self.assertEqual(updates["'Emprendedoras'!S2:S2"], [[emprendedora_history]])
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][-1], mentora_history)
        self.assertEqual(self.participant_list.emprendedoras_sheet_rows[0][-1], emprendedora_history)
        self.assertEqual(self.participant_list.google_sheet_tabs[2]["headers"], ["Custom heading", "Owner"])
        self.mock_move_columns.assert_called_once_with(url, [
            {"sheet_id": 1, "column_index": 19},
            {"sheet_id": 2, "column_index": 18},
        ])
        for tab in self.participant_list.google_sheet_tabs[:2]:
            self.assertEqual(tab["headers"][0], "Historial")
            self.assertEqual(tab["email_index"], 6)
            self.assertEqual(tab["headers"][tab["checkbox_columns"][0]["index"]], "Acta")
        # Repeat against the written workbook: use the existing column and refresh stale text.
        for source, stored in zip(payload["tabs"], self.participant_list.google_sheet_tabs):
            source["values"] = [stored["headers"]] + stored["rows"]
        payload["tabs"][0]["values"][2][0] = "outdated history"
        admin_profiles_views._sync_group_from_linked_google_sheet(
            group=self.group, participant_list=self.participant_list, sheet_url=url,
        )
        self.assertEqual(mock_ensure.call_count, 1)  # Existing Historial needs no schema writes.
        updates = {item["range"]: item["values"] for call in mock_update.call_args_list for item in call.args[1]}
        self.assertEqual(updates["'Mentoras'!A2:A3"][-1], [mentora_history])
        self.assertEqual(self.mock_move_columns.call_args.args[1], [])

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_linked_estatus_is_authoritative_with_reordered_info_and_historial(
        self, mock_fetch, mock_update,
    ):
        for swap_info_status, first_history, status in (
            (False, False, "NC - Sin Respuesta"),
            (False, True, "NC - Programa"),
            (True, True, "NC Personal"),
            (True, False, ""),
        ):
            with self.subTest(swap=swap_info_status, history_first=first_history, status=status):
                payload = self._linked_google_workbook_payload()
                source = payload["tabs"][0]
                headers = list(source["values"][0])
                row = source["values"][1] + [""]
                row[0], row[1] = "NC - Personal", status
                order = list(range(len(headers)))
                if swap_info_status:
                    order[0], order[1] = order[1], order[0]
                if first_history:
                    order = [order[-1]] + order[:-1]
                source["values"] = [[headers[i] for i in order], [row[i] for i in order]]
                mock_fetch.return_value = payload
                admin_profiles_views._sync_group_from_linked_google_sheet(
                    group=self.group, participant_list=self.participant_list,
                    sheet_url="https://docs.google.com/spreadsheets/d/source-status/edit",
                )
                self.participant_list.refresh_from_db()
                canonical = self.participant_list.mentoras_sheet_rows[0]
                self.assertEqual(canonical[:2], ["NC - Personal", status])
                visible, _ = admin_profiles_views._participant_track_rows_visible_on_page(
                    self.group, self.participant_list,
                    admin_profiles_views._participant_track_sheet_configs()["mentoras"],
                )
                self.assertEqual(visible[0][:2], ["NC - Personal", status])
                # Even a stale canonical copy cannot override the linked source history.
                self.participant_list.mentoras_sheet_rows[0][1] = "Graduada"
                self.participant_list.save(update_fields=["mentoras_sheet_rows"])
                occurrences = admin_profiles_views._participant_history_occurrences()
                match = next(item for item in occurrences if item["email_norm"] == "m1@example.com")
                self.assertEqual(match["status_code"], admin_profiles_views.normalize_participant_status(status))
                tab = self.participant_list.google_sheet_tabs[0]
                info_index = tab["headers"].index("Info")
                status_index = tab["headers"].index("Estatus")
                self.assertEqual(tab["rows"][0][info_index], "NC - Personal")
                self.assertEqual(tab["rows"][0][status_index], status)
                self.mock_status_columns.assert_not_called()

    def test_status_header_matching_never_uses_info_or_old_status_notes(self):
        self.assertIsNone(admin_profiles_views._participant_source_field_index(
            ["Info estatus anterior", "Email"], "status",
        ))
        self.assertEqual(admin_profiles_views._participant_source_field_index(
            ["Info estatus anterior", "Estatus", "Info"], "info",
        ), 2)

    @patch("applications.admin_profiles_views.ensure_google_spreadsheet_checkbox_columns")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_refresh_exact_reordered_layout_and_write_history_to_google(
        self, mock_fetch, mock_update, mock_ensure,
    ):
        from copy import deepcopy
        self.group.number = 10
        self.group.save(update_fields=["number"])
        self.mock_verify_writeback.side_effect = self.real_verify_writeback
        headers = ["Historial", "Estatus", "# SC", "Notas", "#", "Nombre", "WhatsApp", "Email",
                   "Reside", "ID", "Nacionalidad", "Edad", "Acta", "Capacitación",
                   "Encuesta inicial", "W/C", "Encuesta final", "Certificación"]
        source = {"spreadsheet_id": "linked-sheet-123", "title": "Reordered participant workbook", "tabs": [
            {"title": "G10 Mentoras", "sheet_id": 1, "column_count": 18, "checkbox_column_indexes": [12, 13, 14, 15, 16, 17],
             "values": [headers[:],
                        ["stale history", "NC - Sin Respuesta", "SC1", "Reubicación pendiente", 7, "Mentora Updated", "+57", "m1@example.com", "Colombia", "M1", "Colombiana", 35, True, False, True, False, False, True]]},
            {"title": "G10 Emprendedoras", "sheet_id": 2, "column_count": 18, "checkbox_column_indexes": [12, 13, 14, 15, 16, 17],
             "values": [headers[:],
                        ["", "NC - Programa", "SC2", "G16", 8, "Emprendedora Updated", "+58", "e1@example.com", "Venezuela", "E1", "Venezolana", 40, False, True, False, True, True, False]]},
        ]}
        statuses = admin_profiles_views.PARTICIPANT_STATUS_SHEET_OPTIONS
        for index in range(70):
            row = list(source["tabs"][0]["values"][1])
            row[0], row[1], row[3], row[7] = "", statuses[index % len(statuses)], "", f"mentor{index}@example.com"
            source["tabs"][0]["values"].append(row)
        ordinary_before = deepcopy(source)
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.participant_list.mentoras_sheet_rows[0][0] = "NC Personal"
        self.participant_list.mentoras_sheet_rows[0][1] = "No Continua PP"
        self.participant_list.save()
        mock_fetch.side_effect = lambda *args: deepcopy(source)
        def ensure_columns(url, columns):
            for column in columns:
                tab = next(tab for tab in source["tabs"] if tab["sheet_id"] == column["sheet_id"])
                tab["values"][0].extend([""] * max(0, column["column_index"] + 1 - len(tab["values"][0])))
                tab["values"][0][column["column_index"]] = column["header"]
            return len(columns)
        mock_ensure.side_effect = ensure_columns
        def update_values(url, updates):
            for update in updates:
                match = re.match(r"'(.+)'!([A-Z]+)(\d+)", update["range"])
                title, letters, first_row = match.groups()
                column = 0
                for char in letters:
                    column = column * 26 + ord(char) - ord("A") + 1
                tab = next(tab for tab in source["tabs"] if tab["title"] == title)
                for offset, values in enumerate(update["values"]):
                    row_index = int(first_row) - 1 + offset
                    while len(tab["values"]) <= row_index:
                        tab["values"].append([])
                    row = tab["values"][row_index]
                    row.extend([""] * max(0, column - 1 + len(values) - len(row)))
                    row[column - 1:column - 1 + len(values)] = values
            return sum(len(row) for update in updates for row in update["values"])
        mock_update.side_effect = update_values
        response = self.client.post(reverse("admin_profiles_participants"), {
            "action": "sync_linked_google_sheet", "group": "10",
        })
        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][1], "NC - Sin Respuesta")
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][0], "Reubicación pendiente")
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][5], "m1@example.com")
        self.assertEqual(source["tabs"][0]["values"][1][0], "Sin otras participaciones")
        response = self.client.get(reverse("admin_profiles_participants_track_sheet", args=[10, "all"]))
        self.assertEqual(response.status_code, 200)
        tab = response.context["sheet_tabs"][0]
        self.assertEqual(tab["headers"], headers)
        self.assertEqual([tab["values"][0] for tab in source["tabs"]], [headers, headers])
        mock_ensure.assert_not_called()
        self.mock_status_columns.assert_not_called()
        self.assertNotIn("Info", tab["headers"])
        self.assertEqual(tab["rows"][0][1], "NC - Sin Respuesta")
        self.assertEqual(tab["rows"][0][3], "Reubicación pendiente")
        self.assertEqual(tab["rows"][0][7], "m1@example.com")
        self.assertEqual(tab["rows"][0][0], source["tabs"][0]["values"][1][0])
        self.assertEqual(mock_fetch.call_count, 4)  # Import + read-back for refresh and open.
        self.assertEqual(self.participant_list.google_sheet_sync_error, "")
        self.assertEqual([row[1] for row in tab["rows"]],
                         [row[1] for row in ordinary_before["tabs"][0]["values"][1:]])
        for before, after in zip(ordinary_before["tabs"], source["tabs"]):
            for old_row, new_row in zip(before["values"][1:], after["values"][1:]):
                # Ordinary fields and the custom W/C checkbox are source-owned.
                for index in list(range(1, 12)) + [15]:
                    self.assertEqual(new_row[index], old_row[index])
        writes = [item for call in mock_update.call_args_list for item in call.args[1]]
        self.assertTrue(any(item["range"] == "'G10 Mentoras'!A2:A72" for item in writes))
        self.assertTrue(all(re.search(r"[A-Z]+2:", item["range"]) for item in writes))
        self.assertFalse(any("!P" in item["range"] for item in writes))  # W/C is untouched.
        self.assertContains(response, "Refresh from Google")
        self.assertEqual(response.context["sheet_save_headers"]["mentoras"], headers)

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_linked_workbook_uses_google_status_choices_after_history_column_moves(
        self, mock_fetch, mock_update,
    ):
        payload = self._linked_google_workbook_payload()
        options = ["En acompañamiento", "NC - Otra razón", " Seguimiento "]
        for source in payload["tabs"][:2]:
            email = source["values"][1][5]
            source["values"] = [
                ["Email", "Notas", "Estatus", "Historial"],
                [email, "Nota independiente", "Lista especial", ""],
            ]
            source["dropdown_columns"] = [{"index": 2, "options": options}]
        mock_fetch.return_value = payload
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.participant_list.save()
        for track in ("all", "mentoras"):
            with self.subTest(track=track):
                response = self.client.get(reverse(
                    "admin_profiles_participants_track_sheet", args=[self.group.number, track],
                ))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["sheet_headers"][:4],
                                 ["Historial", "Email", "Notas", "Estatus"])
                self.assertEqual(response.context["sheet_rows"][0][2:4],
                                 ["Nota independiente", "Lista especial"])
                self.assertNotIn("Info", response.context["sheet_headers"])
                self.assertEqual(response.context["sheet_status_options"], options + ["Lista especial"])
                self.assertNotIn("No Continua PP", response.context["sheet_status_options"])
                self.participant_list.refresh_from_db()
                self.assertEqual(self.participant_list.google_sheet_tabs[0]["dropdown_columns"],
                                 [{"index": 3, "options": options}])
                self.assertEqual(self.participant_list.mentoras_sheet_rows[0][:2],
                                 ["Nota independiente", "Lista especial"])

    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_missing_google_cache_never_falls_back_to_legacy_info_workbook(self, mock_fetch):
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.participant_list.google_sheet_tabs = []
        self.participant_list.mentoras_sheet_rows[0][0] = "wrong legacy info"
        self.participant_list.save()
        mock_fetch.side_effect = RuntimeError("Google read unavailable")
        for track in ("all", "mentoras"):
            with self.subTest(track=track):
                response = self.client.get(reverse("admin_profiles_participants_track_sheet", args=[self.group.number, track]))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["sheet_headers"], [])
                self.assertEqual(response.context["sheet_rows"], [])
                self.assertContains(response, "Google sync incomplete.")
                self.assertContains(response, "Google read unavailable")
                self.assertNotContains(response, "wrong legacy info")

    @patch("applications.admin_profiles_views.ensure_google_spreadsheet_checkbox_columns")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_local_automated_checks_survive_refresh_without_adding_google_columns(
        self, mock_fetch, mock_update, mock_ensure,
    ):
        payload = self._linked_google_workbook_payload()
        for source in payload["tabs"][:2]:
            email = source["values"][1][5]
            source["values"] = [["Historial", "Estatus", "Notas", "Email"], ["", "NC - Personal", "", email]]
        mock_fetch.return_value = payload
        self.participant_list.mentoras_sheet_rows[0][11] = True
        self.participant_list.mentoras_sheet_rows[0][10] = True
        self.participant_list.mentoras_sheet_rows[0][13] = True
        self.participant_list.save()
        for _ in range(2):
            admin_profiles_views._sync_group_from_linked_google_sheet(
                group=self.group, participant_list=self.participant_list,
                sheet_url="https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
            )
            self.participant_list.refresh_from_db()
            display = admin_profiles_views._participant_google_tabs_for_display(self.participant_list)[0]
            self.assertEqual(display["headers"][:4], ["Historial", "Estatus", "Notas", "Email"])
            self.assertEqual(len(display["headers"]), 9)
            self.assertTrue(display["rows"][0][display["headers"].index("Capacitacion")])
            self.assertTrue(display["rows"][0][display["headers"].index("Encuesta inicial")])
            self.assertEqual(self.participant_list.google_sheet_tabs[0]["headers"], payload["tabs"][0]["values"][0])
            self.assertEqual(display["rows"][0][1:3], ["NC - Personal", ""])
        mock_ensure.assert_not_called()
        self.mock_status_columns.assert_not_called()
        self.assertEqual(mock_update.call_count, 2)  # Only history, no source checkbox columns.
        self.assertTrue(all("!A2:A2" in item["range"] for call in mock_update.call_args_list for item in call.args[1]))
        self.client.get(reverse("admin_profiles_participants"), {"group": self.group.number})
        self.participant_list.refresh_from_db()
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][11])

    @patch("applications.admin_profiles_views._fetch_wix_capacitacion_completed_emails")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values", return_value=2)
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_check_capacitacion_works_when_google_has_no_check_column(self, mock_fetch, mock_update, mock_wix):
        payload = self._linked_google_workbook_payload()
        for source in payload["tabs"][:2]:
            email = source["values"][1][5]
            source["values"] = [["Historial", "Estatus", "Notas", "Email"], ["", "Activa", "", email]]
        mock_fetch.return_value = payload
        mock_wix.return_value = (True, {"m1@example.com"}, "Wix scanned.")
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.participant_list.save()
        url = reverse("admin_profiles_participants_track_sheet", args=[self.group.number, "all"])
        response = self.client.post(url, {"action": "check_capacitacion"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.participant_list.refresh_from_db()
        tab = response.context["sheet_tabs"][0]
        self.assertTrue(tab["rows"][0][tab["headers"].index("Capacitacion")])
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][11])
        self.assertEqual(self.participant_list.google_sheet_tabs[0]["headers"], ["Historial", "Estatus", "Notas", "Email"])
        self.assertTrue(all("!A2:A2" in item["range"] for call in mock_update.call_args_list for item in call.args[1]))

    @patch("applications.admin_profiles_views.ensure_google_spreadsheet_checkbox_columns")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_writeback_failure_keeps_new_status_and_notes_instead_of_stale_rows(
        self, mock_fetch, mock_update, mock_ensure,
    ):
        payload = self._linked_google_workbook_payload()
        source = payload["tabs"][0]
        source["values"][0] = ["Historial", "Estatus", "# SC", "Notas", "#", "Nombre", "WhatsApp", "Email",
                               "Reside", "ID", "Nacionalidad", "Edad", "Acta", "Capacitación",
                               "Encuesta inicial", "W/C", "Encuesta final", "Certificación"]
        source["values"][1] = ["", "NC - Sin Respuesta", "1", "Revisar G16", 1, "Current name", "57", "m1@example.com",
                               "Colombia", "M1", "Colombiana", 35, False, False, False, False, False, False]
        mock_fetch.return_value = payload
        mock_update.side_effect = RuntimeError("Google write-back unavailable")
        self.participant_list.mentoras_sheet_rows[0][0] = "NC Personal"
        self.participant_list.mentoras_sheet_rows[0][1] = "No Continua PP"
        self.participant_list.save()
        response = self.client.post(reverse("admin_profiles_participants"), {
            "action": "sync_linked_google_sheet", "group": str(self.group.number),
            "google_sheet_url": "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][:2], ["Revisar G16", "NC - Sin Respuesta"])
        self.assertEqual(self.participant_list.google_sheet_tabs[0]["headers"][:4], ["Historial", "Estatus", "# SC", "Notas"])
        self.assertIn("was imported", self.participant_list.google_sheet_sync_error)
        self.assertIsNone(self.participant_list.google_sheet_last_synced_at)
        self.assertContains(response, "write-back did not complete")
        self.mock_verify_writeback.assert_not_called()
        sheet_response = self.client.get(reverse("admin_profiles_participants_track_sheet", args=[self.group.number, "all"]))
        self.assertContains(sheet_response, "Google sync incomplete.")
        self.assertEqual(sheet_response.context["sheet_rows"][0][1], "NC - Sin Respuesta")

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_refresh_cannot_report_success_if_google_history_readback_is_stale(self, mock_fetch, mock_update):
        payload = self._linked_google_workbook_payload()
        payload["tabs"][0]["values"][1][1] = "NC - Programa"
        for source in payload["tabs"][:2]:
            headers, row = source["values"]
            source["values"] = [[headers[-1]] + headers[:-1], [""] + row]
        mock_fetch.return_value = payload
        mock_update.return_value = 50  # A reported cell count is not proof of a written value.
        self.mock_verify_writeback.side_effect = self.real_verify_writeback
        response = self.client.post(reverse("admin_profiles_participants"), {
            "action": "sync_linked_google_sheet", "group": str(self.group.number),
            "google_sheet_url": "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
        }, follow=True)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][1], "NC - Programa")
        self.assertIsNone(self.participant_list.google_sheet_last_synced_at)
        self.assertIn("Historial write-back was not confirmed", self.participant_list.google_sheet_sync_error)
        self.assertContains(response, "Historial write-back was not confirmed")
        self.assertNotContains(response, "Synced Group 993 from")

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_named_checkbox_columns_win_over_reordered_boolean_positions(self, mock_fetch, mock_update):
        payload = self._linked_google_workbook_payload()
        tab = payload["tabs"][0]
        old_headers = list(tab["values"][0])
        old_row = list(tab["values"][1]) + [""]
        # The same ten checkbox fields, with Certificacion moved after both surveys.
        order = list(range(len(old_headers)))
        order.remove(12)
        order.insert(14, 12)
        tab["values"] = [[old_headers[i] for i in order], [old_row[i] for i in order]]
        tab["checkbox_column_indexes"] = list(range(9, 19))
        mock_fetch.return_value = payload
        admin_profiles_views._sync_group_from_linked_google_sheet(
            group=self.group, participant_list=self.participant_list,
            sheet_url="https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
        )
        self.participant_list.refresh_from_db()
        source_tab = self.participant_list.google_sheet_tabs[0]
        cert = next(item for item in source_tab["checkbox_columns"] if item["field"] == "certificacion")
        initial = next(item for item in source_tab["checkbox_columns"] if item["field"] == "encuesta_inicial")
        self.assertEqual(source_tab["headers"][cert["index"]].strip(), "Certificacion")
        self.assertEqual(source_tab["headers"][initial["index"]].strip(), "Encuesta inicial")

    def _linked_google_workbook_payload(self):
        mentora_row = [
            "Google info",
            "CP",
            99,
            "Mentora from Google",
            "M1",
            "m1@example.com",
            "+57",
            "Colombia",
            "30",
            True,
            False,
            True,
            True,
            True,
            True,
            True,
            True,
            True,
            True,
        ]
        emprendedora_row = [
            "Google info E",
            "CP",
            42,
            "Emprendedora from Google",
            "E1",
            "e1@example.com",
            "+57",
            "Colombia",
            "31",
            True,
            True,
            True,
            True,
            True,
            True,
            True,
            True,
            True,
        ]
        return {
            "spreadsheet_id": "linked-sheet-123",
            "title": "Group 993 Participants",
            "tabs": [
                {
                    "title": "Mentoras",
                    "sheet_id": 1,
                    "values": [admin_profiles_views.MENTORAS_HEADERS, mentora_row],
                },
                {
                    "title": "Emprendedoras",
                    "sheet_id": 2,
                    "values": [admin_profiles_views.EMPRENDEDORAS_HEADERS, emprendedora_row],
                },
                {
                    "title": "Notes",
                    "sheet_id": 3,
                    "values": [["Custom heading", "Owner"], ["Mirrored extra tab", "Admin"]],
                },
            ],
        }

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_refresh_all_syncs_every_linked_group_and_skips_unlinked_ones(
        self,
        mock_fetch_tabs,
        mock_update_values,
    ):
        mock_fetch_tabs.return_value = self._linked_google_workbook_payload()
        mock_update_values.return_value = 0
        self.participant_list.google_sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.participant_list.google_sheet_id = "linked-sheet-123"
        self.participant_list.save(update_fields=["google_sheet_url", "google_sheet_id", "updated_at"])

        other_group = FormGroup.objects.create(
            number=994,
            start_day=1,
            start_month="mayo",
            end_month="mayo",
            year=2026,
        )
        # No linked sheet on this one; the bulk refresh must leave it alone.
        GroupParticipantList.objects.create(group=other_group)

        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={"action": "sync_all_linked_google_sheets"},
        )

        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][3], "Mentora from Google")
        mock_fetch_tabs.assert_called_once()

        summary = admin_profiles_views._sync_all_linked_group_sheets()
        self.assertEqual([item["group_number"] for item in summary["synced"]], [993])
        self.assertEqual(summary["failed"], [])

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_refresh_all_historial_sees_newer_groups_in_one_pass(
        self,
        mock_fetch_tabs,
        mock_update_values,
    ):
        old_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        new_url = "https://docs.google.com/spreadsheets/d/linked-sheet-994/edit"
        self.participant_list.google_sheet_url = old_url
        self.participant_list.save(update_fields=["google_sheet_url", "updated_at"])
        newer_group = FormGroup.objects.create(
            number=994,
            start_day=1,
            start_month="mayo",
            end_month="mayo",
            year=2026,
        )
        # Group 994's saved rows are empty; only its Google Sheet has m1 as an
        # Emprendedora, so Group 993 only sees it if every sheet is read first.
        GroupParticipantList.objects.create(group=newer_group, google_sheet_url=new_url)
        newer_payload = self._linked_google_workbook_payload()
        newer_payload["tabs"][0]["values"] = [admin_profiles_views.MENTORAS_HEADERS]
        newer_payload["tabs"][1]["values"][1][5] = "m1@example.com"
        payloads = {old_url: self._linked_google_workbook_payload(), new_url: newer_payload}
        mock_fetch_tabs.side_effect = lambda url: payloads[url]
        mock_update_values.return_value = 0

        summary = admin_profiles_views._sync_all_linked_group_sheets()

        self.assertEqual([item["group_number"] for item in summary["synced"]], [993, 994])
        old_sheet_cells = [
            str(cell)
            for call in mock_update_values.call_args_list if call.args[0] == old_url
            for update in call.args[1]
            for row in update["values"]
            for cell in row
        ]
        self.assertTrue(any("G994 · Emprendedora" in cell for cell in old_sheet_cells))
        self.participant_list.refresh_from_db()
        self.assertIn("G994 · Emprendedora", self.participant_list.mentoras_sheet_rows[0][-1])

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_group_link_merges_checked_values_from_google_and_website(
        self,
        mock_fetch_tabs,
        mock_update_values,
    ):
        self.participant_list.mentoras_sheet_rows[0][10] = True
        self.participant_list.save(update_fields=["mentoras_sheet_rows", "updated_at"])
        mock_fetch_tabs.return_value = self._linked_google_workbook_payload()
        mock_update_values.return_value = 17
        sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"

        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "action": "save_google_sheet_link",
                "group": str(self.group.number),
                "google_sheet_url": sheet_url,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertEqual(self.participant_list.google_sheet_url, sheet_url)
        self.assertEqual(self.participant_list.google_sheet_id, "linked-sheet-123")
        self.assertEqual(len(self.participant_list.google_sheet_tabs), 3)
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][3], "Mentora from Google")
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][10])
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][11])
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][12])
        self.assertTrue(mock_update_values.called)
        written_ranges = {
            item["range"]
            for item in mock_update_values.call_args.args[1]
        }
        self.assertIn("'Mentoras'!J2:J2", written_ranges)
        self.assertIn("'Mentoras'!R2:R2", written_ranges)
        written_values = {
            item["range"]: item["values"]
            for item in mock_update_values.call_args.args[1]
        }
        self.assertEqual(written_values["'Mentoras'!L2:L2"], [[True]])
        self.assertEqual(written_values["'Mentoras'!M2:M2"], [[True]])

        response = self.client.get(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "all"],
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Notes")
        self.assertContains(response, "Mirrored extra tab")
        self.assertContains(response, "Google Sheet linked · edit participant data in Google")
        self.assertContains(response, "const sheetReadonly = true")

    def test_checkbox_push_never_clears_a_checked_google_value(self):
        google_row = list(self.participant_list.mentoras_sheet_rows[0])
        google_row.extend(
            [""] * (len(admin_profiles_views.MENTORAS_HEADERS) - len(google_row))
        )
        google_row[admin_profiles_views.MENTORAS_CAPACITACION_COL] = True
        tabs = [
            {
                "title": "G993 M",
                "track": "mentoras",
                "headers": list(admin_profiles_views.MENTORAS_HEADERS),
                "rows": [google_row],
                "email_index": admin_profiles_views.MENTORAS_EMAIL_COL,
                "checkbox_columns": [
                    {
                        "field": "capacitacion",
                        "index": admin_profiles_views.MENTORAS_CAPACITACION_COL,
                        "canonical_index": admin_profiles_views.MENTORAS_CAPACITACION_COL,
                    }
                ],
            }
        ]

        pushed_tabs, updates = admin_profiles_views._linked_google_checkbox_updates(
            self.participant_list,
            tabs,
        )

        self.assertTrue(
            pushed_tabs[0]["rows"][0][admin_profiles_views.MENTORAS_CAPACITACION_COL]
        )
        self.assertEqual(updates[0]["values"], [[True]])

    def test_duplicate_email_blank_row_does_not_clear_checked_state(self):
        checked_row = list(self.participant_list.mentoras_sheet_rows[0])
        checked_row.extend(
            [""] * (len(admin_profiles_views.MENTORAS_HEADERS) - len(checked_row))
        )
        blank_row = list(checked_row)
        checked_row[admin_profiles_views.MENTORAS_CAPACITACION_COL] = True
        blank_row[admin_profiles_views.MENTORAS_CAPACITACION_COL] = False
        cfg = admin_profiles_views._participant_track_sheet_configs()["mentoras"]

        state = admin_profiles_views._participant_checkbox_state_by_email(
            [checked_row, blank_row],
            cfg,
        )

        self.assertTrue(
            state["m1@example.com"][admin_profiles_views.MENTORAS_CAPACITACION_COL]
        )

    def test_acta_merge_preserves_checked_value_when_dropbox_status_is_false(self):
        row = list(self.participant_list.mentoras_sheet_rows[0])
        row.extend(
            [""] * (len(admin_profiles_views.MENTORAS_HEADERS) - len(row))
        )
        row[admin_profiles_views.MENTORAS_ACTA_COL] = True

        merged = admin_profiles_views._apply_contract_signed_to_rows(
            [row],
            email_col=admin_profiles_views.MENTORAS_EMAIL_COL,
            acta_col=admin_profiles_views.MENTORAS_ACTA_COL,
        )

        self.assertTrue(merged[0][admin_profiles_views.MENTORAS_ACTA_COL])

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_group_link_only_imports_tabs_matching_selected_group(
        self,
        mock_fetch_tabs,
        mock_update_values,
    ):
        payload = self._linked_google_workbook_payload()
        payload["tabs"][0]["title"] = "G993 M"
        payload["tabs"][1]["title"] = "G993 E"
        payload["tabs"][2]["title"] = "G993 Emparejamiento"

        other_mentoras = json.loads(json.dumps(payload["tabs"][0]))
        other_mentoras["title"] = "G994 M"
        other_mentoras["sheet_id"] = 4
        other_mentoras["values"][1][3] = "Wrong-group Mentora"
        other_mentoras["values"][1][5] = "wrong-m@example.com"
        other_emprendedoras = json.loads(json.dumps(payload["tabs"][1]))
        other_emprendedoras["title"] = "G994 E"
        other_emprendedoras["sheet_id"] = 5
        other_emprendedoras["values"][1][3] = "Wrong-group Emprendedora"
        other_emprendedoras["values"][1][5] = "wrong-e@example.com"
        other_pairing = {
            "title": "G994 Emparejamiento",
            "sheet_id": 6,
            "values": [["Mentora", "Emprendedora"], ["Wrong", "Group"]],
        }
        payload["tabs"].extend([other_mentoras, other_emprendedoras, other_pairing])
        mock_fetch_tabs.return_value = payload
        mock_update_values.return_value = 17

        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "action": "save_google_sheet_link",
                "group": str(self.group.number),
                "google_sheet_url": "https://docs.google.com/spreadsheets/d/multi-group/edit",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertEqual(
            [tab["title"] for tab in self.participant_list.google_sheet_tabs],
            ["G993 M", "G993 E", "G993 Emparejamiento"],
        )
        self.assertEqual(self.participant_list.mentoras_sheet_rows[0][5], "m1@example.com")
        self.assertEqual(self.participant_list.emprendedoras_sheet_rows[0][5], "e1@example.com")
        imported_blob = json.dumps(self.participant_list.google_sheet_tabs)
        self.assertNotIn("wrong-m@example.com", imported_blob)
        self.assertNotIn("wrong-e@example.com", imported_blob)
        written_ranges = {
            item["range"]
            for item in mock_update_values.call_args.args[1]
        }
        self.assertTrue(written_ranges)
        self.assertTrue(all("G993" in cell_range for cell_range in written_ranges))
        self.assertFalse(any("G994" in cell_range for cell_range in written_ranges))

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_link_uses_google_checkbox_validation_when_headers_are_custom(
        self,
        mock_fetch_tabs,
        mock_update_values,
    ):
        payload = self._linked_google_workbook_payload()
        mentoras_tab = payload["tabs"][0]
        headers = list(mentoras_tab["values"][0])
        checkbox_indexes = list(admin_profiles_views.MENTORAS_BOOLEAN_COLS)
        for position, column_index in enumerate(checkbox_indexes, start=1):
            headers[column_index] = f"Custom checkbox {position}"
        mentoras_tab["values"][0] = headers
        mentoras_tab["checkbox_column_indexes"] = checkbox_indexes
        mock_fetch_tabs.return_value = payload
        mock_update_values.return_value = len(checkbox_indexes)

        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "action": "save_google_sheet_link",
                "group": str(self.group.number),
                "google_sheet_url": "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        stored_mentoras_tab = self.participant_list.google_sheet_tabs[0]
        self.assertEqual(
            [item["index"] for item in stored_mentoras_tab["checkbox_columns"]],
            [index + 1 if index < 19 else index for index in checkbox_indexes],
        )
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][9])
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][11])

    @patch("applications.admin_profiles_views.ensure_google_spreadsheet_checkbox_columns")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_link_keeps_missing_automated_checks_on_website_only(
        self,
        mock_fetch_tabs,
        mock_update_values,
        mock_ensure_columns,
    ):
        payload = self._linked_google_workbook_payload()
        mentoras_tab = payload["tabs"][0]
        headers = list(mentoras_tab["values"][0])
        missing_indexes = [10, 13, 15, 16]
        for column_index in missing_indexes:
            headers[column_index] = f"Ordinary source column {column_index}"
        mentoras_tab["values"][0] = headers
        mentoras_tab["column_count"] = len(headers)
        mock_fetch_tabs.return_value = payload
        mock_update_values.return_value = 20
        mock_ensure_columns.return_value = len(missing_indexes)

        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "action": "save_google_sheet_link",
                "group": str(self.group.number),
                "google_sheet_url": "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
            },
        )

        self.assertEqual(response.status_code, 302)
        mock_ensure_columns.assert_not_called()
        self.participant_list.refresh_from_db()
        stored = self.participant_list.google_sheet_tabs[0]
        self.assertEqual(stored["headers"], ["Historial"] + headers[:-1])
        display = admin_profiles_views._participant_google_tabs_for_display(self.participant_list)[0]
        self.assertEqual(display["headers"], stored["headers"] + ["Encuesta inicial"])
        self.assertNotIn("Website", display["headers"])
        self.assertNotIn("Plazo extra", display["headers"])
        self.assertNotIn("Lanzamiento", display["headers"])

    @patch("applications.admin_profiles_views.ensure_google_spreadsheet_checkbox_columns")
    @patch("applications.drive_sync.delete_google_spreadsheet_columns")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_link_recognizes_enuesta_inicial_without_deleting_source_columns(
        self,
        mock_fetch_tabs,
        mock_update_values,
        mock_delete_columns,
        mock_ensure_columns,
    ):
        payload = self._linked_google_workbook_payload()
        mentoras_tab = payload["tabs"][0]
        headers = list(mentoras_tab["values"][0])
        headers[13] = "Enuesta inicial"
        headers.append("Encuesta inicial")
        mentoras_tab["values"][0] = headers
        mentoras_tab["values"][1].append(False)
        mentoras_tab["column_count"] = len(headers)
        mock_fetch_tabs.return_value = payload
        mock_update_values.return_value = 17
        mock_delete_columns.return_value = 1
        mock_ensure_columns.return_value = 0

        response = self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "action": "save_google_sheet_link",
                "group": str(self.group.number),
                "google_sheet_url": "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
            },
        )

        self.assertEqual(response.status_code, 302)
        mock_delete_columns.assert_not_called()
        mock_ensure_columns.assert_not_called()
        self.participant_list.refresh_from_db()
        stored = self.participant_list.google_sheet_tabs[0]
        stored_headers = stored["headers"]
        self.assertEqual(stored_headers, ["Historial"] + headers[:19] + headers[20:])
        self.assertEqual(stored_headers[14], "Enuesta inicial")
        initial = next(item for item in stored["checkbox_columns"] if item["field"] == "encuesta_inicial")
        self.assertEqual(initial["index"], 14)

    @patch("applications.admin_profiles_views._fetch_encuestas_emails_for_group")
    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_linked_encuesta_check_writes_checkbox_result_back_to_google(
        self,
        mock_fetch_tabs,
        mock_update_values,
        mock_fetch_encuestas,
    ):
        mock_fetch_tabs.return_value = self._linked_google_workbook_payload()
        mock_update_values.return_value = 17
        mock_fetch_encuestas.return_value = (
            True,
            {"m1@example.com"},
            "Encuesta inicial source scanned.",
        )
        sheet_url = "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit"
        self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "action": "save_google_sheet_link",
                "group": str(self.group.number),
                "google_sheet_url": sheet_url,
            },
        )

        response = self.client.post(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "all"],
            ),
            data={"action": "check_encuestas"},
        )

        self.assertEqual(response.status_code, 302)
        self.participant_list.refresh_from_db()
        self.assertTrue(self.participant_list.mentoras_sheet_rows[0][12])
        encuesta_writes = []
        for call in mock_update_values.call_args_list:
            for item in call.args[1]:
                if item["range"] == "'Mentoras'!M2:M2":
                    encuesta_writes.append(item["values"])
        self.assertIn([[True]], encuesta_writes)

    @patch("applications.admin_profiles_views.update_google_spreadsheet_values")
    @patch("applications.admin_profiles_views.fetch_google_spreadsheet_tabs")
    def test_linked_google_workbook_rejects_website_autosave(
        self,
        mock_fetch_tabs,
        mock_update_values,
    ):
        mock_fetch_tabs.return_value = self._linked_google_workbook_payload()
        mock_update_values.return_value = 17
        self.client.post(
            reverse("admin_profiles_participants"),
            data={
                "action": "save_google_sheet_link",
                "group": str(self.group.number),
                "google_sheet_url": "https://docs.google.com/spreadsheets/d/linked-sheet-123/edit",
            },
        )
        response = self.client.post(
            reverse(
                "admin_profiles_participants_track_sheet",
                args=[self.group.number, "all"],
            ),
            data={"action": "save_sheet", "mentoras_sheet_data": "[]", "emprendedoras_sheet_data": "[]"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 409)


class DropboxSignWebhookActaAutomationTests(TestCase):
    def _mentora_row(self, idx: int, email: str) -> list:
        return ["", "", idx, f"Mentora {idx}", f"M{idx}", email, "", "", "", False, False, False, False, False, False, False]

    def _emprendedora_row(self, idx: int, email: str) -> list:
        return ["", "", idx, f"Emprendedora {idx}", f"E{idx}", email, "", "", "", False, False, False, False, False, False]

    def test_acta_range_title_names_every_group_in_range(self):
        from applications.admin_profiles_views import (
            _dropbox_title_group_number,
            _dropbox_title_group_numbers,
        )

        self.assertEqual(
            _dropbox_title_group_numbers(
                "G16-18 Acta de compromiso programa mentoria - emprendedora"
            ),
            {16, 17, 18},
        )
        self.assertEqual(
            _dropbox_title_group_numbers(
                "G16–18 Acta de compromiso para ser Mentora"
            ),
            {16, 17, 18},
        )
        self.assertIsNone(_dropbox_title_group_number("G16-18 Acta de compromiso"))
        self.assertEqual(_dropbox_title_group_number("G18 Acta de compromiso"), 18)

    def test_range_title_scopes_emprendedora_by_email_within_named_groups(self):
        group_16 = FormGroup.objects.create(
            number=16,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
        )
        group_17 = FormGroup.objects.create(
            number=17,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
        )
        group_18 = FormGroup.objects.create(
            number=18,
            start_day=1,
            start_month="mayo",
            end_month="agosto",
            year=2026,
        )
        participant_16 = GroupParticipantList.objects.create(
            group=group_16,
            emprendedoras_sheet_rows=[self._emprendedora_row(1, "e16@example.com")],
        )
        participant_17 = GroupParticipantList.objects.create(
            group=group_17,
            emprendedoras_sheet_rows=[self._emprendedora_row(1, "e17@example.com")],
        )
        participant_18 = GroupParticipantList.objects.create(
            group=group_18,
            emprendedoras_sheet_rows=[self._emprendedora_row(1, "e18@example.com")],
        )

        payload = {
            "event": {
                "event_type": "signature_request_signed",
                "event_time": "1713744002",
                "event_hash": "nohash",
            },
            "signature_request": {
                "signature_request_id": "req-g16-18-e17",
                "title": "G16-18 Acta de compromiso programa mentoria - emprendedora",
                "signatures": [
                    {
                        "signer_email_address": "e17@example.com",
                        "status_code": "signed",
                    }
                ],
            },
        }
        response = self.client.post(
            reverse("dropbox_sign_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        participant_16.refresh_from_db()
        participant_17.refresh_from_db()
        participant_18.refresh_from_db()
        self.assertFalse(bool(participant_16.emprendedoras_sheet_rows[0][9]))
        self.assertTrue(bool(participant_17.emprendedoras_sheet_rows[0][9]))
        self.assertFalse(bool(participant_18.emprendedoras_sheet_rows[0][9]))
        event = DropboxSignWebhookEvent.objects.get(
            signature_request_id="req-g16-18-e17"
        )
        self.assertIn("Scope=E17", event.process_note)
        self.assertIn("Matched group in title range by", event.process_note)

    @override_settings(DROPBOX_SIGN_API_KEY="test-key")
    def test_passive_check_ignores_other_group_range_titles(self):
        from applications.management.commands.reconcile_dropbox_sign_bulk import (
            Command,
            SignatureRequestLite,
        )

        target_group = FormGroup.objects.create(
            number=18,
            start_day=1,
            start_month="mayo",
            end_month="agosto",
            year=2026,
        )
        participant_list = GroupParticipantList.objects.create(
            group=target_group,
            mentoras_sheet_rows=[self._mentora_row(1, "target@example.com")],
        )
        requests = [
            SignatureRequestLite(
                signature_request_id="wrong-group-request",
                bulk_send_job_id="wrong-job",
                title="G16-17 Acta de compromiso",
                created_at=None,
                signer_emails=["target@example.com"],
                signed_emails=["target@example.com"],
            ),
            SignatureRequestLite(
                signature_request_id="target-group-request",
                bulk_send_job_id="target-job",
                title="G16-18 Acta de compromiso",
                created_at=None,
                signer_emails=["target@example.com"],
                signed_emails=["target@example.com"],
            ),
        ]
        output = StringIO()
        with patch.object(Command, "_fetch_signature_requests", return_value=requests), patch.object(
            Command,
            "_fetch_signature_requests_from_bulk_jobs",
            return_value=[],
        ):
            call_command(
                "reconcile_dropbox_sign_bulk",
                group=18,
                track="M",
                stdout=output,
            )

        participant_list.refresh_from_db()
        self.assertTrue(bool(participant_list.mentoras_sheet_rows[0][9]))
        status = ParticipantEmailStatus.objects.get(email="target@example.com")
        self.assertEqual(status.contract_signature_request_id, "target-group-request")
        self.assertIn("M:title-group-match", output.getvalue())
        self.assertIn("skipped_not_target:1", output.getvalue())

    @override_settings(DROPBOX_SIGN_API_KEY="test-key")
    def test_check_acta_accepts_shared_g16_18_titles_for_both_tracks(self):
        from applications.management.commands.reconcile_dropbox_sign_bulk import (
            Command,
            SignatureRequestLite,
        )

        participant_lists = {}
        requests = []
        emprendedora_title = (
            "G16-18 Acta de compromiso programa mentoria - emprendedora"
        )
        mentora_title = "G16-18 Acta de compromiso para ser Mentora"
        for group_num in (16, 17, 18):
            group = FormGroup.objects.create(
                number=group_num,
                start_day=1,
                start_month="abril",
                end_month="agosto",
                year=2026,
            )
            participant_lists[group_num] = GroupParticipantList.objects.create(
                group=group,
                emprendedoras_sheet_rows=[
                    self._emprendedora_row(1, f"e{group_num}@example.com")
                ],
                mentoras_sheet_rows=[
                    self._mentora_row(1, f"m{group_num}@example.com")
                ],
            )
            requests.extend(
                [
                    SignatureRequestLite(
                        signature_request_id=f"req-e-{group_num}",
                        bulk_send_job_id="shared-e-job",
                        title=emprendedora_title,
                        created_at=None,
                        signer_emails=[f"e{group_num}@example.com"],
                        signed_emails=[f"e{group_num}@example.com"],
                    ),
                    SignatureRequestLite(
                        signature_request_id=f"req-m-{group_num}",
                        bulk_send_job_id="shared-m-job",
                        title=mentora_title,
                        created_at=None,
                        signer_emails=[f"m{group_num}@example.com"],
                        signed_emails=[f"m{group_num}@example.com"],
                    ),
                ]
            )

        for group_num in (16, 17, 18):
            output = StringIO()
            with patch.object(
                Command,
                "_fetch_signature_requests",
                return_value=requests,
            ), patch.object(
                Command,
                "_fetch_signature_requests_from_bulk_jobs",
                return_value=[],
            ):
                call_command(
                    "reconcile_dropbox_sign_bulk",
                    group=group_num,
                    track="both",
                    stdout=output,
                )
            self.assertIn("E:title-group-match", output.getvalue())
            self.assertIn("M:title-group-match", output.getvalue())

        for participant_list in participant_lists.values():
            participant_list.refresh_from_db()
            self.assertTrue(bool(participant_list.emprendedoras_sheet_rows[0][9]))
            self.assertTrue(bool(participant_list.mentoras_sheet_rows[0][9]))

    @override_settings(DROPBOX_SIGN_API_KEY="test-key")
    def test_shared_email_is_marked_only_in_the_track_named_by_title(self):
        from applications.management.commands.reconcile_dropbox_sign_bulk import (
            Command,
            SignatureRequestLite,
        )

        group = FormGroup.objects.create(
            number=16,
            start_day=1,
            start_month="abril",
            end_month="agosto",
            year=2026,
        )
        participant_list = GroupParticipantList.objects.create(
            group=group,
            emprendedoras_sheet_rows=[
                self._emprendedora_row(1, "shared@example.com")
            ],
            mentoras_sheet_rows=[self._mentora_row(1, "shared@example.com")],
        )
        requests = [
            SignatureRequestLite(
                signature_request_id="req-e-shared",
                bulk_send_job_id="shared-e-job",
                title=(
                    "G16-18 Acta de compromiso programa mentoria - emprendedora"
                ),
                created_at=None,
                signer_emails=["shared@example.com"],
                signed_emails=["shared@example.com"],
            )
        ]

        with patch.object(
            Command,
            "_fetch_signature_requests",
            return_value=requests,
        ), patch.object(
            Command,
            "_fetch_signature_requests_from_bulk_jobs",
            return_value=[],
        ):
            call_command(
                "reconcile_dropbox_sign_bulk",
                group=16,
                track="both",
            )

        participant_list.refresh_from_db()
        self.assertTrue(bool(participant_list.emprendedoras_sheet_rows[0][9]))
        self.assertFalse(bool(participant_list.mentoras_sheet_rows[0][9]))

    def test_emprendedora_title_with_group_marks_only_signed_rows(self):
        group = FormGroup.objects.create(
            number=950,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
        )
        plist = GroupParticipantList.objects.create(
            group=group,
            emprendedoras_sheet_rows=[
                self._emprendedora_row(1, "e1@example.com"),
                self._emprendedora_row(2, "e2@example.com"),
            ],
        )

        payload = {
            "event": {
                "event_type": "signature_request_signed",
                "event_time": "1713744000",
                "event_hash": "nohash",
            },
            "signature_request": {
                "signature_request_id": "req-e-950",
                "title": "Acta de compromiso programa mentoria - emprendedora G950",
                "signatures": [
                    {"signer_email_address": "e1@example.com", "status_code": "signed"},
                    {"signer_email_address": "e2@example.com", "status_code": "awaiting_signature"},
                ],
            },
        }
        response = self.client.post(
            reverse("dropbox_sign_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        plist.refresh_from_db()
        self.assertTrue(bool(plist.emprendedoras_sheet_rows[0][9]))
        self.assertFalse(bool(plist.emprendedoras_sheet_rows[1][9]))

        status_1 = ParticipantEmailStatus.objects.filter(email="e1@example.com").first()
        status_2 = ParticipantEmailStatus.objects.filter(email="e2@example.com").first()
        self.assertIsNotNone(status_1)
        self.assertTrue(status_1.contract_signed)
        self.assertTrue((status_2 is None) or (not status_2.contract_signed))

    def test_mentora_title_matches_group_by_exact_participant_email_list(self):
        target_group = FormGroup.objects.create(
            number=951,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
        )
        other_group = FormGroup.objects.create(
            number=952,
            start_day=1,
            start_month="abril",
            end_month="abril",
            year=2026,
        )
        target = GroupParticipantList.objects.create(
            group=target_group,
            mentoras_sheet_rows=[
                self._mentora_row(1, "m1@example.com"),
                self._mentora_row(2, "m2@example.com"),
            ],
        )
        other = GroupParticipantList.objects.create(
            group=other_group,
            mentoras_sheet_rows=[
                self._mentora_row(1, "m1@example.com"),
            ],
        )

        payload = {
            "event": {
                "event_type": "signature_request_signed",
                "event_time": "1713744001",
                "event_hash": "nohash",
            },
            "signature_request": {
                "signature_request_id": "req-m-951",
                "title": "Acta de compromiso para ser Mentora",
                "signatures": [
                    {"signer_email_address": "m1@example.com", "status_code": "signed"},
                    {"signer_email_address": "m2@example.com", "status_code": "awaiting_signature"},
                ],
            },
        }
        response = self.client.post(
            reverse("dropbox_sign_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        target.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(bool(target.mentoras_sheet_rows[0][9]))
        self.assertFalse(bool(target.mentoras_sheet_rows[1][9]))
        self.assertFalse(bool(other.mentoras_sheet_rows[0][9]))

        event = DropboxSignWebhookEvent.objects.filter(signature_request_id="req-m-951").first()
        self.assertIsNotNone(event)
        self.assertIn("Scope=M951", (event.process_note or ""))
