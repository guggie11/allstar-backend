"""Kuitansi (receipt) PDF generation — Keuangan Tahap 3 (kontrak pembayaran.md).

Generated on demand from a `diterima` FinancePaymentSubmission: club name,
receipt no, date, received from, one line per covered invoice, total,
"Lunas", transfer reference. A small pure-Python lib (reportlab, added via
`uv add`) — no system dependency (wkhtmltopdf, LibreOffice, ...) needed.
"""
from dataclasses import dataclass
from datetime import date
from io import BytesIO

from reportlab.lib.pagesizes import A5
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

_MONTHS_ID = (
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
)


def _rupiah(amount: int) -> str:
    return f"Rp {amount:,}".replace(",", ".")


def _date_id(d: date) -> str:
    return f"{d.day} {_MONTHS_ID[d.month - 1]} {d.year}"


@dataclass
class ReceiptLine:
    child_name: str
    description: str  # "Iuran {Bulan} {Tahun}"
    program_level: str  # "{Program} · {Level}"
    amount: int


@dataclass
class ReceiptData:
    club_name: str
    receipt_no: str
    issued_date: date
    received_from: str  # sender name + family label
    lines: list[ReceiptLine]
    total: int
    transfer_reference: str


def render_receipt_pdf(data: ReceiptData) -> bytes:
    buf = BytesIO()
    # pageCompression=0: keeps the content stream uncompressed so the
    # receipt no/amounts are plain text inside the PDF bytes — lets tests
    # (and basic support tooling) grep the file without a PDF parser.
    c = canvas.Canvas(buf, pagesize=A5, pageCompression=0)
    width, height = A5
    margin = 15 * mm
    y = height - margin

    c.setFont("Helvetica-Bold", 16)
    c.drawString(margin, y, data.club_name)
    y -= 8 * mm
    c.setFont("Helvetica-Bold", 12)
    c.drawString(margin, y, "KUITANSI PEMBAYARAN IURAN")
    y -= 7 * mm

    c.setFont("Helvetica", 10)
    c.drawString(margin, y, f"No. Kuitansi: {data.receipt_no}")
    c.drawRightString(width - margin, y, _date_id(data.issued_date))
    y -= 6 * mm
    c.drawString(margin, y, f"Diterima dari: {data.received_from}")
    y -= 10 * mm

    c.setFont("Helvetica-Bold", 10)
    c.drawString(margin, y, "Rincian")
    y -= 6 * mm
    c.setFont("Helvetica", 9)
    for line in data.lines:
        c.drawString(margin, y, f"{line.child_name} · {line.description}")
        c.drawRightString(width - margin, y, _rupiah(line.amount))
        y -= 5 * mm
        c.setFont("Helvetica-Oblique", 8)
        c.drawString(margin, y, line.program_level)
        c.setFont("Helvetica", 9)
        y -= 6 * mm

    y -= 2 * mm
    c.line(margin, y, width - margin, y)
    y -= 7 * mm
    c.setFont("Helvetica-Bold", 11)
    c.drawString(margin, y, "Total")
    c.drawRightString(width - margin, y, _rupiah(data.total))
    y -= 7 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(margin, y, "LUNAS")
    y -= 8 * mm

    c.setFont("Helvetica", 9)
    c.drawString(margin, y, f"Referensi transfer: {data.transfer_reference}")

    c.showPage()
    c.save()
    return buf.getvalue()


# ═══════════════════════════════════════════════════════════════════════════
# Honor Tahap 2 (kontrak honor-tahap2.md): slip honor PDF
# ═══════════════════════════════════════════════════════════════════════════


@dataclass
class SlipPdfLine:
    name: str
    calc: str
    amount: int


@dataclass
class SlipPdfData:
    club_name: str
    period_label: str
    payday: date
    name: str
    role: str
    lines: list[SlipPdfLine]
    total: int
    is_draft: bool


def _latin1_safe(text: str) -> str:
    """reportlab's base-14 fonts (Helvetica) are Latin-1 only — a name with
    e.g. CJK or emoji must not crash PDF generation (contract §Tests: "PDF
    renders non-Latin names without crashing"). Unsupported characters are
    dropped rather than raising.
    """
    return text.encode("latin-1", "replace").decode("latin-1").replace("?", "·")


def _wrap_text(text: str, font_name: str, font_size: float, max_width: float) -> list[str]:
    """Word-wrap `text` so every returned line fits within `max_width` at
    `font_name`/`font_size` (measured via reportlab's stringWidth — exact,
    unlike a fixed-chars-per-line guess). A single "word" longer than
    max_width (no spaces, e.g. a very long unbroken name) is hard-split by
    character so it still never overflows the page's right margin.
    """
    if not text:
        return [""]
    lines: list[str] = []
    current = ""
    for word in text.split(" "):
        piece = word
        while stringWidth(piece, font_name, font_size) > max_width:
            cut = len(piece)
            while cut > 1 and stringWidth(piece[:cut], font_name, font_size) > max_width:
                cut -= 1
            if current:
                lines.append(current)
                current = ""
            lines.append(piece[:cut])
            piece = piece[cut:]
        candidate = f"{current} {piece}".strip() if current else piece
        if stringWidth(candidate, font_name, font_size) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = piece
    if current:
        lines.append(current)
    return lines or [""]


def _draw_wrapped(
    c: canvas.Canvas, text: str, x: float, y: float, font_name: str, font_size: float,
    max_width: float, line_height: float, *, page_bottom: float = 0, page_top: float = 0,
) -> float:
    """Draw `text` word-wrapped at (x, y) downward, returning the y after the
    last line (i.e. where the next element should start). If `page_bottom`
    is given (> 0), a page break is inserted before any line that would
    otherwise land below it — guards against very long notes/names pushing
    content off the bottom of the page."""
    c.setFont(font_name, font_size)
    for line in _wrap_text(text, font_name, font_size, max_width):
        if page_bottom and y < page_bottom:
            c.showPage()
            y = page_top
            c.setFont(font_name, font_size)
        c.drawString(x, y, line)
        y -= line_height
    return y


def render_payroll_slip_pdf(data: SlipPdfData) -> bytes:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A5, pageCompression=0)
    width, height = A5
    margin = 15 * mm
    max_width = width - 2 * margin
    y = height - margin

    c.setFont("Helvetica-Bold", 16)
    c.drawString(margin, y, _latin1_safe(data.club_name))
    y -= 8 * mm
    c.setFont("Helvetica-Bold", 12)
    c.drawString(margin, y, "SLIP HONOR" if not data.is_draft else "SLIP HONOR (DRAF)")
    y -= 7 * mm

    c.setFont("Helvetica", 10)
    c.drawString(margin, y, f"Periode: {data.period_label}")
    c.drawRightString(width - margin, y, f"Dibayar: {_date_id(data.payday)}")
    y -= 6 * mm
    y = _draw_wrapped(c, f"Nama: {_latin1_safe(data.name)}", margin, y, "Helvetica", 10, max_width, 5 * mm)
    y = _draw_wrapped(c, f"Peran: {_latin1_safe(data.role)}", margin, y, "Helvetica", 10, max_width, 5 * mm)
    y -= 5 * mm

    c.setFont("Helvetica-Bold", 10)
    c.drawString(margin, y, "Rincian")
    y -= 6 * mm
    c.setFont("Helvetica", 9)
    for line in data.lines:
        y = _draw_wrapped(
            c, _latin1_safe(line.name), margin, y, "Helvetica", 9, max_width, 5 * mm,
            page_bottom=margin + 20 * mm, page_top=height - margin,
        )
        c.setFont("Helvetica", 9)
        c.drawRightString(width - margin, y + 5 * mm, _rupiah(line.amount))
        y = _draw_wrapped(
            c, _latin1_safe(line.calc), margin, y, "Helvetica-Oblique", 8, max_width, 4.5 * mm,
            page_bottom=margin + 20 * mm, page_top=height - margin,
        )
        c.setFont("Helvetica", 9)
        y -= 1.5 * mm
        if y < margin + 20 * mm:
            c.showPage()
            y = height - margin
            c.setFont("Helvetica", 9)

    y -= 2 * mm
    c.line(margin, y, width - margin, y)
    y -= 7 * mm
    c.setFont("Helvetica-Bold", 11)
    c.drawString(margin, y, "Diterima bersih")
    c.drawRightString(width - margin, y, _rupiah(data.total))

    c.showPage()
    c.save()
    return buf.getvalue()
