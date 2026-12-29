"""Honor Tahap 2 review fix: slip PDF must wrap/ellipsize long text so no
drawn line ever exceeds the page's right margin (reportlab stringWidth +
simple word wrap; Latin-1 safe).
"""
import re
from datetime import date

from reportlab.lib.pagesizes import A5
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth

from app.core.pdf import SlipPdfData, SlipPdfLine, _wrap_text, render_payroll_slip_pdf


def test_wrap_text_never_exceeds_max_width():
    max_width = 100.0
    font, size = "Helvetica", 9
    long_word = "A" * 300  # single unbroken "word" longer than max_width
    for text in (
        "x" * 120,
        "Budi Santoso " * 10,
        long_word,
        "short",
        "",
    ):
        lines = _wrap_text(text, font, size, max_width)
        for line in lines:
            assert stringWidth(line, font, size) <= max_width + 1e-6, (text, line)


def _unescape_pdf_string(raw: str) -> str:
    """Decode a PDF literal string's escapes (\\(, \\), \\\\, \\n, \\r, \\t,
    \\b, \\f, and \\ddd octal codes — reportlab emits é/×/· etc as octal)."""
    out = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt in "nrtbf()\\":
                out.append({"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}.get(nxt, nxt))
                i += 2
                continue
            if nxt.isdigit():
                j = i + 1
                digits = ""
                while j < len(raw) and len(digits) < 3 and raw[j].isdigit():
                    digits += raw[j]
                    j += 1
                out.append(chr(int(digits, 8) & 0xFF))
                i = j
                continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _drawn_lines_with_font_and_size(pdf_bytes: bytes) -> list[tuple[str, str, float]]:
    """Walk the (uncompressed) PDF content stream and pair every Tj-drawn
    string with the font/size that was active when it was drawn, by
    resolving the page's /F1../F3 font resource aliases to their real
    /BaseFont names. Returns [(text, base_font, size), ...]."""
    text = pdf_bytes.decode("latin-1", "replace")
    font_names = dict(re.findall(r"/BaseFont\s*/([A-Za-z0-9+-]+)[^/]*?/Name\s*/(F\d+)", text))
    alias_to_font = {alias: name for name, alias in font_names.items()}

    current_font, current_size = "Helvetica", 10.0
    results = []
    # Content stream is a sequence of "BT ... ET" blocks in drawing order;
    # a block either sets /Fn size Tf, or draws "(text) Tj".
    for block in re.findall(r"BT (.*?) ET", text, flags=re.DOTALL):
        tf = re.search(r"/(F\d+)\s+([\d.]+)\s+Tf", block)
        if tf:
            current_font = alias_to_font.get(tf.group(1), current_font)
            current_size = float(tf.group(2))
        tj = re.search(r"\(((?:[^()\\]|\\.)*)\)\s*Tj", block)
        if tj:
            results.append((_unescape_pdf_string(tj.group(1)), current_font, current_size))
    return results


def test_render_payroll_slip_pdf_wraps_long_name_and_note():
    long_name = "Budi" * 30  # 120 chars, no spaces — forces char-level wrap
    long_note = "Catatan lembur bulan ini " * 8  # ~200 chars
    data = SlipPdfData(
        club_name="Allstar Badminton Club",
        period_label="2026-10-26 - 2026-11-25",
        payday=date(2026, 11, 28),
        name=long_name,
        role="Coach",
        lines=[
            SlipPdfLine(name="Gaji pokok", calc="Gaji bulanan sesuai kontrak", amount=2_000_000),
            SlipPdfLine(name="Lembur", calc=f"5 jam × Rp 20.000/jam · {long_note}", amount=100_000),
        ],
        total=2_100_000,
        is_draft=True,
    )
    pdf_bytes = render_payroll_slip_pdf(data)
    assert pdf_bytes[:4] == b"%PDF"

    margin = 15 * mm
    max_width = A5[0] - 2 * margin

    drawn = _drawn_lines_with_font_and_size(pdf_bytes)
    assert drawn, "no drawn text recovered from PDF content stream"
    assert any("Budi" in t for t, _, _ in drawn), "wrapped name text missing"
    assert any("Catatan lembur" in t for t, _, _ in drawn), "wrapped note text missing"

    for raw, font, size in drawn:
        # Right-aligned amounts (drawRightString) are placed via Tm, not
        # measured against the left margin — exclude the short "Rp ..."
        # strings, everything else must fit the usable (wrapped) width.
        if raw.startswith("Rp") or raw.startswith("−"):
            continue
        assert stringWidth(raw, font, size) <= max_width + 1e-6, (raw, font, size)
