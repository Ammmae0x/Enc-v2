"""Typed, sanitized source-access failure marker for download boundaries."""

REPORTED_SOURCE_ACCESS_CATEGORIES = frozenset(
    {"cookie_required", "auth_required", "geo_blocked", "js_wall"}
)


class ReportedSourceAccessFailure(RuntimeError):
    """A public worker source-access denial already logged with a fixed category."""
