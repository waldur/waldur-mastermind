"""Previewing an order: running the checks placing it runs, without placing it.

A ``Preview`` is handed to the checks explicitly, as a parameter, by whoever
previews (``orders.services.preview_new_order``, or ``draft_order`` given
one). A check that would call the provider's backend leaves itself out and is
named in it (``BaseOrderProcessor.skip_in_preview``), since a preview is free
to repeat and must not cost the provider's cloud a live call each time; a check
that records something on its way, such as the user's consent to an offering's
terms of service, records nothing. The order placed for real runs them all.
"""

import dataclasses


@dataclasses.dataclass
class Preview:
    """An order checked without being placed, and the checks it left out, in
    words."""

    skipped_checks: list[str] = dataclasses.field(default_factory=list)

    def skip(self, check: str) -> bool:
        """Leave ``check`` out of the preview, naming it. Returns True, so that
        a check can ``return`` on it."""
        self.skipped_checks.append(check)
        return True
