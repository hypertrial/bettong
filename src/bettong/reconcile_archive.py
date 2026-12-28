"""Bounded decoding of local reconciliation input containers.

ZIP accepts flat text files using stored or deflate compression, without extra
fields, comments, data descriptors, ZIP64, or archive prefixes.
"""

import re
import stat
import struct
import zlib

_LIMIT = 2 * 1024 * 1024
_MEMBERS = 32
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:csv|tsv|json|jsonl)\Z")


def _name(name: str) -> bool:
    return bool(_NAME.fullmatch(name)) and ".." not in name


def _inflate(data: bytes, window: int, limit: int) -> bytes:
    try:
        decoder = zlib.decompressobj(window)
        result = decoder.decompress(data, limit + 1)
        if len(result) > limit or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("invalid or oversized compressed stream")
        return result
    except zlib.error as exc:
        raise ValueError("invalid compressed stream") from exc


def _text_payload(content: bytes) -> bytes:
    # A text suffix alone cannot rule out a nested container in an unselected member.
    if b"\x00" in content or content.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b")):
        raise ValueError("binary or nested payload")
    content.decode("utf-8")
    return content


def unpack(raw: bytes, kind: str, member: str | None) -> bytes:
    """Decode a bounded gzip stream or one named member of a bounded ZIP archive.

    Raise ValueError for unsupported, unsafe, malformed, or oversized input.
    ZIP members are all checked, including members other than the selected one.
    """
    if len(raw) > _LIMIT:
        raise ValueError("container too large")
    if kind == "gz" and member is None:
        return _text_payload(_inflate(raw, 31, min(_LIMIT, len(raw) * 100)))
    if kind != "zip" or member is None or not _name(member):
        raise ValueError("unsupported container or member")
    return _unzip(raw, member)[member]


_SHEET_PARTS = {
    "[Content_Types].xml",
    "_rels/.rels",
    "xl/workbook.xml",
    "xl/_rels/workbook.xml.rels",
    "xl/worksheets/sheet1.xml",
}


def sheet_parts(raw: bytes) -> dict[str, bytes]:
    """Accept only the minimal workbook layout with no optional binary parts."""
    if len(raw) > _LIMIT:
        raise ValueError("workbook too large")
    return _unzip(raw, None)


def _unzip(raw: bytes, selected: str | None) -> dict[str, bytes]:
    # The fixed-size end record must be last; comments and trailing data are forbidden.
    if len(raw) < 22:
        raise ValueError("missing ZIP end record")
    end = struct.unpack_from("<4s4H2LH", raw, len(raw) - 22)
    sig, disk, directory_disk, disk_count, count, size, offset, comment = end
    if (
        sig != b"PK\x05\x06"
        or disk != 0
        or directory_disk != 0
        or disk_count != count
        or not 1 <= count <= _MEMBERS
        or comment != 0
        or offset + size != len(raw) - 22
    ):
        raise ValueError("invalid ZIP directory")
    position = offset
    entries: list[tuple[int, int, int, int, int, int, bytes]] = []
    names: set[str] = set()
    total = 0
    for _ in range(count):
        if position + 46 > offset + size:
            raise ValueError("truncated ZIP directory")
        fields = struct.unpack_from("<4s6H3L5H2L", raw, position)
        (
            signature,
            _made,
            needed,
            flags,
            method,
            mtime,
            mdate,
            crc,
            compressed,
            decoded,
            name_len,
            extra_len,
            comment_len,
            start_disk,
            internal,
            external,
            local_offset,
        ) = fields
        del needed, mtime, mdate, internal
        position += 46
        if (
            signature != b"PK\x01\x02"
            or position + name_len > offset + size
            or extra_len
            or comment_len
            or start_disk
            or flags & ~0x800
            or method not in (0, 8)
            or stat.S_IFMT(external >> 16) not in (0, stat.S_IFREG)
            or external & 0x10
        ):
            raise ValueError("unsupported ZIP entry")
        name_bytes = raw[position : position + name_len]
        position += name_len
        try:
            name = name_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError("unsupported ZIP name") from exc
        allowed = name in _SHEET_PARTS if selected is None else _name(name)
        if not allowed or name.casefold() in names:
            raise ValueError("unsafe or ambiguous ZIP name")
        names.add(name.casefold())
        total += decoded
        if total > _LIMIT or decoded > compressed * 100 or (method == 0 and decoded != compressed):
            raise ValueError("ZIP expansion limit exceeded")
        entries.append((local_offset, flags, method, crc, compressed, decoded, name_bytes))
    if position != offset + size or (selected is None and count != len(_SHEET_PARTS)):
        raise ValueError("invalid ZIP directory or missing member")
    # Requiring contiguous local entries also rejects overlaps, prefixes, and descriptors.
    cursor = 0
    result: dict[str, bytes] = {}
    for local_offset, flags, method, crc, compressed, decoded, name_bytes in sorted(entries):
        if local_offset != cursor or cursor + 30 > offset:
            raise ValueError("invalid ZIP local record")
        local = struct.unpack_from("<4s5H3L2H", raw, cursor)
        (
            signature,
            _needed,
            local_flags,
            local_method,
            _time,
            _date,
            local_crc,
            local_compressed,
            local_decoded,
            name_len,
            extra_len,
        ) = local
        cursor += 30
        if (
            signature != b"PK\x03\x04"
            or (local_flags, local_method, local_crc, local_compressed, local_decoded)
            != (flags, method, crc, compressed, decoded)
            or extra_len
            or name_len != len(name_bytes)
            or cursor + name_len + compressed > offset
            or raw[cursor : cursor + name_len] != name_bytes
        ):
            raise ValueError("inconsistent ZIP local record")
        cursor += name_len
        data = raw[cursor : cursor + compressed]
        cursor += compressed
        content = data if method == 0 else _inflate(data, -15, decoded)
        if len(content) != decoded or zlib.crc32(content) != crc:
            raise ValueError("invalid ZIP member content")
        _text_payload(content)
        name = name_bytes.decode("ascii")
        if selected is None or name == selected:
            result[name] = content
    if cursor != offset or not result:
        raise ValueError("invalid ZIP layout or member name")
    return result
