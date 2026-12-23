from django.db import models
from django.utils.translation import gettext_lazy as _


class ChecklistTypes(models.TextChoices):
    PROJECT_COMPLIANCE = "project_compliance", _("Project compliance")
    PROPOSAL_COMPLIANCE = "proposal_compliance", _("Proposal compliance")
    OFFERING_COMPLIANCE = "offering_compliance", _("Offering compliance")
    PROJECT_METADATA = "project_metadata", _("Project metadata")
    ONBOARDING_CUSTOMER_DATA = "onboarding_customer", _("Onboarding customer data")
    ONBOARDING_INTENT_DATA = "onboarding_intent", _("Onboarding intent/purpose data")
    WORKFLOW_STEP = "workflow_step", _("Workflow step evaluation")
    FEEDBACK = "feedback", _("Feedback survey")
    RESOURCE_REQUEST = "resource_request", _("Resource request")


# The forms of a call, the only ones that show layout elements.
CALL_FORM_TYPES = frozenset(
    {
        ChecklistTypes.PROPOSAL_COMPLIANCE,
        ChecklistTypes.WORKFLOW_STEP,
        ChecklistTypes.RESOURCE_REQUEST,
    }
)


class QuestionTypes(models.TextChoices):
    BOOLEAN = "boolean", _("Yes/No/N/A")
    SINGLE_SELECT = "single_select", _("Single selection")
    MULTI_SELECT = "multi_select", _("Multiple selection")
    TEXT_INPUT = "text_input", _("Text input")
    TEXT_AREA = "text_area", _("Text area")
    NUMBER = "number", _("Number input")
    DATE = "date", _("Date input")
    FILE = "file", _("File input")
    MULTIPLE_FILES = "multiple_files", _("Multiple files input")
    PHONE_NUMBER = "phone_number", _("Phone number")
    YEAR = "year", _("Year")
    EMAIL = "email", _("Email address")
    URL = "url", _("URL")
    COUNTRY = "country", _("Country")
    RATING = "rating", _("Rating")
    DATETIME = "datetime", _("Date and time")
    LIKERT = "likert", _("Likert scale")
    RICH_TEXT = "rich_text", _("Rich text")
    REPEATING_GROUP = "repeating_group", _("Repeating group")
    TITLE = "title", _("Title")
    INSTRUCTIONS = "instructions", _("Instructions")
    SECTION = "section", _("Section")
    # A statement to tick: only a ticked box answers it.
    CONFIRMATION = "confirmation", _("Confirmation")


# Shown in the form but never answered: their text is the description.
# They are never required or counted, and no condition depends on them.
DISPLAY_ONLY_TYPES = frozenset(
    {
        QuestionTypes.TITLE,
        QuestionTypes.INSTRUCTIONS,
        QuestionTypes.SECTION,
    }
)

# The types a question inside a repeating group may take: a plain value per
# row. Files would need storing and access checks per cell, and ratings and
# Likert answers are read as scores at the top level only.
REPEATING_GROUP_CHILD_TYPES = frozenset(
    {
        QuestionTypes.BOOLEAN,
        QuestionTypes.SINGLE_SELECT,
        QuestionTypes.MULTI_SELECT,
        QuestionTypes.TEXT_INPUT,
        QuestionTypes.TEXT_AREA,
        QuestionTypes.NUMBER,
        QuestionTypes.DATE,
        QuestionTypes.PHONE_NUMBER,
        QuestionTypes.YEAR,
        QuestionTypes.EMAIL,
        QuestionTypes.URL,
        QuestionTypes.COUNTRY,
        QuestionTypes.DATETIME,
        QuestionTypes.RICH_TEXT,
        QuestionTypes.CONFIRMATION,
    }
)


class LikertScaleLengths(models.IntegerChoices):
    THREE = 3, _("3 point")
    FIVE = 5, _("5 point")
    SEVEN = 7, _("7 point")


class RichTextToolbarLevels(models.TextChoices):
    MINIMAL = "minimal", _("Minimal")
    STANDARD = "standard", _("Standard")
    EXTENDED = "extended", _("Extended")


class ConditionOperators(models.TextChoices):
    """How a condition compares an answer with its value."""

    EQUALS = "equals", _("Equals")
    NOT_EQUALS = "not_equals", _("Not equals")
    CONTAINS = "contains", _("Contains")
    IN = "in", _("In list")
    NOT_IN = "not_in", _("Not in list")
    NOT_EMPTY = "not_empty", _("Has any answer")


class DependencyLogicOperators(models.TextChoices):
    AND = "and", _("All conditions must be true (AND)")
    OR = "or", _("At least one condition must be true (OR)")


class AutofillSources(models.TextChoices):
    """Where a question's suggested answer comes from: a field of the user
    filling in the form."""

    FULL_NAME = "full_name", _("Full name")
    FIRST_NAME = "first_name", _("First name")
    LAST_NAME = "last_name", _("Last name")
    EMAIL = "email", _("Email")
    PHONE_NUMBER = "phone_number", _("Phone number")
    ORGANIZATION = "organization", _("Organization")
    JOB_TITLE = "job_title", _("Job title")
    # Kept on the user's reviewer profile, by the app that owns it.
    ORCID = "orcid", _("ORCID")


AUTOFILL_USER_FIELDS = frozenset(
    {
        AutofillSources.FULL_NAME,
        AutofillSources.FIRST_NAME,
        AutofillSources.LAST_NAME,
        AutofillSources.EMAIL,
        AutofillSources.PHONE_NUMBER,
        AutofillSources.ORGANIZATION,
        AutofillSources.JOB_TITLE,
    }
)

# The question types whose answer is a single line of text.
AUTOFILL_QUESTION_TYPES = frozenset(
    {
        QuestionTypes.TEXT_INPUT,
        QuestionTypes.TEXT_AREA,
        QuestionTypes.EMAIL,
        QuestionTypes.PHONE_NUMBER,
    }
)


# Question types that may start from the answer an earlier step gave. A file
# belongs to the form it was uploaded to, and a repeating group's rows name
# the questions of their own form.
PREFILL_QUESTION_TYPES = frozenset(
    {
        QuestionTypes.BOOLEAN,
        QuestionTypes.SINGLE_SELECT,
        QuestionTypes.MULTI_SELECT,
        QuestionTypes.TEXT_INPUT,
        QuestionTypes.TEXT_AREA,
        QuestionTypes.RICH_TEXT,
        QuestionTypes.NUMBER,
        QuestionTypes.RATING,
        QuestionTypes.LIKERT,
        QuestionTypes.YEAR,
        QuestionTypes.DATE,
        QuestionTypes.URL,
        QuestionTypes.EMAIL,
    }
)
# These hold the same numbers, so one starts from the other.
PREFILL_NUMBER_TYPES = frozenset({QuestionTypes.NUMBER, QuestionTypes.RATING})
