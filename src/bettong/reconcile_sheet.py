"""Read a deliberately restricted, text-only XLSX worksheet projection."""

import io
import re
import xml.etree.ElementTree as ET

_PARTS = {
    "[Content_Types].xml",
    "_rels/.rels",
    "xl/workbook.xml",
    "xl/_rels/workbook.xml.rels",
    "xl/worksheets/sheet1.xml",
}
_NAMESPACE_BASE = r"https?://[A-Za-z0-9.-]{1,120}/"
_RANGE = re.compile(r"A1:([A-Z]{1,3})([1-9][0-9]{0,5})\Z")
_LIMIT = 2 * 1024 * 1024
_MAX_CELLS = 10000


def _tag(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


def _parse(data: bytes) -> ET.Element:
    if len(data) > _LIMIT or b"\x00" in data or b"<!" in data or b"&" in data or b"\r" in data:
        raise ValueError("unsupported XML")
    try:
        text = data.decode("utf-8")
        text = re.sub(
            r'^<\?xml version=["\']1\.0["\'](?: encoding=["\']UTF-8["\'])?\s*\?>', "", text, count=1
        )
        if "<?" in text:
            raise ValueError("unsupported processing instruction")
        # A dense sheet has three elements per cell, up to one row per cell,
        # and the worksheet and sheetData containers. Bound the tree as it grows.
        parser = ET.iterparse(io.StringIO(text), events=("start", "end"))
        _, root = next(parser)
        count = depth = 1
        for event, _ in parser:
            if event == "start":
                count += 1
                depth += 1
                if count > 4 * _MAX_CELLS + 2 or depth > 8:
                    raise ValueError("XML complexity limit")
            else:
                depth -= 1
        return root
    except (UnicodeError, ET.ParseError, ValueError) as exc:
        raise ValueError("invalid XML") from exc


def _node(node: ET.Element, tag: str, attrs: dict[str, str]) -> None:
    if node.tag != tag or node.attrib != attrs or (node.tail and not node.tail.isspace()):
        raise ValueError("unsupported XML element")


def _container(node: ET.Element, tag: str, attrs: dict[str, str]) -> None:
    _node(node, tag, attrs)
    if node.text and not node.text.isspace():
        raise ValueError("unexpected XML text")


def _relationships(root: ET.Element, relation_type: str, target: str, package: str, document: str) -> str:
    _container(root, _tag(package, "Relationships"), {})
    if len(root) != 1:
        raise ValueError("unsupported relationships")
    relation = root[0]
    rid = relation.get("Id", "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", rid):
        raise ValueError("invalid relationship id")
    _container(
        relation,
        _tag(package, "Relationship"),
        {
            "Id": rid,
            "Type": document + "/" + relation_type,
            "Target": target,
        },
    )
    if len(relation):
        raise ValueError("unsupported relationship")
    return rid


def _content_types(root: ET.Element, types: str) -> None:
    _container(root, _tag(types, "Types"), {})
    expected = {
        (
            _tag(types, "Default"),
            "Extension",
            "rels",
            "application/vnd.openxmlformats-package.relationships+xml",
        ),
        (_tag(types, "Default"), "Extension", "xml", "application/xml"),
        (
            _tag(types, "Override"),
            "PartName",
            "/xl/workbook.xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        ),
        (
            _tag(types, "Override"),
            "PartName",
            "/xl/worksheets/sheet1.xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
        ),
    }
    actual = set()
    for child in root:
        if len(child) or len(child.attrib) != 2 or "ContentType" not in child.attrib:
            raise ValueError("unsupported content type")
        key = "Extension" if child.tag == _tag(types, "Default") else "PartName"
        value = child.get(key)
        if value is None:
            raise ValueError("unsupported content type")
        _container(child, child.tag, {key: value, "ContentType": child.attrib["ContentType"]})
        actual.add((child.tag, key, value, child.attrib["ContentType"]))
    if len(root) != len(expected) or actual != expected:
        raise ValueError("unsupported content types")


def _column(number: int) -> str:
    result = ""
    while number:
        number, digit = divmod(number - 1, 26)
        result = chr(65 + digit) + result
    return result


def read_sheet(parts: dict[str, bytes], sheet: str, area: str, namespace: str) -> list[list[str]]:
    """Return a dense inline-text rectangle from a narrow XLSX part map.

    Raise ValueError for unsupported structures, encodings, cells, or bounds.
    Only the five essential parts are accepted, without optional workbook features.
    """
    # Match the supplied schema identifiers locally. Never resolve a namespace.
    if not re.fullmatch(_NAMESPACE_BASE, namespace):
        raise ValueError("invalid namespace base")
    main = namespace + "spreadsheetml/2006/main"
    document = namespace + "officeDocument/2006/relationships"
    package = namespace + "package/2006/relationships"
    types = namespace + "package/2006/content-types"
    match = _RANGE.fullmatch(area)
    if (
        match is None
        or set(parts) != _PARTS
        or sum(map(len, parts.values())) > _LIMIT
        or re.search(r"_x[0-9a-f]{4}_", sheet, re.IGNORECASE)
    ):
        raise ValueError("unsupported workbook or range")
    cols = 0
    for char in match[1]:
        cols = cols * 26 + ord(char) - 64
    rows = int(match[2])
    if cols > 26 or rows * cols > _MAX_CELLS:
        raise ValueError("worksheet too large")
    _content_types(_parse(parts["[Content_Types].xml"]), types)
    _relationships(_parse(parts["_rels/.rels"]), "officeDocument", "xl/workbook.xml", package, document)
    rid = _relationships(
        _parse(parts["xl/_rels/workbook.xml.rels"]), "worksheet", "worksheets/sheet1.xml", package, document
    )
    book = _parse(parts["xl/workbook.xml"])
    _container(book, _tag(main, "workbook"), {})
    if len(book) != 1:
        raise ValueError("unsupported workbook")
    sheets = book[0]
    _container(sheets, _tag(main, "sheets"), {})
    if len(sheets) != 1:
        raise ValueError("unsupported sheets")
    item = sheets[0]
    _container(item, _tag(main, "sheet"), {"name": sheet, "sheetId": "1", _tag(document, "id"): rid})
    if len(item):
        raise ValueError("unsupported sheet")
    root = _parse(parts["xl/worksheets/sheet1.xml"])
    _container(root, _tag(main, "worksheet"), {})
    if len(root) != 1:
        raise ValueError("unsupported worksheet")
    data = root[0]
    _container(data, _tag(main, "sheetData"), {})
    if len(data) != rows:
        raise ValueError("worksheet row count mismatch")
    result = []
    for row_number, row in enumerate(data, 1):
        _container(row, _tag(main, "row"), {"r": str(row_number)})
        if len(row) != cols:
            raise ValueError("worksheet column count mismatch")
        values = []
        for col_number, cell in enumerate(row, 1):
            _container(cell, _tag(main, "c"), {"r": f"{_column(col_number)}{row_number}", "t": "inlineStr"})
            if len(cell) != 1:
                raise ValueError("unsupported cell")
            inline = cell[0]
            _container(inline, _tag(main, "is"), {})
            if len(inline) != 1:
                raise ValueError("unsupported inline text")
            text = inline[0]
            _node(text, _tag(main, "t"), {})
            if len(text):
                raise ValueError("unsupported inline text")
            value = text.text or ""
            if value != value.strip() or re.search(r"_x[0-9a-f]{4}_", value, re.IGNORECASE):
                raise ValueError("ambiguous inline text")
            values.append(value)
        result.append(values)
    return result
