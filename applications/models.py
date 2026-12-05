# applications/models.py
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
import uuid

EMAIL_TEMPLATE_PLACEHOLDERS_HELP = (
    "Supports placeholders like {{ group_num }}, {{ group_label }}, {{ track_label }}, "
    "{{ form_name }}, {{ role_word }}, {{ a2_link }}, {{ deadline_text }}, "
    "{{ respond_by_day }}, {{ respond_by_month }}, {{ respond_by_year }}."
)


class FormGroup(models.Model):
    """
    Represents one numbered group. Groups sharing start and end schedule fields
    form a cohort; these dates also fill #(month)/#(year) placeholders.
    """
    number = models.PositiveIntegerField(unique=True)
    start_day = models.PositiveIntegerField(default=1)
    start_month = models.CharField(max_length=30)
    end_month = models.CharField(max_length=30)
    year = models.PositiveIntegerField()
    end_year = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Year in which the group ends. Defaults to the start year.",
    )
    a2_deadline = models.DateField(null=True, blank=True, help_text="Fecha límite para completar la aplicación 2.")
    open_at = models.DateTimeField(null=True, blank=True, help_text="Fecha/hora en la que las aplicaciones del grupo se abrirán automáticamente.")
    close_at = models.DateTimeField(null=True, blank=True, help_text="Fecha/hora en la que las aplicaciones del grupo se cerrarán automáticamente.")
    reminder_1_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Fecha/hora para el recordatorio automático #1 de A2.",
    )
    reminder_2_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Fecha/hora para el recordatorio automático #2 de A2.",
    )
    reminder_3_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Fecha/hora para el recordatorio automático #3 de A2.",
    )
    reminder_1_sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    reminder_2_sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    reminder_3_sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    use_combined_application = models.BooleanField(
        default=False,
        help_text="If enabled, this group uses the combined application flow/database view.",
    )
    custom_name = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text="Optional custom label for this group in admin pages.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text=(
            "If disabled, the group is archived/hidden in participant-management views "
            "while preserving application database records."
        ),
    )
    incomplete_reminder_subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Subject used for incomplete-application reminders. Leave blank to use the default. "
            "Supports {{ group_label }}, {{ form_name }}, and {{ applicant_name }}."
        ),
    )
    incomplete_reminder_body = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Plain-text template used for incomplete-application reminders. Leave blank to use "
            "the default. Supports {{ greeting }}, {{ applicant_name }}, {{ group_label }}, "
            "{{ form_name }}, and {{ resume_url }}."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["number"]

    def __str__(self):
        label = (self.custom_name or "").strip() or f"Group {self.number}"
        end_year = self.end_year or self.year
        return (
            f"{label} ({self.start_day} {self.start_month} {self.year}–"
            f"{self.end_month} {end_year})"
        )

    @property
    def effective_end_year(self) -> int:
        return int(self.end_year or self.year)


def scheduled_group_open_state(group: "FormGroup", now=None) -> bool | None:
    if not group:
        return None

    open_at = getattr(group, "open_at", None)
    close_at = getattr(group, "close_at", None)
    if not open_at and not close_at:
        return None

    now = now or timezone.now()
    desired_open = True
    if open_at and now < open_at:
        desired_open = False
    if close_at and now >= close_at:
        desired_open = False
    return desired_open

class GradingJob(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("running", "Running"),
        ("done", "Done"),
        ("failed", "Failed"),
    ]

    form_slug = models.CharField(max_length=50)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    log = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    def append_log(self, text: str):
        self.log += text + "\n"
        self.save(update_fields=["log"])

class FormDefinition(models.Model):
    """
    Logical form (E_A1, E_A2, M_A1, M_A2) or a group copy (G6_E_A1 etc).
    """
    slug = models.SlugField(unique=True)  # e.g. "E_A1" or "G6_E_A1"
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    intro_page_title = models.CharField(
        max_length=200,
        blank=True,
        default="Antes de comenzar",
        help_text="Título mostrado encima del contenido de la página de introducción.",
    )
    intro_image_data = models.TextField(
        blank=True,
        default="",
        editable=False,
        help_text="Optimized intro-page image stored as a data URI.",
    )
    IMAGE_POSITION_CHOICES = [
        ("above", "Above page content"),
        ("below", "Below page content"),
    ]
    IMAGE_ALIGNMENT_CHOICES = [
        ("left", "Left"),
        ("center", "Center"),
        ("right", "Right"),
    ]
    IMAGE_WIDTH_CHOICES = [
        ("small", "Small"),
        ("medium", "Medium"),
        ("full", "Full width"),
    ]
    intro_image_position = models.CharField(
        max_length=10,
        choices=IMAGE_POSITION_CHOICES,
        default="above",
    )
    intro_image_alignment = models.CharField(
        max_length=10,
        choices=IMAGE_ALIGNMENT_CHOICES,
        default="center",
    )
    intro_image_width = models.CharField(
        max_length=10,
        choices=IMAGE_WIDTH_CHOICES,
        default="full",
    )

    # master vs group copy
    is_master = models.BooleanField(default=False)

    # if is_master=False, this can optionally point to the group it belongs to
    group = models.ForeignKey(
        "applications.FormGroup",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="forms",
    )

    is_public = models.BooleanField(
        default=True,
        help_text=(
            "Public forms are linked directly from the website (A1). "
            "A2 forms are private and used via invite link."
        ),
    )
    accepting_responses = models.BooleanField(default=True)
    manual_open_override = models.BooleanField(
        null=True,
        blank=True,
        default=None,
        help_text="Optional manual override for open/closed state. Leave blank to follow the group schedule.",
    )
    default_section_title = models.CharField(
        max_length=200,
        default="Preguntas generales",
        help_text="Título para las preguntas sin sección asignada.",
    )
    thanks_approved_title = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=(
            "Optional custom title shown on pass/approved thank-you page. "
            "Supports placeholders like {{ group_num }}, {{ group_label }}, {{ track_label }}, {{ form_name }}."
        ),
    )
    thanks_approved_message = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom body shown on pass/approved thank-you page. "
            "Supports placeholders like {{ group_num }}, {{ group_label }}, {{ track_label }}, {{ form_name }}."
        ),
    )
    thanks_approved_image_data = models.TextField(
        blank=True,
        default="",
        editable=False,
        help_text="Optimized approval-page image stored as a data URI.",
    )
    thanks_approved_image_position = models.CharField(
        max_length=10,
        choices=IMAGE_POSITION_CHOICES,
        default="above",
    )
    thanks_approved_image_alignment = models.CharField(
        max_length=10,
        choices=IMAGE_ALIGNMENT_CHOICES,
        default="center",
    )
    thanks_approved_image_width = models.CharField(
        max_length=10,
        choices=IMAGE_WIDTH_CHOICES,
        default="full",
    )
    approval_email_name = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text=(
            "Stored email sent when an applicant reaches the end and submits without "
            "triggering an end-application rule."
        ),
    )
    rejection_email_name = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text=(
            "Default stored email sent when an answer ends the application. "
            "An individual ending rule may override it."
        ),
    )
    thanks_rejected_title = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=(
            "Optional custom title shown on rejected/disqualified page. "
            "Supports placeholders like {{ group_num }}, {{ group_label }}, {{ track_label }}, {{ form_name }}."
        ),
    )
    thanks_rejected_message = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom body shown on rejected/disqualified page. "
            "Supports placeholders like {{ group_num }}, {{ group_label }}, {{ track_label }}, {{ form_name }}."
        ),
    )
    email_a1_approved_subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional custom subject for A1 approved/invite email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a1_approved_body = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom HTML body for A1 approved/invite email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a1_rejected_subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional custom subject for A1 rejected email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a1_rejected_body = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom HTML body for A1 rejected email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a1_to_a2_reminder_subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional custom subject for automatic A1→A2 reminder email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a1_to_a2_reminder_body = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom HTML body for automatic A1→A2 reminder email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a2_received_subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional custom subject for A2 received/valid submission email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a2_received_body = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom HTML body for A2 received/valid submission email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a2_rejected_subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional custom subject for A2 rejected/disqualified email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a2_rejected_body = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom HTML body for A2 rejected/disqualified email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a2_final_reminder_subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Optional custom subject for manual/final A2 reminder email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )
    email_a2_final_reminder_body = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional custom HTML body for manual/final A2 reminder email. "
            + EMAIL_TEMPLATE_PLACEHOLDERS_HELP
        ),
    )


    def __str__(self) -> str:
        return self.name


class StoredEmailTemplate(models.Model):
    form = models.ForeignKey(
        FormDefinition,
        on_delete=models.CASCADE,
        related_name="stored_emails",
    )
    name = models.CharField(max_length=120)
    subject = models.CharField(max_length=255)
    body = models.TextField(
        help_text="Use the formatting toolbar; HTML knowledge is not required.",
    )
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]
        unique_together = ("form", "name")

    def __str__(self):
        return self.name


class Section(models.Model):
    """
    Logical grouping of questions. Used to paginate forms into steps.
    """

    form = models.ForeignKey(
        FormDefinition,
        on_delete=models.CASCADE,
        related_name="sections",
    )

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    position = models.PositiveIntegerField(default=0)
    show_if_question = models.ForeignKey(
        "applications.Question",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sections_conditioned",
        help_text="Optional: only show this section if the question equals the expected value.",
    )
    show_if_value = models.CharField(
        max_length=200,
        blank=True,
        help_text="Match is case-insensitive; works for short_text/choice/boolean. Leave blank for no condition.",
    )
    show_if_question_2 = models.ForeignKey(
        "applications.Question",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sections_conditioned_second",
        help_text="Segunda condición opcional.",
    )
    show_if_value_2 = models.CharField(max_length=200, blank=True)
    LOGIC_AND = "AND"
    LOGIC_OR = "OR"
    LOGIC_CHOICES = [
        (LOGIC_AND, "AND"),
        (LOGIC_OR, "OR"),
    ]
    show_if_logic = models.CharField(
        max_length=3,
        choices=LOGIC_CHOICES,
        default=LOGIC_AND,
        help_text="Cómo combinar las 2 condiciones (si ambas existen).",
    )
    show_if_conditions = models.JSONField(
        default=list,
        blank=True,
        help_text="Lista de condiciones [{'question_id':..., 'value':...}]. Usa lógica AND/OR.",
    )

    class Meta:
        ordering = ["position", "id"]
        unique_together = ("form", "title")

    def __str__(self) -> str:
        return f"{self.form.slug} — {self.title}"


class Question(models.Model):
    SHORT_TEXT = "short_text"
    LONG_TEXT = "long_text"
    INTEGER = "integer"
    BOOLEAN = "boolean"            # single checkbox
    TERMS_ACCEPTANCE = "terms_acceptance"  # yes/no with a linked terms page
    CHOICE = "choice"              # single choice (radio/dropdown)
    MULTI_CHOICE = "multi_choice"  # multiple choice (checkbox list)
    MULTIPLE_CHOICE_GRID = "choice_grid"  # independent checkbox choices across a row/column grid

    FIELD_TYPES = [
        (SHORT_TEXT, "Short text"),
        (LONG_TEXT, "Long text"),
        (INTEGER, "Integer"),
        (BOOLEAN, "Yes/No (checkbox)"),
        (TERMS_ACCEPTANCE, "Terms and conditions acceptance"),
        (CHOICE, "Single choice"),
        (MULTI_CHOICE, "Multiple choice"),
        (MULTIPLE_CHOICE_GRID, "Multiple choice grid"),
    ]

    form = models.ForeignKey(
        FormDefinition,
        on_delete=models.CASCADE,
        related_name="questions",
    )

    text = models.CharField(max_length=255)
    help_text = models.TextField(blank=True)
    terms_content = models.TextField(
        blank=True,
        help_text=(
            "Full terms shown on the linked details page when this is a "
            "Terms and conditions question."
        ),
    )
    field_type = models.CharField(max_length=20, choices=FIELD_TYPES)
    grid_rows = models.TextField(
        blank=True,
        help_text="For multiple choice grids: enter one row label per line.",
    )
    required = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)

    confirm_value = models.BooleanField(
        default=False,
        help_text="If true, render a second confirmation input that must match.",
    )

    show_if_question = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="dependent_questions",
        help_text="Optional: only show this question when another question has the expected value.",
    )
    show_if_value = models.CharField(
        max_length=200,
        blank=True,
        help_text="Case-insensitive match. For yes/no, use 'yes' or 'no'. For choices, use the stored choice value.",
    )
    show_if_conditions = models.JSONField(
        default=list,
        blank=True,
        help_text="Lista de condiciones [{'question_id':..., 'value':...}]. Usa lógica OR (se muestra si cualquiera coincide).",
    )
    end_form_rules = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Terminal answer rules. Each rule may show a final page and send a named stored email."
        ),
    )

    section = models.ForeignKey(
        Section,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="questions",
    )

    slug = models.SlugField(
        help_text="Stable identifier for grading (e.g. 'm_a1_requisitos')."
    )

    active = models.BooleanField(default=True)

    class Meta:
        unique_together = ("form", "slug")
        ordering = ["position"]

    def __str__(self) -> str:
        return f"{self.form.slug} – {self.position}. {self.text}"


class Choice(models.Model):
    question = models.ForeignKey(
        Question,
        on_delete=models.CASCADE,
        related_name="choices",
    )
    label = models.CharField(max_length=200)
    value = models.CharField(
        max_length=100,
        help_text="Machine-readable value stored in Answer.value",
    )
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position"]

    def __str__(self) -> str:
        return f"{self.question.slug} → {self.label}"


class Application(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)

    approved_for_grading = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True only when the applicant completed the form on an approved outcome path.",
    )

    form = models.ForeignKey(
        FormDefinition,
        on_delete=models.PROTECT,
        related_name="applications",
    )

    # These fields are OK to keep for now (even if you later remove them from the forms)
    name = models.CharField(max_length=200)
    email = models.EmailField()

    # Scores (mainly used for A2 forms)
    tablestakes_score = models.FloatField(default=0)
    commitment_score = models.FloatField(default=0)
    nice_to_have_score = models.FloatField(default=0)
    overall_score = models.FloatField(default=0)
    recommendation = models.CharField(max_length=20, blank=True)

    # For A1: token+flag to invite to A2
    invite_token = models.UUIDField(null=True, blank=True, unique=True)
    invited_to_second_stage = models.BooleanField(default=False)
    second_stage_reminder_due_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Automatic follow-up reminder due time for invited A1 applicants.",
    )
    second_stage_reminder_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the automatic A1->A2 reminder was sent.",
    )

    def generate_invite_token(self):
        if not self.invite_token:
            self.invite_token = uuid.uuid4()

    def __str__(self) -> str:
        return f"{self.form.slug} – {self.name} – {self.created_at:%Y-%m-%d}"


class ApplicationDraft(models.Model):
    """Autosaved progress for an application that may never be submitted."""

    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    visitor_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        editable=False,
        help_text="First-party browser identifier used to reconnect return visits.",
    )
    form = models.ForeignKey(
        FormDefinition,
        on_delete=models.CASCADE,
        related_name="drafts",
    )
    application = models.OneToOneField(
        Application,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="source_draft",
    )
    answers = models.JSONField(default=dict, blank=True)
    name = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    current_section = models.PositiveIntegerField(default=1)
    total_sections = models.PositiveIntegerField(default=1)
    answered_questions = models.PositiveIntegerField(default=0)
    total_questions = models.PositiveIntegerField(default=0)
    progress_percent = models.PositiveSmallIntegerField(default=0)
    last_question_slug = models.CharField(max_length=160, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]
        indexes = [models.Index(fields=["form", "completed_at", "updated_at"])]

    def __str__(self) -> str:
        return f"{self.form.slug} draft {self.token}"


class WebsiteTrafficVisit(models.Model):
    """Anonymous per-browser, per-page, per-day traffic aggregate."""

    visitor_id = models.UUIDField(db_index=True)
    visit_date = models.DateField(db_index=True)
    path = models.CharField(max_length=500)
    pageviews = models.PositiveIntegerField(default=0)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-last_seen_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["visitor_id", "visit_date", "path"],
                name="unique_website_visitor_date_path",
            )
        ]
        indexes = [
            models.Index(fields=["visit_date", "path"]),
            models.Index(fields=["visit_date", "visitor_id"]),
        ]

    def __str__(self) -> str:
        return f"{self.visit_date} {self.path} ({self.pageviews})"


class Answer(models.Model):
    application = models.ForeignKey(
        Application,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    value = models.TextField()

    def __str__(self) -> str:
        return f"{self.application.id} – {self.question.slug} = {self.value}"


class GradedFile(models.Model):
    form_slug = models.CharField(
        max_length=50,
        db_index=True,
    )

    # Nullable because this represents a FULL-FORM grading run
    # (not a single application)
    application = models.ForeignKey(
        Application,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="graded_files",
    )

    csv_text = models.TextField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]  # 🔑 fixes latest(), admin lists, UI display

    def __str__(self):
        return f"{self.form_slug} — graded ({self.created_at:%Y-%m-%d %H:%M})"


class GradingJob(models.Model):
    """
    Represents a background grading job (batch or single-application).
    Logs are stored directly in the database so progress can be viewed live
    from the admin UI.
    """

    # --------------------
    # Status machine
    # --------------------
    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_RUNNING, "Running"),
        (STATUS_DONE, "Done"),
        (STATUS_FAILED, "Failed"),
    ]

    # --------------------
    # What is being graded
    # --------------------
    form_slug = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Form slug being graded (e.g. G6_E_A2). Empty if single-app job.",
        db_index=True,
    )

    app_id = models.IntegerField(
        null=True,
        blank=True,
        help_text="Application ID if this job grades a single application.",
    )

    # --------------------
    # Job state + logs
    # --------------------
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )

    log_text = models.TextField(
        blank=True,
        default="",
        help_text="Append-only job log (progress, errors, tracebacks).",
    )
    priority_emails_text = models.TextField(
        blank=True,
        default="",
        help_text="Normalized newline-separated emails to force into Priority status during grading.",
    )

    # --------------------
    # Timestamps
    # --------------------
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    # --------------------
    # Helpers
    # --------------------
    def append_log(self, line: str) -> None:
        """
        Safely append a line to the job log.
        """
        self.log_text = (self.log_text or "") + line.rstrip() + "\n"
        self.save(update_fields=["log_text", "updated_at"])

    def __str__(self) -> str:
        target = self.form_slug or f"app {self.app_id}"
        return f"GradingJob #{self.id} [{self.status}] → {target}"
class PairingJob(models.Model):
    STATUS_QUEUED = "queued"
    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = [
        (STATUS_QUEUED, "Queued"),
        (STATUS_RUNNING, "Running"),
        (STATUS_DONE, "Done"),
        (STATUS_FAILED, "Failed"),
    ]

    group_number = models.IntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    log_text = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def append_log(self, msg: str):
        self.log_text += msg.rstrip() + "\n"
        self.save(update_fields=["log_text", "updated_at"])


class ApplicationGradingConfig(models.Model):
    form = models.OneToOneField(
        FormDefinition,
        on_delete=models.CASCADE,
        related_name="grading_config",
    )
    model_name = models.CharField(max_length=80, blank=True, default="")
    max_total_score = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    rubric_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["form__slug"]

    def __str__(self):
        return f"Grading config: {self.form.slug}"


class GradingCriterion(models.Model):
    TYPE_STRUCTURED = "structured"
    TYPE_AI_TEXT = "ai_text"
    TYPE_CHOICES = [
        (TYPE_STRUCTURED, "Structured / deterministic"),
        (TYPE_AI_TEXT, "AI paragraph score"),
    ]

    config = models.ForeignKey(
        ApplicationGradingConfig,
        on_delete=models.CASCADE,
        related_name="criteria",
    )
    question_slug = models.SlugField(max_length=80)
    label = models.CharField(max_length=160, blank=True, default="")
    criterion_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default=TYPE_STRUCTURED)
    weight = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    prompt = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional AI prompt for paragraph questions. Use {{ criterion }} and {{ response }}. "
            "The response must still ask for 'Score:' and 'Explanation:' lines."
        ),
    )
    negative_allowed = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "id"]
        unique_together = [("config", "question_slug")]

    def __str__(self):
        return f"{self.config.form.slug}: {self.question_slug}"


class GradingResponseWeight(models.Model):
    config = models.ForeignKey(
        ApplicationGradingConfig,
        on_delete=models.CASCADE,
        related_name="response_weights",
    )
    question = models.ForeignKey(
        Question,
        on_delete=models.CASCADE,
        related_name="grading_response_weights",
        help_text="Dropdown/checkbox question whose stored answer should receive this weight.",
    )
    choice = models.ForeignKey(
        Choice,
        on_delete=models.CASCADE,
        related_name="grading_response_weights",
        help_text="One of the predefined choices for the selected question.",
    )
    weight = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "id"]
        unique_together = [("config", "question", "choice")]

    def __str__(self):
        return f"{self.config.form.slug}: {self.question.slug}={self.choice.value} → {self.weight}"

    def clean(self):
        super().clean()
        if self.choice_id and self.question_id and self.choice.question_id != self.question_id:
            raise ValidationError({"choice": "Choice must belong to the selected question."})
        if self.config_id and self.question_id and self.question.form_id != self.config.form_id:
            raise ValidationError({"question": "Question must belong to this grading config's application."})


class PairingConfig(models.Model):
    group = models.OneToOneField(
        FormGroup,
        on_delete=models.CASCADE,
        related_name="pairing_config",
    )
    model_name = models.CharField(max_length=80, blank=True, default="")
    top_k_for_ai = models.PositiveIntegerField(default=3)
    availability_required = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-group__number"]

    def __str__(self):
        return f"Pairing config: Group {self.group.number}"


class PairingPriorityRule(models.Model):
    COMPARE_EXACT = "exact"
    COMPARE_AVAILABILITY = "availability_overlap"
    COMPARE_BUSINESS_AGE = "business_age"
    COMPARE_CHOICES = [
        (COMPARE_EXACT, "Exact answer match"),
        (COMPARE_AVAILABILITY, "Availability overlap"),
        (COMPARE_BUSINESS_AGE, "Mentor experience covers business age"),
    ]

    config = models.ForeignKey(
        PairingConfig,
        on_delete=models.CASCADE,
        related_name="priority_rules",
    )
    label = models.CharField(max_length=160)
    emprendedora_question_slug = models.SlugField(max_length=80)
    mentora_question_slug = models.SlugField(max_length=80)
    comparison_type = models.CharField(max_length=30, choices=COMPARE_CHOICES, default=COMPARE_EXACT)
    weight = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    required = models.BooleanField(default=False)
    output_key = models.SlugField(max_length=80, blank=True, default="")
    active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return f"{self.config.group.number}: {self.label}"


class PairingAIComparison(models.Model):
    config = models.ForeignKey(
        PairingConfig,
        on_delete=models.CASCADE,
        related_name="ai_comparisons",
    )
    label = models.CharField(max_length=160)
    emprendedora_question_slug = models.SlugField(max_length=80)
    mentora_question_slug = models.SlugField(max_length=80)
    weight = models.DecimalField(max_digits=8, decimal_places=2, default=6)
    prompt = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional AI prompt. Use {{ label }}, {{ mentor_text }}, {{ entrepreneur_text }}. "
            "The response must include 'Score:' and 'Reasoning:' lines."
        ),
    )
    output_key = models.SlugField(max_length=80, blank=True, default="")
    active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return f"{self.config.group.number}: {self.label}"


class TaskType(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)
    is_active = models.BooleanField(default=True)
    is_revision_type = models.BooleanField(
        default=False,
        help_text="Used by the Website Revisions page as its default task type.",
    )
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "name", "id"]

    def __str__(self) -> str:
        return self.name


class ParticipantEmailStatus(models.Model):
    email = models.EmailField(unique=True, db_index=True)
    participated = models.BooleanField(default=True)
    contract_signed = models.BooleanField(default=False, db_index=True)
    contract_signed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    contract_signature_request_id = models.CharField(max_length=120, blank=True, default="")
    contract_source = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["email"]
        verbose_name = "Participant Email Status"
        verbose_name_plural = "Participant Email Statuses"

    def __str__(self) -> str:
        state = "yes" if self.participated else "no"
        return f"{self.email} ({state})"


class DropboxSignWebhookEvent(models.Model):
    event_type = models.CharField(max_length=120, db_index=True)
    event_time = models.CharField(max_length=64, blank=True, default="")
    event_hash = models.CharField(max_length=128, blank=True, default="")
    signature_request_id = models.CharField(max_length=120, blank=True, default="", db_index=True)
    signer_emails_text = models.TextField(blank=True, default="")
    payload_json = models.JSONField(default=dict, blank=True)
    payload_digest = models.CharField(max_length=64, unique=True, db_index=True)
    hash_verified = models.BooleanField(default=False, db_index=True)
    processed = models.BooleanField(default=False, db_index=True)
    marked_count = models.PositiveIntegerField(default=0)
    process_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Dropbox Sign Webhook Event"
        verbose_name_plural = "Dropbox Sign Webhook Events"

    def __str__(self) -> str:
        return f"{self.event_type or 'event'} · {self.signature_request_id or 'no-request-id'}"


class GroupParticipantList(models.Model):
    group = models.OneToOneField(
        "applications.FormGroup",
        on_delete=models.CASCADE,
        related_name="participant_list",
    )
    mentoras_emails_text = models.TextField(blank=True)
    emprendedoras_emails_text = models.TextField(blank=True)
    mentoras_sheet_rows = models.JSONField(default=list, blank=True)
    emprendedoras_sheet_rows = models.JSONField(default=list, blank=True)
    google_sheet_url = models.URLField(max_length=1000, blank=True, default="")
    google_sheet_id = models.CharField(max_length=255, blank=True, default="")
    google_sheet_tabs = models.JSONField(default=list, blank=True)
    google_sheet_last_synced_at = models.DateTimeField(null=True, blank=True)
    google_sheet_sync_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-group__number"]
        verbose_name = "Group Participant List"
        verbose_name_plural = "Group Participant Lists"

    def __str__(self) -> str:
        return f"Group {self.group.number} participants"


class CountdownCampaign(models.Model):
    """One planned countdown, with a frozen, reviewable recipient list."""

    key = models.CharField(max_length=80, unique=True)
    group_numbers = models.JSONField(default=list, blank=True)
    recipient_emails = models.JSONField(default=list, blank=True)
    send_hour_bogota = models.PositiveSmallIntegerField(default=9)
    is_active = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class CountdownDelivery(models.Model):
    campaign = models.ForeignKey(CountdownCampaign, on_delete=models.CASCADE)
    message_key = models.CharField(max_length=30)
    recipient_email = models.EmailField()
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "message_key", "recipient_email"],
                name="unique_countdown_delivery",
            )
        ]


class HistoricalGroupImport(models.Model):
    STATUS_PREVIEW = "preview"
    STATUS_IMPORTED = "imported"
    STATUS_CHOICES = [
        (STATUS_PREVIEW, "Preview ready"),
        (STATUS_IMPORTED, "Imported"),
    ]

    group_number = models.PositiveIntegerField(db_index=True)
    group_name = models.CharField(max_length=120, blank=True, default="")
    start_day = models.PositiveIntegerField(default=1)
    start_month = models.CharField(max_length=30)
    end_month = models.CharField(max_length=30)
    year = models.PositiveIntegerField()
    end_year = models.PositiveIntegerField()
    mentoras_filename = models.CharField(max_length=255, blank=True, default="")
    emprendedoras_filename = models.CharField(max_length=255, blank=True, default="")
    mentoras_data = models.JSONField(default=dict, blank=True)
    emprendedoras_data = models.JSONField(default=dict, blank=True)
    field_mapping = models.JSONField(default=dict, blank=True)
    import_summary = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PREVIEW,
        db_index=True,
    )
    group = models.ForeignKey(
        FormGroup,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="historical_imports",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="historical_group_imports",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    imported_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Historical G{self.group_number} import ({self.status})"


class HistoricalParticipant(models.Model):
    TRACK_CHOICES = [
        ("mentoras", "Mentoras"),
        ("emprendedoras", "Emprendedoras"),
    ]

    group = models.ForeignKey(
        FormGroup,
        on_delete=models.CASCADE,
        related_name="historical_participants",
    )
    source_import = models.ForeignKey(
        HistoricalGroupImport,
        on_delete=models.CASCADE,
        related_name="participants",
    )
    track = models.CharField(max_length=24, choices=TRACK_CHOICES, db_index=True)
    name = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(blank=True, default="", db_index=True)
    document_id = models.CharField(max_length=120, blank=True, default="", db_index=True)
    whatsapp = models.CharField(max_length=120, blank=True, default="")
    country = models.CharField(max_length=120, blank=True, default="")
    age = models.CharField(max_length=80, blank=True, default="")
    status = models.CharField(max_length=120, blank=True, default="")
    source_filename = models.CharField(max_length=255, blank=True, default="")
    source_row_number = models.PositiveIntegerField(default=0)
    answers = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["group__number", "track", "source_row_number", "id"]
        indexes = [
            models.Index(
                fields=["group", "track", "email"],
                name="applicatio_group_i_14fc62_idx",
            ),
            models.Index(
                fields=["group", "track", "document_id"],
                name="applicatio_group_i_e22a1c_idx",
            ),
        ]

    def __str__(self) -> str:
        identity = self.name or self.email or self.document_id or f"row {self.source_row_number}"
        return f"G{self.group.number} {self.get_track_display()}: {identity}"


class ParticipantSheetVersion(models.Model):
    TRACK_CHOICES = [
        ("mentoras", "Mentoras"),
        ("emprendedoras", "Emprendedoras"),
    ]

    group = models.ForeignKey(
        "applications.FormGroup",
        on_delete=models.CASCADE,
        related_name="participant_sheet_versions",
    )
    track = models.CharField(max_length=24, choices=TRACK_CHOICES, db_index=True)
    rows = models.JSONField(default=list, blank=True)
    row_count = models.PositiveIntegerField(default=0)
    action = models.CharField(max_length=40, blank=True, default="autosave")
    saved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="participant_sheet_versions",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["group", "track", "-created_at"]),
        ]
        verbose_name = "Participant Sheet Version"
        verbose_name_plural = "Participant Sheet Versions"

    def __str__(self) -> str:
        return f"Group {self.group.number} {self.track} version {self.created_at:%Y-%m-%d %H:%M}"


DEFAULT_TASK_TYPES = [
    {
        "slug": "general",
        "name": "General",
        "position": 10,
        "is_revision_type": False,
    },
    {
        "slug": "follow_up",
        "name": "Follow up",
        "position": 20,
        "is_revision_type": False,
    },
    {
        "slug": "website_revision",
        "name": "Website revision",
        "position": 30,
        "is_revision_type": True,
    },
]


def ensure_default_task_types() -> None:
    for cfg in DEFAULT_TASK_TYPES:
        TaskType.objects.get_or_create(
            slug=cfg["slug"],
            defaults={
                "name": cfg["name"],
                "position": cfg["position"],
                "is_revision_type": cfg["is_revision_type"],
                "is_active": True,
            },
        )


class UserTask(models.Model):
    TYPE_GENERAL = "general"
    TYPE_FOLLOW_UP = "follow_up"
    TYPE_WEBSITE_REVISION = "website_revision"
    LEGACY_TASK_TYPE_LABELS = {
        TYPE_GENERAL: "General",
        TYPE_FOLLOW_UP: "Follow up",
        TYPE_WEBSITE_REVISION: "Website revision",
    }

    STATUS_OPEN = "open"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_UNAVAILABLE = "unavailable"
    STATUS_REVISION_NEEDED = "revision_needed"
    STATUS_DONE = "done"
    STATUS_CHOICES = [
        (STATUS_OPEN, "Open"),
        (STATUS_IN_PROGRESS, "In progress"),
        (STATUS_UNAVAILABLE, "Unavailable"),
        (STATUS_REVISION_NEEDED, "Revision Needed"),
        (STATUS_DONE, "Completed"),
    ]
    PRIORITY_LOW = "low"
    PRIORITY_MEDIUM = "medium"
    PRIORITY_HIGH = "high"
    PRIORITY_URGENT = "urgent"
    PRIORITY_CHOICES = [
        (PRIORITY_URGENT, "P1"),
        (PRIORITY_HIGH, "P2"),
        (PRIORITY_MEDIUM, "P3"),
        (PRIORITY_LOW, "P4"),
    ]

    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="assigned_tasks",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_tasks",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_tasks",
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    task_type = models.CharField(
        max_length=20,
        default=TYPE_GENERAL,
        db_index=True,
    )
    task_type_ref = models.ForeignKey(
        "applications.TaskType",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tasks",
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_OPEN,
        db_index=True,
    )
    follow_up_requested = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Mark tasks that need follow-up from the team.",
    )
    priority = models.CharField(
        max_length=20,
        choices=PRIORITY_CHOICES,
        default=PRIORITY_MEDIUM,
        db_index=True,
    )
    hours_estimate = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
    )
    impact = models.TextField(
        blank=True,
        help_text="What impact this task has and why it matters.",
    )
    due_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.assigned_to} — {self.title}"

    @property
    def task_type_name(self) -> str:
        if self.task_type_ref_id:
            return self.task_type_ref.name
        return self.LEGACY_TASK_TYPE_LABELS.get(self.task_type, self.task_type or "—")


class ImpactSurveySnapshot(models.Model):
    """Last successful download of an Impact survey sheet from Google Drive.

    Kept in the database so the Impact dashboard can show recent data right
    after a deploy (the file cache is wiped) or while Drive is slow.
    """

    kind = models.CharField(max_length=40, unique=True)
    label = models.CharField(max_length=255, blank=True, default="")
    headers = models.JSONField(default=list, blank=True)
    rows = models.JSONField(default=list, blank=True)
    file_name = models.CharField(max_length=255, blank=True, default="")
    file_id = models.CharField(max_length=255, blank=True, default="")
    fetched_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.kind} ({self.fetched_at:%Y-%m-%d %H:%M})"
