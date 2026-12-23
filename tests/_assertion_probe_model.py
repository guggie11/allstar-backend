"""Throwaway model for test_validation_error.py's assertion_error case.

Lives outside test_*.py on purpose: pytest's assertion-rewrite import hook
only instruments test modules (and conftest.py), rewriting plain `assert`
statements into verbose introspection output. A validator's bare `assert`
needs to raise a plain AssertionError(message) — pydantic's own wrapping —
not pytest's rewritten version, or the "Assertion failed, " prefix strip in
app/core/exceptions.py can't be exercised faithfully.
"""
from pydantic import BaseModel, field_validator


class AssertionProbeBody(BaseModel):
    kode: str

    @field_validator("kode")
    @classmethod
    def _check(cls, v: str) -> str:
        assert v.isupper(), "Kode harus huruf besar"
        return v
