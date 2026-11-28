"""Read-only access to source PDFs, normalised to *sheet coordinates*.

Sheet coordinates: PDF points (1/72 inch on the printed sheet), origin at the
top-left of the sheet as displayed, x to the right, y down. Page rotation is
applied, so every sheet in a package uses the same frame regardless of how the
CAD export rotated its pages.

Source documents are never modified: they are opened from bytes and a SHA-256
of the file is recorded so every extracted fact traces back to an exact file.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import pymupdf

PT_TO_MM = 25.4 / 72.0


@dataclass(frozen=True)
class Span:
    """One run of real (extractable) text."""
    text: str
    bbox: tuple[float, float, float, float]  # sheet coords
    size: float
    font: str

    @property
    def cx(self) -> float:
        return (self.bbox[0] + self.bbox[2]) / 2

    @property
    def cy(self) -> float:
        return (self.bbox[1] + self.bbox[3]) / 2


@dataclass(frozen=True)
class PathItem:
    op: str                          # 'l' line, 'c' bezier, 're' rect, 'qu' quad
    points: tuple[tuple[float, float], ...]  # sheet coords


@dataclass(frozen=True)
class VectorPath:
    seq: int                         # order on the page
    kind: str                        # 's' stroke, 'f' fill, 'fs' both
    stroke_color: tuple[float, ...] | None
    fill_color: tuple[float, ...] | None
    width: float | None
    dashes: str | None
    bbox: tuple[float, float, float, float]
    items: tuple[PathItem, ...]


@dataclass(frozen=True)
class Segment:
    """A straight stroked line, the basic unit for measurement."""
    x0: float
    y0: float
    x1: float
    y1: float
    width: float | None = None
    path_seq: int | None = None

    @property
    def length(self) -> float:
        return ((self.x1 - self.x0) ** 2 + (self.y1 - self.y0) ** 2) ** 0.5

    @property
    def mid(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2)


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_readonly(path: str | Path) -> pymupdf.Document:
    """Open from bytes so nothing can ever be written back to the source file."""
    data = Path(path).read_bytes()
    return pymupdf.open(stream=data, filetype="pdf")


class DocumentChanged(Exception):
    """The file on disk is not the file that was ingested."""


def open_verified(path: str | Path, sha256: str) -> pymupdf.Document:
    """Open read-only, but only if the bytes still match the fingerprint taken at ingest.
    The hash is taken from the same bytes that are opened, so nothing can change in between."""
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise DocumentChanged(f"{Path(path).name} cannot be read ({e.strerror}); re-ingest it") from e
    if hashlib.sha256(data).hexdigest() != sha256:
        raise DocumentChanged(f"{Path(path).name} has changed since it was ingested (fingerprint differs); re-ingest it")
    return pymupdf.open(stream=data, filetype="pdf")


def _rect_tuple(r: pymupdf.Rect) -> tuple[float, float, float, float]:
    r = pymupdf.Rect(r)
    r.normalize()
    return (r.x0, r.y0, r.x1, r.y1)


def extract_spans(page: pymupdf.Page) -> list[Span]:
    m = page.rotation_matrix
    spans: list[Span] = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            for s in line["spans"]:
                text = s["text"].strip()
                if not text:
                    continue
                spans.append(Span(text=text, bbox=_rect_tuple(pymupdf.Rect(s["bbox"]) * m),
                                  size=round(float(s["size"]), 2), font=s["font"]))
    return spans


def extract_paths(page: pymupdf.Page) -> list[VectorPath]:
    m = page.rotation_matrix
    out: list[VectorPath] = []
    for seq, d in enumerate(page.get_drawings()):
        items: list[PathItem] = []
        for it in d["items"]:
            op = it[0]
            if op == "l":
                pts = (it[1] * m, it[2] * m)
            elif op == "c":
                pts = tuple(p * m for p in it[1:5])
            elif op == "re":
                q = pymupdf.Rect(it[1]).quad * m
                pts = (q.ul, q.ur, q.lr, q.ll)
            elif op == "qu":
                q = it[1] * m
                pts = (q.ul, q.ur, q.lr, q.ll)
            else:  # unknown operator: keep a trace rather than drop silently
                pts = ()
            items.append(PathItem(op=op, points=tuple((float(p.x), float(p.y)) for p in pts)))
        out.append(VectorPath(
            seq=seq,
            kind=d.get("type") or "",
            stroke_color=tuple(d["color"]) if d.get("color") else None,
            fill_color=tuple(d["fill"]) if d.get("fill") else None,
            width=d.get("width"),
            dashes=d.get("dashes"),
            bbox=_rect_tuple(pymupdf.Rect(d["rect"]) * m),
            items=tuple(items),
        ))
    return out


def stroked_segments(paths: list[VectorPath]) -> list[Segment]:
    """Straight stroked lines (including rectangle edges) from extracted paths."""
    segs: list[Segment] = []
    for p in paths:
        if "s" not in p.kind:
            continue
        for it in p.items:
            if it.op == "l":
                (x0, y0), (x1, y1) = it.points
                segs.append(Segment(x0, y0, x1, y1, p.width, p.seq))
            elif it.op in ("re", "qu"):
                pts = list(it.points)
                for a, b in zip(pts, pts[1:] + pts[:1]):
                    segs.append(Segment(a[0], a[1], b[0], b[1], p.width, p.seq))
    return segs


def sheet_size_pt(page: pymupdf.Page) -> tuple[float, float]:
    r = page.rect  # already rotation-aware
    return (float(r.width), float(r.height))
