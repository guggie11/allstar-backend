#!/usr/bin/env python
"""Turn the club's curriculum workbook into the JSON the importer reads.

    uv run --with openpyxl python scripts/curriculum_xlsx_to_json.py \
        kurikulum.xlsx kurikulum.json

Reads sheets "Detail Materi" and "Referensi". Normalises what the app stores
differently from the workbook and prints every adjustment it made, so a new
revision of the workbook can be checked before it is imported.
"""
from __future__ import annotations

import json
import re
import sys
from collections import OrderedDict

CODE = re.compile(r"\b[A-Z]{2,3}-\d{2}\b")
RANGE = re.compile(rf"({CODE.pattern})\s+sampai\s+({CODE.pattern})")
AGE = re.compile(r"usia\s+(\d+\s*[–-]\s*\d+|\d+\+)", re.IGNORECASE)

#: World Skate discipline names used by the workbook. "Inline Speed" is its
#: short form of Inline Speed Skating; Group Skating is skated as general
#: inline skating in a group.
DISCIPLINES = {
    "general inline skating": "General Inline Skating",
    "classic freestyle slalom": "Classic Freestyle Slalom",
    "inline speed skating": "Inline Speed Skating",
    "inline speed": "Inline Speed Skating",
    "freestyle slides": "Freestyle Slides",
    "speed slalom": "Speed Slalom",
    "group skating": "General Inline Skating",
}
NO_DISCIPLINE = ("umum", "lintas disiplin")
MEASUREMENT = {"rubrik": "rubric", "durasi dan rpe": "numeric"}
RISK = {"rendah": "low", "sedang": "medium", "tinggi": "high"}
MODALITY = {"dengan inline skate": "skates", "tanpa inline skate": "no_skates"}


def text(value) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def split_lines(value) -> list[str]:
    s = text(value) or ""
    parts = re.split(r"\\n|\n", s)
    return [re.sub(r"^\s*\d+[.)]\s*", "", p).strip() for p in parts if p.strip()]


def split_semicolons(value) -> list[str]:
    s = (text(value) or "").rstrip(".")
    return [p.strip().rstrip(".") for p in s.split(";") if p.strip()]


def sheet_rows(ws):
    rows = [r[1:] for r in ws.iter_rows(min_row=4, values_only=True) if any(r)]
    head = [text(h) for h in rows[0]]
    return [dict(zip(head, r, strict=False)) for r in rows[1:]]


def parse_unlocks(raw: str, known: set[str], code: str = "?") -> tuple[list[str], str | None]:
    """Split "Membuka materi" into material codes and the rest as text.

    "CD-05 sampai CD-09" is a range and means every code in between.
    """
    unlocks: list[str] = []
    for a, b in RANGE.findall(raw):
        prefix, lo, hi = a[:3], int(a[3:]), int(b[3:])
        if prefix != b[:3] or lo > hi:
            raise SystemExit(f"{code}: rentang tidak sah {a} sampai {b}")
        span = [f"{prefix}{n:02d}" for n in range(lo, hi + 1)]
        missing = [c for c in span if c not in known]
        if missing:
            raise SystemExit(f"{code}: rentang {a} sampai {b} memuat kode tak dikenal {missing}")
        unlocks += span
    rest = RANGE.sub("", raw)
    unlocks += [c for c in CODE.findall(rest) if c not in unlocks]
    leftover = re.sub(rf"{CODE.pattern}\s*,?\s*((dan|serta)\s+)?", "", rest).strip(" ,;.")
    note = leftover if leftover and leftover.lower() != "tidak ada" else None
    return unlocks, note


def main(src: str, dst: str) -> None:
    import openpyxl  # only needed to read the workbook


    wb = openpyxl.load_workbook(src, data_only=True)
    notes: list[str] = []
    materials = []
    subcategories: OrderedDict[str, list[str]] = OrderedDict()

    for row in sheet_rows(wb["Detail Materi"]):
        code = text(row["Kode"])
        category, sub = text(row["Kategori"]), text(row["Subkategori"])
        subcategories.setdefault(category, [])
        if sub not in subcategories[category]:
            subcategories[category].append(sub)

        # Disciplines and age group share one column in the workbook.
        raw_disc = text(row["Disiplin"]) or ""
        age = None
        disciplines: list[str] = []
        for part in [p.strip() for p in raw_disc.split("/")]:
            m = AGE.search(part)
            if m:
                age = m.group(1).replace(" ", "").replace("-", "–")
                part = AGE.sub("", part).strip(" ()")
            key = part.lower().strip()
            if not key or key.startswith(NO_DISCIPLINE):
                continue
            if key not in DISCIPLINES:
                raise SystemExit(f"{code}: unknown discipline {part!r}")
            if DISCIPLINES[key] not in disciplines:
                disciplines.append(DISCIPLINES[key])
            if key in ("group skating", "inline speed"):
                notes.append(f"{code}: disiplin '{part}' dicatat sebagai {DISCIPLINES[key]}")

        # Prerequisites: material codes, plus readiness written as text.
        pre = text(row["Prasyarat"]) or ""
        m = AGE.search(pre)
        if m and not age:
            age = m.group(1).replace(" ", "").replace("-", "–")
        # "A atau B" means either one: the app links every prerequisite as
        # required, so such a choice stays in the note instead.
        either = re.findall(rf"({CODE.pattern})\s+atau\s+({CODE.pattern})", pre)
        optional = {c for pair in either for c in pair}
        prereqs = [c for c in CODE.findall(pre) if c not in optional]
        leftover = re.sub(rf"{CODE.pattern}\s+atau\s+{CODE.pattern}", "", pre)
        # Drop each code with the comma or "dan" that joined it to the rest.
        leftover = re.sub(rf"{CODE.pattern}\s*,?\s*((dan|serta)\s+)?", "", leftover)
        leftover = re.sub(r"^(Kelompok usia [^;]*;?\s*)", "", leftover)
        leftover = re.sub(r"^\s*(dan|serta|atau)\s+", "", leftover).strip(" ,;.")
        parts = [f"Salah satu dari {a} atau {b}" for a, b in either]
        if leftover and leftover.lower() != "tidak ada":
            parts.append(leftover[0].upper() + leftover[1:])
        prerequisite_note = "; ".join(parts) or None
        if either:
            notes.append(f"{code}: prasyarat pilihan ({'; '.join(parts[: len(either)])}) disimpan sebagai catatan")

        mistakes = split_semicolons(row["Kesalahan umum"])
        cues = split_semicolons(row["Aba-aba pelatih"])
        if len(mistakes) == len(cues):
            pairs = [{"mistake": a, "cue": b} for a, b in zip(mistakes, cues, strict=True)]
        elif mistakes and cues:
            # Counts differ: keep the author's wording whole rather than guess pairs.
            pairs = [{"mistake": "; ".join(mistakes), "cue": "; ".join(cues)}]
            notes.append(f"{code}: {len(mistakes)} kesalahan vs {len(cues)} aba-aba, disimpan sebagai satu pasangan")
        else:
            pairs = []

        rubric = [text(row[k]) or "" for k in ("Belum bisa", "Dalam proses", "Cukup baik", "Mahir")]
        if not all(rubric):
            rubric = []
            notes.append(f"{code}: rubrik tidak lengkap, dikosongkan")

        minutes, reps = row["Durasi (menit)"], text(row["Repetisi"])
        dose = " · ".join(x for x in (f"{minutes} mnt" if minutes not in (None, "") else None, reps) if x)

        measurement = MEASUREMENT.get((text(row["Cara ukur"]) or "").lower())
        if measurement is None:
            raise SystemExit(f"{code}: unknown measurement {row['Cara ukur']!r}")

        materials.append({
            "code": code,
            "category": category,
            "subcategory": sub,
            "name": text(row["Nama materi"]),
            "modality": MODALITY[(text(row["Modalitas"]) or "").lower()],
            "tier": text(row["Level"]),
            "disciplines": disciplines,
            "age_group": age,
            "measurement": measurement,
            "required": (text(row["Wajib naik level"]) or "").lower() == "ya",
            "is_active": (text(row["Status"]) or "").lower() == "aktif",
            "objective": text(row["Tujuan"]),
            "steps": split_lines(row["Langkah"]),
            "mistakes": pairs,
            "rubric": rubric,
            "risk": RISK[(text(row["Risiko"]) or "").lower()],
            "protective_gear": text(row["Pelindung"]),
            "equipment": text(row["Alat"]),
            "dose": dose or None,
            "video_note": text(row["Video referensi"]),
            "prerequisites": prereqs,
            "prerequisite_note": prerequisite_note,
            "unlocks_raw": text(row["Membuka materi"]) or "",
            # Either-or prerequisites: never linked, even when the other side
            # lists this material under "Membuka materi".
            "optional_prerequisites": sorted(optional),
            "sources": text(row["Sumber"]),
            "safety_notes": text(row["Catatan keselamatan"]),
        })

    known = {m["code"] for m in materials}
    for m in materials:
        m["unlocks"], m["unlock_note"] = parse_unlocks(m.pop("unlocks_raw"), known, m["code"])

    references = [
        {
            "code": text(r["ID"]),
            "author": text(r["Organisasi atau penulis"]),
            "title": text(r["Judul"]),
            "year": text(r["Tahun"]),
            "used_for": text(r["Digunakan untuk"]),
            "url": text(r["Tautan"]),
        }
        for r in sheet_rows(wb["Referensi"])
        if text(r["ID"])
    ]

    out = {"subcategories": subcategories, "materials": materials, "references": references}
    with open(dst, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    print(f"{len(materials)} materi, {sum(map(len, subcategories.values()))} subkategori, "
          f"{len(references)} referensi -> {dst}")
    for note in notes:
        print("  -", note)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2])
