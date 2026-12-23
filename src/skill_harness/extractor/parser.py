"""SKILL.md source file parser.

Responsibilities:
1. Detect and parse YAML-ish frontmatter (``---`` delimited, stdlib re only,
   no pyyaml dependency).
2. Return the raw body text after the frontmatter block.
3. Compute the SHA-256 of the raw file bytes.
4. Extract the ``name`` field from frontmatter (fallback: filename stem).

Frontmatter parsing is intentionally minimal — only ``key: value`` pairs on
a single line are extracted. Multi-line values, lists, and nested structures
are treated as unparseable and silently skipped. The body is passed verbatim
to the Claude extraction step; frontmatter is metadata only.

``frontmatter`` keeps each value exactly as written, quotes and trailing
comments included; it is the stored provenance record. ``frontmatter_scalars``
holds what a YAML parser reads for the same line: quotes removed, escapes
decoded, a trailing ``# comment`` dropped. A value this reader cannot decode
with certainty (block scalar, flow collection, tag, anchor, indented
continuation, unterminated quote) maps to ``None`` there, so a consumer that
needs the meaning refuses instead of counting the raw text.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import NamedTuple

from skill_harness.extractor.errors import MalformedSkillError

# Matches the opening ``---`` delimiter at the very start of the file.
_FM_OPEN = re.compile(r"^---[ \t]*\r?\n", re.MULTILINE)
# Matches the closing ``---`` or ``...`` delimiter.
_FM_CLOSE = re.compile(r"^(?:---|\.\.\.)\s*$", re.MULTILINE)
# Matches a simple ``key: value`` line inside the frontmatter block.
_FM_KEY_VALUE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:[ \t]*(.*?)[ \t]*$")


class YamlScalar(NamedTuple):
    """One decoded single-line frontmatter value."""

    text: str
    # False when the value was quoted. YAML resolves only plain scalars to
    # booleans and nulls: ``true`` is a boolean, ``"true"`` is a string.
    plain: bool


_SINGLE_QUOTED = re.compile(r"'((?:[^']|'')*)'(.*)")
_DOUBLE_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"(.*)')
_DQ_ESCAPE = re.compile(r"\\(x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|.)")
_DQ_SIMPLE_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v",
    "f": "\f", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\",
    "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
}  # fmt: skip
# After a closing quote only blanks or a ``# comment`` may follow.
_QUOTED_TAIL = re.compile(r" *| +#.*")
_PLAIN_COMMENT = re.compile(r" +#.*")
# First characters that open something other than a plain or quoted scalar.
_NON_SCALAR_START = (*"[]{}&*!|>%@`,", "- ", "? ", ": ")
_YAML_NULLS = frozenset({"", "~", "null", "Null", "NULL"})


def _decode_dq_escape(match: re.Match[str]) -> str:
    esc = match.group(1)
    if len(esc) > 1:
        return chr(int(esc[1:], 16))  # ValueError above U+10FFFF
    return _DQ_SIMPLE_ESCAPES[esc]  # KeyError on an escape YAML does not define


def decode_yaml_scalar(raw: str) -> YamlScalar | None:
    """Return the YAML 1.2 reading of one single-line scalar, or ``None``.

    ``raw`` is the text after ``key:`` with surrounding blanks removed.
    ``None`` means this minimal reader will not guess at the value.
    """
    if raw.startswith("'"):
        m = _SINGLE_QUOTED.fullmatch(raw)
        if m is None or not _QUOTED_TAIL.fullmatch(m.group(2)):
            return None
        return YamlScalar(m.group(1).replace("''", "'"), plain=False)
    if raw.startswith('"'):
        m = _DOUBLE_QUOTED.fullmatch(raw)
        if m is None or not _QUOTED_TAIL.fullmatch(m.group(2)):
            return None
        try:
            return YamlScalar(_DQ_ESCAPE.sub(_decode_dq_escape, m.group(1)), plain=False)
        except (KeyError, ValueError):
            return None
    # A tab outside quotes is read differently by different YAML parsers.
    if raw.startswith(_NON_SCALAR_START) or raw in ("-", "?") or "\t" in raw:
        return None
    text = "" if raw.startswith("#") else _PLAIN_COMMENT.sub("", raw)
    if ": " in text or text.endswith(":"):
        return None  # a nested mapping, not a scalar
    return YamlScalar("" if text in _YAML_NULLS else text, plain=True)


# A quoted top-level key: ``"key": value`` or ``'key': value``.
_QUOTED_KEY = re.compile(r"""("(?:[^"\\]|\\.)*"|'(?:[^']|'')*')[ \t]*:(?:[ \t]+(.*?))?[ \t]*""")


def _split_top_level_line(line: str) -> tuple[str, str] | None:
    """Return ``(key, raw value)`` for one unindented mapping line, else ``None``."""
    kv = _FM_KEY_VALUE.match(line)
    if kv:
        return kv.group(1), kv.group(2)
    quoted = _QUOTED_KEY.fullmatch(line)
    if quoted:
        key = decode_yaml_scalar(quoted.group(1))
        if key is not None:
            return key.text, quoted.group(2) or ""
    return None


def _decode_frontmatter(fm_block: str) -> tuple[dict[str, YamlScalar | None], int]:
    """Decode each top-level ``key: value`` line.

    A key followed by an indented line (folded scalar, list, nested mapping)
    maps to ``None``: its value is not the single line this reader saw.

    The second item counts unindented lines this reader could not split into a
    key and a value. While it is above zero the set of keys is incomplete, so
    the absence of a key is not established.
    """
    scalars: dict[str, YamlScalar | None] = {}
    unread = 0
    last_key: str | None = None
    for line in fm_block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        # An indented line continues the key above it. So does an unindented
        # ``- item``: YAML allows a block list at its key's own indent.
        if line[0].isspace() or (last_key is not None and (line == "-" or line[:2] == "- ")):
            if last_key is not None:
                scalars[last_key] = None
            continue
        pair = _split_top_level_line(line)
        if pair is None:
            unread += 1
            last_key = None
            continue
        last_key = pair[0]
        scalars[last_key] = decode_yaml_scalar(pair[1])
    return scalars, unread


class ParsedSkill:
    """Result of parsing a SKILL.md source file."""

    __slots__ = (
        "body",
        "frontmatter",
        "frontmatter_scalars",
        "frontmatter_unread_lines",
        "name",
        "source_path",
        "source_sha256",
    )

    def __init__(
        self,
        source_path: str,
        source_sha256: str,
        frontmatter: dict[str, str],
        body: str,
        name: str,
        frontmatter_scalars: dict[str, YamlScalar | None] | None = None,
        frontmatter_unread_lines: int = 0,
    ) -> None:
        self.source_path = source_path
        self.source_sha256 = source_sha256
        self.frontmatter = frontmatter
        self.body = body
        self.name = name
        self.frontmatter_scalars = frontmatter_scalars or {}
        self.frontmatter_unread_lines = frontmatter_unread_lines

    def value(self, key: str) -> str | None:
        """Decoded text of ``key``; ``None`` when absent or not decodable."""
        scalar = self.frontmatter_scalars.get(key)
        return None if scalar is None else scalar.text

    def undecodable(self, key: str) -> bool:
        """True when ``key`` is written but its value could not be decoded."""
        return key in self.frontmatter_scalars and self.frontmatter_scalars[key] is None


def parse_skill_file(path: Path) -> ParsedSkill:
    """Read ``path``, extract frontmatter and body, return a ``ParsedSkill``.

    :param path: Absolute or relative path to the skill markdown file.
    :raises MalformedSkillError: If the file is empty or contains only
        whitespace after stripping frontmatter.
    :raises OSError: If the file cannot be read (propagated as-is).
    """
    raw_bytes = path.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    # Strict UTF-8: silent replacement would corrupt the body while audit
    # SHA-256 over raw bytes still says "clean" — violates write-time provenance.
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise MalformedSkillError(f"Skill file '{path}' is not valid UTF-8: {exc}") from exc

    frontmatter: dict[str, str] = {}
    frontmatter_scalars: dict[str, YamlScalar | None] = {}
    unread_lines = 0
    body = text

    # Check for frontmatter block.
    fm_open_match = _FM_OPEN.match(text)
    if fm_open_match:
        fm_start = fm_open_match.end()
        fm_close_match = _FM_CLOSE.search(text, fm_start)
        if fm_close_match:
            fm_block = text[fm_start : fm_close_match.start()]
            for line in fm_block.splitlines():
                kv = _FM_KEY_VALUE.match(line)
                if kv:
                    key, value = kv.group(1), kv.group(2)
                    frontmatter[key] = value
            frontmatter_scalars, unread_lines = _decode_frontmatter(fm_block)
            body = text[fm_close_match.end() :]
        # If no closing delimiter found, treat whole file as body (no frontmatter).

    # Validate non-empty body.
    if not body.strip():
        raise MalformedSkillError(
            f"Skill file '{path}' has an empty body after stripping frontmatter."
        )

    # Derive name: frontmatter ``name`` field, else filename stem.
    name = frontmatter.get("name") or path.stem

    return ParsedSkill(
        source_path=str(path.resolve()),
        source_sha256=source_sha256,
        frontmatter=frontmatter,
        body=body,
        name=name,
        frontmatter_scalars=frontmatter_scalars,
        frontmatter_unread_lines=unread_lines,
    )
