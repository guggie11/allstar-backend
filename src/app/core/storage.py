"""Private file storage for Profil anak Tahap 3 (Dokumen & Galeri foto).

Files never live under /static: served only through an authenticated,
ownership-checked API endpoint (contract §Storage & security). Filenames are
always the owning `athlete_files` row's own uuid — never anything from the
client — so every on-disk path is built purely from already-validated DB ids.
"""
import io
import logging
import os
import uuid
from pathlib import Path

from PIL import Image, ImageOps

from app.core.config import settings
from app.core.exceptions import AppException

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # contract D4: 10 MB per upload
_IMAGE_MAX_LONG_SIDE = 2048
_THUMB_LONG_SIDE = 480
_JPEG_QUALITY = 85
_MAX_PIXELS = 40_000_000  # contract: decompression-bomb guard, ~40M pixels
_CHUNK_SIZE = 256 * 1024
_ALLOWED_FORMATS = ("JPEG", "PNG", "WEBP")

# We do our own explicit, 422-raising pixel-count check below instead of
# relying on Pillow's own warn-then-error thresholds (which only raise past
# 2x this value) — so the limit means what the contract says it means.
Image.MAX_IMAGE_PIXELS = None


def file_too_large() -> AppException:
    return AppException("FILE_TOO_LARGE", "Ukuran file maksimal 10 MB.", 422)


def file_type_invalid() -> AppException:
    return AppException(
        "FILE_TYPE_INVALID",
        "Format tidak didukung. Gunakan JPG, PNG, WebP (atau PDF untuk dokumen).",
        422,
    )


async def read_upload_capped(upload) -> bytes:
    """Read an UploadFile in chunks, stopping at MAX_UPLOAD_BYTES (contract
    §Storage: 'Read in chunks; stop at limit') instead of buffering a whole
    oversized body before rejecting it.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise file_too_large()
        chunks.append(chunk)
    return b"".join(chunks)


def is_pdf(raw: bytes) -> bool:
    return raw[:5] == b"%PDF-"


class ProcessedImage:
    __slots__ = ("data", "thumb", "width", "height")

    def __init__(self, data: bytes, thumb: bytes, width: int, height: int):
        self.data = data
        self.thumb = thumb
        self.width = width
        self.height = height


def detect_and_process_image(raw: bytes) -> ProcessedImage:
    """Decode with Pillow — never by content-type — apply EXIF orientation,
    strip ALL metadata (GPS included), resize long side <= 2048, re-encode as
    JPEG q85 (PNG/WebP alpha flattened on white), plus a <=480 thumbnail.

    Anything Pillow can't identify as JPEG/PNG/WebP (incl. HEIC, or a PDF/HTML
    body wearing a .jpg name) raises FILE_TYPE_INVALID. An oversized decoded
    image raises FILE_TOO_LARGE before any pixel buffer is allocated.
    """
    try:
        img = Image.open(io.BytesIO(raw))
        fmt = img.format
    except Exception as exc:  # noqa: BLE001 — anything Pillow can't open is "not an image"
        raise file_type_invalid() from exc
    if fmt not in _ALLOWED_FORMATS:
        raise file_type_invalid()
    if img.width * img.height > _MAX_PIXELS:
        raise file_too_large()
    try:
        img.load()
    except Exception as exc:  # noqa: BLE001 — a corrupt body past a valid header
        raise file_type_invalid() from exc

    img = ImageOps.exif_transpose(img)  # apply orientation before anything is dropped
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.split()[-1])
        img = flat
    else:
        img = img.convert("RGB")

    def _encode(long_side: int) -> tuple[bytes, int, int]:
        pic = img.copy()
        pic.info = {}  # drop whatever EXIF/ICC exif_transpose/convert carried in .info
        pic.thumbnail((long_side, long_side), Image.LANCZOS)
        out = io.BytesIO()
        pic.save(out, format="JPEG", quality=_JPEG_QUALITY)
        return out.getvalue(), pic.width, pic.height

    data, width, height = _encode(_IMAGE_MAX_LONG_SIDE)
    thumb, _, _ = _encode(_THUMB_LONG_SIDE)
    return ProcessedImage(data=data, thumb=thumb, width=width, height=height)


def root_dir() -> Path:
    return Path(settings.PRIVATE_UPLOAD_DIR)


def athlete_dir(athlete_id: uuid.UUID) -> Path:
    return root_dir() / "athletes" / str(athlete_id)


def _resolve_inside_root(path: Path) -> Path:
    """Path is always built from DB ids, never a client filename; this is the
    belt-and-braces check the contract still asks for (§Storage: 'verify
    resolved path is inside the root').
    """
    root = root_dir().resolve()
    resolved = path.parent.resolve() / path.name
    if resolved != root and root not in resolved.parents:
        raise AppException("PATH_INVALID", "Jalur berkas tidak valid.", 400)
    return resolved


def file_path(athlete_id: uuid.UUID, file_id: uuid.UUID, ext: str) -> Path:
    return _resolve_inside_root(athlete_dir(athlete_id) / f"{file_id}.{ext}")


def thumb_path(athlete_id: uuid.UUID, file_id: uuid.UUID) -> Path:
    return _resolve_inside_root(athlete_dir(athlete_id) / f"{file_id}_t.jpg")


def _ensure_private_dir(d: Path) -> None:
    """Create d (and any missing parents under the private root) then force
    0700 on every level, root included — mkdir's mode is weakened by umask,
    so the directory bits are never guaranteed without this (contract
    §Storage & security: explicit 0700 directories / 0600 files).
    """
    d.mkdir(parents=True, exist_ok=True)
    root = root_dir().resolve()
    cur = d.resolve()
    while True:
        os.chmod(cur, 0o700)
        if cur == root:
            break
        parent = cur.parent
        if parent == cur:  # reached the filesystem root; PRIVATE_UPLOAD_DIR is misconfigured
            break
        cur = parent


def _atomic_write(path: Path, data: bytes) -> None:
    """Write to a temp name, fchmod 0600, fsync, then rename (contract
    §Storage): the file is 0600 before it ever appears under its real name,
    not loosened-then-tightened after the fact.
    """
    _ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        os.fchmod(f.fileno(), 0o600)
    os.replace(tmp, path)


def unlink_quiet(path: Path, *, athlete_id: uuid.UUID, file_id: uuid.UUID) -> None:
    """Unlink failure is logged with athlete/file id — never the path, which
    could leak into logs — and never turns into a 500 (contract §Storage).
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("private file unlink failed athlete_id=%s file_id=%s", athlete_id, file_id)


def save_image_files(athlete_id: uuid.UUID, file_id: uuid.UUID, processed: ProcessedImage) -> None:
    full = file_path(athlete_id, file_id, "jpg")
    thumb = thumb_path(athlete_id, file_id)
    _atomic_write(full, processed.data)
    try:
        _atomic_write(thumb, processed.thumb)
    except OSError:
        unlink_quiet(full, athlete_id=athlete_id, file_id=file_id)
        raise


def save_pdf_file(athlete_id: uuid.UUID, file_id: uuid.UUID, raw: bytes) -> None:
    _atomic_write(file_path(athlete_id, file_id, "pdf"), raw)


def remove_file(athlete_id: uuid.UUID, file_id: uuid.UUID, ext: str, has_thumb: bool) -> None:
    """Delete removes the row and commits first, then unlinks (contract)."""
    unlink_quiet(file_path(athlete_id, file_id, ext), athlete_id=athlete_id, file_id=file_id)
    if has_thumb:
        unlink_quiet(thumb_path(athlete_id, file_id), athlete_id=athlete_id, file_id=file_id)


def remove_athlete_dir(athlete_id: uuid.UUID) -> None:
    """Best-effort cleanup for an athlete's whole upload dir — for the
    hard-delete path, if/when one exists for an athlete that can have files.
    """
    d = athlete_dir(athlete_id)
    try:
        if d.is_dir():
            for child in d.iterdir():
                child.unlink(missing_ok=True)
            d.rmdir()
    except OSError:
        logger.exception("private upload dir cleanup failed athlete_id=%s", athlete_id)


# ── Keuangan Tahap 3 — bukti transfer (kontrak pembayaran.md) ──────────────
# A submission's proof is not owned by a single athlete (one transfer can
# cover several children), so it is rooted at PRIVATE_UPLOAD_DIR/payments/
# instead of under an athlete_id — everything else (atomic write, 0700/0600,
# path-inside-root check) is identical to the athlete file helpers above.


def payment_dir() -> Path:
    return root_dir() / "payments"


def payment_proof_path(submission_id: uuid.UUID, ext: str) -> Path:
    return _resolve_inside_root(payment_dir() / f"{submission_id}.{ext}")


def save_payment_proof_pdf(submission_id: uuid.UUID, raw: bytes) -> None:
    _atomic_write(payment_proof_path(submission_id, "pdf"), raw)


def save_payment_proof_image(submission_id: uuid.UUID, processed: "ProcessedImage") -> None:
    _atomic_write(payment_proof_path(submission_id, "jpg"), processed.data)


def remove_payment_proof(submission_id: uuid.UUID, ext: str) -> None:
    unlink_quiet(payment_proof_path(submission_id, ext), athlete_id=submission_id, file_id=submission_id)


def save_receipt_pdf(submission_id: uuid.UUID, data: bytes) -> Path:
    """Receipts are generated on demand (contract §Domain: 'generated on
    demand server-side') — this caches the bytes under the same private
    root so repeat downloads don't regenerate a PDF that never changes
    once a submission is `diterima`.
    """
    path = _resolve_inside_root(root_dir() / "receipts" / f"{submission_id}.pdf")
    _atomic_write(path, data)
    return path


def receipt_path(submission_id: uuid.UUID) -> Path:
    return _resolve_inside_root(root_dir() / "receipts" / f"{submission_id}.pdf")


def size_bucket(size_bytes: int) -> str:
    """A coarse bucket for audit logs (contract: size bucket, never the raw size/content/names)."""
    if size_bytes < 1_000_000:
        return "<1MB"
    if size_bytes < 5_000_000:
        return "1-5MB"
    return "5-10MB"
