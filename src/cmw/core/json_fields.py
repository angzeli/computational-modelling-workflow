"""Read selected fields of one JSON document for shell callers in one process.

``python -m cmw.core.json_fields SOURCE SPEC...`` loads SOURCE (a file, or
``-`` for standard input) and writes one NUL-terminated value per SPEC, in
order. It writes nothing unless every SPEC resolved, and exits 1 on any
failure: the status the former inline ``python -c`` one-liners exited with.
``runtime_python.sh`` wraps this as ``cmw_json_fields`` and ``cmw_json_assign``.

A SPEC is ``[FORMAT:]PATH[?]``:

* PATH is a dotted key path from the document root; empty is the root. A
  segment ``name[key=value]`` selects the first list item whose ``key`` equals
  the string ``value``.
* A trailing ``?`` turns a missing key or unmatched selector into an empty
  value; without it a missing key is an error. Type errors always fail.
* FORMAT is ``text`` (the default, ``str(value)`` as ``print`` wrote it),
  ``json`` (compact ``json.dumps``) or ``pretty`` (the indented, key-sorted
  form of ``cmw.cli_output.print_json``).

Text values cannot contain NUL; such a document is refused.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from typing import Sequence

_FORMATS = ("text", "json", "pretty")
_SEGMENT = re.compile(r"(?P<name>[^.\[\]]+)(?:\[(?P<key>[^=\[\]]+)=(?P<value>[^\[\]]*)\])?")
_MISSING = object()


class FieldError(ValueError):
    """A SPEC that the document cannot satisfy."""


def _parse(spec: str) -> tuple[str, list[re.Match[str]], bool]:
    form, separator, rest = spec.partition(":")
    if not separator or form not in _FORMATS:
        form, rest = "text", spec
    optional = rest.endswith("?")
    path = rest[:-1] if optional else rest
    segments = []
    for segment in path.split(".") if path else ():
        match = _SEGMENT.fullmatch(segment)
        if match is None:
            raise FieldError(f"invalid field path segment {segment!r} in {spec!r}")
        segments.append(match)
    return form, segments, optional


def _resolve(document: object, segments: list[re.Match[str]], spec: str) -> object:
    value = document
    for segment in segments:
        name = segment["name"]
        if not isinstance(value, Mapping):
            raise FieldError(f"{spec!r}: {name!r} is not inside an object")
        if name not in value:
            return _MISSING
        value = value[name]
        if segment["key"] is None:
            continue
        if not isinstance(value, list):
            raise FieldError(f"{spec!r}: {name!r} is not a list")
        key, selected = segment["key"], segment["value"]
        for item in value:
            if not isinstance(item, Mapping) or key not in item:
                raise FieldError(f"{spec!r}: an item of {name!r} lacks {key!r}")
            if item[key] == selected:
                value = item
                break
        else:
            return _MISSING
    return value


def field_values(document: object, specs: Sequence[str]) -> list[str]:
    """Resolve every SPEC against ``document``; raise ``FieldError`` on any failure."""

    values = []
    for spec in specs:
        form, segments, optional = _parse(spec)
        value = _resolve(document, segments, spec)
        if value is _MISSING:
            if not optional:
                raise FieldError(f"{spec!r}: key is missing")
            values.append("")
            continue
        if form == "json":
            text = json.dumps(value)
        elif form == "pretty":
            text = json.dumps(value, indent=2, sort_keys=True)
        else:
            text = str(value)
        if "\0" in text:
            raise FieldError(f"{spec!r}: value contains NUL")
        values.append(text)
    return values


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m cmw.core.json_fields",
        description=__doc__.splitlines()[0],
    )
    parser.add_argument("source", help="JSON file, or - for standard input")
    parser.add_argument("specs", nargs="+", metavar="spec")
    args = parser.parse_args(argv)
    try:
        if args.source == "-":
            document = json.load(sys.stdin)
        else:
            with open(args.source, encoding="utf-8") as handle:
                document = json.load(handle)
        sys.stdout.write("".join(value + "\0" for value in field_values(document, args.specs)))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"cmw.core.json_fields: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
