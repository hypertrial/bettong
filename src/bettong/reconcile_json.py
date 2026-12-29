"""Independent, bounded JSON row projection."""

import re

_MAX_BYTES = 2 * 1024 * 1024
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


class _Number(str):
    """A number's original spelling, distinct from a JSON string."""


class _Scanner:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def space(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in " \t\r\n":
            self.pos += 1

    def string(self) -> str:
        self.pos += 1
        parts: list[str] = []
        while self.pos < len(self.text):
            c = self.text[self.pos]
            self.pos += 1
            if c == '"':
                return "".join(parts)
            if c == "\\":
                if self.pos >= len(self.text):
                    raise ValueError("incomplete escape")
                c = self.text[self.pos]
                self.pos += 1
                escapes = {
                    '"': '"',
                    "\\": "\\",
                    "/": "/",
                    "b": "\b",
                    "f": "\f",
                    "n": "\n",
                    "r": "\r",
                    "t": "\t",
                }
                if c == "u":
                    code = self.hex4()
                    if 0xD800 <= code <= 0xDBFF:
                        if self.text[self.pos : self.pos + 2] != "\\u":
                            raise ValueError("unpaired surrogate")
                        self.pos += 2
                        low = self.hex4()
                        if not 0xDC00 <= low <= 0xDFFF:
                            raise ValueError("unpaired surrogate")
                        code = 0x10000 + ((code - 0xD800) << 10) + low - 0xDC00
                    elif 0xDC00 <= code <= 0xDFFF:
                        raise ValueError("unpaired surrogate")
                    if code == 0:
                        raise ValueError("NUL")
                    parts.append(chr(code))
                elif c in escapes:
                    parts.append(escapes[c])
                else:
                    raise ValueError("invalid escape")
            elif ord(c) < 0x20 or 0xD800 <= ord(c) <= 0xDFFF:
                raise ValueError("invalid string character")
            else:
                parts.append(c)
        raise ValueError("unterminated string")

    def hex4(self) -> int:
        digits = self.text[self.pos : self.pos + 4]
        if len(digits) != 4 or any(c not in "0123456789abcdefABCDEF" for c in digits):
            raise ValueError("invalid Unicode escape")
        self.pos += 4
        return int(digits, 16)

    def value(self, depth: int = 0) -> object:
        self.space()
        if self.pos >= len(self.text):
            raise ValueError("missing value")
        c = self.text[self.pos]
        if c == '"':
            return self.string()
        if c in "[{":
            if depth >= 16:
                raise ValueError("maximum depth exceeded")
            self.pos += 1
            self.space()
            closing = "]" if c == "[" else "}"
            if c == "[":
                items: list[object] = []
                if self.pos < len(self.text) and self.text[self.pos] == closing:
                    self.pos += 1
                    return items
                while True:
                    items.append(self.value(depth + 1))
                    if self.separator(closing):
                        return items
            obj: dict[str, object] = {}
            if self.pos < len(self.text) and self.text[self.pos] == closing:
                self.pos += 1
                return obj
            while True:
                self.space()
                if self.pos >= len(self.text) or self.text[self.pos] != '"':
                    raise ValueError("object key required")
                key = self.string()
                if key in obj or len(obj) >= 64:
                    raise ValueError("duplicate or too many keys")
                self.space()
                if self.pos >= len(self.text) or self.text[self.pos] != ":":
                    raise ValueError("colon required")
                self.pos += 1
                obj[key] = self.value(depth + 1)
                if self.separator(closing):
                    return obj
        for token, value in (("true", True), ("false", False), ("null", None)):
            if self.text.startswith(token, self.pos):
                self.pos += len(token)
                return value
        match = _NUMBER.match(self.text, self.pos)
        if match:
            self.pos = match.end()
            return _Number(match.group())
        raise ValueError("invalid value")

    def separator(self, closing: str) -> bool:
        self.space()
        if self.pos >= len(self.text):
            raise ValueError("unterminated container")
        c = self.text[self.pos]
        self.pos += 1
        if c == closing:
            return True
        if c != ",":
            raise ValueError("invalid separator")
        return False

    def parse(self) -> object:
        value = self.value()
        self.space()
        if self.pos != len(self.text):
            raise ValueError("trailing content")
        return value


def read_rows(raw: bytes, lines: bool, path: list[str], columns: list[str]) -> list[list[str]]:
    """Project selected fields from a bounded JSON document or JSON Lines input."""
    if len(raw) > _MAX_BYTES or len(path) > 8 or not columns or (lines and path):
        raise ValueError("invalid input or projection")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid UTF-8") from exc
    if "\x00" in text or "\ufeff" in text:
        raise ValueError("NUL or BOM")
    if lines:
        entries = text.split("\n")
        if entries[-1] == "":
            entries.pop()
        if not entries or any(not entry.strip(" \t\r") for entry in entries):
            raise ValueError("blank line")
        if len(entries) > 10_000:
            raise ValueError("too many rows")
        rows = [_Scanner(entry).parse() for entry in entries]
    else:
        root = _Scanner(text).parse()
        for key in path:
            if not isinstance(root, dict) or key not in root:
                raise ValueError("invalid path")
            root = root[key]
        if not isinstance(root, list):
            raise ValueError("array required")
        rows = root
    if len(rows) > 10_000 or len(rows) * len(columns) > 100_000:
        raise ValueError("projection too large")
    result: list[list[str]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("object row required")
        projected: list[str] = []
        for index, key in enumerate(columns):
            value = row.get(key)
            if not isinstance(value, str) or (isinstance(value, _Number) and index != len(columns) - 1):
                raise ValueError("invalid selected value")
            projected.append(str(value))
        result.append(projected)
    return result
