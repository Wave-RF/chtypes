"""The one reader of a JSON document that a server or a file supplies
(docs/guides/fetch-v1.md §8, "What an error may print"): UTF-8, JSON alone (no
`NaN`), and no key repeated in any object, compared as it is decoded.

What is wrong with a document is a class, never any of its text: `json`'s own
errors hold the document (`JSONDecodeError.doc`, `UnicodeDecodeError.object`), so
each is dropped here and a new error is raised where nothing chains it.
"""

from __future__ import annotations

import json
import math

__all__ = ["DUPLICATE_KEY", "NotJsonError", "loads", "member_texts"]


DUPLICATE_KEY = "duplicate key"


class NotJsonError(ValueError):
    """The document is not JSON this package reads. Its text is one class."""


class _RepeatedKey(Exception):
    pass


def _no_repeated_key(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise _RepeatedKey
        out[key] = value
    return out


def _refuse_constant(_name: str) -> object:
    raise ValueError


def _integer(literal: str) -> int | float:
    try:
        return int(literal)
    except ValueError:  # more digits than `int` reads
        return -math.inf if literal.startswith("-") else math.inf


def _read(data: bytes) -> tuple[object, str]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "not valid UTF-8"
    try:
        doc = json.loads(
            text,
            object_pairs_hook=_no_repeated_key,
            parse_constant=_refuse_constant,
            parse_int=_integer,
        )
    except _RepeatedKey:
        return None, DUPLICATE_KEY
    except (ValueError, RecursionError):
        return None, "not valid JSON"
    return doc, ""


def loads(data: bytes) -> object:
    """`data` read as JSON. Raises `NotJsonError`, which chains nothing."""
    doc, problem = _read(data)
    if problem:
        raise NotJsonError(problem)
    return doc


_SPACE = " \t\n\r"


def member_texts(data: bytes) -> dict[str, str]:
    """The top-level members of `data`, a JSON object `loads` accepts, each as the
    text the server sent for its value: `1.50`, `-0`, `{"b": 1}`."""
    text = data.decode("utf-8")
    decoder = json.JSONDecoder()

    def skip(at: int) -> int:
        while at < len(text) and text[at] in _SPACE:
            at += 1
        return at

    out: dict[str, str] = {}
    at = skip(skip(0) + 1)
    while text[at] != "}":
        key, at = decoder.raw_decode(text, at)
        start = skip(skip(at) + 1)
        if text[start] in "-0123456789":
            end = start
            while end < len(text) and text[end] in "+-.0123456789eE":
                end += 1
        else:
            _value, end = decoder.raw_decode(text, start)
        out[key] = text[start:end]
        at = skip(end)
        if text[at] == ",":
            at = skip(at + 1)
    return out
