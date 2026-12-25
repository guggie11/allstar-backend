"""Server cron entry point for issuing iuran invoices (kontrak kelola-iuran.md
§Issuing): `python -m app.cli.issue_invoices`.

Issues the current month always (it catches members who joined on day 1-15
of it), plus next month once the 25th (WIB) has been reached — the same
`issuable_months()` rule the admin-facing API uses. Idempotent: running it
twice in the same day, or twice at once, never creates a duplicate invoice
(contract §Issuing).
"""
import asyncio
import sys

from app.api.v1.finance import service as finance_service
from app.api.v1.registration.service import club_today
from app.core.database import AsyncSessionLocal


async def main() -> int:
    today = club_today()
    months = finance_service.issuable_months(today)
    if not months:
        print(f"Tidak ada bulan yang bisa diterbitkan hari ini ({today.isoformat()}).")
        return 0

    exit_code = 0
    async with AsyncSessionLocal() as db:
        for month in months:
            try:
                result = await finance_service.issue_invoices(db, month)
            except Exception as exc:  # noqa: BLE001 - reported, never swallowed
                print(f"GAGAL menerbitkan tagihan {month.isoformat()}: {exc}", file=sys.stderr)
                exit_code = 1
                continue
            print(
                f"{month.isoformat()}: dibuat={result.created} sudah_ada={result.existing} "
                f"tanpa_tarif={result.skipped_no_price} nonaktif/cuti={result.skipped_inactive}"
            )
    return exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
