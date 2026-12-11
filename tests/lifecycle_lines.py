"""The engine's lifecycle lines on standard error, by their exact prefixes (DL-602), and a
filter that takes them out of a stream a test compares whole."""

from __future__ import annotations

#: the start of each lifecycle line, as the engine writes it (DL-602)
LIFECYCLE_PREFIXES = (
    "dsl41: engine starting: ",
    "dsl41: run root converted from state ",
    "dsl41: engine running: ",
    "dsl41: catalog revision ",
    "dsl41: stop requested: ",
    "dsl41: archive ",
)


def without_lifecycle(text: str) -> str:
    """`text` with each lifecycle line taken out, every other line kept as it is."""
    return "".join(
        line for line in text.splitlines(keepends=True) if not line.startswith(LIFECYCLE_PREFIXES)
    )
