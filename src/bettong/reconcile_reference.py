"""Independent, bounded reader for delimited text tables."""


def read_table(raw: bytes, delimiter: str) -> list[list[str]]:
    """Read a strict UTF-8 table, raising ValueError when it is invalid."""
    if not isinstance(raw, bytes) or len(raw) > 2 * 1024 * 1024:
        raise ValueError()
    if delimiter not in (",", "\t") or raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError() from None
    if not text or "\x00" in text:
        raise ValueError()

    rows: list[list[str]] = []
    row: list[str] = []
    field: list[str] = []
    state = 0  # field start, unquoted, quoted, closed quote
    touched = False
    cells = 0

    def finish_field() -> None:
        nonlocal cells
        cells += 1
        if len(row) >= 64 or cells > 100_000:
            raise ValueError()
        row.append("".join(field))
        field.clear()

    def finish_row() -> None:
        if not touched:
            raise ValueError()
        finish_field()
        if not rows:
            if any(not name for name in row) or len(set(row)) != len(row):
                raise ValueError()
        elif len(row) != len(rows[0]) or row == rows[0]:
            raise ValueError()
        if len(rows) >= 10_001:
            raise ValueError()
        rows.append(row[:])
        row.clear()

    index = 0
    while index < len(text):
        char = text[index]
        if state == 2:
            if char == '"':
                if index + 1 < len(text) and text[index + 1] == '"':
                    field.append('"')
                    index += 1
                else:
                    state = 3
            else:
                field.append(char)
        elif char == delimiter:
            touched = True
            finish_field()
            state = 0
        elif char in "\r\n":
            finish_row()
            touched = False
            state = 0
            if char == "\r" and index + 1 < len(text) and text[index + 1] == "\n":
                index += 1
        elif char == '"':
            if state != 0:
                raise ValueError()
            touched = True
            state = 2
        else:
            if state == 3:
                raise ValueError()
            touched = True
            state = 1
            field.append(char)
        if len(field) > 65_536:
            raise ValueError()
        index += 1

    if state == 2:
        raise ValueError()
    if touched:
        finish_row()
    return rows
