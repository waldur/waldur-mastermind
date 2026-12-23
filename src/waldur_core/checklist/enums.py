from django.utils.translation import gettext_lazy as _


class ChecklistTypes:
    PROJECT_COMPLIANCE = "project_compliance"
    PROPOSAL_COMPLIANCE = "proposal_compliance"
    OFFERING_COMPLIANCE = "offering_compliance"
    PROJECT_METADATA = "project_metadata"
    ONBOARDING_CUSTOMER_DATA = "onboarding_customer"
    ONBOARDING_INTENT_DATA = "onboarding_intent"
    WORKFLOW_STEP = "workflow_step"
    FEEDBACK = "feedback"
    RESOURCE_REQUEST = "resource_request"

    CHOICES = [
        (PROJECT_COMPLIANCE, _("Project compliance")),
        (PROPOSAL_COMPLIANCE, _("Proposal compliance")),
        (OFFERING_COMPLIANCE, _("Offering compliance")),
        (PROJECT_METADATA, _("Project metadata")),
        (ONBOARDING_CUSTOMER_DATA, _("Onboarding customer data")),
        (ONBOARDING_INTENT_DATA, _("Onboarding intent/purpose data")),
        (WORKFLOW_STEP, _("Workflow step evaluation")),
        (FEEDBACK, _("Feedback survey")),
        (RESOURCE_REQUEST, _("Resource request")),
    ]

    # The forms of a call, the only ones that show layout elements.
    CALL_FORM_TYPES = (PROPOSAL_COMPLIANCE, WORKFLOW_STEP, RESOURCE_REQUEST)


class QuestionTypes:
    BOOLEAN = "boolean"
    SINGLE_SELECT = "single_select"
    MULTI_SELECT = "multi_select"
    TEXT_INPUT = "text_input"
    TEXT_AREA = "text_area"
    NUMBER = "number"
    DATE = "date"
    FILE = "file"
    MULTIPLE_FILES = "multiple_files"
    PHONE_NUMBER = "phone_number"
    YEAR = "year"
    EMAIL = "email"
    URL = "url"
    COUNTRY = "country"
    RATING = "rating"
    DATETIME = "datetime"
    LIKERT = "likert"
    RICH_TEXT = "rich_text"
    REPEATING_GROUP = "repeating_group"
    TITLE = "title"
    INSTRUCTIONS = "instructions"
    SECTION = "section"
    # A statement to tick: only a ticked box answers it.
    CONFIRMATION = "confirmation"

    CHOICES = [
        (BOOLEAN, _("Yes/No/N/A")),
        (SINGLE_SELECT, _("Single selection")),
        (MULTI_SELECT, _("Multiple selection")),
        (TEXT_INPUT, _("Text input")),
        (TEXT_AREA, _("Text area")),
        (NUMBER, _("Number input")),
        (DATE, _("Date input")),
        (FILE, _("File input")),
        (MULTIPLE_FILES, _("Multiple files input")),
        (PHONE_NUMBER, _("Phone number")),
        (YEAR, _("Year")),
        (EMAIL, _("Email address")),
        (URL, _("URL")),
        (COUNTRY, _("Country")),
        (RATING, _("Rating")),
        (DATETIME, _("Date and time")),
        (LIKERT, _("Likert scale")),
        (RICH_TEXT, _("Rich text")),
        (REPEATING_GROUP, _("Repeating group")),
        (TITLE, _("Title")),
        (INSTRUCTIONS, _("Instructions")),
        (SECTION, _("Section")),
        (CONFIRMATION, _("Confirmation")),
    ]

    # Shown in the form but never answered: their text is the description.
    # They are never required or counted, and no condition depends on them.
    DISPLAY_ONLY_TYPES = (TITLE, INSTRUCTIONS, SECTION)

    # The types a question inside a repeating group may take: a plain value per
    # row. Files would need storing and access checks per cell, and ratings and
    # Likert answers are read as scores at the top level only.
    REPEATING_GROUP_CHILD_TYPES = (
        BOOLEAN,
        SINGLE_SELECT,
        MULTI_SELECT,
        TEXT_INPUT,
        TEXT_AREA,
        NUMBER,
        DATE,
        PHONE_NUMBER,
        YEAR,
        EMAIL,
        URL,
        COUNTRY,
        DATETIME,
        RICH_TEXT,
        CONFIRMATION,
    )


class LikertScaleLengths:
    THREE = 3
    FIVE = 5
    SEVEN = 7

    CHOICES = [
        (THREE, _("3 point")),
        (FIVE, _("5 point")),
        (SEVEN, _("7 point")),
    ]


class RichTextToolbarLevels:
    MINIMAL = "minimal"
    STANDARD = "standard"
    EXTENDED = "extended"

    CHOICES = [
        (MINIMAL, _("Minimal")),
        (STANDARD, _("Standard")),
        (EXTENDED, _("Extended")),
    ]


OPERATORS = [
    ("equals", _("Equals")),
    ("not_equals", _("Not equals")),
    ("contains", _("Contains")),
    ("in", _("In list")),
    ("not_in", _("Not in list")),
    ("not_empty", _("Has any answer")),
]


class DependencyLogicOperators:
    AND = "and"
    OR = "or"

    CHOICES = [
        (AND, _("All conditions must be true (AND)")),
        (OR, _("At least one condition must be true (OR)")),
    ]


class AutofillSources:
    """Where a question's suggested answer comes from: a field of the user
    filling in the form."""

    FULL_NAME = "full_name"
    FIRST_NAME = "first_name"
    LAST_NAME = "last_name"
    EMAIL = "email"
    PHONE_NUMBER = "phone_number"
    ORGANIZATION = "organization"
    JOB_TITLE = "job_title"
    # Kept on the user's reviewer profile, by the app that owns it.
    ORCID = "orcid"

    CHOICES = [
        (FULL_NAME, _("Full name")),
        (FIRST_NAME, _("First name")),
        (LAST_NAME, _("Last name")),
        (EMAIL, _("Email")),
        (PHONE_NUMBER, _("Phone number")),
        (ORGANIZATION, _("Organization")),
        (JOB_TITLE, _("Job title")),
        (ORCID, _("ORCID")),
    ]

    USER_FIELDS = (
        FULL_NAME,
        FIRST_NAME,
        LAST_NAME,
        EMAIL,
        PHONE_NUMBER,
        ORGANIZATION,
        JOB_TITLE,
    )

    # The question types whose answer is a single line of text.
    QUESTION_TYPES = (
        QuestionTypes.TEXT_INPUT,
        QuestionTypes.TEXT_AREA,
        QuestionTypes.EMAIL,
        QuestionTypes.PHONE_NUMBER,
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
