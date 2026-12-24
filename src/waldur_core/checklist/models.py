import base64
import binascii
import datetime
import decimal
import hashlib
import math
import pathlib
import subprocess
import sys
import threading
import unicodedata
import uuid
from collections import OrderedDict
from collections.abc import Callable, Set
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import prefetch_related_objects
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.media import models as media_models
from waldur_core.media import utils as media_utils

from . import enums, utils

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager
    from django_stubs_ext import StrOrPromise

# A PDF is parsed in a child process (pdf_pages.py) held to these limits: a
# small crafted file can keep a parser busy for minutes or fill memory, and
# pypdf logs a warning for each broken object of it. The child's log output is
# discarded.
PDF_PAGE_COUNT_CPU_SECONDS = 3
PDF_PAGE_COUNT_TIMEOUT_SECONDS = 10
PDF_PAGE_COUNT_MEMORY_BYTES = 512 * 1024 * 1024
PDF_PAGE_COUNT_MAX_STREAM_BYTES = 16 * 1024 * 1024
PDF_MIME_TYPE = "application/pdf"
PDF_PAGE_COUNT_SCRIPT = str(pathlib.Path(__file__).with_name("pdf_pages.py"))


# Page counts of recent PDFs by their SHA-256, for this process: a file is
# checked when its answer is validated and again when it is stored, by
# different Question instances. Only a definite result is kept, a number of
# pages or "locked"; a file that could not be read, perhaps because the
# machine was busy, is read again next time.
PDF_PAGE_COUNT_CACHE_SIZE = 256
_pdf_page_count_cache: OrderedDict[str, str] = OrderedDict()
_pdf_page_count_lock = threading.Lock()


def count_pdf_pages(content: bytes, name: str) -> int:
    """How many pages the PDF ``content`` has. A file that cannot be read as
    a PDF within the limits above, or that needs a password to open, raises
    ValueError naming it."""
    key = hashlib.sha256(content).hexdigest()
    with _pdf_page_count_lock:
        output = _pdf_page_count_cache.get(key)
        if output is not None:
            _pdf_page_count_cache.move_to_end(key)
    if output is None:
        output = _read_pdf_pages(content)
        if output == "locked" or output.isdigit():
            with _pdf_page_count_lock:
                _pdf_page_count_cache[key] = output
                while len(_pdf_page_count_cache) > PDF_PAGE_COUNT_CACHE_SIZE:
                    _pdf_page_count_cache.popitem(last=False)
    if output == "locked":
        raise ValueError(
            _("“%(name)s” is protected by a password; upload it without one.")
            % {"name": name}
        )
    if not output.isdigit():
        raise ValueError(_("“%(name)s” could not be read as a PDF.") % {"name": name})
    return int(output)


def stored_file_content(**lookup) -> bytes | None:
    """The content of the one stored file matching ``lookup``, loaded on its
    own so that files are held in memory one at a time; None when it is
    gone."""
    content = (
        media_models.File.objects.filter(**lookup)
        .values_list("content", flat=True)
        .first()
    )
    if content is None or isinstance(content, bytes):
        return content
    return bytes(content)


def pdf_page_limit_message(name, pages, limit) -> str:
    """Why a PDF is refused for having more pages than ``limit``."""
    return _("“%(name)s” has %(pages)s pages, limit %(limit)s.") % {
        "name": name,
        "pages": pages,
        "limit": limit,
    }


def _read_pdf_pages(content: bytes) -> str:
    """The line ``pdf_pages.py`` prints for ``content``, or an empty string
    when it did not finish within its limits."""
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                PDF_PAGE_COUNT_SCRIPT,
                str(PDF_PAGE_COUNT_CPU_SECONDS),
                str(PDF_PAGE_COUNT_MEMORY_BYTES),
                str(PDF_PAGE_COUNT_MAX_STREAM_BYTES),
            ],
            input=content,
            capture_output=True,
            timeout=PDF_PAGE_COUNT_TIMEOUT_SECONDS,
            check=False,
        )
        if result.returncode != 0:
            return ""
        return result.stdout.decode("ascii", "replace").strip()
    except (subprocess.TimeoutExpired, OSError):
        return ""


# Question types a repeating group's answers may be told to differ in: those
# whose answers compare as values.
UNIQUE_COLUMN_TYPES = frozenset(
    {
        enums.QuestionTypes.SINGLE_SELECT,
        enums.QuestionTypes.MULTI_SELECT,
        enums.QuestionTypes.TEXT_INPUT,
        enums.QuestionTypes.NUMBER,
        enums.QuestionTypes.DATE,
        enums.QuestionTypes.YEAR,
        enums.QuestionTypes.EMAIL,
        enums.QuestionTypes.URL,
        enums.QuestionTypes.COUNTRY,
        enums.QuestionTypes.PHONE_NUMBER,
    }
)


# Question types whose answers are held to ``min_length`` and ``max_length``.
TEXT_LENGTH_TYPES = (enums.QuestionTypes.TEXT_INPUT, enums.QuestionTypes.TEXT_AREA)
# The types held to min_value and max_value, and those also to step_value.
NUMBER_RANGE_TYPES = (
    enums.QuestionTypes.NUMBER,
    enums.QuestionTypes.YEAR,
    enums.QuestionTypes.RATING,
)
STEP_TYPES = (enums.QuestionTypes.NUMBER, enums.QuestionTypes.RATING)
# Digits a step check counts in: far more than any answer on a scale has.
STEP_PRECISION = 60


class _Cell(NamedTuple):
    """A cell of a repeating group's row, read as an answer to its question
    when the row's own conditions are decided."""

    answer_data: object


# The questions of a repeating group hidden in its rows, by id: a function of
# a row, or one set for every row.
HiddenCells = Callable[[dict], Set[int]] | Set[int]


def hidden_in(hidden: HiddenCells, row) -> Set[int]:
    """The ids of the questions ``hidden`` hides in ``row``."""
    return cast("Set[int]", hidden(row)) if callable(hidden) else hidden


def _format_decimal(value: decimal.Decimal) -> str:
    """A number as a person writes it: 140, not 140.0000; a very large or
    small one in scientific notation."""
    value = value.normalize()
    if value and not -6 <= value.adjusted() <= 15:
        return format(value, ".6g")
    return format(value, "f")


def _comparable(question, value):
    """``value`` as an answer to ``question`` that compares equal to the
    same answer written differently: options by their UUIDs in hex, a number
    by its value, a date by the day it names, text without case, Unicode
    variants or runs of spaces."""
    kind = question.question_type
    if kind in utils.SELECT_QUESTION_TYPES:
        values = value if isinstance(value, list) else [value]
        return frozenset(utils.uuid_hex_or_none(v) or str(v) for v in values)
    if kind in (enums.QuestionTypes.NUMBER, enums.QuestionTypes.YEAR):
        try:
            return decimal.Decimal(str(value))
        except decimal.DecimalException:
            return str(value)
    if kind == enums.QuestionTypes.DATE and isinstance(value, str):
        try:
            return utils.parse_date(value)
        except (ValueError, OverflowError, TypeError):
            return value
    if isinstance(value, str):
        return " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    return str(value)


class CompletionProgress(NamedTuple):
    """How far a set of answers is through a checklist, counting only the
    questions shown for those answers that take an answer: a title,
    instructions or a section is never counted."""

    visible_question_ids: set[int]
    # Those with an answer that counts: not a draft, nor an unticked confirmation.
    answered_question_ids: set[int]
    unanswered_required_question_ids: set[int]
    percentage: float


# Storage prefix for answer attachments. Shared with checklist.media_access so
# the access rule cannot drift from where the files are actually written.
CHECKLIST_FILE_PREFIX = "checklist_files/"


def hidden_from_applicant_q(prefix=""):
    """Matches the questions ``QuestionQuerySet.hidden_from_applicant`` keeps;
    ``prefix`` reaches them through a relation, such as ``question__``."""
    condition = models.Q()
    for path in ("", "section__", "parent__", "parent__section__"):
        condition |= models.Q(**{f"{prefix}{path}hidden_from_applicant": True})
    return condition


class QuestionQuerySet(models.QuerySet):
    def answerable(self):
        """The questions a checklist counts: top-level ones that take an
        answer. A repeating group is one question, its own questions are
        answered in its rows; titles, instructions and sections take none."""
        return self.filter(parent__isnull=True).exclude(
            question_type__in=enums.DISPLAY_ONLY_TYPES
        )

    def hidden_from_applicant(self):
        """The questions whose answers the applicant never reads: those marked
        so, and those in a section marked so. The questions of a repeating
        group are answered in the group's answer, so they follow the group."""
        return self.filter(hidden_from_applicant_q())


class ChecklistQuerySet(models.QuerySet):
    def with_questions_count(self):
        """Annotate ``questions_count``, the checklist's answerable questions
        (``QuestionQuerySet.answerable``), in a subquery so that no join of
        the outer query can multiply it."""
        counted = (
            Question.objects.answerable()
            .filter(checklist=models.OuterRef("pk"))
            .order_by()
            .values("checklist")
            .annotate(count=models.Count("pk"))
            .values("count")
        )
        return self.annotate(
            questions_count=Coalesce(models.Subquery(counted), 0),
        )


class Checklist(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """Main container for metadata questions."""

    # A manager with the methods of its queryset, which ty does not infer.
    objects = cast("ChecklistQuerySet", ChecklistQuerySet.as_manager())

    questions: models.Manager["Question"]

    checklist_type = models.CharField(
        max_length=20,
        choices=enums.ChecklistTypes.choices,
        default=enums.ChecklistTypes.PROJECT_COMPLIANCE,
        help_text=_("Type of compliance this checklist addresses"),
    )
    # Not "customer": Customer.project_metadata_checklist already takes that
    # name for its reverse query.
    organization = models.ForeignKey(
        "structure.Customer",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="owned_checklists",
        help_text=_(
            "Organization the checklist belongs to: only its own calls use it "
            "and only its people see it. Empty for a checklist the whole "
            "portal shares."
        ),
    )

    def get_questions(self):
        """Top-level questions in display order, with what visibility and
        serializers read prefetched.

        A question inside a repeating group is answered as part of its group's
        answer, so it is reached through the group's ``children``, never listed
        on its own.
        """
        return (
            self.questions.filter(parent__isnull=True)
            .order_by("order", "id")
            .select_related("section", "required_when_question")
            .prefetch_related(
                "question_options",
                "sum_of",
                "dependencies__depends_on_question",
                "children__question_options",
                "children__dependencies__depends_on_question",
                "children__required_when_question",
            )
        )

    def answerable_questions(self):
        """The questions the checklist counts (``QuestionQuerySet.answerable``)."""
        return Question.objects.answerable().filter(checklist=self)

    def get_visibility_questions(self):
        """Top-level questions in display order with only what visibility and
        progress read prefetched: a repeating group's questions, and their
        dependencies, tell whether its rows are complete."""
        return (
            self.questions.filter(parent__isnull=True)
            .order_by("order", "id")
            .prefetch_related(
                # With the question each names, which may be another form's.
                models.Prefetch(
                    "dependencies",
                    QuestionDependency.objects.select_related("depends_on_question"),
                ),
                # A multi-select's minimum counts only its own options.
                "question_options",
                "children__question_options",
                "children__dependencies",
            )
        )

    def get_visible_questions(
        self, completion, answers=None, questions=None
    ) -> list["Question"]:
        """Get list of questions that should be visible given current answers in completion context.

        ``answers`` maps question id to the answer that stands for it. It defaults to
        the latest answer per question; multi-writer callers pass one user's answers.
        ``questions`` are the checklist's questions from ``get_questions()``, for
        callers that check many completions of one checklist.
        """
        if answers is None:
            answers = completion.get_latest_answers() if completion.pk else {}
        if questions is None:
            questions = self.get_questions()

        visible_ids = utils.visible_question_ids(
            questions, answers, completion.outside_condition_met
        )
        return [question for question in questions if question.id in visible_ids]

    def get_progress(self, answers, questions=None, outside=None) -> CompletionProgress:
        """Progress of ``answers`` (question id to answer) through the checklist.

        A question hidden by its dependencies cannot be answered, so it is neither
        required nor counted in the percentage; neither is a question of a
        repeating group hidden in every row. Pass ``{}`` for no answers yet,
        and ``questions`` from ``get_visibility_questions()`` when checking many
        sets of answers to one checklist. ``outside(dependency)`` tells whether
        a condition on a question of another form is met; without it, none is.

        A repeating group is one question, answered by its rows: a question
        of the group is never counted on its own, even when ``questions``
        include it.
        """
        if questions is None:
            questions = self.get_visibility_questions()
        questions = [question for question in questions if question.parent_id is None]
        visible_ids = utils.visible_question_ids(questions, answers, outside)
        visible = [
            question
            for question in questions
            if question.id in visible_ids and not question.is_display_only
        ]
        visible_ids = {question.id for question in visible}
        answered_ids = {
            question.id
            for question in visible
            if question.id in answers
            # A repeating group with rows still being filled in is unanswered.
            and (
                question.is_group_answer_complete(
                    answers[question.id].answer_data,
                    question.hidden_cells(answers, questions, outside),
                    answers,
                    visible_ids,
                )
                if question.is_repeating_group
                # Below its minimum count, an answer is a draft.
                else question.is_answer_complete(answers[question.id].answer_data)
            )
        }
        unanswered = {
            question.id
            for question in visible
            if question.id not in answered_ids
            and question.is_required_for(answers, visible_ids)
        }
        if visible:
            answered = len(answered_ids)
            percentage = round((answered / len(visible)) * 100, 1)
        else:
            percentage = 100
        return CompletionProgress(visible_ids, answered_ids, unanswered, percentage)

    def __str__(self):
        return f"{self.name} ({self.get_checklist_type_display()})"

    class Meta:
        ordering = ["checklist_type", "name", "id"]


class Question(core_models.UuidMixin, core_models.DescribableMixin):
    """Individual questions with configurable types, ordering, and review trigger logic based on answer values."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        children: RelatedManager["Question"]
        dependencies: RelatedManager["QuestionDependency"]
        dependent_questions: RelatedManager["QuestionDependency"]
        question_options: RelatedManager["QuestionOption"]
        section_questions: RelatedManager["Question"]

    # A manager with the methods of its queryset, which ty does not infer.
    objects = cast("QuestionQuerySet", QuestionQuerySet.as_manager())

    checklist = models.ForeignKey(
        to=Checklist,
        on_delete=models.CASCADE,
        related_name="questions",
    )
    order = models.PositiveIntegerField(default=0)
    required = models.BooleanField(default=False)
    # Required only while another answer meets a condition. The question is
    # shown either way; ``dependencies`` decide that.
    required_when_question = models.ForeignKey["Question | None"](
        to="self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="conditionally_required_questions",
        help_text=_(
            "Question whose answer makes this one required: it must be "
            "answered only while that answer meets required_when_operator and "
            "required_when_value. It is shown either way."
        ),
    )
    required_when_operator = models.CharField(
        max_length=20,
        choices=enums.ConditionOperators.choices,
        blank=True,
        default="",
        help_text=_(
            "Operator comparing the answer to required_when_question with "
            "required_when_value."
        ),
    )
    required_when_value = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "Answer value(s) to required_when_question that make this question "
            "required. Not used by the not_empty operator."
        ),
    )
    sum_of = models.ManyToManyField(
        to="self",
        through="QuestionSumInput",
        through_fields=("sum_question", "input_question"),
        symmetrical=False,
        blank=True,
        related_name="sums",
        help_text=_(
            "Questions of the same checklist whose answers this NUMBER "
            "question adds up. Its answer is worked out whenever one of them "
            "is saved and cannot be given directly."
        ),
    )
    parent = models.ForeignKey(
        to="self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        help_text=_(
            "Repeating group the question belongs to. Its answers are kept in "
            "the group's answer, one value per row."
        ),
    )
    section = models.ForeignKey["Question | None"](
        to="self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="section_questions",
        help_text=_(
            "Section the question is shown under. Unlike a repeating group's, "
            "its questions are answered and counted on their own; hiding the "
            "section hides them."
        ),
    )
    min_items = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Fewest rows a REPEATING_GROUP answer may have. "
            "A required group needs at least one row either way."
        ),
    )
    max_items = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Most rows a REPEATING_GROUP answer may have."),
    )
    column_totals = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "Limits on the sum of a number column of a REPEATING_GROUP, as "
            "objects {question: <UUID of a number question of the group>, "
            "max: <number>, exact: <bool>}. The rows may add up to at most "
            "max; with exact, the group counts as answered only when they add "
            "up to max exactly."
        ),
    )
    unique_columns = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "UUIDs of questions of a REPEATING_GROUP whose answers must differ "
            "from row to row."
        ),
    )
    question_type = models.CharField(
        max_length=20,
        choices=enums.QuestionTypes.choices,
        default=enums.QuestionTypes.BOOLEAN,
        help_text=_("Type of question and expected answer format"),
    )
    user_guidance = models.TextField(
        blank=True,
        help_text=_(
            "Additional guidance text visible to users when answering and reviewing"
        ),
    )

    # Conditional user guidance configuration
    guidance_answer_value = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Answer value that triggers display of user guidance."),
        null=True,
    )
    guidance_operator = models.CharField(
        max_length=20,
        choices=enums.ConditionOperators.choices,
        default=enums.ConditionOperators.EQUALS,
        blank=True,
        help_text=_("Operator to use when comparing answer with guidance_answer_value"),
    )

    always_show_guidance = models.BooleanField(
        default=True,
        help_text=_(
            "Show user guidance always, regardless of answer. If False, guidance is conditional on answer matching guidance_answer_value with guidance_operator"
        ),
    )

    # Review trigger configuration
    review_answer_value = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Answer value that trigger review."),
        null=True,
    )
    operator = models.CharField(
        max_length=20,
        choices=enums.ConditionOperators.choices,
        default=enums.ConditionOperators.EQUALS,
        blank=True,
    )

    always_requires_review = models.BooleanField(
        default=False,
        help_text=_("This question always requires review regardless of answer"),
    )

    # Number validation fields (also used for YEAR and RATING types)
    min_value = models.DecimalField(
        max_digits=20,
        decimal_places=4,
        null=True,
        blank=True,
        help_text=_(
            "Minimum value allowed for NUMBER, YEAR, and RATING type questions"
        ),
    )
    max_value = models.DecimalField(
        max_digits=20,
        decimal_places=4,
        null=True,
        blank=True,
        help_text=_(
            "Maximum value allowed for NUMBER, YEAR, and RATING type questions"
        ),
    )

    step_value = models.DecimalField(
        max_digits=20,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(decimal.Decimal("0.0001"))],
        help_text=_(
            "Step between the answers a NUMBER or RATING question takes: an "
            "answer less min_value (0 without one) is a whole number of steps. "
            "0.5 takes half points."
        ),
    )

    integer_only = models.BooleanField(
        default=False,
        help_text=_("Accept only whole numbers as answers to a NUMBER question."),
    )

    # Text validation fields
    min_length = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Fewest characters an answer to a TEXT_INPUT or TEXT_AREA question "
            "may have. A blank answer is no answer, so it is not held to it."
        ),
    )
    max_length = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Most characters an answer to a TEXT_INPUT or TEXT_AREA question may have."
        ),
    )

    # Dependency logic operator
    dependency_logic_operator = models.CharField(
        max_length=10,
        choices=enums.DependencyLogicOperators.choices,
        default=enums.DependencyLogicOperators.AND,
        help_text=_(
            "Defines how multiple dependencies are evaluated. "
            "AND: All dependencies must be satisfied. "
            "OR: At least one dependency must be satisfied."
        ),
    )

    # File validation fields
    allowed_file_types = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "List of allowed file extensions (e.g., ['.pdf', '.doc', '.docx']). "
            "If empty, all file types are allowed."
        ),
    )
    allowed_mime_types = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "List of allowed MIME types (e.g., ['application/pdf', 'application/msword']). "
            "If empty, MIME type validation is not enforced. When both extensions and MIME types "
            "are specified, files must match both criteria for security."
        ),
    )
    max_file_size_mb = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Maximum file size in megabytes. If not set, no size limit is enforced."
        ),
    )
    max_files_count = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Maximum number of files allowed for MULTIPLE_FILES type questions. "
            "If not set, no count limit is enforced."
        ),
    )
    max_pdf_pages = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Most pages a PDF uploaded to a FILE or MULTIPLE_FILES question may "
            "have. Only for questions that accept PDF files alone."
        ),
    )
    min_files_count = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Fewest files a required MULTIPLE_FILES question needs to count as "
            "answered. Fewer may be saved while the form is a draft."
        ),
    )

    # Multi-select validation fields
    min_selections = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Fewest options a required MULTI_SELECT question needs to count as "
            "answered. Fewer may be saved while the form is a draft."
        ),
    )
    max_selections = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Most options a MULTI_SELECT answer may choose."),
    )

    # Likert scale validation fields
    likert_scale_length = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        choices=enums.LikertScaleLengths.choices,
        help_text=_(
            "Number of points on the Likert scale (3, 5, or 7). "
            "Required for LIKERT type questions."
        ),
    )
    likert_low_label = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=_(
            "Label for the lowest point on the Likert scale "
            "(e.g. 'Strongly disagree'). Optional."
        ),
    )
    likert_high_label = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=_(
            "Label for the highest point on the Likert scale "
            "(e.g. 'Strongly agree'). Optional."
        ),
    )
    likert_allow_na = models.BooleanField(
        default=False,
        help_text=_(
            "Allow respondents to choose 'N/A' as an answer for LIKERT type questions."
        ),
    )

    # Rich text validation fields
    rich_text_char_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Maximum number of characters allowed in RICH_TEXT type answers. "
            "If not set, no limit is enforced."
        ),
    )
    rich_text_toolbar_level = models.CharField(
        max_length=10,
        blank=True,
        default=enums.RichTextToolbarLevels.STANDARD,
        choices=enums.RichTextToolbarLevels.choices,
        help_text=_(
            "Toolbar level for the rich text editor: 'minimal', 'standard', or 'extended'."
        ),
    )

    export_alias = models.SlugField(
        max_length=100,
        blank=True,
        default="",
        help_text=_(
            "Column header of the question's answers in exports, in place of "
            "its text. Unique within the checklist."
        ),
    )
    autofill_source = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=enums.AutofillSources.choices,
        help_text=_(
            "Profile field of the user filling in the form that is suggested "
            "as the answer while the question has none."
        ),
    )
    prefill_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="prefills",
        help_text=_(
            "Question of an earlier step's form whose answer this question "
            "starts from while it has none."
        ),
    )
    hidden_from_applicant = models.BooleanField(
        default=False,
        help_text=_(
            "Keep the question's answers from the applicant team, such as a "
            "confidential note to the call team in an evaluation form. On a "
            "section it applies to every question in it."
        ),
    )

    class Meta:
        ordering = ["checklist", "order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["checklist", "export_alias"],
                condition=~models.Q(export_alias=""),
                name="checklist_question_unique_export_alias",
            ),
        ]

    @property
    def is_repeating_group(self) -> bool:
        return self.question_type == enums.QuestionTypes.REPEATING_GROUP

    @property
    def is_display_only(self) -> bool:
        return self.question_type in enums.DISPLAY_ONLY_TYPES

    @property
    def is_section(self) -> bool:
        return self.question_type == enums.QuestionTypes.SECTION

    def answers_hidden_from_applicant(self) -> bool:
        """Whether the applicant never reads its answers: it, its section, its
        repeating group or the group's section is hidden from them."""
        return any(
            question.hidden_from_applicant
            or (question.section is not None and question.section.hidden_from_applicant)
            for question in (self, self.parent)
            if question is not None
        )

    def is_required_for(self, answers, visible_ids: Set[int]) -> bool:
        """Whether the question must be answered, given ``answers`` (question
        id to answer) and the ids of the questions shown for them.

        Its condition is met as a dependency is: by an answer to a question
        that is itself shown. For a question of a repeating group both also
        hold the row's own cells and the questions the row shows.
        """
        if self.required:
            return True
        other_id = self.required_when_question_id
        if other_id is None or other_id not in visible_ids:
            return False
        answer = answers.get(other_id)
        return answer is not None and utils.apply_operator(
            answer.answer_data, self.required_when_value, self.required_when_operator
        )

    @property
    def can_be_required(self) -> bool:
        """Whether the question is required, always or under a condition."""
        return self.required or self.required_when_question_id is not None

    def is_shown_only_with(
        self, other: "Question", through_section: bool = False
    ) -> bool:
        """Whether showing this question waits on ``other`` being shown.

        Follows its conditions and its section, however indirectly. With
        ``through_section`` only a way that passes a section counts.
        """
        seen = set()
        pending = [(self.pk, not through_section)]
        while pending:
            pk, counts = pending.pop()
            if pk == other.pk and counts:
                return True
            if pk == other.pk or (pk, counts) in seen:
                continue
            seen.add((pk, counts))
            pending.extend(
                (depends_on_id, counts)
                for depends_on_id in QuestionDependency.objects.filter(
                    question_id=pk
                ).values_list("depends_on_question_id", flat=True)
            )
            section_id = (
                Question.objects.filter(pk=pk).values_list("section_id", flat=True)
            ).first()
            if section_id is not None:
                pending.append((section_id, True))
        return False

    def get_children(self) -> list["Question"]:
        """The questions of a repeating group, in display order.

        ``all()`` keeps a prefetch of ``children`` usable."""
        return sorted(self.children.all(), key=lambda child: (child.order, child.id))

    def _children_with_dependencies(self) -> list["Question"]:
        """``get_children`` with each question's ``dependencies`` loaded, in
        one query at most, so that rows can be judged without more."""
        children = self.get_children()
        prefetch_related_objects(children, "dependencies")
        return children

    def hidden_cells(self, answers, questions=None, outside_form=None) -> HiddenCells:
        """Which of the group's questions each row hides, for ``answers``
        (question id to answer) to the checklist's top-level questions.

        A question of a group may depend on top-level questions of its
        checklist, decided as for a top-level question
        (``utils.visible_question_ids``), and on other questions of its
        group, decided row by row by the row's own answers to them
        (``row_hidden_ids``). A hidden question's cells are kept, but neither
        checked nor required. ``questions`` are the checklist's top-level
        questions with their dependencies prefetched; they are loaded only
        when a question of the group depends on one. ``outside_form`` decides
        the conditions of those questions on another form, as ``outside`` does
        in ``utils.visible_question_ids``. The group's
        ``children__dependencies`` should be prefetched.
        """
        children = self._children_with_dependencies()
        if not any(child.dependencies.all() for child in children):
            return frozenset()
        child_ids = {child.id for child in children}
        dependencies = [
            dependency for child in children for dependency in child.dependencies.all()
        ]
        shown = set()
        if any(dep.depends_on_question_id not in child_ids for dep in dependencies):
            if questions is None:
                questions = self.checklist.get_visibility_questions()
            shown = utils.visible_question_ids(questions, answers, outside_form)

        def outside(dependency):
            answer = answers.get(dependency.depends_on_question_id)
            return (
                dependency.depends_on_question_id in shown
                and answer is not None
                and utils.apply_operator(
                    answer.answer_data,
                    dependency.required_answer_value,
                    dependency.operator,
                )
            )

        if not any(dep.depends_on_question_id in child_ids for dep in dependencies):
            # Only top-level answers decide: every row hides the same.
            return self.row_hidden_ids({}, outside, children)
        return lambda row: self.row_hidden_ids(row, outside, children)

    def row_hidden_ids(self, row, outside=None, children=None) -> frozenset[int]:
        """Ids of the group's questions hidden in ``row``, a row of its
        answer.

        A condition on another question of the group is met by the row's
        answer to it, as long as that question is itself shown in the row; a
        cell that is not a valid answer of its question's type is no answer.
        ``outside(dependency)`` decides a condition on a question outside the
        group; without it, such a condition counts as met, as where only the
        rows are at hand. ``children`` are the group's questions with their
        dependencies, when the caller judges many rows.
        """
        if children is None:
            children = self._children_with_dependencies()
        shown = utils.visible_question_ids(
            children,
            self._row_cells(row, children),
            outside or (lambda dependency: True),
        )
        return frozenset(child.id for child in children if child.id not in shown)

    @staticmethod
    def _row_cells(row, children) -> dict[int, _Cell]:
        """The answers ``row`` gives to ``children``, the group's questions, by
        question id, as its conditions read them: a cell that is not a valid
        answer of its question's type is no answer."""
        if not isinstance(row, dict):
            return {}
        by_hex = {child.uuid.hex: child for child in children}
        cells = {}
        for key, value in row.items():
            child = by_hex.get(utils.uuid_hex_or_none(key))
            if (
                child is not None
                and value not in (None, "", [])
                and utils.is_valid_answer(value, child.question_type)
            ):
                cells[child.id] = _Cell(value)
        return cells

    def normalize_answer(self, answer_data):
        """The answer as it is stored.

        A phone number that can be written in E.164 form is stored in it; one
        that cannot is kept as it is sent, for validation to refuse unless it
        is the answer already stored.

        A repeating group's rows are keyed by their questions' UUIDs in hex,
        cells left empty are dropped, and so are rows left empty; a group with
        no rows left has no answer. Its cells are normalized as answers to
        their own questions. Other answers are stored as they are sent.
        """
        if self.question_type == enums.QuestionTypes.PHONE_NUMBER:
            if isinstance(answer_data, str):
                normalized = utils.normalize_phone_number(answer_data)
                if utils.is_valid_phone_number(normalized):
                    return normalized
            return answer_data
        if not self.is_repeating_group or not isinstance(answer_data, list):
            return answer_data
        children = {child.uuid.hex: child for child in self.get_children()}
        rows = []
        for row in answer_data:
            if not isinstance(row, dict):
                rows.append(row)  # refused by validation
                continue
            cells = {}
            for key, value in row.items():
                if value in (None, "", []):
                    continue
                key_hex = utils.uuid_hex_or_none(key)
                child = children.get(key_hex)
                cells[key_hex or key] = (
                    child.normalize_answer(value) if child is not None else value
                )
            if cells:
                rows.append(cells)
        return rows or None

    def group_answer_errors(
        self,
        answer_data,
        stored=None,
        check_phone_format=True,
        hidden: HiddenCells = frozenset(),
        every_error=False,
    ) -> list["StrOrPromise"]:
        """What keeps a repeating group's rows from being saved, as messages.

        A row names only the group's questions, by UUID, and gives each a
        valid answer of its own type; there are no more rows than
        ``max_items``. A row may leave a required question unanswered, and
        there may be fewer rows than ``min_items``: a draft holds rows still
        being filled in, and ``is_group_answer_complete`` tells when they are
        done.

        ``stored`` is the group's answer already saved: a phone number cell
        that keeps a value it holds for the same question is checked as an
        unchanged answer (see ``is_valid_answer``). With
        ``check_phone_format`` false, phone numbers are not held to E.164
        form at all.

        The cells ``hidden`` hides, the group's questions hidden for the
        answers in each row (``hidden_cells``), are kept as they are,
        unchecked.

        Too many rows, or a broken row, stops the check there unless
        ``every_error`` asks for all of them: the cells and the rules across
        rows are then checked whatever else is wrong.
        """
        if not isinstance(answer_data, list):
            return [_("The answer must be a list of rows.")]
        too_many = self.max_items is not None and len(answer_data) > self.max_items
        if too_many and not every_error:
            return [
                _("At most %(count)s rows are allowed.") % {"count": self.max_items}
            ]
        children = {child.uuid.hex: child for child in self.get_children()}
        # Only phone numbers are let through unchanged, so only their stored
        # values are looked up, in a set per question to keep this linear.
        stored_phones: dict[str, set[str]] = {
            key: set()
            for key, child in children.items()
            if child.question_type == enums.QuestionTypes.PHONE_NUMBER
        }
        if stored_phones and isinstance(stored, list):
            for row in stored:
                if not isinstance(row, dict):
                    continue
                for key, value in row.items():
                    values = stored_phones.get(utils.uuid_hex_or_none(key))
                    if values is not None and isinstance(value, str):
                        values.add(value)
        errors = []
        for number, row in enumerate(answer_data, start=1):
            if not isinstance(row, dict):
                errors.append(
                    _("Row %(row)s is not a row of answers.") % {"row": number}
                )
                continue
            row_hidden = hidden_in(hidden, row)
            for key, value in row.items():
                child = children.get(utils.uuid_hex_or_none(key))
                if child is None:
                    errors.append(
                        _("Row %(row)s answers a question that is not in the group.")
                        % {"row": number}
                    )
                elif value in (None, "", []):
                    continue
                elif not (
                    # A question the top-level answers hide keeps its cells
                    # as sent, typed in before it was hidden: they are held
                    # to their type, not to its range or phone format.
                    utils.is_valid_answer(value, child.question_type)
                    if child.id in row_hidden
                    else child.is_valid_answer(
                        value,
                        previous=value
                        if isinstance(value, str)
                        and (
                            not check_phone_format
                            or value in stored_phones.get(child.uuid.hex, ())
                        )
                        else None,
                    )
                ):
                    limit_error = utils.is_valid_answer(
                        value, child.question_type
                    ) and (
                        child.answer_limit_error(value)
                        or child.number_range_error(value)
                    )
                    if limit_error:
                        errors.append(
                            _("Row %(row)s: “%(question)s”: %(error)s")
                            % {
                                "row": number,
                                "question": child.description,
                                "error": limit_error,
                            }
                        )
                        continue
                    errors.append(
                        _(
                            "Row %(row)s: %(value)r is not a valid answer to “%(question)s”."
                        )
                        % {"row": number, "value": value, "question": child.description}
                        + (
                            " " + str(utils.PHONE_NUMBER_FORMAT_HINT)
                            if child.question_type == enums.QuestionTypes.PHONE_NUMBER
                            else ""
                        )
                    )
        if not errors or every_error:
            errors.extend(self.column_rule_errors(answer_data, hidden))
        if too_many:
            errors.insert(
                0,
                _("At most %(count)s rows are allowed.") % {"count": self.max_items},
            )
        return errors

    def column_rules(self):
        """The group's column totals as ``(question, max, exact)`` and its
        unique columns as questions, leaving out rules on a question that is
        no longer a fitting question of the group."""
        if not self.column_totals and not self.unique_columns:
            return [], []
        children = {child.uuid.hex: child for child in self.get_children()}
        totals = []
        for rule in self.column_totals or []:
            if not isinstance(rule, dict):
                continue
            child = children.get(utils.uuid_hex_or_none(rule.get("question")))
            if child is None or child.question_type != enums.QuestionTypes.NUMBER:
                continue
            try:
                maximum = decimal.Decimal(str(rule.get("max")))
            except decimal.DecimalException:
                continue
            if not maximum.is_finite():
                continue
            totals.append((child, maximum, bool(rule.get("exact"))))
        unique = []
        for key in self.unique_columns or []:
            child = children.get(utils.uuid_hex_or_none(key))
            if child is not None and child.question_type in UNIQUE_COLUMN_TYPES:
                unique.append(child)
        return totals, unique

    @staticmethod
    def _column_cells(answer_data, child, hidden: HiddenCells = frozenset()):
        """The cells of ``child``'s column, as ``(row number, value)``, leaving
        out rows that do not answer it or that ``hidden`` hides it in."""
        for number, row in enumerate(answer_data, start=1):
            if not isinstance(row, dict) or child.id in hidden_in(hidden, row):
                continue
            for key, value in row.items():
                if utils.uuid_hex_or_none(key) == child.uuid.hex and value not in (
                    None,
                    "",
                    [],
                ):
                    yield number, value

    def column_total(
        self, answer_data, child, hidden: HiddenCells = frozenset()
    ) -> decimal.Decimal:
        """The sum of ``child``'s number column over the rows that show it."""
        total = decimal.Decimal(0)
        for _row, value in self._column_cells(answer_data, child, hidden):
            if isinstance(value, bool):
                continue  # refused as a cell of the wrong type
            try:
                number = decimal.Decimal(str(value))
                if number.is_finite():
                    total += number
            except decimal.DecimalException:
                continue  # refused as a cell of the wrong type
        return total

    def column_rule_errors(
        self, answer_data, hidden: HiddenCells = frozenset()
    ) -> list[str]:
        """What breaks the group's rules across rows, as messages naming the
        column: a number column adding up to more than its total, or the same
        answer in two rows of a unique column. A total that must be met
        exactly may fall short here; ``is_group_answer_complete`` holds the
        group to it."""
        if not isinstance(answer_data, list):
            return []
        totals, unique = self.column_rules()
        errors = []
        for child, maximum, _exact in totals:
            total = self.column_total(answer_data, child, hidden)
            if total > maximum:
                errors.append(
                    _(
                        "“%(question)s” adds up to %(total)s over the rows; "
                        "at most %(max)s is allowed."
                    )
                    % {
                        "question": child.description,
                        "total": _format_decimal(total),
                        "max": _format_decimal(maximum),
                    }
                )
        for child in unique:
            seen = {}
            for number, value in self._column_cells(answer_data, child, hidden):
                key = _comparable(child, value)
                if key in seen:
                    errors.append(
                        _(
                            "“%(question)s” has the same answer in rows "
                            "%(first)s and %(row)s; each row needs a different one."
                        )
                        % {
                            "question": child.description,
                            "first": seen[key],
                            "row": number,
                        }
                    )
                    break
                seen[key] = number
        return errors

    def column_total_shortfalls(self, answer_data, hidden: HiddenCells = frozenset()):
        """The exact totals the rows do not meet, as ``(question, total,
        required)``. A column that ``hidden`` hides in every row has no total
        to meet."""
        totals, _unique = self.column_rules()
        shortfalls = []
        rows = [row for row in answer_data if isinstance(row, dict)]
        for child, maximum, exact in totals:
            if not exact or all(child.id in hidden_in(hidden, row) for row in rows):
                continue
            total = self.column_total(answer_data, child, hidden)
            if total != maximum:
                shortfalls.append((child, total, maximum))
        return shortfalls

    def is_group_answer_complete(
        self,
        answer_data,
        hidden: HiddenCells = frozenset(),
        answers=None,
        visible_ids: Set[int] = frozenset(),
    ) -> bool:
        """Whether a repeating group is fully answered: its rows can be saved,
        there are at least ``min_items`` of them, and at least one, and every
        row answers each required question of the group that it shows.
        ``hidden`` hides the group's questions for the answers, row by row
        (``hidden_cells``).

        A question of the group may be required only under a condition on
        another answer: one of its own row, or one of ``answers`` (question id
        to answer) to the top-level questions in ``visible_ids``, those shown.
        Without them, a condition on a top-level question counts as unmet.

        Phone numbers are not held to E.164 form here: the rows are already
        stored, and an answer saved before the format was checked is still an
        answer."""
        if not answer_data or self.group_answer_errors(
            answer_data, check_phone_format=False, hidden=hidden
        ):
            return False
        if self.min_items is not None and len(answer_data) < self.min_items:
            return False
        if self.column_total_shortfalls(answer_data, hidden):
            return False
        children = self.get_children()
        required = [child for child in children if child.can_be_required]
        conditional = any(not child.required for child in required)
        for row in answer_data:
            row_hidden = hidden_in(hidden, row)
            row_answers, row_visible = answers or {}, visible_ids
            if conditional:
                row_answers = {**row_answers, **self._row_cells(row, children)}
                row_visible = visible_ids | {
                    child.id for child in children if child.id not in row_hidden
                }
            cells = {utils.uuid_hex_or_none(key): value for key, value in row.items()}
            if any(
                cells.get(child.uuid.hex) in (None, "", [])
                or not child.is_answer_complete(cells[child.uuid.hex])
                for child in required
                if child.id not in row_hidden
                and child.is_required_for(row_answers, row_visible)
            ):
                return False
        return True

    def answer_count(self, answer_data) -> int | None:
        """How many options a MULTI_SELECT answer chooses, or files a
        MULTIPLE_FILES answer holds, held to a maximum; None for other
        questions. An option written twice, in any spelling of its UUID,
        counts once."""
        if not isinstance(answer_data, list):
            return None
        if self.question_type == enums.QuestionTypes.MULTI_SELECT:
            return len(
                {utils.uuid_hex_or_none(value) or str(value) for value in answer_data}
            )
        if self.question_type == enums.QuestionTypes.MULTIPLE_FILES:
            return len(answer_data)
        return None

    def answered_count(self, answer_data) -> int | None:
        """How many options or files of an answer count towards a minimum:
        the question's own options, and stored files, each once."""
        if not isinstance(answer_data, list):
            return None
        if self.question_type == enums.QuestionTypes.MULTI_SELECT:
            options = {option.uuid.hex for option in self.question_options.all()}
            return len(
                {utils.uuid_hex_or_none(value) for value in answer_data} & options
            )
        if self.question_type == enums.QuestionTypes.MULTIPLE_FILES:
            return len(
                {
                    str(entry["stored_file_id"])
                    for entry in answer_data
                    if isinstance(entry, dict) and entry.get("stored_file_id")
                }
            )
        return None

    def answer_limit_error(self, answer_data) -> "StrOrPromise | None":
        """Why an answer cannot be saved, as a message naming the limit it
        breaks: too many options or files, a text too short or too long, or a
        decimal where only whole numbers are taken. None if it breaks none.

        A blank text is no answer, so it is never too short."""
        if self.question_type in TEXT_LENGTH_TYPES:
            return self._text_length_error(answer_data)
        if self.question_type == enums.QuestionTypes.NUMBER:
            return self._whole_number_error(answer_data)
        count = self.answer_count(answer_data)
        if count is None:
            return None
        if self.question_type == enums.QuestionTypes.MULTI_SELECT:
            if self.max_selections is not None and count > self.max_selections:
                return ngettext(
                    "Choose at most %(count)s option.",
                    "Choose at most %(count)s options.",
                    self.max_selections,
                ) % {"count": self.max_selections}
        elif self.max_files_count and count > self.max_files_count:
            return ngettext(
                "Upload at most %(count)s file.",
                "Upload at most %(count)s files.",
                self.max_files_count,
            ) % {"count": self.max_files_count}
        return None

    def _text_length_error(self, answer_data) -> str | None:
        if not isinstance(answer_data, str):
            return None
        length = len(answer_data)
        if (
            self.min_length is not None
            and length < self.min_length
            and not utils.is_empty_answer(answer_data)
        ):
            return ngettext(
                "Write at least %(limit)s character; the answer has %(length)s.",
                "Write at least %(limit)s characters; the answer has %(length)s.",
                self.min_length,
            ) % {"limit": self.min_length, "length": length}
        if self.max_length is not None and length > self.max_length:
            return ngettext(
                "Write at most %(limit)s character; the answer has %(length)s.",
                "Write at most %(limit)s characters; the answer has %(length)s.",
                self.max_length,
            ) % {"limit": self.max_length, "length": length}
        return None

    def _whole_number_error(self, answer_data) -> "StrOrPromise | None":
        if not self.integer_only or isinstance(answer_data, bool):
            return None
        try:
            number = decimal.Decimal(str(answer_data))
            if not number.is_finite() or number == number.to_integral_value():
                return None  # what is no number is refused as such
        except decimal.DecimalException:
            return None
        return _("Enter a whole number.")

    def is_off_step(self, answer_data) -> bool:
        """Whether a number answer lies between two of the question's steps:
        less ``min_value`` (0 without one), it is no whole number of
        ``step_value``. Counted in decimals, where 0.3 is three steps of 0.1."""
        if self.step_value is None or self.question_type not in STEP_TYPES:
            return False
        if isinstance(answer_data, bool):
            return False
        try:
            number = decimal.Decimal(str(answer_data))
        except decimal.DecimalException:
            return False  # what is no number is refused as such
        if not number.is_finite():
            return False
        remainder = self._step_remainder(number)
        # One too far from the start to count its steps is refused, never
        # raised.
        return remainder is None or remainder != 0

    def _step_remainder(self, number):
        """What is left of ``number`` past its last whole step from the
        start: exact for any answer a scale holds, None for one so far from
        the start that its count of steps runs past the precision."""
        start = decimal.Decimal(str(self.min_value or 0))
        step = decimal.Decimal(str(self.step_value))
        with decimal.localcontext() as context:
            context.prec = STEP_PRECISION
            context.traps[decimal.Inexact] = True
            try:
                return (number - start) % step
            except decimal.DecimalException:
                return None

    def number_range_error(self, answer_data) -> "StrOrPromise | None":
        """Why a number answer is outside the question's range or between
        its steps, as a message naming them: "Enter a number between 0 and 5
        in steps of 0.5." None if it is inside, or is no number."""
        if self.question_type not in NUMBER_RANGE_TYPES or isinstance(
            answer_data, bool
        ):
            return None
        try:
            number = decimal.Decimal(str(answer_data))
        except decimal.DecimalException:
            return None
        if not number.is_finite():
            return None
        low, high = (
            None if value is None else decimal.Decimal(str(value))
            for value in (self.min_value, self.max_value)
        )
        # A rating without a step of its own takes whole points.
        whole = (
            self.question_type == enums.QuestionTypes.RATING and self.step_value is None
        )
        if not (
            (low is not None and number < low)
            or (high is not None and number > high)
            or self.is_off_step(answer_data)
            or (whole and number != number.to_integral_value())
        ):
            return None
        stepped = self.step_value is not None and self.question_type in STEP_TYPES
        values = {
            "min": utils.plain_number(low),
            "max": utils.plain_number(high),
            "step": utils.plain_number(self.step_value),
        }
        if (
            stepped
            and not (low is not None and number < low)
            and not (high is not None and number > high)
            and self._step_remainder(number) is None
        ):
            # Inside the range, but too large to count its steps: no step
            # message would be true of it.
            return (
                _(
                    "This number is too large to check against steps of "
                    "%(step)s. Enter one with fewer digits."
                )
                % values
            )
        if whole:
            if low is not None and high is not None:
                return _("Enter a whole number between %(min)s and %(max)s.") % values
            if low is not None:
                return _("Enter a whole number of at least %(min)s.") % values
            if high is not None:
                return _("Enter a whole number of at most %(max)s.") % values
            return _("Enter a whole number.")
        if low is not None and high is not None:
            if stepped:
                return (
                    _(
                        "Enter a number between %(min)s and %(max)s in steps of %(step)s."
                    )
                    % values
                )
            return _("Enter a number between %(min)s and %(max)s.") % values
        if low is not None:
            if stepped:
                return (
                    _("Enter a number of at least %(min)s in steps of %(step)s.")
                    % values
                )
            return _("Enter a number of at least %(min)s.") % values
        if high is not None:
            if stepped:
                return (
                    _("Enter a number of at most %(max)s in steps of %(step)s.")
                    % values
                )
            return _("Enter a number of at most %(max)s.") % values
        return _("Enter a number in steps of %(step)s.") % values

    def is_answer_complete(self, answer_data) -> bool:
        """Whether a stored answer counts as answering the question.

        A MULTI_SELECT or MULTIPLE_FILES answer below its minimum count is kept
        as a draft, not counted. Only the question's own options and distinct
        stored files count. A text or number that breaks a limit set after it
        was saved does not count either, nor does a blank text where a minimum
        length is set. A CONFIRMATION is answered only when ticked."""
        if self.question_type == enums.QuestionTypes.CONFIRMATION:
            return answer_data is True
        if self.question_type in (*TEXT_LENGTH_TYPES, enums.QuestionTypes.NUMBER):
            if self.min_length is not None and utils.is_empty_answer(answer_data):
                return False
            return self.answer_limit_error(answer_data) is None
        if self.question_type == enums.QuestionTypes.MULTI_SELECT:
            minimum = self.min_selections
        elif self.question_type == enums.QuestionTypes.MULTIPLE_FILES:
            minimum = self.min_files_count
        else:
            return True
        if minimum is None:
            return True
        count = self.answered_count(answer_data)
        return count is not None and count >= minimum

    def iter_group_rows(self, answer_data, hidden: HiddenCells | None = None):
        """Each row of a repeating group's answer as ``(question, value)``
        pairs, in the order of the group's questions, leaving out what the row
        does not answer and what it hides: ``hidden`` (``hidden_cells``) for
        the checklist's answers, or, without them, what the row's own answers
        hide (``row_hidden_ids``)."""
        if not isinstance(answer_data, list):
            return
        children = self._children_with_dependencies()
        row_rules = hidden is None and any(
            child.dependencies.all() for child in children
        )
        for row in answer_data:
            if not isinstance(row, dict):
                continue
            cells = {utils.uuid_hex_or_none(key): value for key, value in row.items()}
            if hidden is not None:
                row_hidden = hidden_in(hidden, row)
            elif row_rules:
                row_hidden = self.row_hidden_ids(row, children=children)
            else:
                row_hidden = frozenset()
            yield [
                (child, cells[child.uuid.hex])
                for child in children
                if cells.get(child.uuid.hex) not in (None, "", [])
                and child.id not in row_hidden
            ]

    def group_answer_text(
        self, answer_data, cell_text, hidden: HiddenCells | None = None
    ) -> str:
        """A repeating group's answer as text: a line per row, each cell as
        ``question: value``, with ``cell_text(question, value)`` writing the
        value. ``hidden`` is as for ``iter_group_rows``."""
        lines = []
        for row in self.iter_group_rows(answer_data, hidden):
            cells = []
            for child, value in row:
                text = cell_text(child, value)
                if text not in (None, ""):
                    cells.append(f"{child.description}: {text}")
            if cells:
                lines.append("; ".join(cells))
        return "\n".join(lines)

    def is_valid_answer(
        self,
        answer_data: dict | list | str | int | float | bool | datetime.date | None,
        previous=None,
    ) -> bool:
        """Whether ``answer_data`` may be saved as the answer to this question.

        ``previous`` is the answer already stored. A phone number must be in
        E.164 form unless it is that stored answer unchanged, so that answers
        saved before phone numbers were checked can be sent again as they are.
        A blank one is no number at all and is not checked, as before.
        """
        if self.is_display_only:
            return False

        if self.required and answer_data is None:
            return False

        if self.is_repeating_group:
            return answer_data is None or not self.group_answer_errors(
                answer_data, previous
            )

        # First check basic type validation
        if not utils.is_valid_answer(answer_data, self.question_type):
            return False

        if self.answer_limit_error(answer_data):
            return False

        if (
            self.question_type == enums.QuestionTypes.PHONE_NUMBER
            and isinstance(answer_data, str)
            and answer_data.strip()
            and answer_data != previous
        ):
            return utils.is_valid_phone_number(answer_data)

        # Additional validation for NUMBER, YEAR, and RATING types with min/max constraints
        if (
            self.question_type
            in [
                enums.QuestionTypes.NUMBER,
                enums.QuestionTypes.YEAR,
                enums.QuestionTypes.RATING,
            ]
            and answer_data is not None
        ):
            # Only apply min/max validation to numeric types (int, float)
            # String values should be handled by the basic type validation first
            # Convert string numbers to float for validation
            try:
                if isinstance(answer_data, bool):
                    return False
                if isinstance(answer_data, str):
                    numeric_value = float(answer_data)
                elif isinstance(answer_data, int | float):
                    numeric_value = float(answer_data)
                else:
                    return False
                # NaN passes any range, and neither it nor infinity is a number
                # anyone answers.
                if not math.isfinite(numeric_value):
                    return False

                # Check minimum value
                if self.min_value is not None and numeric_value < float(self.min_value):
                    return False

                # Check maximum value
                if self.max_value is not None and numeric_value > float(self.max_value):
                    return False
                # A rating without a step of its own takes whole points.
                if (
                    self.question_type == enums.QuestionTypes.RATING
                    and self.step_value is None
                    and not numeric_value.is_integer()
                ):
                    return False
            except (ValueError, TypeError, OverflowError):
                # A number too large for a float is no answer anyone gives.
                return False
            if self.is_off_step(answer_data):
                return False

        # Additional validation for FILE and MULTIPLE_FILES type with constraints
        if (
            self.question_type
            in [enums.QuestionTypes.FILE, enums.QuestionTypes.MULTIPLE_FILES]
            and answer_data is not None
        ):
            return self.is_valid_file_answer(answer_data)

        # Additional validation for LIKERT type with scale length constraint
        if self.question_type == enums.QuestionTypes.LIKERT and answer_data is not None:
            if answer_data == "na":
                return bool(self.likert_allow_na)
            if not isinstance(answer_data, int) or isinstance(answer_data, bool):
                return False
            scale_length = self.likert_scale_length or enums.LikertScaleLengths.FIVE
            return 0 <= answer_data < scale_length

        # Additional validation for RICH_TEXT type with character limit
        if (
            self.question_type == enums.QuestionTypes.RICH_TEXT
            and answer_data is not None
        ):
            if not isinstance(answer_data, str):
                return False
            if (
                self.rich_text_char_limit is not None
                and len(answer_data) > self.rich_text_char_limit
            ):
                return False

        return True

    def _process_single_file(self, file_data, validate_only=False):
        """Process and validate a single file. Returns processed file data or raises exception if invalid."""
        if not isinstance(file_data, dict):
            raise ValueError(_("Each file must be an object with a name and content."))

        # Check required fields
        required_fields = ["name", "content"]
        if not all(key in file_data for key in required_fields):
            raise ValueError(_("Each file needs a name and content."))
        name = str(file_data.get("name", ""))

        # Validate and process base64 content
        content_str = file_data.get("content", "")
        if not content_str:
            raise ValueError(_("“%(name)s” is empty.") % {"name": name})

        # Decode base64 content with validation
        try:
            file_content = base64.b64decode(content_str, validate=True)
        except (binascii.Error, TypeError, ValueError):
            raise ValueError(
                _("The content of “%(name)s” is not base64 encoded.") % {"name": name}
            )
        actual_file_size = len(file_content)

        detected_mime_type = self.check_file_content(name, file_content)

        if validate_only:
            return True

        # Return processed file metadata (for actual processing)
        return {
            "name": file_data.get("name", ""),
            "size": actual_file_size,
            "mime_type": detected_mime_type,
            "content": file_content,  # Include content for storage
        }

    def file_size_error(self, name, size) -> str | None:
        """Why a file of ``size`` bytes is too large for this question, as a
        message naming the limit; None if it is not."""
        if self.max_file_size_mb and size > self.max_file_size_mb * 1024 * 1024:
            return _("“%(name)s” is %(size)s MB; the limit is %(limit)s MB.") % {
                "name": name,
                "size": f"{size / 1024 / 1024:.1f}",
                "limit": self.max_file_size_mb,
            }
        return None

    def check_file_content(self, name, file_content) -> str:
        """Check a file's content against this question's limits: extension,
        detected MIME type, size and PDF pages. Return the detected MIME type,
        or raise ValueError naming the file and the reason."""
        # Ensure we actually have some content
        if len(file_content) == 0:
            raise ValueError(_("“%(name)s” is empty.") % {"name": name})

        # Detect MIME type from actual content for security
        import magic

        detected_mime_type = magic.from_buffer(file_content[:1024], mime=True)

        # Check file extension if restrictions are set
        if self.allowed_file_types:
            file_ext = "." + name.split(".")[-1].lower() if "." in name else ""
            allowed_extensions = [ext.lower() for ext in self.allowed_file_types]
            if file_ext not in allowed_extensions:
                raise ValueError(
                    _("“%(name)s”: files of type %(type)s are not accepted here.")
                    % {"name": name, "type": file_ext or _("(none)")}
                )

        # Check MIME type if restrictions are set
        if self.allowed_mime_types:
            if detected_mime_type not in self.allowed_mime_types:
                # Also check for wildcard matches (e.g., 'image/*' matches 'image/jpeg')
                mime_category = detected_mime_type.split("/")[0]
                wildcard_match = any(
                    allowed.endswith("/*") and allowed.startswith(mime_category + "/")
                    for allowed in self.allowed_mime_types
                )
                if not wildcard_match:
                    raise ValueError(
                        _("“%(name)s”: content of type %(type)s is not accepted here.")
                        % {"name": name, "type": detected_mime_type}
                    )

        # Check file size if limit is set
        size_error = self.file_size_error(name, len(file_content))
        if size_error:
            raise ValueError(size_error)

        if self.max_pdf_pages:
            pages = count_pdf_pages(file_content, name)
            if pages > self.max_pdf_pages:
                raise ValueError(
                    pdf_page_limit_message(name, pages, self.max_pdf_pages)
                )

        return detected_mime_type

    def is_valid_file_answer(self, answer_data) -> bool:
        """Validate file answer data against file constraints."""
        return self.file_answer_error(answer_data) is None

    def file_answer_error(self, answer_data) -> "StrOrPromise | None":
        """Why a FILE or MULTIPLE_FILES answer cannot be saved, as a message
        naming the file; None if it can."""
        if self.question_type == enums.QuestionTypes.FILE:
            if not isinstance(answer_data, dict):
                return _("The answer must be a file.")
            files = [answer_data]
        elif self.question_type == enums.QuestionTypes.MULTIPLE_FILES:
            if not isinstance(answer_data, list):
                return _("The answer must be a list of files.")
            files = answer_data
        else:
            return None

        for file_data in files:
            # Skip already-processed files (have stored_file_id, no raw content)
            if (
                isinstance(file_data, dict)
                and "stored_file_id" in file_data
                and "content" not in file_data
            ):
                continue
            try:
                self._process_single_file(file_data, validate_only=True)
            except ValueError as e:
                return str(e)
            except Exception:
                return _("The file could not be read.")
        return None

    def process_file_answer(self, answer_data):
        """Process file answer data, extracting metadata and storing content."""
        if self.question_type not in [
            enums.QuestionTypes.FILE,
            enums.QuestionTypes.MULTIPLE_FILES,
        ]:
            return answer_data

        if self.question_type == enums.QuestionTypes.FILE:
            files = [answer_data] if isinstance(answer_data, dict) else []
        else:  # multiple_files
            files = answer_data if isinstance(answer_data, list) else []

        processed_files = []

        for file_data in files:
            # Skip already-processed files (have stored_file_id, no raw content)
            if (
                isinstance(file_data, dict)
                and "stored_file_id" in file_data
                and "content" not in file_data
            ):
                processed_files.append(file_data)
                continue

            try:
                # Use the helper method to process and validate the file
                processed_data = self._process_single_file(
                    file_data, validate_only=False
                )

                # Store content in media storage and create final metadata
                processed_file = {
                    "name": processed_data["name"],
                    "size": processed_data["size"],
                    "mime_type": processed_data["mime_type"],
                    "stored_file_id": self._store_file_content(
                        processed_data["name"] or "unnamed_file",
                        processed_data["content"],
                        processed_data["mime_type"],
                    ),
                }

                processed_files.append(processed_file)

            except Exception:
                # Skip invalid files
                continue

        if self.question_type == enums.QuestionTypes.FILE:
            return processed_files[0] if processed_files else None
        else:  # multiple_files
            return processed_files

    def _store_file_content(self, filename, content, mime_type):
        """Store file content using Waldur's media system."""
        return str(self._create_file(filename, content, mime_type).uuid)

    def _create_file(self, filename, content, mime_type):
        """The media file holding ``content``, under a unique name."""
        unique_filename = f"{CHECKLIST_FILE_PREFIX}{uuid.uuid4().hex}_{filename}"

        # Create file record
        content_hash = media_utils.get_image_hash(content)
        return media_models.File.objects.create(
            content=content,
            size=len(content),
            name=unique_filename,
            mime_type=mime_type,
            hash=content_hash,
        )

    def should_trigger_review(self, answer_data: Any) -> bool:
        """Check if this answer should trigger a review"""
        if self.always_requires_review:
            return True

        if self.review_answer_value and self.operator:
            return utils.apply_operator(
                answer_data, self.review_answer_value, self.operator
            )

        return False

    def should_show_guidance(self, answer_data: Any) -> bool:
        """Check if user guidance should be shown for this answer"""
        if self.always_show_guidance:
            return bool(self.user_guidance.strip())

        if (
            self.guidance_answer_value is not None
            and self.guidance_operator
            and self.user_guidance.strip()
        ):
            return utils.apply_operator(
                answer_data, self.guidance_answer_value, self.guidance_operator
            )

        return False

    def get_answer_display(
        self, answer_data: Any, hidden: HiddenCells | None = None
    ) -> Any:
        """
        Convert answer data to human-readable format.

        For single_select and multi_select questions, resolves UUIDs to labels.
        For other question types, returns the answer data as-is.

        Args:
            answer_data: Raw answer data (may contain UUIDs for select-type questions)
            hidden: For a repeating group, the cells its rows hide, as for
                ``iter_group_rows``

        Returns:
            Human-readable answer data (labels for select-type questions, original data for others)
        """
        if self.is_repeating_group:
            # Each row with its select answers resolved to labels.
            return [
                {
                    child.uuid.hex: child.get_answer_display(value)
                    for child, value in row
                }
                for row in self.iter_group_rows(answer_data, hidden)
            ]

        if self.question_type not in [
            enums.QuestionTypes.SINGLE_SELECT,
            enums.QuestionTypes.MULTI_SELECT,
        ]:
            return answer_data

        if answer_data is None:
            return None

        options_map = {str(opt.uuid): opt.label for opt in self.question_options.all()}

        if self.question_type == enums.QuestionTypes.SINGLE_SELECT:
            # Single select is stored as a list with one element
            if isinstance(answer_data, list) and len(answer_data) > 0:
                uuid_val = answer_data[0]
                return options_map.get(str(uuid_val), str(uuid_val))
            return options_map.get(str(answer_data), str(answer_data))

        elif self.question_type == enums.QuestionTypes.MULTI_SELECT:
            if not isinstance(answer_data, list):
                return answer_data

            return [
                options_map.get(str(uuid_val), str(uuid_val))
                for uuid_val in answer_data
            ]

        return answer_data

    def __str__(self):
        return (
            f"{self.description[:50]}..."
            if len(self.description) > 50
            else self.description
        )


class QuestionOption(core_models.UuidMixin):
    """Multiple choice options for questions with ordering support."""

    question = models.ForeignKey(
        Question, on_delete=models.CASCADE, related_name="question_options"
    )
    label = models.CharField(max_length=255)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return f"{self.question.description[:30]}... - {self.label}"


class QuestionSumInput(models.Model):
    """A question a sum adds up (``Question.sum_of``)."""

    # Explicit, so that a database migrated to it and one built from the
    # models agree on the key's type.
    id = models.BigAutoField(primary_key=True)
    sum_question = models.ForeignKey(
        Question, on_delete=models.CASCADE, related_name="+"
    )
    input_question = models.ForeignKey(
        Question, on_delete=models.CASCADE, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["sum_question", "input_question"],
                name="checklist_question_sum_input_unique",
            )
        ]


class QuestionDependency(core_models.UuidMixin, TimeStampedModel):
    """Conditional visibility logic - questions can depend on other questions' answers with circular dependency prevention."""

    question = models.ForeignKey(
        Question, on_delete=models.CASCADE, related_name="dependencies"
    )
    depends_on_question = models.ForeignKey(
        Question, on_delete=models.CASCADE, related_name="dependent_questions"
    )
    required_answer_value = models.JSONField(
        # Blank only for the not_empty operator; clean() refuses it otherwise.
        blank=True,
        help_text=_("The answer value(s) that make this question visible"),
    )
    operator = models.CharField(
        max_length=20,
        choices=enums.ConditionOperators.choices,
        default=enums.ConditionOperators.EQUALS,
    )

    def __str__(self):
        return f"{self.question.description[:30]}... depends on {self.depends_on_question.description[:30]}..."

    def clean(self):
        field = cast("models.JSONField", self._meta.get_field("required_answer_value"))
        if self.operator == enums.ConditionOperators.NOT_EMPTY:
            # It compares against nothing, but the column is not nullable.
            self.required_answer_value = []
        elif self.required_answer_value in field.empty_values:
            raise ValidationError(
                {"required_answer_value": field.error_messages["blank"]}
            )

    @staticmethod
    def is_circular(question, depends_on_question):
        # Direct self-dependency
        if question == depends_on_question:
            return True

        # Check for circular dependencies through other questions
        visited = set()
        current = depends_on_question

        while current:
            if current in visited:
                return True
            visited.add(current)

            # Find next dependency
            next_dependency = QuestionDependency.objects.filter(
                question=current
            ).first()
            if not next_dependency:
                break

            current = next_dependency.depends_on_question

            # If we reach the original question, we have a cycle
            if current == question:
                return True

        return False

    class Meta:
        verbose_name = "Question dependency"
        verbose_name_plural = "Question dependencies"
        ordering = ["created", "id"]


class ChecklistCompletion(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """Generic checklist completion tracking for any domain model."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        answers: RelatedManager["Answer"]
        # Set by a caller that loads the answers of many completions at once.
        _prefetched_answers: list["Answer"]

    # Reference to the checklist being completed
    checklist = models.ForeignKey(
        Checklist, on_delete=models.CASCADE, help_text=_("Checklist being completed")
    )

    # Generic foreign key to the domain object (e.g., Proposal, Project, etc.)
    scope_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        help_text=_("Type of object this completion belongs to"),
    )
    scope_object_id = models.PositiveIntegerField(
        help_text=_("ID of the object this completion belongs to")
    )
    scope = GenericForeignKey("scope_content_type", "scope_object_id")

    # Completion status fields
    is_completed = models.BooleanField(
        default=False, help_text=_("Whether all required questions have been answered")
    )

    requires_review = models.BooleanField(
        default=False, help_text=_("Whether any answers triggered review requirements")
    )

    reviewed_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text=_("User who reviewed the checklist completion"),
    )

    reviewed_at = models.DateTimeField(null=True, blank=True)

    review_notes = models.TextField(blank=True, help_text=_("Notes from the reviewer"))

    left_blank = models.ManyToManyField(
        Question,
        through="QuestionLeftBlank",
        blank=True,
        related_name="+",
        help_text=_(
            "Questions that start from an earlier step's answer or the user's "
            "profile, saved without an answer: they are not filled in again."
        ),
    )

    class Meta:
        unique_together = ["scope_content_type", "scope_object_id", "checklist"]
        verbose_name = "Checklist completion"
        verbose_name_plural = "Checklist completions"
        ordering = ["-modified", "id"]

    def __str__(self):
        return f"{self.scope} - {self.checklist.name}"

    # Set to decide conditions on other forms' questions otherwise than for
    # ``scope``, as for a form nobody has answered yet, which has none.
    outside_conditions: Callable[[Any], bool] | None = None

    def outside_condition_met(self, dependency) -> bool:
        """Whether ``dependency``, a condition on a question of another form,
        is met: as the app the completion's scope belongs to says
        (``utils.OUTSIDE_CONDITIONS``), and never without one. The scope is
        read only when a form has such a condition."""
        if self.outside_conditions is None:
            resolver = None
            if self.scope_content_type_id:
                content_type = ContentType.objects.get_for_id(
                    self.scope_content_type_id
                )
                resolver = utils.OUTSIDE_CONDITIONS.get(
                    f"{content_type.app_label}.{content_type.model}"
                )
            scope = self.scope if resolver else None
            self.outside_conditions = (
                resolver(scope)
                if resolver is not None and scope is not None
                else lambda dependency: False
            )
        return self.outside_conditions(dependency)

    def lock(self):
        """Hold the completion's row until the transaction ends, so answers
        sent at the same time are judged one after another: each is checked
        against what the other saved. Call it inside ``transaction.atomic``
        before validating the answers."""
        list(
            ChecklistCompletion.objects.select_for_update()
            .filter(pk=self.pk)
            .values_list("pk", flat=True)
        )

    def note_saved(self, question, answer_data):
        """Remember whether ``question``, which may start from an earlier
        step's answer or the user's profile, was saved blank: with no answer
        kept, it would be filled in again each time the form is read."""
        if question.prefill_from_id is None and not question.autofill_source:
            return
        if answer_data is None:
            self.left_blank.add(question.pk)
        else:
            self.left_blank.remove(question.pk)

    def get_latest_answers(self, user=None) -> dict[int, "Answer"]:
        """Map question id to the answer that stands for it: its latest row.

        Answers are per-user rows, so a question answered by several users has
        several. Pass ``user`` to consider only that user's own answers.
        """
        answers = self.answers.select_related("question", "user")
        if user is not None:
            answers = answers.filter(user=user)
        return utils.latest_answers_by_question(answers)

    def get_completion_status(self, questions=None) -> tuple[bool, bool]:
        """``(is_completed, requires_review)`` from the latest answer per question."""
        latest_answers = self.get_latest_answers()
        progress = self.get_progress(latest_answers, questions)
        # A superseded answer, or one to a question no longer shown, no longer
        # triggers review
        requires_review = any(
            answer.requires_review
            for question_id, answer in latest_answers.items()
            if question_id in progress.visible_question_ids
        )
        return not progress.unanswered_required_question_ids, requires_review

    def update_completion_status(self):
        """Update completion and review status from the latest answer per question."""
        self.is_completed, self.requires_review = self.get_completion_status()
        self.save()

    def get_progress(self, answers=None, questions=None) -> CompletionProgress:
        """Progress of the completion; see ``Checklist.get_progress``.

        ``answers`` defaults to the latest answer per question.
        """
        if answers is None:
            answers = self.get_latest_answers() if self.pk else {}
        return self.checklist.get_progress(
            answers, questions, self.outside_condition_met
        )

    def get_unanswered_required_question_ids(self, answers=None, questions=None):
        """Ids of the required questions shown to the user that have no answer."""
        return self.get_progress(answers, questions).unanswered_required_question_ids

    def get_completion_percentage(self, answers=None, questions=None):
        """Percentage of the questions shown to the user that have an answer."""
        return self.get_progress(answers, questions).percentage

    def _latest_review_answers(self):
        latest_answers = self.get_latest_answers()
        visible_ids = self.get_progress(latest_answers).visible_question_ids
        return sorted(
            (
                answer
                for question_id, answer in latest_answers.items()
                if answer.requires_review and question_id in visible_ids
            ),
            key=lambda answer: (answer.question.order, answer.question_id),
        )

    def get_review_trigger_summary(self):
        """Get summary of the latest answers that triggered review."""
        return [
            {
                "question": answer.question.description,
                "answer": answer.answer_data,
                "trigger_value": answer.question.review_answer_value,
                "operator": answer.question.operator,
            }
            for answer in self._latest_review_answers()
        ]

    def get_unanswered_required_questions(self):
        """Required questions shown to the user that haven't been answered yet."""
        return self.checklist.questions.filter(
            id__in=self.get_unanswered_required_question_ids()
        )

    def pdf_page_limit_errors(self, answers=None) -> list[str]:
        """Why the PDFs stored in the answers cannot be submitted: one
        message per file over its question's current ``max_pdf_pages``,
        naming the question, the file and its pages.

        The limit is checked when a file is uploaded; one uploaded before it
        was set or lowered is caught here. Only the questions shown for the
        answers count, and only files stored as PDF: others are not paged.
        Each file is loaded from storage on its own, one at a time, and
        counted once. A PDF that cannot be read is refused as its upload
        would be.
        ``answers`` defaults to the latest answer per question.
        """
        if answers is None:
            answers = self.get_latest_answers()
        limited = [
            answer
            for answer in answers.values()
            if answer.question.max_pdf_pages
            and answer.question.question_type
            in (enums.QuestionTypes.FILE, enums.QuestionTypes.MULTIPLE_FILES)
        ]
        if not limited:
            return []
        shown = self.get_progress(answers).visible_question_ids
        files = {}
        for answer in sorted(
            limited, key=lambda answer: (answer.question.order, answer.question_id)
        ):
            if answer.question_id not in shown:
                continue
            data = answer.answer_data
            for entry in data if isinstance(data, list) else [data]:
                if not isinstance(entry, dict):
                    continue
                file_id = utils.uuid_hex_or_none(entry.get("stored_file_id"))
                if file_id is not None:
                    files.setdefault(
                        (answer.question_id, file_id),
                        (answer.question, str(entry.get("name") or "")),
                    )
        if not files:
            return []
        pdf_ids = {
            file_uuid.hex
            for file_uuid in media_models.File.objects.filter(
                uuid__in={file_id for _question_id, file_id in files},
                mime_type=PDF_MIME_TYPE,
            ).values_list("uuid", flat=True)
        }
        errors = []
        for (_question_id, file_id), (question, name) in files.items():
            if file_id not in pdf_ids:
                continue
            content = stored_file_content(uuid=file_id)
            if content is None:
                continue
            try:
                pages = count_pdf_pages(content, name)
            except ValueError as error:
                reason = str(error)
            else:
                # Only questions that set the limit are looked at.
                if pages <= cast("int", question.max_pdf_pages):
                    continue
                reason = pdf_page_limit_message(name, pages, question.max_pdf_pages)
            errors.append(
                _("“%(question)s”: %(reason)s")
                % {"question": question.description, "reason": reason}
            )
        return errors

    def answer_limit_errors(self, answers=None) -> list[str]:
        """Why the stored texts and numbers cannot be submitted: one message
        per answer outside its question's current length, or not a whole
        number where only those are taken, naming the question.

        An answer is checked when it is saved; one saved before its limit was
        set or changed is caught here, whether or not its question is
        required. Only what the answers show counts, and so do the cells of
        repeating groups. ``answers`` defaults to the latest answer per
        question.
        """
        limited = models.Q(min_length__isnull=False) | models.Q(
            max_length__isnull=False
        )
        if not self.checklist.questions.filter(
            limited | models.Q(integer_only=True)
        ).exists():
            return []
        if answers is None:
            answers = self.get_latest_answers()
        questions = list(self.checklist.get_visibility_questions())
        shown = utils.visible_question_ids(
            questions, answers, self.outside_condition_met
        )
        checked = (*TEXT_LENGTH_TYPES, enums.QuestionTypes.NUMBER)
        errors = []
        for question in questions:
            if question.id not in shown or question.id not in answers:
                continue
            data = answers[question.id].answer_data
            if question.is_repeating_group:
                hidden = question.hidden_cells(
                    answers, questions, self.outside_condition_met
                )
                for number, row in enumerate(
                    question.iter_group_rows(data, hidden), start=1
                ):
                    for child, value in row:
                        if child.question_type not in checked:
                            continue
                        error = child.answer_limit_error(value)
                        if error:
                            errors.append(
                                _(
                                    "“%(group)s”, row %(row)s, “%(question)s”: %(reason)s"
                                )
                                % {
                                    "group": question.description,
                                    "row": number,
                                    "question": child.description,
                                    "reason": error,
                                }
                            )
            elif question.question_type in checked:
                error = question.answer_limit_error(data)
                if error:
                    errors.append(
                        _("“%(question)s”: %(reason)s")
                        % {"question": question.description, "reason": error}
                    )
        return errors


class QuestionLeftBlank(models.Model):
    """A question saved without an answer (``ChecklistCompletion.left_blank``)."""

    # Explicit, so that a database migrated to it and one built from the
    # models agree on the key's type.
    id = models.BigAutoField(primary_key=True)
    completion = models.ForeignKey(
        ChecklistCompletion, on_delete=models.CASCADE, related_name="+"
    )
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["completion", "question"],
                name="checklist_question_left_blank_unique",
            )
        ]


class Answer(core_models.UuidMixin, TimeStampedModel):
    """Checklist answers linked to completion objects."""

    user = models.ForeignKey(to=core_models.User, on_delete=models.CASCADE)
    question = models.ForeignKey(to=Question, on_delete=models.CASCADE)
    answer_data = models.JSONField(
        default=list,
        help_text=_("Flexible answer storage for different question types"),
    )

    completion = models.ForeignKey(
        ChecklistCompletion,
        on_delete=models.CASCADE,
        null=True,  # this should never happen, completion is expected to be created by specific app
        related_name="answers",
        help_text=_("Checklist completion this answer belongs to"),
    )

    # Review tracking
    requires_review = models.BooleanField(
        default=False,
        editable=False,
        help_text=_("Internal flag - this answer requires additional review"),
    )
    reviewed_by = models.ForeignKey(
        to=core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_answers",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(
        blank=True, help_text=_("Internal notes from reviewer")
    )

    class Meta:
        unique_together = ["completion", "question", "user"]
        indexes = [
            # Media downloads resolve a stored file back to its answer with a
            # jsonb containment query on answer_data.
            GinIndex(fields=["answer_data"], name="checklist_answer_data_gin"),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.question.description[:30]}..."

    def save(self, *args, **kwargs):
        """Auto-check if review is required and process file content when saving"""
        # Process file content on both create and update.
        # process_file_answer is idempotent: already-processed files (with stored_file_id)
        # are skipped, so re-saving a processed answer is safe.
        if self.question.question_type in [
            enums.QuestionTypes.FILE,
            enums.QuestionTypes.MULTIPLE_FILES,
        ]:
            self.answer_data = self.question.process_file_answer(self.answer_data)

        # Re-evaluated on every save: an edited answer may start or stop triggering review.
        self.requires_review = self.question.should_trigger_review(self.answer_data)
        # update_or_create() saves only its ``defaults`` fields; persist the flag with them.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "answer_data" in update_fields:
            kwargs["update_fields"] = {*update_fields, "requires_review"}

        super().save(*args, **kwargs)

        # Update completion status (only if completion is set)
        if self.completion:
            self.completion.update_completion_status()


class UploadedAnswerFile(TimeStampedModel):
    """A file uploaded for a file question of a completion, apart from the
    answers: an answer sent by the same user to the same question may then
    name it by its ``stored_file_id``.

    Of the files a user uploaded to a question that no answer names yet,
    only as many as one answer may hold are kept, the newest. The file of an
    earlier one is deleted, and its record stays, ``discarded_at`` set, so
    that an answer naming it is told why it is refused.

    A record is deleted once it is ``UPLOADED_ANSWER_FILE_RETENTION`` old,
    and its file with it unless an answer names the file. The links are kept
    loose, so a record outlives its completion, question or user, and its
    file is still found and deleted.
    """

    completion = models.ForeignKey(
        ChecklistCompletion,
        on_delete=models.SET_NULL,
        null=True,
        related_name="uploaded_files",
    )
    question = models.ForeignKey(
        Question, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    user = models.ForeignKey(
        core_models.User, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    file = models.OneToOneField(
        media_models.File, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    stored_file_id = models.UUIDField(
        db_index=True,
        help_text=_("The UUID of the stored file, kept once the file is deleted."),
    )
    name = models.CharField(
        max_length=255, help_text=_("The file's name as it was uploaded.")
    )
    discarded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When the file was deleted for newer uploads to the question, "
            "beyond the number of files one answer to it may hold."
        ),
    )

    def __str__(self):
        return self.name

    @staticmethod
    def limit_for(question) -> int | None:
        """How many files one answer to ``question`` may hold; None if any."""
        if question.question_type == enums.QuestionTypes.FILE:
            return 1
        return question.max_files_count or None

    @classmethod
    def store(cls, completion, question, user, name, content, mime_type):
        """Store a file checked against ``question`` for ``user`` to name in
        an answer to it. Return the entry the answer names it by, with the
        earlier uploads discarded to keep within the question's limit.

        Call it inside a transaction. A client that uploads again after a
        failed save leaves the earlier files behind: they are discarded.
        """
        completion.lock()
        # The stored name has a prefix and a UUID before it.
        file_obj = question._create_file(name[-200:], content, mime_type)
        cls.objects.create(
            completion=completion,
            question=question,
            user=user,
            file=file_obj,
            stored_file_id=file_obj.uuid,
            name=name,
        )
        limit = cls.limit_for(question)
        return {
            "name": name,
            "size": file_obj.size,
            "mime_type": mime_type,
            "stored_file_id": str(file_obj.uuid),
            "limit": limit,
            "discarded": cls._discard_unnamed_beyond(limit, completion, question, user),
        }

    @classmethod
    def _discard_unnamed_beyond(cls, limit, completion, question, user):
        """Discard the user's uploads to the question that no answer names,
        beyond the newest ``limit``, and return them as ``{stored_file_id,
        name}``."""
        if not limit:
            return []
        named = set()
        for data in completion.answers.filter(question=question).values_list(
            "answer_data", flat=True
        ):
            entries = data if isinstance(data, list) else [data]
            named |= {
                utils.uuid_hex_or_none(entry.get("stored_file_id"))
                for entry in entries
                if isinstance(entry, dict)
            }
        unnamed = [
            (record_id, file_id, file_uuid, name)
            for record_id, file_id, file_uuid, name in cls.objects.filter(
                completion=completion,
                question=question,
                user=user,
                discarded_at__isnull=True,
            )
            .order_by("-created", "-id")
            .values_list("id", "file_id", "stored_file_id", "name")
            if file_uuid.hex not in named
        ][limit:]
        if not unnamed:
            return []
        cls.objects.filter(pk__in=[record[0] for record in unnamed]).update(
            file=None, discarded_at=timezone.now()
        )
        delete_files([record[1] for record in unnamed if record[1]])
        return [
            {"stored_file_id": file_uuid.hex, "name": name}
            for _record_id, _file_id, file_uuid, name in unnamed
        ]


def delete_files(file_ids):
    """Delete media files by id without reading their content."""
    if file_ids:
        media_models.File.objects.filter(pk__in=file_ids).only("pk").delete()


# How long an uploaded file waits for an answer to name it.
UPLOADED_ANSWER_FILE_RETENTION = datetime.timedelta(days=7)
