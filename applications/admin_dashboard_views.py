import io
import logging
import math
import os
import re
import threading
import textwrap
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from functools import lru_cache

from babel import Locale
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import DatabaseError, connection as db_connection
from django.db.models import Avg, Count, Min, Prefetch, Q, Sum
from django.db.models.functions import TruncDay, TruncMonth, TruncWeek
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape, linebreaks
from django.views.decorators.http import require_POST

from .admin_views import (
    _deduplicated_application_counts,
    _group_label_for_number,
    _load_database_encuestas_grid,
    _month_name_to_number,
)
from .application_review import (
    DOCUMENT_SLUGS,
    EMAIL_SLUGS,
    IDEA_SLUGS,
    PHONE_SLUGS,
    group_cohort_key,
    group_cohort_label,
    phone_venture_reapplication_leads,
    possible_venture_reapplication_matches,
    venture_idea_submissions_by_cohort,
    venture_reapplication_matches,
)
from .models import (
    Answer,
    Application,
    ApplicationDraft,
    DropboxSignWebhookEvent,
    FormDefinition,
    FormGroup,
    GradingJob,
    GroupParticipantList,
    HistoricalGroupImport,
    ImpactSurveySnapshot,
    PairingJob,
    ParticipantSheetVersion,
    Question,
    WebsiteTrafficVisit,
)
from .meta_marketing import (
    MetaMarketingClient,
    ZernioMarketingClient,
    campaign_rows,
    default_date_range,
    load_meta_marketing_config,
    load_zernio_marketing_config,
    parse_iso_date as parse_meta_iso_date,
    summarize_ad_insights,
    summarize_instagram_insights,
    zernio_account_id as get_zernio_account_id,
    zernio_account_label,
)
from .participant_statuses import (
    PARTICIPANT_STATUS_CHOICES,
    PARTICIPANT_STATUS_COLORS,
    PARTICIPANT_STATUS_DROPPED_OUT,
    PARTICIPANT_STATUS_GRADUATION_ELIGIBLE,
    PARTICIPANT_STATUS_GRADUATED,
    PARTICIPANT_STATUS_NOT_STARTED,
    PARTICIPANT_STATUS_SHEET_LABELS,
    PARTICIPANT_STATUS_STARTED,
    normalize_participant_status,
)
from .traffic import BOGOTA_TIMEZONE

GROUP_SLUG_RE = re.compile(r"^G(?P<num>\d+)_")
IMPACT_EMAIL_HEADERS = {"email", "correo", "correoelectronico", "mail"}
IMPACT_EMAIL_TOKENS = ("email", "correo")
IMPACT_TIMESTAMP_HEADERS = {
    "timestamp",
    "marcatemporal",
    "fecha",
    "fechadeenvio",
    "submittedat",
    "submissiondate",
    "createdat",
    "date",
}
IMPACT_METADATA_HEADERS = {
    "timestamp",
    "marcatemporal",
    "fecha",
    "fechadeenvio",
    "submittedat",
    "submissiondate",
    "createdat",
    "date",
    "email",
    "correo",
    "correoelectronico",
    "mail",
    "name",
    "nombre",
    "full_name",
    "fullname",
    "id",
    "applicationid",
    "applicacionid",
    "telefono",
    "phone",
    "whatsapp",
    "group",
    "grupo",
    "groupnumber",
    "numerodegrupo",
    "seleccionatugrupo",
    "seleccionagrupo",
}
IMPACT_GROUP_HEADERS = {
    "group",
    "grupo",
    "groupnumber",
    "numerodegrupo",
    "seleccionatugrupo",
    "seleccionagrupo",
}
IMPACT_GROUP_HEADER_TOKENS = ("grupo", "group")

DEFAULT_INCOMPLETE_REMINDER_SUBJECT = "Recuerda completar tu aplicación — {{ group_label }}"
DEFAULT_INCOMPLETE_REMINDER_BODY = """{{ greeting }}

Vimos que comenzaste {{ form_name }}, pero todavía no has enviado tu aplicación.

Puedes continuar desde donde la dejaste usando este enlace:
{{ resume_url }}

Si ya no deseas continuar, puedes ignorar este mensaje.

Con cariño,
Club Emprendo"""
INCOMPLETE_REMINDER_PLACEHOLDERS = (
    "greeting",
    "applicant_name",
    "group_label",
    "form_name",
    "resume_url",
)
IMPACT_NPS_HEADER_TOKENS = (
    "nps",
    "recommend",
    "recomend",
    "recomiend",
    "probabilidad",
    "probable",
)
IMPACT_NPS_CONTEXT_HEADER_TOKENS = (
    "amiga",
    "amigo",
    "friend",
    "likely",
    "probable",
    "probabilidad",
    "programa",
    "program",
    "mentoria",
    "mentorship",
    "clubemprendo",
)
IMPACT_NPS_EXCLUDE_HEADER_TOKENS = (
    "cambiar",
    "cambio",
    "change",
    "comentario",
    "feedback",
    "mejorar",
    "sugerencia",
)
IMPACT_WELLBEING_HEADER_TOKENS = (
    "satisfechacontuvida",
    "satisfechaconlavida",
    "satisfechaconmivida",
    "vidaengeneral",
    "calidaddevida",
    "qualityoflife",
    "lifesatisfaction",
    "satisfactionwithlife",
)
IMPACT_WELLBEING_EXCLUDE_HEADER_TOKENS = (
    "financ",
    "ingreso",
    "ingresos",
    "ventas",
    "negocio",
    "emprendimiento",
    "contabilidad",
    "salario",
)
PARTICIPANT_TRACK_CONFIGS = {
    "e": {
        "label": "Emprendedoras",
        "short_label": "E",
        "rows_field": "emprendedoras_sheet_rows",
        "email_col": 5,
        "document_col": 4,
        "status_col": 1,
        "country_col": 7,
        "progress_cols": (9, 10, 11, 12, 13, 14),
        "acta_col": 9,
        "website_col": 10,
        "capacitacion_col": 11,
        "certificacion_col": 12,
        "initial_survey_col": 13,
        "final_survey_col": 14,
    },
    "m": {
        "label": "Mentoras",
        "short_label": "M",
        "rows_field": "mentoras_sheet_rows",
        "email_col": 5,
        "document_col": 4,
        "status_col": 1,
        "country_col": 7,
        "progress_cols": (9, 10, 11, 12, 13, 14),
        "acta_col": 9,
        "website_col": 10,
        "capacitacion_col": 11,
        "certificacion_col": 12,
        "initial_survey_col": 13,
        "final_survey_col": 14,
    },
}
IMPACT_COUNTRY_ALIASES = {
    "ar": "Argentina",
    "argentina": "Argentina",
    "bo": "Bolivia",
    "bolivia": "Bolivia",
    "br": "Brasil",
    "brasil": "Brasil",
    "brazil": "Brasil",
    "ca": "Canadá",
    "canada": "Canadá",
    "chile": "Chile",
    "cl": "Chile",
    "co": "Colombia",
    "colombia": "Colombia",
    "costa rica": "Costa Rica",
    "cr": "Costa Rica",
    "cu": "Cuba",
    "cuba": "Cuba",
    "do": "República Dominicana",
    "dominican republic": "República Dominicana",
    "dr": "República Dominicana",
    "rd": "República Dominicana",
    "republica dominicana": "República Dominicana",
    "ec": "Ecuador",
    "ecuador": "Ecuador",
    "el salvador": "El Salvador",
    "salvador": "El Salvador",
    "sv": "El Salvador",
    "gt": "Guatemala",
    "guatemala": "Guatemala",
    "hn": "Honduras",
    "honduras": "Honduras",
    "mexico": "México",
    "mx": "México",
    "ni": "Nicaragua",
    "nicaragua": "Nicaragua",
    "pa": "Panamá",
    "panama": "Panamá",
    "paraguay": "Paraguay",
    "pe": "Perú",
    "peru": "Perú",
    "pr": "Puerto Rico",
    "puerto rico": "Puerto Rico",
    "py": "Paraguay",
    "uy": "Uruguay",
    "uruguay": "Uruguay",
    "ve": "Venezuela",
    "venezuela": "Venezuela",
    "ee uu": "Estados Unidos",
    "eeuu": "Estados Unidos",
    "estados unidos": "Estados Unidos",
    "united states": "Estados Unidos",
    "united states of america": "Estados Unidos",
    "us": "Estados Unidos",
    "usa": "Estados Unidos",
    "es": "España",
    "espana": "España",
    "spain": "España",
    "de": "Alemania",
    "alemania": "Alemania",
    "germany": "Alemania",
    "fr": "Francia",
    "france": "Francia",
    "francia": "Francia",
    "it": "Italia",
    "italia": "Italia",
    "italy": "Italia",
    "pt": "Portugal",
    "portugal": "Portugal",
    "gb": "Reino Unido",
    "reino unido": "Reino Unido",
    "uk": "Reino Unido",
    "united kingdom": "Reino Unido",
    "be": "Bélgica",
    "belgica": "Bélgica",
    "belgium": "Bélgica",
    "ch": "Suiza",
    "switzerland": "Suiza",
    "suiza": "Suiza",
    "holanda": "Países Bajos",
    "netherlands": "Países Bajos",
    "nl": "Países Bajos",
    "paises bajos": "Países Bajos",
    "au": "Australia",
    "australia": "Australia",
    "nz": "Nueva Zelanda",
    "nueva zelanda": "Nueva Zelanda",
    "new zealand": "Nueva Zelanda",
    "sudafrica": "Sudáfrica",
    "south africa": "Sudáfrica",
    "za": "Sudáfrica",
    "dominicana": "República Dominicana",
    "r dominicana": "República Dominicana",
    "rep dominicana": "República Dominicana",
    "republica dominicana rd": "República Dominicana",
}
IMPACT_SURVEY_SECTIONS = [
    {
        "kind": "emprendedoras",
        "title": "Initial checkpoint - Emprendedoras",
        "sheet_url_name": "admin_database_encuestas_sheet",
        "track": "e",
        "stage": "initial",
        "short_label": "E inicial",
        "color": "#3B82F6",
    },
    {
        "kind": "emprendedoras_final",
        "title": "Final checkpoint - Emprendedoras",
        "sheet_url_name": "admin_database_encuestas_final_sheet",
        "track": "e",
        "stage": "final",
        "short_label": "E final",
        "color": "#14B8A6",
    },
    {
        "kind": "mentoras",
        "title": "Initial checkpoint - Mentoras",
        "sheet_url_name": "admin_database_encuestas_mentoras_sheet",
        "track": "m",
        "stage": "initial",
        "short_label": "M inicial",
        "color": "#8B5CF6",
    },
    {
        "kind": "mentoras_final",
        "title": "Final checkpoint - Mentoras",
        "sheet_url_name": "admin_database_encuestas_mentoras_final_sheet",
        "track": "m",
        "stage": "final",
        "short_label": "M final",
        "color": "#F59E0B",
    },
]
logger = logging.getLogger(__name__)

IMPACT_CACHE_SECONDS = max(60, int(os.getenv("IMPACT_DASHBOARD_CACHE_SECONDS", "300")))
IMPACT_STALE_CACHE_SECONDS = max(
    IMPACT_CACHE_SECONDS,
    int(os.getenv("IMPACT_DASHBOARD_STALE_CACHE_SECONDS", "86400")),
)


def _parse_iso_date(raw: str | None) -> date | None:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _safe_int(raw: str | None, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(raw or "")
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _is_truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _track_from_slug(slug: str) -> str:
    s = (slug or "").upper()
    if "E_A1" in s or "E_A2" in s:
        return "E"
    if "M_A1" in s or "M_A2" in s:
        return "M"
    return "Other"


def _group_number_from_slug(slug: str) -> int | None:
    match = GROUP_SLUG_RE.match((slug or "").strip().upper())
    if not match:
        return None
    try:
        return int(match.group("num"))
    except (TypeError, ValueError):
        return None


def _pct(part: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round((part / total) * 100, 1)


def _rate(part: int, total: int) -> float:
    return _pct(part, total)


def _metric_email(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    raw = raw.strip("<>[](){}\"'").rstrip(".,;:")
    if "@" not in raw:
        return ""
    return raw


def _impact_group_label(group_number: int | None, group_map: dict[int, FormGroup] | None = None) -> str:
    if group_number is None:
        return "No group"
    try:
        return _group_label_for_number(int(group_number), group_map)
    except Exception:
        return f"Group {int(group_number)}"


def _impact_group_label_starts_with_group(group_number: int | None, group_map: dict[int, FormGroup] | None = None) -> bool:
    return _impact_group_label(group_number, group_map).strip().lower().startswith("group")


def _metric_cell(row: list, index: int | None) -> str:
    if index is None or index < 0 or index >= len(row):
        return ""
    return str(row[index] or "").strip()


def _country_key(value: str | None) -> str:
    raw = unicodedata.normalize("NFKD", str(value or "").strip().casefold())
    without_accents = "".join(char for char in raw if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", without_accents).strip()


@lru_cache(maxsize=1)
def _impact_country_aliases() -> dict[str, str]:
    aliases = dict(IMPACT_COUNTRY_ALIASES)
    spanish = Locale.parse("es")
    english = Locale.parse("en")
    for territory_code, spanish_name in spanish.territories.items():
        code = str(territory_code or "").strip().upper()
        if len(code) != 2 or not code.isalpha():
            continue
        canonical = str(spanish_name or "").strip()
        if not canonical:
            continue
        aliases[_country_key(code)] = canonical
        aliases[_country_key(canonical)] = canonical
        english_name = str(english.territories.get(code) or "").strip()
        if english_name:
            aliases[_country_key(english_name)] = canonical
    return aliases


def _canonical_country(value: str | None) -> str:
    key = _country_key(value)
    if not key or key in {"n a", "na", "none", "sin pais", "unknown"}:
        return "Sin país"
    known = _impact_country_aliases().get(key)
    if known:
        return known
    return "País por revisar"


def _metric_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    raw = str(value or "").strip().lower()
    return raw in {"1", "true", "yes", "checked", "on", "x", "✓"}


def _parse_metric_number(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    raw = str(value or "").strip()
    if not raw:
        return None
    match = re.search(r"-?\d+(?:[\.,]\d+)?", raw)
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", "."))
    except ValueError:
        return None


def _status_label(raw_status: str | None) -> str:
    status = normalize_participant_status(raw_status)
    return status or "Sin estatus"


def _status_counts_to_rows(status_counts: dict[str, int]) -> list[dict]:
    return [
        {
            "status": status,
            "label": PARTICIPANT_STATUS_SHEET_LABELS.get(status, status),
            "count": count,
        }
        for status, count in sorted(status_counts.items(), key=lambda item: (-item[1], item[0]))
    ]


# Impact status rules (per leadership):
# - Selected: any row on a group's Participants sheet, except the two statuses below.
# - Started in finished groups: Activa, Graduada and all three NC dropout statuses.
# - Lost from a group: NC - Personal, NC - Programa, NC - Sin Respuesta.
# - Siguiente grupo / Cambio de grupo are not counted in the group at all.
IMPACT_STATUS_EXCLUDED = {"SG", "CG"}
IMPACT_STATUS_STARTED = set(PARTICIPANT_STATUS_STARTED)
IMPACT_STATUS_ACTIVE = {"A"}

IMPACT_STATUS_DESCRIPTIONS = {
    "NFA": "Selected, but did not sign the Acta (participation agreement). Did not start.",
    "NC": "Selected, but did not complete the online training. Did not start.",
    "NCP": "Started, then left because of problems with the program. Counted as dropped out.",
    "NCPP": "Started, then left for personal reasons. Counted as dropped out.",
    "NCSR": "Started, then stopped responding. Counted as dropped out.",
    "SG": "Held for a later group. Not counted in this group.",
    "CG": "Moved to another group. Not counted in this group.",
    "CP": "Changed partner. Selected; not counted as started or dropped out.",
    "D/NC": "Difficult to reach. Selected; not counted as started or dropped out.",
    "E": "Excellent / testimonial. Selected; not counted as started or dropped out.",
    "G": "Completed the program. Counted as started and graduated.",
    "A": "Started the program. Counts toward Still active only in a currently running group.",
}


def _participant_status_key() -> list[dict]:
    return [
        {
            "code": code,
            "label": PARTICIPANT_STATUS_SHEET_LABELS.get(code, label),
            "description": IMPACT_STATUS_DESCRIPTIONS.get(code, label),
        }
        for code, label in PARTICIPANT_STATUS_CHOICES
    ]


def _metric_identity(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def _impact_phone(value: str | None) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 12 and digits.startswith("57"):
        digits = digits[2:]
    return digits if len(digits) >= 10 and len(set(digits)) > 1 else ""


def _impact_identity_tokens(*, email: str = "", document: str = "", phone: str = "") -> set[tuple[str, str]]:
    tokens = set()
    normalized_email = _metric_email(email)
    normalized_document = _metric_identity(document)
    normalized_phone = _impact_phone(phone)
    if normalized_email:
        tokens.add(("email", normalized_email))
    if len(normalized_document) >= 4:
        tokens.add(("document", normalized_document))
    if normalized_phone:
        tokens.add(("phone", normalized_phone))
    return tokens


def _impact_application_tokens(app: Application) -> set[tuple[str, str]]:
    answers = {
        str(answer.question.slug or "").strip().lower(): str(answer.value or "").strip()
        for answer in getattr(app, "impact_identity_answers", [])
    }
    email = next((answers[slug] for slug in EMAIL_SLUGS if answers.get(slug)), "") or app.email
    document = next((answers[slug] for slug in DOCUMENT_SLUGS if answers.get(slug)), "")
    phone = next((answers[slug] for slug in PHONE_SLUGS if answers.get(slug)), "")
    return _impact_identity_tokens(email=email, document=document, phone=phone)


def _impact_application_people(apps: list[Application]) -> tuple[dict[int, int], dict[tuple[str, str], int]]:
    """Link application records when any saved email, document or WhatsApp matches."""
    parents = list(range(len(apps)))
    owners = {}

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    tokens_by_app = []
    for index, app in enumerate(apps):
        tokens = _impact_application_tokens(app)
        tokens_by_app.append(tokens)
        for token in tokens:
            if token in owners:
                parents[root(index)] = root(owners[token])
            else:
                owners[token] = index
    component_id = {}
    for index, app in enumerate(apps):
        component = root(index)
        component_id[component] = min(component_id.get(component, app.id), app.id)
    person_by_app = {app.id: component_id[root(index)] for index, app in enumerate(apps)}
    lookup = {
        token: person_by_app[app.id]
        for app, tokens in zip(apps, tokens_by_app)
        for token in tokens
    }
    return person_by_app, lookup


def _impact_record_applicant_ids(record: dict, lookup: dict[tuple[str, str], int]) -> set[int]:
    tokens = _impact_identity_tokens(
        email=record.get("email") or "",
        document=record.get("document_id") or "",
        phone=record.get("whatsapp") or "",
    )
    return {lookup[token] for token in tokens if token in lookup}


def _impact_historical_group_numbers() -> set[int]:
    try:
        return {
            int(number)
            for number in HistoricalGroupImport.objects.filter(
                status=HistoricalGroupImport.STATUS_IMPORTED,
                group__isnull=False,
            ).values_list("group__number", flat=True)
            if number is not None
        }
    except Exception:
        # Keep the dashboard usable during a rolling deploy before the
        # historical-import migration is available on every process.
        return set()


def _impact_group_is_program(
    group: FormGroup | None,
    historical_group_numbers: set[int] | None = None,
) -> bool:
    if not group or getattr(group, "number", None) is None:
        return False
    # Impact reports finished groups; ongoing groups are reference data only.
    return _impact_group_is_completed(group)


def _impact_group_is_completed(group: FormGroup | None, *, as_of: date | None = None) -> bool:
    """Return whether a numbered group has reached the end of its program window."""
    if not group:
        return False
    month_number = _month_name_to_number(getattr(group, "end_month", ""))
    try:
        end_year = int(getattr(group, "end_year", None) or getattr(group, "year", 0) or 0)
    except (TypeError, ValueError):
        return False
    if not month_number or not end_year:
        return False
    today = as_of or timezone.localdate()
    # A group remains active throughout its configured ending month.
    return (end_year, int(month_number)) < (today.year, today.month)


def _impact_group_start_date(group: FormGroup | None) -> date | None:
    if not group:
        return None
    month_number = _month_name_to_number(getattr(group, "start_month", ""))
    try:
        year = int(getattr(group, "year", 0) or 0)
        day = int(getattr(group, "start_day", 1) or 1)
        if not month_number or not year:
            return None
        return date(year, int(month_number), day)
    except (TypeError, ValueError):
        return None


def _participant_person_key(
    *,
    email: str,
    document_id: str,
    group_number: int | None,
    track_key: str,
    row_token: str,
) -> str:
    if email:
        return f"email:{email}"
    normalized_document = _metric_identity(document_id)
    if normalized_document:
        return f"id:{normalized_document}"
    # Do not merge different people solely because they share a name.
    return f"record:{group_number}:{track_key}:{row_token}"


def _dedupe_participant_records(records: list[dict]) -> list[dict]:
    """Collapse duplicate copies of the same person in one numbered group and role."""
    deduped: dict[tuple, dict] = {}
    for record in records:
        key = record.get("participation_key") or (
            record.get("group_number"),
            record.get("track"),
            record.get("person_key"),
        )
        current = deduped.get(key)
        if current is None:
            deduped[key] = dict(record)
            continue
        for flag in (
            "started",
            "graduated",
            "acta",
            "website",
            "capacitacion",
            "certificacion",
            "initial_survey",
            "final_survey",
        ):
            current[flag] = bool(current.get(flag) or record.get(flag))
        if current.get("status") == "Sin estatus" and record.get("status") != "Sin estatus":
            current["status"] = record.get("status")
        if current.get("country") == "Sin país" and record.get("country") != "Sin país":
            current["country"] = record.get("country")
    return list(deduped.values())


def _track_key_from_slug(slug: str) -> str:
    track = _track_from_slug(slug)
    if track == "E":
        return "e"
    if track == "M":
        return "m"
    return "other"


def _normalized_header_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def _non_empty_rows(rows: list[list[str]]) -> list[list[str]]:
    out: list[list[str]] = []
    for row in rows:
        if any(str(cell or "").strip() for cell in row):
            out.append(row)
    return out


def _safe_row_value(row: list[str], index: int | None) -> str:
    if index is None:
        return ""
    if index < 0 or index >= len(row):
        return ""
    return str(row[index] or "").strip()


def _is_nps_header(normalized_header: str) -> bool:
    if not any(token in normalized_header for token in IMPACT_NPS_HEADER_TOKENS):
        return False
    if any(token in normalized_header for token in IMPACT_NPS_EXCLUDE_HEADER_TOKENS):
        return False
    if "nps" in normalized_header:
        return True
    has_recommend_token = any(
        token in normalized_header for token in ("recommend", "recomend", "recomiend")
    )
    has_context_token = any(
        token in normalized_header for token in IMPACT_NPS_CONTEXT_HEADER_TOKENS
    )
    return has_recommend_token and has_context_token


def _find_header_index(
    headers: list[str],
    exact_keys: set[str],
    contains_tokens: tuple[str, ...] = (),
) -> int | None:
    for idx, header in enumerate(headers):
        normalized = _normalized_header_key(header)
        if normalized in exact_keys:
            return idx
        if contains_tokens and any(token in normalized for token in contains_tokens):
            return idx
    return None


def _metric_group_number(value: str | None) -> int | None:
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    match = re.search(r"(?:^|\b)(?:g(?:roup|rupo)?\s*)?(\d+)(?:\b|$)", raw)
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None


def _extract_unique_emails(rows: list[list[str]], email_index: int | None) -> set[str]:
    emails: set[str] = set()
    if email_index is None:
        return emails
    for row in rows:
        raw = _safe_row_value(row, email_index).lower().strip("<>[](){}\"'").rstrip(".,;:")
        if "@" not in raw:
            continue
        emails.add(raw)
    return emails


def _build_question_completion(
    headers: list[str],
    rows: list[list[str]],
    metadata_indices: set[int],
) -> list[dict]:
    total_rows = len(rows)
    if total_rows <= 0:
        return []

    completion_rows: list[dict] = []
    for idx, header in enumerate(headers):
        if idx in metadata_indices:
            continue
        label = str(header or "").strip()
        if not label:
            continue
        answered = 0
        for row in rows:
            if _safe_row_value(row, idx):
                answered += 1
        completion_rows.append(
            {
                "label": label,
                "answered": answered,
                "pct": _pct(answered, total_rows),
            }
        )
    completion_rows.sort(key=lambda item: (-item["pct"], -item["answered"], item["label"]))
    return completion_rows


def _build_nps_rows(
    headers: list[str], rows: list[list[str]], metadata_indices: set[int],
    group_index: int | None = None,
) -> list[dict]:
    nps_rows: list[dict] = []
    for idx, header in enumerate(headers):
        if idx in metadata_indices:
            continue
        normalized = _normalized_header_key(header)
        if not _is_nps_header(normalized):
            continue

        values: list[float] = []
        group_counts: Counter[int] = Counter()
        for row in rows:
            value = _parse_metric_number(_safe_row_value(row, idx))
            if value is None:
                continue
            if 0 <= value <= 10:
                values.append(value)
                group_number = (
                    _metric_group_number(_safe_row_value(row, group_index))
                    if group_index is not None else None
                )
                if group_number is not None:
                    group_counts[group_number] += 1
        if not values:
            continue

        promoters = len([value for value in values if value >= 9])
        detractors = len([value for value in values if value <= 6])
        passives = len(values) - promoters - detractors
        score = round(((promoters - detractors) / len(values)) * 100, 1)
        nps_rows.append(
            {
                "label": str(header or "").strip(),
                "responses": len(values),
                "score": score,
                "promoters": promoters,
                "passives": passives,
                "detractors": detractors,
                "group_counts": dict(group_counts),
            }
        )
    return nps_rows


def _build_wellbeing_rows(
    headers: list[str], rows: list[list[str]], metadata_indices: set[int],
    group_index: int | None = None,
) -> list[dict]:
    wellbeing_rows: list[dict] = []
    for idx, header in enumerate(headers):
        if idx in metadata_indices:
            continue
        normalized = _normalized_header_key(header)
        if not any(token in normalized for token in IMPACT_WELLBEING_HEADER_TOKENS):
            continue
        if any(token in normalized for token in IMPACT_WELLBEING_EXCLUDE_HEADER_TOKENS):
            continue

        values: list[float] = []
        group_counts: Counter[int] = Counter()
        for row in rows:
            value = _parse_metric_number(_safe_row_value(row, idx))
            if value is not None:
                values.append(value)
                group_number = (
                    _metric_group_number(_safe_row_value(row, group_index))
                    if group_index is not None else None
                )
                if group_number is not None:
                    group_counts[group_number] += 1
        if not values:
            continue

        wellbeing_rows.append(
            {
                "label": str(header or "").strip(),
                "responses": len(values),
                "avg": round(sum(values) / len(values), 2),
                "min": round(min(values), 2),
                "max": round(max(values), 2),
                "group_counts": dict(group_counts),
            }
        )
    wellbeing_rows.sort(key=lambda item: (-item["responses"], item["label"]))
    return wellbeing_rows


def _build_wellbeing_email_scores(
    headers: list[str],
    rows: list[list[str]],
    email_index: int | None,
) -> dict[str, float]:
    if email_index is None:
        return {}
    wellbeing_indices = []
    for idx, header in enumerate(headers):
        normalized = _normalized_header_key(header)
        if not any(token in normalized for token in IMPACT_WELLBEING_HEADER_TOKENS):
            continue
        if any(token in normalized for token in IMPACT_WELLBEING_EXCLUDE_HEADER_TOKENS):
            continue
        wellbeing_indices.append(idx)
    scores: dict[str, float] = {}
    for row in rows:
        email = _metric_email(_safe_row_value(row, email_index))
        if not email:
            continue
        values = [
            parsed
            for idx in wellbeing_indices
            for parsed in [_parse_metric_number(_safe_row_value(row, idx))]
            if parsed is not None
        ]
        if values:
            # Rows are source ordered; a later resubmission replaces the older
            # response for paired initial/final comparisons.
            scores[email] = round(sum(values) / len(values), 4)
    return scores


IMPACT_REFRESH_LOCK_SECONDS = 120


def _impact_saved_grid(kind: str):
    """(grid, fetched_at) from the last successful Drive download, or (None, None)."""
    try:
        snapshot = ImpactSurveySnapshot.objects.filter(kind=kind).first()
    except DatabaseError:
        return None, None
    if snapshot is None:
        return None, None
    grid = (
        snapshot.label,
        list(snapshot.headers or []),
        [list(row) for row in (snapshot.rows or [])],
        snapshot.file_name,
        snapshot.file_id,
    )
    return grid, snapshot.fetched_at


def _save_impact_grid(kind: str, grid) -> None:
    label, headers, rows, file_name, file_id = grid
    try:
        # Rows are already lists of strings from the CSV parser; store them as-is
        # (no copy) to keep memory flat on the small web instance.
        ImpactSurveySnapshot.objects.update_or_create(
            kind=kind,
            defaults={
                "label": str(label or "")[:255],
                "headers": list(headers or []),
                "rows": rows or [],
                "file_name": str(file_name or "")[:255],
                "file_id": str(file_id or "")[:255],
            },
        )
    except DatabaseError:
        logger.warning("Could not save the %s impact survey snapshot.", kind, exc_info=True)


def _refresh_impact_grid_now(kind: str):
    grid = _load_database_encuestas_grid(kind)
    cache.set(f"admin:impact:grid:{kind}:v1", grid, timeout=IMPACT_CACHE_SECONDS)
    cache.set(f"admin:impact:grid:{kind}:stale:v1", grid, timeout=IMPACT_STALE_CACHE_SECONDS)
    _save_impact_grid(kind, grid)
    return grid


def _start_impact_background_refresh(kind: str) -> None:
    """Refresh one survey from Drive without making the page wait (one at a time)."""
    lock_key = f"admin:impact:grid:{kind}:refreshing"
    if not cache.add(lock_key, 1, timeout=IMPACT_REFRESH_LOCK_SECONDS):
        return

    def _run():
        try:
            _refresh_impact_grid_now(kind)
        except Exception:
            logger.warning("Background refresh of the %s impact survey failed.", kind, exc_info=True)
        finally:
            cache.delete(lock_key)
            db_connection.close()

    threading.Thread(target=_run, name=f"impact-refresh-{kind}", daemon=True).start()


def _build_impact_dataset(
    kind: str,
    title: str,
    sheet_url_name: str,
    scoped_emails: set[str] | None = None,
    scoped_group_numbers: set[int] | None = None,
    refresh: bool = False,
) -> tuple[dict, set[str]]:
    cache_key = f"admin:impact:grid:{kind}:v1"
    stale_cache_key = f"admin:impact:grid:{kind}:stale:v1"
    grid = None if refresh else cache.get(cache_key)
    stale = False
    if grid is None:
        stale_grid = cache.get(stale_cache_key)
        saved_grid, saved_at = (None, None) if stale_grid is not None else _impact_saved_grid(kind)
        saved_age = (timezone.now() - saved_at).total_seconds() if saved_at else None
        if not refresh and saved_grid is not None and saved_age is not None and saved_age < IMPACT_CACHE_SECONDS:
            # The file cache was wiped (e.g. by a deploy): reuse the recent saved copy.
            grid = saved_grid
            cache.set(cache_key, grid, timeout=max(60, int(IMPACT_CACHE_SECONDS - saved_age)))
            cache.set(stale_cache_key, grid, timeout=IMPACT_STALE_CACHE_SECONDS)
        else:
            fallback = stale_grid if stale_grid is not None else saved_grid
            if fallback is not None and not refresh:
                # Never make the page wait on Drive when a saved copy exists: show it
                # now and update it in the background for the next visit.
                grid = fallback
                stale = True
                _start_impact_background_refresh(kind)
            else:
                try:
                    grid = _refresh_impact_grid_now(kind)
                except Exception:
                    grid = fallback
                    if grid is None:
                        raise
                    stale = True

    label, headers, raw_rows, file_name, file_id = grid
    rows = _non_empty_rows(raw_rows)

    email_index = _find_header_index(headers, IMPACT_EMAIL_HEADERS, IMPACT_EMAIL_TOKENS)
    scope_warnings: list[str] = []
    if scoped_emails is not None:
        if email_index is None:
            rows = []
            scope_warnings.append(
                "No email column was found; survey metrics could not be matched to women listed in these groups."
            )
        else:
            rows = [
                row
                for row in rows
                if _metric_email(_safe_row_value(row, email_index)) in scoped_emails
            ]

    group_index = _find_header_index(
        headers,
        IMPACT_GROUP_HEADERS,
        IMPACT_GROUP_HEADER_TOKENS,
    )
    if scoped_group_numbers is not None:
        if group_index is None:
            # Email-only group filtering can attribute a repeat woman's
            # response to the wrong group, so group views fail closed.
            rows = []
            scope_warnings.append(
                "No group column was found; group-filtered survey metrics were not calculated."
            )
        else:
            rows = [
                row
                for row in rows
                if _metric_group_number(_safe_row_value(row, group_index))
                in scoped_group_numbers
            ]

    response_count = len(rows)
    unique_emails = _extract_unique_emails(rows, email_index)
    timestamp_index = _find_header_index(headers, IMPACT_TIMESTAMP_HEADERS)

    metadata_indices: set[int] = set()
    for idx, header in enumerate(headers):
        normalized = _normalized_header_key(header)
        if normalized in IMPACT_METADATA_HEADERS:
            metadata_indices.add(idx)
    if email_index is not None:
        metadata_indices.add(email_index)
    if timestamp_index is not None:
        metadata_indices.add(timestamp_index)
    if group_index is not None:
        metadata_indices.add(group_index)

    completion_rows = _build_question_completion(headers, rows, metadata_indices)
    nps_rows = _build_nps_rows(headers, rows, metadata_indices, group_index)
    wellbeing_rows = _build_wellbeing_rows(headers, rows, metadata_indices, group_index)
    wellbeing_email_scores = _build_wellbeing_email_scores(headers, rows, email_index)

    dataset = {
        "kind": kind,
        "title": title,
        "label": label,
        "sheet_url_name": sheet_url_name,
        "source_name": file_name,
        "source_file_id": file_id,
        "responses_count": response_count,
        "headers_count": len(headers),
        "question_count": len(completion_rows),
        "unique_emails_count": len(unique_emails),
        "email_column_label": headers[email_index] if email_index is not None else "",
        "group_column_label": headers[group_index] if group_index is not None else "",
        "scope_warning": " ".join(scope_warnings),
        "completion_rows": completion_rows,
        "nps_rows": nps_rows,
        "wellbeing_rows": wellbeing_rows,
        "wellbeing_email_scores": wellbeing_email_scores,
        "stale": stale,
    }
    return dataset, unique_emails


def _track_impact_summary(track_label: str, initial_dataset: dict, final_dataset: dict, initial_emails: set[str], final_emails: set[str]) -> dict:
    initial_responses = int(initial_dataset.get("responses_count") or 0)
    final_responses = int(final_dataset.get("responses_count") or 0)
    initial_unique = int(initial_dataset.get("unique_emails_count") or 0)
    final_unique = int(final_dataset.get("unique_emails_count") or 0)

    matched = len(initial_emails & final_emails)
    missing = max(len(initial_emails) - matched, 0)

    return {
        "label": track_label,
        "initial_responses": initial_responses,
        "final_responses": final_responses,
        "response_growth": final_responses - initial_responses,
        "final_vs_initial_pct": _pct(final_responses, initial_responses),
        "initial_unique": initial_unique,
        "final_unique": final_unique,
        "matched_unique": matched,
        "missing_from_final_unique": missing,
        "retention_pct": _pct(matched, len(initial_emails)),
    }


def _participant_records(
    *, include_unlinked: bool = False, roster_records: list[dict] | None = None,
) -> list[dict]:
    # Reuse the exact normalization, checkbox coercion, saved-email fallback,
    # and Acta overlay used by Grupos -> Participantes. This keeps every
    # participant-based dashboard value tied to the rows an administrator sees
    # on that page instead of maintaining a second interpretation here.
    from .admin_profiles_views import (
        _participant_track_rows_visible_on_page,
        _participant_track_sheet_configs,
    )

    records: list[dict] = []
    historical_group_numbers = _impact_historical_group_numbers()
    source_group_numbers = _impact_linked_group_numbers() | historical_group_numbers
    participant_lists = (
        GroupParticipantList.objects.select_related("group")
        .order_by("group__number", "id")
    )
    if not include_unlinked:
        participant_lists = participant_lists.filter(group__number__in=source_group_numbers)
    group_map = {group.number: group for group in FormGroup.objects.all()}
    page_configs = _participant_track_sheet_configs()

    for participant_list in participant_lists:
        group = getattr(participant_list, "group", None)
        group_number = getattr(group, "number", None)
        group_year = getattr(group, "year", None)
        group_label = _impact_group_label(group_number, group_map)
        group_completed = _impact_group_is_completed(group)
        group_start_date = _impact_group_start_date(group)
        source = (
            "historical_import"
            if group_number in historical_group_numbers
            else "google_sheet"
        )

        for track_key, cfg in PARTICIPANT_TRACK_CONFIGS.items():
            track_slug = "mentoras" if track_key == "m" else "emprendedoras"
            page_cfg = page_configs.get(track_slug)
            if not page_cfg:
                continue
            raw_rows, _repaired = _participant_track_rows_visible_on_page(
                group,
                participant_list,
                page_cfg,
            )

            for row_index, raw_row in enumerate(raw_rows, start=1):
                if not isinstance(raw_row, (list, tuple)):
                    continue
                row = list(raw_row)

                status = _status_label(_metric_cell(row, cfg["status_col"]))
                if status in IMPACT_STATUS_EXCLUDED and roster_records is None:
                    # Transfers are excluded from participation and outcome counts.
                    continue
                started = status in IMPACT_STATUS_STARTED
                graduated = status in PARTICIPANT_STATUS_GRADUATED
                country = _canonical_country(_metric_cell(row, cfg["country_col"]))
                email = _metric_email(_metric_cell(row, cfg["email_col"]))
                document_id = _metric_cell(row, cfg["document_col"])
                person_key = _participant_person_key(
                    email=email,
                    document_id=document_id,
                    group_number=group_number,
                    track_key=track_key,
                    row_token=f"sheet-{participant_list.id}-{row_index}",
                )

                record = {
                    "track": track_key,
                    "track_label": cfg["label"],
                    "email": email,
                    "name": _metric_cell(row, 3),
                    "document_id": document_id,
                    "whatsapp": _metric_cell(row, 6),
                    "person_key": person_key,
                    "participation_key": (group_number, track_key, person_key),
                    "status": status,
                    "started": started,
                    "graduated": graduated,
                    "country": country,
                    "group_number": group_number,
                    "group_year": group_year,
                    "group_label": group_label,
                    "group_completed": group_completed,
                    "group_current": bool(
                        not group_completed and group_start_date
                        and group_start_date <= timezone.localdate()
                    ),
                    "group_start_date": group_start_date,
                    "source": source,
                    "acta": _metric_bool(row[cfg["acta_col"]]),
                    "website": _metric_bool(row[cfg["website_col"]]),
                    "capacitacion": _metric_bool(row[cfg["capacitacion_col"]]),
                    "certificacion": _metric_bool(row[cfg["certificacion_col"]]),
                    "initial_survey": _metric_bool(row[cfg["initial_survey_col"]])
                    if cfg["initial_survey_col"] < len(row)
                    else False,
                    "final_survey": _metric_bool(row[cfg["final_survey_col"]])
                    if cfg["final_survey_col"] < len(row)
                    else False,
                }
                if roster_records is not None:
                    roster_records.append(record)
                if status not in IMPACT_STATUS_EXCLUDED:
                    records.append(record)
    active_people = _impact_currently_active_people(records)
    for record in records:
        record["active_elsewhere"] = record["person_key"] in active_people
    return records


def _impact_currently_active_people(records: list[dict]) -> set[str]:
    return {
        record["person_key"] for record in records
        if record.get("group_current") and record.get("status") in IMPACT_STATUS_ACTIVE
    }


def _participant_summary(records: list[dict], group_numbers: set[int] | None = None) -> dict:
    records = list(records)
    summary_by_track: dict[str, dict] = {}
    all_participant_people: set[str] = set()
    all_started_people: set[str] = set()
    all_graduated_people: set[str] = set()
    country_counts: dict[str, int] = defaultdict(int)
    group_rows: dict[tuple[int | None, str], dict] = {}
    completed_group_numbers = {
        record["group_number"]
        for record in records
        if record.get("group_number") is not None and record.get("group_completed")
    }

    for track_key, cfg in PARTICIPANT_TRACK_CONFIGS.items():
        track_records = [record for record in records if record["track"] == track_key]
        graduation_scope_records = track_records
        participant_people = {record["person_key"] for record in track_records}
        participant_emails = {record["email"] for record in track_records if record["email"]}
        started_people = {record["person_key"] for record in track_records if record["started"]}
        started_emails = {record["email"] for record in track_records if record["email"] and record["started"]}
        graduated_people = {record["person_key"] for record in track_records if record["graduated"]}
        graduated_emails = {record["email"] for record in track_records if record["email"] and record["graduated"]}
        graduation_eligible = len([record for record in graduation_scope_records if record["started"]])
        graduation_graduated = len([record for record in graduation_scope_records if record["graduated"]])
        graduation_dropped_out = len(
            [
                record
                for record in graduation_scope_records
                if record.get("status") in PARTICIPANT_STATUS_DROPPED_OUT
            ]
        )
        status_counts: dict[str, int] = defaultdict(int)
        track_country_counts: dict[str, int] = defaultdict(int)
        initial_responses = 0
        final_responses = 0

        for record in track_records:
            status_counts[record["status"]] += 1
            country = _canonical_country(record.get("country"))
            track_country_counts[country] += 1
            country_counts[country] += 1
            if record["initial_survey"]:
                initial_responses += 1
            if record["final_survey"]:
                final_responses += 1

            group_key = (record["group_number"], track_key)
            group_row = group_rows.setdefault(
                group_key,
                {
                    "group_number": record["group_number"],
                    "group_label": record["group_label"],
                    "track": cfg["short_label"],
                    "participants": 0,
                    "started": 0,
                    "graduated": 0,
                },
            )
            group_row["participants"] += 1
            if record["started"]:
                group_row["started"] += 1
            if record["graduated"]:
                group_row["graduated"] += 1

        all_participant_people |= participant_people
        all_started_people |= started_people
        all_graduated_people |= graduated_people

        summary_by_track[track_key] = {
            "label": cfg["label"],
            "short_label": cfg["short_label"],
            "rows": len(track_records),
            "unique": len(participant_people),
            "unique_with_email": len(participant_emails),
            "started": len([record for record in track_records if record["started"]]),
            "started_unique": len(started_people),
            "graduated": len([record for record in track_records if record["graduated"]]),
            "graduated_unique": len(graduated_people),
            "graduation_eligible": graduation_eligible,
            # Retained as an internal compatibility alias for older report
            # consumers; it now uses the started-participation denominator.
            "graduation_started": graduation_eligible,
            "graduation_graduated": graduation_graduated,
            "graduation_dropped_out": graduation_dropped_out,
            "graduation_dropout_rate": _rate(
                graduation_dropped_out,
                graduation_eligible,
            ),
            "graduation_rate": _rate(
                graduation_graduated,
                graduation_eligible,
            ),
            "initial_survey_responses": initial_responses,
            "initial_survey_rate": _rate(initial_responses, len(track_records)),
            "final_survey_responses": final_responses,
            "final_survey_rate": _rate(final_responses, len(track_records)),
            "status_rows": _status_counts_to_rows(status_counts),
            "country_rows": [
                {"country": country, "count": count}
                for country, count in sorted(track_country_counts.items(), key=lambda item: (-item[1], item[0]))
            ],
            "participant_emails": participant_emails,
            "started_emails": started_emails,
            "graduated_emails": graduated_emails,
        }

    overall_started = len([record for record in records if record["started"]])
    overall_graduated = len([record for record in records if record["graduated"]])
    overall_initial_survey = len([record for record in records if record["initial_survey"]])
    overall_final_survey = len([record for record in records if record["final_survey"]])
    groups_with_participants = {
        record["group_number"]
        for record in records
        if record.get("group_number") is not None
    }

    if group_numbers is not None:
        groups_in_system = len(group_numbers)
    else:
        try:
            groups_in_system = len(_impact_allowed_group_numbers())
        except Exception:
            groups_in_system = 0

    overall_started_rate = _rate(overall_started, len(records))
    overall_group_participation_rate = _rate(
        len(groups_with_participants),
        groups_in_system,
    ) if groups_in_system else 0
    overall_graduation_scope_records = [record for record in records if record["started"]]
    overall_graduation_eligible = len(overall_graduation_scope_records)
    overall_graduation_graduated = len(
        [record for record in overall_graduation_scope_records if record["graduated"]]
    )
    overall_graduation_dropped_out = len(
        [
            record
            for record in overall_graduation_scope_records
            if record.get("status") in PARTICIPANT_STATUS_DROPPED_OUT
        ]
    )
    group_summary_rows = list(group_rows.values())
    group_summary_rows.sort(
        key=lambda item: (
            item["group_number"] is None,
            -(item["group_number"] or 0),
            item["track"],
        )
    )

    return {
        "overall": {
            "rows": len(records),
            "unique": len(all_participant_people),
            "repeat_participations": len(records) - len(all_participant_people),
            "both_roles": sum(track["unique"] for track in summary_by_track.values()) - len(all_participant_people),
            "unique_with_email": len({record["email"] for record in records if record.get("email")}),
            "started": overall_started,
            "started_unique": len(all_started_people),
            "started_rate": overall_started_rate,
            "graduated": overall_graduated,
            "graduated_unique": len(all_graduated_people),
            "graduation_eligible": overall_graduation_eligible,
            "graduation_started": overall_graduation_eligible,
            "graduation_graduated": overall_graduation_graduated,
            "graduation_dropped_out": overall_graduation_dropped_out,
            "graduation_dropout_rate": _rate(
                overall_graduation_dropped_out,
                overall_graduation_eligible,
            ),
            "graduation_completed_groups": len(completed_group_numbers),
            "graduation_rate": _rate(
                overall_graduation_graduated,
                overall_graduation_eligible,
            ),
            "initial_survey_responses": overall_initial_survey,
            "initial_survey_rate": _rate(overall_initial_survey, len(records)),
            "final_survey_responses": overall_final_survey,
            "final_survey_rate": _rate(overall_final_survey, len(records)),
            "groups_in_system": groups_in_system,
            "groups_with_participants": len(groups_with_participants),
            "groups_with_participants_rate": overall_group_participation_rate,
            "historical_participations": len(
                [record for record in records if record.get("source") == "historical_import"]
            ),
            "google_sheet_participations": len(
                [record for record in records if record.get("source") == "google_sheet"]
            ),
            "stored_workbook_participations": len(
                [record for record in records if record.get("source") == "stored_workbook"]
            ),
        },
        "tracks": summary_by_track,
        "country_rows": [
            {"country": country, "count": count}
            for country, count in sorted(country_counts.items(), key=lambda item: (-item[1], item[0]))
        ],
        "group_rows": group_summary_rows[:20],
    }


def _application_group_number(app: Application) -> int | None:
    group = getattr(getattr(app, "form", None), "group", None)
    if group and getattr(group, "number", None) is not None:
        return group.number
    return _group_number_from_slug(getattr(getattr(app, "form", None), "slug", ""))


def _application_summary(
    group_numbers: set[int] | None = None,
    *,
    track_filter: str = "all",
) -> dict:
    track_filter = _normalize_impact_track_filter(track_filter)
    allowed_group_numbers = _impact_allowed_group_numbers()
    group_numbers = allowed_group_numbers if group_numbers is None else (group_numbers & allowed_group_numbers)
    apps = list(
        Application.objects.filter(
            Q(form__group__number__in=group_numbers) | Q(form__group__isnull=True)
        ).select_related("form", "form__group")
        .prefetch_related(Prefetch(
            "answers",
            queryset=Answer.objects.filter(
                question__slug__in=EMAIL_SLUGS + DOCUMENT_SLUGS + PHONE_SLUGS,
            ).select_related("question"),
            to_attr="impact_identity_answers",
        ))
        .order_by("created_at", "id")
    )
    apps = [
        app for app in apps
        if _application_group_number(app) in group_numbers
        and _track_key_from_slug(app.form.slug) in ({"e", "m"} if track_filter == "all" else {track_filter})
    ]
    person_by_app, identity_lookup = _impact_application_people(apps)
    group_map = {group.number: group for group in FormGroup.objects.all()}
    track_data: dict[str, dict] = {
        "e": {"label": "Emprendedoras", "raw": 0, "a1": 0, "a2": 0, "emails": set(), "a1_emails": set(), "a2_emails": set(), "people": set(), "a1_people": set(), "a2_people": set()},
        "m": {"label": "Mentoras", "raw": 0, "a1": 0, "a2": 0, "emails": set(), "a1_emails": set(), "a2_emails": set(), "people": set(), "a1_people": set(), "a2_people": set()},
    }
    two_stage_groups: set[int] = set()
    application_groups: set[int] = set()
    group_data: dict[tuple[int | None, str], dict] = {}
    all_emails: set[str] = set()
    all_people: set[int] = set()
    raw_total = 0

    for app in apps:
        slug = getattr(getattr(app, "form", None), "slug", "")
        track_key = _track_key_from_slug(slug)
        if track_key not in track_data:
            continue
        if track_filter != "all" and track_key != track_filter:
            continue

        tokens = _impact_application_tokens(app)
        email = next((value for kind, value in tokens if kind == "email"), "")
        person_id = person_by_app[app.id]
        group = getattr(getattr(app, "form", None), "group", None)
        group_number = _application_group_number(app)
        if group_number not in group_numbers:
            continue
        group_year = getattr(group, "year", None)
        group_label = _impact_group_label(group_number, group_map)
        group_key = (group_number, track_key)
        group_row = group_data.setdefault(
            group_key,
            {
                "group_number": group_number,
                "group_year": group_year,
                "group_label": group_label,
                "track": PARTICIPANT_TRACK_CONFIGS[track_key]["short_label"],
                "raw": 0,
                "emails": set(),
                "people": set(),
            },
        )

        raw_total += 1
        all_people.add(person_id)
        track_data[track_key]["raw"] += 1
        track_data[track_key]["people"].add(person_id)
        group_row["raw"] += 1
        group_row["people"].add(person_id)
        if group_number is not None:
            application_groups.add(int(group_number))
        if "_A1" in slug.upper():
            track_data[track_key]["a1"] += 1
            track_data[track_key]["a1_people"].add(person_id)
            if email:
                track_data[track_key]["a1_emails"].add(email)
        elif "_A2" in slug.upper():
            track_data[track_key]["a2"] += 1
            track_data[track_key]["a2_people"].add(person_id)
            if email:
                track_data[track_key]["a2_emails"].add(email)
            if group_number is not None:
                two_stage_groups.add(int(group_number))

        if email:
            track_data[track_key]["emails"].add(email)
            group_row["emails"].add(email)
            all_emails.add(email)

    track_rows = []
    for track_key in ("e", "m"):
        data = track_data[track_key]
        unique = len(data["people"])
        track_rows.append(
            {
                "track": data["label"],
                "raw": data["raw"],
                "unique": unique,
                "duplicate_or_repeat": max(data["raw"] - unique, 0),
                "a1": data["a1"],
                "a2": data["a2"],
                "a1_unique": len(data["a1_people"]),
                "a2_unique": len(data["a2_people"]),
            }
        )

    group_rows = []
    for row in group_data.values():
        group_rows.append(
            {
                "group_number": row["group_number"],
                "group_year": row["group_year"],
                "group_label": row["group_label"],
                "track": row["track"],
                "raw": row["raw"],
                "unique": len(row["people"]),
                "duplicate_or_repeat": max(row["raw"] - len(row["people"]), 0),
            }
        )
    group_rows.sort(
        key=lambda item: (
            item["group_number"] is None,
            -(item["group_number"] or 0),
            item["track"],
        )
    )

    return {
        "overall": {
            "raw": raw_total,
            "unique": len(all_people),
            "duplicate_or_repeat": max(raw_total - len(all_people), 0),
        },
        "tracks": track_rows,
        "group_rows": group_rows[:20],
        "email_sets": {
            "all": all_emails,
            "e": track_data["e"]["emails"],
            "m": track_data["m"]["emails"],
        },
        "identity_lookup": identity_lookup,
        "person_ids_by_track": {
            "all": all_people,
            "e": track_data["e"]["people"],
            "m": track_data["m"]["people"],
        },
        "a1_person_ids_by_track": {key: track_data[key]["a1_people"] for key in ("e", "m")},
        "a2_person_ids_by_track": {key: track_data[key]["a2_people"] for key in ("e", "m")},
        "a1_email_sets": {key: track_data[key]["a1_emails"] for key in ("e", "m")},
        "a2_email_sets": {key: track_data[key]["a2_emails"] for key in ("e", "m")},
        "two_stage_groups": sorted(two_stage_groups),
        "application_groups": sorted(application_groups),
    }


def _conversion_summary(
    participant_summary: dict,
    application_summary: dict,
    participant_records: list[dict] | None = None,
) -> list[dict]:
    if participant_records is not None and "person_ids_by_track" in application_summary:
        lookup = application_summary["identity_lookup"]
        rows = []
        for label, tracks in (("Emprendedoras", ("e",)), ("Mentoras", ("m",)), ("All", ("e", "m"))):
            applicants = set().union(*(application_summary["person_ids_by_track"][key] for key in tracks))
            scoped = [record for record in participant_records if record.get("track") in tracks]
            matches = {id for record in scoped for id in _impact_record_applicant_ids(record, lookup)} & applicants
            started = {
                id for record in scoped if record.get("started")
                for id in _impact_record_applicant_ids(record, lookup)
            } & applicants
            graduated = {
                id for record in scoped if record.get("graduated")
                for id in _impact_record_applicant_ids(record, lookup)
            } & applicants
            all_people = {record.get("person_key") for record in scoped if record.get("person_key")}
            linked_people = {
                record.get("person_key") for record in scoped
                if record.get("person_key") and (_impact_record_applicant_ids(record, lookup) & applicants)
            }
            rows.append({
                "track": label,
                "unique_applicants": len(applicants),
                "started_from_app": len(started),
                "listed_from_app": len(matches),
                "graduated_from_app": len(graduated),
                "app_to_start_rate": _rate(len(started), len(applicants)),
                "app_to_listed_rate": _rate(len(matches), len(applicants)),
                "app_to_grad_rate": _rate(len(graduated), len(applicants)),
                "participants_without_app_match": len(all_people - linked_people),
            })
        return rows

    rows: list[dict] = []
    for track_key, label in (("e", "Emprendedoras"), ("m", "Mentoras")):
        applicant_emails = application_summary["email_sets"].get(track_key, set())
        participant_track = participant_summary["tracks"].get(track_key, {})
        participant_emails = participant_track.get("participant_emails", set())
        started_emails = participant_track.get("started_emails", set())
        graduated_emails = participant_track.get("graduated_emails", set())
        listed_from_app = len(participant_emails & applicant_emails)
        started_from_app = len(started_emails & applicant_emails)
        graduated_from_app = len(graduated_emails & applicant_emails)
        rows.append(
            {
                "track": label,
                "unique_applicants": len(applicant_emails),
                "started_from_app": started_from_app,
                "listed_from_app": listed_from_app,
                "graduated_from_app": graduated_from_app,
                "app_to_start_rate": _rate(started_from_app, len(applicant_emails)),
                "app_to_listed_rate": _rate(listed_from_app, len(applicant_emails)),
                "app_to_grad_rate": _rate(graduated_from_app, len(applicant_emails)),
                "participants_without_app_match": len(participant_emails - applicant_emails),
            }
        )

    applicant_all = application_summary["email_sets"].get("all", set())
    participant_all: set[str] = set()
    started_all: set[str] = set()
    graduated_all: set[str] = set()
    for track_key in ("e", "m"):
        participant_track = participant_summary["tracks"].get(track_key, {})
        participant_all |= participant_track.get("participant_emails", set())
        started_all |= participant_track.get("started_emails", set())
        graduated_all |= participant_track.get("graduated_emails", set())
    listed_all_from_app = len(participant_all & applicant_all)
    started_all_from_app = len(started_all & applicant_all)
    graduated_all_from_app = len(graduated_all & applicant_all)
    rows.append(
        {
            "track": "All",
            "unique_applicants": len(applicant_all),
            "started_from_app": started_all_from_app,
            "listed_from_app": listed_all_from_app,
            "graduated_from_app": graduated_all_from_app,
            "app_to_start_rate": _rate(started_all_from_app, len(applicant_all)),
            "app_to_listed_rate": _rate(listed_all_from_app, len(applicant_all)),
            "app_to_grad_rate": _rate(graduated_all_from_app, len(applicant_all)),
            "participants_without_app_match": len(participant_all - applicant_all),
        }
    )
    return rows


def _impact_funnel_summary(
    records: list[dict],
    application_summary: dict,
    *,
    track_filter: str = "all",
) -> dict:
    """Finished-group outcomes with current participation as an overlapping metric."""
    track_filter = _normalize_impact_track_filter(track_filter)
    if track_filter == "all":
        column_specs = [("Emprendedoras", ("e",)), ("Mentoras", ("m",)), ("Both tracks", ("e", "m"))]
    else:
        label = PARTICIPANT_TRACK_CONFIGS[track_filter]["label"]
        column_specs = [(label, (track_filter,))]

    columns: list[dict] = []
    for label, track_keys in column_specs:
        track_records = [record for record in records if record["track"] in track_keys]
        identity_mode = "person_ids_by_track" in application_summary
        applicants = set()
        first_applicants = set()
        second_applicants = set()
        for key in track_keys:
            if identity_mode:
                applicants |= application_summary["person_ids_by_track"].get(key, set())
                first_applicants |= application_summary["a1_person_ids_by_track"].get(key, set())
                second_applicants |= application_summary["a2_person_ids_by_track"].get(key, set())
            else:
                applicants |= application_summary["email_sets"].get(key, set())
                first_applicants |= application_summary.get("a1_email_sets", {}).get(key, set())
                second_applicants |= application_summary.get("a2_email_sets", {}).get(key, set())

        flags = {}
        unmatched_people = set()
        matched_participant_people = set()
        for record in track_records:
            if identity_mode:
                identities = _impact_record_applicant_ids(record, application_summary["identity_lookup"]) & applicants
                if not identities and record.get("person_key"):
                    unmatched_people.add(record["person_key"])
                elif identities and record.get("person_key"):
                    matched_participant_people.add(record["person_key"])
            else:
                email = record.get("email")
                identities = {email} if email else set()
                if email and email not in applicants:
                    unmatched_people.add(email)
            for identity in identities:
                entry = flags.setdefault(identity, {"training": False, "acta": False, "started": False})
                signed_acta = bool(record.get("acta")) or bool(record.get("started"))
                entry["acta"] = entry["acta"] or signed_acta
                entry["training"] = entry["training"] or (
                    bool(record.get("capacitacion")) or signed_acta or record.get("status") == "NFA"
                )
                entry["started"] = entry["started"] or bool(record.get("started"))
        if identity_mode:
            unmatched_people -= matched_participant_people
        matched = applicants & set(flags)

        # Only explicit NC statuses establish dropout. A stale Activa in a
        # finished group is still a starter, without an inferred dropout.
        started_people = {record["person_key"] for record in track_records if record["started"]}
        graduated_people = {record["person_key"] for record in track_records if record["graduated"]}
        active_people = {
            record["person_key"]
            for record in track_records
            if record.get("active_elsewhere")
        } & started_people
        dropped_people = {
            record["person_key"] for record in track_records
            if record.get("status") in PARTICIPANT_STATUS_DROPPED_OUT
        } - graduated_people
        dropout_statuses = {"NCP": "program", "NCSR": "no_response", "NCPP": "personal"}
        latest_dropout = {}
        for record in track_records:
            person = record.get("person_key")
            reason = dropout_statuses.get(record.get("status"))
            if person not in dropped_people or reason is None:
                continue
            order = (
                record.get("group_start_date") or date.min,
                int(record.get("group_number") or 0),
            )
            if person not in latest_dropout or order > latest_dropout[person][0]:
                latest_dropout[person] = (order, reason)
        dropout_reasons = Counter(reason for _order, reason in latest_dropout.values())

        columns.append(
            {
                "label": label,
                "applicants": len(applicants),
                "first_applicants": len(first_applicants),
                "second_applicants": len(second_applicants),
                "selected": len(matched),
                "training": sum(1 for email in matched if flags[email]["training"]),
                "acta": sum(1 for email in matched if flags[email]["acta"]),
                "started": len(started_people),
                "participants": len({record["person_key"] for record in track_records}),
                "unmatched_participants": len(unmatched_people),
                "started_all": len(started_people),
                "graduated": len(graduated_people),
                "active": len(active_people),
                "dropped_out": len(dropped_people),
                "dropout_program": dropout_reasons["program"],
                "dropout_no_response": dropout_reasons["no_response"],
                "dropout_personal": dropout_reasons["personal"],
            }
        )

    def stage(
        key: str,
        label: str,
        definition: str,
        *,
        pct_of: str | None,
        pct_label: str,
        previous_key: str | None = None,
        short: str = "",
        section: str = "",
    ) -> dict:
        cells = []
        for column in columns:
            count = column[key]
            base = column[pct_of] if pct_of else None
            previous = column[previous_key] if previous_key else None
            cells.append(
                {
                    "count": count,
                    "pct": _rate(count, base) if base else None,
                    "pct_width": min(100, _rate(count, base)) if base else 0,
                    "previous_pct": _rate(count, previous) if previous else None,
                    "previous_pct_width": min(100, _rate(count, previous)) if previous else 0,
                }
            )
        return {
            "label": label,
            "definition": definition,
            "short": short,
            "pct_label": pct_label,
            "previous_key": previous_key,
            "pct_of": pct_of,
            "section": section,
            "cells": cells,
        }

    stages = [
        stage(
            "applicants",
            "Applied",
            "Unique people linked by any matching email, cédula or WhatsApp across application records, including second applications.",
            pct_of=None,
            pct_label="",
            short="Submitted an application",
        ),
        stage(
            "selected",
            "Selected",
            "Applicants listed on a finished group roster, excluding transfers.",
            pct_of="applicants",
            pct_label="of applicants",
            previous_key="applicants",
            short="On a group roster",
        ),
        stage(
            "acta",
            "Signed Acta",
            "Applicants who signed the Acta (participation agreement) or went on to start.",
            pct_of="applicants",
            pct_label="of applicants",
            previous_key="selected",
            short="Signed the participation agreement",
        ),
        stage(
            "training",
            "Completed training",
            "Applicants who finished the online course or went on to sign the Acta or start.",
            pct_of="applicants",
            pct_label="of applicants",
            previous_key="acta",
            short="Finished the online course",
        ),
        stage(
            "started_all",
            "Started program",
            "Status Activa, Graduada, NC - Personal, NC - Programa or NC - Sin Respuesta, whether or not an application is on file.",
            pct_of=None,
            pct_label="",
            short="Started in finished groups",
            section="Outcomes",
        ),
        stage(
            "active",
            "Still active",
            "Participants from these finished groups with Activa status in a currently running group, in either role.",
            pct_of="started_all",
            pct_label="of women who started",
            short="Currently in the program",
        ),
        stage(
            "dropped_out",
            "Dropped out",
            "Status NC - Personal, NC - Programa or NC - Sin Respuesta.",
            pct_of="started_all",
            pct_label="of women who started",
            short="Started, then left",
        ),
        stage(
            "graduated",
            "Graduated",
            "Status Graduada.",
            pct_of="started_all",
            pct_label="of women who started",
            short="Completed the program",
        ),
    ]
    summary = dict(columns[-1])
    summary["started_pct"] = _rate(summary["started_all"], summary["participants"])
    summary["graduated_pct"] = _rate(summary["graduated"], summary["started_all"])
    summary["active_pct"] = _rate(summary["active"], summary["started_all"])
    summary["dropped_out_pct"] = _rate(summary["dropped_out"], summary["started_all"])
    return {
        "columns": columns,
        "summary": summary,
        "dropout_reasons": [
            {"label": label, "count": summary[key], "pct": _rate(summary[key], summary["dropped_out"])}
            for key, label in (
                ("dropout_program", "Problems with program"),
                ("dropout_no_response", "No response"),
                ("dropout_personal", "Personal problems"),
            )
        ],
        "stages": stages,
        "first_second_note": bool(application_summary.get("two_stage_groups")),
        "two_stage_groups": application_summary.get("two_stage_groups", []),
    }


def _impact_group_range_label(group_numbers) -> str:
    numbers = sorted({int(number) for number in group_numbers if number is not None})
    if not numbers:
        return "no groups"
    ranges: list[str] = []
    start = prev = numbers[0]
    for number in numbers[1:] + [None]:
        if number is not None and number == prev + 1:
            prev = number
            continue
        ranges.append(str(start) if start == prev else f"{start}–{prev}")
        if number is not None:
            start = prev = number
    return ("Group " if len(numbers) == 1 else "Groups ") + ", ".join(ranges)


def _impact_cohort_overview(records: list[dict]) -> dict:
    """Group the finished, displayed numbered groups by their stored dates."""
    numbers = {
        int(record["group_number"])
        for record in records if record.get("group_number") is not None
    }
    groups = FormGroup.objects.filter(number__in=numbers)
    cohorts = {}
    for group in groups:
        key = group_cohort_key(group)
        row = cohorts.setdefault(key, {
            "label": group_cohort_label(group),
            "group_numbers": [],
        })
        row["group_numbers"].append(group.number)
    rows = [
        row for _key, row in sorted(
            cohorts.items(),
            key=lambda item: (
                item[0][2], _month_name_to_number(item[0][1]) or 0,
                item[0][0], item[0][4], _month_name_to_number(item[0][3]) or 0,
            ),
        )
    ]
    for row in rows:
        row["group_numbers"].sort()
        row["group_count"] = len(row["group_numbers"])
    return {
        "cohort_count": len(rows),
        "group_count": sum(row["group_count"] for row in rows),
        "rows": rows,
    }


def _impact_started_group_chart_rows(records: list[dict]) -> list[dict]:
    groups = {}
    for record in records:
        if not record.get("started") or record.get("group_number") is None:
            continue
        number = int(record["group_number"])
        row = groups.setdefault(number, {
            "group_number": number,
            "group_label": record.get("group_label") or f"Group {number}",
            "participants": 0,
        })
        row["participants"] += 1
    return list(groups.values())


def _impact_scope_notes(
    participant_records: list[dict],
    application_summary: dict,
    *,
    datasets: dict | None = None,
) -> dict:
    """Plain-language statements of which groups and years each metric covers."""
    group_numbers = {
        record["group_number"] for record in participant_records if record.get("group_number") is not None
    }
    years = sorted({record["group_year"] for record in participant_records if record.get("group_year")})
    completed = {
        record["group_number"]
        for record in participant_records
        if record.get("group_number") is not None and record.get("group_completed")
    }
    year_text = ""
    if years:
        year_text = f" ({years[0]})" if len(years) == 1 else f" ({years[0]}–{years[-1]})"
    application_groups = application_summary.get("application_groups") or []
    two_stage = application_summary.get("two_stage_groups") or []
    survey_groups = ""
    if datasets:
        survey_groups = " ".join(
            dict.fromkeys(d.get("scope_warning") for d in datasets.values() if d.get("scope_warning"))
        )
    historical_rows = {}
    for record in participant_records:
        if record.get("source") != "historical_import":
            continue
        number = record["group_number"]
        row = historical_rows.setdefault(number, {
            "number": number, "label": record["group_label"], "year": record["group_year"],
            "mentoras": 0, "emprendedoras": 0, "total": 0,
        })
        row["mentoras" if record["track"] == "m" else "emprendedoras"] += 1
        row["total"] += 1
    return {
        "historical_rows": [historical_rows[number] for number in sorted(historical_rows)],
        "historical_group_count": len(historical_rows),
        "historical_participations": sum(row["total"] for row in historical_rows.values()),
        "participants": f"{_impact_group_range_label(group_numbers)}{year_text}, including uploaded historical groups.",
        "completed_groups": _impact_group_range_label(completed) if completed else "no finished groups yet",
        "applications": (
            f"{_impact_group_range_label(application_groups)} with application forms on file."
            if application_groups
            else "No application forms on file for this view."
        ),
        "two_stage": (
            f"Two-stage applications (a first and a second application) were used in {_impact_group_range_label(two_stage)}; "
            "other groups had a single application."
            if two_stage
            else "All groups in this view used a single application."
        ),
        "survey_warning": survey_groups,
    }


def _impact_country_table(participant_summary: dict, *, limit: int = 8) -> dict:
    per_track = {
        key: {row["country"]: row["count"] for row in track.get("country_rows", [])}
        for key, track in participant_summary.get("tracks", {}).items()
    }
    countries = {country for counts in per_track.values() for country in counts}
    rows = [
        {
            "country": country,
            "e": per_track.get("e", {}).get(country, 0),
            "m": per_track.get("m", {}).get(country, 0),
            "total": per_track.get("e", {}).get(country, 0) + per_track.get("m", {}).get(country, 0),
        }
        for country in countries
    ]
    rows.sort(key=lambda row: (-row["total"], row["country"]))
    head, tail = rows[:limit], rows[limit:]
    if tail:
        head.append(
            {
                "country": f"Other ({len(tail)} countries)",
                "e": sum(row["e"] for row in tail),
                "m": sum(row["m"] for row in tail),
                "total": sum(row["total"] for row in tail),
            }
        )
    return {
        "rows": head,
        "total": sum(row["total"] for row in rows),
        "e_total": sum(row["e"] for row in rows),
        "m_total": sum(row["m"] for row in rows),
    }


def _impact_combined_group_summary(
    records: list[dict], history: list[dict], *, roster_records: list[dict] | None = None,
) -> dict:
    """Compare roster entries with starters; use starters for outcomes."""
    records = _dedupe_participant_records(records)
    roster_records = _dedupe_participant_records(
        records if roster_records is None else roster_records
    )
    if not roster_records:
        return {}
    active_people = _impact_currently_active_people(history)
    later_mentoring = defaultdict(list)
    for record in _dedupe_participant_records(history):
        if record.get("track") == "m" and record.get("status") in (IMPACT_STATUS_STARTED | IMPACT_STATUS_ACTIVE) and record.get("group_start_date"):
            later_mentoring[record["person_key"]].append(record)

    tracks = [key for key in ("m", "e") if any(r["track"] == key for r in roster_records)]
    track_data = {}
    for track in tracks:
        started = [r for r in records if r["track"] == track and r.get("started")]
        counts = {
            "listed": sum(r["track"] == track for r in roster_records),
            "started": len(started),
        }
        # One outcome per person; graduation takes precedence for duplicate rows.
        counts["graduated"] = sum(bool(r.get("graduated")) for r in started)
        counts["active"] = sum(r["person_key"] in active_people for r in started)
        for key, status in (("drop_program", "NCP"), ("drop_personal", "NCPP"), ("drop_no_response", "NCSR")):
            counts[key] = sum(not r.get("graduated") and r.get("status") == status for r in started)
        for key in ("acta", "capacitacion", "initial_survey", "final_survey", "certificacion"):
            counts[key] = sum(bool(r.get(key)) for r in started)
        counts["later_mentor"] = sum(
            any(
                later["group_number"] != r["group_number"]
                and later["group_start_date"] > r["group_start_date"]
                for later in later_mentoring.get(r["person_key"], [])
            )
            for r in started if r.get("group_start_date")
        )
        track_data[track] = counts
    metrics = [
        ("started", "Started program"),
        ("graduated", "Graduated"),
        ("active", "Still active"),
        ("drop_program", "Dropped out — program reasons"),
        ("drop_personal", "Dropped out — personal reasons"),
        ("drop_no_response", "Dropped out — no response"),
        ("acta", "Signed agreement"),
        ("capacitacion", "Completed training"),
        ("initial_survey", "Initial survey recorded"),
        ("final_survey", "Final survey recorded"),
        ("certificacion", "Certification recorded"),
        ("later_mentor", "Mentored in a later group"),
    ]
    rows = []
    for key, label in metrics:
        cells = []
        for track in tracks:
            count = track_data[track][key]
            base = track_data[track]["listed" if key == "started" else "started"]
            cell = {"count": count, "pct": _rate(count, base) if base else None}
            if key == "started":
                cell["base"] = base
            cells.append(cell)
        rows.append({"key": key, "label": label, "cells": cells})
    numbers = {
        record["group_number"] for record in roster_records
        if record.get("group_number") is not None
    }
    return {
        "label": _impact_group_range_label(numbers),
        "group_count": len(numbers),
        "columns": [PARTICIPANT_TRACK_CONFIGS[t]["label"] for t in tracks],
        "rows": rows,
    }


def _alumni_mentor_summary(records: list[dict]) -> dict:
    records = _dedupe_participant_records([
        record for record in records if record.get("started", True)
    ])
    e_groups_by_email: dict[str, set[int]] = defaultdict(set)
    m_groups_by_email: dict[str, set[int]] = defaultdict(set)
    e_starts_by_email: dict[str, list[date]] = defaultdict(list)
    m_starts_by_email: dict[str, list[date]] = defaultdict(list)
    m_rows_by_email: dict[str, int] = defaultdict(int)
    e_groups_by_person: dict[str, set[int]] = defaultdict(set)
    graduated_people = {
        record.get("person_key")
        for record in records
        if record.get("graduated") and record.get("person_key")
    }
    graduated_e_emails = {
        record.get("email")
        for record in records
        if record.get("track") == "e" and record.get("graduated") and record.get("email")
    }

    for record in records:
        email = record.get("email") or ""
        group_number = record.get("group_number")
        person_key = record.get("person_key")
        if record.get("track") == "e" and person_key and group_number is not None:
            e_groups_by_person[person_key].add(int(group_number))
        if not email or group_number is None:
            continue
        start_date = record.get("group_start_date")
        if record["track"] == "e":
            e_groups_by_email[email].add(int(group_number))
            if start_date:
                e_starts_by_email[email].append(start_date)
        elif record["track"] == "m":
            m_groups_by_email[email].add(int(group_number))
            m_rows_by_email[email] += 1
            if start_date:
                m_starts_by_email[email].append(start_date)

    cross_role_overlap_emails = sorted(set(e_groups_by_email) & set(m_groups_by_email))
    returnee_emails = [
        email
        for email in cross_role_overlap_emails
        if e_starts_by_email[email]
        and m_starts_by_email[email]
        and any(
            mentor_start > entrepreneur_start
            for entrepreneur_start in e_starts_by_email[email]
            for mentor_start in m_starts_by_email[email]
        )
    ]
    repeated_mentors = [
        {
            "email": email,
            "groups": sorted(groups),
            "group_count": len(groups),
            "row_count": m_rows_by_email[email],
            "first_group": min(groups),
            "last_group": max(groups),
        }
        for email, groups in m_groups_by_email.items()
        if len(groups) > 1
    ]
    repeated_mentors.sort(key=lambda item: (-item["group_count"], item["email"]))
    multi_group_emprendedoras = {
        person_key for person_key, groups in e_groups_by_person.items() if len(groups) > 1
    }
    graduated_e_returnees = set(returnee_emails) & graduated_e_emails
    emprendedora_people = {
        record["person_key"] for record in records
        if record.get("track") == "e" and record.get("person_key")
    }
    mentora_people = {
        record["person_key"] for record in records
        if record.get("track") == "m" and record.get("person_key")
    }

    return {
        "returnee_count": len(returnee_emails),
        "emprendedora_count": len(emprendedora_people),
        "returnee_rate": _rate(len(returnee_emails), len(emprendedora_people)),
        "later_returnee_count": len(returnee_emails),
        "cross_role_overlap_count": len(cross_role_overlap_emails),
        "repeated_mentor_count": len(repeated_mentors),
        "mentora_count": len(mentora_people),
        "alumni_count": len(graduated_people),
        "graduated_emprendedora_count": len(graduated_e_emails),
        "graduated_e_returnee_count": len(graduated_e_returnees),
        "graduated_e_return_rate": _rate(
            len(graduated_e_returnees),
            len(graduated_e_emails),
        ),
        "multi_group_emprendedora_count": len(multi_group_emprendedoras),
        "repeat_mentor_rate": _rate(len(repeated_mentors), len(mentora_people)),
        "returnee_preview": [
            {
                "email": email,
                "emprendedora_groups": sorted(e_groups_by_email[email]),
                "mentora_groups": sorted(m_groups_by_email[email]),
            }
            for email in returnee_emails[:8]
        ],
        "repeated_mentors": repeated_mentors[:10],
    }


def _group_recruitment_source_rows(records: list[dict], group_numbers: set[int] | None = None) -> list[dict]:
    groups: dict[int, dict] = {}
    for record in records:
        group_number = record.get("group_number")
        email = record.get("email") or ""
        if group_number is None:
            continue
        if group_numbers is not None and int(group_number) not in group_numbers:
            continue
        group_row = groups.setdefault(
            int(group_number),
            {
                "group_number": int(group_number),
                "group_label": record.get("group_label") or _impact_group_label(int(group_number)),
                "emails": set(),
                "participants": 0,
            },
        )
        group_row["participants"] += 1
        if email:
            group_row["emails"].add(email)

    if not groups:
        return []

    group_map = {group.number: group for group in FormGroup.objects.all()}
    allowed_group_numbers = _impact_allowed_group_numbers()
    app_groups_by_email: dict[str, Counter] = defaultdict(Counter)
    app_names_by_group: dict[int | None, Counter] = defaultdict(Counter)
    for app in Application.objects.select_related("form", "form__group"):
        email = _metric_email(getattr(app, "email", ""))
        if not email:
            continue
        app_group_number = _application_group_number(app)
        if app_group_number not in allowed_group_numbers:
            continue
        app_groups_by_email[email][app_group_number] += 1
        form_name = str(getattr(getattr(app, "form", None), "name", "") or "").strip()
        if form_name:
            app_names_by_group[app_group_number][form_name] += 1

    rows: list[dict] = []
    for group_number, group_row in groups.items():
        source_counts: Counter = Counter()
        for email in group_row["emails"]:
            source_counts.update(app_groups_by_email.get(email, Counter()))

        if len(source_counts) > 1 and group_number in source_counts:
            self_count = source_counts.get(group_number, 0)
            strongest_external_count = max(
                [
                    count
                    for source_group_number, count in source_counts.items()
                    if source_group_number != group_number
                ],
                default=0,
            )
            if strongest_external_count >= self_count:
                source_counts.pop(group_number, None)
            else:
                source_counts = Counter({group_number: self_count})

        top_sources = source_counts.most_common(3)
        source_group_numbers = [
            int(source_group_number)
            for source_group_number, _count in top_sources
            if source_group_number is not None
        ]
        if top_sources:
            source_labels = []
            source_details = []
            for source_group_number, count in top_sources:
                label = _impact_group_label(source_group_number, group_map)
                source_labels.append(label)
                top_form = app_names_by_group.get(source_group_number, Counter()).most_common(1)
                form_label = top_form[0][0] if top_form else label
                source_details.append(f"{label} ({count} matches; {form_label})")
            source_label = ", ".join(source_labels)
            source_detail = "; ".join(source_details)
        else:
            source_label = "No matched intake source"
            source_detail = "No emails from this group matched an application."

        rows.append(
            {
                "group_number": group_number,
                "group_label": group_row["group_label"],
                "participants": group_row["participants"],
                "source_label": source_label,
                "source_detail": source_detail,
                "source_group_numbers": source_group_numbers,
            }
        )

    rows.sort(key=lambda item: -item["group_number"])
    return rows


def _collect_survey_metric_rows(datasets: dict[str, dict], key: str) -> list[dict]:
    rows: list[dict] = []
    for kind in ("emprendedoras", "emprendedoras_final", "mentoras", "mentoras_final"):
        dataset = datasets.get(kind, {})
        if dataset.get("error"):
            continue
        for row in dataset.get(key, []) or []:
            item = dict(row)
            item["dataset"] = dataset.get("title", kind)
            rows.append(item)
    return rows


def _collect_survey_metric_rows_for_kinds(
    datasets: dict[str, dict],
    key: str,
    kinds: tuple[str, ...],
) -> list[dict]:
    rows: list[dict] = []
    for kind in kinds:
        dataset = datasets.get(kind, {})
        if dataset.get("error"):
            continue
        for row in dataset.get(key, []) or []:
            item = dict(row)
            item["dataset"] = dataset.get("title", kind)
            item["kind"] = kind
            rows.append(item)
    return rows


def _completed_group_participant_emails(records: list[dict]) -> set[str]:
    completed_group_numbers = {
        record["group_number"]
        for record in records
        if record.get("group_number") is not None and record.get("group_completed")
    }
    return {
        record["email"]
        for record in records
        if record.get("email") and record.get("group_number") in completed_group_numbers
    }


def _collect_wellbeing_email_scores(
    datasets: dict[str, dict],
    kinds: tuple[str, ...],
) -> dict[str, float]:
    scores: dict[str, float] = {}
    for kind in kinds:
        dataset_scores = datasets.get(kind, {}).get("wellbeing_email_scores") or {}
        scores.update(dataset_scores)
    return scores


def _final_completed_wellbeing_data(
    *,
    top_n: int,
    completed_emails: set[str],
    scoped_group_numbers: set[int] | None = None,
    track_filter: str = "all",
    request=None,
) -> tuple[list[dict], dict[str, float]]:
    if not completed_emails:
        return [], {}
    load_kwargs = {
        "top_n": top_n,
        "scoped_emails": completed_emails,
        "request": request,
    }
    if scoped_group_numbers is not None:
        load_kwargs["scoped_group_numbers"] = scoped_group_numbers
    if track_filter != "all":
        load_kwargs["track_filter"] = track_filter
    datasets, _email_sets = _load_impact_survey_datasets(
        **load_kwargs,
    )
    rows = _collect_survey_metric_rows_for_kinds(
        datasets,
        "wellbeing_rows",
        ("emprendedoras_final", "mentoras_final"),
    )
    scores = _collect_wellbeing_email_scores(
        datasets,
        ("emprendedoras_final", "mentoras_final"),
    )
    return rows, scores


def _final_completed_wellbeing_rows(
    *,
    top_n: int,
    completed_emails: set[str],
    request=None,
) -> list[dict]:
    rows, _scores = _final_completed_wellbeing_data(
        top_n=top_n,
        completed_emails=completed_emails,
        request=request,
    )
    return rows


def _wellbeing_comparison_summary(
    initial_rows: list[dict],
    final_rows: list[dict],
    *,
    initial_scores: dict[str, float] | None = None,
    final_scores: dict[str, float] | None = None,
) -> dict:
    initial = _wellbeing_metric_summary(initial_rows)
    final = _wellbeing_metric_summary(final_rows)
    population_change = None
    if initial.get("avg") is not None and final.get("avg") is not None:
        population_change = round(float(final["avg"]) - float(initial["avg"]), 2)
    initial_scores = initial_scores or {}
    final_scores = final_scores or {}
    paired_emails = sorted(set(initial_scores) & set(final_scores))
    paired_change = None
    if paired_emails:
        paired_change = round(
            sum(final_scores[email] - initial_scores[email] for email in paired_emails)
            / len(paired_emails),
            2,
        )
    change = paired_change if paired_change is not None else population_change
    chart_data = []
    if initial.get("avg") is not None:
        chart_data.append(
            {
                "label": "Initial",
                "value": initial["avg"],
                "color": "#3B82F6",
            }
        )
    if final.get("avg") is not None:
        chart_data.append(
            {
                "label": "Final completed groups",
                "value": final["avg"],
                "color": "#22C55E",
            }
        )
    return {
        "initial": initial,
        "final": final,
        "change": change,
        "population_change": population_change,
        "paired_change": paired_change,
        "paired_responses": len(paired_emails),
        "change_method": "paired participants" if paired_emails else "population averages",
        "chart_data": chart_data,
    }


def _participant_email_sets_by_track(
    records: list[dict],
    *,
    completed_groups_only: bool = False,
) -> dict[str, set[str]]:
    completed_group_numbers = {
        record["group_number"]
        for record in records
        if record.get("group_number") is not None and record.get("group_completed")
    }
    emails_by_track = {"e": set(), "m": set()}
    for record in records:
        track = record.get("track")
        email = record.get("email")
        if track not in emails_by_track or not email:
            continue
        if completed_groups_only and record.get("group_number") not in completed_group_numbers:
            continue
        emails_by_track[track].add(email)
    return emails_by_track


def _survey_response_rate_data(
    participant_records: list[dict],
    email_sets: dict[str, set[str]],
) -> tuple[list[dict], dict]:
    all_participant_emails = _participant_email_sets_by_track(participant_records)
    completed_participant_emails = _participant_email_sets_by_track(
        participant_records,
        completed_groups_only=True,
    )
    all_initial_denominator = all_participant_emails["e"] | all_participant_emails["m"]
    all_final_denominator = completed_participant_emails["e"] | completed_participant_emails["m"]
    all_initial_responses = (
        set(email_sets.get("emprendedoras") or set())
        | set(email_sets.get("mentoras") or set())
    )
    all_final_responses = (
        set(email_sets.get("emprendedoras_final") or set())
        | set(email_sets.get("mentoras_final") or set())
    )

    def row(label: str, responses: set[str], denominator: set[str], color: str) -> dict:
        matched = responses & denominator if denominator else set()
        return {
            "label": label,
            "value": _rate(len(matched), len(denominator)),
            "responses": len(matched),
            "eligible": len(denominator),
            "color": color,
        }

    rows: list[dict] = []
    rows.extend(
        [
            row("All: initial check-in", all_initial_responses, all_initial_denominator, "#6366F1"),
            row("All: final check-in", all_final_responses, all_final_denominator, "#8B5CF6"),
        ]
    )
    for key, prefix, initial_kind, final_kind, initial_color, final_color in (
        ("e", "E", "emprendedoras", "emprendedoras_final", "#3B82F6", "#22C55E"),
        ("m", "M", "mentoras", "mentoras_final", "#14B8A6", "#F59E0B"),
    ):
        rows.extend(
            [
                row(
                    f"{prefix}: initial check-in",
                    set(email_sets.get(initial_kind) or set()),
                    all_participant_emails[key],
                    initial_color,
                ),
                row(
                    f"{prefix}: final check-in",
                    set(email_sets.get(final_kind) or set()),
                    completed_participant_emails[key],
                    final_color,
                ),
            ]
        )
    return rows, {
        "initial_rate": rows[0]["value"],
        "initial_responses": rows[0]["responses"],
        "initial_eligible": rows[0]["eligible"],
        "final_rate": rows[1]["value"],
        "final_responses": rows[1]["responses"],
        "final_eligible": rows[1]["eligible"],
    }


def _chart_rows(rows: list[dict], label_key: str, value_key: str = "count", colors: list[str] | None = None) -> list[dict]:
    palette = colors or [
        "#3B82F6",
        "#14B8A6",
        "#F59E0B",
        "#8B5CF6",
        "#22C55E",
        "#64748B",
        "#EF4444",
        "#06B6D4",
        "#EC4899",
        "#84CC16",
        "#F97316",
        "#6366F1",
        "#0EA5E9",
        "#10B981",
        "#A855F7",
        "#EAB308",
    ]
    data: list[dict] = []
    for index, row in enumerate(rows or []):
        label = str(row.get(label_key) or "").strip()
        if not label:
            continue
        value = row.get(value_key, 0) or 0
        data.append(
            {
                "label": label,
                "value": value,
                "color": row.get("color") or palette[index % len(palette)],
            }
        )
    return data


def _participant_country_chart_data(participant_summary: dict) -> dict:
    tracks = participant_summary.get("tracks", {})
    return {
        "e": _chart_rows(tracks.get("e", {}).get("country_rows", []), "country"),
        "m": _chart_rows(tracks.get("m", {}).get("country_rows", []), "country"),
    }


def _participant_status_chart_data(participant_summary: dict) -> dict:
    tracks = participant_summary.get("tracks", {})
    data: dict[str, list[dict]] = {}
    for track_key in ("e", "m"):
        rows = []
        for row in tracks.get(track_key, {}).get("status_rows", []) or []:
            status = str(row.get("status") or "").strip()
            label = str(row.get("label") or "").strip() or status
            rows.append(
                {
                    "label": label,
                    "value": row.get("count", 0) or 0,
                    "color": PARTICIPANT_STATUS_COLORS.get(status, "#64748B"),
                }
            )
        data[track_key] = rows
    return data


def _graduation_rate_chart_data(participant_summary: dict) -> list[dict]:
    tracks = participant_summary.get("tracks", {})
    overall = participant_summary.get("overall", {})
    return [
        {
            "label": "Emprendedoras",
            "value": tracks.get("e", {}).get("graduation_rate", 0),
            "color": "#3B82F6",
        },
        {
            "label": "Mentoras",
            "value": tracks.get("m", {}).get("graduation_rate", 0),
            "color": "#14B8A6",
        },
        {
            "label": "All",
            "value": overall.get("graduation_rate", 0),
            "color": "#22C55E",
        },
    ]


def _application_conversion_chart_data(conversion_rows: list[dict]) -> list[dict]:
    colors = {
        "Emprendedoras": ("#93C5FD", "#3B82F6", "#22C55E"),
        "Mentoras": ("#99F6E4", "#14B8A6", "#F59E0B"),
        "All": ("#C7D2FE", "#6366F1", "#8B5CF6"),
    }
    data: list[dict] = []
    for row in conversion_rows:
        track = row.get("track")
        listed_color, start_color, grad_color = colors.get(
            track, ("#CBD5E1", "#64748B", "#94A3B8")
        )
        data.append(
            {
                "label": f"{track}: listed",
                "value": row.get("app_to_listed_rate", row.get("app_to_start_rate", 0)),
                "color": listed_color,
            }
        )
        data.append(
            {
                "label": f"{track}: started",
                "value": row.get("app_to_start_rate", 0),
                "color": start_color,
            }
        )
        data.append(
            {
                "label": f"{track}: graduated",
                "value": row.get("app_to_grad_rate", 0),
                "color": grad_color,
            }
        )
    return data


def _alumni_engagement_chart_data(alumni_summary: dict) -> list[dict]:
    return [
        {
            "label": "Known alumni",
            "value": alumni_summary.get("alumni_count", 0) or 0,
            "color": "#22C55E",
        },
        {
            "label": "E returning later as M",
            "value": alumni_summary.get("returnee_count", 0) or 0,
            "color": "#3B82F6",
        },
        {
            "label": "Repeat mentoras",
            "value": alumni_summary.get("repeated_mentor_count", 0) or 0,
            "color": "#14B8A6",
        },
    ]


def _alumni_returnee_chart_data(alumni_summary: dict) -> list[dict]:
    return [
        {
            "label": "Any E/M email overlap",
            "value": alumni_summary.get("cross_role_overlap_count", 0) or 0,
            "color": "#94A3B8",
        },
        {
            "label": "Mentora group starts later",
            "value": alumni_summary.get("returnee_count", 0) or 0,
            "color": "#3B82F6",
        },
    ]


def _repeat_mentor_chart_data(alumni_summary: dict) -> list[dict]:
    return [
        {
            "label": "Repeat mentoras",
            "value": alumni_summary.get("repeated_mentor_count", 0) or 0,
            "color": "#14B8A6",
        }
    ]


def _survey_group_coverage(rows: list[dict], total_responses: int) -> dict:
    counts: Counter[int] = Counter()
    for row in rows:
        for number, count in (row.get("group_counts") or {}).items():
            counts[int(number)] += int(count)
    return {
        "group_rows": [{"number": number, "responses": counts[number]} for number in sorted(counts)],
        "group_count": len(counts),
        "group_label": _impact_group_range_label(counts) if counts else "",
        "unknown_group_responses": max(total_responses - sum(counts.values()), 0),
    }


def _nps_metric_summary(nps_rows: list[dict]) -> dict:
    rows = list(nps_rows or [])
    total_responses = sum(int(row.get("responses") or 0) for row in rows)
    weighted_score = 0.0
    if total_responses:
        weighted_score = sum(
            float(row.get("score") or 0) * int(row.get("responses") or 0)
            for row in rows
        ) / total_responses
    return {
        "score": round(weighted_score, 1) if rows else None,
        "responses": total_responses,
        "rows": rows,
        **_survey_group_coverage(rows, total_responses),
        "chart_data": [
            {
                "label": str(row.get("dataset") or row.get("label") or "Checkpoint")[:36],
                "value": row.get("score", 0),
                "color": "#6366F1",
            }
            for row in rows[:6]
        ],
    }


def _wellbeing_metric_summary(wellbeing_rows: list[dict]) -> dict:
    rows = list(wellbeing_rows or [])
    total_responses = sum(int(row.get("responses") or 0) for row in rows)
    weighted_avg = 0.0
    if total_responses:
        weighted_avg = sum(
            float(row.get("avg") or 0) * int(row.get("responses") or 0)
            for row in rows
        ) / total_responses
    return {
        "avg": round(weighted_avg, 2) if rows else None,
        "responses": total_responses,
        "rows": rows,
        **_survey_group_coverage(rows, total_responses),
        "chart_data": [
            {
                "label": str(row.get("label") or row.get("dataset") or "Field")[:36],
                "value": row.get("avg", 0),
                "color": "#22C55E",
            }
            for row in rows[:6]
        ],
    }


def _impact_milestone_summary(records: list[dict]) -> dict:
    records = list(records)
    total = len(records)
    fields = (
        ("acta", "Acta"),
        ("website", "Website"),
        ("capacitacion", "Capacitación"),
        ("certificacion", "Certificación"),
        ("initial_survey", "Encuesta inicial"),
        ("final_survey", "Encuesta final"),
    )
    rows = []
    for key, label in fields:
        completed = len([record for record in records if record.get(key)])
        rows.append(
            {
                "key": key,
                "label": label,
                "completed": completed,
                "eligible": total,
                "rate": _rate(completed, total),
            }
        )
    return {"participations": total, "rows": rows}


def _impact_qualitative_summary(records: list[dict]) -> dict:
    records = _dedupe_participant_records(list(records))

    def people_with_status(*statuses: str) -> set[str]:
        wanted = set(statuses)
        return {
            record.get("person_key")
            for record in records
            if record.get("person_key") and record.get("status") in wanted
        }

    excellent = people_with_status("E")
    program_dropout = people_with_status("NCP")
    personal_dropout = people_with_status("NCPP")
    hard_contact = people_with_status("D/NC")
    no_response = people_with_status("NCSR")
    return {
        "excellent_count": len(excellent),
        "program_dropout_count": len(program_dropout),
        "personal_dropout_count": len(personal_dropout),
        "no_response_dropout_count": len(no_response),
        "hard_contact_count": len(hard_contact),
        "note": "Structured status signals only; narrative achievements still need a dedicated source.",
    }


def _impact_website_traffic_summary() -> dict:
    now = timezone.now()
    today = now.astimezone(BOGOTA_TIMEZONE).date()
    month_start = today - timedelta(days=29)
    active_since = now - timedelta(minutes=5)
    visits = WebsiteTrafficVisit.objects.all()
    today_values = _website_traffic_period_metrics(visits.filter(visit_date=today))
    month_values = _website_traffic_period_metrics(
        visits.filter(visit_date__gte=month_start)
    )
    all_values = _website_traffic_period_metrics(visits)
    active_visitors = (
        visits.filter(last_seen_at__gte=active_since)
        .values("visitor_id")
        .distinct()
        .count()
    )
    return {
        "scope_label": "Global · website traffic is not affected by group filters",
        "active_visitors": active_visitors,
        "today_visitors": today_values["visitors"],
        "today_pageviews": today_values["pageviews"],
        "month_visitors": month_values["visitors"],
        "month_pageviews": month_values["pageviews"],
        "all_visitors": all_values["visitors"],
        "all_pageviews": all_values["pageviews"],
        "pages_per_visitor_30d": round(
            month_values["pageviews"] / month_values["visitors"], 2
        )
        if month_values["visitors"]
        else 0,
        "tracking_started_at": visits.aggregate(value=Min("first_seen_at")).get("value"),
    }


IMPACT_SOCIAL_CACHE_KEY = "admin:impact:social-reach:latest:v1"
IMPACT_SOCIAL_CACHE_SECONDS = 7 * 24 * 60 * 60


def _cache_impact_social_summary(
    summary: dict,
    *,
    provider: str,
    date_from: date,
    date_to: date,
) -> dict:
    payload = {
        "available": True,
        "provider": provider,
        "followers": int(summary.get("followers") or 0),
        "follower_growth": int(summary.get("follower_growth") or 0),
        "reach": int(summary.get("reach") or 0),
        "post_count": int(summary.get("post_count") or 0),
        "engagement_rate": float(summary.get("engagement_rate") or 0),
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "fetched_at": timezone.localtime(timezone.now()).strftime("%Y-%m-%d %H:%M"),
        "stale": False,
        "error": "",
    }
    cache.set(IMPACT_SOCIAL_CACHE_KEY, payload, timeout=IMPACT_SOCIAL_CACHE_SECONDS)
    return payload


def _impact_social_summary(*, refresh: bool = False) -> dict:
    cached = cache.get(IMPACT_SOCIAL_CACHE_KEY)
    zernio_config = load_zernio_marketing_config()
    if cached and not refresh:
        return cached
    if not zernio_config.is_configured:
        return cached or {
            "available": False,
            "configured": False,
            "error": "Connect Zernio on the Marketing Dashboard to track follower totals.",
        }
    if not refresh:
        return cached or {
            "available": False,
            "configured": True,
            "error": "Use Refresh data once, or open the Marketing Dashboard, to load follower totals.",
        }
    date_from, date_to = default_date_range()
    try:
        summary = ZernioMarketingClient(zernio_config, timeout=8.0).posting_analytics(
            date_from=date_from,
            date_to=date_to,
            account_id="",
        )
        return _cache_impact_social_summary(
            summary,
            provider="zernio",
            date_from=date_from,
            date_to=date_to,
        )
    except Exception as exc:
        if cached:
            stale = dict(cached)
            stale.update({"stale": True, "error": str(exc)})
            return stale
        return {
            "available": False,
            "configured": True,
            "error": f"Could not load social reach: {exc}",
        }


def _impact_course_usage_summary(
    records: list[dict],
    *,
    refresh: bool = False,
) -> dict:
    # Import locally to avoid coupling participant-page startup to the impact
    # dashboard while reusing the exact Wix completion parser/configuration.
    from .admin_profiles_views import (
        _cached_wix_program_completions,
        _fetch_wix_capacitacion_completed_emails,
        _wix_capacitacion_program_name,
    )

    participant_emails = {
        record.get("email") for record in records if record.get("email")
    }
    track_configs = [
        ("mentoras", "Mentoras"),
        ("emprendedoras", "Emprendedoras"),
    ]
    refresh_results: dict[str, tuple[bool, set[str], str]] = {}

    if refresh:
        def fetch(track_slug: str):
            program_name = _wix_capacitacion_program_name(track_slug)
            return track_slug, _fetch_wix_capacitacion_completed_emails(
                program_name=program_name,
                group_num=0,
                track_slug=track_slug,
                participant_pool=set(),
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(fetch, track_slug) for track_slug, _label in track_configs]
            for future in as_completed(futures):
                track_slug, result = future.result()
                refresh_results[track_slug] = result

    rows = []
    all_completed: set[str] = set()
    all_outside: set[str] = set()
    errors = []
    fetched_at = ""
    for track_slug, label in track_configs:
        program_name = _wix_capacitacion_program_name(track_slug)
        cached = _cached_wix_program_completions(program_name)
        completed = {
            _metric_email(value)
            for value in cached.get("emails", [])
            if _metric_email(value)
        }
        if refresh_results.get(track_slug) and not refresh_results[track_slug][0]:
            errors.append(refresh_results[track_slug][2])
        fetched_at = max(fetched_at, str(cached.get("fetched_at") or ""))
        outside = completed - participant_emails
        all_completed |= completed
        all_outside |= outside
        rows.append(
            {
                "track": label,
                "program_name": program_name,
                "completed": len(completed),
                "participant_completions": len(completed & participant_emails),
                "outside_program": len(outside),
            }
        )
    return {
        "available": any(row["completed"] for row in rows) or bool(fetched_at),
        "completed": len(all_completed),
        "participant_completions": len(all_completed & participant_emails),
        "outside_program": len(all_outside),
        "rows": rows,
        "fetched_at": fetched_at,
        "error": " ".join(dict.fromkeys(errors)),
        "note": "Counts Wix course completions whose email is absent from all current and legacy group rosters.",
    }


def _impact_automation_summary() -> dict:
    cutoff = timezone.now() - timedelta(days=30)
    grading = GradingJob.objects.filter(created_at__gte=cutoff)
    pairing = PairingJob.objects.filter(created_at__gte=cutoff)
    grading_done = grading.filter(status=GradingJob.STATUS_DONE).count()
    grading_failed = grading.filter(status=GradingJob.STATUS_FAILED).count()
    pairing_done = pairing.filter(status=PairingJob.STATUS_DONE).count()
    pairing_failed = pairing.filter(status=PairingJob.STATUS_FAILED).count()
    done = grading_done + pairing_done
    failed = grading_failed + pairing_failed
    terminal = done + failed
    durations = []
    for created_at, updated_at in list(
        grading.filter(status__in=[GradingJob.STATUS_DONE, GradingJob.STATUS_FAILED])
        .values_list("created_at", "updated_at")
    ) + list(
        pairing.filter(status__in=[PairingJob.STATUS_DONE, PairingJob.STATUS_FAILED])
        .values_list("created_at", "updated_at")
    ):
        if created_at and updated_at and updated_at >= created_at:
            durations.append((updated_at - created_at).total_seconds())
    webhook_events = DropboxSignWebhookEvent.objects.filter(created_at__gte=cutoff)
    webhook_total = webhook_events.count()
    webhook_processed = webhook_events.filter(processed=True).count()
    check_runs = ParticipantSheetVersion.objects.filter(
        created_at__gte=cutoff,
        action__in=[
            "check_acta",
            "check_capacitacion",
            "check_certificacion",
            "check_encuesta_inicial",
            "check_encuesta_final",
        ],
    ).count()
    return {
        "scope_label": "Global · last 30 days",
        "jobs_done": done,
        "jobs_failed": failed,
        "job_total": terminal,
        "job_success_rate": _rate(done, terminal) if terminal else None,
        "average_job_seconds": round(sum(durations) / len(durations), 1) if durations else None,
        "participant_check_runs": check_runs,
        "webhook_processed": webhook_processed,
        "webhook_total": webhook_total,
        "webhook_success_rate": _rate(webhook_processed, webhook_total)
        if webhook_total
        else None,
    }


def _impact_journey_data(participant_summary: dict, application_summary: dict, overall_summary: dict) -> list[dict]:
    participants = participant_summary.get("overall", {})
    applications = application_summary.get("overall", {})
    return [
        {
            "label": "Applicant reach",
            "value": applications.get("unique", 0),
            "color": "#F59E0B",
        },
        {
            "label": "Workbook rows",
            "value": participants.get("rows", 0),
            "color": "#3B82F6",
        },
        {
            "label": "Started",
            "value": participants.get("started", 0),
            "color": "#14B8A6",
        },
        {
            "label": "Graduated",
            "value": participants.get("graduated", 0),
            "color": "#22C55E",
        },
        {
            "label": "Final check-ins",
            "value": overall_summary.get("final_unique", 0),
            "color": "#8B5CF6",
        },
    ]


def _impact_story_rate_data(participant_summary: dict, conversion_rows: list[dict]) -> list[dict]:
    participants = participant_summary.get("overall", {})
    conversion_all = next((row for row in conversion_rows if row.get("track") == "All"), {})
    tracks = participant_summary.get("tracks", {})
    initial_checks = sum(int(track.get("initial_survey_responses") or 0) for track in tracks.values())
    final_checks = sum(int(track.get("final_survey_responses") or 0) for track in tracks.values())
    participant_rows = int(participants.get("rows") or 0)
    return [
        {
            "label": "Reach -> listed",
            "value": conversion_all.get("app_to_start_rate", 0),
            "color": "#F59E0B",
        },
        {
            "label": "Reach -> graduation",
            "value": conversion_all.get("app_to_grad_rate", 0),
            "color": "#6366F1",
        },
        {
            "label": "Started -> graduation",
            "value": participants.get("graduation_rate", 0),
            "color": "#22C55E",
        },
        {
            "label": "Initial check-in complete",
            "value": _rate(initial_checks, participant_rows),
            "color": "#3B82F6",
        },
        {
            "label": "Final check-in complete",
            "value": _rate(final_checks, participant_rows),
            "color": "#14B8A6",
        },
    ]


def _load_impact_survey_datasets(
    *,
    top_n: int,
    scoped_emails: set[str] | None = None,
    scoped_group_numbers: set[int] | None = None,
    track_filter: str = "all",
    request=None,
    refresh: bool = False,
) -> tuple[dict[str, dict], dict[str, set[str]]]:
    datasets: dict[str, dict] = {}
    email_sets: dict[str, set[str]] = {}
    track_filter = _normalize_impact_track_filter(track_filter)

    def _load(section: dict) -> tuple[str, dict, set[str], Exception | None]:
        kind = section["kind"]
        title = section["title"]
        sheet_url_name = section["sheet_url_name"]
        if track_filter != "all" and section.get("track") != track_filter:
            return kind, {
                "kind": kind,
                "title": title,
                "sheet_url_name": sheet_url_name,
                "responses_count": 0,
                "unique_emails_count": 0,
                "question_count": 0,
                "completion_rows": [],
                "nps_rows": [],
                "wellbeing_rows": [],
                "wellbeing_email_scores": {},
                "excluded_by_track": True,
            }, set(), None
        try:
            kwargs = {"scoped_emails": scoped_emails} if scoped_emails is not None else {}
            if scoped_group_numbers is not None:
                kwargs["scoped_group_numbers"] = scoped_group_numbers
            if refresh:
                kwargs["refresh"] = True
            dataset, email_set = _build_impact_dataset(
                kind,
                title,
                sheet_url_name,
                **kwargs,
            )
            dataset["completion_rows"] = list(dataset.get("completion_rows") or [])[:top_n]
            return kind, dataset, email_set, None
        except Exception as exc:
            dataset = {
                "kind": kind,
                "title": title,
                "sheet_url_name": sheet_url_name,
                "error": str(exc),
                "responses_count": 0,
                "unique_emails_count": 0,
                "question_count": 0,
                "completion_rows": [],
                "nps_rows": [],
                "wellbeing_rows": [],
                "wellbeing_email_scores": {},
            }
            return kind, dataset, set(), exc

    # Each survey is independent. Loading them concurrently keeps a slow Drive
    # response from multiplying the request duration by four.
    results: dict[str, tuple[dict, set[str], Exception | None]] = {}
    with ThreadPoolExecutor(max_workers=min(4, len(IMPACT_SURVEY_SECTIONS))) as executor:
        def _load_and_release(section: dict):
            try:
                return _load(section)
            finally:
                # Worker threads open their own database connection (saved survey copies).
                db_connection.close()

        futures = {executor.submit(_load_and_release, section): section for section in IMPACT_SURVEY_SECTIONS}
        for future in as_completed(futures):
            kind, dataset, email_set, error = future.result()
            results[kind] = (dataset, email_set, error)

    for section in IMPACT_SURVEY_SECTIONS:
        kind = section["kind"]
        dataset, email_set, error = results[kind]
        if error is not None and request is not None:
            messages.error(request, f"Could not load {section['title']}: {error}")
        elif dataset.get("stale") and request is not None:
            messages.warning(
                request,
                f"Showing the last saved {section['title']} data while it updates from Google Drive.",
            )
        datasets[kind] = dataset
        email_sets[kind] = email_set
    return datasets, email_sets


def _impact_linked_group_numbers() -> set[int]:
    """Groups whose Participants page has a linked Google Sheet.

    These are one valid source; completed historical imports are the other.
    Other auto-built or unlinked lists must not inflate the totals.
    """
    return {
        int(number)
        for number, url in GroupParticipantList.objects.filter(group__number__isnull=False)
        .values_list("group__number", "google_sheet_url")
        if str(url or "").strip()
    }


def _impact_group_options() -> list[dict]:
    group_map = {group.number: group for group in FormGroup.objects.order_by("-number")}
    historical_group_numbers = _impact_historical_group_numbers()
    source_group_numbers = _impact_linked_group_numbers() | historical_group_numbers
    return [
        {
            "number": group.number,
            "label": label,
        }
        for group in group_map.values()
        for label in [_impact_group_label(group.number, group_map)]
        if group.number in source_group_numbers
        and _impact_group_is_program(group, historical_group_numbers)
    ]


def _impact_report_group_options(group_numbers: set[int] | None) -> list[dict]:
    selected = group_numbers or set()
    return [
        {**group, "selected": group["number"] in selected}
        for group in _impact_group_options()
    ]


def _impact_allowed_group_numbers() -> set[int]:
    group_map = {group.number: group for group in FormGroup.objects.all()}
    historical_group_numbers = _impact_historical_group_numbers()
    source_group_numbers = _impact_linked_group_numbers() | historical_group_numbers
    return {
        int(group.number)
        for group in group_map.values()
        if group.number in source_group_numbers
        and _impact_group_is_program(group, historical_group_numbers)
    }


def _impact_year_options() -> list[int]:
    group_map = {group.number: group for group in FormGroup.objects.exclude(year__isnull=True)}
    historical_group_numbers = _impact_historical_group_numbers()
    source_group_numbers = _impact_linked_group_numbers() | historical_group_numbers
    years = {
        int(group.year)
        for group in group_map.values()
        if group.year
        and group.number in source_group_numbers
        and _impact_group_is_program(group, historical_group_numbers)
    }
    return sorted(years, reverse=True)


def _parse_impact_group_numbers(raw_values: list[str]) -> set[int]:
    group_numbers: set[int] = set()
    for raw in raw_values:
        for part in str(raw or "").split(","):
            value = part.strip()
            if not value:
                continue
            try:
                group_numbers.add(int(value))
            except ValueError:
                continue
    return group_numbers


def _impact_allowed_group_filter(group_numbers: set[int] | None) -> set[int] | None:
    if group_numbers is None:
        return None
    return {group_number for group_number in group_numbers if group_number in _impact_allowed_group_numbers()}


def _normalize_impact_track_filter(raw: str | None) -> str:
    value = str(raw or "all").strip().lower()
    return value if value in {"all", "e", "m"} else "all"


def _parse_impact_year(raw: str | None) -> int | None:
    value = str(raw or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _filter_records_by_impact_scope(
    records: list[dict],
    *,
    group_numbers: set[int] | None = None,
    year: int | None = None,
    track_filter: str = "all",
) -> list[dict]:
    track_filter = _normalize_impact_track_filter(track_filter)
    return [
        record
        for record in records
        if record.get("group_completed")
        and (group_numbers is None or record.get("group_number") in group_numbers)
        and (year is None or record.get("group_year") == year)
        and (track_filter == "all" or record.get("track") == track_filter)
    ]


def _impact_group_short_label(group: FormGroup | None, group_number: int) -> str:
    return _impact_group_label(group_number, {group.number: group} if group is not None else None)


def _impact_group_scope_label(group_numbers: set[int] | None) -> str:
    if group_numbers is None:
        return "All groups in this view"
    groups_by_number = {
        group.number: group
        for group in FormGroup.objects.filter(number__in=group_numbers)
    }
    labels = [
        _impact_group_short_label(groups_by_number.get(group_number), group_number)
        for group_number in sorted(group_numbers)
    ]
    if len(labels) > 8:
        return _impact_group_range_label(group_numbers)
    return ", ".join(labels) if labels else "No groups selected"


def _impact_track_label(track_filter: str) -> str:
    return {
        "e": "Emprendedoras",
        "m": "Mentoras",
        "all": "Mentoras and Emprendedoras",
    }.get(_normalize_impact_track_filter(track_filter), "Mentoras and Emprendedoras")


def _impact_scope_label(
    group_numbers: set[int] | None,
    *,
    year: int | None = None,
    track_filter: str = "all",
) -> str:
    parts = [_impact_group_scope_label(group_numbers)]
    if year is not None:
        parts.append(str(year))
    if _normalize_impact_track_filter(track_filter) != "all":
        parts.append(_impact_track_label(track_filter))
    return " / ".join(parts)


def _impact_report_filename(group_numbers: set[int] | None) -> str:
    if not group_numbers:
        return "impact_report_all_groups.pdf"
    joined = "-".join(str(group_number) for group_number in sorted(group_numbers))
    return f"impact_report_groups_{joined}.pdf"


def _impact_dashboard_format_value(value, suffix: str = "") -> str:
    try:
        numeric = float(value or 0)
    except (TypeError, ValueError):
        return f"{value}{suffix}"
    rounded = round(numeric, 1)
    text = f"{rounded:.1f}".rstrip("0").rstrip(".")
    return f"{text}{suffix}"


def _impact_dashboard_bar_rows(
    data: list[dict],
    *,
    min_value: float = 0,
    max_value: float | None = None,
    suffix: str = "",
) -> list[dict]:
    values = []
    for item in data or []:
        try:
            values.append(float(item.get("value") or 0))
        except (TypeError, ValueError):
            values.append(0.0)
    upper = float(max_value) if max_value is not None else max(values + [1])
    lower = float(min_value)
    value_range = max(upper - lower, 1)
    has_zero = lower < 0 < upper
    zero_pct = ((0 - lower) / value_range) * 100 if has_zero else 0
    rows = []
    for item, raw_value in zip(data or [], values):
        label = str(item.get("label") or "")
        if not label:
            continue
        clamped = max(lower, min(upper, raw_value))
        value_pct = ((clamped - lower) / value_range) * 100
        left = min(zero_pct, value_pct) if has_zero else 0
        width = abs(value_pct - zero_pct) if has_zero else max(1, value_pct)
        rows.append(
            {
                **item,
                "bar_left": round(left, 3),
                "bar_width": round(width, 3),
                "bar_zero_pct": round(zero_pct, 3),
                "bar_has_zero": has_zero,
                "bar_display_value": item.get("display_value")
                if item.get("display_value") is not None
                else _impact_dashboard_format_value(raw_value, suffix),
            }
        )
    return rows


def _impact_dashboard_donut(data: list[dict]) -> dict:
    rows = [
        {
            "label": str(item.get("label") or ""),
            "value": float(item.get("value") or 0),
            "color": item.get("color") or "#94a3b8",
        }
        for item in data or []
        if item.get("value")
    ]
    total = sum(item["value"] for item in rows)
    if total <= 0:
        return {"total": 0, "background": "#e5e7eb", "legend": []}
    current = 0.0
    parts = []
    legend = []
    for item in rows:
        start = (current / total) * 360
        current += item["value"]
        end = (current / total) * 360
        parts.append(f"{item['color']} {start:.3f}deg {end:.3f}deg")
        legend.append(
            {
                **item,
                "value_display": _impact_dashboard_format_value(item["value"]),
                "pct": round((item["value"] / total) * 100, 1),
            }
        )
    return {
        "total": _impact_dashboard_format_value(total),
        "background": f"conic-gradient({', '.join(parts)})",
        "legend": legend,
    }


def _impact_group_chart(group_rows: list[dict]) -> list[dict]:
    rows = sorted(
        (row for row in group_rows or [] if row.get("group_number") is not None),
        key=lambda row: row["group_number"],
    )
    peak = max([row.get("participants") or 0 for row in rows] + [1])
    return [
        {
            "number": row["group_number"],
            "label": row.get("group_label") or f"Group {row['group_number']}",
            "count": row.get("participants") or 0,
            "height": max(3, round((row.get("participants") or 0) / peak * 100)),
        }
        for row in rows
    ]


def _prepare_impact_dashboard_chart_context(context: dict) -> dict:
    context["group_chart"] = _impact_group_chart(context.get("started_group_chart_rows") or [])
    country_data = context.get("participant_country_chart_data") or {}
    status_data = context.get("participant_status_chart_data") or {}
    context.update(
        {
            "country_e_donut": _impact_dashboard_donut(country_data.get("e", [])),
            "country_m_donut": _impact_dashboard_donut(country_data.get("m", [])),
            "status_e_bar_rows": _impact_dashboard_bar_rows(status_data.get("e", [])),
            "status_m_bar_rows": _impact_dashboard_bar_rows(status_data.get("m", [])),
            "graduation_rate_bar_rows": _impact_dashboard_bar_rows(
                context.get("graduation_rate_chart_data") or [],
                max_value=100,
                suffix="%",
            ),
            "application_conversion_bar_rows": _impact_dashboard_bar_rows(
                context.get("application_conversion_chart_data") or [],
                max_value=100,
                suffix="%",
            ),
            "alumni_returnee_bar_rows": _impact_dashboard_bar_rows(
                context.get("alumni_returnee_chart_data") or []
            ),
            "repeat_mentor_bar_rows": _impact_dashboard_bar_rows(
                context.get("repeat_mentor_chart_data") or []
            ),
            "nps_bar_rows": _impact_dashboard_bar_rows(
                (context.get("nps_summary") or {}).get("chart_data") or [],
                min_value=-100,
                max_value=100,
            ),
            "wellbeing_bar_rows": _impact_dashboard_bar_rows(
                (context.get("wellbeing_summary") or {}).get("chart_data") or []
            ),
            "survey_response_rate_bar_rows": _impact_dashboard_bar_rows(
                context.get("survey_response_rate_data") or [],
                max_value=100,
                suffix="%",
            ),
        }
    )
    return context


def _build_group_impact_report_payload(
    group_numbers: set[int] | None = None,
    *,
    year: int | None = None,
    track_filter: str = "all",
) -> dict:
    group_numbers = _impact_allowed_group_filter(group_numbers)
    track_filter = _normalize_impact_track_filter(track_filter)
    all_roster_records: list[dict] = []
    all_records = _participant_records(roster_records=all_roster_records)
    participant_records = _filter_records_by_impact_scope(
        all_records,
        group_numbers=group_numbers,
        year=year,
        track_filter=track_filter,
    )
    scoped_roster_records = _filter_records_by_impact_scope(
        all_roster_records,
        group_numbers=group_numbers,
        year=year,
        track_filter=track_filter,
    )
    community_records = _filter_records_by_impact_scope(
        all_records,
        group_numbers=group_numbers,
        year=year,
        track_filter="all",
    )
    filtered_group_numbers = {
        int(record["group_number"])
        for record in participant_records
        if record.get("group_number") is not None
    }
    summary_group_numbers = group_numbers if group_numbers is not None else (filtered_group_numbers if year is not None else None)
    participant_summary = _participant_summary(participant_records, group_numbers=summary_group_numbers)
    started_participant_summary = _participant_summary(
        [record for record in participant_records if record.get("started")],
        group_numbers=summary_group_numbers,
    )
    cohort_overview = _impact_cohort_overview(participant_records)
    group_source_rows = _group_recruitment_source_rows(participant_records, group_numbers)
    application_group_numbers = summary_group_numbers
    if group_numbers is not None:
        inferred_source_groups = {
            int(source_group_number)
            for row in group_source_rows
            for source_group_number in row.get("source_group_numbers", [])
        }
        if inferred_source_groups:
            application_group_numbers = inferred_source_groups
    application_summary = _application_summary(application_group_numbers, track_filter=track_filter)
    conversion_rows = _conversion_summary(participant_summary, application_summary, participant_records)
    alumni_summary = _alumni_mentor_summary(community_records)
    participant_emails = {
        record["email"]
        for record in participant_records
        if record.get("email")
    }
    completed_participant_emails = _completed_group_participant_emails(participant_records)
    survey_group_scope = filtered_group_numbers
    datasets, email_sets = _load_impact_survey_datasets(
        top_n=10,
        scoped_emails=participant_emails,
        scoped_group_numbers=survey_group_scope,
        track_filter=track_filter,
    )
    nps_rows = _collect_survey_metric_rows(datasets, "nps_rows")
    initial_wellbeing_rows = _collect_survey_metric_rows_for_kinds(
        datasets,
        "wellbeing_rows",
        ("emprendedoras", "mentoras"),
    )
    initial_wellbeing_scores = _collect_wellbeing_email_scores(
        datasets,
        ("emprendedoras", "mentoras"),
    )
    final_wellbeing_rows, final_wellbeing_scores = _final_completed_wellbeing_data(
        top_n=10,
        completed_emails=completed_participant_emails,
        scoped_group_numbers=survey_group_scope,
        track_filter=track_filter,
    )
    wellbeing_summary = _wellbeing_comparison_summary(
        initial_wellbeing_rows,
        final_wellbeing_rows,
        initial_scores=initial_wellbeing_scores,
        final_scores=final_wellbeing_scores,
    )
    survey_response_rate_data, survey_response_summary = _survey_response_rate_data(
        participant_records,
        email_sets,
    )
    return {
        "group_numbers": group_numbers,
        "group_label": _impact_scope_label(group_numbers, year=year, track_filter=track_filter),
        "filter_year": year,
        "track_filter": track_filter,
        "generated_at": timezone.localtime(timezone.now()).strftime("%Y-%m-%d %H:%M"),
        "combined_group_summary": _impact_combined_group_summary(
            participant_records, all_records, roster_records=scoped_roster_records,
        ),
        "participant_summary": participant_summary,
        "started_participant_summary": started_participant_summary,
        "cohort_overview": cohort_overview,
        "application_summary": application_summary,
        "conversion_rows": conversion_rows,
        "funnel": _impact_funnel_summary(
            participant_records, application_summary, track_filter=track_filter
        ),
        "scope_notes": _impact_scope_notes(
            participant_records, application_summary, datasets=datasets
        ),
        "country_table": _impact_country_table(started_participant_summary),
        "alumni_summary": alumni_summary,
        "milestone_summary": _impact_milestone_summary(participant_records),
        "qualitative_summary": _impact_qualitative_summary(participant_records),
        "automation_summary": _impact_automation_summary(),
        "group_source_rows": group_source_rows,
        "started_group_chart_rows": _impact_started_group_chart_rows(participant_records),
        "participant_country_chart_data": _participant_country_chart_data(started_participant_summary),
        "participant_status_chart_data": _participant_status_chart_data(participant_summary),
        "graduation_rate_chart_data": _graduation_rate_chart_data(participant_summary),
        "application_conversion_chart_data": _application_conversion_chart_data(conversion_rows),
        "alumni_engagement_chart_data": _alumni_engagement_chart_data(alumni_summary),
        "alumni_returnee_chart_data": _alumni_returnee_chart_data(alumni_summary),
        "repeat_mentor_chart_data": _repeat_mentor_chart_data(alumni_summary),
        "survey_response_rate_data": survey_response_rate_data,
        "survey_response_summary": survey_response_summary,
        "nps_rows": nps_rows[:8],
        "wellbeing_rows": (initial_wellbeing_rows + final_wellbeing_rows)[:8],
        "nps_summary": _nps_metric_summary(nps_rows),
        "wellbeing_summary": wellbeing_summary,
        "participant_status_key": _participant_status_key(),
        "survey_source_note": (
            "Survey metrics are limited to known group-record emails and use the survey group column for group filters."
        ),
    }


def _impact_pdf_value(value, suffix: str = "") -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        text = f"{value:.1f}".rstrip("0").rstrip(".")
    else:
        text = str(value)
    return f"{text}{suffix}"


def _impact_pdf_draw_cards(ax, cards: list[dict], columns: int = 5, rows: int = 2) -> None:
    from matplotlib.patches import Rectangle

    ax.axis("off")
    gap_x = 0.018
    gap_y = 0.055
    card_w = (1 - gap_x * (columns - 1)) / columns
    card_h = (1 - gap_y * (rows - 1)) / rows
    for index, card in enumerate(cards[: columns * rows]):
        row = index // columns
        col = index % columns
        x = col * (card_w + gap_x)
        y = 1 - (row + 1) * card_h - row * gap_y
        ax.add_patch(
            Rectangle(
                (x, y),
                card_w,
                card_h,
                transform=ax.transAxes,
                facecolor="#f8fbff",
                edgecolor="#d7e2ef",
                linewidth=1,
            )
        )
        ax.add_patch(
            Rectangle(
                (x, y + card_h - 0.018),
                card_w,
                0.018,
                transform=ax.transAxes,
                facecolor=card.get("color", "#3B82F6"),
                edgecolor=card.get("color", "#3B82F6"),
                linewidth=0,
            )
        )
        ax.text(
            x + 0.02,
            y + card_h - 0.035,
            textwrap.fill(str(card["label"]), width=22),
            transform=ax.transAxes,
            fontsize=7.2,
            color="#475569",
            weight="bold",
            va="top",
        )
        ax.text(
            x + 0.02,
            y + card_h * 0.43,
            str(card["value"]),
            transform=ax.transAxes,
            fontsize=18,
            color="#111827",
            weight="bold",
            va="center",
        )
        if card.get("note"):
            ax.text(
                x + 0.02,
                y + 0.018,
                textwrap.fill(str(card["note"]), width=30),
                transform=ax.transAxes,
                fontsize=6.4,
                color="#64748b",
                va="bottom",
            )


def _impact_pdf_draw_barh(
    ax,
    data: list[dict],
    title: str,
    suffix: str = "",
    max_value: float | None = None,
    min_value: float | None = 0,
) -> None:
    labels = [item["label"] for item in data]
    values = [float(item.get("value") or 0) for item in data]
    colors = [item.get("color") or "#3B82F6" for item in data]
    ax.set_title(title, loc="left", fontsize=10, color="#1f2937", weight="bold", pad=8)
    if not labels:
        ax.text(0.5, 0.5, "No data available", ha="center", va="center", color="#64748b")
        ax.axis("off")
        return

    y_positions = list(range(len(labels)))
    ax.barh(y_positions, values, color=colors, height=0.48)
    ax.set_yticks(y_positions)
    wrapped_labels = [textwrap.fill(label, width=18) for label in labels]
    ax.set_yticklabels(wrapped_labels, fontsize=7.2)
    ax.invert_yaxis()
    lower = min_value if min_value is not None else min(values + [0])
    upper = max_value if max_value is not None else max(values + [1])
    if lower == upper:
        upper = lower + 1
    if lower < 0 < upper:
        ax.axvline(0, color="#94a3b8", linewidth=0.8)
    ax.set_xlim(lower, upper)
    ax.grid(axis="x", color="#e5ecf5", linewidth=0.7)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.tick_params(axis="x", labelsize=7, colors="#64748b")
    range_width = max(upper - lower, 1)
    for y, value in zip(y_positions, values):
        if value < 0:
            if value <= lower + (range_width * 0.08):
                text_x = value + (range_width * 0.02)
                ha = "left"
            else:
                text_x = value - (range_width * 0.02)
                ha = "right"
        else:
            if value >= upper - (range_width * 0.08):
                text_x = value - (range_width * 0.02)
                ha = "right"
            else:
                text_x = value + (range_width * 0.02)
                ha = "left"
        ax.text(
            text_x,
            y,
            _impact_pdf_value(value, suffix),
            va="center",
            ha=ha,
            fontsize=8,
            color="#334155",
        )


def _impact_pdf_draw_pie(ax, data: list[dict], title: str) -> None:
    ax.set_title(title, loc="left", fontsize=10, color="#1f2937", weight="bold", pad=8)
    labels = [str(item.get("label") or "") for item in data if (item.get("value") or 0)]
    values = [float(item.get("value") or 0) for item in data if (item.get("value") or 0)]
    colors = [item.get("color") or "#3B82F6" for item in data if (item.get("value") or 0)]
    if not values:
        ax.text(0.5, 0.5, "No data available", ha="center", va="center", color="#64748b")
        ax.axis("off")
        return
    total = sum(values)
    chart_labels = [
        f"{label} ({int(value) if value.is_integer() else value:g})"
        for label, value in zip(labels, values)
    ]
    ax.pie(
        values,
        labels=chart_labels,
        colors=colors,
        startangle=90,
        counterclock=False,
        textprops={"fontsize": 7, "color": "#334155"},
        wedgeprops={"linewidth": 0.8, "edgecolor": "white"},
    )
    ax.text(0, 0, _impact_pdf_value(total), ha="center", va="center", fontsize=10, weight="bold", color="#111827")
    ax.axis("equal")


def _impact_pdf_draw_table(ax, title: str, columns: list[str], rows: list[list], font_size: int = 7) -> None:
    ax.axis("off")
    ax.set_title(title, loc="left", fontsize=10, color="#1f2937", weight="bold", pad=8)
    if not rows:
        ax.text(0.02, 0.78, "No data available", color="#64748b", fontsize=8)
        return
    table = ax.table(
        cellText=[[str(cell) for cell in row] for row in rows],
        colLabels=columns,
        loc="upper left",
        cellLoc="left",
        colLoc="left",
        bbox=[0, 0, 1, 0.88],
    )
    table.auto_set_font_size(False)
    table.set_fontsize(font_size)
    for (row, _col), cell in table.get_celld().items():
        cell.set_edgecolor("#d7e2ef")
        cell.set_linewidth(0.5)
        if row == 0:
            cell.set_facecolor("#eef4fb")
            cell.set_text_props(weight="bold", color="#334155")
        else:
            cell.set_facecolor("#ffffff")


def _render_group_impact_report_pdf(payload: dict) -> bytes:
    import os
    import tempfile

    os.environ.setdefault("MPLCONFIGDIR", tempfile.gettempdir())
    os.environ.setdefault("XDG_CACHE_HOME", tempfile.gettempdir())

    import matplotlib

    matplotlib.use("Agg", force=True)
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_pdf import PdfPages

    participant_summary = payload["participant_summary"]
    started_summary = payload.get("started_participant_summary", participant_summary)
    cohort_overview = payload.get("cohort_overview", {})
    application_summary = payload["application_summary"]
    conversion_rows = payload["conversion_rows"]
    alumni_summary = payload["alumni_summary"]
    overall_participants = participant_summary["overall"]
    overall_apps = application_summary["overall"]
    conversion_all = next((row for row in conversion_rows if row["track"] == "All"), {})
    nps_summary = payload.get("nps_summary", {})
    wellbeing_summary = payload.get("wellbeing_summary", {})
    survey_response_summary = payload.get("survey_response_summary", {})
    milestone_summary = payload.get("milestone_summary", {})
    milestone_rows = {
        row.get("key"): row for row in milestone_summary.get("rows", [])
    }
    qualitative_summary = payload.get("qualitative_summary", {})
    automation_summary = payload.get("automation_summary", {})
    country_data = payload.get("participant_country_chart_data", {})
    status_data = payload.get("participant_status_chart_data", {})
    buffer = io.BytesIO()

    cards = [
        {
            "label": "Number of Participants",
            "value": started_summary["overall"]["unique"],
            "note": (
                f"Women who started · "
                f"E {started_summary['tracks'].get('e', {}).get('unique', 0)} / "
                f"M {started_summary['tracks'].get('m', {}).get('unique', 0)}"
            ),
            "color": "#3B82F6",
        },
        {
            "label": "Number of Cohorts",
            "value": cohort_overview.get("cohort_count", 0),
            "note": "Groups sharing start and end dates",
            "color": "#3B82F6",
        },
        {
            "label": "Graduation Rate",
            "value": _impact_pdf_value(overall_participants["graduation_rate"], "%"),
            "note": (
                f"{overall_participants.get('graduation_graduated', 0)} graduated of "
                f"{overall_participants.get('graduation_eligible', 0)} who started "
                "(Activa + Graduada + NC - Personal/Programa/Sin Respuesta)"
            ),
            "color": "#22C55E",
        },
        {
            "label": "Number of Applicants",
            "value": overall_apps["unique"],
            "note": "Application records linked by email, cédula or WhatsApp",
            "color": "#F59E0B",
        },
        {
            "label": "Application Conversion",
            "value": _impact_pdf_value(conversion_all.get("app_to_start_rate", 0), "%"),
            "note": (
                f"{conversion_all.get('started_from_app', 0)} started · "
                f"{conversion_all.get('listed_from_app', 0)} listed of {overall_apps['unique']} applicants"
            ),
            "color": "#6366F1",
        },
        {
            "label": "Number of Groups",
            "value": cohort_overview.get("group_count", 0),
            "note": "Numbered finished groups with records",
            "color": "#8B5CF6",
        },
        {
            "label": "E Returned as Mentoras",
            "value": alumni_summary["returnee_count"],
            "note": (
                f"{alumni_summary.get('returnee_rate', 0)}% of "
                f"{alumni_summary.get('emprendedora_count', 0)} E starters"
            ),
            "color": "#22C55E",
        },
        {
            "label": "Repeat Mentoras",
            "value": alumni_summary["repeated_mentor_count"],
            "note": (
                f"{alumni_summary.get('repeat_mentor_rate', 0)}% of "
                f"{alumni_summary.get('mentora_count', 0)} M starters"
            ),
            "color": "#14B8A6",
        },
        {
            "label": "Known Graduates",
            "value": alumni_summary.get("alumni_count", 0),
            "note": "Unique people with Graduada status",
            "color": "#0EA5E9",
        },
        {
            "label": "NPS",
            "value": _impact_pdf_value(nps_summary.get("score")),
            "note": (
                f"{nps_summary.get('responses', 0)} valid answers; "
                f"{nps_summary.get('group_label') or 'groups unavailable'}"
            ),
            "color": "#6366F1",
        },
        {
            "label": "Quality of Life",
            "value": _impact_pdf_value((wellbeing_summary.get("final") or {}).get("avg")),
            "note": (
                f"Start {(wellbeing_summary.get('initial') or {}).get('responses', 0)}; "
                f"finish {(wellbeing_summary.get('final') or {}).get('responses', 0)} answers; "
                f"{wellbeing_summary.get('paired_responses', 0)} paired women"
            ),
            "color": "#22C55E",
        },
        {
            "label": "Survey Response Rate",
            "value": _impact_pdf_value(survey_response_summary.get("final_rate", 0), "%"),
            "note": (
                f"{survey_response_summary.get('final_responses', 0)} of "
                f"{survey_response_summary.get('final_eligible', 0)} final eligible"
            ),
            "color": "#F59E0B",
        },
    ]

    def milestone_card(key: str, color: str) -> dict:
        row = milestone_rows.get(key, {})
        return {
            "label": row.get("label", key.replace("_", " ").title()),
            "value": _impact_pdf_value(row.get("rate", 0), "%"),
            "note": f"{row.get('completed', 0)} of {row.get('eligible', 0)} group records",
            "color": color,
        }

    expanded_cards = [
        {
            "label": "Historical Group Records",
            "value": overall_participants.get("historical_participations", 0),
            "note": "Includes selected women who did not start",
            "color": "#8B5CF6",
        },
        milestone_card("acta", "#22C55E"),
        milestone_card("website", "#3B82F6"),
        milestone_card("capacitacion", "#14B8A6"),
        milestone_card("certificacion", "#6366F1"),
        milestone_card("initial_survey", "#F59E0B"),
        milestone_card("final_survey", "#F97316"),
        {
            "label": "Excelente / Testimonial",
            "value": qualitative_summary.get("excellent_count", 0),
            "note": "Recorded group status",
            "color": "#22C55E",
        },
        {
            "label": "Automation Success · 30 Days",
            "value": _impact_pdf_value(automation_summary.get("job_success_rate"), "%")
            if automation_summary.get("job_total")
            else "-",
            "note": (
                f"{automation_summary.get('jobs_done', 0)} completed · "
                f"{automation_summary.get('jobs_failed', 0)} failed"
            ),
            "color": "#64748B",
        },
    ]

    with PdfPages(buffer) as pdf:
        fig = plt.figure(figsize=(11, 8.5), facecolor="white")
        fig.text(0.06, 0.94, "Club Emprendo Impact Report", fontsize=20, weight="bold", color="#111827")
        fig.text(0.06, 0.905, f"Groups: {payload['group_label']}", fontsize=10, color="#334155")
        fig.text(0.06, 0.882, f"Generated: {payload['generated_at']}", fontsize=8, color="#64748b")
        fig.text(
            0.06,
            0.852,
            "Metrics from group rosters, intake records, and matching impact surveys where available.",
            fontsize=8,
            color="#64748b",
        )
        grid = fig.add_gridspec(
            1,
            left=0.06,
            right=0.95,
            top=0.82,
            bottom=0.06,
        )
        _impact_pdf_draw_cards(fig.add_subplot(grid[0, 0]), cards, columns=3, rows=4)
        pdf.savefig(fig)
        plt.close(fig)

        cohort_rows = cohort_overview.get("rows", [])
        for offset in range(0, len(cohort_rows), 16):
            fig = plt.figure(figsize=(11, 8.5), facecolor="white")
            fig.text(0.06, 0.94, "Cohorts and Groups", fontsize=18, weight="bold", color="#111827")
            fig.text(0.06, 0.91, f"Groups: {payload['group_label']}", fontsize=9, color="#64748b")
            ax = fig.add_axes([0.06, 0.08, 0.89, 0.79])
            _impact_pdf_draw_table(
                ax,
                "",
                ["Cohort dates", "Numbered groups", "Groups in cohort"],
                [
                    [row["label"], ", ".join(map(str, row["group_numbers"])), row["group_count"]]
                    for row in cohort_rows[offset:offset + 16]
                ],
                font_size=9,
            )
            pdf.savefig(fig)
            plt.close(fig)

        dropout_rows = (payload.get("funnel") or {}).get("dropout_reasons", [])
        if dropout_rows:
            fig = plt.figure(figsize=(11, 8.5), facecolor="white")
            fig.text(0.06, 0.94, "Dropout Reasons", fontsize=18, weight="bold", color="#111827")
            fig.text(0.06, 0.90, f"{(payload.get('funnel') or {}).get('summary', {}).get('dropped_out', 0)} women dropped out", fontsize=10, color="#334155")
            ax = fig.add_axes([0.06, 0.32, 0.89, 0.48])
            _impact_pdf_draw_table(
                ax, "", ["Recorded reason", "Women", "Share of dropouts"],
                [[row["label"], row["count"], f"{row['pct']}%"] for row in dropout_rows],
                font_size=10,
            )
            fig.text(0.06, 0.20, "One reason per woman; the latest recorded dropout group is used when multiple reasons exist.", fontsize=9, color="#64748b")
            fig.text(0.06, 0.16, "Graduates are excluded from the dropout total.", fontsize=9, color="#64748b")
            pdf.savefig(fig)
            plt.close(fig)

        fig = plt.figure(figsize=(11, 8.5), facecolor="white")
        fig.text(0.06, 0.94, "Expanded Impact Tracking", fontsize=18, weight="bold", color="#111827")
        fig.text(0.06, 0.91, f"Groups: {payload['group_label']}", fontsize=9, color="#64748b")
        fig.text(
            0.06,
            0.882,
            "Group measures include uploaded legacy groups; website, social, course, and automation measures are global.",
            fontsize=8,
            color="#64748b",
        )
        grid = fig.add_gridspec(
            1,
            left=0.06,
            right=0.95,
            top=0.85,
            bottom=0.06,
        )
        _impact_pdf_draw_cards(fig.add_subplot(grid[0, 0]), expanded_cards, columns=3, rows=4)
        pdf.savefig(fig)
        plt.close(fig)

        fig = plt.figure(figsize=(11, 8.5), facecolor="white")
        fig.text(0.06, 0.94, "Metric Definitions", fontsize=18, weight="bold", color="#111827")
        fig.text(0.06, 0.91, f"Groups: {payload['group_label']}", fontsize=9, color="#64748b")
        notes_ax = fig.add_axes([0.06, 0.08, 0.89, 0.78])
        notes_ax.axis("off")
        notes = [
            "Participants: distinct women who started in finished groups, in either role. Started participations count each group and role entry.",
            "Dropout reasons: NC - Programa, NC - Sin Respuesta or NC - Personal; one latest recorded reason per woman, excluding graduates.",
            "Cohort: numbered groups with the same recorded start day, month and year, and end month and year. Only finished groups are displayed.",
            "Application conversion: application records linked to a woman who started by email, cédula or WhatsApp.",
            "Graduation rate: Graduada divided by Activa, Graduada, NC - Personal, NC - Programa and NC - Sin Respuesta in completed groups. Every other status is excluded from this rate.",
            "Alumni returnee: a Mentora group must start after the same email's earlier Emprendedora group. Rates use all E and M starters in each role.",
            "Group source: inferred by matching roster emails to application emails.",
            payload["survey_source_note"],
            "Awaiting a reliable source: collaborations, group activities, narrative achievements, program expenses and ratios, spend per woman impacted, and team size.",
        ]
        status_key = "; ".join(
            f"{item['code']}={item['label']}" for item in payload["participant_status_key"]
        )
        status_lines = textwrap.wrap(f"Estatus key: {status_key}", width=132)
        for index, note in enumerate(notes + status_lines):
            prefix = "- " if index < len(notes) else "  "
            notes_ax.text(0, 0.94 - index * 0.075, f"{prefix}{note}", fontsize=9, color="#334155")
        pdf.savefig(fig)
        plt.close(fig)

        fig = plt.figure(figsize=(11, 8.5), facecolor="white")
        fig.text(0.06, 0.94, "Community and Surveys", fontsize=18, weight="bold", color="#111827")
        fig.text(0.06, 0.91, f"Groups: {payload['group_label']}", fontsize=9, color="#64748b")
        grid = fig.add_gridspec(
            1,
            1,
            left=0.10,
            right=0.96,
            top=0.82,
            bottom=0.12,
        )
        group_rows = [
            [row["group_label"][:44], row["participants"]]
            for row in payload.get("group_source_rows", [])[:20]
        ]
        _impact_pdf_draw_table(
            fig.add_subplot(grid[0, 0]),
            "Records by group",
            ["Group", "Group records"],
            group_rows,
            font_size=7,
        )
        pdf.savefig(fig)
        plt.close(fig)

        fig = plt.figure(figsize=(11, 8.5), facecolor="white")
        fig.text(0.06, 0.94, "Conversion, Graduation, and Survey Response", fontsize=18, weight="bold", color="#111827")
        fig.text(0.06, 0.91, f"Groups: {payload['group_label']}", fontsize=9, color="#64748b")
        grid = fig.add_gridspec(
            2,
            2,
            left=0.12,
            right=0.96,
            top=0.86,
            bottom=0.08,
            hspace=0.35,
            wspace=0.55,
        )
        _impact_pdf_draw_barh(
            fig.add_subplot(grid[0, 0]),
            payload["graduation_rate_chart_data"],
            "Graduation rate",
            suffix="%",
            max_value=100,
        )
        _impact_pdf_draw_barh(
            fig.add_subplot(grid[0, 1]),
            payload["application_conversion_chart_data"],
            "Application conversion",
            suffix="%",
            max_value=100,
        )
        _impact_pdf_draw_barh(
            fig.add_subplot(grid[1, 0]),
            payload["survey_response_rate_data"],
            "Survey response rate",
            suffix="%",
            max_value=100,
        )
        pdf.savefig(fig)
        plt.close(fig)

        fig = plt.figure(figsize=(11, 8.5), facecolor="white")
        fig.text(0.06, 0.94, "Alumni Engagement, NPS, and Quality of Life", fontsize=18, weight="bold", color="#111827")
        fig.text(0.06, 0.91, f"Groups: {payload['group_label']}", fontsize=9, color="#64748b")
        fig.text(
            0.06, 0.885,
            f"NPS: {nps_summary.get('responses', 0)} valid answers · {nps_summary.get('group_label') or 'group numbers unavailable'}",
            fontsize=8, color="#334155",
        )
        fig.text(
            0.06, 0.865,
            f"Quality of life: start {(wellbeing_summary.get('initial') or {}).get('responses', 0)} answers "
            f"({(wellbeing_summary.get('initial') or {}).get('group_label') or 'groups unavailable'}); "
            f"finish {(wellbeing_summary.get('final') or {}).get('responses', 0)} answers "
            f"({(wellbeing_summary.get('final') or {}).get('group_label') or 'groups unavailable'})",
            fontsize=8, color="#334155",
        )
        fig.text(
            0.06, 0.845,
            f"Quality of life change: {wellbeing_summary.get('paired_responses', 0)} paired women",
            fontsize=8, color="#334155",
        )
        grid = fig.add_gridspec(
            2,
            2,
            left=0.12,
            right=0.96,
            top=0.815,
            bottom=0.08,
            hspace=0.35,
            wspace=0.55,
        )
        _impact_pdf_draw_barh(
            fig.add_subplot(grid[0, 0]),
            payload["alumni_returnee_chart_data"],
            "Emprendedoras returning as mentoras",
        )
        _impact_pdf_draw_barh(
            fig.add_subplot(grid[0, 1]),
            payload["repeat_mentor_chart_data"],
            "Repeat mentoras",
        )
        _impact_pdf_draw_barh(
            fig.add_subplot(grid[1, 0]),
            nps_summary.get("chart_data", []),
            "NPS",
            min_value=-100,
            max_value=100,
        )
        _impact_pdf_draw_barh(
            fig.add_subplot(grid[1, 1]),
            wellbeing_summary.get("chart_data", []),
            "Quality of life",
        )
        pdf.savefig(fig)
        plt.close(fig)

        fig = plt.figure(figsize=(11, 8.5), facecolor="white")
        fig.text(0.06, 0.94, "By Country", fontsize=18, weight="bold", color="#111827")
        fig.text(0.06, 0.91, f"Groups: {payload['group_label']}", fontsize=9, color="#64748b")
        grid = fig.add_gridspec(
            1,
            2,
            left=0.12,
            right=0.96,
            top=0.86,
            bottom=0.12,
            wspace=0.55,
        )
        _impact_pdf_draw_pie(
            fig.add_subplot(grid[0, 0]),
            country_data.get("e", []),
            "Emprendedoras by country",
        )
        _impact_pdf_draw_pie(
            fig.add_subplot(grid[0, 1]),
            country_data.get("m", []),
            "Mentoras by country",
        )
        pdf.savefig(fig)
        plt.close(fig)

        cohort = payload.get("combined_group_summary", {})
        if cohort:
            def cohort_cell_text(row: dict, cell: dict) -> str:
                count = str(cell["count"])
                if row["key"] == "started":
                    count += f" of {cell['base']} listed"
                pct = f"{cell['pct']:.1f}%" if cell["pct"] is not None else "—"
                return f"{count} ({pct})"

            fig = plt.figure(figsize=(11.7, 8.3))
            fig.text(0.06, 0.94, "Combined Group Summary", fontsize=18, weight="bold")
            fig.text(0.06, 0.89, f"{cohort['label']} | Started % uses all roster entries; other percentages use starters.", fontsize=10)
            ax = fig.add_axes([0.06, 0.22, 0.88, 0.61])
            rows = [
                [row["label"]] + [
                    cohort_cell_text(row, cell) for cell in row["cells"]
                ] for row in cohort["rows"]
            ]
            _impact_pdf_draw_table(ax, "", ["Outcome / milestone"] + cohort["columns"], rows, font_size=10)
            fig.text(0.06, 0.14, "Later mentoring: repeat mentoras or emprendedoras who became mentoras, once per source participation.", fontsize=9)
            fig.text(0.06, 0.10, "Counts each person once per group and role; later mentoring checks linked and imported groups with later start dates.", fontsize=9)
            fig.text(0.06, 0.06, "Still active matches Activa status in a currently running group and can overlap graduation or dropout.", fontsize=9)
            pdf.savefig(fig)
            plt.close(fig)

    buffer.seek(0)
    return buffer.getvalue()


def _impact_dashboard_context_from_payload(payload: dict) -> dict:
    return _prepare_impact_dashboard_chart_context(
        {
            "top_n": 10,
            "impact_filters": {
                "group": str(next(iter(payload.get("group_numbers") or []))) if payload.get("group_numbers") and len(payload.get("group_numbers") or []) == 1 else "",
                "groups": sorted(payload.get("group_numbers") or []),
                "year": payload.get("filter_year"),
                "track": payload.get("track_filter") or "all",
            },
            "impact_group_options": _impact_group_options(),
            "impact_year_options": _impact_year_options(),
            "impact_track_options": [
                {"value": "all", "label": "Both"},
                {"value": "e", "label": "Emprendedoras"},
                {"value": "m", "label": "Mentoras"},
            ],
            "combined_group_summary": payload.get("combined_group_summary", {}),
            "participant_summary": payload["participant_summary"],
            "started_participant_summary": payload.get("started_participant_summary", payload["participant_summary"]),
            "cohort_overview": payload.get("cohort_overview", {}),
            "application_summary": payload["application_summary"],
            "conversion_rows": payload["conversion_rows"],
            "funnel": payload.get("funnel", {}),
            "scope_notes": payload.get("scope_notes", {}),
            "country_table": payload.get("country_table", {}),
            "participant_status_key": payload.get("participant_status_key", []),
            "alumni_summary": payload["alumni_summary"],
            "milestone_summary": payload.get("milestone_summary", {}),
            "qualitative_summary": payload.get("qualitative_summary", {}),
            "automation_summary": payload.get("automation_summary", {}),
            "group_source_rows": payload["group_source_rows"],
            "started_group_chart_rows": payload.get("started_group_chart_rows", []),
            "nps_rows": payload.get("nps_rows", [])[:12],
            "wellbeing_rows": payload.get("wellbeing_rows", [])[:12],
            "nps_summary": payload["nps_summary"],
            "wellbeing_summary": payload["wellbeing_summary"],
            "participant_country_chart_data": payload["participant_country_chart_data"],
            "participant_status_chart_data": payload["participant_status_chart_data"],
            "graduation_rate_chart_data": payload["graduation_rate_chart_data"],
            "application_conversion_chart_data": payload["application_conversion_chart_data"],
            "alumni_engagement_chart_data": payload["alumni_engagement_chart_data"],
            "alumni_returnee_chart_data": payload["alumni_returnee_chart_data"],
            "repeat_mentor_chart_data": payload["repeat_mentor_chart_data"],
            "survey_response_rate_data": payload["survey_response_rate_data"],
            "survey_response_summary": payload.get("survey_response_summary", {}),
            "impact_report_group_options": _impact_report_group_options(payload.get("group_numbers")),
            "impact_report_group_label": payload["group_label"],
        }
    )


def _render_impact_dashboard_html_pdf(request, context: dict) -> bytes | None:
    try:
        from contextlib import redirect_stderr, redirect_stdout

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            from weasyprint import HTML
    except (ImportError, OSError):
        return None

    pdf_context = {
        **context,
        "is_pdf_export": True,
        "impact_dashboard_base_template": "admin_dash/impact_dashboard_pdf_base.html",
    }
    html = render_to_string("admin_dash/impact_dashboard.html", pdf_context, request=request)
    return HTML(
        string=html,
        base_url=request.build_absolute_uri("/"),
    ).write_pdf()


@staff_member_required
def dashboards_home(request):
    return render(request, "admin_dash/dashboards_home.html")


def _website_traffic_period_metrics(queryset):
    values = queryset.aggregate(
        visitors=Count("visitor_id", distinct=True),
        pageviews=Sum("pageviews"),
    )
    return {
        "visitors": int(values.get("visitors") or 0),
        "pageviews": int(values.get("pageviews") or 0),
    }


@staff_member_required
def website_traffic_dashboard(request):
    now = timezone.now()
    today = now.astimezone(BOGOTA_TIMEZONE).date()
    week_start = today - timedelta(days=6)
    month_start = today - timedelta(days=29)
    active_since = now - timedelta(minutes=5)
    visits = WebsiteTrafficVisit.objects.all()

    period_cards = [
        {
            "label": "Today",
            **_website_traffic_period_metrics(visits.filter(visit_date=today)),
        },
        {
            "label": "Last 7 days",
            **_website_traffic_period_metrics(visits.filter(visit_date__gte=week_start)),
        },
        {
            "label": "Last 30 days",
            **_website_traffic_period_metrics(visits.filter(visit_date__gte=month_start)),
        },
        {
            "label": "Since tracking began",
            **_website_traffic_period_metrics(visits),
        },
    ]
    active_visitors = (
        visits.filter(last_seen_at__gte=active_since)
        .values("visitor_id")
        .distinct()
        .count()
    )

    daily_values = {
        row["visit_date"]: {
            "visitors": int(row["visitors"] or 0),
            "pageviews": int(row["pageviews"] or 0),
        }
        for row in (
            visits.filter(visit_date__gte=month_start)
            .values("visit_date")
            .annotate(
                visitors=Count("visitor_id", distinct=True),
                pageviews=Sum("pageviews"),
            )
            .order_by("visit_date")
        )
    }
    daily_rows = []
    max_daily_pageviews = max(
        [values["pageviews"] for values in daily_values.values()] or [1]
    )
    for day_offset in range(30):
        day = month_start + timedelta(days=day_offset)
        values = daily_values.get(day, {"visitors": 0, "pageviews": 0})
        daily_rows.append(
            {
                "date": day,
                **values,
                "bar_percent": round(100 * values["pageviews"] / max(1, max_daily_pageviews)),
            }
        )

    top_pages = list(
        visits.filter(visit_date__gte=month_start)
        .values("path")
        .annotate(
            visitors=Count("visitor_id", distinct=True),
            pageviews=Sum("pageviews"),
        )
        .order_by("-pageviews", "path")[:15]
    )
    active_pages = list(
        visits.filter(last_seen_at__gte=active_since)
        .values("path")
        .annotate(visitors=Count("visitor_id", distinct=True))
        .order_by("-visitors", "path")[:10]
    )
    tracking_started_at = visits.aggregate(value=Min("first_seen_at")).get("value")

    return render(
        request,
        "admin_dash/website_traffic_dashboard.html",
        {
            "active_visitors": active_visitors,
            "active_window_minutes": 5,
            "period_cards": period_cards,
            "daily_rows": daily_rows,
            "top_pages": top_pages,
            "active_pages": active_pages,
            "tracking_started_at": tracking_started_at,
            "today": today,
        },
    )


def _application_draft_status(draft, abandoned_before):
    if draft.completed_at:
        if draft.application_id and not draft.application.approved_for_grading:
            return "Rejected"
        return "Completed"
    if draft.updated_at <= abandoned_before:
        return "Abandoned"
    return "Active"


def _is_engaged_application_draft(draft):
    """True after real progress; empty one-second page-load autosaves are excluded."""
    return bool(
        draft.completed_at
        or draft.application_id
        or draft.answers
        or (draft.name or "").strip()
        or (draft.email or "").strip()
        or draft.answered_questions
        or draft.progress_percent
        or draft.current_section > 1
        or (draft.last_question_slug or "").strip()
    )


def _engaged_application_draft_filter():
    """Database equivalent of ``_is_engaged_application_draft``."""
    return (
        Q(completed_at__isnull=False)
        | Q(application_id__isnull=False)
        | ~Q(answers={})
        | ~Q(name="")
        | ~Q(email="")
        | Q(answered_questions__gt=0)
        | Q(progress_percent__gt=0)
        | Q(current_section__gt=1)
        | ~Q(last_question_slug="")
    )


def _dedupe_application_drafts(drafts):
    """Keep one authoritative draft per connected browser/email identity and form."""
    drafts = list(drafts)
    parent = list(range(len(drafts)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    identified_by_visitor = defaultdict(list)
    for index, draft in enumerate(drafts):
        if draft.visitor_id and (draft.email or "").strip():
            identified_by_visitor[str(draft.visitor_id)].append(index)

    identity_owner = {}
    for index, draft in enumerate(drafts):
        identities = []
        email = (draft.email or "").strip().lower()
        if email:
            identities.append((draft.form_id, "email", email))
        elif draft.visitor_id and identified_by_visitor.get(str(draft.visitor_id)):
            identified_index = max(
                identified_by_visitor[str(draft.visitor_id)],
                key=lambda item: drafts[item].updated_at,
            )
            union(index, identified_index)
        elif draft.visitor_id:
            identities.append((draft.form_id, "visitor", str(draft.visitor_id)))
        if not identities:
            identities.append((draft.form_id, "token", str(draft.token)))
        for identity in identities:
            previous = identity_owner.get(identity)
            if previous is None:
                identity_owner[identity] = index
            else:
                union(index, previous)

    grouped = defaultdict(list)
    for index, draft in enumerate(drafts):
        grouped[find(index)].append(draft)

    def outcome_rank(item):
        if not item.completed_at:
            return 0
        if item.application_id and not item.application.approved_for_grading:
            return 1
        return 2

    selected = [
        max(group, key=lambda item: (outcome_rank(item), item.updated_at))
        for group in grouped.values()
    ]
    return sorted(selected, key=lambda item: item.updated_at, reverse=True)


def _incomplete_application_reminder_drafts(group_id: int, form_slug: str = ""):
    forms = FormDefinition.objects.filter(group_id=group_id)
    if form_slug:
        forms = forms.filter(slug=form_slug)
    form_ids = list(forms.values_list("id", flat=True))
    if not form_ids:
        return []

    completed_identities = {
        (form_id, email.strip().lower())
        for form_id, email in Application.objects.filter(
            form_id__in=form_ids,
        ).exclude(email="").values_list("form_id", "email")
        if email and email.strip()
    }
    completed_identities.update({
        (form_id, email.strip().lower())
        for form_id, email in ApplicationDraft.objects.filter(
            form_id__in=form_ids,
            completed_at__isnull=False,
        ).exclude(email="").values_list("form_id", "email")
        if email and email.strip()
    })

    incomplete = list(
        ApplicationDraft.objects
        .filter(form_id__in=form_ids, completed_at__isnull=True)
        .exclude(email="")
        .select_related("form", "form__group")
        .order_by("-updated_at")
    )
    eligible = []
    seen = set()
    for draft in incomplete:
        email = (draft.email or "").strip().lower()
        identity = (draft.form_id, email)
        if not email or identity in completed_identities or identity in seen:
            continue
        seen.add(identity)
        eligible.append(draft)
    return eligible


def _incomplete_reminder_context(*, applicant_name, group_label, form_name, resume_url):
    clean_name = str(applicant_name or "").strip()
    return {
        "greeting": f"Hola {clean_name}," if clean_name else "Hola,",
        "applicant_name": clean_name,
        "group_label": str(group_label or "").strip(),
        "form_name": str(form_name or "").strip(),
        "resume_url": str(resume_url or "").strip(),
    }


def _replace_incomplete_reminder_placeholders(template, context):
    rendered = str(template or "")
    for key in INCOMPLETE_REMINDER_PLACEHOLDERS:
        rendered = rendered.replace("{{ " + key + " }}", str(context.get(key) or ""))
        rendered = rendered.replace("{{" + key + "}}", str(context.get(key) or ""))
    return rendered


def _render_incomplete_reminder_subject(template, context):
    rendered = _replace_incomplete_reminder_placeholders(template, context)
    return " ".join(rendered.replace("\r", " ").replace("\n", " ").split())


def _render_incomplete_reminder_html(template, context):
    rendered = str(escape(template or ""))
    resume_url = escape(context.get("resume_url") or "")
    resume_button = (
        f'<a href="{resume_url}" style="display:inline-block;padding:11px 18px;'
        'background:#163108;color:#fff;text-decoration:none;border-radius:8px;">'
        "Continuar mi aplicación</a>"
    )
    for key in INCOMPLETE_REMINDER_PLACEHOLDERS:
        replacement = resume_button if key == "resume_url" else str(escape(context.get(key) or ""))
        rendered = rendered.replace("{{ " + key + " }}", replacement)
        rendered = rendered.replace("{{" + key + "}}", replacement)
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;line-height:1.6;'
        'max-width:680px;margin:0 auto;">'
        + str(linebreaks(rendered, autoescape=False))
        + "</div>"
    )


def _send_incomplete_application_reminders_worker(
    candidates: list[dict],
    group_label: str,
    subject_template: str,
    body_template: str,
    lock_key: str,
):
    connection = None
    sent = 0
    try:
        connection = get_connection(fail_silently=False)
        connection.open()
        for candidate in candidates:
            try:
                template_context = _incomplete_reminder_context(
                    applicant_name=candidate.get("name"),
                    group_label=group_label,
                    form_name=candidate.get("form_name"),
                    resume_url=candidate.get("resume_url"),
                )
                subject = _render_incomplete_reminder_subject(subject_template, template_context)
                plain_body = _replace_incomplete_reminder_placeholders(body_template, template_context)
                html_body = _render_incomplete_reminder_html(body_template, template_context)
                message = EmailMultiAlternatives(
                    subject=subject,
                    body=plain_body,
                    from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
                    to=[candidate["email"]],
                    connection=connection,
                )
                message.attach_alternative(html_body, "text/html")
                sent += int(bool(message.send()))
            except Exception:
                logger.exception(
                    "Incomplete application reminder failed for %s in %s",
                    candidate.get("email"),
                    group_label,
                )
    except Exception:
        logger.exception(
            "Incomplete application reminder worker failed for %s after %s sends",
            group_label,
            sent,
        )
    finally:
        if connection:
            try:
                connection.close()
            except Exception:
                pass
        cache.delete(lock_key)


@staff_member_required
@require_POST
def send_incomplete_application_reminders(request):
    try:
        group_id = int(request.POST.get("group") or 0)
    except (TypeError, ValueError):
        group_id = 0
    group = get_object_or_404(FormGroup, id=group_id)
    form_slug = (request.POST.get("form") or "").strip()
    candidates = _incomplete_application_reminder_drafts(group.id, form_slug)
    next_url = reverse("admin_application_progress_dashboard")
    query = f"?group={group.id}&status=abandoned"
    if form_slug:
        query += f"&form={form_slug}"

    if not candidates:
        messages.info(
            request,
            "No hay personas elegibles: se excluyeron aplicaciones completadas, "
            "rechazadas y borradores sin correo.",
        )
        return redirect(next_url + query)

    group_label = (group.custom_name or "").strip() or f"Group {group.number}"
    lock_key = f"admin:incomplete-application-reminders:{group.id}:{form_slug or 'all'}"
    if not cache.add(lock_key, "1", timeout=30 * 60):
        messages.warning(request, "Ya hay un envío de recordatorios en progreso.")
        return redirect(next_url + query)

    candidates_payload = [
        {
            "email": (draft.email or "").strip().lower(),
            "name": (draft.name or "").strip(),
            "form_name": draft.form.name,
            "resume_url": request.build_absolute_uri(
                reverse("apply_by_slug", kwargs={"form_slug": draft.form.slug})
            ) + f"?draft={draft.token}",
        }
        for draft in candidates
    ]
    subject_template = (
        (group.incomplete_reminder_subject or "").strip()
        or DEFAULT_INCOMPLETE_REMINDER_SUBJECT
    )
    body_template = (
        (group.incomplete_reminder_body or "").strip()
        or DEFAULT_INCOMPLETE_REMINDER_BODY
    )
    threading.Thread(
        target=_send_incomplete_application_reminders_worker,
        args=(candidates_payload, group_label, subject_template, body_template, lock_key),
        daemon=True,
    ).start()
    messages.success(
        request,
        f"Recordatorios iniciados para {len(candidates_payload)} persona(s) de {group_label}.",
    )
    return redirect(next_url + query)


@staff_member_required
@require_POST
def save_incomplete_application_reminder_template(request):
    group = get_object_or_404(FormGroup, id=request.POST.get("group"))
    form_slug = (request.POST.get("form") or "").strip()
    status = (request.POST.get("status") or "abandoned").strip()
    action = (request.POST.get("template_action") or "save").strip()

    if action == "reset":
        group.incomplete_reminder_subject = ""
        group.incomplete_reminder_body = ""
        group.save(update_fields=["incomplete_reminder_subject", "incomplete_reminder_body"])
        messages.success(request, "Reminder email restored to the default template.")
    else:
        subject = (request.POST.get("reminder_subject") or "").strip()
        body = (request.POST.get("reminder_body") or "").strip()
        if not subject or not body:
            messages.error(request, "The reminder subject and message are both required.")
        else:
            group.incomplete_reminder_subject = subject
            group.incomplete_reminder_body = body
            group.save(update_fields=["incomplete_reminder_subject", "incomplete_reminder_body"])
            messages.success(request, "Incomplete-application reminder email saved.")

    next_url = reverse("admin_application_progress_dashboard")
    query = f"?group={group.id}&status={status}"
    if form_slug:
        query += f"&form={form_slug}"
    return redirect(next_url + query)


@staff_member_required
def application_progress_dashboard(request):
    now = timezone.now()
    abandoned_before = now - timedelta(hours=24)
    status = (request.GET.get("status") or "abandoned").strip().lower()
    form_slug = (request.GET.get("form") or "").strip()
    try:
        group_id = int(request.GET.get("group") or 0)
    except (TypeError, ValueError):
        group_id = 0

    drafts = ApplicationDraft.objects.select_related(
        "form",
        "form__group",
        "application",
    )
    if group_id:
        drafts = drafts.filter(form__group_id=group_id)
    if form_slug:
        drafts = drafts.filter(form__slug=form_slug)
    total_draft_count = drafts.count()
    engaged_drafts = list(
        drafts.filter(_engaged_application_draft_filter()).order_by("-updated_at")
    )
    people_drafts = _dedupe_application_drafts(engaged_drafts)
    valid_statuses = {"completed", "rejected", "active", "abandoned", "all"}
    if status not in valid_statuses:
        status = "abandoned"

    rows = []
    for draft in people_drafts:
        row_status = _application_draft_status(draft, abandoned_before)
        if status != "all" and row_status.lower() != status:
            continue
        rows.append({"draft": draft, "status": row_status})
    rows = rows[:1000]

    draft_rows = [row["draft"] for row in rows]
    question_form_ids = {draft.form_id for draft in draft_rows if draft.last_question_slug}
    question_slugs = {draft.last_question_slug for draft in draft_rows if draft.last_question_slug}
    question_text = {
        (form_id, slug): text
        for form_id, slug, text in Question.objects.filter(
            form_id__in=question_form_ids,
            slug__in=question_slugs,
        ).values_list("form_id", "slug", "text")
    }

    for row in rows:
        draft = row["draft"]
        row["last_question"] = question_text.get(
            (draft.form_id, draft.last_question_slug),
            draft.last_question_slug,
        )

    all_statuses = [
        _application_draft_status(draft, abandoned_before)
        for draft in people_drafts
    ]
    summary = {
        "started": len(people_drafts),
        "empty_drafts": total_draft_count - len(engaged_drafts),
        "completed": all_statuses.count("Completed"),
        "rejected": all_statuses.count("Rejected"),
        "abandoned": all_statuses.count("Abandoned"),
        "active": all_statuses.count("Active"),
    }
    funnel = [
        {
            "label": label,
            "count": sum(
                1
                for draft in people_drafts
                if not draft.completed_at and low <= draft.progress_percent <= high
            ),
        }
        for label, low, high in (
            ("0–24%", 0, 24),
            ("25–49%", 25, 49),
            ("50–74%", 50, 74),
            ("75–99%", 75, 99),
        )
    ]
    funnel.extend([
        {"label": "Completed", "count": summary["completed"]},
        {"label": "Rejected", "count": summary["rejected"]},
    ])
    for stage in funnel:
        stage["percent"] = round(
            100 * stage["count"] / max(1, summary["started"])
        )
    incomplete_sections = defaultdict(list)
    for draft in people_drafts:
        if not draft.completed_at:
            incomplete_sections[(draft.current_section, draft.total_sections)].append(
                draft.progress_percent
            )
    section_breakdown = [
        {
            "current": current,
            "total": total,
            "count": len(progress_values),
            "average": round(sum(progress_values) / len(progress_values)),
        }
        for (current, total), progress_values in sorted(incomplete_sections.items())
    ]

    form_options = FormDefinition.objects.filter(drafts__isnull=False)
    if group_id:
        form_options = form_options.filter(group_id=group_id)
    selected_group = FormGroup.objects.filter(id=group_id).first() if group_id else None
    reminder_subject = DEFAULT_INCOMPLETE_REMINDER_SUBJECT
    reminder_body = DEFAULT_INCOMPLETE_REMINDER_BODY
    reminder_preview_subject = ""
    reminder_preview_html = ""
    if selected_group:
        reminder_subject = (
            (selected_group.incomplete_reminder_subject or "").strip()
            or DEFAULT_INCOMPLETE_REMINDER_SUBJECT
        )
        reminder_body = (
            (selected_group.incomplete_reminder_body or "").strip()
            or DEFAULT_INCOMPLETE_REMINDER_BODY
        )
        preview_form = form_options.filter(slug=form_slug).first() if form_slug else form_options.first()
        preview_context = _incomplete_reminder_context(
            applicant_name="Nombre de la participante",
            group_label=(selected_group.custom_name or "").strip() or f"Group {selected_group.number}",
            form_name=preview_form.name if preview_form else "Nombre de la aplicación",
            resume_url="#resume-preview",
        )
        reminder_preview_subject = _render_incomplete_reminder_subject(
            reminder_subject,
            preview_context,
        )
        reminder_preview_html = _render_incomplete_reminder_html(
            reminder_body,
            preview_context,
        )
    reminder_count = (
        len(_incomplete_application_reminder_drafts(group_id, form_slug))
        if group_id
        else 0
    )
    return render(request, "admin_dash/application_progress_dashboard.html", {
        "rows": rows,
        "summary": summary,
        "funnel": funnel,
        "section_breakdown": section_breakdown,
        "reminder_count": reminder_count,
        "reminder_subject": reminder_subject,
        "reminder_body": reminder_body,
        "reminder_preview_subject": reminder_preview_subject,
        "reminder_preview_html": reminder_preview_html,
        "status_filter": status,
        "form_filter": form_slug,
        "group_filter": group_id,
        "group_options": FormGroup.objects.filter(
            forms__drafts__isnull=False,
        ).distinct().order_by("-number"),
        "form_options": form_options.distinct().order_by("name"),
    })


@staff_member_required
def marketing_dashboard(request):
    default_from, default_to = default_date_range()
    date_from = parse_meta_iso_date(request.GET.get("date_from")) or default_from
    date_to = parse_meta_iso_date(request.GET.get("date_to")) or default_to
    if date_from > date_to:
        date_from, date_to = date_to, date_from

    zernio_config = load_zernio_marketing_config()
    selected_zernio_account_id = (request.GET.get("zernio_account_id") or "").strip()
    meta_config = load_meta_marketing_config()
    provider = "zernio" if zernio_config.is_configured else "meta"
    config = zernio_config if provider == "zernio" else meta_config
    configured = config.is_configured
    errors: list[str] = []
    ad_rows: list[dict] = []
    organic_summary: dict = {}
    account_analytics_summary: dict = {}
    posting_analytics_summary: dict = {}
    zernio_account_id = selected_zernio_account_id
    zernio_account_options: list[dict] = []
    zernio_accounts: list[dict] = []
    if configured:
        client = (
            ZernioMarketingClient(zernio_config, timeout=8.0)
            if provider == "zernio"
            else MetaMarketingClient(meta_config, timeout=8.0)
        )
        if provider == "zernio":
            try:
                zernio_accounts = client.accounts()
                zernio_account_options = [
                    {
                        "id": get_zernio_account_id(account),
                        "label": zernio_account_label(account),
                    }
                    for account in zernio_accounts
                    if get_zernio_account_id(account)
                    and not str(account.get("platform") or account.get("type") or "").lower().endswith("ads")
                ]
            except Exception as exc:
                errors.append(f"Could not load Zernio connected accounts: {exc}")
        if provider == "zernio":
            try:
                posting_analytics_summary = client.posting_analytics(
                    date_from=date_from,
                    date_to=date_to,
                    account_id=selected_zernio_account_id,
                )
                if not selected_zernio_account_id:
                    _cache_impact_social_summary(
                        posting_analytics_summary,
                        provider="zernio",
                        date_from=date_from,
                        date_to=date_to,
                    )
            except Exception as exc:
                errors.append(f"Could not load Zernio posting analytics: {exc}")
        else:
            try:
                ad_rows = client.ad_insights(date_from=date_from, date_to=date_to, level="campaign")
            except Exception as exc:
                errors.append(f"Could not load marketing ad insights: {exc}")
            try:
                organic_summary = summarize_instagram_insights(
                    client.instagram_user_insights(date_from=date_from, date_to=date_to)
                )
            except Exception as exc:
                errors.append(f"Could not load Instagram organic insights: {exc}")
    else:
        errors.append(
            "Set ZERNIO_API_KEY, or set META_ACCESS_TOKEN and META_AD_ACCOUNT_ID, to connect marketing data."
        )

    summary = summarize_ad_insights(ad_rows)
    rows = campaign_rows(ad_rows)
    if configured and provider == "zernio" and not posting_analytics_summary and not errors:
        errors.append(
            "Zernio returned no posting analytics for this date range."
        )
    return render(
        request,
        "admin_dash/marketing_dashboard.html",
        {
            "configured": configured,
            "errors": errors,
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "summary": summary,
            "campaign_rows": rows[:25],
            "organic_summary": organic_summary,
            "provider": provider,
            "ad_row_count": len(ad_rows),
            "account_analytics_summary": account_analytics_summary,
            "posting_analytics_summary": posting_analytics_summary,
            "zernio_account_id": zernio_account_id,
            "zernio_account_options": zernio_account_options,
            "zernio_config": zernio_config,
            "meta_config": config,
        },
    )


@staff_member_required
def impact_dashboard_pdf(request):
    raw_group_values = request.GET.getlist("groups")
    parsed_group_numbers = _parse_impact_group_numbers(raw_group_values)
    if any(str(value or "").strip() for value in raw_group_values) and not parsed_group_numbers:
        return HttpResponseBadRequest("No valid groups were selected.")
    group_numbers = _impact_allowed_group_filter(parsed_group_numbers) if parsed_group_numbers else None
    if parsed_group_numbers and group_numbers != parsed_group_numbers:
        return HttpResponseBadRequest("One or more selected groups are unavailable.")
    year_filter = _parse_impact_year(request.GET.get("year"))
    track_filter = _normalize_impact_track_filter(request.GET.get("track"))
    payload = _build_group_impact_report_payload(
        group_numbers,
        year=year_filter,
        track_filter=track_filter,
    )
    dashboard_context = _impact_dashboard_context_from_payload(payload)
    pdf_bytes = _render_impact_dashboard_html_pdf(request, dashboard_context)
    if pdf_bytes is None:
        pdf_bytes = _render_group_impact_report_pdf(payload)
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = (
        f'attachment; filename="{_impact_report_filename(group_numbers)}"'
    )
    return response


@staff_member_required
def impact_dashboard(request):
    top_n = _safe_int(request.GET.get("top_n"), default=10, minimum=3, maximum=40)
    group_numbers = _parse_impact_group_numbers(request.GET.getlist("groups") or [request.GET.get("group") or ""])
    group_numbers = _impact_allowed_group_filter(group_numbers) if group_numbers else None
    year_filter = _parse_impact_year(request.GET.get("year"))
    track_filter = _normalize_impact_track_filter(request.GET.get("track"))
    refresh_data = _is_truthy(request.GET.get("refresh"))

    all_roster_records: list[dict] = []
    all_participant_records = _participant_records(roster_records=all_roster_records)
    participant_records = _filter_records_by_impact_scope(
        all_participant_records,
        group_numbers=group_numbers,
        year=year_filter,
        track_filter=track_filter,
    )
    scoped_roster_records = _filter_records_by_impact_scope(
        all_roster_records,
        group_numbers=group_numbers,
        year=year_filter,
        track_filter=track_filter,
    )
    community_records = _filter_records_by_impact_scope(
        all_participant_records,
        group_numbers=group_numbers,
        year=year_filter,
        track_filter="all",
    )
    filtered_group_numbers = {
        int(record["group_number"])
        for record in participant_records
        if record.get("group_number") is not None
    }
    summary_group_numbers = group_numbers if group_numbers is not None else (filtered_group_numbers if year_filter is not None else None)
    scoped_participant_emails = {
        record["email"]
        for record in participant_records
        if record.get("email")
    }
    survey_group_scope = filtered_group_numbers
    datasets, email_sets = _load_impact_survey_datasets(
        top_n=top_n,
        scoped_emails=scoped_participant_emails,
        scoped_group_numbers=survey_group_scope,
        track_filter=track_filter,
        request=request,
        refresh=refresh_data,
    )
    participant_summary = _participant_summary(participant_records, group_numbers=summary_group_numbers)
    started_participant_summary = _participant_summary(
        [record for record in participant_records if record.get("started")],
        group_numbers=summary_group_numbers,
    )
    cohort_overview = _impact_cohort_overview(participant_records)
    completed_participant_emails = _completed_group_participant_emails(participant_records)
    application_group_numbers = summary_group_numbers
    group_source_rows = _group_recruitment_source_rows(participant_records, group_numbers)
    if group_numbers is not None:
        inferred_source_groups = {
            int(source_group_number)
            for row in group_source_rows
            for source_group_number in row.get("source_group_numbers", [])
        }
        if inferred_source_groups:
            application_group_numbers = inferred_source_groups
    application_summary = _application_summary(application_group_numbers, track_filter=track_filter)
    conversion_rows = _conversion_summary(participant_summary, application_summary, participant_records)
    alumni_summary = _alumni_mentor_summary(community_records)
    nps_rows = _collect_survey_metric_rows(datasets, "nps_rows")
    initial_wellbeing_rows = _collect_survey_metric_rows_for_kinds(
        datasets,
        "wellbeing_rows",
        ("emprendedoras", "mentoras"),
    )
    initial_wellbeing_scores = _collect_wellbeing_email_scores(
        datasets,
        ("emprendedoras", "mentoras"),
    )
    final_wellbeing_rows, final_wellbeing_scores = _final_completed_wellbeing_data(
        top_n=top_n,
        completed_emails=completed_participant_emails,
        scoped_group_numbers=survey_group_scope,
        track_filter=track_filter,
        request=request,
    )
    survey_response_rate_data, survey_response_summary = _survey_response_rate_data(
        participant_records,
        email_sets,
    )
    nps_summary = _nps_metric_summary(nps_rows)
    wellbeing_summary = _wellbeing_comparison_summary(
        initial_wellbeing_rows,
        final_wellbeing_rows,
        initial_scores=initial_wellbeing_scores,
        final_scores=final_wellbeing_scores,
    )

    context = _prepare_impact_dashboard_chart_context(
        {
            "top_n": top_n,
            "impact_filters": {
                "group": str(next(iter(group_numbers))) if group_numbers and len(group_numbers) == 1 else "",
                "groups": sorted(group_numbers or []),
                "year": year_filter,
                "track": track_filter,
            },
            "impact_group_options": _impact_group_options(),
            "impact_report_group_options": _impact_report_group_options(group_numbers),
            "impact_year_options": _impact_year_options(),
            "impact_track_options": [
                {"value": "all", "label": "Both"},
                {"value": "e", "label": "Emprendedoras"},
                {"value": "m", "label": "Mentoras"},
            ],
            "impact_report_group_label": _impact_scope_label(
                group_numbers,
                year=year_filter,
                track_filter=track_filter,
            ),
            "combined_group_summary": _impact_combined_group_summary(
                participant_records, all_participant_records,
                roster_records=scoped_roster_records,
            ),
            "participant_summary": participant_summary,
            "started_participant_summary": started_participant_summary,
            "cohort_overview": cohort_overview,
            "application_summary": application_summary,
            "conversion_rows": conversion_rows,
            "funnel": _impact_funnel_summary(
                participant_records, application_summary, track_filter=track_filter
            ),
            "scope_notes": _impact_scope_notes(
                participant_records, application_summary, datasets=datasets
            ),
            "country_table": _impact_country_table(started_participant_summary),
            "participant_status_key": _participant_status_key(),
            "alumni_summary": alumni_summary,
            "milestone_summary": _impact_milestone_summary(participant_records),
            "qualitative_summary": _impact_qualitative_summary(participant_records),
            "automation_summary": _impact_automation_summary(),
            "survey_source_note": (
            "Survey metrics are limited to known group-record emails and use the survey group column for group filters."
            ),
            "survey_scope_warnings": list(
                dict.fromkeys(
                    dataset.get("scope_warning")
                    for dataset in datasets.values()
                    if dataset.get("scope_warning")
                )
            ),
            "group_source_rows": group_source_rows,
            "started_group_chart_rows": _impact_started_group_chart_rows(participant_records),
            "nps_rows": nps_rows[:12],
            "wellbeing_rows": (initial_wellbeing_rows + final_wellbeing_rows)[:12],
            "nps_summary": nps_summary,
            "wellbeing_summary": wellbeing_summary,
            "participant_country_chart_data": _participant_country_chart_data(started_participant_summary),
            "participant_status_chart_data": _participant_status_chart_data(participant_summary),
            "graduation_rate_chart_data": _graduation_rate_chart_data(participant_summary),
            "application_conversion_chart_data": _application_conversion_chart_data(conversion_rows),
            "alumni_engagement_chart_data": _alumni_engagement_chart_data(alumni_summary),
            "alumni_returnee_chart_data": _alumni_returnee_chart_data(alumni_summary),
            "repeat_mentor_chart_data": _repeat_mentor_chart_data(alumni_summary),
            "survey_response_rate_data": survey_response_rate_data,
            "survey_response_summary": survey_response_summary,
        }
    )
    return render(request, "admin_dash/impact_dashboard.html", context)


@staff_member_required
def applications_dashboard(request):
    base_qs = Application.objects.select_related("form", "form__group")

    date_from = _parse_iso_date(request.GET.get("date_from"))
    date_to = _parse_iso_date(request.GET.get("date_to"))
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from

    group_filter = (request.GET.get("group") or "").strip()
    track_filter = (request.GET.get("track") or "all").strip().lower()
    if track_filter not in {"all", "e", "m"}:
        track_filter = "all"

    granularity = (request.GET.get("granularity") or "month").strip().lower()
    if granularity not in {"day", "week", "month"}:
        granularity = "month"

    top_n = _safe_int(request.GET.get("top_n"), default=8, minimum=3, maximum=30)
    recent_n = _safe_int(request.GET.get("recent_n"), default=25, minimum=5, maximum=200)

    customize_mode = _is_truthy(request.GET.get("customize"))
    show_cards = _is_truthy(request.GET.get("show_cards")) if customize_mode else True
    show_timeline = _is_truthy(request.GET.get("show_timeline")) if customize_mode else True
    show_pie_charts = _is_truthy(request.GET.get("show_pie_charts")) if customize_mode else True
    show_form_chart = _is_truthy(request.GET.get("show_form_chart")) if customize_mode else True
    show_form_table = _is_truthy(request.GET.get("show_form_table")) if customize_mode else True
    show_group_table = _is_truthy(request.GET.get("show_group_table")) if customize_mode else True
    show_recent_table = _is_truthy(request.GET.get("show_recent_table")) if customize_mode else True

    filtered_qs = base_qs
    if date_from:
        filtered_qs = filtered_qs.filter(created_at__date__gte=date_from)
    if date_to:
        filtered_qs = filtered_qs.filter(created_at__date__lte=date_to)

    if track_filter == "e":
        filtered_qs = filtered_qs.filter(Q(form__slug__contains="E_A1") | Q(form__slug__contains="E_A2"))
    elif track_filter == "m":
        filtered_qs = filtered_qs.filter(Q(form__slug__contains="M_A1") | Q(form__slug__contains="M_A2"))

    pre_group_qs = filtered_qs
    if group_filter == "ungrouped":
        filtered_qs = filtered_qs.filter(form__group__isnull=True)
    elif group_filter.isdigit():
        filtered_qs = filtered_qs.filter(form__group__number=int(group_filter))

    group_rows = (
        pre_group_qs.values("form__group__number")
        .annotate(total=Count("id"))
        .order_by("form__group__number")
    )
    group_options = []
    for row in group_rows:
        group_num = row["form__group__number"]
        total = row["total"] or 0
        if group_num is None:
            group_options.append(
                {"value": "ungrouped", "label": f"Ungrouped ({total})"}
            )
        else:
            group_options.append(
                {"value": str(group_num), "label": f"Group {group_num} ({total})"}
            )
    if not group_options:
        for group_num in FormGroup.objects.order_by("number").values_list("number", flat=True):
            group_options.append({"value": str(group_num), "label": f"Group {group_num} (0)"})

    summary = filtered_qs.aggregate(
        total=Count("id"),
        unique_emails=Count("email", distinct=True),
        invited=Count("id", filter=Q(invited_to_second_stage=True)),
        avg_overall=Avg("overall_score", filter=Q(overall_score__gt=0)),
    )
    total_apps = summary["total"] or 0
    invited = summary["invited"] or 0
    unique_emails = summary["unique_emails"] or 0
    avg_overall = summary["avg_overall"]

    a2_q = Q(form__slug__contains="A2")
    a2_total = filtered_qs.filter(a2_q).count()
    a2_graded = (
        filtered_qs.filter(a2_q)
        .exclude(Q(recommendation__isnull=True) | Q(recommendation=""))
        .count()
    )
    recent_30_days = filtered_qs.filter(
        created_at__date__gte=timezone.localdate() - timedelta(days=29)
    ).count()

    form_rows_qs = (
        filtered_qs.values("form__slug", "form__name", "form__group__number")
        .annotate(
            total=Count("id"),
            invited=Count("id", filter=Q(invited_to_second_stage=True)),
            avg_overall=Avg("overall_score", filter=Q(overall_score__gt=0)),
        )
        .order_by("-total", "form__slug")
    )

    form_rows = []
    for row in form_rows_qs:
        slug = row["form__slug"] or "—"
        group_num = row["form__group__number"] or _group_number_from_slug(slug)
        form_rows.append(
            {
                "slug": slug,
                "name": row["form__name"] or slug,
                "group_num": group_num,
                "track": _track_from_slug(slug),
                "total": row["total"] or 0,
                "invited": row["invited"] or 0,
                "avg_overall": row["avg_overall"],
            }
        )

    top_forms = form_rows[:top_n]
    max_form_total = max([r["total"] for r in top_forms], default=1)
    form_chart_points = [
        {
            "label": row["slug"],
            "count": row["total"],
            "pct": round((row["total"] / max_form_total) * 100, 1) if max_form_total else 0.0,
        }
        for row in top_forms
    ]

    track_totals = {"E": 0, "M": 0, "Other": 0}
    for row in form_rows:
        track = row["track"]
        if track not in track_totals:
            track = "Other"
        track_totals[track] += row["total"] or 0

    track_mix = [
        {"label": "Emprendedoras (E)", "value": track_totals["E"], "color": "#3B82F6"},
        {"label": "Mentoras (M)", "value": track_totals["M"], "color": "#22C55E"},
        {"label": "Other", "value": track_totals["Other"], "color": "#F59E0B"},
    ]

    stage_a1_total = filtered_qs.filter(form__slug__contains="A1").count()
    stage_a2_total = filtered_qs.filter(form__slug__contains="A2").count()
    stage_other_total = max(total_apps - stage_a1_total - stage_a2_total, 0)
    stage_mix = [
        {"label": "A1", "value": stage_a1_total, "color": "#8B5CF6"},
        {"label": "A2", "value": stage_a2_total, "color": "#14B8A6"},
        {"label": "Other", "value": stage_other_total, "color": "#F97316"},
    ]

    trunc_map = {
        "day": TruncDay,
        "week": TruncWeek,
        "month": TruncMonth,
    }
    timeline_rows = (
        filtered_qs.annotate(period=trunc_map[granularity]("created_at"))
        .values("period")
        .annotate(total=Count("id"))
        .order_by("period")
    )
    max_timeline_total = max([row["total"] for row in timeline_rows], default=1)
    timeline_points = []
    for row in timeline_rows:
        period = row["period"]
        if granularity == "month":
            label = period.strftime("%Y-%m")
        else:
            label = period.strftime("%Y-%m-%d")
        total = row["total"] or 0
        timeline_points.append(
            {
                "label": label,
                "count": total,
                "pct": round((total / max_timeline_total) * 100, 1) if max_timeline_total else 0.0,
            }
        )

    grouped = {}
    grouped_rows = (
        filtered_qs.values("form__slug", "form__group__number")
        .annotate(total=Count("id"))
        .order_by("-total")
    )
    for row in grouped_rows:
        slug = row["form__slug"] or ""
        group_num = row["form__group__number"] or _group_number_from_slug(slug)
        key = f"Group {group_num}" if group_num else "Ungrouped"
        if key not in grouped:
            grouped[key] = {
                "group_label": key,
                "total": 0,
                "e_total": 0,
                "m_total": 0,
                "other_total": 0,
            }
        grouped[key]["total"] += row["total"] or 0
        track = _track_from_slug(slug)
        if track == "E":
            grouped[key]["e_total"] += row["total"] or 0
        elif track == "M":
            grouped[key]["m_total"] += row["total"] or 0
        else:
            grouped[key]["other_total"] += row["total"] or 0

    def _group_sort_key(item):
        label = item["group_label"]
        if label == "Ungrouped":
            return (1_000_000,)
        try:
            return (int(label.replace("Group ", "").strip()),)
        except ValueError:
            return (999_999,)

    group_summary_rows = sorted(grouped.values(), key=_group_sort_key)

    recent_apps = (
        filtered_qs.select_related("form")
        .order_by("-created_at", "-id")[:recent_n]
    )

    venture_report_year = timezone.localdate(timezone=BOGOTA_TIMEZONE).year
    venture_report = _venture_reapplication_report_for_year(venture_report_year)

    context = {
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "group_filter": group_filter,
        "track_filter": track_filter,
        "granularity": granularity,
        "top_n": top_n,
        "recent_n": recent_n,
        "group_options": group_options,
        "show_cards": show_cards,
        "show_timeline": show_timeline,
        "show_pie_charts": show_pie_charts,
        "show_form_chart": show_form_chart,
        "show_form_table": show_form_table,
        "show_group_table": show_group_table,
        "show_recent_table": show_recent_table,
        "total_apps": total_apps,
        "unique_emails": unique_emails,
        "invited": invited,
        "invited_pct": _pct(invited, total_apps),
        "a2_total": a2_total,
        "a2_graded": a2_graded,
        "a2_graded_pct": _pct(a2_graded, a2_total),
        "recent_30_days": recent_30_days,
        "avg_overall": avg_overall,
        "timeline_points": timeline_points,
        "form_chart_points": form_chart_points,
        "track_mix": track_mix,
        "stage_mix": stage_mix,
        "form_rows": form_rows,
        "group_summary_rows": group_summary_rows,
        "recent_apps": recent_apps,
        "venture_report_year": venture_report_year,
        "venture_reapplication_count": len(venture_report["confirmed"]),
        "venture_possible_count": len(venture_report["possible"]),
        "venture_identity_conflict_count": sum(row["ambiguous_identity"] for row in venture_report["confirmed"]),
    }
    return render(request, "admin_dash/applications_dashboard.html", context)


def _venture_reapplication_report_for_year(year: int) -> dict[str, list[dict]]:
    year_start = datetime(year, 1, 1, tzinfo=BOGOTA_TIMEZONE)
    next_year_start = datetime(year + 1, 1, 1, tzinfo=BOGOTA_TIMEZONE)
    relevant_answers = (
        Answer.objects.filter(
            Q(question__slug__in=EMAIL_SLUGS + DOCUMENT_SLUGS + IDEA_SLUGS + PHONE_SLUGS)
            | Q(question__text__icontains="Edad del emprendimiento")
        )
        .select_related("question")
        .prefetch_related("question__choices")
    )
    apps = (
        Application.objects.filter(created_at__gte=year_start, created_at__lt=next_year_start)
        .filter(Q(form__slug__iendswith="E_A1") | Q(form__slug__iendswith="E_A2"))
        .filter(Q(form__group__isnull=False) | Q(form__slug__iregex=r"^G[0-9]+_E_A[12]$"))
        .select_related("form", "form__group")
        .prefetch_related(Prefetch("answers", queryset=relevant_answers))
    )
    apps = list(apps)
    confirmed = venture_reapplication_matches(apps)
    possible = possible_venture_reapplication_matches(apps, confirmed)
    return {
        "confirmed": confirmed,
        "possible": possible,
        "phone_leads": phone_venture_reapplication_leads(apps, confirmed, possible),
        "idea_cohorts": venture_idea_submissions_by_cohort(apps),
    }


@staff_member_required
def venture_reapplications(request):
    current_year = timezone.localdate(timezone=BOGOTA_TIMEZONE).year
    raw_year = (request.GET.get("year") or "").strip()
    year = int(raw_year) if raw_year.isdigit() and 2000 <= int(raw_year) <= 2100 else current_year
    report = _venture_reapplication_report_for_year(year)
    matches = report["confirmed"]
    possible = report["possible"]
    phone_leads = report["phone_leads"]
    by_cohort = Counter(row["cohort_key"] for row in matches)
    ambiguous_by_cohort = Counter(row["cohort_key"] for row in matches if row["ambiguous_identity"])
    possible_by_cohort = Counter(row["cohort_key"] for row in possible)
    phone_by_cohort = Counter(row["cohort_key"] for row in phone_leads)
    cohort_groups = defaultdict(list)
    for group in FormGroup.objects.all():
        cohort_groups[group_cohort_key(group)].append(group.number)
    def cohort_sort_key(item):
        key = item[0]
        if len(key) == 5:
            start_day, start_month, start_year, _end_month, _end_year = key
            return (start_year, _month_name_to_number(start_month) or 0, start_day)
        return (0, 0, key[0])

    cohort_rows = [
        {
            "label": cohort["label"],
            "group_numbers": sorted(cohort_groups.get(key, [])),
            "idea_submissions": cohort["idea_submissions"],
            "count": by_cohort[key],
            "ambiguous_count": ambiguous_by_cohort[key],
            "possible_count": possible_by_cohort[key],
            "phone_lead_count": phone_by_cohort[key],
        }
        for key, cohort in sorted(report["idea_cohorts"].items(), key=cohort_sort_key)
    ]
    return render(request, "admin_dash/venture_reapplications.html", {
        "year": year,
        "count": len(matches),
        "ambiguous_count": sum(row["ambiguous_identity"] for row in matches),
        "matches": matches,
        "possible_count": len(possible),
        "possible_matches": possible,
        "phone_lead_count": len(phone_leads),
        "phone_leads": phone_leads,
        "cohort_rows": cohort_rows,
    })


# Categorical slots validated for neighboring slices (incl. wrap-around) on white.
APPLICATION_PIE_COLORS = ("#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4")
APPLICATION_PIE_OTHER_COLOR = "#c3c2b7"


@staff_member_required
def application_counts(request):
    rows = _deduplicated_application_counts()

    # Pie of each group's share: the newest five groups with applications,
    # everything older (and base forms) folded into one gray slice.
    with_applications = [row for row in rows if row["total"]]
    newest, earlier = with_applications[:5], with_applications[5:]
    items = [
        (f"Group {row['number']}" if row["number"] else "Base forms", row["total"], color)
        for row, color in zip(newest, APPLICATION_PIE_COLORS)
    ]
    if earlier:
        items.append(("Earlier groups", sum(row["total"] for row in earlier), APPLICATION_PIE_OTHER_COLOR))
    pie_total = sum(value for _label, value, _color in items)
    pie = []
    angle = -math.pi / 2
    for label, value, color in items:
        share = value / pie_total
        end = angle + 2 * math.pi * share
        if share >= 1:
            path = "M 100 4 A 96 96 0 1 1 100 196 A 96 96 0 1 1 100 4 Z"
        else:
            x0, y0 = 100 + 96 * math.cos(angle), 100 + 96 * math.sin(angle)
            x1, y1 = 100 + 96 * math.cos(end), 100 + 96 * math.sin(end)
            path = (
                f"M 100 100 L {x0:.2f} {y0:.2f} "
                f"A 96 96 0 {1 if share > 0.5 else 0} 1 {x1:.2f} {y1:.2f} Z"
            )
        pie.append({"label": label, "value": value, "percent": round(share * 100), "color": color, "path": path})
        angle = end

    return render(
        request,
        "admin_dash/application_counts.html",
        {"rows": rows, "pie": pie, "pie_total": pie_total},
    )
