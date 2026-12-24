"""How this package prints text for people: the command line's output, and the
lines an open writes on standard error itself."""

from __future__ import annotations

import re

__all__ = ["one_line", "printed"]

# A control character other than a line feed and a tab, and a surrogate, which is
# how a str holds a byte that is not text.
_ESCAPED = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")

# Every control character, and the two other line separators.
_LINE_ESCAPED = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def printed(text: str) -> str:
    """`text` with a control character as `\\u{...}` and a byte that is not valid
    UTF-8 as `\\xNN`, so that a name or a message from outside cannot drive a
    terminal. A line feed, a tab and a backslash stay as they are."""
    return _ESCAPED.sub(_escape, text)


def one_line(path: object) -> str:
    """A path where a script reads it, always on one line: every control
    character, the line feed and the tab too, U+2028 and U+2029 as `\\u{...}`.
    Everything else stays as it is."""
    return _LINE_ESCAPED.sub(_escape, str(path))


def _escape(match: re.Match[str]) -> str:
    code = ord(match[0])
    return f"\\x{code - 0xDC00:02x}" if 0xDC80 <= code <= 0xDCFF else f"\\u{{{code:x}}}"
