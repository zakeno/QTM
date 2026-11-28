"""Read text that CAD exported as line strokes (AutoCAD SHX fonts).

On these structural PDFs every letter of every tag, dimension and note is a
small stroked path, one path per character, and the same character is always
drawn with exactly the same strokes. So instead of guessing letters from
pixels on every sheet, the reader:

1. collects glyph paths (small, all straight segments),
2. groups them into words (same pen, same text height, side by side, either
   horizontal or turned 90 degrees),
3. turns each word upright and describes every glyph by its strokes relative
   to the text height (its "shape key"),
4. learns which character each shape key is by reading rendered words with
   Tesseract (offline) and voting over every occurrence, so one misread word
   cannot teach it a wrong letter,
5. reads every word from the learned alphabet. A shape it has not learned is
   shown as '?', never guessed.

The alphabet is kept in a JSON file so it can be reviewed and reused on the
next drawing set from the same office.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .pdf_source import VectorPath

MAX_GLYPH_PT = 14.0       # a character is smaller than this on the sheet (5 mm)
MIN_GLYPH_PT = 0.8
KEY_DECIMALS = 2          # stroke ends kept to 1/100 of the text height
SAME_SHAPE = 0.03         # two shapes are the same character if every stroke end is this close (float noise only)


@dataclass
class Glyph:
    segs: list[tuple[float, float, float, float]]
    bbox: tuple[float, float, float, float]
    pen: float

    @property
    def cx(self):
        return (self.bbox[0] + self.bbox[2]) / 2

    @property
    def cy(self):
        return (self.bbox[1] + self.bbox[3]) / 2

    @property
    def w(self):
        return self.bbox[2] - self.bbox[0]

    @property
    def h(self):
        return self.bbox[3] - self.bbox[1]


@dataclass
class Word:
    glyphs: list[Glyph]
    orientation: str                       # "h" (left to right), "up" (bottom to top), "down" (top to bottom)
    height: float                          # text height on the sheet (pt)
    keys: list[tuple] = field(default_factory=list)
    text: str = ""

    @property
    def bbox(self):
        xs = [g.bbox[0] for g in self.glyphs] + [g.bbox[2] for g in self.glyphs]
        ys = [g.bbox[1] for g in self.glyphs] + [g.bbox[3] for g in self.glyphs]
        return (min(xs), min(ys), max(xs), max(ys))

    @property
    def centre(self):
        b = self.bbox
        return ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)


def _touch(a, b, tol=0.3) -> bool:
    return a[0] <= b[2] + tol and b[0] <= a[2] + tol and a[1] <= b[3] + tol and b[1] <= a[3] + tol


def glyphs_from_paths(paths: list[VectorPath], zone=None) -> list[Glyph]:
    """Small all-straight stroke paths. Some characters (E, T, F) are exported as several
    consecutive paths that touch; those pieces are joined into one glyph."""
    out: list[Glyph] = []
    prev_seq = None
    for p in sorted(paths, key=lambda p: p.seq):
        if p.kind != "s" or not p.items or any(it.op != "l" for it in p.items):
            prev_seq = None
            continue
        x0, y0, x1, y1 = p.bbox
        if max(x1 - x0, y1 - y0) > MAX_GLYPH_PT:
            prev_seq = None
            continue
        if zone and not (zone[0] <= x0 and x1 <= zone[2] and zone[1] <= y0 and y1 <= zone[3]):
            prev_seq = None
            continue
        segs = [(it.points[0][0], it.points[0][1], it.points[1][0], it.points[1][1]) for it in p.items]
        pen = round(p.width or 0, 2)
        last = out[-1] if out else None
        if last and prev_seq == p.seq - 1 and last.pen == pen and _touch(last.bbox, p.bbox):
            b = last.bbox
            last.segs.extend(segs)
            last.bbox = (min(b[0], x0), min(b[1], y0), max(b[2], x1), max(b[3], y1))
        else:
            out.append(Glyph(segs, (x0, y0, x1, y1), pen))
        prev_seq = p.seq
    return [g for g in out if max(g.w, g.h) >= MIN_GLYPH_PT]


def _upright(g: Glyph, orientation: str, ref):
    """Glyph strokes in an upright frame: x along the reading direction, y down, origin at the word's
    top-left (ref = (x, y) of the word's start corner on the sheet)."""
    out = []
    for x0, y0, x1, y1 in g.segs:
        pts = []
        for x, y in ((x0, y0), (x1, y1)):
            if orientation == "h":
                pts.append((x - ref[0], y - ref[1]))
            elif orientation == "up":       # reading bottom to top: turn the sheet clockwise
                pts.append((ref[1] - y, x - ref[0]))
            else:                           # "down": reading top to bottom
                pts.append((y - ref[1], ref[0] - x))
        out.append(pts)
    return out


def _key(strokes, height: float) -> tuple:
    """Shape key: strokes relative to the glyph's own left edge and the word's top, in text heights."""
    left = min(min(a[0], b[0]) for a, b in strokes)
    segs = set()
    for a, b in strokes:
        u = (round((a[0] - left) / height, KEY_DECIMALS), round(a[1] / height, KEY_DECIMALS))
        v = (round((b[0] - left) / height, KEY_DECIMALS), round(b[1] / height, KEY_DECIMALS))
        if u != v:
            segs.add(tuple(sorted((u, v))))
    return tuple(sorted(segs))


def _chains(glyphs: list[Glyph], idx: list[int], orient: str) -> list[list[int]]:
    """Chains of glyphs that read side by side along one axis (orient "h" = x, "v" = y)."""
    def along(g):
        return (g.bbox[0], g.bbox[2]) if orient == "h" else (g.bbox[1], g.bbox[3])

    def across(g):
        return (g.bbox[1], g.bbox[3]) if orient == "h" else (g.bbox[0], g.bbox[2])
    free = sorted(idx, key=lambda i: along(glyphs[i])[0])
    nxt: dict[int, int] = {}
    taken: set[int] = set()
    for pos, i in enumerate(free):
        ai, ci = along(glyphs[i]), across(glyphs[i])
        hi = ci[1] - ci[0]
        if hi <= 0:
            continue
        for j in free[pos + 1:]:
            aj, cj = along(glyphs[j]), across(glyphs[j])
            hj = cj[1] - cj[0]
            gap = aj[0] - ai[1]
            if gap > 0.9 * hi:
                break
            if j in taken or hj <= 0 or gap < -0.3 * hi:
                continue
            overlap = min(ci[1], cj[1]) - max(ci[0], cj[0])
            same_line = (abs(ci[0] - cj[0]) <= 0.15 * hi and abs(ci[1] - cj[1]) <= 0.15 * hi) or \
                        (overlap > 0 and min(hi, hj) < 0.6 * max(hi, hj) and ci[0] - 0.1 * hi <= cj[0] and cj[1] <= ci[1] + 0.1 * hi)
            if same_line:
                nxt[i] = j
                taken.add(j)
                break
    out = []
    for start in free:
        if start in taken:
            continue
        chain = [start]
        while chain[-1] in nxt:
            chain.append(nxt[chain[-1]])
        out.append(chain)
    return out


def same_shape(a: tuple, b: tuple, tol: float = SAME_SHAPE) -> bool:
    if len(a) != len(b):
        return False

    def near(s, t):
        return max(abs(s[0][0] - t[0][0]), abs(s[0][1] - t[0][1]), abs(s[1][0] - t[1][0]),
                   abs(s[1][1] - t[1][1])) <= tol
    return all(any(near(s, t) for t in b) for s in a) and all(any(near(t, s) for s in a) for t in b)


def group_words(glyphs: list[Glyph]) -> list[Word]:
    """Chain glyphs of the same pen into words, horizontally or turned 90 degrees. Where a glyph
    could belong to both, the longer chain wins. Runs of single strokes (dashed lines) are dropped."""
    by_pen: dict[float, list[int]] = defaultdict(list)
    for i, g in enumerate(glyphs):
        by_pen[g.pen].append(i)
    words: list[Word] = []
    for pen, idx in by_pen.items():
        cands = [(c, "h") for c in _chains(glyphs, idx, "h")] + \
                [(c, "v") for c in _chains(glyphs, idx, "v") if len(c) >= 2]
        cands.sort(key=lambda t: (-len(t[0]), t[1] != "h"))
        used: set[int] = set()
        for chain, orient in cands:
            if used.intersection(chain):
                continue
            gs = [glyphs[c] for c in chain]
            if all(len(g.segs) == 1 for g in gs) and len(gs) > 1:
                continue                         # a dashed line, not text
            height = max((g.h if orient == "h" else g.w) for g in gs)
            if height <= 0:
                continue
            words.append(Word(gs, orient, height))
            used.update(chain)
    return words


def _ref(w: Word, orientation: str):
    """The word's top-left corner in reading frame, as a sheet point."""
    if orientation == "h":
        return (min(g.bbox[0] for g in w.glyphs), min(g.bbox[1] for g in w.glyphs))
    if orientation == "up":
        return (min(g.bbox[0] for g in w.glyphs), max(g.bbox[3] for g in w.glyphs))
    return (max(g.bbox[2] for g in w.glyphs), min(g.bbox[1] for g in w.glyphs))


def word_keys(w: Word, orientation: str) -> list[tuple]:
    gs = sorted(w.glyphs, key=_reading_order(orientation))
    ref = _ref(w, orientation)
    return [_key(_upright(g, orientation, ref), w.height) for g in gs]


def render_word(w: Word, orientation: str, px_height: int = 40):
    """Draw a word's strokes upright, black on white, for Tesseract."""
    from PIL import Image, ImageDraw
    ref = _ref(w, orientation)
    strokes = [s for g in w.glyphs for s in _upright(g, orientation, ref)]
    sc = px_height / w.height
    xs = [p[0] for s in strokes for p in s]
    ys = [p[1] for s in strokes for p in s]
    m = px_height // 2
    W = int((max(xs) - min(xs)) * sc) + 2 * m
    H = int((max(ys) - min(ys)) * sc) + 2 * m
    img = Image.new("L", (max(W, 10), max(H, 10)), 255)
    d = ImageDraw.Draw(img)
    for a, b in strokes:
        d.line([((a[0] - min(xs)) * sc + m, (a[1] - min(ys)) * sc + m),
                ((b[0] - min(xs)) * sc + m, (b[1] - min(ys)) * sc + m)], fill=0, width=max(2, px_height // 12))
    return img


OCR_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.,-+/()@:%&=#"


def ocr_word(img) -> str:
    import pytesseract
    cfg = f"--psm 7 -c tessedit_char_whitelist={OCR_CHARS}"
    return pytesseract.image_to_string(img, config=cfg).strip().replace(" ", "")


@dataclass
class Alphabet:
    chars: dict[tuple, str] = field(default_factory=dict)     # shape key -> character
    votes: dict[tuple, dict] = field(default_factory=dict)    # shape key -> {char: count}

    def canon(self, key: tuple) -> tuple:
        """The known shape this key is a copy of (the same strokes, give or take float noise)."""
        if key in self.chars or key in self.votes:
            return key
        for k in list(self.chars) + list(self.votes):
            if same_shape(k, key):
                return k
        return key

    def char(self, key: tuple) -> str | None:
        return self.chars.get(self.canon(key))

    def read(self, keys: list[tuple]) -> str:
        return "".join(self.char(k) or "?" for k in keys)

    def hits(self, keys: list[tuple]) -> int:
        return sum(1 for k in keys if self.char(k))

    def save(self, path: Path) -> None:
        data = [{"key": [list(map(list, s)) for s in k], "char": self.chars.get(k), "votes": self.votes.get(k, {})}
                for k in set(self.chars) | set(self.votes)]
        path.write_text(json.dumps(data))

    @classmethod
    def load(cls, path: Path) -> "Alphabet":
        a = cls()
        if path.exists():
            for e in json.loads(path.read_text()):
                k = tuple(tuple(tuple(p) for p in s) for s in e["key"])
                if e["char"]:
                    a.chars[k] = e["char"]
                a.votes[k] = e["votes"]
        return a


def _canon_in(known: dict, key: tuple) -> tuple:
    if key in known:
        return key
    return next((k for k in known if same_shape(k, key)), key)


def _reading_order(orientation: str):
    return {"h": lambda g: g.bbox[0], "up": lambda g: -g.bbox[3], "down": lambda g: g.bbox[1]}[orientation]


def _learn_frame(w: Word) -> str:
    # drafting rule: turned text reads from the bottom of the sheet up
    return "h" if w.orientation == "h" else "up"


def render_key(key: tuple, px_height: int = 48, width: int = 4):
    """A shape drawn from its key (strokes in text heights), with a margin, for Tesseract."""
    from PIL import Image, ImageDraw
    xs = [p[0] for s in key for p in s] or [0]
    o = px_height * 0.4
    img = Image.new("L", (int(max(xs) * px_height + 2 * o) + 1, int(px_height + 2 * o) + 1), 255)
    d = ImageDraw.Draw(img)
    for a, b in key:
        d.line([(o + a[0] * px_height, o + a[1] * px_height), (o + b[0] * px_height, o + b[1] * px_height)],
               fill=0, width=width)
    return img


GLYPH_RENDERS = ((32, 4), (32, 6), (48, 4), (48, 6))   # (pixel height, stroke width) for single-shape reads


def learn(words: list[Word], alphabet: Alphabet, glyph_agree: int = 3, min_votes: int = 3,
          margin: float = 2.0) -> Alphabet:
    """Teach the alphabet which character each stroke shape is.

    Each shape found in a word of two or more glyphs is drawn on its own from its strokes in
    four ways (two sizes, two pen widths) and read by Tesseract as a single character. When
    glyph_agree of the four agree, the shape is settled. Whole-word readings are much less
    reliable for look-alikes (Tesseract reads this office's 5 as 9 and its 3 as 5 inside words),
    so they only settle shapes the single reads could not, needing min_votes and a margin over
    the next character. Unsettled shapes read as '?'. Every vote stays in alphabet.votes."""
    shapes: dict[tuple, None] = {}
    word_votes: dict[tuple, Counter] = defaultdict(Counter)
    for w in words:
        if len(w.glyphs) < 2:
            continue
        frame = _learn_frame(w)
        keys = [_canon_in(shapes, alphabet.canon(k)) for k in word_keys(w, frame)]
        for k in keys:
            shapes.setdefault(k, None)
        if all(alphabet.char(k) for k in keys):
            continue
        text = ocr_word(render_word(w, frame))
        if len(text) == len(keys):
            for k, ch in zip(keys, text):
                word_votes[k][ch] += 1
    import pytesseract
    cfg = f"--psm 10 -c tessedit_char_whitelist={OCR_CHARS}"
    for k in shapes:
        if alphabet.chars.get(k):
            continue
        reads = Counter()
        for px, width in GLYPH_RENDERS:
            r = pytesseract.image_to_string(render_key(k, px, width), config=cfg).strip()
            if len(r) == 1:
                reads[r] += 1
        votes = {f"glyph:{c}": n for c, n in reads.items()}
        votes.update({f"word:{c}": n for c, n in word_votes[k].items()})
        alphabet.votes[k] = votes
        if reads and reads.most_common(1)[0][1] >= glyph_agree:
            alphabet.chars[k] = reads.most_common(1)[0][0]
            continue
        top = word_votes[k].most_common(2)
        if top:
            ch, n = top[0]
            second = top[1][1] if len(top) > 1 else 0
            if n >= min_votes and n >= margin * second and (not reads or ch in reads):
                alphabet.chars[k] = ch
    return alphabet


def read_words(words: list[Word], alphabet: Alphabet) -> list[Word]:
    """Read every word from the alphabet; a turned word is read in the direction that knows more shapes."""
    for w in words:
        if w.orientation == "h":
            w.keys = word_keys(w, "h")
        else:
            up, down = word_keys(w, "up"), word_keys(w, "down")
            # turned text reads bottom to top unless the other way reads clearly better
            if alphabet.hits(up) * 2 >= len(up) or alphabet.hits(up) >= alphabet.hits(down):
                w.orientation, w.keys = "up", up
            else:
                w.orientation, w.keys = "down", down
        w.text = alphabet.read(w.keys)
    return words
