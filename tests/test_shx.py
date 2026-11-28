"""SHX stroke-text reader: grouping, turning words upright, and reading from a learned alphabet.

These use hand-drawn stroke letters, so no OCR is involved."""
from qtm.pdf_source import PathItem, VectorPath
from qtm.shx import Alphabet, glyphs_from_paths, group_words, read_words, word_keys

H = 7.0  # text height in pt
# letters as strokes in a 1 x 1 box (x right, y down), width 0.5
LETTERS = {
    "C": [((0.5, 0), (0, 0)), ((0, 0), (0, 1)), ((0, 1), (0.5, 1))],
    "W": [((0, 0), (0.1, 1)), ((0.1, 1), (0.25, 0.4)), ((0.25, 0.4), (0.4, 1)), ((0.4, 1), (0.5, 0))],
    "1": [((0.1, 0.2), (0.25, 0)), ((0.25, 0), (0.25, 1))],
    "2": [((0, 0), (0.5, 0)), ((0.5, 0), (0.5, 0.5)), ((0.5, 0.5), (0, 0.5)), ((0, 0.5), (0, 1)), ((0, 1), (0.5, 1))],
    "3": [((0, 0), (0.5, 0)), ((0.5, 0), (0.5, 1)), ((0.1, 0.5), (0.5, 0.5)), ((0, 1), (0.5, 1))],
    "4": [((0.35, 1), (0.35, 0)), ((0.35, 0), (0, 0.7)), ((0, 0.7), (0.5, 0.7))],
    "9": [((0.5, 0.5), (0, 0.5)), ((0, 0.5), (0, 0)), ((0, 0), (0.5, 0)), ((0.5, 0), (0.5, 1))],
}


def strokes(ch, x, y, turn=None, h=H):
    """Sheet strokes of a letter whose top-left is at (x, y). turn='up' draws it reading bottom to top."""
    out = []
    for (ax, ay), (bx, by) in LETTERS[ch]:
        pts = []
        for px, py in ((ax, ay), (bx, by)):
            if turn == "up":             # rotate 90 degrees anticlockwise about the start corner
                pts.append((x + py * h, y - px * h))
            else:
                pts.append((x + px * h, y + py * h))
        out.append(tuple(pts))
    return out


def path(seq, segs, pen=0.6):
    xs = [p[0] for s in segs for p in s]
    ys = [p[1] for s in segs for p in s]
    return VectorPath(seq, "s", (0, 0, 0), None, pen, None, (min(xs), min(ys), max(xs), max(ys)),
                      tuple(PathItem("l", s) for s in segs))


def word_paths(text, x, y, seq0=0, turn=None, pitch=0.75):
    out = []
    for i, ch in enumerate(text):
        if turn == "up":
            out.append(path(seq0 + i, strokes(ch, x, y - i * pitch * H, turn)))
        else:
            out.append(path(seq0 + i, strokes(ch, x + i * pitch * H, y)))
    return out


def alphabet_from(words_and_texts):
    a = Alphabet()
    for w, text, o in words_and_texts:
        for k, ch in zip(word_keys(w, o), text):
            a.chars[k] = ch
    return a


def test_words_are_grouped_and_dashed_lines_dropped():
    paths = word_paths("CW1", 100, 100) + word_paths("CW2", 200, 100, seq0=10)
    # a dashed line: single strokes in a row
    paths += [path(50 + i, [((300 + 4 * i, 50), (302 + 4 * i, 50))], 0.36) for i in range(10)]
    words = group_words(glyphs_from_paths(paths))
    assert sorted(len(w.glyphs) for w in words) == [3, 3]


def test_turned_word_reads_the_same_as_horizontal():
    flat = group_words(glyphs_from_paths(word_paths("CW1", 100, 100)))
    turned = group_words(glyphs_from_paths(word_paths("CW2", 300, 300, turn="up")))
    assert turned[0].orientation == "v"
    a = alphabet_from([(flat[0], "CW1", "h")])
    # the turned word's C and W have the same shape keys as the flat word's
    assert word_keys(turned[0], "up")[:2] == word_keys(flat[0], "h")[:2]
    read_words(turned, a)
    assert turned[0].orientation == "up"
    assert turned[0].text == "CW?"                      # 2 never learned: shown, not guessed


def test_letter_drawn_in_two_touching_paths_is_one_glyph():
    c = strokes("C", 100, 100)
    paths = [path(1, c[:1]), path(2, c[1:])] + [path(3, strokes("W", 100 + 0.75 * H, 100))]
    gl = glyphs_from_paths(paths)
    assert len(gl) == 2
    assert len(gl[0].segs) == 3


def test_alphabet_round_trip(tmp_path):
    w = group_words(glyphs_from_paths(word_paths("CW12", 100, 100)))[0]
    a = alphabet_from([(w, "CW12", "h")])
    a.save(tmp_path / "a.json")
    b = Alphabet.load(tmp_path / "a.json")
    assert b.read(word_keys(w, "h")) == "CW12"


def test_core_faces_named_from_tags_inside_the_shaft():
    from qtm.discover import name_faces
    paths = (word_paths("CW1", 100, 103) + word_paths("CW2", 100, 180, seq0=10)
             + word_paths("CW3", 82, 160, seq0=20, turn="up") + word_paths("CW4", 180, 160, seq0=30, turn="up")
             + word_paths("CW9", 300, 300, seq0=40))                          # outside the shaft
    words = group_words(glyphs_from_paths(paths))
    # teach every character from a flat sample word
    sample = group_words(glyphs_from_paths(word_paths("CW123494", 500, 500, seq0=100)))[0]
    a = alphabet_from([(sample, "CW123494", "h")])
    read_words(words, a)
    assert sorted(w.text for w in words) == ["CW1", "CW2", "CW3", "CW4", "CW9"]
    got = name_faces((80, 100, 200, 200), (74, 94, 206, 206), words)
    assert got.names == {"top": "CW1", "bottom": "CW2", "left": "CW3", "right": "CW4"}
    assert not got.missing


def test_tag_just_outside_a_wall_names_it():
    from qtm.discover import name_faces
    words = group_words(glyphs_from_paths(word_paths("CW1", 100, 82) + word_paths("CW1", 400, 82, seq0=10)))
    sample = group_words(glyphs_from_paths(word_paths("CW1", 500, 500, seq0=100)))[0]
    read_words(words, alphabet_from([(sample, "CW1", "h")]))
    got = name_faces((80, 100, 200, 200), (74, 94, 206, 206), words)
    assert got.names == {"top": "CW1"}          # the copy far along the sheet is not this wall's
