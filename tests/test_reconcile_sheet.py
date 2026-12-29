"""Synthetic cases for the narrow spreadsheet projection."""

import pytest

from bettong.reconcile_sheet import read_sheet

_BASE = "http://schemas.example/"
_MAIN = _BASE + "spreadsheetml/2006/main"
_DOC_REL = _BASE + "officeDocument/2006/relationships"
_PKG_REL = _BASE + "package/2006/relationships"
_TYPES = _BASE + "package/2006/content-types"


def workbook() -> dict[str, bytes]:
    return {
        "[Content_Types].xml": f'''<Types xmlns="{_TYPES}">
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Default Extension="xml" ContentType="application/xml"/>
          <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
          <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
        </Types>'''.encode(),
        "_rels/.rels": f'''<Relationships xmlns="{_PKG_REL}">
          <Relationship Id="r1" Type="{_DOC_REL}/officeDocument" Target="xl/workbook.xml"/>
        </Relationships>'''.encode(),
        "xl/workbook.xml": f'''<workbook xmlns="{_MAIN}" xmlns:r="{_DOC_REL}">
          <sheets><sheet name="Widgets" sheetId="1" r:id="r2"/></sheets>
        </workbook>'''.encode(),
        "xl/_rels/workbook.xml.rels": f'''<Relationships xmlns="{_PKG_REL}">
          <Relationship Id="r2" Type="{_DOC_REL}/worksheet" Target="worksheets/sheet1.xml"/>
        </Relationships>'''.encode(),
        "xl/worksheets/sheet1.xml": f'''<worksheet xmlns="{_MAIN}"><sheetData>
          <row r="1"><c r="A1" t="inlineStr"><is><t>Widget</t></is></c><c r="B1" t="inlineStr"><is><t>Color</t></is></c></row>
          <row r="2"><c r="A2" t="inlineStr"><is><t>Cog</t></is></c><c r="B2" t="inlineStr"><is><t>Blue</t></is></c></row>
        </sheetData></worksheet>'''.encode(),
    }


def test_dense_projection() -> None:
    assert read_sheet(workbook(), "Widgets", "A1:B2", _BASE) == [["Widget", "Color"], ["Cog", "Blue"]]
    parts = workbook()
    name = "xl/worksheets/sheet1.xml"
    parts[name] = parts[name].replace(b"<t>Blue</t>", b"<t/>")
    assert read_sheet(parts, "Widgets", "A1:B2", _BASE)[1][1] == ""


@pytest.mark.parametrize("area", ["B1:B2", "A1:B02", "A1:B3", "A1:A2", "A1:ZZZ999999", "A1", "a1:b2"])
def test_rejects_bad_area(area: str) -> None:
    with pytest.raises(ValueError):
        read_sheet(workbook(), "Widgets", area, _BASE)


@pytest.mark.parametrize(
    ("part", "old", "new"),
    [
        ("xl/workbook.xml", b'name="Widgets"', b'name="Other"'),
        ("xl/workbook.xml", b'sheetId="1"', b'sheetId="1" state="hidden"'),
        ("xl/_rels/workbook.xml.rels", b"worksheets/sheet1.xml", b"worksheets/sheet2.xml"),
        ("xl/_rels/workbook.xml.rels", b"Target=", b'TargetMode="External" Target='),
        ("xl/worksheets/sheet1.xml", b'<row r="1">', b'<row r="1" hidden="1">'),
        ("xl/worksheets/sheet1.xml", b'<c r="A1"', b'<c s="1" r="A1"'),
        ("xl/worksheets/sheet1.xml", b'<c r="A1"', b'<c r="A2"'),
        ("xl/worksheets/sheet1.xml", b"<t>Widget</t>", b"<f>1</f><t>Widget</t>"),
        ("xl/worksheets/sheet1.xml", b"<t>Widget</t>", b"<r><t>Widget</t></r>"),
        ("xl/worksheets/sheet1.xml", b"<t>Widget</t>", b"<t>_x0041_</t>"),
        ("xl/worksheets/sheet1.xml", b"<t>Widget</t>", b"<t> Widget</t>"),
        ("xl/worksheets/sheet1.xml", b"<t>Widget</t>", b"<t>A&amp;B</t>"),
        ("xl/worksheets/sheet1.xml", b"<sheetData>", b"<mergeCells/><sheetData>"),
        ("xl/worksheets/sheet1.xml", b"<sheetData>", b"<?ignored value?><sheetData>"),
        ("xl/worksheets/sheet1.xml", b"<sheetData>", b"<!DOCTYPE x><sheetData>"),
        ("[Content_Types].xml", b"application/xml", b"application/other"),
    ],
)
def test_rejects_unsupported_content(part: str, old: bytes, new: bytes) -> None:
    parts = workbook()
    assert old in parts[part]
    parts[part] = parts[part].replace(old, new, 1)
    with pytest.raises(ValueError):
        read_sheet(parts, "Widgets", "A1:B2", _BASE)


def test_rejects_extra_parts_and_oversize() -> None:
    parts = workbook()
    parts["xl/styles.xml"] = b""
    with pytest.raises(ValueError):
        read_sheet(parts, "Widgets", "A1:B2", _BASE)
    parts = workbook()
    parts["xl/workbook.xml"] += b" " * (2 * 1024 * 1024)
    with pytest.raises(ValueError):
        read_sheet(parts, "Widgets", "A1:B2", _BASE)


def test_cell_limit_includes_a_row_element_for_each_pair_of_cells() -> None:
    parts = workbook()
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>a</t></is></c>'
        f'<c r="B{n}" t="inlineStr"><is><t>b</t></is></c></row>'
        for n in range(1, 5001)
    )
    parts["xl/worksheets/sheet1.xml"] = (
        f'<worksheet xmlns="{_MAIN}"><sheetData>{rows}</sheetData></worksheet>'.encode()
    )
    assert len(read_sheet(parts, "Widgets", "A1:B5000", _BASE)) == 5000
    with pytest.raises(ValueError):
        read_sheet(parts, "Widgets", "A1:B5001", _BASE)
