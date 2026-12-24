"""The evaluation tracks of a call: the paths its proposals can take.

A decision step early in the evaluation -- the office's administrative check,
say -- may assign each proposal a track (``CallWorkflowStep.evaluation_tracks``).
Later steps run on some of the tracks only, through a run condition naming the
step and the tracks: ``{"step": <step key>, "tracks": [<track key>, ...]}``.

The tracks are the step's own setting, so they are copied, exported and
compared with it. A proposal keeps the key of its track
(``Proposal.evaluation_track``), set when the step is completed; without a
pick it is the step's default track. The applicant is not told which track
their proposal takes.
"""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.text import slugify

from waldur_mastermind.proposal.enums import WorkflowStepInstanceStatuses

MAX_TRACKS = 20
MAX_KEY_LENGTH = 64
MAX_NAME_LENGTH = 255

# How the step assigning a proposal's track may have ended with it given one.
ENDED_STATUSES = (
    WorkflowStepInstanceStatuses.COMPLETED,
    WorkflowStepInstanceStatuses.EXPIRED,
)

_FIELDS = {"key", "name", "is_default"}


def _invalid(message):
    return DjangoValidationError({"evaluation_tracks": message})


def _clean_track(track, position):
    if not isinstance(track, dict) or not set(track) <= _FIELDS:
        raise _invalid('An evaluation track is {"key", "name", "is_default"}.')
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
    is_default = track.get("is_default", False)
    if not isinstance(is_default, bool):
        raise _invalid("is_default is true or false.")
    return {"key": key, "name": name, "is_default": is_default}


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


def choose(tracks, track="", current="") -> str:
    """The one of ``tracks``, a step's, that completing it gives a proposal:
    ``track``, else the ``current`` one it already has, else the default;
    empty on a step that assigns none. ``ValueError`` for a track the step
    does not have."""
    known = names(tracks)
    if not track:
        return current if current in known else default_key(tracks)
    if not known:
        raise ValueError("The step assigns no evaluation track.")
    if track not in known:
        raise ValueError(
            f"'{track}' is not an evaluation track of the call; use one of "
            f"{', '.join(known)}."
        )
    return track
