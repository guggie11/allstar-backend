"""Keuangan Tahap 3 — Pembayaran orang tua (kontrak pembayaran.md)."""
import io
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.api.v1.finance import service as finance_service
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
async def test_submit_payment_requires_bank_account(async_client, create_test_user, test_db):
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": date.today().isoformat()},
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
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": date.today().isoformat()},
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
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": date.today().isoformat()},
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

    await test_db.refresh(inv)
    assert inv.status == "lunas"
    assert inv.pending_submission_id is None
    assert inv.paid_note == "transfer"

    # Receipt PDF is downloadable by the parent and by finance.read admins.
    parent_receipt = await async_client.get(f"{FAMILY_API}/payments/{submission_id}/receipt.pdf", headers=headers, cookies=_csrf(headers))
    assert parent_receipt.status_code == 200
    assert parent_receipt.content[:4] == b"%PDF"
    admin_receipt = await async_client.get(f"{FINANCE_API}/payments/{submission_id}/receipt.pdf", headers=admin_headers, cookies=_csrf(admin_headers))
    assert admin_receipt.status_code == 200

    # A notification reached the parent.
    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == user.id))
    ).scalars().all()
    assert any("Kuitansi" in (n.message or "") for n in notif)


@pytest.mark.asyncio
async def test_reject_payment_unlocks_invoice_and_shows_reason(async_client, create_test_user, admin, test_db):
    admin_headers, _ = admin
    await _set_bank_account(async_client, admin_headers)
    headers, user = await _login(async_client, create_test_user)
    level, program = await _level_program(test_db)
    await _set_tariff(test_db, program, level, 350000)
    athlete = await _athlete(test_db, user.id, program, level)
    inv = await _invoice(test_db, athlete, program, level)

    res = await async_client.post(
        f"{FAMILY_API}/payments",
        data={"invoice_ids": [str(inv.id)], "sender_name": user.name, "transfer_date": date.today().isoformat()},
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
        data={"sender_name": "Via WhatsApp", "transfer_date": date.today().isoformat()},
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

    future = (date.today() + timedelta(days=1)).isoformat()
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
        data={"invoice_ids": [str(inv.id)], "sender_name": "  ", "transfer_date": date.today().isoformat()},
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
