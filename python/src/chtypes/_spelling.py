"""The refusal of what a caller asked for, which the public errors and the fetch
layer share."""

from __future__ import annotations

__all__ = ["SpellingError"]


class SpellingError(ValueError):
    """What the caller asked for is no name this package sends or opens
    (docs/guides/fetch-v1.md §3, "Checked names"): a version or a tag, a platform, or
    the digest of a signed fetch. A usage error with no shared code, raised before any
    request and before a file is touched. An open through a `Registry` raises it as the
    `UsageError` whose `__cause__` it is."""
