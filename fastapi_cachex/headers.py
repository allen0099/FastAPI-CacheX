"""Response header helpers for ``@cache``."""

from starlette.datastructures import MutableHeaders


def add_vary(headers: MutableHeaders, names: list[str]) -> None:
    """Add header names to ``Vary``, keeping the values already there.

    All go on one line, as a middleware may add to it after us: before 1.9,
    Starlette's ``add_vary_header`` rewrites the first line and drops the
    others. Names the response already varies on (compared case-insensitively)
    are skipped, as is everything when it already varies on ``*``.

    Args:
        headers: Mutable response headers to write to
        names: Request header names the response depends on
    """
    lines = headers.getlist("vary")
    present = [value.strip() for line in lines for value in line.split(",")]
    if "*" in present:
        return
    merged: dict[str, str] = {}
    for name in filter(None, [*present, *names]):
        merged.setdefault(name.lower(), name)
    if merged:
        headers["Vary"] = ", ".join(merged.values())
