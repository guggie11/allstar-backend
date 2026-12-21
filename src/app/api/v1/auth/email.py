"""Outgoing mail: one sender, Indonesian wording, plain text with an HTML twin.

The club sends from noreply@ (Lark Mail) and takes replies at info@. Callers
decide what a failure means for them; this module raises, it never hides one.
"""
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from html import escape

import aiosmtplib

from app.core.config import settings

ACCENT = "#d8452a"
INK = "#1b1c1e"
MUTED = "#6c6e70"


def _contact() -> str:
    return settings.MAIL_REPLY_TO or settings.MAIL_FROM


def _html(title: str, lines: list[str], button: str, link: str, note: str) -> str:
    paras = "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:1.55;color:{INK}">{escape(line)}</p>' for line in lines
    )
    logo = (
        f'<img src="{escape(settings.MAIL_LOGO_URL, quote=True)}" width="48" height="48" alt="ALLSTAR" '
        'style="display:block;border:0;border-radius:10px">'
        if settings.MAIL_LOGO_URL
        else ""
    )
    href = escape(link, quote=True)
    return f"""<!doctype html>
<html lang="id"><body style="margin:0;padding:0;background:#eeeeee">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eeeeee;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
 style="max-width:520px;background:#ffffff;border-radius:16px;font-family:Helvetica,Arial,sans-serif">
<tr><td style="padding:28px 28px 8px">{logo}
<div style="margin-top:14px;font-size:11px;letter-spacing:0.12em;color:{MUTED}">ALLSTAR INLINE SKATE</div>
<h1 style="margin:6px 0 18px;font-size:22px;line-height:1.25;color:{INK}">{escape(title)}</h1>
{paras}
<table role="presentation" cellpadding="0" cellspacing="0" style="margin:8px 0 18px"><tr>
<td style="background:{ACCENT};border-radius:10px">
<a href="{href}" style="display:inline-block;padding:12px 20px;font-size:15px;font-weight:bold;color:#ffffff;text-decoration:none">{escape(button)}</a>
</td></tr></table>
<p style="margin:0 0 6px;font-size:12px;line-height:1.5;color:{MUTED}">Tombol tidak bisa diklik? Salin tautan ini ke browser:</p>
<p style="margin:0 0 18px;font-size:12px;line-height:1.5;word-break:break-all"><a href="{href}" style="color:{ACCENT}">{escape(link)}</a></p>
<p style="margin:0 0 22px;font-size:13px;line-height:1.5;color:{MUTED}">{escape(note)}</p>
</td></tr>
<tr><td style="padding:16px 28px 24px;border-top:1px solid #efefef;font-size:12px;line-height:1.5;color:{MUTED}">
Email ini dikirim otomatis oleh aplikasi Klub ALLSTAR Inline Skate.
Ada pertanyaan? Balas email ini atau tulis ke {escape(_contact())}.
</td></tr>
</table>
</td></tr></table>
</body></html>"""


def _text(lines: list[str], button: str, link: str, note: str) -> str:
    body = "\n\n".join(["Halo,", *lines, f"{button}:\n{link}", note])
    return f"{body}\n\n—\nKlub ALLSTAR Inline Skate\nAda pertanyaan? Balas email ini atau tulis ke {_contact()}.\n"


def build_message(
    to_email: str, subject: str, title: str, lines: list[str], button: str, link: str, note: str
) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((settings.MAIL_FROM_NAME, settings.MAIL_FROM))
    msg["To"] = to_email
    if settings.MAIL_REPLY_TO:
        msg["Reply-To"] = settings.MAIL_REPLY_TO
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=settings.MAIL_FROM.rsplit("@", 1)[-1])
    msg.set_content(_text(lines, button, link, note))
    msg.add_alternative(_html(title, lines, button, link, note), subtype="html")
    return msg


async def deliver(msg: EmailMessage) -> None:
    """Send through the configured SMTP server; raises on any failure."""
    await aiosmtplib.send(
        msg,
        hostname=settings.SMTP_HOST,
        port=settings.SMTP_PORT,
        username=settings.SMTP_USER or None,
        password=settings.SMTP_PASSWORD or None,
        use_tls=settings.SMTP_SSL,
        start_tls=settings.SMTP_STARTTLS,
        timeout=20,
    )


async def send_verification_email(to_email: str, token: str) -> None:
    link = f"{settings.FRONTEND_URL}/verify-email?token={token}"
    await deliver(build_message(
        to_email, "Verifikasi email Anda", "Verifikasi email Anda",
        ["Terima kasih sudah mendaftar di aplikasi Klub ALLSTAR Inline Skate.",
         "Klik tombol di bawah untuk memastikan email ini milik Anda."],
        "Verifikasi email", link,
        "Tautan berlaku 24 jam. Kalau Anda tidak mendaftar, abaikan email ini.",
    ))


async def send_invitation_email(to_email: str, token: str) -> None:
    link = f"{settings.FRONTEND_URL}/accept-invitation?token={token}"
    await deliver(build_message(
        to_email, "Undangan ke aplikasi Klub ALLSTAR Inline Skate", "Anda diundang bergabung",
        ["Pengurus Klub ALLSTAR Inline Skate sudah membuatkan akun untuk Anda.",
         "Klik tombol di bawah untuk membuat password, lalu masuk ke aplikasi."],
        "Buat password", link,
        "Tautan berlaku 7 hari. Kalau Anda merasa tidak perlu menerima undangan ini, abaikan email ini.",
    ))


async def send_reset_email(to_email: str, token: str) -> None:
    link = f"{settings.FRONTEND_URL}/reset-password?token={token}"
    await deliver(build_message(
        to_email, "Reset password", "Reset password Anda",
        ["Ada permintaan untuk mengganti password akun Anda.",
         "Klik tombol di bawah untuk membuat password baru."],
        "Buat password baru", link,
        "Tautan berlaku 1 jam. Kalau Anda tidak meminta reset password, abaikan email ini; password Anda tidak berubah.",
    ))


async def send_registration_received_email(to_email: str, names_and_numbers: list[tuple[str, str]]) -> None:
    """Confirmation after a registration is sent: one line per athlete with its REG number."""
    lines = [f"{name} · {reg_no}" for name, reg_no in names_and_numbers]
    await deliver(build_message(
        to_email, "Pendaftaran diterima · Klub ALLSTAR Inline Skate", "Pendaftaran sudah kami terima",
        ["Terima kasih sudah mendaftar di Klub ALLSTAR Inline Skate. Pendaftaran berikut sudah masuk:",
         *lines,
         "Admin akan meninjau data dalam 1×24 jam. Kabar berikutnya, termasuk jadwal sesi coba, "
         "kami kirim lewat email ini. Tidak ada biaya pendaftaran."],
        "Lihat status pendaftaran", f"{settings.FRONTEND_URL}/daftar",
        "Kalau Anda tidak merasa mendaftar, balas email ini supaya kami bisa memeriksanya.",
    ))


_HARI = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
_WHATSAPP = "+62 812-2446-1907"
_GEAR_WAJIB = "sepatu inline skate, helm, pelindung lutut, siku, dan pergelangan tangan"


def _tanggal_indonesia(d) -> str:
    bulan = (
        "Januari", "Februari", "Maret", "April", "Mei", "Juni",
        "Juli", "Agustus", "September", "Oktober", "November", "Desember",
    )
    return f"{_HARI[d.weekday()]}, {d.day} {bulan[d.month - 1]} {d.year}"


async def send_trial_scheduled_email(detail) -> None:
    """Jadwal sesi coba dibuat atau diubah (pendaftaran-a-api.md §Email)."""
    trial = detail.trial
    if trial is None:
        return
    jam = f"{trial.start.strftime('%H.%M')}–{trial.end.strftime('%H.%M')}"
    lines = [
        f"Sesi coba untuk {detail.name} (no. REG {detail.reg_no}) sudah dijadwalkan:",
        f"{_tanggal_indonesia(trial.date)} · {jam} WIB",
        trial.venue or "Tempat diumumkan menyusul",
        f"Coach: {trial.coach.name}" if trial.coach else "Coach menyusul",
        f"Perlengkapan wajib dibawa: {_GEAR_WAJIB}.",
        f"Ada pertanyaan? WhatsApp {_WHATSAPP}.",
    ]
    await deliver(build_message(
        detail.parent.email,
        f"Jadwal sesi coba Allstar — {detail.name}",
        "Jadwal sesi coba sudah ditentukan",
        lines,
        "Lihat akun pendaftaran", f"{settings.FRONTEND_URL}/daftar",
        f"Kalau jadwal tidak sesuai, hubungi kami lewat WhatsApp {_WHATSAPP}.",
    ))


async def send_registration_declined_email(detail) -> None:
    """Hasil pendaftaran: ditolak (pendaftaran-a-api.md §Email)."""
    decision = detail.decision
    if decision is None:
        return
    lines = [
        f"Pendaftaran {detail.name} (no. REG {detail.reg_no}) belum bisa kami lanjutkan kali ini.",
        f"Alasan: {decision.reason}",
    ]
    if decision.note:
        lines.append(f"Catatan: {decision.note}")
    lines.append("Pendaftaran bisa diajukan lagi dari akun Anda.")
    lines.append(f"Ada pertanyaan? WhatsApp {_WHATSAPP}.")
    await deliver(build_message(
        detail.parent.email,
        f"Hasil pendaftaran Allstar — {detail.name}",
        "Hasil pendaftaran",
        lines,
        "Buka akun pendaftaran", f"{settings.FRONTEND_URL}/daftar",
        f"Kalau ada yang ingin didiskusikan, hubungi kami lewat WhatsApp {_WHATSAPP}.",
    ))


async def send_family_invitation_email(
    to_email: str, token: str, inviter_name: str, children_names: list[str]
) -> None:
    """Undangan ayah/ibu kedua (Keluarga & akses, Tahap 2, papan 2.3)."""
    link = f"{settings.FRONTEND_URL}/terima-undangan?token={token}"
    if len(children_names) <= 1:
        who = children_names[0] if children_names else "anak Anda"
    else:
        who = ", ".join(children_names[:-1]) + " & " + children_names[-1]
    await deliver(build_message(
        to_email,
        f"{inviter_name} mengundang Anda memantau {who}",
        "Anda diundang bergabung",
        [f"{inviter_name} mengundang Anda ikut memantau {who} di aplikasi Klub ALLSTAR Inline Skate.",
         "Klik tombol di bawah untuk membuat akun atau masuk dengan akun yang sudah ada.",
         f"Tidak mengenal {inviter_name}? Abaikan email ini."],
        "Terima undangan", link,
        "Tautan berlaku 7 hari.",
    ))
