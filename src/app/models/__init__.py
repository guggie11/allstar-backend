"""Models package — import all models so Alembic can detect them."""
from app.models.audit import AppSetting, AuditLog
from app.models.base import Base, TimestampMixin
from app.models.coach import (
    CoachAssistedLevel,
    CoachCertification,
    CoachDiscipline,
    CoachProfile,
    CoachProgram,
)
from app.models.curriculum import (
    CurriculumCategory,
    CurriculumMaterial,
    CurriculumReference,
    MaterialDiscipline,
    MaterialPrerequisite,
)
from app.models.family import AthleteContact, AthleteInjury, AthleteProfile
from app.models.menu import Menu, MenuRole
from app.models.notification import Notification
from app.models.plan import PlanItem, PlanSession, PlanSessionCoach, TrainingPlan
from app.models.rbac import Permission, Role, RolePermission, UserRole
from app.models.registration import (
    Athlete,
    AthleteMemberEvent,
    RegistrantProfile,
    RegistrationConsent,
    TrialSession,
)
from app.models.session import (
    SessionAttendance,
    SessionEvent,
    SessionScore,
    TrainingSession,
    TrainingSessionCoach,
)
from app.models.staff import StaffDocument, StaffMember
from app.models.token import LoginAttempt, RefreshToken
from app.models.training import (
    ClassLevel,
    ClassLevelCoach,
    ClassLevelDiscipline,
    Program,
    ProgramLevel,
    ProgramSlot,
    TrainingDiscipline,
    TrainingTier,
    Venue,
)
from app.models.user import EmailVerification, PasswordHistory, PasswordReset, User, UserInvitation

__all__ = [
    "Base",
    "TimestampMixin",
    "TrainingPlan",
    "PlanSession",
    "PlanSessionCoach",
    "PlanItem",
    "CoachProfile",
    "CoachDiscipline",
    "CoachProgram",
    "CoachCertification",
    "CoachAssistedLevel",
    "StaffMember",
    "StaffDocument",
    "User",
    "EmailVerification",
    "PasswordReset",
    "PasswordHistory",
    "UserInvitation",
    "RefreshToken",
    "LoginAttempt",
    "Role",
    "Permission",
    "RolePermission",
    "UserRole",
    "Menu",
    "MenuRole",
    "AuditLog",
    "AppSetting",
    "Notification",
    "CurriculumCategory",
    "CurriculumMaterial",
    "CurriculumReference",
    "MaterialDiscipline",
    "MaterialPrerequisite",
    "TrainingDiscipline",
    "TrainingTier",
    "Venue",
    "ClassLevel",
    "ClassLevelDiscipline",
    "Program",
    "ProgramLevel",
    "ProgramSlot",
    "RegistrantProfile",
    "Athlete",
    "AthleteMemberEvent",
    "RegistrationConsent",
    "TrialSession",
    "AthleteProfile",
    "AthleteContact",
    "AthleteInjury",
    "ClassLevelCoach",
    "TrainingSession",
    "TrainingSessionCoach",
    "SessionAttendance",
    "SessionScore",
    "SessionEvent",
]
