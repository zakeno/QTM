"""Element types, their fields and sub-types (F3).

The built-in types are the phase 1 list. Sub-types and extra fields Zahoor adds while working are
kept in library.json in the work folder, so they are offered on the next element and the next job.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# field: (label, unit, required)
F = {
    "grade": ("Concrete grade", "", True),
    "thickness_mm": ("Thickness", "mm", True),
    "depth_mm": ("Depth", "mm", True),
    "width_mm": ("Width", "mm", True),
    "diameter_mm": ("Diameter", "mm", False),
    "height_m": ("Height", "m", True),
    "length_m": ("Length", "m", True),
    "bottom_rl": ("Bottom level (RL)", "m", False),
    "top_rl": ("Top level (RL)", "m", False),
    "number": ("Number of", "no.", False),
}

TYPES: dict[str, dict] = {
    "slab": {"fields": ["thickness_mm", "grade"], "subtypes": ["suspended", "slab on ground", "set-down", "thickening", "drop panel"]},
    "wall": {"fields": ["thickness_mm", "height_m", "grade", "bottom_rl", "top_rl"], "subtypes": ["core wall", "retaining wall", "blade wall"]},
    "column": {"fields": ["width_mm", "depth_mm", "diameter_mm", "height_m", "grade", "number"], "subtypes": ["rectangular", "circular", "blade"]},
    "beam": {"fields": ["width_mm", "depth_mm", "grade"], "subtypes": ["edge beam", "drop edge beam", "transfer beam"]},
    "band beam": {"fields": ["width_mm", "depth_mm", "grade"], "subtypes": []},
    "footing": {"fields": ["depth_mm", "grade"], "subtypes": []},
    "pad": {"fields": ["depth_mm", "grade", "number"], "subtypes": []},
    "pile": {"fields": ["diameter_mm", "length_m", "grade", "number"], "subtypes": ["bored", "CFA", "screw"]},
    "pile cap": {"fields": ["depth_mm", "grade", "number"], "subtypes": []},
    "strip footing": {"fields": ["width_mm", "depth_mm", "grade"], "subtypes": []},
    "stair": {"fields": ["thickness_mm", "grade"], "subtypes": ["flight", "landing"]},
    "upstand": {"fields": ["width_mm", "height_m", "grade"], "subtypes": []},
    "kerb": {"fields": ["width_mm", "height_m", "grade"], "subtypes": []},
    "pit": {"fields": ["thickness_mm", "depth_mm", "grade"], "subtypes": ["lift pit", "sump"]},
    "lid": {"fields": ["thickness_mm", "grade"], "subtypes": []},
    "opening": {"fields": ["width_mm", "height_m", "number"], "subtypes": ["door", "window", "penetration", "void"]},
    "other": {"fields": [], "subtypes": []},
}
# F7 wants an element's name to show in the list exactly as typed; a field key is safe text only
FIELD_KEY = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


class Library:
    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.user = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.user = {"subtypes": {}, "fields": {}, "subtype_fields": {}}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.user, indent=1))

    def types(self) -> dict:
        """Every type with its fields (label, unit, required) and sub-types, built-in and Zahoor's own."""
        out = {}
        for t, d in TYPES.items():
            subs = d["subtypes"] + [s for s in self.user["subtypes"].get(t, []) if s not in d["subtypes"]]
            out[t] = {"fields": [{"key": k, "label": F[k][0], "unit": F[k][1], "required": F[k][2]} for k in d["fields"]],
                      "subtypes": [{"name": s, "fields": self.user["subtype_fields"].get(f"{t}/{s}", [])} for s in subs]}
        return out

    def fields_for(self, type_: str, subtype: str | None) -> list[dict]:
        t = self.types().get(type_) or {"fields": [], "subtypes": []}
        extra = next((s["fields"] for s in t["subtypes"] if s["name"] == subtype), []) if subtype else []
        return t["fields"] + extra

    def add_subtype(self, type_: str, name: str) -> None:
        name = name.strip()
        if type_ not in TYPES or not name:
            raise ValueError("choose a type and type a sub-type name")
        subs = self.user["subtypes"].setdefault(type_, [])
        if name not in subs and name not in TYPES[type_]["subtypes"]:
            subs.append(name)
            self.save()

    def add_subtype_field(self, type_: str, subtype: str, label: str, unit: str, required: bool = True) -> dict:
        key = re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")
        key = key + ("_mm" if unit == "mm" and not key.endswith("_mm") else "")
        if not FIELD_KEY.match(key):
            raise ValueError("a field name needs letters")
        fl = self.user["subtype_fields"].setdefault(f"{type_}/{subtype}", [])
        if not any(f["key"] == key for f in fl):
            fl.append({"key": key, "label": label.strip(), "unit": unit, "required": bool(required)})
            self.save()
        return next(f for f in fl if f["key"] == key)
