"""Static, fail-closed HTML and JSON parsers for McDermott LibCal availability.

Design guarantees:
- Python 3.11 standard library only (compatible with ``python -S`` on Windows;
  uses ``datetime.fromisoformat`` and ``datetime.timezone``, never ``zoneinfo``).
- Zero script execution: ``resources.push({...})`` object literals are parsed
  using a dedicated static lexer and recursive-descent literal parser.
- Fail closed on malformed syntax, unexpected types, unknown room IDs, naive
  timestamps without an explicit ``default_tz``, duplicate keys, or unsafe URLs.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime, tzinfo
from html.parser import HTMLParser
import json
import math
import re
from typing import Any, NoReturn

from .models import (
    AmbiguousLocalTimeError,
    AvailabilitySnapshot,
    ParseError,
    Room,
    Slot,
    ValidationError,
    _parse_iso_datetime,
    _require_aware_datetime,
    _require_bool,
    _require_non_empty_str,
    _require_safe_display_text,
    _require_strict_int,
    _split_url,
    _validate_hostname,
)

DEFAULT_BASE_URL = "https://libcal.utdallas.edu"
ALLOWED_BOOKING_HOSTS: tuple[str, ...] = ("libcal.utdallas.edu",)

_JS_SCRIPT_TYPES: frozenset[str] = frozenset(
    {
        "",
        "text/javascript",
        "application/javascript",
        "text/ecmascript",
        "application/ecmascript",
        "module",
    }
)

_RAWTEXT_INERT_TAGS: frozenset[str] = frozenset(
    {"textarea", "title", "xmp", "iframe", "noembed", "noframes"}
)
_NESTING_INERT_TAGS: frozenset[str] = frozenset({"noscript", "template"})
_NON_VOID_MANAGED_TAGS: frozenset[str] = (
    _RAWTEXT_INERT_TAGS | _NESTING_INERT_TAGS | frozenset({"script", "style", "plaintext"})
)

_REGEX_PRECEDING_KEYWORDS: frozenset[str] = frozenset(
    {
        "await",
        "break",
        "case",
        "continue",
        "delete",
        "do",
        "else",
        "in",
        "instanceof",
        "new",
        "of",
        "return",
        "throw",
        "typeof",
        "void",
        "yield",
    }
)

_CONTROL_PAREN_KEYWORDS: frozenset[str] = frozenset({"if", "while", "for", "with"})

_LINE_TERMINATORS: tuple[str, ...] = ("\n", "\r", "\u2028", "\u2029")
_LINE_TERMINATOR_SET: frozenset[str] = frozenset(_LINE_TERMINATORS)
_REGEX_FLAG_CHARS: frozenset[str] = frozenset("dgimsuvy")
_REGEX_FOLLOW_CHARS: frozenset[str] = frozenset(".;,)]}&|?:=!")

_NUMBER_RE = re.compile(
    r"[+-]?(?:(?:0|[1-9][0-9]*)(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?",
    re.ASCII,
)

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_BIN_DIGITS = frozenset("01")
_OCT_DIGITS = frozenset("01234567")
_MAX_LITERAL_DEPTH = 64


class _ScriptExtractor(HTMLParser):
    """Extract inline JavaScript ``<script>`` bodies while honoring HTML5 inert containers."""

    CDATA_CONTENT_ELEMENTS: tuple[str, ...] = ()

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_plaintext = False
        self._rawtext_tag: str | None = None
        self._inert_counts: dict[str, int] = {tag: 0 for tag in _NESTING_INERT_TAGS}
        self._in_script = False
        self._collect_script = False
        self._chunks: list[str] = []
        self.scripts: list[str] = []

    @property
    def _is_inert(self) -> bool:
        return (
            self._in_plaintext
            or self._rawtext_tag is not None
            or any(self._inert_counts.values())
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._in_plaintext or self._rawtext_tag is not None or self._in_script:
            return
        if lower == "plaintext":
            self._in_plaintext = True
            return
        if lower in _RAWTEXT_INERT_TAGS or lower == "style":
            self._rawtext_tag = lower
            self.set_cdata_mode(lower)
            return
        if lower in _NESTING_INERT_TAGS:
            self._inert_counts[lower] += 1
            return
        if lower != "script":
            return

        if self._is_inert:
            # Inside <noscript>/<template>, keep HTML5 script raw-text framing without collecting.
            self._rawtext_tag = "script"
            self.set_cdata_mode("script")
            return

        attr_map: dict[str, str] = {}
        for key, value in attrs:
            if key is not None:
                attr_map.setdefault(key.lower(), "" if value is None else value)

        has_src = "src" in attr_map
        raw_type = attr_map.get("type", "").split(";", 1)[0].strip().lower()
        self._in_script = True
        self._collect_script = (not has_src) and (raw_type in _JS_SCRIPT_TYPES)
        self._chunks = []
        self.set_cdata_mode("script")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _NON_VOID_MANAGED_TAGS:
            # None of these elements are void/self-closing in HTML5.
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._in_plaintext:
            return
        if self._in_script:
            if lower == "script":
                if self._collect_script:
                    self.scripts.append("".join(self._chunks))
                self._chunks = []
                self._in_script = False
                self._collect_script = False
            return
        if self._rawtext_tag is not None:
            if lower == self._rawtext_tag:
                self._rawtext_tag = None
            return
        if lower in _NESTING_INERT_TAGS and self._inert_counts[lower] > 0:
            self._inert_counts[lower] -= 1

    def handle_data(self, data: str) -> None:
        if self._in_script and self._collect_script:
            self._chunks.append(data)

    @property
    def has_unterminated_script(self) -> bool:
        return self._in_script


def _is_ascii_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch == "$" or ch.isalpha()


def _is_ident_part(ch: str) -> bool:
    return ch == "_" or ch == "$" or ch.isalnum()


class _JsScanner:
    """String-, escape-, regex-, and comment-aware static JS lexer and literal parser."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.length = len(text)

    def _skip_ws_and_comments(self) -> bool:
        """Advance past whitespace and JS comments; return True if a line terminator was seen."""
        text = self.text
        length = self.length
        saw_newline = False
        while self.pos < length:
            ch = text[self.pos]
            if ch in _LINE_TERMINATOR_SET:
                saw_newline = True
                self.pos += 1
                continue
            if ch.isspace():
                self.pos += 1
                continue
            if ch == "/" and self.pos + 1 < length:
                nxt = text[self.pos + 1]
                if nxt == "/":
                    self.pos += 2
                    while self.pos < length and text[self.pos] not in _LINE_TERMINATOR_SET:
                        self.pos += 1
                    if self.pos < length:
                        saw_newline = True
                    continue
                if nxt == "*":
                    end_idx = text.find("*/", self.pos + 2)
                    if end_idx == -1:
                        raise ParseError("Unterminated block comment in script")
                    comment_body = text[self.pos + 2 : end_idx]
                    if any(lt in comment_body for lt in _LINE_TERMINATORS):
                        saw_newline = True
                    self.pos = end_idx + 2
                    continue
            break
        return saw_newline

    def _scan_identifier(self) -> str:
        start = self.pos
        text = self.text
        length = self.length
        if start >= length or not _is_ident_start(text[start]):
            raise ParseError(f"Expected JS identifier at offset {start}")
        self.pos += 1
        while self.pos < length and _is_ident_part(text[self.pos]):
            self.pos += 1
        return text[start : self.pos]

    def _read_hex(self, count: int) -> int:
        if self.pos + count > self.length:
            raise ParseError("Truncated hex/unicode escape sequence in string literal")
        chunk = self.text[self.pos : self.pos + count]
        if any(ch not in _HEX_DIGITS for ch in chunk):
            raise ParseError(f"Invalid hex/unicode escape sequence: {chunk!r}")
        self.pos += count
        return int(chunk, 16)

    def _skip_outer_string(self, quote: str) -> None:
        """Non-validating string skipper for unrelated outer script code."""
        text = self.text
        length = self.length
        self.pos += 1  # consume opening quote
        while self.pos < length:
            ch = text[self.pos]
            if ch == quote:
                self.pos += 1
                return
            if ch in ("\n", "\r"):
                raise ParseError("Unescaped newline inside JS string literal")
            if ch == "\\":
                self.pos += 1
                if self.pos >= length:
                    raise ParseError("Unterminated escape sequence in JS string literal")
                if (
                    text[self.pos] == "\r"
                    and self.pos + 1 < length
                    and text[self.pos + 1] == "\n"
                ):
                    self.pos += 2
                else:
                    self.pos += 1
                continue
            self.pos += 1
        raise ParseError("Unterminated JS string literal")

    def _scan_string(self, quote: str) -> str:
        """Strict string literal parser for ``resources.push({...})`` entries."""
        text = self.text
        length = self.length
        if self.pos >= length or text[self.pos] != quote:
            raise ParseError(f"Expected {quote} string literal at offset {self.pos}")
        self.pos += 1
        out: list[str] = []
        while self.pos < length:
            ch = text[self.pos]
            if ch == quote:
                self.pos += 1
                return "".join(out)
            if ch in ("\n", "\r"):
                raise ParseError("Unescaped newline inside JS string literal")
            if 0xD800 <= ord(ch) <= 0xDFFF:
                raise ParseError("Lone UTF-16 surrogate not allowed in JS string literal")
            if ch != "\\":
                out.append(ch)
                self.pos += 1
                continue
            self.pos += 1
            if self.pos >= length:
                raise ParseError("Unterminated escape sequence in JS string literal")
            esc = text[self.pos]
            self.pos += 1
            if esc == '"':
                out.append('"')
            elif esc == "'":
                out.append("'")
            elif esc == "\\":
                out.append("\\")
            elif esc == "/":
                out.append("/")
            elif esc == "b":
                out.append("\b")
            elif esc == "f":
                out.append("\f")
            elif esc == "n":
                out.append("\n")
            elif esc == "r":
                out.append("\r")
            elif esc == "t":
                out.append("\t")
            elif esc == "v":
                out.append("\v")
            elif esc in ("\n", "\u2028", "\u2029"):
                continue
            elif esc == "\r":
                if self.pos < length and text[self.pos] == "\n":
                    self.pos += 1
                continue
            elif esc == "0":
                if self.pos < length and _is_ascii_digit(text[self.pos]):
                    raise ParseError("Legacy octal escape not allowed in JS string literal")
                out.append("\x00")
            elif esc in "123456789":
                raise ParseError("Legacy octal escape not allowed in JS string literal")
            elif esc == "x":
                out.append(chr(self._read_hex(2)))
            elif esc == "u":
                if self.pos < length and text[self.pos] == "{":
                    self.pos += 1
                    brace_end = text.find("}", self.pos)
                    if brace_end == -1 or brace_end == self.pos:
                        raise ParseError("Malformed \\u{...} escape in JS string literal")
                    hex_body = text[self.pos : brace_end]
                    if len(hex_body) > 8 or any(c not in _HEX_DIGITS for c in hex_body):
                        raise ParseError(f"Invalid \\u{{...}} escape: {hex_body!r}")
                    codepoint = int(hex_body, 16)
                    if codepoint > 0x10FFFF:
                        raise ParseError(f"Unicode code point out of range: {hex_body!r}")
                    if 0xD800 <= codepoint <= 0xDFFF:
                        raise ParseError("Lone UTF-16 surrogate not allowed in \\u{...} escape")
                    self.pos = brace_end + 1
                    out.append(chr(codepoint))
                else:
                    code_unit = self._read_hex(4)
                    if 0xD800 <= code_unit <= 0xDBFF:
                        if (
                            self.pos + 6 <= length
                            and text[self.pos] == "\\"
                            and text[self.pos + 1] == "u"
                        ):
                            self.pos += 2
                            low_unit = self._read_hex(4)
                            if not (0xDC00 <= low_unit <= 0xDFFF):
                                raise ParseError("Invalid UTF-16 low surrogate in JS string literal")
                            combined = (
                                0x10000
                                + ((code_unit - 0xD800) << 10)
                                + (low_unit - 0xDC00)
                            )
                            out.append(chr(combined))
                        else:
                            raise ParseError("Unpaired UTF-16 high surrogate in JS string literal")
                    elif 0xDC00 <= code_unit <= 0xDFFF:
                        raise ParseError("Unpaired UTF-16 low surrogate in JS string literal")
                    else:
                        out.append(chr(code_unit))
            else:
                if 0xD800 <= ord(esc) <= 0xDFFF:
                    raise ParseError("Lone UTF-16 surrogate not allowed in JS string literal")
                out.append(esc)
        raise ParseError("Unterminated JS string literal")

    def _skip_template_literal(self, depth: int) -> None:
        if depth >= _MAX_LITERAL_DEPTH:
            raise ParseError("Excessive template literal nesting depth in script")
        text = self.text
        length = self.length
        self.pos += 1  # consume opening backtick
        while self.pos < length:
            ch = text[self.pos]
            if ch == "\\":
                self.pos += 1
                if self.pos >= length:
                    raise ParseError("Unterminated escape in template literal")
                if (
                    text[self.pos] == "\r"
                    and self.pos + 1 < length
                    and text[self.pos + 1] == "\n"
                ):
                    self.pos += 2
                else:
                    self.pos += 1
                continue
            if ch == "`":
                self.pos += 1
                return
            if ch == "$" and self.pos + 1 < length and text[self.pos + 1] == "{":
                self.pos += 2
                self._skip_template_expression(depth + 1)
                continue
            self.pos += 1
        raise ParseError("Unterminated template literal in script")

    def _skip_template_expression(self, depth: int) -> None:
        if depth > _MAX_LITERAL_DEPTH:
            raise ParseError("Excessive template expression nesting depth in script")
        closed = self._scan_js_region(
            stop_on_unmatched_rbrace=True,
            depth=depth,
            objects=None,
        )
        if not closed:
            raise ParseError("Unterminated template expression in script")

    def _try_skip_regex_literal(self, *, require_follow_check: bool = False) -> bool:
        """Attempt to skip a single-line JS regex literal; returns False if not a regex."""
        text = self.text
        length = self.length
        idx = self.pos + 1
        if idx >= length or text[idx] in ("/", "*"):
            return False
        in_class = False
        while idx < length:
            ch = text[idx]
            if ch in _LINE_TERMINATOR_SET:
                return False
            if ch == "\\":
                if idx + 1 >= length or text[idx + 1] in _LINE_TERMINATOR_SET:
                    return False
                idx += 2
                continue
            if ch == "[":
                in_class = True
                idx += 1
                continue
            if ch == "]" and in_class:
                in_class = False
                idx += 1
                continue
            if ch == "/" and not in_class:
                idx += 1
                flag_start = idx
                while idx < length and _is_ident_part(text[idx]):
                    idx += 1
                flags = text[flag_start:idx]
                if require_follow_check:
                    if any(flag not in _REGEX_FLAG_CHARS for flag in flags):
                        return False
                    peek = idx
                    while peek < length and text[peek] in (" ", "\t", "\v", "\f"):
                        peek += 1
                    if peek < length:
                        nxt = text[peek]
                        if (
                            nxt not in _LINE_TERMINATOR_SET
                            and nxt not in _REGEX_FOLLOW_CHARS
                            and not (
                                nxt == "/"
                                and peek + 1 < length
                                and text[peek + 1] in ("/", "*")
                            )
                        ):
                            return False
                self.pos = idx
                return True
            idx += 1
        return False

    def _scan_outer_number(self) -> None:
        """Consume a JS numeric literal in outer script code (including trailing dot like ``1.``)."""
        text = self.text
        length = self.length
        if text[self.pos] == ".":
            self.pos += 1
            while self.pos < length and (
                _is_ascii_digit(text[self.pos]) or text[self.pos] == "_"
            ):
                self.pos += 1
        elif (
            text[self.pos] == "0"
            and self.pos + 1 < length
            and text[self.pos + 1] in "xXbBoO"
        ):
            prefix = text[self.pos + 1].lower()
            allowed = (
                _HEX_DIGITS
                if prefix == "x"
                else (_BIN_DIGITS if prefix == "b" else _OCT_DIGITS)
            )
            self.pos += 2
            while self.pos < length and (text[self.pos] in allowed or text[self.pos] == "_"):
                self.pos += 1
            if self.pos < length and text[self.pos] == "n":
                self.pos += 1
            return
        else:
            while self.pos < length and (
                _is_ascii_digit(text[self.pos]) or text[self.pos] == "_"
            ):
                self.pos += 1
            if self.pos < length and text[self.pos] == ".":
                self.pos += 1
                while self.pos < length and (
                    _is_ascii_digit(text[self.pos]) or text[self.pos] == "_"
                ):
                    self.pos += 1

        if self.pos < length and text[self.pos] in "eE":
            exp_pos = self.pos + 1
            if exp_pos < length and text[exp_pos] in "+-":
                exp_pos += 1
            if exp_pos < length and _is_ascii_digit(text[exp_pos]):
                self.pos = exp_pos + 1
                while self.pos < length and (
                    _is_ascii_digit(text[self.pos]) or text[self.pos] == "_"
                ):
                    self.pos += 1

        if self.pos < length and text[self.pos] == "n":
            self.pos += 1

    def _parse_number(self) -> int | float:
        match = _NUMBER_RE.match(self.text, self.pos)
        if match is None:
            raise ParseError(f"Invalid numeric literal at offset {self.pos}")
        end = match.end()
        if end < self.length and (_is_ident_part(self.text[end]) or self.text[end] == "."):
            raise ParseError(f"Malformed numeric literal at offset {self.pos}")
        token = match.group(0)
        self.pos = end
        if "." in token or "e" in token or "E" in token:
            try:
                value = float(token)
            except (ValueError, OverflowError) as exc:
                raise ParseError(f"Invalid float literal: {token!r}") from exc
            if not math.isfinite(value):
                raise ParseError(f"Non-finite numeric literal: {token!r}")
            return value
        try:
            return int(token)
        except ValueError as exc:
            raise ParseError(f"Integer literal cannot be parsed: {exc}") from exc

    def _parse_value(self, depth: int) -> Any:
        if depth > _MAX_LITERAL_DEPTH:
            raise ParseError("Excessive nesting depth in resources.push(...) literal")
        self._skip_ws_and_comments()
        if self.pos >= self.length:
            raise ParseError("Unexpected end of input while parsing JS literal value")
        ch = self.text[self.pos]
        if ch == "{":
            return self.parse_object(depth + 1)
        if ch == "[":
            return self._parse_array(depth + 1)
        if ch in ('"', "'"):
            return self._scan_string(ch)
        if ch in "+-." or _is_ascii_digit(ch):
            return self._parse_number()
        if _is_ident_start(ch):
            ident = self._scan_identifier()
            if ident == "true":
                return True
            if ident == "false":
                return False
            if ident == "null" or ident == "undefined":
                return None
            raise ParseError(
                f"Unsupported non-literal identifier {ident!r} inside resources.push(...)"
            )
        raise ParseError(f"Unexpected token {ch!r} inside resources.push(...)")

    def _parse_array(self, depth: int) -> list[Any]:
        if depth > _MAX_LITERAL_DEPTH:
            raise ParseError("Excessive nesting depth in resources.push(...) array")
        self.pos += 1  # consume '['
        items: list[Any] = []
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.length:
                raise ParseError("Unterminated JS array literal inside resources.push(...)")
            if self.text[self.pos] == "]":
                self.pos += 1
                return items
            items.append(self._parse_value(depth))
            self._skip_ws_and_comments()
            if self.pos >= self.length:
                raise ParseError("Unterminated JS array literal inside resources.push(...)")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                continue
            if ch == "]":
                self.pos += 1
                return items
            raise ParseError(f"Expected ',' or ']' in JS array literal at offset {self.pos}")

    def parse_object(self, depth: int = 0) -> dict[str, Any]:
        if depth > _MAX_LITERAL_DEPTH:
            raise ParseError("Excessive nesting depth in resources.push(...) object")
        if self.pos >= self.length or self.text[self.pos] != "{":
            raise ParseError(f"Expected '{{' at offset {self.pos}")
        self.pos += 1
        result: dict[str, Any] = {}
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.length:
                raise ParseError("Unterminated JS object literal inside resources.push(...)")
            ch = self.text[self.pos]
            if ch == "}":
                self.pos += 1
                return result
            if ch in ('"', "'"):
                key = self._scan_string(ch)
            elif _is_ident_start(ch):
                key = self._scan_identifier()
            elif _is_ascii_digit(ch):
                num_key = self._parse_number()
                if not isinstance(num_key, int) or num_key < 0:
                    raise ParseError("Numeric object keys must be non-negative integers")
                key = str(num_key)
            else:
                raise ParseError(f"Expected JS object key at offset {self.pos}")
            self._skip_ws_and_comments()
            if self.pos >= self.length or self.text[self.pos] != ":":
                raise ParseError(f"Expected ':' after key {key!r} at offset {self.pos}")
            self.pos += 1
            value = self._parse_value(depth)
            if key in result:
                raise ValidationError(f"Duplicate key {key!r} in resources.push(...) object")
            result[key] = value
            self._skip_ws_and_comments()
            if self.pos >= self.length:
                raise ParseError("Unterminated JS object literal inside resources.push(...)")
            sep = self.text[self.pos]
            if sep == ",":
                self.pos += 1
                continue
            if sep == "}":
                self.pos += 1
                return result
            raise ParseError(f"Expected ',' or '}}' in JS object literal at offset {self.pos}")

    def _scan_js_region(
        self,
        *,
        stop_on_unmatched_rbrace: bool,
        depth: int,
        objects: list[dict[str, Any]] | None,
    ) -> bool:
        """Scan JS tokens statically; return True if stopped at an unmatched ``}``."""
        text = self.text
        length = self.length
        prev_kind = "start"
        prev_punct = ""
        prev_ident = ""
        pending_control_paren = False
        paren_stack: list[bool] = []
        brace_stack: list[bool] = []

        while self.pos < length:
            saw_newline = self._skip_ws_and_comments()
            if self.pos >= length:
                break
            ch = text[self.pos]

            if ch in ('"', "'"):
                self._skip_outer_string(ch)
                prev_kind = "string"
                prev_punct = ""
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "`":
                self._skip_template_literal(depth)
                prev_kind = "string"
                prev_punct = ""
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "/":
                can_regex_direct = prev_kind in (
                    "start",
                    "punct",
                    "keyword",
                    "control_close_paren",
                    "block_close_brace",
                )
                can_regex_asi = saw_newline and prev_kind in (
                    "postfix",
                    "obj_close_brace",
                    "close_paren",
                    "close_bracket",
                    "ident",
                    "number",
                    "string",
                )
                if can_regex_direct and self._try_skip_regex_literal(require_follow_check=False):
                    prev_kind = "string"
                    prev_punct = ""
                    prev_ident = ""
                    pending_control_paren = False
                elif can_regex_asi and self._try_skip_regex_literal(require_follow_check=True):
                    prev_kind = "string"
                    prev_punct = ""
                    prev_ident = ""
                    pending_control_paren = False
                else:
                    self.pos += 1
                    prev_kind = "punct"
                    prev_punct = "/"
                    prev_ident = ""
                    pending_control_paren = False
                continue

            if _is_ident_start(ch):
                ident = self._scan_identifier()
                if objects is not None and ident == "resources" and prev_kind != "dot":
                    saved_pos = self.pos
                    self._skip_ws_and_comments()
                    if self.pos < length and text[self.pos] == ".":
                        self.pos += 1
                        self._skip_ws_and_comments()
                        if self.pos < length and _is_ident_start(text[self.pos]):
                            member = self._scan_identifier()
                            if member == "push":
                                self._skip_ws_and_comments()
                                if self.pos < length and text[self.pos] == "(":
                                    self.pos += 1
                                    objects.extend(self._parse_push_call_args())
                                    prev_kind = "close_paren"
                                    prev_punct = ")"
                                    prev_ident = ""
                                    pending_control_paren = False
                                    continue
                    self.pos = saved_pos

                not_member = prev_kind != "dot"
                if not_member and ident in _CONTROL_PAREN_KEYWORDS:
                    pending_control_paren = True
                elif not_member and ident == "await" and prev_ident == "for":
                    pending_control_paren = True
                else:
                    pending_control_paren = False

                is_regex_kw = not_member and (ident in _REGEX_PRECEDING_KEYWORDS)
                prev_kind = "keyword" if is_regex_kw else "ident"
                prev_punct = ""
                prev_ident = ident if not_member else ""
                continue

            if _is_ascii_digit(ch):
                self._scan_outer_number()
                prev_kind = "number"
                prev_punct = ""
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "?" and self.pos + 1 < length and text[self.pos + 1] == ".":
                self.pos += 2
                prev_kind = "dot"
                prev_punct = "?."
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == ".":
                if self.pos + 1 < length and _is_ascii_digit(text[self.pos + 1]):
                    self._scan_outer_number()
                    prev_kind = "number"
                    prev_punct = ""
                else:
                    self.pos += 1
                    prev_kind = "dot"
                    prev_punct = "."
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "(":
                paren_stack.append(pending_control_paren)
                self.pos += 1
                prev_kind = "punct"
                prev_punct = "("
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == ")":
                is_control = paren_stack.pop() if paren_stack else False
                self.pos += 1
                prev_kind = "control_close_paren" if is_control else "close_paren"
                prev_punct = ")"
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "{":
                if prev_kind == "punct":
                    if prev_punct in (";", "=>"):
                        is_block = True
                    elif prev_punct == ":":
                        is_block = not (brace_stack and not brace_stack[-1])
                    elif prev_punct == "{":
                        is_block = not (brace_stack and not brace_stack[-1])
                    else:
                        is_block = False
                elif prev_kind == "keyword":
                    is_block = prev_ident in ("else", "do")
                else:
                    is_block = True
                brace_stack.append(is_block)
                self.pos += 1
                prev_kind = "punct"
                prev_punct = "{"
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "}":
                if stop_on_unmatched_rbrace and not brace_stack:
                    self.pos += 1
                    return True
                is_block = brace_stack.pop() if brace_stack else True
                self.pos += 1
                prev_kind = "block_close_brace" if is_block else "obj_close_brace"
                prev_punct = "}"
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "]":
                self.pos += 1
                prev_kind = "close_bracket"
                prev_punct = "]"
                prev_ident = ""
                pending_control_paren = False
                continue

            if ch == "=" and self.pos + 1 < length and text[self.pos + 1] == ">":
                self.pos += 2
                prev_kind = "punct"
                prev_punct = "=>"
                prev_ident = ""
                pending_control_paren = False
                continue

            if (ch == "+" or ch == "-") and self.pos + 1 < length and text[self.pos + 1] == ch:
                if not saw_newline and prev_kind in ("ident", "close_paren", "close_bracket"):
                    prev_kind = "postfix"
                else:
                    prev_kind = "punct"
                prev_punct = text[self.pos : self.pos + 2]
                self.pos += 2
                prev_ident = ""
                pending_control_paren = False
                continue

            self.pos += 1
            prev_kind = "punct"
            prev_punct = ch
            prev_ident = ""
            pending_control_paren = False

        return False

    def extract_resources_push_objects(self) -> list[dict[str, Any]]:
        """Scan script text and statically extract all ``resources.push({...})`` objects."""
        objects: list[dict[str, Any]] = []
        self._scan_js_region(stop_on_unmatched_rbrace=False, depth=0, objects=objects)
        return objects

    def _parse_push_call_args(self) -> list[dict[str, Any]]:
        args: list[dict[str, Any]] = []
        self._skip_ws_and_comments()
        if self.pos >= self.length:
            raise ParseError("Unterminated resources.push(...) call")
        if self.text[self.pos] == ")":
            raise ParseError("Empty resources.push() call is not allowed")

        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.length:
                raise ParseError("Unterminated resources.push(...) call")
            if self.text[self.pos] == ")":
                self.pos += 1
                return args
            if self.text[self.pos] != "{":
                raise ParseError(
                    "resources.push(...) arguments must be static JS object literals"
                )
            args.append(self.parse_object(depth=0))
            self._skip_ws_and_comments()
            if self.pos >= self.length:
                raise ParseError("Unterminated resources.push(...) call")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                continue
            if ch == ")":
                self.pos += 1
                return args
            raise ParseError(
                f"Expected ',' or ')' in resources.push(...) call at offset {self.pos}"
            )


def _normalize_allowed_hosts(allowed_hosts: Sequence[str]) -> tuple[str, ...]:
    if isinstance(allowed_hosts, (str, bytes, bytearray)) or not isinstance(
        allowed_hosts, Sequence
    ):
        raise ValidationError("allowed_hosts must be a non-empty sequence of hostnames")
    if len(allowed_hosts) == 0:
        raise ValidationError("allowed_hosts must not be empty")
    normalized: list[str] = []
    for raw in allowed_hosts:
        if not isinstance(raw, str) or not raw:
            raise ValidationError("allowed_hosts entries must be non-empty strings")
        normalized.append(_validate_hostname(raw.lower()))
    return tuple(normalized)


def _validate_base_url_host(base_url: str, *, allowed_hosts: Sequence[str]) -> str:
    allowed = _normalize_allowed_hosts(allowed_hosts)
    if not isinstance(base_url, str) or not base_url:
        raise ValidationError("base_url must be a non-empty HTTPS URL")
    if any(
        ord(ch) < 0x21 or ord(ch) > 0x7E or ch in "\\?#"
        for ch in base_url
    ):
        raise ValidationError(f"Invalid characters in base_url: {base_url!r}")
    parsed = _split_url(base_url, "base_url")
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValidationError(f"base_url must be an HTTPS URL with a host: {base_url!r}")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValidationError("base_url must not contain userinfo")
    if ":" in parsed.netloc:
        raise ValidationError(f"base_url must not specify a port or IPv6 literal: {base_url!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError(f"base_url has an invalid port: {base_url!r}") from exc
    if port is not None:
        raise ValidationError("base_url must not specify a custom port")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValidationError(f"base_url must not contain path, query, or fragment: {base_url!r}")
    host = (parsed.hostname or "").lower()
    _validate_hostname(host)
    if host not in allowed or parsed.netloc.lower() != host:
        raise ValidationError(f"base_url host {host!r} is not in allowed_hosts")
    return host


def _normalize_booking_url(raw_url: Any, *, eid: int, base_host: str) -> str:
    if not isinstance(raw_url, str) or not raw_url:
        raise ValidationError("Room 'url' must be a non-empty string")
    if any(
        ord(ch) < 0x21 or ord(ch) > 0x7E or ch in "\\?#"
        for ch in raw_url
    ):
        raise ValidationError(f"Room 'url' contains forbidden characters: {raw_url!r}")
    parsed = _split_url(raw_url, "Room 'url'")
    expected_path = f"/space/{eid}"
    if parsed.query or parsed.fragment:
        raise ValidationError(f"Room 'url' must not contain query or fragment: {raw_url!r}")

    if parsed.scheme == "" and parsed.netloc == "":
        if raw_url != expected_path or parsed.path != expected_path:
            raise ValidationError(
                f"Relative room 'url' {raw_url!r} must exactly match {expected_path!r}"
            )
        return f"https://{base_host}{expected_path}"

    if parsed.scheme.lower() == "https" and parsed.netloc:
        if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
            raise ValidationError("Room 'url' must not contain userinfo")
        if ":" in parsed.netloc:
            raise ValidationError(f"Room 'url' must not specify a port: {raw_url!r}")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValidationError(f"Room 'url' has an invalid port: {raw_url!r}") from exc
        if port is not None:
            raise ValidationError("Room 'url' must not specify a port")
        host = (parsed.hostname or "").lower()
        if host != base_host or parsed.netloc.lower() != base_host:
            raise ValidationError(
                f"Room 'url' host {host!r} does not match allowed host {base_host!r}"
            )
        if parsed.path != expected_path:
            raise ValidationError(
                f"Room 'url' path {parsed.path!r} must match {expected_path!r}"
            )
        return f"https://{base_host}{expected_path}"

    raise ValidationError(f"Unsupported or unsafe room 'url': {raw_url!r}")


def parse_rooms_html(
    html: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    allowed_hosts: Sequence[str] = ALLOWED_BOOKING_HOSTS,
) -> tuple[Room, ...]:
    """Statically parse LibCal ``resources.push({...})`` room entries from HTML.

    Fails closed on zero rooms, duplicate ``eid``, malformed/unterminated JS
    object literals, invalid numeric types, empty/unsafe titles, or unsafe URLs.
    """
    if not isinstance(html, str):
        raise ParseError(f"HTML payload must be str, got {type(html).__name__}")
    base_host = _validate_base_url_host(base_url, allowed_hosts=allowed_hosts)

    extractor = _ScriptExtractor()
    try:
        extractor.feed(html)
        extractor.close()
    except AssertionError as exc:
        # HTMLParser raises AssertionError on malformed marked declarations.
        raise ParseError("Malformed HTML declaration in room page") from exc
    if extractor.has_unterminated_script:
        raise ParseError("Unterminated <script> element in HTML")

    raw_objects: list[dict[str, Any]] = []
    for script in extractor.scripts:
        scanner = _JsScanner(script)
        raw_objects.extend(scanner.extract_resources_push_objects())

    if not raw_objects:
        raise ParseError("No rooms found in HTML resources.push(...) entries")

    rooms_by_id: dict[int, Room] = {}
    for entry in raw_objects:
        if "eid" not in entry:
            raise ValidationError("Room entry missing required field 'eid'")
        if "lid" not in entry:
            raise ValidationError("Room entry missing required field 'lid'")
        if "gid" not in entry:
            raise ValidationError("Room entry missing required field 'gid'")
        if "capacity" not in entry:
            raise ValidationError("Room entry missing required field 'capacity'")
        if "title" not in entry:
            raise ValidationError("Room entry missing required field 'title'")
        if "url" not in entry:
            raise ValidationError("Room entry missing required field 'url'")

        eid = _require_strict_int(entry["eid"], "eid", min_value=1)
        lid = _require_strict_int(entry["lid"], "lid", min_value=1)
        gid = _require_strict_int(entry["gid"], "gid", min_value=0)
        capacity = _require_strict_int(entry["capacity"], "capacity", min_value=1)

        raw_title = _require_safe_display_text(entry["title"], "title")
        name = raw_title.strip()
        if not name:
            raise ValidationError("Room 'title' must not be empty")

        booking_url = _normalize_booking_url(entry["url"], eid=eid, base_host=base_host)

        active = True
        if "active" in entry:
            active = _require_bool(entry["active"], "active")

        if eid in rooms_by_id:
            raise ValidationError(f"Duplicate room eid found: {eid}")

        rooms_by_id[eid] = Room(
            room_id=eid,
            name=name,
            capacity=capacity,
            lid=lid,
            gid=gid,
            booking_url=booking_url,
            active=active,
        )

    return tuple(rooms_by_id[rid] for rid in sorted(rooms_by_id))


def _reject_json_constant(token: str) -> NoReturn:
    raise ParseError(f"Non-standard JSON constant not allowed: {token}")


def _parse_finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ParseError(f"Non-finite JSON number not allowed: {token}")
    return value


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ParseError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def parse_slots_json(
    payload: str | bytes,
    rooms: Sequence[Room],
    *,
    checked_at: datetime,
    source_id: str = "fixture",
    default_tz: tzinfo | None = None,
    grid_response: bool = False,
    ignore_unknown_rooms: bool = False,
    ignored_room_ids: Collection[int] = (),
) -> AvailabilitySnapshot:
    """Strictly parse a LibCal ``{"slots": [...]}`` payload into an ``AvailabilitySnapshot``."""
    _require_aware_datetime(checked_at, "checked_at")
    _require_non_empty_str(source_id, "source_id")
    if default_tz is not None and not isinstance(default_tz, tzinfo):
        raise ValidationError(
            f"default_tz must be datetime.tzinfo or None, got {type(default_tz).__name__}"
        )
    _require_bool(grid_response, "grid_response")
    _require_bool(ignore_unknown_rooms, "ignore_unknown_rooms")
    if isinstance(ignored_room_ids, (str, bytes, bytearray)) or not isinstance(
        ignored_room_ids, Collection
    ):
        raise ValidationError("ignored_room_ids must be a collection of positive room IDs")
    ignored_ids: set[int] = set()
    for ignored_id in ignored_room_ids:
        ignored_ids.add(
            _require_strict_int(ignored_id, "ignored_room_ids entry", min_value=1)
        )
    if not grid_response and (ignore_unknown_rooms or ignored_ids):
        raise ValidationError(
            "ignore_unknown_rooms and ignored_room_ids require grid_response=True"
        )

    if isinstance(rooms, (str, bytes, bytearray)) or not isinstance(rooms, Sequence):
        raise ValidationError("rooms must be a sequence of Room instances")
    if len(rooms) == 0:
        raise ValidationError("rooms must not be empty")
    room_map: dict[int, Room] = {}
    for room in rooms:
        if not isinstance(room, Room):
            raise ValidationError(f"rooms must contain Room instances, got {type(room).__name__}")
        if room.room_id in room_map:
            raise ValidationError(f"Duplicate room_id in rooms sequence: {room.room_id}")
        room_map[room.room_id] = room
    overlap = ignored_ids.intersection(room_map)
    if overlap:
        raise ValidationError(
            f"ignored_room_ids must not overlap rooms: {sorted(overlap)}"
        )

    if isinstance(payload, (bytes, bytearray)):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ParseError(f"Slots JSON payload is not valid UTF-8: {exc}") from exc
    elif isinstance(payload, str):
        text = payload
    else:
        raise ParseError(f"Slots JSON payload must be str or bytes, got {type(payload).__name__}")

    try:
        root = json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_json_float,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ParseError(f"Malformed slots JSON: {exc}") from exc

    if not isinstance(root, dict):
        raise ParseError(f"Slots JSON root must be an object, got {type(root).__name__}")
    if grid_response and (root.get("isPreCreatedBooking") or root.get("bookings")):
        raise ParseError("Read-only grid response contains booking session data")
    if "slots" not in root:
        raise ParseError("Slots JSON root missing required 'slots' key")
    raw_slots = root["slots"]
    if not isinstance(raw_slots, list):
        raise ParseError(f"Slots JSON 'slots' must be a list, got {type(raw_slots).__name__}")

    slots: list[Slot] = []
    seen_keys: set[tuple[int, datetime, datetime]] = set()

    for idx, entry in enumerate(raw_slots):
        if not isinstance(entry, dict):
            raise ValidationError(
                f"Slot entry at index {idx} must be an object, got {type(entry).__name__}"
            )
        if "itemId" not in entry:
            raise ValidationError(f"Slot entry at index {idx} missing 'itemId'")
        item_id = _require_strict_int(entry["itemId"], "itemId", min_value=1)
        room = room_map.get(item_id)
        is_ignored = item_id in ignored_ids or (ignore_unknown_rooms and room is None)
        if room is None and not is_ignored:
            raise ValidationError(f"Slot entry references unknown room itemId: {item_id}")

        if "start" not in entry:
            raise ValidationError(f"Slot entry at index {idx} missing 'start'")
        if "end" not in entry:
            raise ValidationError(f"Slot entry at index {idx} missing 'end'")
        try:
            start = _parse_iso_datetime(entry["start"], "Slot start", default_tz=default_tz)
            end = _parse_iso_datetime(entry["end"], "Slot end", default_tz=default_tz)
        except AmbiguousLocalTimeError:
            if not grid_response:
                raise
            # A naive grid time in the repeated or skipped DST hour can't be
            # placed. Drop that one slot rather than the whole snapshot.
            continue
        if end <= start:
            raise ValidationError(
                f"Slot end ({end.isoformat()}) must be strictly after start ({start.isoformat()})"
            )

        if "className" not in entry or entry["className"] is None:
            bookable = True
            raw_class_name: str | None = None
        else:
            raw_cls = entry["className"]
            if not isinstance(raw_cls, str):
                raise ValidationError(
                    f"Slot 'className' must be string or null, got {type(raw_cls).__name__}"
                )
            if raw_cls == "":
                bookable = True
                raw_class_name = None
            elif not raw_cls.strip():
                raise ValidationError("Slot 'className' must not be whitespace-only")
            else:
                bookable = False
                raw_class_name = raw_cls

        if is_ignored:
            continue
        assert room is not None

        if not room.active:
            bookable = False

        slot = Slot(
            room_id=room.room_id,
            room_name=room.name,
            capacity=room.capacity,
            start=start,
            end=end,
            bookable=bookable,
            checked_at=checked_at,
            booking_url=room.booking_url,
            raw_class_name=raw_class_name,
        )
        if slot.key in seen_keys:
            raise ValidationError(
                f"Duplicate slot key for room_id={slot.room_id}, "
                f"start={slot.start.isoformat()}, end={slot.end.isoformat()}"
            )
        seen_keys.add(slot.key)
        slots.append(slot)

    sorted_rooms = tuple(room_map[rid] for rid in sorted(room_map))
    slots.sort(key=lambda s: (s.room_id, s.start, s.end))
    return AvailabilitySnapshot(
        checked_at=checked_at,
        rooms=sorted_rooms,
        slots=tuple(slots),
        source_id=source_id,
    )


def parse_public_sample(
    html: str,
    slots_json: str | bytes,
    *,
    checked_at: datetime,
    source_id: str = "fixture",
    base_url: str = DEFAULT_BASE_URL,
    allowed_hosts: Sequence[str] = ALLOWED_BOOKING_HOSTS,
    default_tz: tzinfo | None = None,
) -> AvailabilitySnapshot:
    """Parse a paired LibCal rooms HTML page and ``{"slots": [...]}`` JSON payload."""
    rooms = parse_rooms_html(html, base_url=base_url, allowed_hosts=allowed_hosts)
    return parse_slots_json(
        slots_json,
        rooms,
        checked_at=checked_at,
        source_id=source_id,
        default_tz=default_tz,
    )
