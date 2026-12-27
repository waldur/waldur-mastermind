"""The evaluation tracks of a call: the paths its proposals can take.

A decision step early in the evaluation -- the office's administrative check,
say -- may assign each proposal a track (``CallWorkflowStep.evaluation_tracks``).
Later steps run on some of the tracks only, through a run condition naming the
step and the tracks: ``{"step": <step key>, "tracks": [<track key>, ...]}``.

The tracks are the step's own setting, so they are copied, exported and
compared with it. A proposal keeps the key of its track
(``Proposal.evaluation_track``), set when the step is completed; without a
pick it is the step's default track -- or, once the call's managers confirmed
that it resubmits an earlier proposal, the track marked for resubmissions. The
applicant is not told which track their proposal takes.

A track may have a priority, 1 before 2: in the round's ranking and in the
allocation in submission order, its proposals come before those of tracks with
a higher number or none (``proposal_tracks``).
"""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.text import slugify

from waldur_mastermind.proposal.enums import WorkflowStepInstanceStatuses

MAX_TRACKS = 20
MAX_KEY_LENGTH = 64
MAX_NAME_LENGTH = 255
MAX_PRIORITY = 1000

# How the step assigning a proposal's track may have ended with it given one.
ENDED_STATUSES = (
    WorkflowStepInstanceStatuses.COMPLETED,
    WorkflowStepInstanceStatuses.EXPIRED,
)

_FIELDS = {"key", "name", "is_default", "for_resubmissions", "priority"}


def _invalid(message):
    return DjangoValidationError({"evaluation_tracks": message})


def _clean_track(track, position):
    if not isinstance(track, dict) or not set(track) <= _FIELDS:
        raise _invalid(
            'An evaluation track is {"key", "name", "is_default", '
            '"for_resubmissions", "priority"}.'
        )
    name = track.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _invalid(f"Track {position} needs a name.")
    name = name.strip()
    if len(name) > MAX_NAME_LENGTH:
        raise _invalid(f"A track's name takes at most {MAX_NAME_LENGTH} characters.")
    if any(ord(character) < 32 for character in name):
        raise _invalid(f"The name of track {position} has control characters.")
    # A name in another script gives no key of its own.
    key = (
        track.get("key")
        or slugify(name).replace("-", "_")[:MAX_KEY_LENGTH].strip("_")
        or f"track_{position}"
    )
    if not isinstance(key, str) or len(key) > MAX_KEY_LENGTH or slugify(key) != key:
        raise _invalid(
            f"The key of track '{name}' is made of lowercase letters, digits, "
            f"hyphens and underscores, at most {MAX_KEY_LENGTH} of them."
        )
    marks = {}
    for mark in ("is_default", "for_resubmissions"):
        marks[mark] = track.get(mark, False)
        if not isinstance(marks[mark], bool):
            raise _invalid(f"{mark} is true or false.")
    cleaned = {"key": key, "name": name, **marks}
    priority = track.get("priority")
    if priority is not None:
        # True is an int to Python.
        if (
            isinstance(priority, bool)
            or not isinstance(priority, int)
            or not 1 <= priority <= MAX_PRIORITY
        ):
            raise _invalid(
                f"The priority of track '{name}' is a whole number from 1 to "
                f"{MAX_PRIORITY}."
            )
        cleaned["priority"] = priority
    return cleaned


def clean(value) -> list:
    """The tracks as stored: each with a key, a name and whether it is the
    default. The first is the default when none is marked."""
    if value in (None, []):
        return []
    if not isinstance(value, list):
        raise _invalid("The evaluation tracks are a list.")
    if len(value) > MAX_TRACKS:
        raise _invalid(f"A step assigns at most {MAX_TRACKS} evaluation tracks.")
    tracks = [_clean_track(track, i) for i, track in enumerate(value, 1)]
    for field in ("key", "name"):
        values = [track[field].casefold() for track in tracks]
        repeated = next((v for v in values if values.count(v) > 1), None)
        if repeated is not None:
            raise _invalid(f"Two evaluation tracks have the {field} '{repeated}'.")
    defaults = sum(track["is_default"] for track in tracks)
    if defaults > 1:
        raise _invalid("Only one evaluation track is the default.")
    if sum(track["for_resubmissions"] for track in tracks) > 1:
        raise _invalid("Only one evaluation track is for resubmissions.")
    if not defaults:
        tracks[0]["is_default"] = True
    return tracks


def names(tracks) -> dict:
    """The name of each track by its key. Reads tracks not validated yet,
    of a document being imported."""
    if not isinstance(tracks, list):
        return {}
    return {
        track["key"]: track.get("name") or track["key"]
        for track in tracks
        if isinstance(track, dict) and isinstance(track.get("key"), str)
    }


def priorities(tracks) -> dict:
    """The priority of each track that has one, by its key."""
    return {
        track["key"]: track["priority"]
        for track in tracks or []
        if track.get("priority") is not None
    }


def priorities_differ(tracks) -> bool:
    """Whether the priorities put the proposals of some of ``tracks`` before
    those of others."""
    return len({track.get("priority") for track in tracks or []}) > 1


def default_key(tracks) -> str:
    """The track of a proposal nobody picked one for; empty without tracks."""
    for track in tracks or []:
        if track.get("is_default"):
            return track["key"]
    return tracks[0]["key"] if tracks else ""


def track_of(proposal, tracks) -> str:
    """The track ``proposal`` takes among ``tracks``: the one it was given,
    else the default."""
    return proposal.evaluation_track or default_key(tracks)


def suggested_key(tracks, current="", resubmits=False) -> str:
    """The track of a proposal nobody picked one for: ``current``, the one it
    has, else the one for resubmissions when it ``resubmits`` a proposal with
    a report to start from (``resubmissions.has_earlier_report``), else the
    default."""
    if current and current in names(tracks):
        return current
    if resubmits:
        for track in tracks or []:
            if track.get("for_resubmissions"):
                return track["key"]
    return default_key(tracks)


def choose(tracks, track="") -> str:
    """The one of ``tracks``, a step's, that picking ``track`` gives: the
    default when empty; empty on a step that assigns none. ``ValueError`` for
    a track the step does not have."""
    known = names(tracks)
    if not track:
        return default_key(tracks)
    if not known:
        raise ValueError("The step assigns no evaluation track.")
    if track not in known:
        raise ValueError(
            f"'{track}' is not an evaluation track of the call; use one of "
            f"{', '.join(known)}."
        )
    return track
