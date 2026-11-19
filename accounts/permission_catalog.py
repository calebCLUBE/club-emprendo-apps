"""Plain-English layout of Django permissions for the admin user and role editors.

Every page in the admin top bar (Applications, Profiles, Database, Dashboards,
Tasks) only checks that someone has admin access. Django model permissions
decide what a team member can do in the built-in editors, so this catalog
bundles those models into the areas people recognise and leaves everything
that no page checks under "Other permissions".
"""
from __future__ import annotations

from dataclasses import dataclass, field

from django.contrib.auth.models import Permission

# Column order of the matrix: (action codename prefix, column label).
ACTIONS = (
    ("view", "View"),
    ("add", "Add"),
    ("change", "Edit"),
    ("delete", "Delete"),
)
ACTION_KEYS = tuple(key for key, _label in ACTIONS)

# (area key, title, description, ((app_label, model), ...), warning or "").
AREAS = (
    (
        "forms",
        "Application forms",
        "The form builder: forms, sections, questions, answer options and confirmation emails.",
        (
            ("applications", "formdefinition"),
            ("applications", "section"),
            ("applications", "question"),
            ("applications", "choice"),
            ("applications", "storedemailtemplate"),
        ),
        "",
    ),
    (
        "applications",
        "Application records",
        "Submitted applications, answers and drafts in the record editor.",
        (
            ("applications", "application"),
            ("applications", "answer"),
            ("applications", "applicationdraft"),
        ),
        "",
    ),
    (
        "grading",
        "Grading setup",
        "Grading rubrics, criteria and answer weights.",
        (
            ("applications", "applicationgradingconfig"),
            ("applications", "gradingcriterion"),
            ("applications", "gradingresponseweight"),
        ),
        "",
    ),
    (
        "pairing",
        "Pairing setup",
        "Emparejamiento settings, priority rules and AI comparisons.",
        (
            ("applications", "pairingconfig"),
            ("applications", "pairingpriorityrule"),
            ("applications", "pairingaicomparison"),
        ),
        "",
    ),
    (
        "participants",
        "Participant records",
        "Contract and email status, group participant lists, historical imports, sheet versions and signature events.",
        (
            ("applications", "participantemailstatus"),
            ("applications", "groupparticipantlist"),
            ("applications", "historicalgroupimport"),
            ("applications", "historicalparticipant"),
            ("applications", "participantsheetversion"),
            ("applications", "dropboxsignwebhookevent"),
        ),
        "",
    ),
    (
        "tasks",
        "Task types",
        "The categories used when assigning tasks.",
        (
            ("applications", "tasktype"),
            ("applications", "usertask"),
        ),
        "",
    ),
    (
        "team",
        "Team accounts and roles",
        "Other admins' accounts, roles and permissions.",
        (
            ("accounts", "user"),
            ("auth", "group"),
        ),
        "Edit here lets someone change anyone's access, including their own.",
    ),
)

MODEL_LABELS = {
    ("applications", "formdefinition"): "Forms",
    ("applications", "section"): "Sections",
    ("applications", "question"): "Questions",
    ("applications", "choice"): "Answer options",
    ("applications", "storedemailtemplate"): "Confirmation emails",
    ("applications", "application"): "Applications",
    ("applications", "answer"): "Answers",
    ("applications", "applicationdraft"): "Drafts",
    ("applications", "applicationgradingconfig"): "Grading rubrics",
    ("applications", "gradingcriterion"): "Criteria",
    ("applications", "gradingresponseweight"): "Answer weights",
    ("applications", "pairingconfig"): "Pairing settings",
    ("applications", "pairingpriorityrule"): "Priority rules",
    ("applications", "pairingaicomparison"): "AI comparisons",
    ("applications", "participantemailstatus"): "Contract and email status",
    ("applications", "groupparticipantlist"): "Group participant lists",
    ("applications", "historicalgroupimport"): "Historical imports",
    ("applications", "historicalparticipant"): "Historical participants",
    ("applications", "participantsheetversion"): "Sheet versions",
    ("applications", "dropboxsignwebhookevent"): "Signature events",
    ("applications", "tasktype"): "Task types",
    ("applications", "usertask"): "Assigned tasks",
    ("accounts", "user"): "User accounts",
    ("auth", "group"): "Roles",
}

ACTION_WORDS = {"view": "view", "add": "add", "change": "edit", "delete": "delete"}


@dataclass
class ModelRow:
    key: tuple[str, str]
    label: str
    perms: dict[str, Permission] = field(default_factory=dict)
    extra: list[Permission] = field(default_factory=list)


@dataclass
class Area:
    key: str
    title: str
    description: str
    warning: str
    models: list[ModelRow] = field(default_factory=list)

    def ids_for(self, action: str) -> list[int]:
        return [row.perms[action].pk for row in self.models if action in row.perms]

    @property
    def all_ids(self) -> list[int]:
        ids = [perm.pk for row in self.models for perm in row.perms.values()]
        ids += [perm.pk for row in self.models for perm in row.extra]
        return ids


def _action_of(perm: Permission) -> str | None:
    prefix, _, rest = perm.codename.partition("_")
    if prefix in ACTION_KEYS and rest == perm.content_type.model:
        return prefix
    return None


def _model_label(key: tuple[str, str], content_type) -> str:
    if key in MODEL_LABELS:
        return MODEL_LABELS[key]
    model = content_type.model_class()
    if model is not None:
        return str(model._meta.verbose_name_plural).capitalize()
    return f"{content_type.app_label}: {content_type.model}"


def build_catalog(permissions=None) -> tuple[list[Area], Area]:
    """Group permissions into the known areas plus one "Other permissions" area."""
    if permissions is None:
        permissions = Permission.objects.all()
    permissions = list(
        permissions.select_related("content_type").order_by(
            "content_type__app_label", "content_type__model", "codename"
        )
        if hasattr(permissions, "select_related")
        else permissions
    )

    rows: dict[tuple[str, str], ModelRow] = {}
    for perm in permissions:
        ct = perm.content_type
        key = (ct.app_label, ct.model)
        row = rows.get(key)
        if row is None:
            row = rows[key] = ModelRow(key=key, label=_model_label(key, ct))
        action = _action_of(perm)
        if action:
            row.perms[action] = perm
        else:
            row.extra.append(perm)

    areas: list[Area] = []
    placed: set[tuple[str, str]] = set()
    for key, title, description, model_keys, warning in AREAS:
        area = Area(key=key, title=title, description=description, warning=warning)
        for model_key in model_keys:
            if model_key in rows:
                area.models.append(rows[model_key])
                placed.add(model_key)
        if area.models:
            areas.append(area)

    other = Area(
        key="other",
        title="Other permissions",
        description="Background data that no page checks today. You can usually leave these off.",
        warning="",
        models=sorted(
            (row for key, row in rows.items() if key not in placed),
            key=lambda row: row.label.lower(),
        ),
    )
    return areas, other


def summarize(permission_ids) -> list[str]:
    """Short phrases such as "Application forms: view, edit" for the given permission ids."""
    chosen = {int(pk) for pk in permission_ids}
    if not chosen:
        return []
    areas, other = build_catalog()
    phrases = []
    for area in [*areas, other]:
        actions = [
            ACTION_WORDS[action]
            for action in ACTION_KEYS
            if any(pk in chosen for pk in area.ids_for(action))
        ]
        extras = sum(1 for row in area.models for perm in row.extra if perm.pk in chosen)
        if not actions and not extras:
            continue
        if area is other:
            count = sum(1 for pk in area.all_ids if pk in chosen)
            phrases.append(f"{count} other permission{'s' if count != 1 else ''}")
        else:
            phrases.append(f"{area.title}: {', '.join(actions) or 'special'}")
    return phrases
