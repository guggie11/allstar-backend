"""Application exception classes and handlers."""
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class AppException(Exception):
    """`details` (sesi-latihan.md §API, SESSION_NOT_READY): optional list of
    plain-text reasons shown alongside `message` — e.g. what is still
    missing before a report can be sent. Every other caller keeps passing
    nothing and gets the old empty list, unchanged.
    """

    def __init__(self, code: str, message: str, status_code: int = 400, details: list[str] | None = None):
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or []
        super().__init__(message)


def _error_envelope(request: Request, code: str, message: str, details: list, status_code: int) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details,
                "request_id": str(request_id) if request_id else None,
            }
        },
    )


async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
    details = [{"field": None, "message": d} for d in exc.details]
    return _error_envelope(request, exc.code, exc.message, details, exc.status_code)


# Pydantic v2 error "type" -> Indonesian message. Types not listed here fall
# back to a generic message below (_translate_pydantic_error).
_TYPE_TO_MESSAGE = {
    "missing": lambda ctx: "Wajib diisi.",
    "string_too_long": lambda ctx: f"Maksimal {ctx.get('max_length')} karakter.",
    "string_too_short": lambda ctx: f"Minimal {ctx.get('min_length')} karakter.",
    "greater_than_equal": lambda ctx: f"Harus lebih besar atau sama dengan {ctx.get('ge')}.",
    "greater_than": lambda ctx: f"Harus lebih besar dari {ctx.get('gt')}.",
    "less_than_equal": lambda ctx: f"Harus lebih kecil atau sama dengan {ctx.get('le')}.",
    "less_than": lambda ctx: f"Harus lebih kecil dari {ctx.get('lt')}.",
    "too_long": lambda ctx: f"Maksimal {ctx.get('max_length')} item.",
    "too_short": lambda ctx: f"Minimal {ctx.get('min_length')} item.",
}

# Parsing/type errors where the field itself is simply malformed.
_FORMAT_ERROR_TYPES = {
    "uuid_parsing",
    "uuid_type",
    "date_parsing",
    "date_type",
    "date_from_datetime_parsing",
    "time_parsing",
    "time_type",
    "datetime_parsing",
    "datetime_type",
    "int_parsing",
    "int_type",
    "float_parsing",
    "float_type",
    "bool_parsing",
    "bool_type",
    "json_invalid",
    "json_type",
    "string_type",
    "enum",
    "literal_error",
}


# pydantic error types whose "msg" is "<Prefix>, <the raiser's own message>" —
# strip the prefix and keep the message as-is (it is already Indonesian: it
# came straight from our own @field_validator / @model_validator code).
_PREFIXED_MESSAGE_TYPES = {
    "value_error": "Value error, ",
    "assertion_error": "Assertion failed, ",
}


def _translate_pydantic_error(err: dict) -> str:
    etype = err.get("type", "")
    ctx = err.get("ctx") or {}

    prefix = _PREFIXED_MESSAGE_TYPES.get(etype)
    if prefix is not None:
        msg = err.get("msg", "")
        return msg[len(prefix):] if msg.startswith(prefix) else (msg or "Data tidak valid.")

    builder = _TYPE_TO_MESSAGE.get(etype)
    if builder is not None:
        return builder(ctx)

    if etype in _FORMAT_ERROR_TYPES:
        return "Format tidak valid."

    return "Data tidak valid."


async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    details = []
    for err in exc.errors():
        if err.get("type") == "json_invalid":
            # loc is ("body", <char offset>) — a character index is useless
            # to the FE/caller, so we report the field as "body" instead.
            field = "body"
        else:
            loc = [str(part) for part in err.get("loc", ()) if part != "body"]
            field = ".".join(loc)
        details.append({"field": field, "message": _translate_pydantic_error(err)})

    message = details[0]["message"] if details else "Data tidak valid."
    return _error_envelope(request, "VALIDATION_ERROR", message, details, 422)


# Convenience factory functions
def auth_invalid_credentials() -> AppException:
    return AppException("AUTH_INVALID_CREDENTIALS", "Email atau password salah", 401)


def auth_account_locked() -> AppException:
    return AppException("AUTH_ACCOUNT_LOCKED", "Akun dikunci karena terlalu banyak percobaan login", 423)


def auth_email_not_verified() -> AppException:
    return AppException("AUTH_EMAIL_NOT_VERIFIED", "Email belum diverifikasi", 403)


def auth_token_invalid() -> AppException:
    return AppException("AUTH_TOKEN_INVALID", "Token tidak valid", 401)


def auth_token_expired() -> AppException:
    return AppException("AUTH_TOKEN_EXPIRED", "Token telah kadaluarsa", 401)


def auth_token_revoked() -> AppException:
    return AppException("AUTH_TOKEN_REVOKED", "Token telah dicabut", 401)


def auth_email_already_exists() -> AppException:
    return AppException("AUTH_EMAIL_ALREADY_EXISTS", "Email sudah terdaftar", 409)


def auth_user_not_found() -> AppException:
    return AppException("AUTH_USER_NOT_FOUND", "User tidak ditemukan", 404)


def auth_invalid_reset_token() -> AppException:
    return AppException("AUTH_INVALID_RESET_TOKEN", "Token reset password tidak valid atau telah digunakan", 400)


def auth_invalid_verify_token() -> AppException:
    return AppException("AUTH_INVALID_VERIFY_TOKEN", "Token verifikasi tidak valid atau telah digunakan", 400)


def auth_same_password() -> AppException:
    return AppException("AUTH_SAME_PASSWORD", "Password baru tidak boleh sama dengan password sebelumnya", 400)


def auth_invalid_invitation_token() -> AppException:
    return AppException("AUTH_INVALID_INVITATION_TOKEN", "Token undangan tidak valid atau telah digunakan", 400)


def auth_invitation_expired() -> AppException:
    return AppException("AUTH_INVITATION_EXPIRED", "Token undangan telah kadaluarsa", 400)


def auth_rate_limited() -> AppException:
    return AppException("AUTH_RATE_LIMITED", "Terlalu banyak permintaan, coba lagi nanti", 429)


def auth_account_disabled() -> AppException:
    return AppException(
        "ACCOUNT_DISABLED", "Akun ini sedang dinonaktifkan. Hubungi pengurus klub.", 403
    )
