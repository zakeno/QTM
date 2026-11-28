"""Builders for synthetic drawings, so tests do not depend on client PDFs."""
from __future__ import annotations

import pymupdf

from qtm.pdf_source import Span

A1_PT = (2384.0, 1684.0)  # 841 x 594 mm, landscape as displayed


def span(text: str, x0: float, y0: float, w: float | None = None, h: float = 9.0,
         size: float = 8.0, font: str = "Test") -> Span:
    w = w if w is not None else 5.0 * len(text)
    return Span(text, (x0, y0, x0 + w, y0 + h), size, font)


def stronghold_spans(number="S6.02", rev="2", title=("LEVEL 1 SLAB", "GENERAL ARRANGEMENT PLAN"),
                     scale="1:100 @A1", schedule=("1", "2"), rdr_number=None) -> list[Span]:
    """Title block laid out like the Stronghold A1 template (sheet coordinates)."""
    s = [
        span("Drawing Number", 2151, 1584), span(number, 2164, 1606, h=20, size=20),
        span("Revision", 2238, 1584), span(rev, 2270, 1606, w=10, h=20, size=20),
        span("Project Number", 2061, 1584), span("SH25553", 2062, 1606, h=20, size=20),
        span("Scale", 2194, 1546), span(scale, 2222, 1559, h=14, size=13),
        span("Drawing Title", 2062, 311),
        span("Status", 2062, 1449), span("FOR CO-ORDINATION", 2118, 1471, h=20),
        span("Drawing No:", 224, 137, h=7), span(rdr_number or number, 273, 153, w=17, h=7),
        span("Revision Schedule", 2061, 1170),
    ]
    for i, line in enumerate(title):
        s.append(span(line, 2080, 359 + 21 * i, h=20, size=19))
    for i, r in enumerate(schedule):
        y = 1195 + 12.5 * i
        s += [span(r, 2065, y, w=4, h=8), span("ISSUED FOR INFORMATION", 2081, y, h=8),
              span(f"0{i + 1}.04.2026", 2277, y, w=34, h=8)]
    return s


def ruler_geometry(origin=(2327.0, 1644.4), pt_per_mm=72 / 25.4, label_x=2335.0):
    """A vertical 0-50 mm print ruler: labels plus tick segments, at a given print factor."""
    from qtm.pdf_source import Segment
    spans, segs = [], []
    for v in range(0, 60, 10):
        y = origin[1] - v * pt_per_mm
        spans.append(Span(str(v), (label_x, y - 3, label_x + 11, y + 3), 11.2, "Test"))
        segs.append(Segment(origin[0] - 3, y, origin[0] + 3, y, 0.6))
    return spans, segs


def write_rotated_sheet(path, spans: list[Span], segments=(), rects=(), rotation=270) -> None:
    """Write a one-page A1 PDF whose page is stored rotated (as CAD exports often are).
    Coordinates given are sheet (display) coordinates."""
    doc = pymupdf.open()
    w, h = A1_PT
    page = doc.new_page(width=h, height=w) if rotation in (90, 270) else doc.new_page(width=w, height=h)
    page.set_rotation(rotation)
    D = page.derotation_matrix
    for s in spans:
        # baseline at the bottom of the bbox
        page.insert_text(pymupdf.Point(s.bbox[0], s.bbox[3] - 2) * D, s.text, fontsize=s.size * 0.8,
                         rotate=rotation)
    for g in segments:
        page.draw_line(pymupdf.Point(g.x0, g.y0) * D, pymupdf.Point(g.x1, g.y1) * D, width=g.width or 0.5)
    for r in rects:
        page.draw_rect(pymupdf.Rect(r) * D, color=(0, 0, 0), width=0.3)
    doc.save(str(path))
