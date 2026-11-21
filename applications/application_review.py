"""Read-only, person-level review of application submissions."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Iterable

from .a1_eligibility import criterion_passes


REASON_LABELS = {
    "idea_only": "Solo tiene una idea de emprendimiento",
    "inactive_business": "No tiene un emprendimiento activo",
    "internet": "Sin acceso a internet o dispositivo",
    "availability": "No tiene la disponibilidad requerida",
    "weekly_hours": "No puede dedicar tres horas semanales",
    "mentor_hours": "No puede dedicar dos horas semanales",
    "woman": "No cumple el requisito de ser mujer",
    "spanish": "No habla español",
    "terms": "No aceptó los términos y condiciones",
    "pdf_review": "No confirmó que revisó la información del programa",
    "requirements": "No cumple otro requisito",
    "unknown": "Motivo no identificable en las respuestas guardadas",
}

EMAIL_SLUGS = ("email", "correo", "correo_electronico")
DOCUMENT_SLUGS = (
    "cedula", "id_number", "documento", "document_number",
    "numero_de_documento", "numerodedocumento",
    "cual_es_tu_numero_de_documento_de_identidad_cedula",
)
INTERNET_SLUGS = (
    "internet_access", "req_basic_internet_device", "e1_req_basic_internet_device",
    "tengo_acceso_a_internet_y_un_dispositivo_computado",
)
IDEA_SLUGS = (
    "comment", "comments", "edad_del_emprendimiento",
    "business_stage", "business_age",
)
TERMINAL_REASON_BY_SLUG = {
    "comment": "idea_only",
    "business_active": "inactive_business",
    "soy_mujer": "woman",
    "hablo_espanol": "spanish",
    "req_basic_internet_device": "internet",
    "tengo_acceso_a_internet_y_un_dispositivo_computado": "internet",
    "tengo_un_emprendimiento_en_funcionamiento_no_se_co": "inactive_business",
    "available_period": "availability",
    "estoy_disponible_para_participar_en_el_programa_de": "availability",
    "estoy_dispuesta_a_dedicarle_minimo_3_horas_a_la_se": "weekly_hours",
    "estoy_dispuesta_a_dedicarle_minimo_2_horas_a_la_se": "mentor_hours",
    "aceptas_los_terminos_y_condiciones": "terms",
    "revise_el_pdf_enlace_abajo_que_ofrece_una_breve_in": "pdf_review",
}


def _plain(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).strip().lower()


def _email(value: object) -> str:
    return str(value or "").strip().casefold()


def _document(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", _plain(value))


def _name(value: object) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", _plain(value))).strip()


def _first(answers: dict[str, str], slugs: Iterable[str]) -> str:
    return next((str(answers.get(slug) or "").strip() for slug in slugs if str(answers.get(slug) or "").strip()), "")


def _no(value: object) -> bool:
    text = _plain(value)
    return text in {"no", "false", "0"} or text.startswith("no,") or text.startswith("no ")


def _scope(app) -> str:
    group = getattr(getattr(app, "form", None), "group", None)
    if group is not None:
        return f"group:{group.number}"
    slug = str(getattr(getattr(app, "form", None), "slug", "") or "")
    return f"form:{re.sub(r'_(?:E|M)_A[12]$', '', slug, flags=re.I)}"


def _answers(app) -> dict[str, str]:
    return {
        str(getattr(answer.question, "slug", "") or "").strip().lower(): answer.value or ""
        for answer in app.answers.all()
        if getattr(answer, "question_id", None)
    }


def rejection_reasons(app, answers: dict[str, str] | None = None) -> tuple[str, ...]:
    """Explain a rejection using its terminal rule or recognized A1 criteria.

    An unknown bucket is intentional when historical answers cannot explain the
    stored outcome. We never infer a failure merely from an empty answer.
    """
    if app.approved_for_grading:
        return ()
    slug = str(getattr(getattr(app, "form", None), "slug", "") or "").upper()
    answers = answers if answers is not None else _answers(app)
    configured_rules = False
    matches = []
    for answer in app.answers.all():
        question = answer.question
        rules = list(getattr(question, "end_form_rules", []) or [])
        configured_rules |= bool(rules)
        value = str(answer.value or "").strip().lower()
        for index, rule in enumerate(rules):
            expected = str(rule.get("value") or "").strip().lower()
            if expected and expected == value:
                matches.append((question.position, question.id, index, question.slug))
    if matches:
        first_slug = min(matches)[3]
        return (TERMINAL_REASON_BY_SLUG.get(first_slug, "unknown"),)
    if configured_rules and getattr(getattr(app.form, "group", None), "use_combined_application", False):
        return ("unknown",)
    if not (slug.endswith("E_A1") or slug.endswith("M_A1")):
        return ("unknown",)

    entrepreneur = slug.endswith("E_A1")
    requirements = criterion_passes(
        answers,
        aggregate_slugs=("meets_requirements", "e1_meet_requirements") if entrepreneur else (
            "meets_requirements", "m1_meet_requirements", "m1_meets_requirements", "m1_requirements_ok"
        ),
        individual_prefixes=("req_basic_", "e1_req_basic_") if entrepreneur else ("req_basic_", "m1_req_basic_"),
    )
    availability = criterion_passes(
        answers,
        aggregate_slugs=("available_period", "e1_available_period", "availability_ok") if entrepreneur else (
            "available_period", "availability_ok", "m1_availability_ok", "m1_available_period", "m1_available"
        ),
        individual_prefixes=("req_avail_", "e1_req_avail_") if entrepreneur else ("req_avail_", "m1_req_avail_"),
    )
    business = criterion_passes(
        answers,
        aggregate_slugs=("business_active", "e1_has_running_business"),
        individual_prefixes=("req_business_active", "e1_req_business_active"),
    ) if entrepreneur else None

    reasons: list[str] = []
    if entrepreneur and business is False:
        idea_text = _plain(_first(answers, IDEA_SLUGS)).replace("-", " ")
        reasons.append("idea_only" if "idea" in idea_text else "inactive_business")
    if entrepreneur and any(_no(answers.get(slug)) for slug in INTERNET_SLUGS):
        reasons.append("internet")
    if availability is False:
        reasons.append("availability")

    basic_failures = [
        slug for slug, value in answers.items()
        if slug.startswith(("req_basic_", "e1_req_basic_", "m1_req_basic_"))
        and _no(value)
        and "internet" not in slug
        and "business_active" not in slug
    ]
    if basic_failures or (requirements is False and not reasons):
        reasons.append("requirements")
    return tuple(dict.fromkeys(reasons)) or ("unknown",)


@dataclass
class ApplicantReview:
    latest: object
    submissions: list
    reasons: tuple[str, ...]
    historical_reasons: tuple[str, ...]
    reapplied_and_approved: bool
    ambiguous_identity: bool
    identity_unverified: bool

    @property
    def approved(self) -> bool:
        return bool(self.latest.approved_for_grading)

    @property
    def ever_rejected(self) -> bool:
        return bool(self.historical_reasons)


def review_applicants(apps: Iterable, *, include_reasons: bool = True) -> list[ApplicantReview]:
    """Group attempts within one cohort and role, conservatively.

    A document links changed email addresses. An email links records only when
    it has one document and one recognizable name; conflicting identifiers are
    kept separate and marked for review. A name alone never merges records.
    """
    records = []
    email_docs: dict[tuple[str, str], set[str]] = defaultdict(set)
    email_names: dict[tuple[str, str], set[str]] = defaultdict(set)
    for app in apps:
        answers = _answers(app)
        scope = _scope(app)
        email = _email(_first(answers, EMAIL_SLUGS) or app.email)
        document = _document(_first(answers, DOCUMENT_SLUGS))
        name = _name(app.name)
        records.append((app, answers, scope, email, document, name))
        if email and document:
            email_docs[(scope, email)].add(document)
        if email and name:
            email_names[(scope, email)].add(name)

    grouped: dict[tuple, list] = defaultdict(list)
    ambiguous: dict[tuple, bool] = defaultdict(bool)
    for app, answers, scope, email, document, name in records:
        docs = email_docs.get((scope, email), set()) if email else set()
        names = email_names.get((scope, email), set()) if email else set()
        conflict = len(docs) > 1 or len(names) > 1
        if document:
            key = (scope, "document", document)
        elif email and len(docs) == 1 and len(names) <= 1:
            key = (scope, "document", next(iter(docs)))
        elif email:
            key = (scope, "email", email, name if len(names) > 1 else "")
        else:
            key = (scope, "submission", app.id)
        grouped[key].append((app, answers))
        ambiguous[key] |= conflict

    reviews = []
    for key, entries in grouped.items():
        entries.sort(key=lambda item: (item[0].created_at, item[0].id), reverse=True)
        latest, latest_answers = entries[0]
        recovered = bool(latest.approved_for_grading) and any(
            not old.approved_for_grading and old.created_at < latest.created_at
            for old, _answers_map in entries[1:]
        )
        rejected_entries = [item for item in entries if not item[0].approved_for_grading]
        historical_reasons = (
            rejection_reasons(*rejected_entries[0]) if rejected_entries and include_reasons else
            ("unknown",) if rejected_entries else ()
        )
        reviews.append(ApplicantReview(
            latest=latest,
            submissions=[app for app, _answers_map in entries],
            reasons=rejection_reasons(latest, latest_answers) if include_reasons else (),
            historical_reasons=historical_reasons,
            reapplied_and_approved=recovered,
            ambiguous_identity=ambiguous[key],
            identity_unverified=key[1] == "submission",
        ))
    return sorted(reviews, key=lambda review: (review.latest.created_at, review.latest.id), reverse=True)


def review_counts(reviews: Iterable[ApplicantReview]) -> dict:
    reviews = list(reviews)
    reasons = Counter(code for review in reviews if not review.approved for code in review.reasons)
    historical_reasons = Counter(code for review in reviews for code in review.historical_reasons)
    return {
        "people": len(reviews),
        "approved": sum(review.approved for review in reviews),
        "not_approved": sum(not review.approved for review in reviews),
        "reapplied_and_approved": sum(review.reapplied_and_approved for review in reviews),
        "ever_rejected": sum(review.ever_rejected for review in reviews),
        "submissions": sum(len(review.submissions) for review in reviews),
        "ambiguous": sum(review.ambiguous_identity for review in reviews),
        "unverified": sum(review.identity_unverified for review in reviews),
        "reasons": reasons,
        "historical_reasons": historical_reasons,
    }
