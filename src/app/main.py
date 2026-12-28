import logging
import pathlib
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

from app.api.v1.router import router as v1_router
from app.core.config import settings
from app.core.exceptions import (
    AppException,
    app_exception_handler,
    validation_exception_handler,
)
from app.middleware.correlation import CorrelationIdMiddleware
from app.middleware.csrf import CSRFMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware

limiter = Limiter(key_func=get_remote_address)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup: seed roles & permissions
    try:
        from app.core.database import AsyncSessionLocal
        from app.core.seed import (
            seed_lock,
            seed_menus,
            seed_permissions,
            seed_role_permissions,
            seed_roles,
            seed_settings,
        )

        # Workers start together; one seeds at a time, the rest then find
        # everything in place (issues #6, #9).
        async with seed_lock(), AsyncSessionLocal() as db:
            await seed_permissions(db)
            await seed_roles(db)
            # Must run after both: this is what actually grants rights.
            await seed_role_permissions(db)
            await seed_settings(db)
            # After permissions: every entry points at one, and a fresh
            # install without a menu is an install with no way in.
            await seed_menus(db)
            # Only into an empty table: the club owns this data afterwards.
            from app.core.curriculum_seed import seed_curriculum_categories

            await seed_curriculum_categories(db)
            from app.core.training_seed import seed_training

            await seed_training(db)
            # Honor Tahap 1 (kontrak honor-tahap1.md): the 15 catalog codes,
            # insert-missing-only so an admin's default_rate edits survive.
            from app.core.payroll_seed import seed_payroll_components

            await seed_payroll_components(db)
    except Exception as exc:
        # Startup must still succeed without a database (tests, or a first
        # boot before the DB is healthy). But swallowing this silently gave a
        # running app with no roles and no explanation anywhere.
        logging.getLogger(__name__).warning(
            "seeding skipped: %s — the app will start, but roles, permissions "
            "and settings may be missing until the database is reachable",
            exc,
        )
    yield
    # shutdown


app = FastAPI(
    title=settings.APP_NAME,
    debug=settings.DEBUG,
    lifespan=lifespan,
)

# Attach limiter to app state (required by SlowAPI)
app.state.limiter = limiter

# Exception handlers
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_exception_handler(AppException, app_exception_handler)  # type: ignore[arg-type]
app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]

# Static files for avatars and logos/favicons
pathlib.Path("static/avatars").mkdir(parents=True, exist_ok=True)
pathlib.Path("static/logos").mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

# Middlewares (order matters — outermost = last added)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(CSRFMiddleware)
app.add_middleware(CorrelationIdMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
async def health_check():
    return {"status": "ok"}


app.include_router(v1_router, prefix="/api/v1")
