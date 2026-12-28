"""Keuangan Tahap 3 — Pembayaran orang tua (kontrak pembayaran.md)."""
import io
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.api.v1.finance import service as finance_service
from app.api.v1.registration.service import club_today
from app.core.training_seed import seed_training
from app.models.audit import AppSetting
from app.models.finance import (
    FinanceInvoice,
    FinancePaymentSubmission,
    FinancePaymentSubmissionInvoice,
    FinanceTariffPrice,
    FinanceTariffVersion,
)
from app.models.notification import Notification
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import ClassLevel, Program, ProgramLevel, TrainingTier
from app.models.user import User

FAMILY_API = "/api/v1/family"
FINANCE_API = "/api/v1/finance"
PASSWORD = "Str0ng@Pass1"


def _name(prefix="X"):
    return f"{prefix} {uuid.uuid4().hex[:8]}"


def _tiny_jpeg() -> bytes:
    """A real, 1x1 valid JPEG (storage.detect_and_process_image needs a
    Pillow-decodable image, not an arbitrary byte string)."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 10, 10)).save(buf, format="JPEG")
    return buf.getvalue()


async def _login(async_client, create_test_user, email=None):
    email = email or f"pbparent-{uuid.uuid4().hex[:8]}@example.com"
    user = await create_test_user(email=email, password=PASSWORD)
    res = await async_client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    token = res.cookies.get("csrf_token", "")
    headers = {"Authorization": f"Bearer {res.json()['data']['access_token']}", "X-CSRF-Token": token}
    return headers, user


def _csrf(headers: dict) -> dict:
    """The shared async_client cookie jar is overwritten by whichever actor
    logs in last (admin + parent share one client in these tests) — every
    mutating call below passes this explicitly so the CSRF cookie always
    matches *this* actor's header, regardless of login order."""
    return {"csrf_token": headers["X-CSRF-Token"]}


@pytest.fixture
async def admin(async_client, create_test_user, create_role, assign_role):
    role = await create_role(f"pb-admin-{uuid.uuid4().hex[:8]}", permissions=["finance.read", "finance.update"])
    headers, user = await _login(async_client, create_test_user, email=f"pbadmin-{uuid.uuid4().hex[:8]}@example.com")
    await assign_role(user, role)
    return headers, user


@pytest.fixture(autouse=True)
def _private_dir(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_UPLOAD_DIR", str(tmp_path))
    yield


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    level_ids = [r for r, in (await test_db.execute(select(ClassLevel.id).where(ClassLevel.name.like("PbLvl %"))))]
    program_ids = [r for r, in (await test_db.execute(select(Program.id).where(Program.name.like("PbProg %"))))]
    athlete_ids = [
        r for r, in (
            await test_db.execute(
                select(Athlete.id).where(Athlete.level_id.in_(level_ids) | Athlete.program_id.in_(program_ids))
            )
        )
    ]
    parent_ids = [
        r for r, in (
            await test_db.execute(
                select(User.id).where(User.email.like("pbparent-%") | User.email.like("pbadmin-%"))
            )
        )
    ]
    invoice_ids = [r for r, in (await test_db.execute(select(FinanceInvoice.id).where(FinanceInvoice.athlete_id.in_(athlete_ids))))]
    submission_ids = [
        r for r, in (
            await test_db.execute(
                select(FinancePaymentSubmission.id).where(FinancePaymentSubmission.family_root_user_id.in_(parent_ids))
            )
        )
    ]
    await test_db.execute(
        delete(FinancePaymentSubmissionInvoice).where(FinancePaymentSubmissionInvoice.submission_id.in_(submission_ids))
    )
    await test_db.execute(delete(FinancePaymentSubmission).where(FinancePaymentSubmission.id.in_(submission_ids)))
    await test_db.execute(delete(FinanceInvoice).where(FinanceInvoice.id.in_(invoice_ids)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
    await test_db.execute(delete(FinanceTariffPrice).where(FinanceTariffPrice.program_id.in_(program_ids)))
    await test_db.execute(delete(FinanceTariffVersion))
    await test_db.execute(delete(Notification).where(Notification.user_id.in_(parent_ids)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(parent_ids)))
    await test_db.execute(delete(ProgramLevel).where(ProgramLevel.class_level_id.in_(level_ids)))
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(level_ids)))
    await test_db.execute(delete(Program).where(Program.id.in_(program_ids)))
    await test_db.execute(
        delete(AppSetting).where(AppSetting.key.in_([
            "finance_bank_name", "finance_bank_account_number", "finance_bank_account_holder",
        ]))
    )
    await test_db.execute(delete(User).where(User.id.in_(parent_ids)))
    await test_db.commit()


async def _level_program(test_db):
    await seed_training(test_db)
    tier = (await test_db.execute(select(TrainingTier).limit(1))).scalars().one()
    lv = ClassLevel(id=uuid.uuid4(), name=_name("PbLvl"), tier_id=tier.id, order_index=0)
    test_db.add(lv)
    await test_db.flush()
    p = Program(id=uuid.uuid4(), name=_name("PbProg"), kind="regular", order_index=0, billed_monthly=True)
    test_db.add(p)
    await test_db.flush()
    test_db.add(ProgramLevel(program_id=p.id, class_level_id=lv.id))
    await test_db.commit()
    await test_db.refresh(lv)
    await test_db.refresh(p)
    return lv, p


async def _set_tariff(test_db, program, level, amount):
    version = FinanceTariffVersion(id=uuid.uuid4(), effective_month=date(2026, 1, 1), notify_parents=False)
    test_db.add(version)
    await test_db.flush()
    test_db.add(FinanceTariffPrice(version_id=version.id, program_id=program.id, class_level_id=level.id, amount=amount))
    await test_db.commit()


async def _invoice(test_db, athlete, program, level, *, amount=350000, period_month=date(2027, 2, 1), due_day=10):
    inv = FinanceInvoice(
        id=uuid.uuid4(), athlete_id=athlete.id, period_month=period_month, program_id=program.id,
        class_level_id=level.id, amount=amount, due_date=date(period_month.year, period_month.month, due_day),
        status="belum",
    )
    test_db.add(inv)
    await test_db.commit()
    await test_db.refresh(inv)
    return inv


async def _athlete(test_db, parent_id, program, level, name=None):
    a = Athlete(
        id=uuid.uuid4(), account_id=parent_id, is_self=False, name=name or _name("Anak"),
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
        program_id=program.id, status="active", level_id=level.id,
    )
    test_db.add(a)
    await test_db.commit()
    await test_db.refresh(a)
    return a


async def _second_parent(test_db, create_test_user, owner_id, relation="Ibu") -> User:
    """A second parent linked to `owner_id`'s family (contract owner fix:
    bills/notifications/receipts go to both). Uses create_test_user so the
    account can actually log in (password_hash set), then links it via
    RegistrantProfile.family_owner_id — the only thing family_root_id checks."""
    user = await create_test_user(email=f"pbparent-{uuid.uuid4().hex[:8]}@example.com", password=PASSWORD, name="Ortu Kedua")
    test_db.add(RegistrantProfile(
        user_id=user.id, kind="parent", phone="0813-kedua", relation=relation, family_owner_id=owner_id,
    ))
    await test_db.commit()
    await test_db.refresh(user)
    return user


async def _login_existing(async_client, user):
    res = await async_client.post("/api/v1/auth/login", json={"email": user.email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    token = res.cookies.get("csrf_token", "")
    return {"Authorization": f"Bearer {res.json()['data']['access_token']}", "X-CSRF-Token": token}


async def _set_bank_account(async_client, admin_headers):
    res = await async_client.put(
        f"{FINANCE_API}/bank-account",
        json={"bank_name": "Bank Allstar", "account_number": "1234567890", "account_holder": "Yayasan Allstar"},
        headers=admin_headers, cookies=_csrf(admin_headers),
    )
    assert res.status_code == 200, res.text
    return res.json()["data"]


@pytest.mark.asyncio
async def test_parent_payments_page_no_bank_account_set(async_client, create_test_user, test_db):
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    await _athlete(test_db, user.id, program, level)

    res = await async_client.get(f"{FAMILY_API}/payments", headers=headers, cookies=_csrf(headers))
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["bank_account"] is None
    assert len(data["kids"]) == 1
    assert data["kids"][0]["fee_month"] == 350000


@pytest.mark.asyncio
async def test_parent_page_shows_upcoming_fee_and_plain_bill_title(async_client, create_test_user, test_db):
    """Before the first tariff is in force (Dec 2026 → Feb 2027) the kid card shows the
    scheduled price, and a bill title is just "Iuran <Bulan>" (the FE prefixes the name)."""
    from app.api.v1.finance import service as finance_service
    from app.api.v1.registration.service import club_today

    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    upcoming = finance_service._add_months(finance_service.month_start(club_today()), 2)
    version = FinanceTariffVersion(id=uuid.uuid4(), effective_month=upcoming, notify_parents=False)
    test_db.add(version)
    await test_db.flush()
    test_db.add(FinanceTariffPrice(version_id=version.id, program_id=program.id, class_level_id=level.id, amount=450000))
    await test_db.commit()
    athlete = await _athlete(test_db, user.id, program, level)
    await _invoice(test_db, athlete, program, level, amount=450000, period_month=upcoming)

    data = (await async_client.get(f"{FAMILY_API}/payments", headers=headers, cookies=_csrf(headers))).json()["data"]
    assert data["kids"][0]["fee_month"] == 450000
    assert data["active_bills"][0]["title"].startswith("Iuran ")
    assert athlete.name not in data["active_bills"][0]["title"]


@pytest.mark.asyncio
async def test_submit_payment_requires_bank_account(async_client, create_test_user, test_db):
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "BANK_ACCOUNT_NOT_SET"


@pytest.mark.asyncio
async def test_submit_payment_locks_invoice_and_admin_accept_flow(async_client, create_test_user, admin, test_db):
    admin_headers, _admin_user = admin
    await _set_bank_account(async_client, admin_headers)

    headers, user = await _login(async_client, create_test_user)
    second_parent = await _second_parent(test_db, create_test_user, user.id)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)
    transfer_date = club_today()

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": transfer_date.isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res.status_code == 201, res.text
    submission = res.json()["data"]
    assert submission["status"] == "menunggu"
    assert submission["reference"].startswith("IURAN-")

    # The same invoice cannot be submitted again while menunggu.
    res2 = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti2.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res2.status_code == 409, res2.text
    assert res2.json()["error"]["code"] == "INVOICE_LOCKED"

    # Parent page shows the bill as "menunggu".
    page = (await async_client.get(f"{FAMILY_API}/payments", headers=headers, cookies=_csrf(headers))).json()["data"]
    assert page["active_bills"][0]["status"] == "menunggu"
    assert page["summary"]["pending_count"] == 1

    # Anggota-style invoice_status map reflects "menunggu" (contract: gains status).
    status_map = await finance_service.invoice_status_map(test_db, [athlete.id], inv.period_month)
    assert status_map[athlete.id] == "menunggu"

    # Admin manual status-change is refused while a submission is pending.
    patch_res = await async_client.patch(
        f"{FINANCE_API}/invoices/{inv.id}", json={"status": "lunas"}, headers=admin_headers, cookies=_csrf(admin_headers),
    )
    assert patch_res.status_code == 409, patch_res.text
    assert patch_res.json()["error"]["code"] == "PAYMENT_PENDING_REVIEW"

    # Admin queue shows it pending.
    queue = (await async_client.get(f"{FINANCE_API}/payments?status=menunggu", headers=admin_headers, cookies=_csrf(admin_headers))).json()["data"]
    assert queue["pending_count"] == 1
    submission_id = queue["rows"][0]["id"]

    # Proof file is streamable by the admin.
    proof_res = await async_client.get(f"{FINANCE_API}/payments/{submission_id}/proof", headers=admin_headers, cookies=_csrf(admin_headers))
    assert proof_res.status_code == 200
    assert proof_res.headers["content-type"] == "image/jpeg"

    # Accept.
    accept_res = await async_client.post(f"{FINANCE_API}/payments/{submission_id}/accept", headers=admin_headers, cookies=_csrf(admin_headers))
    assert accept_res.status_code == 200, accept_res.text
    detail = accept_res.json()["data"]
    assert detail["status"] == "diterima"
    assert detail["receipt_no"].startswith("KW-")
    receipt_no = detail["receipt_no"]

    await test_db.refresh(inv)
    assert inv.status == "lunas"
    assert inv.pending_submission_id is None
    assert inv.paid_note == "transfer"
    assert inv.paid_at == transfer_date

    # Receipt PDF is downloadable by the parent and by finance.read admins,
    # and is a real PDF that actually carries the receipt number (not just
    # a %PDF-prefixed blob).
    parent_receipt = await async_client.get(f"{FAMILY_API}/payments/{submission_id}/receipt.pdf", headers=headers, cookies=_csrf(headers))
    assert parent_receipt.status_code == 200
    assert parent_receipt.content[:4] == b"%PDF"
    assert receipt_no.encode() in parent_receipt.content
    admin_receipt = await async_client.get(f"{FINANCE_API}/payments/{submission_id}/receipt.pdf", headers=admin_headers, cookies=_csrf(admin_headers))
    assert admin_receipt.status_code == 200
    assert receipt_no.encode() in admin_receipt.content

    # Both linked parents are notified (contract owner fix: ayah dan ibu).
    for account in (user, second_parent):
        notif = (
            await test_db.execute(select(Notification).where(Notification.user_id == account.id))
        ).scalars().all()
        assert any("Kuitansi" in (n.message or "") for n in notif), f"{account.name} not notified"

    # The second parent can also download the receipt and see the same bill history.
    second_headers = await _login_existing(async_client, second_parent)
    second_receipt = await async_client.get(
        f"{FAMILY_API}/payments/{submission_id}/receipt.pdf", headers=second_headers, cookies=_csrf(second_headers),
    )
    assert second_receipt.status_code == 200


@pytest.mark.asyncio
async def test_reject_payment_unlocks_invoice_and_shows_reason(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    headers, user = await _login(async_client, create_test_user)
    second_parent = await _second_parent(test_db, create_test_user, user.id)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=headers, cookies=_csrf(headers),
    )
    submission_id = res.json()["data"]["id"]

    reject_res = await async_client.post(
        f"{FINANCE_API}/payments/{submission_id}/reject", json={"reason": "Nominal kurang Rp 50.000"},
        headers=admin_headers, cookies=_csrf(admin_headers),
    )
    assert reject_res.status_code == 200, reject_res.text
    assert reject_res.json()["data"]["status"] == "ditolak"

    await test_db.refresh(inv)
    assert inv.status == "belum"
    assert inv.pending_submission_id is None

    page = (await async_client.get(f"{FAMILY_API}/payments", headers=headers, cookies=_csrf(headers))).json()["data"]
    assert page["active_bills"][0]["reject_reason"] == "Nominal kurang Rp 50.000"
    assert page["history"][0]["status"] == "ditolak"
    assert page["history"][0]["reject_reason"] == "Nominal kurang Rp 50.000"
    assert page["history"][0]["kid_ids"] == [str(athlete.id)]

    # Both linked parents are notified of the rejection, each with the reason.
    for account in (user, second_parent):
        notif = (
            await test_db.execute(select(Notification).where(Notification.user_id == account.id))
        ).scalars().all()
        assert any("Nominal kurang Rp 50.000" in (n.message or "") for n in notif), f"{account.name} not notified"


@pytest.mark.asyncio
async def test_admin_attach_proof_creates_accepted_submission(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FINANCE_API}/invoices/{inv.id}/proof",
        data={"sender_name": "Via WhatsApp", "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=admin_headers, cookies=_csrf(admin_headers),
    )
    assert res.status_code == 201, res.text
    detail = res.json()["data"]
    assert detail["status"] == "diterima"
    assert detail["receipt_no"].startswith("KW-")

    await test_db.refresh(inv)
    assert inv.status == "lunas"


@pytest.mark.asyncio
async def test_submit_payment_rejects_future_transfer_date_and_missing_sender(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    future = (club_today() + timedelta(days=1)).isoformat()
    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": future},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"

    res2 = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": "  ", "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res2.status_code == 422


@pytest.mark.asyncio
async def test_dispensation_request_notifies_finance_update_holders(async_client, create_test_user, admin, test_db):
    admin_headers, admin_user = admin
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    athlete = await _athlete(test_db, user.id, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments/dispensation-request",
        json={"athlete_id": str(athlete.id), "note": "Kendala keuangan"},
        headers=headers, cookies=_csrf(headers),
    )
    assert res.status_code == 201, res.text

    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == admin_user.id))
    ).scalars().all()
    assert any("keringanan" in (n.message or "") for n in notif)


@pytest.mark.asyncio
async def test_bank_account_round_trip(async_client, admin):
    admin_headers, _ = admin
    empty = await async_client.get(f"{FINANCE_API}/bank-account", headers=admin_headers, cookies=_csrf(admin_headers))
    assert empty.json()["data"] is None

    saved = await _set_bank_account(async_client, admin_headers)
    assert saved["bank_name"] == "Bank Allstar"

    fetched = await async_client.get(f"{FINANCE_API}/bank-account", headers=admin_headers, cookies=_csrf(admin_headers))
    assert fetched.json()["data"]["account_number"] == "1234567890"


# ── Cross-family ownership (403/404) ────────────────────────────────────────


@pytest.mark.asyncio
async def test_other_family_cannot_submit_invoice_not_theirs(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    owner_headers, owner = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, owner.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    stranger_headers, _stranger = await _login(async_client, create_test_user)
    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": "Orang Lain", "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=stranger_headers, cookies=_csrf(stranger_headers),
    )
    assert res.status_code == 403, res.text
    assert res.json()["error"]["code"] == "FORBIDDEN"

    await test_db.refresh(inv)
    assert inv.status == "belum"
    assert inv.pending_submission_id is None


@pytest.mark.asyncio
async def test_other_family_cannot_download_a_receipt_not_theirs(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    owner_headers, owner = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, owner.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    submit_res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": owner.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=owner_headers, cookies=_csrf(owner_headers),
    )
    submission_id = submit_res.json()["data"]["id"]
    accept_res = await async_client.post(
        f"{FINANCE_API}/payments/{submission_id}/accept", headers=admin_headers, cookies=_csrf(admin_headers),
    )
    assert accept_res.status_code == 200, accept_res.text

    stranger_headers, _stranger = await _login(async_client, create_test_user)
    res = await async_client.get(
        f"{FAMILY_API}/payments/{submission_id}/receipt.pdf", headers=stranger_headers, cookies=_csrf(stranger_headers),
    )
    assert res.status_code == 404, res.text
    assert res.json()["error"]["code"] == "PAYMENT_NOT_FOUND"


@pytest.mark.asyncio
async def test_history_only_shows_own_family_submissions(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    owner_a_headers, owner_a = await _login(async_client, create_test_user)
    owner_b_headers, owner_b = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete_a = await _athlete(test_db, owner_a.id, program, level, name="Anak A")
    athlete_b = await _athlete(test_db, owner_b.id, program, level, name="Anak B")
    inv_a = await _invoice(test_db, athlete_a, program, level)
    inv_b = await _invoice(test_db, athlete_b, program, level)

    await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv_a.id)], "sender_name": owner_a.name, "transfer_date": club_today().isoformat()},
        files={"file": ("a.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=owner_a_headers, cookies=_csrf(owner_a_headers),
    )
    await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv_b.id)], "sender_name": owner_b.name, "transfer_date": club_today().isoformat()},
        files={"file": ("b.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=owner_b_headers, cookies=_csrf(owner_b_headers),
    )

    page_a = (await async_client.get(f"{FAMILY_API}/payments", headers=owner_a_headers, cookies=_csrf(owner_a_headers))).json()["data"]
    assert len(page_a["history"]) == 1
    assert page_a["history"][0]["kid_ids"] == [str(athlete_a.id)]

    page_b = (await async_client.get(f"{FAMILY_API}/payments", headers=owner_b_headers, cookies=_csrf(owner_b_headers))).json()["data"]
    assert len(page_b["history"]) == 1
    assert page_b["history"][0]["kid_ids"] == [str(athlete_b.id)]


@pytest.mark.asyncio
async def test_second_parent_sees_same_bills_and_is_locked_out_after_first_submits(
    async_client, create_test_user, admin, test_db,
):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    owner_headers, owner = await _login(async_client, create_test_user)
    second_parent = await _second_parent(test_db, create_test_user, owner.id)
    second_headers = await _login_existing(async_client, second_parent)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, owner.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    owner_page = (await async_client.get(f"{FAMILY_API}/payments", headers=owner_headers, cookies=_csrf(owner_headers))).json()["data"]
    second_page = (await async_client.get(f"{FAMILY_API}/payments", headers=second_headers, cookies=_csrf(second_headers))).json()["data"]
    assert owner_page["active_bills"][0]["invoice_id"] == second_page["active_bills"][0]["invoice_id"]

    submit_res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": owner.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=owner_headers, cookies=_csrf(owner_headers),
    )
    assert submit_res.status_code == 201, submit_res.text

    second_submit_res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": second_parent.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti2.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=second_headers, cookies=_csrf(second_headers),
    )
    assert second_submit_res.status_code == 409, second_submit_res.text
    assert second_submit_res.json()["error"]["code"] == "INVOICE_LOCKED"


# ── Permission gate on admin endpoints ──────────────────────────────────────


@pytest.mark.asyncio
async def test_non_finance_user_cannot_call_admin_endpoints(async_client, create_test_user, test_db):
    headers, _user = await _login(async_client, create_test_user)

    get_queue = await async_client.get(f"{FINANCE_API}/payments", headers=headers, cookies=_csrf(headers))
    assert get_queue.status_code == 403, get_queue.text

    get_bank = await async_client.get(f"{FINANCE_API}/bank-account", headers=headers, cookies=_csrf(headers))
    assert get_bank.status_code == 403, get_bank.text

    put_bank = await async_client.put(
        f"{FINANCE_API}/bank-account",
        json={"bank_name": "X", "account_number": "1", "account_holder": "Y"},
        headers=headers, cookies=_csrf(headers),
    )
    assert put_bank.status_code == 403, put_bank.text

    accept = await async_client.post(
        f"{FINANCE_API}/payments/{uuid.uuid4()}/accept", headers=headers, cookies=_csrf(headers),
    )
    assert accept.status_code == 403, accept.text

    reject = await async_client.post(
        f"{FINANCE_API}/payments/{uuid.uuid4()}/reject", json={"reason": "x"},
        headers=headers, cookies=_csrf(headers),
    )
    assert reject.status_code == 403, reject.text

    attach = await async_client.post(
        f"{FINANCE_API}/invoices/{uuid.uuid4()}/proof",
        data={"sender_name": "X", "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.jpg", _tiny_jpeg(), "image/jpeg")},
        headers=headers, cookies=_csrf(headers),
    )
    assert attach.status_code == 403, attach.text


# ── File validation ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_submit_payment_rejects_non_image_non_pdf_file(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.exe", b"MZ\x90\x00this-is-not-an-image-or-pdf", "application/octet-stream")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "FILE_TYPE_INVALID"

    await test_db.refresh(inv)
    assert inv.status == "belum"
    assert inv.pending_submission_id is None


@pytest.mark.asyncio
async def test_submit_payment_rejects_oversized_file(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    oversized = b"%PDF-1.4\n" + (b"0" * (11 * 1024 * 1024))  # > storage.MAX_UPLOAD_BYTES (10 MB)
    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": club_today().isoformat()},
        files={"file": ("besar.pdf", oversized, "application/pdf")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "FILE_TOO_LARGE"


@pytest.mark.asyncio
async def test_submit_payment_accepts_a_real_pdf_proof(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": club_today().isoformat()},
        files={"file": ("bukti.pdf", b"%PDF-1.4\nfake-but-valid-header\n%%EOF", "application/pdf")},
        headers=headers, cookies=_csrf(headers),
    )
    assert res.status_code == 201, res.text


# ── Upload rate limit (per-user, same limiter as documents/gallery) ────────


@pytest.fixture
def _enable_upload_limiter(monkeypatch):
    from app.api.v1.auth.router import limiter as auth_limiter
    from app.core.config import settings as app_settings

    original_enabled = auth_limiter.enabled
    original_limit = app_settings.UPLOAD_RATE_LIMIT
    auth_limiter.enabled = True
    monkeypatch.setattr(app_settings, "UPLOAD_RATE_LIMIT", "2/hour")
    yield
    auth_limiter.enabled = original_enabled
    monkeypatch.setattr(app_settings, "UPLOAD_RATE_LIMIT", original_limit)
    auth_limiter.reset()


@pytest.mark.asyncio
async def test_submit_payment_hits_429_after_the_upload_rate_limit(
    async_client, create_test_user, admin, test_db, _enable_upload_limiter,
):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    invoices = [await _invoice(test_db, athlete, program, level, period_month=date(2027, m, 1)) for m in (1, 2, 3)]

    statuses = []
    for inv in invoices:
        res = await async_client.post(
            f"{FAMILY_API}/payments",
            data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": club_today().isoformat()},
            files={"file": (f"bukti-{inv.id}.jpg", _tiny_jpeg(), "image/jpeg")},
            headers=headers, cookies=_csrf(headers),
        )
        statuses.append(res.status_code)
    assert statuses[:2] == [201, 201], statuses
    assert statuses[2] == 429, statuses


# ── sender_name_default ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sender_name_default_is_the_logged_in_users_name(async_client, create_test_user, test_db):
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _athlete(test_db, user.id, program, level)

    page = (await async_client.get(f"{FAMILY_API}/payments", headers=headers, cookies=_csrf(headers))).json()["data"]
    assert page["sender_name_default"] == user.name
