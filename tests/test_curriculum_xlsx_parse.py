"""Reading "Membuka materi" from the curriculum workbook."""
import importlib.util
import pathlib

import pytest

_path = pathlib.Path(__file__).parents[1] / "scripts" / "curriculum_xlsx_to_json.py"
_spec = importlib.util.spec_from_file_location("curriculum_xlsx_to_json", _path)
conv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(conv)

KNOWN = {f"CD-{n:02d}" for n in range(1, 10)} | {"TK-47", "TK-48", "TK-49", "TK-50"}


def test_a_range_means_every_code_in_between():
    assert conv.parse_unlocks("CD-05 sampai CD-09", KNOWN) == (
        ["CD-05", "CD-06", "CD-07", "CD-08", "CD-09"], None,
    )


def test_codes_and_a_range_together():
    assert conv.parse_unlocks("CD-01, TK-47 sampai TK-49", KNOWN)[0] == [
        "TK-47", "TK-48", "TK-49", "CD-01",
    ]


def test_free_text_is_kept_as_a_note():
    assert conv.parse_unlocks("Simulasi lomba terkontrol", KNOWN) == ([], "Simulasi lomba terkontrol")
    assert conv.parse_unlocks("TK-48 dan Simulasi lomba", KNOWN) == (["TK-48"], "Simulasi lomba")
    assert conv.parse_unlocks("Tidak ada", KNOWN) == ([], None)


def test_a_range_over_unknown_codes_is_refused():
    with pytest.raises(SystemExit):
        conv.parse_unlocks("TK-45 sampai TK-48", KNOWN)
