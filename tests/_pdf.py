"""Minimal PDF documents for tests: one Helvetica line per string."""

from __future__ import annotations


def pdf(*pages: list[str]) -> bytes:
    """A PDF with one page per list; an empty list is a page without text,
    as a scan is."""
    objects: dict[int, str] = {
        1: "<< /Type /Catalog /Pages 2 0 R >>",
        3: (
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding << /Type /Encoding "
            "/BaseEncoding /WinAnsiEncoding /Differences [127 /uni25A1 129 /uniFFFD] >> >>"
        ),
    }
    kids: list[int] = []
    for index, lines in enumerate(pages):
        content_id, page_id = 4 + 2 * index, 5 + 2 * index
        shown = " ".join(f"({_escaped(line)}) Tj T*" for line in lines)
        content = f"BT /F1 11 Tf 14 TL 72 720 Td {shown} ET"
        objects[content_id] = (
            f"<< /Length {len(content.encode('latin-1'))} >>\n"
            f"stream\n{content}\nendstream"
        )
        objects[page_id] = (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
        )
        kids.append(page_id)
    objects[2] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{kid} 0 R' for kid in kids)}] "
        f"/Count {len(kids)} >>"
    )
    out = b"%PDF-1.4\n"
    offsets: dict[int, int] = {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n{objects[number]}\nendobj\n".encode("latin-1")
    size = max(objects) + 1
    xref = len(out)
    out += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
    for number in range(1, size):
        out += f"{offsets[number]:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


# Characters WinAnsi has no code for, drawn with the codes it leaves free.
_EXTRA_CODES = str.maketrans({"\u25a1": "\x7f", "\ufffd": "\x81"})


def _escaped(line: str) -> str:
    line = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return line.translate(_EXTRA_CODES)
