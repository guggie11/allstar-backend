from fastapi import APIRouter

from app.api.v1.audit_logs import router as audit_logs_router
from app.api.v1.auth.router import router as auth_router
from app.api.v1.categories.router import router as categories_router
from app.api.v1.curriculum.router import router as curriculum_router
from app.api.v1.dashboard import router as dashboard_router
from app.api.v1.family.router import router as family_router
from app.api.v1.finance.router import router as finance_router
from app.api.v1.members.router import router as members_router
from app.api.v1.menus import router as menus_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.payroll.router import router as payroll_router
from app.api.v1.permissions import router as permissions_router
from app.api.v1.profile import router as profile_router
from app.api.v1.registration.admin_router import router as admin_registrations_router
from app.api.v1.registration.router import router as registration_router
from app.api.v1.roles.router import router as roles_router
from app.api.v1.sessions.router import router as sessions_router
from app.api.v1.settings import router as settings_router
from app.api.v1.training.router import router as training_router
from app.api.v1.users.router import router as users_router

router = APIRouter()
router.include_router(auth_router)
router.include_router(users_router)
router.include_router(categories_router)
router.include_router(curriculum_router)
router.include_router(training_router)
router.include_router(roles_router)
router.include_router(permissions_router)
router.include_router(menus_router)
router.include_router(dashboard_router)
router.include_router(profile_router)
router.include_router(audit_logs_router)
router.include_router(settings_router)
router.include_router(notifications_router)
router.include_router(registration_router)
router.include_router(admin_registrations_router)
router.include_router(family_router)
router.include_router(members_router)
router.include_router(sessions_router)
router.include_router(finance_router)
router.include_router(payroll_router)
